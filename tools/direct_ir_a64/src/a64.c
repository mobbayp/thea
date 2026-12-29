// AArch64 scalar and NEON selector. Code positions and branch displacements count
// instructions. Data offsets and stack offsets count bytes.
#include "ir.h"

static Module *mod;
static Function *fn;
typedef struct {
    int pc, *target;
    bool cond;
} Branch;
typedef struct {
    int pc, reg, offset;
} Reference;
static VEC(Branch) branches;
static VEC(Reference) refs;
typedef struct {
    int pc;
    Function *target;
} CodeRef;
static VEC(CodeRef) functions;
typedef struct {
    int table_pc, entry_pc;
    int *target;
} JumpEntry;
static VEC(JumpEntry) jtables;
static int pc(void) {
    return mod->words;
}
static void emit(u32 w) {
    if (pc() >= MAX_CODE / 4)
        fail(0, "machine code exceeds %d bytes", MAX_CODE);
    mod->code[mod->words++] = w;
}
static u32 rr(u32 op, int d, int n, int m) {
    return op | (m << 16) | (n << 5) | d;
}
static u32 imm(u32 op, int d, int n, int x) {
    return op | (x << 10) | (n << 5) | d;
}
static void branch(u32 op, int *target, bool cond) {
    PUSH(branches, ((Branch){pc(), target, cond}));
    emit(op);
}
static void fix_branch(int site, int target, bool cond) {
    int delta = target - site;
    if (cond)
        mod->code[site] |= ((u32)delta & 0x7ffff) << 5;
    else
        mod->code[site] |= (u32)delta & 0x3ffffff;
}
static void address(int reg, int offset) {
    PUSH(refs, ((Reference){pc(), reg, offset}));
    emit(0);
    emit(0); // ADRP + ADD
}
void patch_addresses(Module *m, uintptr_t code, uintptr_t data) {
    for (int j = 0; j < refs.n; j++) {
        Reference r = refs.v[j];
        uintptr_t dst = data + r.offset;
        int64_t pages = (int64_t)(dst >> 12) - (int64_t)((code + 4 * r.pc) >> 12);
        u32 *at = m->code + r.pc;
        if (pages >= -1048576 && pages < 1048576) {
            at[0] = 0x90000000 | (((u32)pages & 3) << 29) | ((((u32)pages >> 2) & 0x7ffff) << 5) |
                    r.reg;
            at[1] = imm(0x91000000, r.reg, r.reg, dst & 4095);
        } else {
            // Separate JIT mappings can be over 4 GiB apart. Put the full
            // process pointer in a nearby non-executed literal pool.
            if (pc() & 1)
                emit(0);
            at[0] = 0x58000000 | ((pc() - r.pc) << 5) | r.reg;
            at[1] = 0xd503201f;
            emit((u32)dst);
            emit((u32)(dst >> 32));
        }
    }
}
static void move(Type *t, int d, int s) {
    if (d == s)
        return;
    if (fp(t))
        emit((t->k == F64 ? 0x1e604000 : 0x1e204000) | (s << 5) | d);
    else
        emit(rr(0xaa000000, d, 31, s));
}
static void physical_copy(int d, int s) {
    if (d == s)
        return;
    if (d >= 32 && s < 32)
        emit(0x9e670000 | (s << 5) | (d - 32));
    else if (d < 32 && s >= 32)
        emit(0x9e660000 | ((s - 32) << 5) | d);
    else
        move(&types[d >= 32 ? F64 : I64], d & 31, s & 31);
}
static void number(int r, u64 x) {
    int nz = 0, nf = 0;
    for (int j = 0; j < 4; j++) {
        uint16_t w = x >> (16 * j);
        nz += w != 0;
        nf += w != 65535;
    }
    bool inv = nf < nz, first = true;
    for (int j = 0; j < 4; j++) {
        u32 part = (x >> (16 * j)) & 65535;
        if (part == (inv ? 65535u : 0u) && (j != 3 || !first))
            continue;
        u32 op = first ? (inv ? 0x92800000 : 0xd2800000) : 0xf2800000;
        if (first && inv)
            part ^= 65535;
        emit(op | (j << 21) | (part << 5) | r);
        first = false;
    }
}
static void offset_reg(int d, int base, int n, bool sub) {
    u32 op = sub ? 0xd1000000 : 0x91000000;
    if (n >> 12) {
        emit(imm(op | 0x400000, d, base, n >> 12));
        base = d;
    }
    if ((n & 4095) || base != d)
        emit(imm(op, d, base, n & 4095));
}
static void extend(int d, int r, int width, bool sign) {
    if (width == 64)
        move(&types[I64], d, r);
    else if (width == 32 && !sign)
        emit(rr(0x2a000000, d, 31, r));
    else
        emit(imm(sign ? 0x93400000 : 0xd3400000, d, r, width - 1));
}
static void narrow(Type *t, int r) {
    if (integer(t) && bits(t) < 64)
        extend(r, r, bits(t), false);
}
static void mem(bool load, Type *t, int r, int base, int off) {
    static const u32 stores[] = {[I1] = 0x39000000,  [I8] = 0x39000000,  [I16] = 0x79000000,
                                 [I32] = 0xb9000000, [I64] = 0xf9000000, [PTR] = 0xf9000000,
                                 [F32] = 0xbd000000, [F64] = 0xfd000000};
    if (t->k == VOID || t->k >= STRUCT)
        fail(0, "expected scalar memory operation");
    if (off % t->size || off / t->size > 4095) {
        offset_reg(14, base, off, false);
        base = 14;
        off = 0;
    }
    emit(imm(stores[t->k] | (load ? 0x400000 : 0), r, base, off / t->size));
    if (load && t->k == I1)
        narrow(t, r);
}
static int temp(Type *t, int index) {
    return (fp(t) ? 29 : 15) + index;
}
static int get(Arg a, int index) {
    int r = temp(a.t, index);
    if (a.v) {
        Value *v = a.v;
        if (v->def && v->def->op == ALLOCA) {
            offset_reg(r, 31, v->stack, false);
        } else if (v->reg >= 32)
            physical_copy(r, v->reg);
        else if (v->reg >= 0)
            return v->reg;
        else
            mem(true, a.t, r, 31, v->stack);
    } else if (a.sym) {
        if (a.sym->fn) {
            PUSH(functions, ((CodeRef){pc(), a.sym->fn}));
            emit(0x10000000 | r); // ADR, code size is bounded below 1 MiB.
        } else {
            address(r, a.sym->offset);
            if (!a.sym->global)
                mem(true, &types[PTR], r, r, 0);
        }
    } else if (fp(a.t)) {
        if (a.imm)
            number(14, a.imm);
        emit((a.t->k == F64 ? 0x9e670000 : 0x1e270000) | ((a.imm ? 14 : 31) << 5) | r);
    } else
        number(r, a.imm);
    return r;
}
static int signed_arg(Arg a, int index) {
    int r = get(a, index);
    if (bits(a.t) == 64)
        return r;
    int dest = temp(a.t, index);
    extend(dest, r, bits(a.t), true);
    return dest;
}
static int dst(Value *v) {
    return v->reg >= 0 && v->reg < 32 ? v->reg : temp(v->t, 2);
}
static void put(Value *v, int r) {
    if (v->reg >= 32)
        physical_copy(v->reg, r);
    else if (v->reg >= 0)
        move(v->t, v->reg, r);
    else
        mem(false, v->t, r, 31, v->stack);
}
static int field(Arg a, int j, int index) {
    if (a.t->k != STRUCT)
        return get(a, index);
    Type *t = a.t->leaf_ty[j];
    if (!a.v)
        return get((Arg){.t = t}, index); // zeroinitializer
    int r = temp(t, index);
    mem(true, t, r, 31, a.v->stack + a.t->leaf_off[j]);
    return r;
}
static void set_field(Value *v, int j, int r) {
    if (v->t->k == STRUCT)
        mem(false, v->t->leaf_ty[j], r, 31, v->stack + v->t->leaf_off[j]);
    else {
        narrow(v->t, r);
        put(v, r);
    }
}
static void copy_struct_region(Value *dst_v, int dst_off, Arg src_a, int src_off, Type *st) {
    for (int k = 0; k < st->leaves; k++) {
        Type *ft = st->leaf_ty[k];
        int r = temp(ft, 0);
        if (src_a.v)
            mem(true, ft, r, 31, src_a.v->stack + src_off + st->leaf_off[k]);
        else
            r = get((Arg){.t = ft}, 0);
        mem(false, ft, r, 31, dst_v->stack + dst_off + st->leaf_off[k]);
    }
}
static void memory(Inst *i) {
    bool load = i->op == LOAD;
    Arg addr = i->args.v[!load];
    Value *slot = addr.v;
    Type *t = load ? i->t : i->args.v[0].t;
    int base, off;
    if (slot && slot->def && slot->def->op == ALLOCA) {
        base = 31;
        off = slot->stack;
    } else {
        base = get(addr, 0);
        off = 0;
    }
    if (t->k == STRUCT) {
        for (int j = 0; j < t->leaves; j++) {
            Type *ft = t->leaf_ty[j];
            if (load) {
                int r = temp(ft, 1);
                mem(true, ft, r, base, off + t->leaf_off[j]);
                set_field(i->out, j, r);
            } else
                mem(false, ft, field(i->args.v[0], j, 1), base, off + t->leaf_off[j]);
        }
    } else if (load) {
        int d = dst(i->out);
        mem(true, t, d, base, off);
        put(i->out, d);
    } else
        mem(false, t, get(i->args.v[0], 1), base, off);
}
static void gep(Inst *i) {
    Type *t = i->t;
    int d = dst(i->out), base = get(i->args.v[0], 0);
    u64 delta = 0;
    for (int j = 1; j < i->args.n; j++) {
        Arg index = i->args.v[j];
        if (j > 1 && t->k == STRUCT) {
            delta += t->offset[index.imm];
            t = t->field[index.imm];
            continue;
        }
        if (j > 1)
            t = t->elem;
        if (literal(index)) {
            int shift = 64 - bits(index.t);
            u64 value = (u64)((int64_t)(index.imm << shift) >> shift);
            delta += value * t->size;
        } else {
            int r = signed_arg(index, 1);
            if (!(t->size & (t->size - 1)))
                emit(rr(0x8b000000 | (__builtin_ctz(t->size) << 10), d, base, r));
            else {
                number(14, t->size);
                emit(rr(0x9b000000 | (base << 10), d, r, 14));
            }
            base = d;
        }
    }
    if (delta < 4096 && delta)
        emit(imm(0x91000000, d, base, delta));
    else if (delta) {
        number(14, delta);
        emit(rr(0x8b000000, d, base, 14));
    } else
        move(&types[PTR], d, base);
    put(i->out, d);
}

static void save_bank(bool load) {
    int off = fn->saved;
    for (int f = 0; f < 2; f++) {
        for (u32 set = f ? fn->fsave : fn->gsave; set;) {
            int first = __builtin_ctz(set);
            set &= set - 1;
            if (set && off <= 504) {
                int second = __builtin_ctz(set);
                set &= set - 1;
                u32 pair = f ? 0x6d000000 : 0xa9000000;
                emit(pair | (load ? 0x400000 : 0) | ((off / 8) << 15) | (second << 10) | (31 << 5) |
                     first);
                off += 16;
            } else {
                mem(load, &types[f ? F64 : I64], first, 31, off);
                off += 8;
            }
        }
    }
}
static void prologue(void) {
    if (fn->calls) {
        emit(0xa9bf7bfd); // stp x29,x30,[sp,#-16]!
        emit(0x910003fd); // mov x29,sp
    }
    offset_reg(31, 31, fn->frame, true);
    save_bank(false);
    ABI abi = {};
    for (int a = 0; a < fn->sym->nparam; a++) {
        Value *v = fn->values.v[a];
        for (int j = 0; j < fields(v->t); j++) {
            Type *t = field_type(v->t, j);
            Location loc = abi_next(&abi, t, false);
            int r = loc.reg;
            if (r < 0) {
                r = temp(t, 0);
                mem(true, t, r, 31, fn->frame + (fn->calls ? 16 : 0) + loc.offset);
            }
            set_field(v, j, r);
        }
    }
}
static void epilogue(Inst *i) {
    if (i->args.n) {
        Arg a = i->args.v[0];
        ABI abi = {};
        for (int j = 0; j < fields(a.t); j++) {
            Type *t = field_type(a.t, j);
            int r = abi_next(&abi, t, false).reg;
            if (r < 0)
                fail(i->line, "too many return fields");
            move(t, r, field(a, j, 0));
        }
    }
    save_bank(true);
    offset_reg(31, 31, fn->frame, false);
    if (fn->calls)
        emit(0xa8c17bfd);
    emit(0xd65f03c0);
}
static void call(Inst *i) {
    ABI abi = {};
    Symbol *s = i->callee;
    for (int a = 0; a < call_args(i); a++) {
        Arg arg = i->args.v[a];
        for (int j = 0; j < fields(arg.t); j++) {
            Type *t = field_type(arg.t, j);
            Location loc = abi_next(&abi, t, s && a >= s->nparam);
            int r = field(arg, j, 0);
            if (loc.reg < 0)
                mem(false, t, r, 31, loc.offset);
            else if (integer(t) && bits(t) < 32 && (arg.signext || (s && s->signext[a])))
                extend(loc.reg, r, bits(t), true);
            else
                move(t, loc.reg, r);
        }
    }
    if (!s) {
        int target = get(i->args.v[call_args(i)], 1);
        emit(0xd63f0000 | (target << 5)); // blr xN
    } else if (s->fn)
        branch(0x94000000, &s->fn->pc, false);
    else {
        address(16, s->offset);
        mem(true, &types[PTR], 16, 16, 0);
        emit(0xd63f0200); // blr x16
    }
    if (!i->out)
        return;
    ABI result = {};
    for (int j = 0; j < fields(i->t); j++) {
        Type *t = field_type(i->t, j);
        int r = abi_next(&result, t, false).reg;
        if (r < 0)
            fail(i->line, "too many return fields");
        set_field(i->out, j, r);
    }
}
static void arithmetic(Inst *i) {
    static const u32 enc64[] = {[ADD] = 0x8b000000,  [SUB] = 0xcb000000,  [MUL] = 0x9b007c00,
                                [SDIV] = 0x9ac00c00, [UDIV] = 0x9ac00800, [SREM] = 0x9ac00c00,
                                [UREM] = 0x9ac00800, [SHL] = 0x9ac02000,  [LSHR] = 0x9ac02400,
                                [ASHR] = 0x9ac02800, [AND] = 0x8a000000,  [OR] = 0xaa000000,
                                [XOR] = 0xca000000,  [FADD] = 0x1e202800, [FSUB] = 0x1e203800,
                                [FMUL] = 0x1e200800, [FDIV] = 0x1e201800};
    static const u32 enc32[] = {[ADD] = 0x0b000000,  [SUB] = 0x4b000000,  [MUL] = 0x1b007c00,
                                [SDIV] = 0x1ac00c00, [UDIV] = 0x1ac00800, [SREM] = 0x1ac00c00,
                                [UREM] = 0x1ac00800, [SHL] = 0x1ac02000,  [LSHR] = 0x1ac02400,
                                [ASHR] = 0x1ac02800, [AND] = 0x0a000000,  [OR] = 0x2a000000,
                                [XOR] = 0x4a000000};
    Arg x = i->args.v[0], y = i->args.v[1];
    Op op = i->op;
    int d = dst(i->out);
    if (i->t->k == I32) {
        int a = get(x, 0);
        if ((op == ADD || op == SUB) && literal(y) && y.imm < 4096) {
            emit(imm(op == ADD ? 0x11000000 : 0x51000000, d, a, (int)y.imm));
        } else if (op >= SHL && op <= ASHR && literal(y)) {
            int sh = (int)(y.imm & 31);
            if (sh == 0)
                emit(rr(0x2a000000, d, 31, a));
            else if (op == SHL)
                emit(imm(0x53000000 | (((-sh) & 31) << 16), d, a, 31 - sh));
            else
                emit(imm((op == ASHR ? 0x13000000 : 0x53000000) | (sh << 16), d, a, 31));
        } else {
            int b = get(y, 1);
            if (op == SREM || op == UREM) {
                emit(rr(enc32[op], 14, a, b));
                emit(rr(0x1b008000 | (a << 10), d, 14, b)); // msub w
            } else {
                emit(rr(enc32[op], d, a, b));
            }
        }
        put(i->out, d);
        return;
    }
    bool sign = op == SDIV || op == SREM;
    int a = sign || op == ASHR ? signed_arg(x, 0) : get(x, 0);
    if ((op == ADD || op == SUB) && literal(y) && y.imm < 4096) {
        emit(imm(op == ADD ? 0x91000000 : 0xd1000000, d, a, (int)y.imm));
    } else if (op >= SHL && op <= ASHR && literal(y)) {
        int sh = (int)(y.imm & 63);
        int rotate = op == SHL ? (-sh & 63) : sh;
        emit(imm((op == ASHR ? 0x93400000 : 0xd3400000) | (rotate << 16), d, a,
                 op == SHL ? 63 - sh : 63));
    } else {
        int b = sign ? signed_arg(y, 1) : get(y, 1);
        u32 word = enc64[op] | (i->t->k == F64 ? 0x400000 : 0);
        if (op == SREM || op == UREM) {
            emit(rr(word, 14, a, b));
            emit(rr(0x9b008000 | (a << 10), d, 14, b)); // msub
        } else {
            emit(rr(word, d, a, b));
        }
    }
    if (op != AND && op != OR && op != XOR && op != LSHR)
        narrow(i->t, d);
    put(i->out, d);
}
static void hardware_op(Inst *i) {
    int d = dst(i->out);
    bool is64 = i->t->k == I64 || i->t->k == F64;
    u32 dbl = i->t->k == F64 ? 0x400000 : 0;
    switch (i->op) {
    case ROR: {
        int a = get(i->args.v[0], 0);
        Arg y = i->args.v[1];
        if (literal(y)) {
            int sh = (int)(y.imm & (is64 ? 63 : 31));
            if (sh == 0)
                is64 ? move(&types[I64], d, a) : extend(d, a, 32, false);
            else
                emit((is64 ? 0x93c00000 : 0x13800000) | (a << 16) | (sh << 10) | (a << 5) | d);
        } else {
            int b = get(y, 1);
            emit(rr(is64 ? 0x9ac02c00 : 0x1ac02c00, d, a, b));
        }
        mod->ror_ops++;
        break;
    }
    case REV: {
        int a = get(i->args.v[0], 0);
        emit((is64 ? 0xdac00c00 : 0x5ac00800) | (a << 5) | d);
        break;
    }
    case CLZ: {
        int a = get(i->args.v[0], 0);
        emit((is64 ? 0xdac01000 : 0x5ac01000) | (a << 5) | d);
        break;
    }
    case FSQRT:
        emit((0x1e21c000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        mod->fsqrt_ops++;
        break;
    case FABS:
        emit((0x1e20c000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        break;
    case FRINTP:
        emit((0x1e24c000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        break;
    case FRINTM:
        emit((0x1e254000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        break;
    case FRINTZ:
        emit((0x1e25c000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        break;
    case FRINTA:
        emit((0x1e264000 | dbl) | (get(i->args.v[0], 0) << 5) | d);
        break;
    case FMINNM:
    case FMAXNM:
    case FMIN:
    case FMAX: {
        u32 base = i->op == FMINNM   ? 0x1e207800
                   : i->op == FMAXNM ? 0x1e206800
                   : i->op == FMIN   ? 0x1e205800
                                     : 0x1e204800;
        int a = get(i->args.v[0], 0), b = get(i->args.v[1], 1);
        emit(rr(base | dbl, d, a, b));
        break;
    }
    case FMADD:
    case FMSUB: {
        int a = get(i->args.v[0], 0), b = get(i->args.v[1], 1), c = get(i->args.v[2], 2);
        u32 base = (i->op == FMADD ? 0x1f000000 : 0x1f008000) | dbl;
        emit(base | (b << 16) | (c << 10) | (a << 5) | d);
        mod->fma_ops++;
        break;
    }
    default:
        fail(i->line, "unhandled hardware op");
    }
    put(i->out, d);
}
static void convert(Inst *i) {
    Arg x = i->args.v[0];
    Type *t = i->t;
    int d = dst(i->out);
    int a = i->op == SITOFP ? signed_arg(x, 0) : get(x, 0);
    u32 dbl = (fp(t) ? t : x.t)->k == F64 ? 0x400000 : 0;
    switch (i->op) {
    case SEXT:
        extend(d, a, bits(x.t), true);
        break;
    case ZEXT:
    case TRUNC:
    case PTRTOINT:
    case INTTOPTR:
        move(t, d, a);
        break;
    case UITOFP:
    case SITOFP:
        emit((i->op == UITOFP ? 0x9e230000 : 0x9e220000) | dbl | (a << 5) | d);
        break;
    case FPTOUI:
    case FPTOSI:
        emit((i->op == FPTOUI ? 0x9e390000 : 0x9e380000) | dbl | (a << 5) | d);
        break;
    case FPTRUNC:
        emit(0x1e624000 | (a << 5) | d);
        break;
    case FPEXT:
        emit(0x1e22c000 | (a << 5) | d);
        break;
    case FNEG:
        emit(0x1e214000 | dbl | (a << 5) | d);
        break;
    case BITCAST:
        if (fp(x.t) == fp(t))
            move(t, d, a);
        else
            emit((fp(t) ? 0x1e270000 : 0x1e260000) | (dbl ? 0x80400000 : 0) | (a << 5) | d);
        break;
    default:
        fail(i->line, "unhandled conversion");
    }
    if (i->op != ZEXT)
        narrow(t, d);
    put(i->out, d);
}

enum { EQ, NE, HS, LO, MI, PL, VS, VC, HI, LS, GE, LT, GT, LE, ALWAYS = 16, NEVER, ONE, UEQ };
static int predicate(Inst *i) {
    static const struct {
        char *name;
        int cc;
    } table[] = {{"eq", EQ},      {"ne", NE},   {"slt", LT}, {"sle", LE},  {"sgt", GT},
                 {"sge", GE},     {"ult", LO},  {"ule", LS}, {"ugt", HI},  {"uge", HS},
                 {"oeq", EQ},     {"one", ONE}, {"olt", MI}, {"ole", LS},  {"ogt", GT},
                 {"oge", GE},     {"ord", VC},  {"uno", VS}, {"ueq", UEQ}, {"une", NE},
                 {"ult", LT},     {"ule", LE},  {"ugt", HI}, {"uge", HS},  {"true", ALWAYS},
                 {"false", NEVER}};
    bool floating = i->op == FCMP;
    for (int j = floating ? 10 : 0; j < (floating ? 26 : 10); j++)
        if (!strcmp(i->pred, table[j].name))
            return table[j].cc;
    fail(i->line, "unknown comparison predicate %s", i->pred);
}
static void cset(int d, int cc) {
    if (cc == ALWAYS || cc == NEVER)
        number(d, cc == ALWAYS);
    else if (cc == ONE || cc == UEQ) {
        cset(14, cc == ONE ? VC : VS);
        cset(d, cc == ONE ? NE : EQ);
        emit(rr(cc == ONE ? 0x8a000000 : 0xaa000000, d, d, 14));
    } else
        emit(0x9a9f07e0 | ((cc ^ 1) << 12) | d);
}
static int compare(Inst *i) {
    Arg x = i->args.v[0], y = i->args.v[1];
    int cc = predicate(i);
    if (i->op == FCMP) {
        int a = get(x, 0), b = get(y, 1);
        emit(rr(x.t->k == F64 ? 0x1e602000 : 0x1e202000, 0, a, b));
    } else {
        bool sign = i->pred[0] == 's';
        if (literal(x) && literal(y)) {
            u64 bias = sign ? 1ULL << (bits(x.t) - 1) : 0;
            u64 a = x.imm ^ bias, b = y.imm ^ bias;
            bool ok = cc == EQ               ? a == b
                      : cc == NE             ? a != b
                      : cc == LO || cc == LT ? a < b
                      : cc == LS || cc == LE ? a <= b
                      : cc == HI || cc == GT ? a > b
                                             : a >= b;
            return ok ? ALWAYS : NEVER;
        }
        int a = sign ? signed_arg(x, 0) : get(x, 0);
        if (literal(y) && y.imm < 4096 && (!sign || !(y.imm >> (bits(y.t) - 1))))
            emit(imm(0xf1000000, 31, a, y.imm));
        else {
            int b = sign ? signed_arg(y, 1) : get(y, 1);
            emit(rr(0xeb000000, 31, a, b));
        }
    }
    return cc;
}
static void select_value(Inst *i) {
    int cond = get(i->args.v[0], 0);
    emit(imm(0xf1000000, 31, cond, 0)); // cmp xN,#0
    int a = get(i->args.v[1], 0), b = get(i->args.v[2], 1), d = dst(i->out);
    u32 op = i->t->k == F64 ? 0x1e600c00 : i->t->k == F32 ? 0x1e200c00 : 0x9a800000;
    emit(rr(op | (NE << 12), d, a, b));
    put(i->out, d);
}
// Parallel phi assignments on a taken edge. Stage only memory destinations,
// including every field of a record. Resolve register cycles with x0,
// which is reserved for the ABI and never holds an allocated value.
static Arg incoming(Inst *i, Block *from) {
    for (int j = 0; j < i->edges.n; j++)
        if (i->edges.v[j] == from)
            return i->args.v[j];
    fail(i->line, "missing incoming edge");
}
static void copies(Block *from, Block *to) {
    if (!to->nphi)
        return;
    typedef struct {
        Value *dst;
        Arg src;
        int reg;
    } Copy;
    Copy pending[64];
    int n = 0, slot = fn->phi_temp;
    for (int k = 0; k < to->nphi; k++) {
        Inst *phi = to->ins.v[k];
        Arg a = incoming(phi, from);
        if (phi->out->reg < 0) {
            for (int j = 0; j < fields(phi->t); j++, slot += 8)
                mem(false, field_type(phi->t, j), field(a, j, 0), 31, slot);
        } else {
            int r = a.v && a.v->reg >= 0 ? physical(a.v) : -1;
            if (r != physical(phi->out)) {
                if (n >= 64)
                    fail(phi->line, "too many parallel register phi copies");
                pending[n++] = (Copy){phi->out, a, r};
            }
        }
    }
    while (n) {
        int k, before = n;
        for (k = 0; k < n; k++) {
            Value *v = pending[k].dst;
            bool needed = false;
            for (int j = 0; j < n; j++)
                needed |= pending[j].reg == physical(v);
            if (!needed) {
                Copy c = pending[k];
                if (c.reg < 0)
                    put(v, get(c.src, 0));
                else
                    physical_copy(physical(v), c.reg);
                pending[k] = pending[--n];
                break;
            }
        }
        if (n == before) {
            // A cycle is the only case in which no destination is free.
            Value *v = pending[0].dst;
            physical_copy(0, physical(v));
            for (int j = 0; j < n; j++)
                if (pending[j].reg == physical(v))
                    pending[j].reg = 0;
        }
    }
    slot = fn->phi_temp;
    for (int k = 0; k < to->nphi; k++) {
        Inst *phi = to->ins.v[k];
        if (phi->out->reg >= 0)
            continue;
        for (int j = 0; j < fields(phi->t); j++, slot += 8) {
            Type *t = field_type(phi->t, j);
            int r = temp(t, 0);
            mem(true, t, r, 31, slot);
            set_field(phi->out, j, r);
        }
    }
}
static void jump(Block *from, Block *to, bool fallthrough) {
    copies(from, to);
    if (!fallthrough || to->id != from->id + 1)
        branch(0x14000000, &to->pc, false);
}
static void conditional(Block *from, Block *yes, Block *no, int cc) {
    if (cc == ALWAYS || cc == NEVER || yes == no) {
        jump(from, cc == NEVER ? no : yes, true);
        return;
    }
    if (yes->id == from->id + 1) {
        Block *swap = yes;
        yes = no;
        no = swap;
        cc ^= 1;
    }
    if (!yes->nphi)
        branch(0x54000000 | cc, &yes->pc, true);
    else {
        int site = pc();
        emit(0x54000000 | (cc ^ 1));
        jump(from, yes, false);
        fix_branch(site, pc(), true);
    }
    jump(from, no, true);
}
static bool emit_jump_table(Block *b, Inst *i) {
    int ncases = i->args.n - 1;
    if (ncases < 5 || ncases > 256)
        return false;
    u64 min_v = i->args.v[1].imm, max_v = min_v;
    for (int k = 2; k <= ncases; k++) {
        u64 v = i->args.v[k].imm;
        if (v < min_v)
            min_v = v;
        if (v > max_v)
            max_v = v;
    }
    if (max_v < min_v || max_v - min_v >= 256)
        return false;
    u64 span = (max_v - min_v) + 1;
    if (span > (u64)(2 * ncases))
        return false;
    Block **target = i->edges.v;
    int map[256];
    for (u64 k = 0; k < span; k++)
        map[k] = 0;
    for (int k = 1; k <= ncases; k++)
        map[i->args.v[k].imm - min_v] = k;

    // Assign stub indices only for distinct target blocks that need phi edge copies.
    int stub_pc[257];
    int stub_of[257];
    Block *stub_blk[257];
    int nstubs = 0;
    for (int k = 0; k <= ncases; k++) {
        stub_of[k] = -1;
        if (!target[k]->nphi)
            continue;
        int found = -1;
        for (int s = 0; s < nstubs; s++)
            if (stub_blk[s] == target[k]) {
                found = s;
                break;
            }
        if (found < 0) {
            found = nstubs++;
            stub_blk[found] = target[k];
            stub_pc[found] = 0;
        }
        stub_of[k] = found;
    }

    int r = get(i->args.v[0], 0);
    if (min_v == 0)
        move(&types[I64], 14, r);
    else if (min_v < 4096)
        emit(imm(0xd1000000, 14, r, (int)min_v));
    else {
        number(14, min_v);
        emit(rr(0xcb000000, 14, r, 14));
    }
    emit(imm(0xf1000000, 31, 14, (int)span));
    int def_branch = pc();
    if (stub_of[0] < 0)
        branch(0x54000000 | HS, &target[0]->pc, true);
    else
        emit(0x54000000 | HS); // patched below once default stub PC is known
    int adr_pc = pc();
    emit(0x10000000 | 15); // adr x15, table
    emit(0xb8ae79ee);      // ldrsw x14, [x15, x14, lsl #2]
    emit(0x8b0e01ef);      // add x15, x15, x14
    emit(0xd61f01e0);      // br x15

    int table_pc = pc();
    mod->code[adr_pc] |= ((u32)(table_pc - adr_pc) & 0x7ffff) << 5;
    int table_entries[256];
    for (u64 k = 0; k < span; k++) {
        table_entries[k] = pc();
        emit(0);
    }
    for (int s = 0; s < nstubs; s++) {
        stub_pc[s] = pc();
        jump(b, stub_blk[s], false);
    }
    if (stub_of[0] >= 0)
        fix_branch(def_branch, stub_pc[stub_of[0]], true);
    for (u64 k = 0; k < span; k++) {
        int cidx = map[k];
        if (stub_of[cidx] >= 0)
            mod->code[table_entries[k]] = (u32)((stub_pc[stub_of[cidx]] - table_pc) * 4);
        else
            PUSH(jtables, ((JumpEntry){table_pc, table_entries[k], &target[cidx]->pc}));
    }
    mod->jump_tables++;
    return true;
}
static void control(Block *b, Inst *i) {
    Block **target = i->edges.v;
    if (i->op == SWITCH) {
        if (emit_jump_table(b, i))
            return;
        int r = get(i->args.v[0], 0);
        for (int k = 1; k < i->args.n; k++) {
            int val = get(i->args.v[k], 1);
            emit(rr(0xeb000000, 31, r, val));
            int site = pc();
            emit(0x54000000 | NE);
            jump(b, target[k], false);
            fix_branch(site, pc(), true);
        }
        jump(b, target[0], true);
        return;
    }
    if (i->edges.n == 1) {
        jump(b, target[0], true);
        return;
    }
    Arg cond = i->args.v[0];
    int cc;
    if (literal(cond))
        cc = cond.imm ? ALWAYS : NEVER;
    else {
        int r = get(cond, 0);
        emit(imm(0xf1000000, 31, r, 0));
        cc = NE;
    }
    conditional(b, target[0], target[1], cc);
}
static VEC(Inst *) traps;
// ADDS/SUBS report signed overflow in V. A product fits when its high
// 64 bits equal the sign extension of the low half.
static void checked_math(Inst *i) {
    if (i->op == OVERFLOW && !i->out)
        return;
    int d = i->op == GUARDED && i->out ? dst(i->out) : 17;
    int a = get(i->args.v[0], 0), cc = VS;
    Arg y = i->args.v[1];
    if (i->arithmetic == MUL) {
        int b = get(y, 1);
        emit(rr(0x9b407c00, 14, a, b)); // smulh
        emit(rr(0x9b007c00, d, a, b));
        emit(rr(0xeb80fc00, 31, 14, d)); // cmp x14,Xd,asr #63
        cc = NE;
    } else if (literal(y) && y.imm < 4096) {
        emit(imm(i->arithmetic == ADD ? 0xb1000000 : 0xf1000000, d, a, y.imm));
    } else {
        int b = get(y, 1);
        emit(rr(i->arithmetic == ADD ? 0xab000000 : 0xeb000000, d, a, b));
    }
    if (i->op == OVERFLOW) {
        cset(16, cc);
        set_field(i->out, 0, d);
        set_field(i->out, 1, 16);
    } else {
        if (!i->trap->trap_pc) {
            i->trap->trap_pc = -1;
            PUSH(traps, i->trap);
        }
        branch(0x54000000 | cc, &i->trap->trap_pc, true);
        if (i->out)
            put(i->out, d);
    }
}
// All x0..x7, v0..v7 and v29..v31 are reserved by the allocator. x0
// accumulates the number of elements processed, x1/x2 advance in bytes.
static void vectors(int count, int flags) {
    static const int other[] = {4, 5, 6, 29};
    int order = flags & 3;
    int use_fma = (flags >> 2) & 1;
    int elem_code = (flags >> 3) & 7;
    int iop = (flags >> 6) & 7;
    int lanes = elem_code == 0 || elem_code == 3 ? 2 : elem_code == 4 ? 16 : 4;
    for (int j = 0; j < count; j++)
        emit(imm(0x3dc00000, j, 1, j)); // ldr q (x)
    for (int j = 0; j < count; j++)
        emit(imm(0x3dc00000, other[j], 2, j)); // ldr q (y)
    if (iop == 0) {
        bool is_f32 = elem_code == 1;
        if (use_fma) {
            u32 fmla = is_f32 ? 0x4e20cc00 : 0x4e60cc00;
            for (int j = 0; j < count; j++) {
                emit(rr(fmla, other[j], order & 1 ? j : 7, order & 1 ? 7 : j)); // fmla.2d/4s
                mod->fma_ops++;
            }
            for (int j = 0; j < count; j++)
                emit(imm(0x3d800000, other[j], 2, j)); // str q
        } else {
            u32 fmul = is_f32 ? 0x6e20dc00 : 0x6e60dc00;
            u32 fadd = is_f32 ? 0x4e20d400 : 0x4e60d400;
            for (int j = 0; j < count; j++)
                emit(rr(fmul, j, order & 1 ? j : 7, order & 1 ? 7 : j)); // fmul.2d/4s
            for (int j = 0; j < count; j++)
                emit(rr(fadd, j, order & 2 ? other[j] : j, order & 2 ? j : other[j])); // fadd.2d/4s
            for (int j = 0; j < count; j++)
                emit(imm(0x3d800000, j, 2, j)); // str q
        }
    } else {
        u32 vop = iop == 1   ? (elem_code == 2 ? 0x4ea08400 : elem_code == 3 ? 0x4ee08400 : 0x4e208400)
                  : iop == 2 ? 0x6e201c00 // eor.16b
                  : iop == 3 ? 0x4e201c00 // and.16b
                             : 0x4ea01c00; // orr.16b
        for (int j = 0; j < count; j++)
            emit(rr(vop, j, other[j], j));
        for (int j = 0; j < count; j++)
            emit(imm(0x3d800000, j, 2, j)); // str q
    }
    emit(imm(0x91000000, 1, 1, 16 * count));
    emit(imm(0x91000000, 2, 2, 16 * count));
    emit(imm(0x91000000, 0, 0, lanes * count));
    emit(imm(0xd1000000, 3, 3, lanes * count));
}
static int local_if(int cc) {
    int at = pc();
    emit(0x54000000 | cc);
    return at;
}
static void vector_prefix(Inst *i) {
    int flags = i->field;
    int elem_code = (flags >> 3) & 7;
    int iop = (flags >> 6) & 7;
    int lanes = elem_code == 0 || elem_code == 3 ? 2 : elem_code == 4 ? 16 : 4;
    int shift = elem_code == 0 || elem_code == 3 ? 3 : elem_code == 4 ? 0 : 2;
    int limit_arg = iop == 0 ? 3 : 2;
    int fallback[5];
    int nf = 0;
    number(0, 0);
    move(&types[I64], 3, get(i->args.v[limit_arg], 0));
    emit(imm(0xf1000000, 31, 3, lanes));
    fallback[nf++] = local_if(LT);
    if (shift > 0) {
        int rsh = 64 - shift;
        emit(imm(0xd3400000 | (rsh << 16), 6, 3, 63)); // lsr x6,x3,#(64-shift)
        emit(imm(0xf1000000, 31, 6, 0));
        fallback[nf++] = local_if(NE);
    }
    move(&types[PTR], 1, get(i->args.v[0], 0));
    move(&types[PTR], 2, get(i->args.v[1], 0));
    emit(rr(0xab000000 | (shift << 10), 4, 1, 3)); // adds x4,x1,x3,lsl #shift
    fallback[nf++] = local_if(HS);
    emit(rr(0xab000000 | (shift << 10), 5, 2, 3));
    fallback[nf++] = local_if(HS);
    emit(rr(0xeb000000, 31, 4, 2)); // end(x) <= y or end(y) <= x
    int separate = local_if(LS);
    emit(rr(0xeb000000, 31, 5, 1));
    fallback[nf++] = local_if(HI);
    fix_branch(separate, pc(), true);
    if (iop == 0) {
        int alpha = get(i->args.v[2], 0);
        emit((elem_code == 1 ? 0x4e040400 : 0x4e080400) | (alpha << 5) | 7); // dup.4s/2d v7,vA[0]
    }
    emit(imm(0xf1000000, 31, 3, 4 * lanes));
    int small = local_if(LO);
    int loop = pc();
    vectors(4, flags);
    emit(imm(0xf1000000, 31, 3, 4 * lanes));
    fix_branch(local_if(HS), loop, true);
    fix_branch(small, pc(), true);
    emit(imm(0xf1000000, 31, 3, lanes));
    int tail = local_if(LO);
    loop = pc();
    vectors(1, flags);
    emit(imm(0xf1000000, 31, 3, lanes));
    fix_branch(local_if(HS), loop, true);
    fix_branch(tail, pc(), true);
    for (int k = 0; k < nf; k++)
        fix_branch(fallback[k], pc(), true);
    put(i->out, 0);
}

static void indexed(Inst *i) {
    static const u32 stores[] = {[I1] = 0x38206800,  [I8] = 0x38206800,  [I16] = 0x78207800,
                                 [I32] = 0xb8207800, [I64] = 0xf8207800, [PTR] = 0xf8207800,
                                 [F32] = 0xbc207800, [F64] = 0xfc207800};
    bool store = i->op == INDEX_STORE;
    Type *t = store ? i->args.v[0].t : i->t;
    int base = get(i->args.v[store], 0), index = get(i->args.v[store + 1], 1);
    int r = store ? get(i->args.v[0], 2) : dst(i->out);
    emit(rr(stores[t->k] | (store ? 0 : 0x400000), r, base, index));
    if (!store) {
        if (t->k == I1)
            narrow(t, r);
        put(i->out, r);
    }
}

static void block_code(Block *b) {
    b->pc = pc();
    for (int k = 0; k < b->ins.n; k++) {
        Inst *i = b->ins.v[k];
        if (i->op >= ADD && i->op <= FDIV) {
            arithmetic(i);
            continue;
        }
        if (i->op >= FNEG && i->op <= BITCAST) {
            convert(i);
            continue;
        }
        if (i->op >= ROR && i->op <= FMSUB) {
            hardware_op(i);
            continue;
        }
        switch (i->op) {
        case MATERIALIZE:
            put(i->out, get(i->args.v[0], 0));
            break;
        case VECTOR_PREFIX:
            vector_prefix(i);
            break;
        case INDEX_LOAD:
        case INDEX_STORE:
            indexed(i);
            break;
        case NOP:
        case ALLOCA:
        case PHI:
            break;
        case LOAD:
        case STORE:
            memory(i);
            break;
        case GEP:
            gep(i);
            break;
        case ICMP:
        case FCMP: {
            int cc = compare(i);
            Inst *next = b->ins.v[k + 1];
            if (cc < ONE && i->out->uses == 1 && next->op == BR && next->args.n &&
                next->args.v[0].v == i->out) {
                conditional(b, next->edges.v[0], next->edges.v[1], cc);
                k++;
            } else {
                int d = dst(i->out);
                cset(d, cc);
                put(i->out, d);
            }
            break;
        }
        case SELECT:
            select_value(i);
            break;
        case EXTRACT: {
            Arg src = i->args.v[0];
            int foff = src.t->offset[i->field];
            if (i->t->k == STRUCT)
                copy_struct_region(i->out, 0, src, foff, i->t);
            else {
                int d = dst(i->out);
                if (src.v)
                    mem(true, i->t, d, 31, src.v->stack + foff);
                else
                    d = get((Arg){.t = i->t}, 0);
                put(i->out, d);
            }
            break;
        }
        case INSERT: {
            Arg base_a = i->args.v[0];
            Arg val_a = i->args.v[1];
            for (int f = 0; f < i->t->n; f++) {
                Type *ft = i->t->field[f];
                int foff = i->t->offset[f];
                if (f == i->field) {
                    if (ft->k == STRUCT)
                        copy_struct_region(i->out, foff, val_a, 0, ft);
                    else
                        mem(false, ft, get(val_a, 0), 31, i->out->stack + foff);
                } else {
                    if (ft->k == STRUCT)
                        copy_struct_region(i->out, foff, base_a, foff, ft);
                    else {
                        int r = temp(ft, 0);
                        if (base_a.v)
                            mem(true, ft, r, 31, base_a.v->stack + foff);
                        else
                            r = get((Arg){.t = ft}, 0);
                        mem(false, ft, r, 31, i->out->stack + foff);
                    }
                }
            }
            break;
        }
        case OVERFLOW:
        case GUARDED:
            checked_math(i);
            break;
        case CALL:
            call(i);
            break;
        case BR:
        case SWITCH:
            control(b, i);
            break;
        case RET:
            epilogue(i);
            break;
        case UNREACHABLE:
            emit(0xd4200000);
            break; // brk #0
        default:
            fail(i->line, "unhandled instruction");
        }
    }
}
// Shrink-wrap an identity return guarded by the first integer argument.
// No spills, saves or parameter moves are needed on that edge. Accept either
// a direct return or a branch into a single return phi.
static Block *early_return(void) {
    Block *entry = fn->blocks.v[0];
    if (!fn->calls || !fn->sym->nparam || fn->sym->t->k != I64 || fn->sym->param[0]->k != I64 ||
        entry->ins.n != 2)
        return NULL;
    Value *first = fn->values.v[0];
    Inst *cmp = entry->ins.v[0], *br = last_inst(entry);
    if (cmp->op != ICMP || br->op != BR || br->edges.n != 2 || cmp->out->uses != 1 ||
        br->args.v[0].v != cmp->out || cmp->args.v[0].v != first || !literal(cmp->args.v[1]) ||
        cmp->args.v[1].imm >= 4096)
        return NULL;
    for (int k = 0; k < 2; k++) {
        Block *b = br->edges.v[k];
        if (b->ins.n != 1)
            continue;
        Inst *term = last_inst(b);
        if (term->op == BR && term->edges.n == 1) {
            Block *join = term->edges.v[0];
            if (join->nphi != 1 || join->ins.n != 2 || last_inst(join)->op != RET ||
                last_inst(join)->args.v[0].v != join->ins.v[0]->out ||
                incoming(join->ins.v[0], b).v != first)
                continue;
        } else if (term->op != RET || term->args.v[0].v != first)
            continue;
        emit(imm(0xf1000000, 31, 0, cmp->args.v[1].imm));
        emit(0x54000040 | (predicate(cmp) ^ k ^ 1));
        emit(0xd65f03c0);
        return br->edges.v[!k];
    }
    return NULL;
}

void select_code(Module *m) {
    mod = m;
    m->code = alloc_bytes(MAX_CODE);
    for (int j = 0; j < m->symbols.n; j++) {
        Symbol *s = m->symbols.v[j];
        if (!s->live || !s->fn)
            continue;
        fn = s->fn;
        fn->pc = pc();
        Block *slow = early_return();
        prologue();
        if (slow) {
            fn->blocks.v[0]->pc = pc();
            jump(fn->blocks.v[0], slow, true);
        }
        for (int k = slow ? 1 : 0; k < fn->blocks.n; k++)
            block_code(fn->blocks.v[k]);
    }
    for (int j = 0; j < traps.n; j++) {
        Inst *trap = traps.v[j];
        trap->trap_pc = pc();
        call(trap);
        emit(0xd4200000);
    }
    for (int j = 0; j < functions.n; j++) {
        CodeRef r = functions.v[j];
        m->code[r.pc] |= ((u32)(r.target->pc - r.pc) & 0x7ffff) << 5;
    }
    for (int j = 0; j < branches.n; j++) {
        Branch br = branches.v[j];
        fix_branch(br.pc, *br.target, br.cond);
    }
    for (int j = 0; j < jtables.n; j++) {
        JumpEntry e = jtables.v[j];
        mod->code[e.entry_pc] = (u32)((*e.target - e.table_pc) * 4);
    }
}
