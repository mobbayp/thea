/* Native Windows x86-64 Sub-20ms Cold Compile-and-Run Driver for Thea.
 *
 * Eliminates Python CLI startup, `.ll`/`.obj`/`.exe` temp files on NTFS disk,
 * Windows Defender scan overhead on transient binaries, `clang.exe` + `lld-link`
 * subprocess spawns, AND overlaps `LLVM-C.dll` load + X86 OrcV2 LLJIT init
 * directly behind `thea-compiler.exe` IR emission:
 *   1. Tiny native PE binary enters `main()` in <1 ms (no static `-lLLVM-C`).
 *   2. Immediately creates an anonymous Win32 pipe (`CreatePipe`, 1 MiB buffer)
 *      with an async Win32 reader thread, and spawns `thea-compiler.exe` on
 *      another core writing LLVM IR straight into the inherited pipe handle
 *      (`\\.\thea-fd\<handle>`) -- zero `.ll` files touched on NTFS!
 *   3. Concurrently on the main thread, `LoadLibraryA("LLVM-C.dll")` + native
 *      x86-64 host `LLVMTargetMachine` + `LLVMOrcLLJIT` initialize in parallel
 *      while `thea-compiler.exe` emits IR!
 *   4. Joins the pipe reader thread (IR is already in RAM!), parses with
 *      `LLVMParseIRInContext`, dead-strips unused `internal`/`private` helpers
 *      and unused declarations (`strip_unused_functions`), optimizes with
 *      either the ultra-fast `--dev` tier (`function(mem2reg,early-cse,simplifycfg)`
 *      + FastISel `CodeGenLevelNone`) or `-O1`/`-O2`/`-O3` New Pass Manager,
 *      JIT-compiles to native x86-64 AVX2 code via `LLVMOrcLLJIT`, resolves
 *      hot `thea_ll_*` + CRT symbols in O(1) (`LLVMOrcAbsoluteSymbols`) with
 *      PE-export fallback for all remaining `thea_*` / Win32 DLL symbols, and
 *      executes directly in-process!
 *
 * Build (handled automatically by `tools/build_windows.py`):
 *   clang -std=c11 -O3 -mavx2 -Wall -Wextra -Werror
 *     -DTHEA_LLVM_DLL_PATH="\"C:\\Program Files\\LLVM\\bin\\LLVM-C.dll\""
 *     tools/thea_fast_win.c <runtime_objs> -fuse-ld=lld
 *     -Wl,/DEF:build/win/obj/thea_fast_win_exports.def -Wl,/STACK:33554432
 *     -lws2_32 -ladvapi32 -lbcrypt -lkernel32 -o build/win/thea-fast-win.exe
 */

#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <windows.h>

#include <ctype.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef THEA_LLVM_DLL_PATH
#define THEA_LLVM_DLL_PATH "C:\\Program Files\\LLVM\\bin\\LLVM-C.dll"
#endif

/* ============================================================================
 * Self-contained ABI-exact LLVM 23 C API declarations (Windows LLVM installer
 * ships LLVM-C.dll with all OrcV2/LLJIT/PassBuilder exports, even though only
 * lto.h and Remarks.h are installed under include/llvm-c).
 * ============================================================================ */

typedef int LLVMBool;

typedef struct LLVMOpaqueContext *LLVMContextRef;
typedef struct LLVMOpaqueModule *LLVMModuleRef;
typedef struct LLVMOpaqueValue *LLVMValueRef;
typedef struct LLVMOpaqueUse *LLVMUseRef;
typedef struct LLVMOpaqueMemoryBuffer *LLVMMemoryBufferRef;
typedef struct LLVMOpaqueTargetData *LLVMTargetDataRef;
typedef struct LLVMOpaqueTargetMachine *LLVMTargetMachineRef;
typedef struct LLVMTarget *LLVMTargetRef;
typedef struct LLVMOpaqueError *LLVMErrorRef;
typedef struct LLVMOpaquePassBuilderOptions *LLVMPassBuilderOptionsRef;

typedef struct LLVMOrcOpaqueExecutionSession *LLVMOrcExecutionSessionRef;
typedef struct LLVMOrcOpaqueSymbolStringPoolEntry *LLVMOrcSymbolStringPoolEntryRef;
typedef struct LLVMOrcOpaqueJITDylib *LLVMOrcJITDylibRef;
typedef struct LLVMOrcOpaqueMaterializationUnit *LLVMOrcMaterializationUnitRef;
typedef struct LLVMOrcOpaqueDefinitionGenerator *LLVMOrcDefinitionGeneratorRef;
typedef struct LLVMOrcOpaqueThreadSafeContext *LLVMOrcThreadSafeContextRef;
typedef struct LLVMOrcOpaqueThreadSafeModule *LLVMOrcThreadSafeModuleRef;
typedef struct LLVMOrcOpaqueJITTargetMachineBuilder *LLVMOrcJITTargetMachineBuilderRef;
typedef struct LLVMOrcOpaqueLLJITBuilder *LLVMOrcLLJITBuilderRef;
typedef struct LLVMOrcOpaqueLLJIT *LLVMOrcLLJITRef;

typedef uint64_t LLVMOrcExecutorAddress;

typedef int (*LLVMOrcSymbolPredicate)(LLVMOrcSymbolStringPoolEntryRef Sym, void *Ctx);

typedef enum {
  LLVMCodeGenLevelNone = 0,
  LLVMCodeGenLevelLess = 1,
  LLVMCodeGenLevelDefault = 2,
  LLVMCodeGenLevelAggressive = 3
} LLVMCodeGenOptLevel;

typedef enum {
  LLVMRelocDefault = 0,
  LLVMRelocStatic = 1,
  LLVMRelocPIC = 2,
  LLVMRelocDynamicNoPic = 3
} LLVMRelocMode;

typedef enum {
  LLVMCodeModelDefault = 0,
  LLVMCodeModelJITDefault = 1,
  LLVMCodeModelTiny = 2,
  LLVMCodeModelSmall = 3,
  LLVMCodeModelKernel = 4,
  LLVMCodeModelMedium = 5,
  LLVMCodeModelLarge = 6
} LLVMCodeModel;

typedef struct {
  uint8_t GenericFlags;
  uint8_t TargetFlags;
} LLVMJITSymbolFlags;

typedef struct {
  LLVMOrcExecutorAddress Address;
  LLVMJITSymbolFlags Flags;
} LLVMJITEvaluatedSymbol;

typedef struct {
  LLVMOrcSymbolStringPoolEntryRef Name;
  LLVMJITEvaluatedSymbol Sym;
} LLVMOrcCSymbolMapPair;

typedef LLVMOrcCSymbolMapPair *LLVMOrcCSymbolMapPairs;

typedef enum {
  LLVMExternalLinkage = 0,
  LLVMInternalLinkage = 8,
  LLVMPrivateLinkage = 9
} LLVMLinkage;

enum {
  LLVMJITSymbolGenericFlagsExported = 1U << 0
};

/* ============================================================================
 * High-resolution monotonic clock & filesystem helpers
 * ============================================================================ */

static double now_ms(void) {
  static LARGE_INTEGER freq;
  if (freq.QuadPart == 0) {
    QueryPerformanceFrequency(&freq);
  }
  LARGE_INTEGER t;
  QueryPerformanceCounter(&t);
  return (double)t.QuadPart * 1000.0 / (double)freq.QuadPart;
}

static bool file_exists(const char *path) {
  DWORD attr = GetFileAttributesA(path);
  return attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY) == 0;
}

static bool dir_exists(const char *path) {
  DWORD attr = GetFileAttributesA(path);
  return attr != INVALID_FILE_ATTRIBUTES && (attr & FILE_ATTRIBUTE_DIRECTORY) != 0;
}

/* ============================================================================
 * Dynamically resolved LLVM 23 C API function table from LLVM-C.dll
 * ============================================================================ */

typedef struct {
  HMODULE handle;
  void (*InitX86TargetInfo)(void);
  void (*InitX86Target)(void);
  void (*InitX86TargetMC)(void);
  void (*InitX86AsmPrinter)(void);
  char *(*GetDefaultTargetTriple)(void);
  char *(*GetHostCPUName)(void);
  char *(*GetHostCPUFeatures)(void);
  void (*DisposeMessage)(char *);
  LLVMBool (*GetTargetFromTriple)(const char *, LLVMTargetRef *, char **);
  LLVMTargetMachineRef (*CreateTargetMachine)(
      LLVMTargetRef, const char *, const char *, const char *,
      LLVMCodeGenOptLevel, LLVMRelocMode, LLVMCodeModel);
  void (*DisposeTargetMachine)(LLVMTargetMachineRef);
  LLVMTargetDataRef (*CreateTargetDataLayout)(LLVMTargetMachineRef);
  void (*DisposeTargetData)(LLVMTargetDataRef);
  LLVMContextRef (*ContextCreate)(void);
  LLVMMemoryBufferRef (*CreateMemoryBufferWithMemoryRange)(
      const char *, size_t, const char *, LLVMBool);
  LLVMBool (*ParseIRInContext)(LLVMContextRef, LLVMMemoryBufferRef, LLVMModuleRef *, char **);
  void (*SetTarget)(LLVMModuleRef, const char *);
  void (*SetModuleDataLayout)(LLVMModuleRef, LLVMTargetDataRef);
  LLVMValueRef (*GetFirstFunction)(LLVMModuleRef);
  LLVMValueRef (*GetNextFunction)(LLVMValueRef);
  LLVMLinkage (*GetLinkage)(LLVMValueRef);
  LLVMBool (*IsDeclaration)(LLVMValueRef);
  LLVMUseRef (*GetFirstUse)(LLVMValueRef);
  void (*DeleteFunction)(LLVMValueRef);
  LLVMValueRef (*GetNamedFunction)(LLVMModuleRef, const char *);
  void (*SetValueName2)(LLVMValueRef, const char *, size_t);
  LLVMPassBuilderOptionsRef (*CreatePassBuilderOptions)(void);
  void (*DisposePassBuilderOptions)(LLVMPassBuilderOptionsRef);
  void (*PBSetLoopVectorization)(LLVMPassBuilderOptionsRef, LLVMBool);
  void (*PBSetSLPVectorization)(LLVMPassBuilderOptionsRef, LLVMBool);
  void (*PBSetLoopUnrolling)(LLVMPassBuilderOptionsRef, LLVMBool);
  void (*PBSetLoopInterleaving)(LLVMPassBuilderOptionsRef, LLVMBool);
  LLVMErrorRef (*RunPasses)(LLVMModuleRef, const char *, LLVMTargetMachineRef, LLVMPassBuilderOptionsRef);
  char *(*GetErrorMessage)(LLVMErrorRef);
  void (*DisposeErrorMessage)(char *);
  LLVMOrcJITTargetMachineBuilderRef (*JTMBFromTM)(LLVMTargetMachineRef);
  LLVMOrcLLJITBuilderRef (*CreateLLJITBuilder)(void);
  void (*LLJITBuilderSetJTMB)(LLVMOrcLLJITBuilderRef, LLVMOrcJITTargetMachineBuilderRef);
  LLVMErrorRef (*CreateLLJIT)(LLVMOrcLLJITRef *, LLVMOrcLLJITBuilderRef);
  LLVMErrorRef (*DisposeLLJIT)(LLVMOrcLLJITRef);
  char (*LLJITGetGlobalPrefix)(LLVMOrcLLJITRef);
  LLVMOrcJITDylibRef (*LLJITGetMainJITDylib)(LLVMOrcLLJITRef);
  LLVMOrcSymbolStringPoolEntryRef (*LLJITMangleAndIntern)(LLVMOrcLLJITRef, const char *);
  LLVMErrorRef (*CreateDLSGForProcess)(LLVMOrcDefinitionGeneratorRef *, char, LLVMOrcSymbolPredicate, void *);
  void (*JITDylibAddGenerator)(LLVMOrcJITDylibRef, LLVMOrcDefinitionGeneratorRef);
  LLVMErrorRef (*JITDylibDefine)(LLVMOrcJITDylibRef, LLVMOrcMaterializationUnitRef);
  LLVMOrcMaterializationUnitRef (*AbsoluteSymbols)(LLVMOrcCSymbolMapPairs, size_t);
  LLVMOrcThreadSafeContextRef (*CreateTSCFromCtx)(LLVMContextRef);
  void (*DisposeTSC)(LLVMOrcThreadSafeContextRef);
  LLVMOrcThreadSafeModuleRef (*CreateTSM)(LLVMModuleRef, LLVMOrcThreadSafeContextRef);
  LLVMErrorRef (*LLJITAddModule)(LLVMOrcLLJITRef, LLVMOrcJITDylibRef, LLVMOrcThreadSafeModuleRef);
  LLVMErrorRef (*LLJITLookup)(LLVMOrcLLJITRef, LLVMOrcExecutorAddress *, const char *);
} LlvmApi;

static FARPROC must_sym(HMODULE h, const char *name) {
  FARPROC p = GetProcAddress(h, name);
  if (!p) {
    fprintf(stderr, "thea-fast-win: missing symbol %s in LLVM-C.dll\n", name);
    exit(1);
  }
  return p;
}

#define LOAD_SYM(api, field, sym) \
  do {                            \
    FARPROC _p = must_sym((api)->handle, sym); \
    memcpy(&(api)->field, &_p, sizeof(_p));    \
  } while (0)

static void llvm_api_load(LlvmApi *api) {
  const char *env_dll = getenv("THEA_LLVM_DLL");
  const char *candidates[] = {
      (env_dll && *env_dll) ? env_dll : NULL,
      THEA_LLVM_DLL_PATH,
      "C:\\Program Files\\LLVM\\bin\\LLVM-C.dll",
      "LLVM-C.dll",
  };
  api->handle = NULL;
  for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); ++i) {
    if (!candidates[i]) continue;
    api->handle = LoadLibraryA(candidates[i]);
    if (api->handle) break;
  }
  if (!api->handle) {
    fprintf(stderr, "thea-fast-win: failed to load LLVM-C.dll (Win32 error %lu)\n",
            (unsigned long)GetLastError());
    exit(1);
  }
  LOAD_SYM(api, InitX86TargetInfo, "LLVMInitializeX86TargetInfo");
  LOAD_SYM(api, InitX86Target, "LLVMInitializeX86Target");
  LOAD_SYM(api, InitX86TargetMC, "LLVMInitializeX86TargetMC");
  LOAD_SYM(api, InitX86AsmPrinter, "LLVMInitializeX86AsmPrinter");
  LOAD_SYM(api, GetDefaultTargetTriple, "LLVMGetDefaultTargetTriple");
  LOAD_SYM(api, GetHostCPUName, "LLVMGetHostCPUName");
  LOAD_SYM(api, GetHostCPUFeatures, "LLVMGetHostCPUFeatures");
  LOAD_SYM(api, DisposeMessage, "LLVMDisposeMessage");
  LOAD_SYM(api, GetTargetFromTriple, "LLVMGetTargetFromTriple");
  LOAD_SYM(api, CreateTargetMachine, "LLVMCreateTargetMachine");
  LOAD_SYM(api, DisposeTargetMachine, "LLVMDisposeTargetMachine");
  LOAD_SYM(api, CreateTargetDataLayout, "LLVMCreateTargetDataLayout");
  LOAD_SYM(api, DisposeTargetData, "LLVMDisposeTargetData");
  LOAD_SYM(api, ContextCreate, "LLVMContextCreate");
  LOAD_SYM(api, CreateMemoryBufferWithMemoryRange, "LLVMCreateMemoryBufferWithMemoryRange");
  LOAD_SYM(api, ParseIRInContext, "LLVMParseIRInContext");
  LOAD_SYM(api, SetTarget, "LLVMSetTarget");
  LOAD_SYM(api, SetModuleDataLayout, "LLVMSetModuleDataLayout");
  LOAD_SYM(api, GetFirstFunction, "LLVMGetFirstFunction");
  LOAD_SYM(api, GetNextFunction, "LLVMGetNextFunction");
  LOAD_SYM(api, GetLinkage, "LLVMGetLinkage");
  LOAD_SYM(api, IsDeclaration, "LLVMIsDeclaration");
  LOAD_SYM(api, GetFirstUse, "LLVMGetFirstUse");
  LOAD_SYM(api, DeleteFunction, "LLVMDeleteFunction");
  LOAD_SYM(api, GetNamedFunction, "LLVMGetNamedFunction");
  LOAD_SYM(api, SetValueName2, "LLVMSetValueName2");
  LOAD_SYM(api, CreatePassBuilderOptions, "LLVMCreatePassBuilderOptions");
  LOAD_SYM(api, DisposePassBuilderOptions, "LLVMDisposePassBuilderOptions");
  LOAD_SYM(api, PBSetLoopVectorization, "LLVMPassBuilderOptionsSetLoopVectorization");
  LOAD_SYM(api, PBSetSLPVectorization, "LLVMPassBuilderOptionsSetSLPVectorization");
  LOAD_SYM(api, PBSetLoopUnrolling, "LLVMPassBuilderOptionsSetLoopUnrolling");
  LOAD_SYM(api, PBSetLoopInterleaving, "LLVMPassBuilderOptionsSetLoopInterleaving");
  LOAD_SYM(api, RunPasses, "LLVMRunPasses");
  LOAD_SYM(api, GetErrorMessage, "LLVMGetErrorMessage");
  LOAD_SYM(api, DisposeErrorMessage, "LLVMDisposeErrorMessage");
  LOAD_SYM(api, JTMBFromTM, "LLVMOrcJITTargetMachineBuilderCreateFromTargetMachine");
  LOAD_SYM(api, CreateLLJITBuilder, "LLVMOrcCreateLLJITBuilder");
  LOAD_SYM(api, LLJITBuilderSetJTMB, "LLVMOrcLLJITBuilderSetJITTargetMachineBuilder");
  LOAD_SYM(api, CreateLLJIT, "LLVMOrcCreateLLJIT");
  LOAD_SYM(api, DisposeLLJIT, "LLVMOrcDisposeLLJIT");
  LOAD_SYM(api, LLJITGetGlobalPrefix, "LLVMOrcLLJITGetGlobalPrefix");
  LOAD_SYM(api, LLJITGetMainJITDylib, "LLVMOrcLLJITGetMainJITDylib");
  LOAD_SYM(api, LLJITMangleAndIntern, "LLVMOrcLLJITMangleAndIntern");
  LOAD_SYM(api, CreateDLSGForProcess, "LLVMOrcCreateDynamicLibrarySearchGeneratorForProcess");
  LOAD_SYM(api, JITDylibAddGenerator, "LLVMOrcJITDylibAddGenerator");
  LOAD_SYM(api, JITDylibDefine, "LLVMOrcJITDylibDefine");
  LOAD_SYM(api, AbsoluteSymbols, "LLVMOrcAbsoluteSymbols");
  LOAD_SYM(api, CreateTSCFromCtx, "LLVMOrcCreateNewThreadSafeContextFromLLVMContext");
  LOAD_SYM(api, DisposeTSC, "LLVMOrcDisposeThreadSafeContext");
  LOAD_SYM(api, CreateTSM, "LLVMOrcCreateNewThreadSafeModule");
  LOAD_SYM(api, LLJITAddModule, "LLVMOrcLLJITAddLLVMIRModule");
  LOAD_SYM(api, LLJITLookup, "LLVMOrcLLJITLookup");
}

static void fail_llvm_error(const LlvmApi *api, const char *ctx, LLVMErrorRef err) {
  char *msg = api->GetErrorMessage(err);
  fprintf(stderr, "thea-fast-win: %s: %s\n", ctx, msg ? msg : "(unknown LLVM error)");
  api->DisposeErrorMessage(msg);
  exit(1);
}

/* ============================================================================
 * In-process CRT & compiler-rt symbol registration for JIT'd Windows x64 code
 * (keeps JIT'd code sharing the exact same CRT/heap/stdio & __chkstk as host).
 * ============================================================================ */

extern void __chkstk(void);
extern int _fltused;

/* Hot runtime symbols linked directly into this binary -- pre-registered in
 * OrcV2 via LLVMOrcAbsoluteSymbols so JITLink resolves them in O(1) without
 * scanning Windows PE export tables on every call. */
extern void thea_ll_set_args(void);
extern void thea_ll_arguments(void);
extern void thea_ll_alloc(void);
extern void thea_ll_alloc_obj(void);
extern void thea_ll_clone_obj(void);
extern void thea_ll_abort(void);
extern void thea_ll_abort_cstr(void);
extern void thea_ll_exit(void);
extern void thea_ll_print_i64(void);
extern void thea_ll_print_u64(void);
extern void thea_ll_print_f32(void);
extern void thea_ll_print_f64(void);
extern void thea_ll_print_bool(void);
extern void thea_ll_print_str(void);
extern void thea_ll_print_unit(void);
extern void thea_ll_array_alloc(void);
extern void thea_ll_array_alloc_zero_data(void);
extern void thea_ll_array_filled_f32(void);
extern void thea_ll_array_filled_f64(void);
extern void thea_ll_array_matmul(void);
extern void thea_ll_str_concat(void);
extern void thea_ll_str_concat3(void);
extern void thea_ll_str_concat4(void);
extern void thea_ll_str_eq(void);
extern void thea_ll_str_cmp(void);
extern void thea_ll_str_index(void);
extern void thea_ll_str_slice(void);
extern void thea_ll_str_byte_at(void);
extern void thea_ll_str_byte_code(void);
extern void thea_ll_str_from_bytes(void);
extern void thea_ll_byte_text(void);
extern void thea_ll_number_text(void);
extern void thea_ll_float_text_f64(void);
extern void thea_ll_float_text_f32(void);
extern void thea_ll_parse_number(void);
extern void thea_ll_parse_float(void);
extern void thea_ll_list_new(void);
extern void thea_ll_list_push(void);
extern void thea_ll_list_data(void);
extern void thea_ll_list_head(void);
extern void thea_ll_list_tail(void);
extern void thea_ll_list_slice(void);
extern void thea_ll_list_concat(void);
extern void thea_ll_list_reverse(void);
extern void thea_ll_pow_i64(void);

typedef struct {
  const char *name;
  uintptr_t addr;
} HostSymEntry;

static void register_host_crt_symbols(const LlvmApi *api, LLVMOrcLLJITRef jit, LLVMOrcJITDylibRef jd) {
  const HostSymEntry entries[] = {
      /* Hot Thea runtime functions (O(1) resolution) */
      {"thea_ll_set_args", (uintptr_t)&thea_ll_set_args},
      {"thea_ll_arguments", (uintptr_t)&thea_ll_arguments},
      {"thea_ll_alloc", (uintptr_t)&thea_ll_alloc},
      {"thea_ll_alloc_obj", (uintptr_t)&thea_ll_alloc_obj},
      {"thea_ll_clone_obj", (uintptr_t)&thea_ll_clone_obj},
      {"thea_ll_abort", (uintptr_t)&thea_ll_abort},
      {"thea_ll_abort_cstr", (uintptr_t)&thea_ll_abort_cstr},
      {"thea_ll_exit", (uintptr_t)&thea_ll_exit},
      {"thea_ll_print_i64", (uintptr_t)&thea_ll_print_i64},
      {"thea_ll_print_u64", (uintptr_t)&thea_ll_print_u64},
      {"thea_ll_print_f32", (uintptr_t)&thea_ll_print_f32},
      {"thea_ll_print_f64", (uintptr_t)&thea_ll_print_f64},
      {"thea_ll_print_bool", (uintptr_t)&thea_ll_print_bool},
      {"thea_ll_print_str", (uintptr_t)&thea_ll_print_str},
      {"thea_ll_print_unit", (uintptr_t)&thea_ll_print_unit},
      {"thea_ll_array_alloc", (uintptr_t)&thea_ll_array_alloc},
      {"thea_ll_array_alloc_zero_data", (uintptr_t)&thea_ll_array_alloc_zero_data},
      {"thea_ll_array_filled_f32", (uintptr_t)&thea_ll_array_filled_f32},
      {"thea_ll_array_filled_f64", (uintptr_t)&thea_ll_array_filled_f64},
      {"thea_ll_array_matmul", (uintptr_t)&thea_ll_array_matmul},
      {"thea_ll_str_concat", (uintptr_t)&thea_ll_str_concat},
      {"thea_ll_str_concat3", (uintptr_t)&thea_ll_str_concat3},
      {"thea_ll_str_concat4", (uintptr_t)&thea_ll_str_concat4},
      {"thea_ll_str_eq", (uintptr_t)&thea_ll_str_eq},
      {"thea_ll_str_cmp", (uintptr_t)&thea_ll_str_cmp},
      {"thea_ll_str_index", (uintptr_t)&thea_ll_str_index},
      {"thea_ll_str_slice", (uintptr_t)&thea_ll_str_slice},
      {"thea_ll_str_byte_at", (uintptr_t)&thea_ll_str_byte_at},
      {"thea_ll_str_byte_code", (uintptr_t)&thea_ll_str_byte_code},
      {"thea_ll_str_from_bytes", (uintptr_t)&thea_ll_str_from_bytes},
      {"thea_ll_byte_text", (uintptr_t)&thea_ll_byte_text},
      {"thea_ll_number_text", (uintptr_t)&thea_ll_number_text},
      {"thea_ll_float_text_f64", (uintptr_t)&thea_ll_float_text_f64},
      {"thea_ll_float_text_f32", (uintptr_t)&thea_ll_float_text_f32},
      {"thea_ll_parse_number", (uintptr_t)&thea_ll_parse_number},
      {"thea_ll_parse_float", (uintptr_t)&thea_ll_parse_float},
      {"thea_ll_list_new", (uintptr_t)&thea_ll_list_new},
      {"thea_ll_list_push", (uintptr_t)&thea_ll_list_push},
      {"thea_ll_list_data", (uintptr_t)&thea_ll_list_data},
      {"thea_ll_list_head", (uintptr_t)&thea_ll_list_head},
      {"thea_ll_list_tail", (uintptr_t)&thea_ll_list_tail},
      {"thea_ll_list_slice", (uintptr_t)&thea_ll_list_slice},
      {"thea_ll_list_concat", (uintptr_t)&thea_ll_list_concat},
      {"thea_ll_list_reverse", (uintptr_t)&thea_ll_list_reverse},
      {"thea_ll_pow_i64", (uintptr_t)&thea_ll_pow_i64},
      /* Host CRT & compiler-rt symbols */
      {"__chkstk", (uintptr_t)&__chkstk},
      {"_fltused", (uintptr_t)&_fltused},
      {"malloc", (uintptr_t)&malloc},
      {"calloc", (uintptr_t)&calloc},
      {"realloc", (uintptr_t)&realloc},
      {"free", (uintptr_t)&free},
      {"memcpy", (uintptr_t)&memcpy},
      {"memmove", (uintptr_t)&memmove},
      {"memset", (uintptr_t)&memset},
      {"memcmp", (uintptr_t)&memcmp},
      {"strlen", (uintptr_t)&strlen},
      {"strcmp", (uintptr_t)&strcmp},
      {"strncmp", (uintptr_t)&strncmp},
      {"abs", (uintptr_t)&abs},
      {"labs", (uintptr_t)&labs},
      {"llabs", (uintptr_t)&llabs},
      {"printf", (uintptr_t)&printf},
      {"fprintf", (uintptr_t)&fprintf},
      {"puts", (uintptr_t)&puts},
      {"fflush", (uintptr_t)&fflush},
      {"exit", (uintptr_t)&exit},
      {"abort", (uintptr_t)&abort},
      {"sqrt", (uintptr_t)(double (*)(double))&sqrt},
      {"sqrtf", (uintptr_t)(float (*)(float))&sqrtf},
      {"floor", (uintptr_t)(double (*)(double))&floor},
      {"floorf", (uintptr_t)(float (*)(float))&floorf},
      {"ceil", (uintptr_t)(double (*)(double))&ceil},
      {"ceilf", (uintptr_t)(float (*)(float))&ceilf},
      {"trunc", (uintptr_t)(double (*)(double))&trunc},
      {"truncf", (uintptr_t)(float (*)(float))&truncf},
      {"round", (uintptr_t)(double (*)(double))&round},
      {"roundf", (uintptr_t)(float (*)(float))&roundf},
      {"fabs", (uintptr_t)(double (*)(double))&fabs},
      {"fabsf", (uintptr_t)(float (*)(float))&fabsf},
      {"fma", (uintptr_t)(double (*)(double, double, double))&fma},
      {"fmaf", (uintptr_t)(float (*)(float, float, float))&fmaf},
      {"pow", (uintptr_t)(double (*)(double, double))&pow},
      {"sin", (uintptr_t)(double (*)(double))&sin},
      {"cos", (uintptr_t)(double (*)(double))&cos},
      {"tan", (uintptr_t)(double (*)(double))&tan},
      {"exp", (uintptr_t)(double (*)(double))&exp},
      {"log", (uintptr_t)(double (*)(double))&log},
      {"atan2", (uintptr_t)(double (*)(double, double))&atan2},
      {"fmod", (uintptr_t)(double (*)(double, double))&fmod},
      {"hypot", (uintptr_t)(double (*)(double, double))&hypot},
  };
  const size_t n = sizeof(entries) / sizeof(entries[0]);
  LLVMOrcCSymbolMapPair pairs[sizeof(entries) / sizeof(entries[0])];
  for (size_t i = 0; i < n; ++i) {
    pairs[i].Name = api->LLJITMangleAndIntern(jit, entries[i].name);
    pairs[i].Sym.Address = (LLVMOrcExecutorAddress)entries[i].addr;
    pairs[i].Sym.Flags.GenericFlags = LLVMJITSymbolGenericFlagsExported;
    pairs[i].Sym.Flags.TargetFlags = 0;
  }
  LLVMOrcMaterializationUnitRef mu = api->AbsoluteSymbols(pairs, n);
  LLVMErrorRef err = api->JITDylibDefine(jd, mu);
  if (err) fail_llvm_error(api, "LLVMOrcJITDylibDefine(host_crt)", err);
}

/* Strip dead `internal`/`private` runtime helpers & unused external
 * declarations before PassBuilder / LLJIT touches the module (<0.05 ms,
 * eliminates dozens of unused inline helpers & runtime declares). */
static uint32_t strip_unused_functions(const LlvmApi *api, LLVMModuleRef mod) {
  uint32_t total_removed = 0;
  for (int pass = 0; pass < 4; ++pass) {
    uint32_t removed = 0;
    LLVMValueRef fn = api->GetFirstFunction(mod);
    while (fn) {
      LLVMValueRef next = api->GetNextFunction(fn);
      LLVMLinkage link = api->GetLinkage(fn);
      bool can_delete =
          (api->GetFirstUse(fn) == NULL) &&
          (api->IsDeclaration(fn) || link == LLVMInternalLinkage || link == LLVMPrivateLinkage);
      if (can_delete) {
        api->DeleteFunction(fn);
        removed++;
      }
      fn = next;
    }
    total_removed += removed;
    if (removed == 0) break;
  }
  return total_removed;
}

/* ============================================================================
 * Path resolution & Windows CreateProcess command-line quoting
 * ============================================================================ */

static void resolve_default_paths(char *compiler_out, size_t c_sz,
                                  char *library_out, size_t l_sz) {
  char exe_path[4096];
  DWORD n = GetModuleFileNameA(NULL, exe_path, (DWORD)sizeof(exe_path));
  if (n > 0 && n < (DWORD)sizeof(exe_path)) {
    char *slash = strrchr(exe_path, '\\');
    char *fslash = strrchr(exe_path, '/');
    if (fslash && (!slash || fslash > slash)) slash = fslash;
    if (slash) *slash = '\0';
    snprintf(compiler_out, c_sz, "%s\\thea-compiler.exe", exe_path);
    if (!file_exists(compiler_out)) {
      snprintf(compiler_out, c_sz, "build\\win\\thea-compiler.exe");
    }
    const char *env_lib = getenv("THEA_LIBRARY_ROOT");
    if (env_lib && *env_lib) {
      snprintf(library_out, l_sz, "%s", env_lib);
    } else {
      snprintf(library_out, l_sz, "%s\\..\\..\\library", exe_path);
      if (!dir_exists(library_out)) {
        snprintf(library_out, l_sz, "library");
      }
    }
  } else {
    snprintf(compiler_out, c_sz, "build\\win\\thea-compiler.exe");
    const char *env_lib = getenv("THEA_LIBRARY_ROOT");
    snprintf(library_out, l_sz, "%s", (env_lib && *env_lib) ? env_lib : "library");
  }
}

static bool append_quoted_arg(char *dst, size_t cap, size_t *pos, const char *arg) {
  bool need_quote = (*arg == '\0');
  for (const char *p = arg; *p; ++p) {
    if (*p == ' ' || *p == '\t' || *p == '"') {
      need_quote = true;
      break;
    }
  }
  if (*pos > 0) {
    if (*pos + 1 >= cap) return false;
    dst[(*pos)++] = ' ';
  }
  if (!need_quote) {
    size_t len = strlen(arg);
    if (*pos + len >= cap) return false;
    memcpy(dst + *pos, arg, len);
    *pos += len;
    dst[*pos] = '\0';
    return true;
  }
  if (*pos + 1 >= cap) return false;
  dst[(*pos)++] = '"';
  size_t backslashes = 0;
  for (const char *p = arg; *p; ++p) {
    if (*p == '\\') {
      backslashes++;
    } else if (*p == '"') {
      size_t emit = backslashes * 2 + 1;
      if (*pos + emit + 1 >= cap) return false;
      for (size_t i = 0; i < emit; ++i) dst[(*pos)++] = '\\';
      dst[(*pos)++] = '"';
      backslashes = 0;
    } else {
      if (*pos + backslashes + 2 >= cap) return false;
      for (size_t i = 0; i < backslashes; ++i) dst[(*pos)++] = '\\';
      dst[(*pos)++] = *p;
      backslashes = 0;
    }
  }
  if (*pos + backslashes * 2 + 2 >= cap) return false;
  for (size_t i = 0; i < backslashes * 2; ++i) dst[(*pos)++] = '\\';
  dst[(*pos)++] = '"';
  dst[*pos] = '\0';
  return true;
}

/* ============================================================================
 * Async anonymous Win32 pipe reader thread (drains IR into RAM concurrently)
 * ============================================================================ */

typedef struct {
  HANDLE hRead;
  char *data;
  size_t len;
  size_t cap;
  DWORD error;
  double t_done_ms;
} PipeReaderCtx;

static DWORD WINAPI pipe_reader_thread(LPVOID param) {
  PipeReaderCtx *ctx = (PipeReaderCtx *)param;
  size_t cap = 131072u;
  char *buf = (char *)malloc(cap);
  if (!buf) {
    ctx->error = ERROR_OUTOFMEMORY;
    CloseHandle(ctx->hRead);
    return 1;
  }
  size_t len = 0;
  for (;;) {
    if (cap - len < 32768u) {
      size_t new_cap = cap * 2u;
      char *nb = (char *)realloc(buf, new_cap);
      if (!nb) {
        free(buf);
        ctx->error = ERROR_OUTOFMEMORY;
        CloseHandle(ctx->hRead);
        return 1;
      }
      buf = nb;
      cap = new_cap;
    }
    DWORD got = 0;
    DWORD to_read = (DWORD)((cap - len - 1u) > 0x100000u ? 0x100000u : (cap - len - 1u));
    BOOL ok = ReadFile(ctx->hRead, buf + len, to_read, &got, NULL);
    if (!ok) {
      DWORD err = GetLastError();
      if (err == ERROR_BROKEN_PIPE || err == ERROR_HANDLE_EOF) {
        break;
      }
      free(buf);
      ctx->error = err;
      CloseHandle(ctx->hRead);
      return 1;
    }
    if (got == 0) break;
    len += (size_t)got;
  }
  buf[len] = '\0';
  CloseHandle(ctx->hRead);
  ctx->data = buf;
  ctx->len = len;
  ctx->cap = cap;
  ctx->error = 0;
  ctx->t_done_ms = now_ms();
  return 0;
}

static void print_usage(void) {
  fprintf(stderr,
          "usage: thea-fast-win [run] [--dev|--O0|--O1|--O2|--O3|--debug|--release] [--timing]\n"
          "                     [--compiler <path>] [--library <dir>]\n"
          "                     <file.th> [program-args...]\n");
}

typedef enum {
  TIER_O0 = 0,
  TIER_DEV = 10, /* Ultra-fast dev tier: dead-strip + light SSA passes + FastISel */
  TIER_O1 = 1,
  TIER_O2 = 2,
  TIER_O3 = 3
} OptTier;

typedef int (*TheaEntryFn)(int, char **);

int main(int argc, char **argv) {
  double t_start = now_ms();
  /* Nudge Windows Thread Director toward Golden Cove P-cores on hybrid CPUs. */
  (void)SetPriorityClass(GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS);

  OptTier tier = TIER_O3;
  bool show_timing = false;
  char compiler_path[4096];
  char library_path[4096];
  resolve_default_paths(compiler_path, sizeof(compiler_path), library_path, sizeof(library_path));

  int argi = 1;
  if (argi < argc && strcmp(argv[argi], "run") == 0) {
    argi++;
  }
  while (argi < argc && argv[argi][0] == '-') {
    const char *a = argv[argi];
    if (strcmp(a, "-h") == 0 || strcmp(a, "--help") == 0) {
      print_usage();
      return 0;
    } else if (strcmp(a, "--dev") == 0) {
      tier = TIER_DEV;
    } else if (strcmp(a, "-O0") == 0 || strcmp(a, "--O0") == 0 || strcmp(a, "--debug") == 0) {
      tier = TIER_O0;
    } else if (strcmp(a, "-O1") == 0 || strcmp(a, "--O1") == 0) {
      tier = TIER_O1;
    } else if (strcmp(a, "-O2") == 0 || strcmp(a, "--O2") == 0) {
      tier = TIER_O2;
    } else if (strcmp(a, "-O3") == 0 || strcmp(a, "--O3") == 0 || strcmp(a, "--release") == 0) {
      tier = TIER_O3;
    } else if (strcmp(a, "--timing") == 0) {
      show_timing = true;
    } else if (strcmp(a, "--compiler") == 0 && argi + 1 < argc) {
      snprintf(compiler_path, sizeof(compiler_path), "%s", argv[++argi]);
    } else if (strcmp(a, "--library") == 0 && argi + 1 < argc) {
      snprintf(library_path, sizeof(library_path), "%s", argv[++argi]);
    } else if (strcmp(a, "--") == 0) {
      argi++;
      break;
    } else {
      fprintf(stderr, "thea-fast-win: unknown option '%s'\n", a);
      print_usage();
      return 2;
    }
    argi++;
  }

  if (argi >= argc) {
    print_usage();
    return 2;
  }

  const char *source_path = argv[argi];
  int prog_argc = argc - argi;
  char **prog_argv = &argv[argi];

  if (!file_exists(compiler_path)) {
    fprintf(stderr, "thea-fast-win: compiler not found at %s (run `python tools/build_windows.py`)\n",
            compiler_path);
    return 1;
  }

  /* -------------------------------------------------------------------------
   * Phase 1: IMMEDIATELY create anonymous Win32 pipe + async reader thread and
   *          spawn `thea-compiler.exe` writing LLVM IR straight into the pipe
   *          (`\\.\thea-fd\<handle>`) BEFORE loading `LLVM-C.dll`!
   * ------------------------------------------------------------------------- */
  SECURITY_ATTRIBUTES sa;
  memset(&sa, 0, sizeof(sa));
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;

  HANDLE hRead = NULL, hWrite = NULL;
  if (!CreatePipe(&hRead, &hWrite, &sa, 1u << 20)) {
    fprintf(stderr, "thea-fast-win: CreatePipe failed (%lu)\n", (unsigned long)GetLastError());
    return 1;
  }
  SetHandleInformation(hRead, HANDLE_FLAG_INHERIT, 0);

  PipeReaderCtx reader_ctx;
  memset(&reader_ctx, 0, sizeof(reader_ctx));
  reader_ctx.hRead = hRead;
  HANDLE hReaderThread = CreateThread(NULL, 0, pipe_reader_thread, &reader_ctx, 0, NULL);
  if (!hReaderThread) {
    CloseHandle(hRead);
    CloseHandle(hWrite);
    fprintf(stderr, "thea-fast-win: CreateThread failed (%lu)\n", (unsigned long)GetLastError());
    return 1;
  }

  char pipe_handle_path[64];
  snprintf(pipe_handle_path, sizeof(pipe_handle_path), "\\\\.\\thea-fd\\%llu",
           (unsigned long long)(uintptr_t)hWrite);
  const char *thea_opt = (tier == TIER_O0) ? "none" : "speed";

  char cmdline[16384];
  size_t cmdpos = 0;
  cmdline[0] = '\0';
  const char *child_args[] = {
      compiler_path,
      "llvm",
      source_path,
      pipe_handle_path,
      library_path,
      "x86_64-pc-windows-msvc",
      thea_opt,
      "none",
  };
  for (size_t i = 0; i < sizeof(child_args) / sizeof(child_args[0]); ++i) {
    if (!append_quoted_arg(cmdline, sizeof(cmdline), &cmdpos, child_args[i])) {
      CloseHandle(hWrite);
      WaitForSingleObject(hReaderThread, INFINITE);
      CloseHandle(hReaderThread);
      fprintf(stderr, "thea-fast-win: command line too long\n");
      return 1;
    }
  }

  STARTUPINFOA si;
  PROCESS_INFORMATION pi;
  memset(&si, 0, sizeof(si));
  memset(&pi, 0, sizeof(pi));
  si.cb = sizeof(si);

  double t_spawn = now_ms();
  BOOL spawned = CreateProcessA(
      compiler_path, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
  CloseHandle(hWrite);
  if (!spawned) {
    DWORD err = GetLastError();
    WaitForSingleObject(hReaderThread, INFINITE);
    CloseHandle(hReaderThread);
    free(reader_ctx.data);
    fprintf(stderr, "thea-fast-win: CreateProcessA(%s) failed (%lu)\n",
            compiler_path, (unsigned long)err);
    return 1;
  }
  CloseHandle(pi.hThread);

  /* -------------------------------------------------------------------------
   * Phase 2: OVERLAP `LoadLibraryA(LLVM-C.dll)` + native x86-64 TargetMachine
   *          + OrcV2 LLJIT initialization on the main thread while
   *          `thea-compiler.exe` emits IR and `pipe_reader_thread` drains RAM!
   * ------------------------------------------------------------------------- */
  double t_llvm_init0 = now_ms();
  LlvmApi llvm;
  llvm_api_load(&llvm);
  llvm.InitX86TargetInfo();
  llvm.InitX86Target();
  llvm.InitX86TargetMC();
  llvm.InitX86AsmPrinter();

  char *triple = llvm.GetDefaultTargetTriple();
  char *cpu = llvm.GetHostCPUName();
  char *features = llvm.GetHostCPUFeatures();

  LLVMTargetRef target = NULL;
  char *target_err = NULL;
  if (llvm.GetTargetFromTriple(triple, &target, &target_err) != 0) {
    fprintf(stderr, "thea-fast-win: target lookup failed: %s\n", target_err ? target_err : "");
    llvm.DisposeMessage(target_err);
    return 1;
  }

  LLVMCodeGenOptLevel cg_opt =
      (tier == TIER_O0 || tier == TIER_DEV) ? LLVMCodeGenLevelNone
      : (tier == TIER_O1)                   ? LLVMCodeGenLevelLess
      : (tier == TIER_O2)                   ? LLVMCodeGenLevelDefault
                                            : LLVMCodeGenLevelAggressive;

  LLVMTargetMachineRef opt_tm = llvm.CreateTargetMachine(
      target, triple, cpu, features, cg_opt, LLVMRelocDefault, LLVMCodeModelSmall);
  LLVMTargetMachineRef jit_tm = llvm.CreateTargetMachine(
      target, triple, cpu, features, cg_opt, LLVMRelocDefault, LLVMCodeModelSmall);

  LLVMOrcJITTargetMachineBuilderRef jtmb = llvm.JTMBFromTM(jit_tm);
  LLVMOrcLLJITBuilderRef builder = llvm.CreateLLJITBuilder();
  llvm.LLJITBuilderSetJTMB(builder, jtmb);

  LLVMOrcLLJITRef jit = NULL;
  LLVMErrorRef err = llvm.CreateLLJIT(&jit, builder);
  if (err) fail_llvm_error(&llvm, "LLVMOrcCreateLLJIT", err);

  LLVMOrcJITDylibRef main_jd = llvm.LLJITGetMainJITDylib(jit);
  register_host_crt_symbols(&llvm, jit, main_jd);

  LLVMOrcDefinitionGeneratorRef proc_gen = NULL;
  err = llvm.CreateDLSGForProcess(&proc_gen, llvm.LLJITGetGlobalPrefix(jit), NULL, NULL);
  if (err) fail_llvm_error(&llvm, "CreateDynamicLibrarySearchGeneratorForProcess", err);
  llvm.JITDylibAddGenerator(main_jd, proc_gen);
  double t_llvm_init1 = now_ms();

  /* -------------------------------------------------------------------------
   * Phase 3: Join async pipe reader thread (IR is already in RAM!).
   *          If compiler failed (empty IR), reap child & propagate exit code.
   * ------------------------------------------------------------------------- */
  WaitForSingleObject(hReaderThread, INFINITE);
  CloseHandle(hReaderThread);
  double t_ir_ready = now_ms();

  if (reader_ctx.error != 0 || reader_ctx.len == 0) {
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD child_rc = 1;
    GetExitCodeProcess(pi.hProcess, &child_rc);
    CloseHandle(pi.hProcess);
    free(reader_ctx.data);
    if (reader_ctx.error != 0) {
      fprintf(stderr, "thea-fast-win: pipe read failed (%lu)\n", (unsigned long)reader_ctx.error);
    }
    return child_rc != 0 ? (int)child_rc : 1;
  }

  /* -------------------------------------------------------------------------
   * Phase 4: Parse IR from RAM -> LLVM 23 New Pass Manager -> OrcV2 LLJIT.
   * ------------------------------------------------------------------------- */
  double t_parse0 = now_ms();
  LLVMContextRef ctx = llvm.ContextCreate();
  LLVMMemoryBufferRef mem_buf = llvm.CreateMemoryBufferWithMemoryRange(
      reader_ctx.data, reader_ctx.len, source_path, 1);

  LLVMModuleRef mod = NULL;
  char *parse_err = NULL;
  if (llvm.ParseIRInContext(ctx, mem_buf, &mod, &parse_err) != 0) {
    fprintf(stderr, "thea-fast-win: LLVM IR parse error:\n%s\n", parse_err ? parse_err : "");
    llvm.DisposeMessage(parse_err);
    free(reader_ctx.data);
    CloseHandle(pi.hProcess);
    return 1;
  }
  free(reader_ctx.data);

  llvm.SetTarget(mod, triple);
  LLVMTargetDataRef td = llvm.CreateTargetDataLayout(opt_tm);
  llvm.SetModuleDataLayout(mod, td);
  llvm.DisposeTargetData(td);

  LLVMValueRef main_fn = llvm.GetNamedFunction(mod, "main");
  if (!main_fn) {
    fprintf(stderr, "thea-fast-win: compiled module has no @main entry point\n");
    CloseHandle(pi.hProcess);
    return 1;
  }
  llvm.SetValueName2(main_fn, "__thea_jit_entry", 16);
  uint32_t stripped = strip_unused_functions(&llvm, mod);
  double t_parse1 = now_ms();

  double t_opt0 = now_ms();
  if (tier != TIER_O0) {
    const char *passes =
        (tier == TIER_DEV)  ? "function(mem2reg,early-cse,simplifycfg)"
        : (tier == TIER_O1) ? "default<O1>"
        : (tier == TIER_O2) ? "default<O2>"
                            : "default<O3>";
    LLVMPassBuilderOptionsRef pb_opts = llvm.CreatePassBuilderOptions();
    if (tier != TIER_DEV) {
      llvm.PBSetLoopVectorization(pb_opts, 1);
      llvm.PBSetSLPVectorization(pb_opts, 1);
      llvm.PBSetLoopUnrolling(pb_opts, 1);
      llvm.PBSetLoopInterleaving(pb_opts, 1);
    }
    err = llvm.RunPasses(mod, passes, opt_tm, pb_opts);
    llvm.DisposePassBuilderOptions(pb_opts);
    if (err) fail_llvm_error(&llvm, "LLVMRunPasses", err);
  }
  double t_opt1 = now_ms();

  double t_jit0 = now_ms();
  LLVMOrcThreadSafeContextRef tsc = llvm.CreateTSCFromCtx(ctx);
  LLVMOrcThreadSafeModuleRef tsm = llvm.CreateTSM(mod, tsc);
  llvm.DisposeTSC(tsc);

  err = llvm.LLJITAddModule(jit, main_jd, tsm);
  if (err) fail_llvm_error(&llvm, "LLVMOrcLLJITAddLLVMIRModule", err);

  LLVMOrcExecutorAddress entry_addr = 0;
  err = llvm.LLJITLookup(jit, &entry_addr, "__thea_jit_entry");
  if (err) fail_llvm_error(&llvm, "LLVMOrcLLJITLookup(__thea_jit_entry)", err);
  double t_jit1 = now_ms();

  /* Confirm child compiler exited cleanly before launching JIT entry */
  WaitForSingleObject(pi.hProcess, INFINITE);
  DWORD child_rc = 0;
  GetExitCodeProcess(pi.hProcess, &child_rc);
  CloseHandle(pi.hProcess);
  if (child_rc != 0) {
    return (int)child_rc;
  }

  /* -------------------------------------------------------------------------
   * Phase 5: Execute JIT'd native x86-64 machine code directly in-process!
   * ------------------------------------------------------------------------- */
  TheaEntryFn entry = (TheaEntryFn)(uintptr_t)entry_addr;
  double t_exec0 = now_ms();
  int prog_rc = entry(prog_argc, prog_argv);
  fflush(NULL);
  double t_exec1 = now_ms();

  if (show_timing) {
    const char *tier_name =
        (tier == TIER_DEV)  ? "dev"
        : (tier == TIER_O0) ? "O0"
        : (tier == TIER_O1) ? "O1"
        : (tier == TIER_O2) ? "O2"
                            : "O3";
    fprintf(stderr,
            "[thea-fast-win:%s] compile=%.2fms (ir+dll_overlapped=%.2fms [dll+llvm_init=%.2fms ir_pipe=%.2fms] "
            "parse+strip(%u)=%.2fms opt_%s=%.2fms jit=%.2fms) exec=%.2fms total=%.2fms\n",
            tier_name,
            t_jit1 - t_start,
            t_ir_ready - t_spawn,
            t_llvm_init1 - t_llvm_init0,
            reader_ctx.t_done_ms - t_spawn,
            stripped,
            t_parse1 - t_parse0,
            tier_name,
            t_opt1 - t_opt0,
            t_jit1 - t_jit0,
            t_exec1 - t_exec0,
            t_exec1 - t_start);
    fflush(stderr);
  }

  /* Skip LLVM-C.dll C++/ORC teardown latency on single-shot exit (all stdio
   * streams flushed above; OS kernel reclaims all mappings immediately). */
  TerminateProcess(GetCurrentProcess(), (UINT)prog_rc);
  return prog_rc;
}
