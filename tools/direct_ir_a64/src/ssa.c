// Pruned SSA construction. The input is already in SSA except for the
// frontend's mutable locals. Only nonescaping, type-exact slots qualify.
#include "ir.h"

Inst *new_value(Function *f, Block *b, Op op, Type *t) {
    Inst *i = NEW(Inst);
    Value *v = NEW(Value);
    *i = (Inst){.op = op, .parent = b, .t = t, .out = v, .line = last_inst(b)->line};
    *v = (Value){.t = t, .id = f->values.n, .def = i, .defined = true, .reg = -1, .name = "<ssa>"};
    PUSH(f->values, v);
    return i;
}

void insert_before_term(Block *b, Inst *i) {
    Inst *term = last_inst(b);
    b->ins.v[b->ins.n - 1] = i;
    i->parent = b;
    PUSH(b->ins, term);
}

static void predecessors(Function *f) {
    for (int j = 0; j < f->blocks.n; j++)
        f->blocks.v[j]->preds.n = 0;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        Inst *term = last_inst(b);
        for (int e = 0; e < term->edges.n; e++) {
            Block *to = term->edges.v[e];
            if (!to->preds.n || to->preds.v[to->preds.n - 1] != b)
                PUSH(to->preds, b);
        }
    }
}

// Compact away deleted instructions, renumber values and rebuild use counts
// after SSA rewrites. Parameters stay in their original ABI order.
void refresh(Function *f) {
    int n = 0;
    for (int j = 0; j < f->values.n; j++) {
        Value *v = f->values.v[j];
        if (v->def && v->def->op == NOP)
            continue;
        v->id = n;
        v->uses = 0;
        f->values.v[n++] = v;
    }
    f->values.n = n;
    int pos = 1;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        b->first = pos;
        b->nphi = 0;
        n = 0;
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op == NOP)
                continue;
            b->ins.v[n++] = i;
            b->nphi += i->op == PHI;
            i->pos = pos++;
            i->parent = b;
            for (int a = 0; a < i->args.n; a++)
                if (i->args.v[a].v)
                    i->args.v[a].v->uses++;
        }
        b->ins.n = n;
        b->last = pos - 1;
    }
}

static void prune_cfg(Function *f) {
    for (int j = 0; j < f->blocks.n; j++)
        f->blocks.v[j]->reachable = false;
    VEC(Block *) work = {};
    f->blocks.v[0]->reachable = true;
    PUSH(work, f->blocks.v[0]);
    for (int j = 0; j < work.n; j++) {
        Inst *term = last_inst(work.v[j]);
        if (term->op == BR && term->args.n && literal(term->args.v[0])) {
            term->edges.v[0] = term->edges.v[!term->args.v[0].imm];
            term->edges.n = 1;
            term->args.n = 0;
        }
        for (int e = 0; e < term->edges.n; e++) {
            Block *to = term->edges.v[e];
            if (!to->reachable) {
                to->reachable = true;
                PUSH(work, to);
            }
        }
    }
    int n = 0;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        if (!b->reachable) {
            for (int k = 0; k < b->ins.n; k++)
                b->ins.v[k]->op = NOP;
            continue;
        }
        b->id = n;
        f->blocks.v[n++] = b;
        for (int k = 0; k < b->nphi; k++) {
            Inst *phi = b->ins.v[k];
            int kept = 0;
            for (int a = 0; a < phi->edges.n; a++) {
                Block *pred = phi->edges.v[a];
                if (!pred->reachable)
                    continue;
                Inst *term = last_inst(pred);
                for (int e = 0; e < term->edges.n; e++)
                    if (term->edges.v[e] == b) {
                        phi->edges.v[kept] = pred;
                        phi->args.v[kept++] = phi->args.v[a];
                        break;
                    }
            }
            phi->edges.n = phi->args.n = kept;
        }
    }
    f->blocks.n = n;
    predecessors(f);
}

typedef struct {
    Arg in, last;
    Inst *phi;
    bool needed;
} State;
static Arg outgoing(State *s) {
    return s->last.t ? s->last : s->in;
}
static bool promotable(Function *f, Value *slot) {
    Type *t = slot->def->t;
    if (t->k >= STRUCT || slot->def->bytes != t->size)
        return false;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            for (int a = 0; a < i->args.n; a++)
                if (i->args.v[a].v == slot &&
                    (i->vol || !((i->op == LOAD && a == 0 && i->t == t) ||
                                 (i->op == STORE && a == 1 && i->args.v[0].t == t))))
                    return false;
        }
    }
    return true;
}

static void promote(Function *f, Value *slot) {
    Type *t = slot->def->t;
    State *st = alloc_bytes(f->blocks.n * sizeof(State));
    VEC(Block *) work = {};
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op == STORE && i->args.v[1].v == slot)
                st[j].last = i->args.v[0];
            if (i->op == LOAD && i->args.v[0].v == slot && !st[j].last.t && !st[j].needed) {
                st[j].needed = true;
                PUSH(work, b);
            }
        }
    }
    // A read before a local write requests a reaching definition. Stop the
    // backwards walk at writes, creating provisional phis only at live joins.
    for (int j = 0; j < work.n; j++) {
        Block *b = work.v[j];
        State *s = &st[b->id];
        if (!b->preds.n)
            s->in = (Arg){.t = t}; // one valid choice for uninitialized storage
        if (b->preds.n > 1) {
            Inst *phi = new_value(f, b, PHI, t);
            s->phi = phi;
            s->in = value_arg(phi->out);
            PUSH(b->ins, phi);
            memmove(b->ins.v + 1, b->ins.v, (b->ins.n - 1) * sizeof(Inst *));
            b->ins.v[0] = phi;
            b->nphi++;
        }
        for (int a = 0; a < b->preds.n; a++) {
            Block *pred = b->preds.v[a];
            State *p = &st[pred->id];
            if (!p->last.t && !p->needed) {
                p->needed = true;
                PUSH(work, pred);
            }
        }
    }
    for (int j = 0; j < work.n; j++) {
        Block *b = work.v[j];
        if (st[b->id].in.t)
            continue;
        Block *p = b;
        while (!outgoing(&st[p->preds.v[0]->id]).t)
            p = p->preds.v[0];
        Block *source = p->preds.v[0];
        Arg in = outgoing(&st[source->id]);
        for (p = b; p != source; p = p->preds.v[0])
            st[p->id].in = in;
    }
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        Inst *phi = st[j].phi;
        if (phi)
            for (int a = 0; a < b->preds.n; a++) {
                Block *pred = b->preds.v[a];
                PUSH(phi->edges, pred);
                PUSH(phi->args, outgoing(&st[pred->id]));
            }
        Arg current = st[j].in;
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op == STORE && i->args.v[1].v == slot) {
                current = i->args.v[0];
                i->op = NOP;
            } else if (i->op == LOAD && i->args.v[0].v == slot) {
                i->out->alias = current;
                i->op = NOP;
            }
        }
    }
    slot->def->op = NOP;
}

static Arg canonical(Arg a) {
    bool sign = a.signext;
    while (a.v && a.v->alias.t)
        a = a.v->alias;
    a.signext = sign;
    return a;
}

static bool pure(Op op) {
    return op == ALLOCA || (op >= GEP && op <= BITCAST && op != FREM) || op == MATERIALIZE ||
           (op >= ROR && op <= FMSUB);
}

static bool match_rotate_or(Inst *i) {
    if (i->op != OR || (i->t->k != I32 && i->t->k != I64))
        return false;
    Arg a0 = i->args.v[0], a1 = i->args.v[1];
    if (!a0.v || !a1.v || !a0.v->def || !a1.v->def)
        return false;
    Inst *d0 = a0.v->def, *d1 = a1.v->def;
    Inst *shr = NULL, *shl = NULL;
    if (d0->op == LSHR && d1->op == SHL) {
        shr = d0;
        shl = d1;
    } else if (d0->op == SHL && d1->op == LSHR) {
        shl = d0;
        shr = d1;
    } else
        return false;
    if (!same_arg(shr->args.v[0], shl->args.v[0]))
        return false;
    u64 w = (u64)bits(i->t);
    Arg r_amt = shr->args.v[1], l_amt = shl->args.v[1];
    if (literal(r_amt) && literal(l_amt)) {
        if (r_amt.imm > 0 && l_amt.imm > 0 && r_amt.imm + l_amt.imm == w) {
            i->op = ROR;
            i->args.v[0] = shr->args.v[0];
            i->args.v[1] = r_amt;
            return true;
        }
        return false;
    }
    // Variable rotate: (x >> s) | (x << (W - s))
    Inst *sub_i = l_amt.v ? l_amt.v->def : NULL;
    Arg base_s = r_amt;
    if (i->t->k == I32 && sub_i && sub_i->op == TRUNC && sub_i->args.v[0].v &&
        sub_i->args.v[0].v->def) {
        sub_i = sub_i->args.v[0].v->def;
        if (r_amt.v && r_amt.v->def && r_amt.v->def->op == TRUNC)
            base_s = r_amt.v->def->args.v[0];
    }
    if (sub_i && (sub_i->op == SUB || (sub_i->op == GUARDED && sub_i->arithmetic == SUB)) &&
        constant_is(sub_i->args.v[0], w) && same_arg(sub_i->args.v[1], base_s)) {
        i->op = ROR;
        i->args.v[0] = shr->args.v[0];
        i->args.v[1] = r_amt;
        return true;
    }
    return false;
}

static void contract_fma(Module *m, Function *f) {
    bool changed = false;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op != FADD && i->op != FSUB)
                continue;
            if (!m->fma && !i->contract)
                continue;
            if (i->op == FADD) {
                for (int side = 0; side < 2; side++) {
                    Arg opnd = i->args.v[side];
                    Inst *mul = opnd.v ? opnd.v->def : NULL;
                    if (mul && mul->op == FMUL && mul->out->uses == 1 &&
                        (m->fma || mul->contract)) {
                        Arg addend = i->args.v[!side];
                        i->op = FMADD;
                        i->args.v[0] = mul->args.v[0];
                        i->args.v[1] = mul->args.v[1];
                        PUSH(i->args, addend);
                        mul->op = NOP;
                        changed = true;
                        break;
                    }
                }
            } else {
                Arg rhs = i->args.v[1];
                Inst *mul = rhs.v ? rhs.v->def : NULL;
                if (mul && mul->op == FMUL && mul->out->uses == 1 && (m->fma || mul->contract)) {
                    Arg minuend = i->args.v[0];
                    i->op = FMSUB;
                    i->args.v[0] = mul->args.v[0];
                    i->args.v[1] = mul->args.v[1];
                    PUSH(i->args, minuend);
                    mul->op = NOP;
                    changed = true;
                }
            }
        }
    }
    if (changed)
        simplify(f);
}

void simplify(Function *f) {
    bool changed;
    do {
        changed = false;
        for (int j = 0; j < f->blocks.n; j++) {
            Block *b = f->blocks.v[j];
            for (int k = 0; k < b->ins.n; k++) {
                Inst *i = b->ins.v[k];
                if (i->op == NOP)
                    continue;
                for (int a = 0; a < i->args.n; a++)
                    i->args.v[a] = canonical(i->args.v[a]);
                Arg repl = {};
                Arg *args = i->args.v;
                if (i->op == PHI) {
                    for (int a = 0; a < i->args.n; a++) {
                        if (args[a].v == i->out)
                            continue;
                        if (repl.t && !same_arg(args[a], repl)) {
                            repl = (Arg){};
                            break;
                        }
                        repl = args[a];
                    }
                } else if (i->op == SELECT && literal(args[0]))
                    repl = args[args[0].imm ? 1 : 2];
                else if (i->op == FPTRUNC && literal(args[0])) {
                    double dv;
                    memcpy(&dv, &args[0].imm, 8);
                    float fv = (float)dv;
                    u32 raw = 0;
                    memcpy(&raw, &fv, 4);
                    repl = (Arg){.t = &types[F32], .imm = raw};
                } else if (i->op == FPEXT && literal(args[0])) {
                    u32 raw = (u32)args[0].imm;
                    float fv;
                    memcpy(&fv, &raw, 4);
                    double dv = (double)fv;
                    u64 raw64 = 0;
                    memcpy(&raw64, &dv, 8);
                    repl = (Arg){.t = &types[F64], .imm = raw64};
                } else if (i->op == FNEG && literal(args[0])) {
                    u64 flip = i->t->k == F64 ? (1ULL << 63) : (1ULL << 31);
                    repl = (Arg){.t = i->t, .imm = args[0].imm ^ flip};
                } else if (i->op == OR && match_rotate_or(i)) {
                    changed = true;
                    continue;
                } else if (i->op == ICMP && literal(args[0]) && literal(args[1])) {
                    u64 bias = i->pred[0] == 's' ? 1ULL << (bits(args[0].t) - 1) : 0;
                    u64 x = args[0].imm ^ bias, y = args[1].imm ^ bias;
                    const char *p = i->pred;
                    if (*p == 's' || *p == 'u')
                        p++;
                    if (!strcmp(p, "eq") || !strcmp(p, "ne") || !strcmp(p, "lt") ||
                        !strcmp(p, "le") || !strcmp(p, "gt") || !strcmp(p, "ge"))
                        repl = (Arg){.t = &types[I1],
                                     .imm = !strcmp(p, "eq")   ? x == y
                                            : !strcmp(p, "ne") ? x != y
                                            : !strcmp(p, "lt") ? x < y
                                            : !strcmp(p, "le") ? x <= y
                                            : !strcmp(p, "gt") ? x > y
                                                               : x >= y};
                }
                if (repl.t) {
                    i->out->alias = repl;
                    i->op = NOP;
                    changed = true;
                }
            }
        }
    } while (changed);
    refresh(f);
    prune_cfg(f);
    refresh(f);
    // Most dead values form short chains of now-unused address arithmetic.
    do {
        changed = false;
        for (int j = f->values.n - 1; j >= 0; j--) {
            Value *v = f->values.v[j];
            Inst *i = v->def;
            if (!i || v->uses || !pure(i->op))
                continue;
            for (int a = 0; a < i->args.n; a++)
                if (i->args.v[a].v)
                    i->args.v[a].v->uses--;
            i->op = NOP;
            changed = true;
        }
    } while (changed);
    refresh(f);
}

void optimize(Module *m, Function *f) {
    refresh(f);
    prune_cfg(f);
    Block *entry = f->blocks.v[0];
    for (int k = 0; k < entry->ins.n; k++) {
        Inst *i = entry->ins.v[k];
        if (i->op == ALLOCA && promotable(f, i->out)) {
            promote(f, i->out);
            m->promoted++;
        }
    }
    simplify(f);
    contract_fma(m, f);
    optimize_loops(m, f);
    refresh(f);
}
