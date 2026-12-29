#ifndef THEA_DIRECT_IR_X64_IR_H
#define THEA_DIRECT_IR_X64_IR_H

#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum TargetABI {
    TARGET_WIN64,
    TARGET_SYSV_LINUX
} TargetABI;

#ifdef _WIN32
#define DEFAULT_TARGET TARGET_WIN64
#else
/* Linux is also the default cross target on macOS. */
#define DEFAULT_TARGET TARGET_SYSV_LINUX
#endif

/* ============================================================================
 * Arena & Dynamic Buffer Utilities
 * ============================================================================ */

typedef struct ArenaChunk {
    struct ArenaChunk *next;
    size_t used;
    size_t cap;
    uint8_t data[];
} ArenaChunk;

typedef struct Arena {
    ArenaChunk *head;
} Arena;

void arena_init(Arena *a);
void arena_free(Arena *a);
void *arena_alloc(Arena *a, size_t size, size_t align);
char *arena_strdup(Arena *a, const char *s, size_t len);
char *arena_strdupc(Arena *a, const char *s);

/* ============================================================================
 * Error Reporting
 * ============================================================================ */

typedef struct IrError {
    bool has_error;
    int line;
    char message[512];
} IrError;

void ir_set_error(IrError *err, int line, const char *fmt, ...);

/* ============================================================================
 * LLVM Type System
 * ============================================================================ */

typedef enum TypeKind {
    TY_VOID = 0,
    TY_I1,
    TY_I8,
    TY_I16,
    TY_I32,
    TY_I64,
    TY_F32,
    TY_F64,
    TY_PTR,
    TY_ARRAY,
    TY_STRUCT,
    TY_VECTOR /* parsed so declarations succeed; rejected honestly if reachable */
} TypeKind;

typedef struct IrType IrType;

struct IrType {
    TypeKind kind;
    const char *name;       /* for named struct types, e.g. "struct.Counter" */
    IrType *elem;           /* for TY_ARRAY / TY_VECTOR */
    uint64_t array_len;     /* for TY_ARRAY / TY_VECTOR */
    IrType **fields;        /* for TY_STRUCT */
    uint32_t *field_offsets;/* byte offsets for TY_STRUCT */
    uint32_t nfields;
    uint32_t size;          /* byte size */
    uint32_t align;         /* byte alignment */
    bool is_opaque;
    bool is_packed;
};

static inline bool type_is_int(const IrType *t) {
    return t && (t->kind == TY_I1 || t->kind == TY_I8 || t->kind == TY_I16 ||
                 t->kind == TY_I32 || t->kind == TY_I64);
}
static inline bool type_is_float(const IrType *t) {
    return t && (t->kind == TY_F32 || t->kind == TY_F64);
}
static inline bool type_is_ptr(const IrType *t) {
    return t && t->kind == TY_PTR;
}
static inline bool type_is_scalar(const IrType *t) {
    return type_is_int(t) || type_is_float(t) || type_is_ptr(t);
}
static inline bool type_is_gpr(const IrType *t) {
    return type_is_int(t) || type_is_ptr(t);
}
static inline int type_int_bits(const IrType *t) {
    switch (t ? t->kind : TY_VOID) {
        case TY_I1:  return 1;
        case TY_I8:  return 8;
        case TY_I16: return 16;
        case TY_I32: return 32;
        case TY_I64: return 64;
        case TY_PTR: return 64;
        default:     return 0;
    }
}

void type_compute_layout(IrType *t);

/* ============================================================================
 * Operands & Constants
 * ============================================================================ */

typedef enum OpKind {
    OP_NONE = 0,
    OP_VREG,    /* SSA virtual register id (0..func->nvregs-1) */
    OP_IMM_I,   /* integer constant (sign-extended int64 / bit pattern) */
    OP_IMM_F,   /* float/double constant stored as exact IEEE-754 double bits */
    OP_NULL,    /* ptr null */
    OP_UNDEF,   /* undef / poison / zeroinitializer */
    OP_GLOBAL,  /* @global_name (index into module->globals or module->funcs) */
    OP_LABEL    /* %label (block index) */
} OpKind;

typedef struct Operand {
    OpKind kind;
    IrType *ty;
    union {
        int32_t vreg;
        int64_t imm_i;
        uint64_t imm_f_bits; /* IEEE-754 double bits (converted to float if ty==TY_F32) */
        struct {
            const char *name;
            int32_t global_idx; /* >=0 if module global, -1 otherwise */
            int32_t func_idx;   /* >=0 if module function, -1 otherwise */
            int32_t addend;     /* constant getelementptr byte offset */
            bool load_address; /* SysV external address through a relocated pointer */
        } sym;
        int32_t block_id;
    };
} Operand;

/* ============================================================================
 * Opcodes & Predicates
 * ============================================================================ */

typedef enum Opcode {
    IR_NOP = 0,
    IR_COPY,        /* synthetic SSA copy introduced by optimizer / lowering */

    /* Terminators */
    IR_RET,
    IR_BR,          /* unconditional br label %dst */
    IR_CONDBR,      /* br i1 %cond, label %t, label %f */
    IR_SWITCH,      /* switch ty %val, label %def [ c0->b0, ... ] */
    IR_UNREACHABLE,

    /* Integer Arithmetic & Bitwise */
    IR_ADD,
    IR_SUB,
    IR_MUL,
    IR_SDIV,
    IR_UDIV,
    IR_SREM,
    IR_UREM,
    IR_SHL,
    IR_LSHR,
    IR_ASHR,
    IR_ROTR,
    IR_ROTL,
    IR_BSWAP,
    IR_AND,
    IR_OR,
    IR_XOR,

    /* Floating-Point Arithmetic */
    IR_FADD,
    IR_FSUB,
    IR_FMUL,
    IR_FDIV,
    IR_FREM,
    IR_FNEG,
    IR_FMA,         /*  a * b + c */
    IR_FMSUB,       /*  a * b - c */
    IR_FNMADD,      /* -(a * b) + c */
    IR_FNMSUB,      /* -(a * b) - c */

    /* Comparisons & Select */
    IR_ICMP,
    IR_FCMP,
    IR_SELECT,

    /* Memory & Addressing */
    IR_ALLOCA,
    IR_LOAD,
    IR_STORE,
    IR_GEP,

    /* Casts & Conversions */
    IR_TRUNC,
    IR_ZEXT,
    IR_SEXT,
    IR_FPTRUNC,
    IR_FPEXT,
    IR_FPTOSI,
    IR_FPTOUI,
    IR_SITOFP,
    IR_UITOFP,
    IR_BITCAST,
    IR_PTRTOINT,
    IR_INTTOPTR,

    /* SSA & Aggregates */
    IR_PHI,
    IR_EXTRACTVALUE,
    IR_INSERTVALUE,

    /* Calls */
    IR_CALL,

    /* Scalar definitions for additional register results of an aggregate call */
    IR_GET_RET1,    /* captured together with the primary result at IR_CALL */

    /* General SSA AVX2 4-wide/8-wide FP64 unit-stride vectorized loop */
    IR_VEC_LOOP_F64
} Opcode;

typedef enum VecOpKind {
    VOP_LOAD = 0,
    VOP_INV_FP,
    VOP_CONST_FP,
    VOP_FADD,
    VOP_FSUB,
    VOP_FMUL,
    VOP_FDIV,
    VOP_FNEG,
    VOP_FSQRT,
    VOP_FMA,
    VOP_FMSUB,
    VOP_FNMADD,
    VOP_FNMSUB,
    VOP_STORE
} VecOpKind;

typedef struct VecNode {
    VecOpKind kind;
    int32_t a;
    int32_t b;
    int32_t c;
    uint64_t f64_bits;
} VecNode;

typedef struct VecRangeCheck {
    bool has_off;
    Operand off;
    Operand limit;     /* OP_NONE => signed off+ub overflow check; else 0 <= off+j < limit */
    bool limit_is_hdr; /* true => limit is loaded from [hdr_ptr + 0] */
} VecRangeCheck;

typedef struct VecLoopDesc {
    bool is_f32;
    Operand init;
    Operand ub;
    Operand *bases;
    Operand *base_offs;     /* optional loop-invariant element offset per base (OP_NONE if 0) */
    bool *base_is_hdr;      /* true => base[k] is Thea array header ptr, data is at [hdr + 8] */
    bool *base_read;
    bool *base_written;
    uint32_t nbases;
    Operand *inv_fps;
    uint32_t ninv_fps;
    VecRangeCheck *checks;
    uint32_t nchecks;
    VecNode *nodes;
    uint32_t nnodes;
} VecLoopDesc;

typedef enum IcmpPred {
    ICMP_EQ = 0,
    ICMP_NE,
    ICMP_SLT,
    ICMP_SLE,
    ICMP_SGT,
    ICMP_SGE,
    ICMP_ULT,
    ICMP_ULE,
    ICMP_UGT,
    ICMP_UGE
} IcmpPred;

typedef enum FcmpPred {
    FCMP_FALSE = 0,
    FCMP_OEQ,
    FCMP_OGT,
    FCMP_OGE,
    FCMP_OLT,
    FCMP_OLE,
    FCMP_ONE,
    FCMP_ORD,
    FCMP_UNO,
    FCMP_UEQ,
    FCMP_UGT,
    FCMP_UGE,
    FCMP_ULT,
    FCMP_ULE,
    FCMP_UNE,
    FCMP_TRUE
} FcmpPred;

typedef struct PhiIncoming {
    Operand val;
    int32_t block_id;
} PhiIncoming;

typedef struct SwitchCase {
    int64_t val;
    int32_t block_id;
} SwitchCase;

typedef struct Inst {
    Opcode op;
    IrType *ty;          /* result type (or element/access type for store/alloca) */
    int32_t dst;         /* destination vreg id, or -1 if void */
    int32_t line;        /* source line in .ll for diagnostics */
    bool dead;           /* marked dead by optimizer */
    bool invariant_load; /* !invariant.load metadata on IR_LOAD */
    uint8_t fp_flags;    /* bit0=contract, bit1=fast */
    uint32_t align;      /* explicit alignment if any */

    /* Primary operands (used by most instructions) */
    Operand a;
    Operand b;
    Operand c;

    /* Predicates / sub-kind */
    union {
        IcmpPred icmp_pred;
        FcmpPred fcmp_pred;
    };

    /* Terminators */
    int32_t br_true;     /* target block for IR_BR / true branch for IR_CONDBR / default for IR_SWITCH */
    int32_t br_false;    /* false branch for IR_CONDBR */
    SwitchCase *sw_cases;
    uint32_t sw_ncases;

    /* GEP */
    IrType *gep_base_ty;
    Operand *gep_indices;
    uint32_t gep_nindices;

    /* Alloca */
    IrType *alloca_ty;
    uint32_t alloca_count; /* constant count (default 1) */
    int32_t alloca_slot_offset; /* assigned frame offset if not promoted */

    /* PHI */
    PhiIncoming *phi_in;
    uint32_t phi_nin;

    /* Extract/Insert value indices */
    uint32_t agg_indices[4];
    uint32_t agg_nindices;

    /* Call */
    const char *callee_name;
    int32_t callee_func_idx; /* >= 0 if direct call to module func, -1 if indirect */
    Operand callee_ptr;      /* for indirect calls */
    Operand *call_args; /* also the outgoing values of a multi-register IR_RET */
    uint32_t call_nargs;
    bool call_is_vararg;
    bool call_has_sret;      /* lowered struct return via hidden arg0 */
    uint32_t call_nresults;  /* 0 for scalar/void, >=2 for captured aggregates */
    int32_t *call_dsts;

    /* Vectorized FP64 loop descriptor (for IR_VEC_LOOP_F64) */
    VecLoopDesc *vec_loop;

    /* Linked list inside BasicBlock */
    struct Inst *prev;
    struct Inst *next;
} Inst;

typedef struct BasicBlock {
    int32_t id;
    const char *name;
    Inst *first;
    Inst *last;

    /* CFG edges (computed by opt / regalloc) */
    int32_t *preds;
    uint32_t npreds;
    uint32_t preds_cap;
    int32_t *succs;
    uint32_t nsuccs;
    uint32_t succs_cap;

    /* Optimizer / Codegen metadata */
    int32_t idom;
    bool reachable;
    uint32_t code_offset; /* byte offset in .text during emission */
} BasicBlock;

/* ============================================================================
 * Functions & Globals
 * ============================================================================ */

typedef struct VRegInfo {
    IrType *ty;
    const char *name;
    int32_t phys_reg;    /* assigned physical reg (0..15), or -1 if spilled/unassigned */
    int32_t spill_slot;  /* byte offset from RBP (negative) if spilled, or 0 */
    bool is_fp;
    bool is_param;
    int32_t param_index;
} VRegInfo;

/* All aggregate arguments have been scalarized before assigning locations.
 * Stack offsets are relative to the caller's RSP immediately before CALL. */
typedef struct ArgLocation {
    int32_t reg; /* -1 for stack */
    int32_t stack_off;
} ArgLocation;

typedef struct ArgCursor {
    TargetABI target;
    uint32_t gp, fp, stack_slots;
} ArgCursor;

static inline ArgCursor arg_cursor(TargetABI target) {
    return (ArgCursor){target, 0, 0, target == TARGET_WIN64 ? 4u : 0u};
}

static inline ArgLocation next_arg(ArgCursor *c, const IrType *type) {
    static const int32_t win_gp[] = {1, 2, 8, 9};         /* RCX RDX R8 R9 */
    static const int32_t sysv_gp[] = {7, 6, 2, 1, 8, 9};  /* RDI RSI RDX RCX R8 R9 */
    bool fp = type_is_float(type);
    if (c->target == TARGET_WIN64) {
        uint32_t pos = c->gp++; /* shared positional slots */
        if (pos < 4) return (ArgLocation){fp ? (int32_t)pos : win_gp[pos], 0};
    } else if (fp) {
        if (c->fp < 8) return (ArgLocation){(int32_t)c->fp++, 0};
    } else if (c->gp < 6) {
        return (ArgLocation){sysv_gp[c->gp++], 0};
    }
    return (ArgLocation){-1, (int32_t)(8u * c->stack_slots++)};
}

typedef struct IrParam {
    const char *name;
    IrType *ty;
    int32_t vreg;
    ArgLocation incoming;
} IrParam;

typedef struct IrFunction {
    const char *name;
    IrType *ret_ty;
    IrParam *params;
    uint32_t nparams;
    bool is_defined;
    bool is_internal;
    bool is_fastcc;
    bool is_vararg;
    bool is_alwaysinline;
    bool reachable;
    bool has_unsupported;
    int unsupported_line;
    char unsupported_msg[256];

    /* Struct return lowering info (for internal functions) */
    bool returns_multi;
    bool uses_sret;
    int32_t sret_vreg; /* hidden param 0 holding sret pointer */

    BasicBlock **blocks;
    uint32_t nblocks;
    uint32_t blocks_cap;

    VRegInfo *vregs;
    uint32_t nvregs;
    uint32_t vregs_cap;

    /* Register allocation results */
    uint32_t used_callee_gprs; /* bitmask of target callee-saved GPRs used */
    uint32_t used_callee_xmms; /* bitmask of XMM6..XMM15 used (bit i = XMMi) */
    int32_t frame_size;        /* total stack bytes subtracted after GPR pushes */
    int32_t locals_size;       /* bytes for spills + allocas below saved GPRs */
    uint32_t out_slots;        /* max outgoing stack slots, including any shadow space */
    int32_t rbp_to_locals;     /* offset of spill/alloca area from RBP */
    int32_t rbp_to_xmm_save;   /* offset of XMM6..15 save area from RBP */

    /* Codegen results */
    uint32_t code_start;
    uint32_t code_end;
    uint32_t unwind_info_off;
    int32_t import_idx; /* Linux external declaration */
} IrFunction;

typedef struct GlobalReloc {
    uint32_t offset;         /* byte offset inside this global's raw data */
    int32_t addend;          /* byte offset from the target symbol */
    const char *target_name; /* target global or function name */
    int32_t target_global;   /* resolved global index, or -1 */
    int32_t target_func;     /* resolved func index, or -1 */
} GlobalReloc;

typedef struct IrGlobal {
    const char *name;
    IrType *ty;
    bool is_const;
    bool is_external;
    bool is_internal;
    bool is_zeroinit;
    bool reachable;
    uint32_t align;
    uint8_t *data;
    uint32_t data_size;
    GlobalReloc *relocs;
    uint32_t nrelocs;

    /* Assigned layout in PE / JIT */
    bool in_rdata; /* true -> .rdata, false -> .data */
    uint32_t section_off;
    uint32_t rva;
} IrGlobal;

typedef struct IrModule {
    Arena arena;
    IrError err;
    TargetABI target;

    /* Built-in singleton types */
    IrType *ty_void;
    IrType *ty_i1;
    IrType *ty_i8;
    IrType *ty_i16;
    IrType *ty_i32;
    IrType *ty_i64;
    IrType *ty_f32;
    IrType *ty_f64;
    IrType *ty_ptr;

    /* Named struct types */
    IrType **named_types;
    uint32_t nnamed_types;
    uint32_t named_types_cap;

    IrGlobal *globals;
    uint32_t nglobals;
    uint32_t globals_cap;

    IrFunction *funcs;
    uint32_t nfuncs;
    uint32_t funcs_cap;

    int32_t main_func_idx;
    bool allow_fp_contract; /* enabled via --fma / -ffp-contract=fast */
    bool allow_sse41;       /* SSE4.1 roundsd/roundss; CPUID-checked in --jit */
    bool allow_popcnt;      /* POPCNT; CPUID-checked in --jit */
    bool allow_bmi1;        /* BMI1 tzcnt; CPUID-checked in --jit */
    bool allow_lzcnt;       /* ABM/LZCNT; CPUID-checked in --jit */
    bool allow_avx;         /* AVX1 vsqrtsd/vsqrtss; CPUID-checked in --jit */
    bool allow_avx2;        /* AVX2 256-bit loop vectorizer; CPUID-checked in --jit */
    bool allow_fma3;        /* FMA3 scalar/vector; CPUID-checked in --jit */
} IrModule;

/* ============================================================================
 * Module / Function Construction Helpers
 * ============================================================================ */

void module_init(IrModule *m);
void module_free(IrModule *m);

IrType *module_find_named_type(IrModule *m, const char *name);
IrType *module_add_named_type(IrModule *m, const char *name);
int32_t module_find_global(const IrModule *m, const char *name);
int32_t module_find_func(const IrModule *m, const char *name);

int32_t func_new_vreg(IrModule *m, IrFunction *f, IrType *ty, const char *name);
BasicBlock *func_new_block(IrModule *m, IrFunction *f, const char *name);
Inst *inst_new(IrModule *m, Opcode op, IrType *ty, int32_t dst, int line);
void bb_append(BasicBlock *bb, Inst *in);
void bb_insert_before(BasicBlock *bb, Inst *pos, Inst *in);
void bb_remove(BasicBlock *bb, Inst *in);

/* ============================================================================
 * Pipeline Stages
 * ============================================================================ */

/* 1. Textual LLVM IR Parser (src/parser.c) */
bool ir_parse_module(IrModule *m, const char *src, size_t len);

/* 2. Reachability + Scalarization + Lightweight SSA Optimizer (src/opt.c) */
bool ir_optimize_module(IrModule *m, bool enable_opt);
void ir_rebuild_cfg(IrModule *m, IrFunction *f);

/* 3. Linear-Scan Register Allocator (src/regalloc.c) */
bool ir_regalloc_function(IrModule *m, IrFunction *f);

/* 4. Native x86-64 Machine Code + Embedded Runtime + Unwind Emitter (src/x64_emit.c) */
typedef enum DllKind {
    DLL_KERNEL32 = 0,
    DLL_UCRTBASE = 1,
    DLL_THEA_RT  = 2,
    DLL_MAX      = 3,
    IMPORT_ELF   = 4 /* symbol in the linker's global namespace */
} DllKind;

typedef struct PeImport {
    DllKind dll;
    const char *name;
    uint32_t iat_rva;      /* assigned by pe_writer */
    uint32_t iat_slot_off; /* byte offset from start of IAT block */
} PeImport;

typedef struct CodeReloc {
    uint32_t text_off;     /* offset of rel32 disp in .text */
    uint32_t next_ip_off;  /* offset of next instruction (for RIP-relative) */
    enum {
        CRELOC_FUNC = 0,
        CRELOC_GLOBAL,
        CRELOC_IMPORT,     /* Win64 IAT reference or SysV external call */
        CRELOC_ROBLOB      /* RIP-relative ref into compiler-generated rodata blob */
    } kind;
    int32_t target_idx;
    int32_t addend;
} CodeReloc;

typedef struct DataPtrReloc {
    bool in_rdata;         /* true -> .rdata, false -> .data */
    uint32_t section_off;  /* offset within section */
    bool target_is_func;
    int32_t target_idx;
} DataPtrReloc;

typedef struct UnwindFuncEntry {
    uint32_t begin_off;    /* .text offset */
    uint32_t end_off;      /* .text offset */
    uint32_t unwind_off;   /* offset in unwind_bytes */
} UnwindFuncEntry;

typedef struct CompiledImage {
    int tmp_xmm[2];        /* scratch registers outside the target's argument bank */
    uint8_t *text;
    uint32_t text_len;
    uint32_t text_cap;

    uint8_t *roblob;       /* compiler-generated read-only strings/constants */
    uint32_t roblob_len;
    uint32_t roblob_cap;

    uint8_t *unwind;
    uint32_t unwind_len;
    uint32_t unwind_cap;

    UnwindFuncEntry *pdata;
    uint32_t npdata;
    uint32_t pdata_cap;

    PeImport *imports;
    uint32_t nimports;
    uint32_t imports_cap;

    CodeReloc *crelocs;
    uint32_t ncrelocs;
    uint32_t crelocs_cap;

    DataPtrReloc *drelocs;
    uint32_t ndrelocs;
    uint32_t drelocs_cap;

    uint32_t entry_start_off; /* _start offset in .text (for PE32+ .exe) */
    uint32_t entry_main_off;  /* @main offset in .text (for --jit) */
    bool uses_ucrt;
    bool uses_thea_rt;
    bool has_writable_data;
} CompiledImage;

void compiled_image_init(CompiledImage *img);
void compiled_image_free(CompiledImage *img);
bool x64_emit_module(IrModule *m, CompiledImage *img);

/* 5. PE32+ Executable Writer & VirtualAlloc JIT Executor (src/pe_writer.c) */
bool pe_write_executable(IrModule *m, CompiledImage *img, const char *out_path,
                         uint32_t *out_file_size);
bool jit_execute_module(IrModule *m, CompiledImage *img, int prog_argc, char **prog_argv,
                        int *out_exit_code, double *out_jit_load_ms, double *out_exec_ms);

/* Linux object writer and native in-process loader share one relocation plan. */
bool elf_write_object(IrModule *m, CompiledImage *img, const char *out_path,
                      uint32_t *out_file_size);
bool linux_jit_execute(IrModule *m, CompiledImage *img, int argc, char **argv,
                       int *exit_code, double *load_ms, double *exec_ms);
double now_ms(void);

#ifdef __cplusplus
}
#endif

#endif /* THEA_DIRECT_IR_X64_IR_H */
