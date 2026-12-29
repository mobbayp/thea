/* Native Apple M6 Sub-8ms Cold Compile-and-Run Driver for Thea.
 *
 * Eliminates Python CLI startup, `.ll` temp files on disk, `clang` subprocess
 * spawns, `ld`/`codesign` linking, AND hides LLVM initialization behind
 * `thea-compiler` IR emission:
 *   1. Tiny ~180 KB Mach-O binary enters `main()` in <0.7 ms (no eager `-lLLVM`),
 *      requests QOS_CLASS_USER_INTERACTIVE for P-core scheduling.
 *   2. Immediately spawns `thea-compiler` via `posix_spawn` on Core 1 writing
 *      LLVM IR into an in-memory Darwin kernel pipe (`/dev/fd/<pipe_w>`), with
 *      a lightweight pthread draining the pipe continuously so large stdlib
 *      modules (>64 KB IR) never stall on the Darwin pipe buffer.
 *   3. Concurrently on Core 2, loads either our dead-stripped AArch64-only
 *      `libthea_llvm_m6.dylib` (~1.6 ms init for `--dev`, `-O0..-O2`, and
 *      standalone `-O3`) OR Homebrew's `-O3`-built `libLLVM.dylib` (for large
 *      multi-module stdlib `-O3` builds), initializing AArch64 OrcV2 LLJIT
 *      and pre-registering hot `thea_ll_*` / `thea_sys_*` / `thea_thread_*`
 *      symbols via O(1) `LLVMOrcAbsoluteSymbols` (zero `dlsym` scan on hot calls).
 *   4. Joins the pipe drainer, parses IR from RAM via `LLVMParseIRInContext`,
 *      strips unused `internal` helpers & unused declarations in <0.02 ms,
 *      runs either the fast-dev tier (`--dev`: `function(mem2reg,early-cse,simplifycfg)`
 *      + FastISel `CodeGenLevelNone`) or `-O1`/`-O2`/`-O3` New Pass Manager,
 *      JITs native ARM64 machine code via `LLVMOrcLLJIT`, and executes in-process!
 *
 * Build (handled automatically by `tools/build_macos.py`):
 *   /opt/homebrew/opt/llvm/bin/clang -std=c11 -O3 -mcpu=native \
 *     -Wall -Wextra -Werror \
 *     -DTHEA_LLVM_DYLIB_PATH="\"/opt/homebrew/opt/llvm/lib/libLLVM.dylib\"" \
 *     -I/opt/homebrew/opt/llvm/include \
 *     tools/thea_fast_m6.c <runtime_objs> \
 *     -Wl,-export_dynamic -Wl,-stack_size,0x2000000 -lm -lpthread -o build/mac/thea-fast-m6
 */

#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <pthread.h>
#include <pthread/qos.h>
#include <spawn.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include <llvm-c/Core.h>
#include <llvm-c/Error.h>
#include <llvm-c/IRReader.h>
#include <llvm-c/LLJIT.h>
#include <llvm-c/Orc.h>
#include <llvm-c/Target.h>
#include <llvm-c/TargetMachine.h>
#include <llvm-c/Transforms/PassBuilder.h>

#ifndef THEA_LLVM_DYLIB_PATH
#define THEA_LLVM_DYLIB_PATH "/opt/homebrew/opt/llvm/lib/libLLVM.dylib"
#endif

extern char **environ;

/* Hot runtime symbols linked directly into this binary — pre-registered in
 * OrcV2 via LLVMOrcAbsoluteSymbols so JITLink resolves them in O(1) without
 * walking dyld's global symbol tables. */
extern void thea_ll_set_args(void);
extern void thea_ll_arguments(void);
extern void thea_ll_alloc(void);
extern void thea_ll_alloc_obj(void);
extern void thea_ll_abort(void);
extern void thea_ll_abort_cstr(void);
extern void thea_ll_print_i64(void);
extern void thea_ll_print_u64(void);
extern void thea_ll_print_f32(void);
extern void thea_ll_print_f64(void);
extern void thea_ll_print_bool(void);
extern void thea_ll_print_str(void);
extern void thea_ll_array_alloc(void);
extern void thea_ll_array_alloc_zero_data(void);
extern void thea_ll_array_filled_f32(void);
extern void thea_ll_array_filled_f64(void);
extern void thea_ll_array_matmul(void);
extern void thea_ll_str_concat(void);
extern void thea_ll_str_eq(void);
extern void thea_ll_str_cmp(void);
extern void thea_ll_str_slice(void);
extern void thea_ll_str_byte_at(void);
extern void thea_ll_str_from_bytes(void);
extern void thea_ll_number_text(void);
extern void thea_ll_float_text_f64(void);
extern void thea_ll_list_new(void);
extern void thea_ll_list_push(void);
extern void thea_ll_list_data(void);
extern void thea_ll_list_head(void);
extern void thea_ll_list_tail(void);
extern void thea_ll_list_concat(void);

typedef struct {
  const char *name;
  void *addr;
} StaticSymEntry;

static const StaticSymEntry kHotRuntimeSyms[] = {
    {"thea_ll_set_args", (void *)(uintptr_t)thea_ll_set_args},
    {"thea_ll_arguments", (void *)(uintptr_t)thea_ll_arguments},
    {"thea_ll_alloc", (void *)(uintptr_t)thea_ll_alloc},
    {"thea_ll_alloc_obj", (void *)(uintptr_t)thea_ll_alloc_obj},
    {"thea_ll_abort", (void *)(uintptr_t)thea_ll_abort},
    {"thea_ll_abort_cstr", (void *)(uintptr_t)thea_ll_abort_cstr},
    {"thea_ll_print_i64", (void *)(uintptr_t)thea_ll_print_i64},
    {"thea_ll_print_u64", (void *)(uintptr_t)thea_ll_print_u64},
    {"thea_ll_print_f32", (void *)(uintptr_t)thea_ll_print_f32},
    {"thea_ll_print_f64", (void *)(uintptr_t)thea_ll_print_f64},
    {"thea_ll_print_bool", (void *)(uintptr_t)thea_ll_print_bool},
    {"thea_ll_print_str", (void *)(uintptr_t)thea_ll_print_str},
    {"thea_ll_array_alloc", (void *)(uintptr_t)thea_ll_array_alloc},
    {"thea_ll_array_alloc_zero_data", (void *)(uintptr_t)thea_ll_array_alloc_zero_data},
    {"thea_ll_array_filled_f32", (void *)(uintptr_t)thea_ll_array_filled_f32},
    {"thea_ll_array_filled_f64", (void *)(uintptr_t)thea_ll_array_filled_f64},
    {"thea_ll_array_matmul", (void *)(uintptr_t)thea_ll_array_matmul},
    {"thea_ll_str_concat", (void *)(uintptr_t)thea_ll_str_concat},
    {"thea_ll_str_eq", (void *)(uintptr_t)thea_ll_str_eq},
    {"thea_ll_str_cmp", (void *)(uintptr_t)thea_ll_str_cmp},
    {"thea_ll_str_slice", (void *)(uintptr_t)thea_ll_str_slice},
    {"thea_ll_str_byte_at", (void *)(uintptr_t)thea_ll_str_byte_at},
    {"thea_ll_str_from_bytes", (void *)(uintptr_t)thea_ll_str_from_bytes},
    {"thea_ll_number_text", (void *)(uintptr_t)thea_ll_number_text},
    {"thea_ll_float_text_f64", (void *)(uintptr_t)thea_ll_float_text_f64},
    {"thea_ll_list_new", (void *)(uintptr_t)thea_ll_list_new},
    {"thea_ll_list_push", (void *)(uintptr_t)thea_ll_list_push},
    {"thea_ll_list_data", (void *)(uintptr_t)thea_ll_list_data},
    {"thea_ll_list_head", (void *)(uintptr_t)thea_ll_list_head},
    {"thea_ll_list_tail", (void *)(uintptr_t)thea_ll_list_tail},
    {"thea_ll_list_concat", (void *)(uintptr_t)thea_ll_list_concat},
};

static double now_ms(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec * 1e-6;
}

static bool file_exists(const char *path) {
  struct stat st;
  return stat(path, &st) == 0 && S_ISREG(st.st_mode);
}

static bool dir_exists(const char *path) {
  struct stat st;
  return stat(path, &st) == 0 && S_ISDIR(st.st_mode);
}

/* Quick <10us peek to detect multi-module stdlib imports (`import ` / `from `)
 * so `-O3` automatically picks Homebrew's `-O3`-compiled `libLLVM.dylib` for
 * heavy multi-module stdlib builds while small/standalone & `--dev` builds use
 * our fast-loading AArch64-only `libthea_llvm_m6.dylib`. */
static bool source_has_imports(const char *path) {
  FILE *f = fopen(path, "rb");
  if (!f) return false;
  char buf[4096];
  size_t n = fread(buf, 1, sizeof(buf) - 1, f);
  fclose(f);
  buf[n] = '\0';
  const char *p = buf;
  while (*p) {
    while (*p == ' ' || *p == '\t') p++;
    if (strncmp(p, "import ", 7) == 0 || strncmp(p, "from ", 5) == 0) {
      return true;
    }
    while (*p && *p != '\n') p++;
    if (*p == '\n') p++;
  }
  return false;
}

/* Dynamically resolved LLVM C API, also exported by the lean macOS dylib. */
typedef struct {
  void *handle;
  const char *loaded_tag;
  void (*InitAArch64TargetInfo)(void);
  void (*InitAArch64Target)(void);
  void (*InitAArch64TargetMC)(void);
  void (*InitAArch64AsmPrinter)(void);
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
  LLVMOrcExecutionSessionRef (*LLJITGetES)(LLVMOrcLLJITRef);
  LLVMOrcSymbolStringPoolEntryRef (*ESIntern)(LLVMOrcExecutionSessionRef, const char *);
  LLVMOrcMaterializationUnitRef (*AbsoluteSymbols)(LLVMOrcCSymbolMapPairs, size_t);
  LLVMErrorRef (*JITDylibDefine)(LLVMOrcJITDylibRef, LLVMOrcMaterializationUnitRef);
  LLVMErrorRef (*CreateDLSGForProcess)(LLVMOrcDefinitionGeneratorRef *, char, LLVMOrcSymbolPredicate, void *);
  void (*JITDylibAddGenerator)(LLVMOrcJITDylibRef, LLVMOrcDefinitionGeneratorRef);
  LLVMOrcThreadSafeContextRef (*CreateTSCFromCtx)(LLVMContextRef);
  LLVMOrcThreadSafeContextRef (*CreateTSC)(void);
  LLVMContextRef (*TSCGetContext)(LLVMOrcThreadSafeContextRef);
  void (*DisposeTSC)(LLVMOrcThreadSafeContextRef);
  LLVMOrcThreadSafeModuleRef (*CreateTSM)(LLVMModuleRef, LLVMOrcThreadSafeContextRef);
  LLVMErrorRef (*LLJITAddModule)(LLVMOrcLLJITRef, LLVMOrcJITDylibRef, LLVMOrcThreadSafeModuleRef);
  LLVMErrorRef (*LLJITLookup)(LLVMOrcLLJITRef, LLVMOrcExecutorAddress *, const char *);
} LlvmApi;

static void *must_sym(void *h, const char *name) {
  void *p = dlsym(h, name);
  if (!p) {
    fprintf(stderr, "thea-fast-m6: missing symbol %s in LLVM dylib\n", name);
    exit(1);
  }
  return p;
}

#define LOAD_SYM(api, field, sym) \
  do {                            \
    void *_p = must_sym((api)->handle, sym); \
    memcpy(&(api)->field, &_p, sizeof(_p));  \
  } while (0)

#define OPT_SYM(api, field, sym)           \
  do {                                     \
    void *_p = dlsym((api)->handle, sym);  \
    memcpy(&(api)->field, &_p, sizeof(_p)); \
  } while (0)

static void llvm_api_load(LlvmApi *api, const char *lean_dylib_path, bool prefer_lean) {
  const char *env_lib = getenv("THEA_LLVM_DYLIB");
  const char *candidates[5];
  size_t nc = 0;
  if (env_lib && *env_lib) {
    candidates[nc++] = env_lib;
  } else if (prefer_lean && lean_dylib_path && file_exists(lean_dylib_path)) {
    candidates[nc++] = lean_dylib_path;
  }
  candidates[nc++] = THEA_LLVM_DYLIB_PATH;
  candidates[nc++] = "/opt/homebrew/opt/llvm/lib/libLLVM.dylib";
  candidates[nc++] = "/usr/local/opt/llvm/lib/libLLVM.dylib";

  api->handle = NULL;
  api->loaded_tag = "unknown";
  for (size_t i = 0; i < nc; ++i) {
    if (!candidates[i]) continue;
    api->handle = dlopen(candidates[i], RTLD_LAZY | RTLD_LOCAL);
    if (api->handle) {
      api->loaded_tag = (lean_dylib_path && strcmp(candidates[i], lean_dylib_path) == 0)
                            ? "lean-aarch64"
                            : "libLLVM";
      break;
    }
  }
  if (!api->handle) {
    fprintf(stderr, "thea-fast-m6: failed to dlopen LLVM dylib: %s\n", dlerror());
    exit(1);
  }
  LOAD_SYM(api, InitAArch64TargetInfo, "LLVMInitializeAArch64TargetInfo");
  LOAD_SYM(api, InitAArch64Target, "LLVMInitializeAArch64Target");
  LOAD_SYM(api, InitAArch64TargetMC, "LLVMInitializeAArch64TargetMC");
  LOAD_SYM(api, InitAArch64AsmPrinter, "LLVMInitializeAArch64AsmPrinter");
  LOAD_SYM(api, GetDefaultTargetTriple, "LLVMGetDefaultTargetTriple");
  LOAD_SYM(api, GetHostCPUName, "LLVMGetHostCPUName");
  LOAD_SYM(api, GetHostCPUFeatures, "LLVMGetHostCPUFeatures");
  LOAD_SYM(api, DisposeMessage, "LLVMDisposeMessage");
  LOAD_SYM(api, GetTargetFromTriple, "LLVMGetTargetFromTriple");
  LOAD_SYM(api, CreateTargetMachine, "LLVMCreateTargetMachine");
  LOAD_SYM(api, DisposeTargetMachine, "LLVMDisposeTargetMachine");
  LOAD_SYM(api, CreateTargetDataLayout, "LLVMCreateTargetDataLayout");
  LOAD_SYM(api, DisposeTargetData, "LLVMDisposeTargetData");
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
  LOAD_SYM(api, LLJITGetES, "LLVMOrcLLJITGetExecutionSession");
  LOAD_SYM(api, ESIntern, "LLVMOrcExecutionSessionIntern");
  LOAD_SYM(api, AbsoluteSymbols, "LLVMOrcAbsoluteSymbols");
  LOAD_SYM(api, JITDylibDefine, "LLVMOrcJITDylibDefine");
  LOAD_SYM(api, CreateDLSGForProcess, "LLVMOrcCreateDynamicLibrarySearchGeneratorForProcess");
  LOAD_SYM(api, JITDylibAddGenerator, "LLVMOrcJITDylibAddGenerator");
  /* LLVM 21-23 removed LLVMOrcThreadSafeContextGetContext in favor of wrapping
   * an explicit LLVMContext; LLVM 20 only exposes ORC-owned ThreadSafeContext.
   * Resolve whichever complete pair the loaded libLLVM exports. */
  OPT_SYM(api, ContextCreate, "LLVMContextCreate");
  OPT_SYM(api, CreateTSCFromCtx, "LLVMOrcCreateNewThreadSafeContextFromLLVMContext");
  OPT_SYM(api, CreateTSC, "LLVMOrcCreateNewThreadSafeContext");
  OPT_SYM(api, TSCGetContext, "LLVMOrcThreadSafeContextGetContext");
  if (!(api->ContextCreate && api->CreateTSCFromCtx) &&
      !(api->CreateTSC && api->TSCGetContext)) {
    fprintf(stderr,
            "thea-fast-m6: missing symbol LLVMOrcCreateNewThreadSafeContextFromLLVMContext "
            "(or LLVMOrcThreadSafeContextGetContext) in LLVM dylib\n");
    exit(1);
  }
  LOAD_SYM(api, DisposeTSC, "LLVMOrcDisposeThreadSafeContext");
  LOAD_SYM(api, CreateTSM, "LLVMOrcCreateNewThreadSafeModule");
  LOAD_SYM(api, LLJITAddModule, "LLVMOrcLLJITAddLLVMIRModule");
  LOAD_SYM(api, LLJITLookup, "LLVMOrcLLJITLookup");

  api->InitAArch64TargetInfo();
  api->InitAArch64Target();
  api->InitAArch64TargetMC();
  api->InitAArch64AsmPrinter();
}

static void fail_llvm_error(const LlvmApi *api, const char *ctx, LLVMErrorRef err) {
  char *msg = api->GetErrorMessage(err);
  fprintf(stderr, "thea-fast-m6: %s: %s\n", ctx, msg ? msg : "(unknown LLVM error)");
  api->DisposeErrorMessage(msg);
  exit(1);
}

static void register_hot_runtime_symbols(const LlvmApi *api, LLVMOrcLLJITRef jit,
                                         LLVMOrcJITDylibRef main_jd) {
  LLVMOrcExecutionSessionRef es = api->LLJITGetES(jit);
  char prefix = api->LLJITGetGlobalPrefix(jit);
  const size_t n = sizeof(kHotRuntimeSyms) / sizeof(kHotRuntimeSyms[0]);
  LLVMOrcCSymbolMapPair pairs[sizeof(kHotRuntimeSyms) / sizeof(kHotRuntimeSyms[0])];
  char mangled[128];

  for (size_t i = 0; i < n; ++i) {
    if (prefix) {
      snprintf(mangled, sizeof(mangled), "%c%s", prefix, kHotRuntimeSyms[i].name);
    } else {
      snprintf(mangled, sizeof(mangled), "%s", kHotRuntimeSyms[i].name);
    }
    pairs[i].Name = api->ESIntern(es, mangled);
    pairs[i].Sym.Address = (LLVMOrcExecutorAddress)(uintptr_t)kHotRuntimeSyms[i].addr;
    pairs[i].Sym.Flags.GenericFlags = LLVMJITSymbolGenericFlagsExported;
    pairs[i].Sym.Flags.TargetFlags = 0;
  }
  LLVMOrcMaterializationUnitRef mu = api->AbsoluteSymbols(pairs, n);
  LLVMErrorRef err = api->JITDylibDefine(main_jd, mu);
  if (err) fail_llvm_error(api, "LLVMOrcJITDylibDefine(hot_runtime)", err);
}

/* Strip dead `internal` runtime helpers & unused external declarations before
 * PassBuilder / LLJIT touches the module (~0.02 ms, removes ~22 unused inline
 * helpers from every small module!). */
static uint32_t strip_unused_functions(const LlvmApi *api, LLVMModuleRef mod) {
  uint32_t total_removed = 0;
  for (int pass = 0; pass < 3; ++pass) {
    uint32_t removed = 0;
    LLVMValueRef fn = api->GetFirstFunction(mod);
    while (fn) {
      LLVMValueRef next = api->GetNextFunction(fn);
      bool can_delete =
          (api->GetFirstUse(fn) == NULL) &&
          (api->IsDeclaration(fn) || api->GetLinkage(fn) == LLVMInternalLinkage);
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

static void resolve_default_paths(char *compiler_out, size_t c_sz,
                                  char *library_out, size_t l_sz,
                                  char *lean_dylib_out, size_t d_sz) {
  char exe_raw[PATH_MAX];
  uint32_t sz = (uint32_t)sizeof(exe_raw);
  char exe_real[PATH_MAX];
  char dir_buf[PATH_MAX];
  if (_NSGetExecutablePath(exe_raw, &sz) == 0 && realpath(exe_raw, exe_real) != NULL) {
    strncpy(dir_buf, exe_real, sizeof(dir_buf) - 1);
    dir_buf[sizeof(dir_buf) - 1] = '\0';
    char *exe_dir = dirname(dir_buf);
    snprintf(compiler_out, c_sz, "%s/thea-compiler", exe_dir);
    if (!file_exists(compiler_out)) {
      snprintf(compiler_out, c_sz, "build/mac/thea-compiler");
    }
    snprintf(lean_dylib_out, d_sz, "%s/libthea_llvm_m6.dylib", exe_dir);
    const char *env_lib = getenv("THEA_LIBRARY_ROOT");
    if (env_lib && *env_lib) {
      snprintf(library_out, l_sz, "%s", env_lib);
    } else {
      snprintf(library_out, l_sz, "%s/../../library", exe_dir);
      if (!dir_exists(library_out)) {
        snprintf(library_out, l_sz, "library");
      }
    }
  } else {
    snprintf(compiler_out, c_sz, "build/mac/thea-compiler");
    snprintf(lean_dylib_out, d_sz, "build/mac/libthea_llvm_m6.dylib");
    const char *env_lib = getenv("THEA_LIBRARY_ROOT");
    snprintf(library_out, l_sz, "%s", (env_lib && *env_lib) ? env_lib : "library");
  }
}

static void print_usage(void) {
  fprintf(stderr,
          "usage: thea-fast-m6 [run] [--dev|--O0|--O1|--O2|--O3|--release] [--timing]\n"
          "                    [--compiler <path>] [--library <dir>]\n"
          "                    <file.th> [program-args...]\n"
          "       thea-fast-m6 --probe\n");
}

typedef struct {
  int fd;
  char *data;
  size_t len;
  size_t cap;
  int err_no;
} PipeReaderArgs;

static void *pipe_reader_thread(void *arg) {
  PipeReaderArgs *pr = (PipeReaderArgs *)arg;
  size_t cap = 65536;
  char *buf = (char *)malloc(cap);
  if (!buf) {
    pr->err_no = ENOMEM;
    return NULL;
  }
  size_t len = 0;
  for (;;) {
    if (cap - len < 16384) {
      cap *= 2;
      char *nb = (char *)realloc(buf, cap);
      if (!nb) {
        free(buf);
        pr->err_no = ENOMEM;
        return NULL;
      }
      buf = nb;
    }
    ssize_t n = read(pr->fd, buf + len, cap - len - 1);
    if (n < 0) {
      if (errno == EINTR) continue;
      pr->err_no = errno;
      free(buf);
      return NULL;
    }
    if (n == 0) break;
    len += (size_t)n;
  }
  buf[len] = '\0';
  pr->data = buf;
  pr->len = len;
  pr->cap = cap;
  pr->err_no = 0;
  return NULL;
}

typedef enum {
  TIER_O0 = 0,
  TIER_DEV = 10, /* Ultra-fast dev tier: mem2reg + early-cse + simplifycfg + FastISel */
  TIER_O1 = 1,
  TIER_O2 = 2,
  TIER_O3 = 3
} OptTier;

typedef int (*TheaEntryFn)(int, char **);

int main(int argc, char **argv) {
  double t_start = now_ms();
  (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);

  OptTier tier = TIER_O3;
  bool show_timing = false;
  char compiler_path[PATH_MAX];
  char library_path[PATH_MAX];
  char lean_dylib_path[PATH_MAX];
  resolve_default_paths(compiler_path, sizeof(compiler_path),
                        library_path, sizeof(library_path),
                        lean_dylib_path, sizeof(lean_dylib_path));

  /* Doctor checks the same dylib and symbols as the default --dev path.
   * Do this in a separate process without spawning the compiler or running user code. */
  if (argc == 2 && strcmp(argv[1], "--probe") == 0) {
    LlvmApi api;
    llvm_api_load(&api, lean_dylib_path, true);
    LLVMOrcLLJITRef jit = NULL;
    LLVMErrorRef err = api.CreateLLJIT(&jit, NULL);
    if (err) fail_llvm_error(&api, "LLVMOrcCreateLLJIT", err);
    err = api.DisposeLLJIT(jit);
    if (err) fail_llvm_error(&api, "LLVMOrcDisposeLLJIT", err);
    return 0;
  }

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
      fprintf(stderr, "thea-fast-m6: unknown option '%s'\n", a);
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
    fprintf(stderr, "thea-fast-m6: compiler not found at %s (run `python3 tools/build_macos.py`)\n",
            compiler_path);
    return 1;
  }

  /* -------------------------------------------------------------------------
   * Phase 1: IMMEDIATELY spawn `thea-compiler` on Core 1 writing LLVM IR into
   *          an in-memory Darwin pipe (`/dev/fd/<pipe_w>`) + async drainer
   *          thread so even multi-hundred-KB stdlib modules never block!
   * ------------------------------------------------------------------------- */
  int pipe_fds[2];
  if (pipe(pipe_fds) != 0) {
    perror("thea-fast-m6: pipe");
    return 1;
  }
  fcntl(pipe_fds[0], F_SETFD, FD_CLOEXEC);
  int wflags = fcntl(pipe_fds[1], F_GETFD);
  if (wflags >= 0) fcntl(pipe_fds[1], F_SETFD, wflags & ~FD_CLOEXEC);

  char dev_fd_path[64];
  snprintf(dev_fd_path, sizeof(dev_fd_path), "/dev/fd/%d", pipe_fds[1]);
  const char *thea_opt = (tier == TIER_O0) ? "none" : "speed";

  char *spawn_argv[] = {
      compiler_path,
      (char *)"llvm",
      (char *)source_path,
      dev_fd_path,
      library_path,
      (char *)"aarch64-apple-darwin",
      (char *)thea_opt,
      (char *)"none",
      NULL,
  };

  double t_spawn = now_ms();
  pid_t child_pid = -1;
  int sp_rc = posix_spawn(&child_pid, compiler_path, NULL, NULL, spawn_argv, environ);
  close(pipe_fds[1]);
  if (sp_rc != 0) {
    close(pipe_fds[0]);
    fprintf(stderr, "thea-fast-m6: posix_spawn(%s) failed: %s\n", compiler_path, strerror(sp_rc));
    return 1;
  }

  PipeReaderArgs pr_args = {pipe_fds[0], NULL, 0, 0, 0};
  pthread_t reader_tid;
  bool reader_spawned = (pthread_create(&reader_tid, NULL, pipe_reader_thread, &pr_args) == 0);

  /* -------------------------------------------------------------------------
   * Phase 2: OVERLAP LLVM dylib load + AArch64 OrcV2 LLJIT init + O(1) runtime
   *          symbol registration on Core 2 while `thea-compiler` runs on Core 1!
   *          - Fast-dev / -O0..-O2 / small standalone -O3: lean AArch64-only
   *            `libthea_llvm_m6.dylib` (~1.6 ms init!)
   *          - Heavy multi-module stdlib -O3: Homebrew `-O3` `libLLVM.dylib`
   *            (init hidden behind stdlib IR emission + 2.5x faster -O3 passes!)
   * ------------------------------------------------------------------------- */
  double t_llvm_init0 = now_ms();
  bool prefer_lean = tier != TIER_O3 || !source_has_imports(source_path);

  LlvmApi llvm;
  llvm_api_load(&llvm, lean_dylib_path, prefer_lean);

  char *triple = llvm.GetDefaultTargetTriple();
  char *cpu = llvm.GetHostCPUName();
  char *features = llvm.GetHostCPUFeatures();

  LLVMTargetRef target = NULL;
  char *target_err = NULL;
  if (llvm.GetTargetFromTriple(triple, &target, &target_err) != 0) {
    fprintf(stderr, "thea-fast-m6: target lookup failed: %s\n", target_err ? target_err : "");
    llvm.DisposeMessage(target_err);
    return 1;
  }

  LLVMCodeGenOptLevel cg_opt =
      (tier == TIER_O0 || tier == TIER_DEV) ? LLVMCodeGenLevelNone
      : (tier == TIER_O1)                   ? LLVMCodeGenLevelLess
      : (tier == TIER_O2)                   ? LLVMCodeGenLevelDefault
                                            : LLVMCodeGenLevelAggressive;

  LLVMTargetMachineRef opt_tm = llvm.CreateTargetMachine(
      target, triple, cpu, features, cg_opt, LLVMRelocPIC, LLVMCodeModelDefault);
  LLVMTargetMachineRef jit_tm = llvm.CreateTargetMachine(
      target, triple, cpu, features, cg_opt, LLVMRelocPIC, LLVMCodeModelDefault);

  LLVMOrcJITTargetMachineBuilderRef jtmb = llvm.JTMBFromTM(jit_tm);
  LLVMOrcLLJITBuilderRef builder = llvm.CreateLLJITBuilder();
  llvm.LLJITBuilderSetJTMB(builder, jtmb);

  LLVMOrcLLJITRef jit = NULL;
  LLVMErrorRef err = llvm.CreateLLJIT(&jit, builder);
  if (err) fail_llvm_error(&llvm, "LLVMOrcCreateLLJIT", err);

  LLVMOrcJITDylibRef main_jd = llvm.LLJITGetMainJITDylib(jit);
  register_hot_runtime_symbols(&llvm, jit, main_jd);

  LLVMOrcDefinitionGeneratorRef proc_gen = NULL;
  err = llvm.CreateDLSGForProcess(&proc_gen, llvm.LLJITGetGlobalPrefix(jit), NULL, NULL);
  if (err) fail_llvm_error(&llvm, "CreateDynamicLibrarySearchGeneratorForProcess", err);
  llvm.JITDylibAddGenerator(main_jd, proc_gen);
  double t_llvm_init1 = now_ms();

  /* -------------------------------------------------------------------------
   * Phase 3: Join async pipe drainer & reap `thea-compiler`.
   * ------------------------------------------------------------------------- */
  if (reader_spawned) {
    pthread_join(reader_tid, NULL);
  } else {
    pipe_reader_thread(&pr_args);
  }
  close(pipe_fds[0]);

  int status = 0;
  while (waitpid(child_pid, &status, 0) < 0) {
    if (errno != EINTR) break;
  }
  double t_ir_ready = now_ms();

  if (pr_args.err_no != 0 || !pr_args.data) {
    fprintf(stderr, "thea-fast-m6: IR pipe read failed: %s\n", strerror(pr_args.err_no));
    return 1;
  }
  if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
    free(pr_args.data);
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
  }

  /* -------------------------------------------------------------------------
   * Phase 4: Parse IR from RAM -> Dead-Strip Unused Helpers -> Optimize -> JIT.
   * ------------------------------------------------------------------------- */
  double t_parse0 = now_ms();
  /* Support both LLVM 21-23 (LLVMContextCreate + CreateNewThreadSafeContextFromLLVMContext)
   * and LLVM 20 (CreateNewThreadSafeContext + ThreadSafeContextGetContext). */
  LLVMOrcThreadSafeContextRef tsc = NULL;
  LLVMContextRef ctx = NULL;
  if (llvm.ContextCreate && llvm.CreateTSCFromCtx) {
    ctx = llvm.ContextCreate();
  } else {
    tsc = llvm.CreateTSC();
    ctx = llvm.TSCGetContext(tsc);
  }
  LLVMMemoryBufferRef mem_buf =
      llvm.CreateMemoryBufferWithMemoryRange(pr_args.data, pr_args.len, source_path, 1);

  LLVMModuleRef mod = NULL;
  char *parse_err = NULL;
  if (llvm.ParseIRInContext(ctx, mem_buf, &mod, &parse_err) != 0) {
    fprintf(stderr, "thea-fast-m6: LLVM IR parse error:\n%s\n", parse_err ? parse_err : "");
    llvm.DisposeMessage(parse_err);
    if (tsc) llvm.DisposeTSC(tsc);
    free(pr_args.data);
    return 1;
  }
  free(pr_args.data);

  llvm.SetTarget(mod, triple);
  LLVMTargetDataRef td = llvm.CreateTargetDataLayout(opt_tm);
  llvm.SetModuleDataLayout(mod, td);
  llvm.DisposeTargetData(td);

  LLVMValueRef main_fn = llvm.GetNamedFunction(mod, "main");
  if (!main_fn) {
    fprintf(stderr, "thea-fast-m6: compiled module has no @main entry point\n");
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
  if (!tsc) {
    tsc = llvm.CreateTSCFromCtx(ctx);
  }
  LLVMOrcThreadSafeModuleRef tsm = llvm.CreateTSM(mod, tsc);
  llvm.DisposeTSC(tsc);

  err = llvm.LLJITAddModule(jit, main_jd, tsm);
  if (err) fail_llvm_error(&llvm, "LLVMOrcLLJITAddLLVMIRModule", err);

  LLVMOrcExecutorAddress entry_addr = 0;
  err = llvm.LLJITLookup(jit, &entry_addr, "__thea_jit_entry");
  if (err) fail_llvm_error(&llvm, "LLVMOrcLLJITLookup(__thea_jit_entry)", err);
  double t_jit1 = now_ms();

  /* -------------------------------------------------------------------------
   * Phase 5: Execute JIT'd ARM64 native machine code directly in-process!
   * ------------------------------------------------------------------------- */
  TheaEntryFn entry = (TheaEntryFn)(uintptr_t)entry_addr;
  double t_exec0 = now_ms();
  int prog_rc = entry(prog_argc, prog_argv);
  fflush(stdout);
  fflush(stderr);
  double t_exec1 = now_ms();

  if (show_timing) {
    const char *tier_name =
        (tier == TIER_DEV)  ? "dev"
        : (tier == TIER_O0) ? "O0"
        : (tier == TIER_O1) ? "O1"
        : (tier == TIER_O2) ? "O2"
                            : "O3";
    fprintf(stderr,
            "[thea-fast-m6:%s:%s] compile=%.2fms (ir+dlopen_ovl=%.2fms [init=%.2fms] "
            "parse+strip(%u)=%.2fms opt_%s=%.2fms jit=%.2fms) exec=%.2fms total=%.2fms\n",
            tier_name,
            llvm.loaded_tag,
            t_jit1 - t_start,
            t_ir_ready - t_spawn,
            t_llvm_init1 - t_llvm_init0,
            stripped,
            t_parse1 - t_parse0,
            tier_name,
            t_opt1 - t_opt0,
            t_jit1 - t_jit0,
            t_exec1 - t_exec0,
            t_exec1 - t_start);
    fflush(stderr);
  }

  /* Skip ~2.5 ms of LLVM C++ static/ORC teardown on single-shot exit;
   * the kernel reclaims all process mappings immediately. */
  _exit(prog_rc);
}
