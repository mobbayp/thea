// Representation shared by the textual IR reader, linear scan and both loaders.
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;

enum {
    PAGE = 16384,
    TEXT_OFF = 2048,
    MAX_CODE = 1024 * 1024,
    MAX_DATA = 16 * 1024 * 1024,
    MAX_ARGS = 64,
    MAX_FIELDS = 16,
    MAX_LEAVES = 32,
    MAX_FRAME = 32752
};
static inline u32 align_to(u32 n, u32 a) {
    return (n + a - 1) & ~(a - 1);
}
static inline u32 page_up(u32 n) {
    return align_to(n, PAGE);
}

[[noreturn]] void fail(int line, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
void *alloc_bytes(size_t n);
void *grow(void *a, int *cap, size_t item);
#define NEW(T) ((T *)alloc_bytes(sizeof(T)))
#define VEC(T)                                                                                     \
    struct {                                                                                       \
        T *v;                                                                                      \
        int n, cap;                                                                                \
    }
#define PUSH(a, x)                                                                                 \
    do {                                                                                           \
        if ((a).n == (a).cap)                                                                      \
            (a).v = grow((a).v, &(a).cap, sizeof(*(a).v));                                         \
        (a).v[(a).n++] = (x);                                                                      \
    } while (0)

typedef enum { VOID, I1, I8, I16, I32, I64, PTR, F32, F64, STRUCT, ARRAY, VECTOR } Kind;
typedef struct Type Type;
struct Type {
    Kind k;
    int size, align, n, leaves;
    Type *elem, *field[MAX_FIELDS], *leaf_ty[MAX_LEAVES];
    int offset[MAX_FIELDS], leaf_off[MAX_LEAVES];
};
extern Type types[];
static inline bool fp(Type *t) {
    return t->k == F32 || t->k == F64;
}
static inline bool integer(Type *t) {
    return t->k >= I1 && t->k <= I64;
}
static inline int bits(Type *t) {
    return t->k == I1 ? 1 : t->size * 8;
}
static inline u64 mask(Type *t) {
    return UINT64_MAX >> (64 - bits(t));
}

typedef struct Value Value;
typedef struct Block Block;
typedef struct Symbol Symbol;
typedef struct Function Function;
typedef struct Inst Inst;
typedef struct {
    Type *t;
    Value *v;
    Symbol *sym;
    u64 imm;
    bool signext;
} Arg;
static inline bool literal(Arg a) {
    return !a.v && !a.sym;
}

typedef enum {
    ALLOCA,
    LOAD,
    STORE,
    GEP,
    ICMP,
    FCMP,
    SELECT,
    PHI,
    INSERT,
    EXTRACT,
    ADD,
    SUB,
    MUL,
    UDIV,
    SDIV,
    UREM,
    SREM,
    SHL,
    LSHR,
    ASHR,
    AND,
    OR,
    XOR,
    FADD,
    FSUB,
    FMUL,
    FDIV,
    FREM,
    FNEG,
    TRUNC,
    ZEXT,
    SEXT,
    FPTRUNC,
    FPEXT,
    FPTOUI,
    FPTOSI,
    UITOFP,
    SITOFP,
    PTRTOINT,
    INTTOPTR,
    BITCAST,
    CALL,
    BR,
    SWITCH,
    RET,
    UNREACHABLE,
    NOP,
    OVERFLOW,
    GUARDED,
    MATERIALIZE,
    VECTOR_PREFIX,
    INDEX_LOAD,
    INDEX_STORE,
    ROR,
    REV,
    CLZ,
    FSQRT,
    FABS,
    FRINTP,
    FRINTM,
    FRINTZ,
    FRINTA,
    FMINNM,
    FMAXNM,
    FMIN,
    FMAX,
    FMADD,
    FMSUB
} Op;
struct Value {
    char *name;
    Type *t;
    Inst *def; // null for parameters
    int id, start, end, uses, reg, stack;
    Arg alias;
    bool defined, across, is_fp, loop_use;
};
// Physical ids 0..31 are X and 32..63 are D. An integer with reg>=32
// resides in a borrowed D register and is moved with a bitwise FMOV.
static inline int physical(Value *v) {
    return v->reg + (v->is_fp ? 32 : 0);
}
struct Inst {
    Op op;
    int line, pos;
    Type *t; // result type (pointee for alloca and GEP)
    Value *out;
    VEC(Arg) args;
    VEC(Block *) edges; // incoming predecessors for phi, successors for terminators
    Symbol *callee;
    Op arithmetic;
    Inst *trap;
    int trap_pc;
    char *pred;
    int field, bytes, align, deref;
    Block *parent;
    bool vol, invariant, noalias, contract;
};
struct Block {
    char *name;
    int id, first, last, nphi, pc;
    VEC(Inst *) ins;
    VEC(Block *) preds;
    bool reachable, loop;
    u64 *use, *def, *in, *out;
};
struct Function {
    Symbol *sym;
    VEC(Value *) values;
    VEC(Block *) blocks;
    int pc, frame, saved, phi_temp, outgoing;
    u32 gsave, fsave;
    bool calls;
};
struct Symbol {
    char *link_name;
    char *name;
    Type *t;
    Function *fn;
    Type *param[MAX_ARGS];
    bool signext[MAX_ARGS];
    int nparam, offset, line, ordinal;
    bool vararg, global, live;
    int import_id, first_ref, end_ref;
    void *address;
};
typedef struct {
    int offset;
    Symbol *target, *owner;
} Rebase;
typedef struct {
    VEC(Symbol *) symbols;
    VEC(Symbol *) imports;
    VEC(Rebase) rebases;
    Symbol *main;
    u8 *data;
    int data_size;
    u32 *code;
    int words, functions, emitted, spills, phis, promoted, max_frame;
    int indirect, switches, record_phis;
    int hoisted, forwarded, reduced, vectorized, loop_spills, loops, bounds, cross_bank;
    int fma_ops, fsqrt_ops, ror_ops, jump_tables;
    bool scalar, fma;
    char *runtime;
    bool need_runtime;
} Module;

// Indirect calls keep their target as the final SSA use. It participates
// in liveness but is never assigned a parameter location.
static inline int call_args(Inst *i) {
    return i->args.n - !i->callee;
}
void parse(Module *m, char *source);
void preload_runtime(const char *path);
void resolve(Module *m);
static inline Inst *last_inst(Block *b) {
    return b->ins.v[b->ins.n - 1];
}
static inline Arg value_arg(Value *v) {
    return (Arg){.t = v->t, .v = v};
}
static inline bool same_arg(Arg a, Arg b) {
    return a.t == b.t && a.v == b.v && a.sym == b.sym && a.imm == b.imm;
}
static inline bool constant_is(Arg a, u64 n) {
    return literal(a) && a.imm == n;
}
Inst *new_value(Function *f, Block *b, Op op, Type *t);
void insert_before_term(Block *b, Inst *i);
void refresh(Function *f);
void simplify(Function *f);
void optimize(Module *m, Function *f);
void optimize_loops(Module *m, Function *f);
void allocate_registers(Module *m, Function *f);
void select_code(Module *m);
void patch_addresses(Module *m, uintptr_t code, uintptr_t data);
void write_macho(Module *m, const char *path);
typedef int (*Entry)(int, char **);
Entry map_jit(Module *m);

// Darwin passes named scalars in independent x and v register sequences.
// Unnamed variadics use 8-byte stack slots. Our internal fastcc flattens
// records into scalar fields at both ends of each call.
typedef struct {
    int gp, simd, stack;
} ABI;
typedef struct {
    int reg, offset;
} Location;
Location abi_next(ABI *abi, Type *t, bool variadic);
static inline int fields(Type *t) {
    return t->k == STRUCT ? t->leaves : 1;
}
static inline Type *field_type(Type *t, int j) {
    return t->k == STRUCT ? t->leaf_ty[j] : t;
}
static inline int leaf_offset(Type *t, int j) {
    return t->k == STRUCT ? t->leaf_off[j] : 0;
}
