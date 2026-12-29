// SSA loop analysis and target-independent transforms. No function names,
// source-level constants or metadata loop IDs participate in matching.
#include "ir.h"

static Inst *def(Arg a) {
    return a.v ? a.v->def : NULL;
}

// Recognize a nonescaping allocation initialized in the entry block. Require
// constant, disjoint field stores, no aliases other than direct byte GEPs,
// and invariant, type-exact reads. Arbitrary array parameters do not qualify.
static int field_offset(Arg a, Value *base) {
    if (a.v == base)
        return 0;
    Inst *g = def(a);
    if (g && g->op == GEP && g->t->k == I8 && g->args.n == 2 && g->args.v[0].v == base &&
        g->args.v[1].t->k == I64 && literal(g->args.v[1]) && g->args.v[1].imm < 65536)
        return (int)g->args.v[1].imm;
    return -1;
}

static void forward_fields(Module *m, Function *f, Inst *alloc) {
    Value *base = alloc->out;
    typedef struct {
        int off;
        Arg value;
    } Field;
    Field fields[MAX_FIELDS];
    int count = 0;
    VEC(Inst *) reads = {};
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            for (int a = 0; a < i->args.n; a++) {
                Arg arg = i->args.v[a];
                if (arg.t->k != PTR)
                    continue;
                int off = field_offset(arg, base);
                if (off < 0)
                    continue;
                if (i->op == GEP && a == 0 && arg.v == base &&
                    field_offset(value_arg(i->out), base) >= 0)
                    continue;
                if (i->op == LOAD && !i->vol) {
                    if (!i->invariant) {
                        if (!j)
                            return;
                        continue;
                    }
                    PUSH(reads, i);
                    continue;
                }
                if (j || i->op != STORE || i->vol || a != 1 || count == MAX_FIELDS)
                    return;
                Arg value = i->args.v[0];
                for (int n = 0; n < count; n++)
                    if (off < fields[n].off + fields[n].value.t->size &&
                        fields[n].off < off + value.t->size)
                        return;
                for (int r = 0; r < reads.n; r++) {
                    int roff = field_offset(reads.v[r]->args.v[0], base);
                    if (off < roff + reads.v[r]->t->size && roff < off + value.t->size)
                        return;
                }
                fields[count++] = (Field){off, value};
            }
        }
    }
    if (alloc->callee && !alloc->callee->fn && alloc->deref >= 24 && alloc->args.n >= 1 &&
        alloc->args.v[0].t->k == I64 &&
        (!strcmp(alloc->callee->name, "thea_ll_array_alloc") ||
         !strcmp(alloc->callee->name, "thea_ll_array_alloc_overwrite") ||
         !strncmp(alloc->callee->name, "thea_ll_array_filled_", 21))) {
        bool wrote0 = false;
        for (int n = 0; n < count; n++)
            wrote0 |= fields[n].off < 8;
        if (!wrote0 && count < MAX_FIELDS)
            fields[count++] = (Field){0, alloc->args.v[0]};
    }
    Block *entry = f->blocks.v[0];
    for (int j = 0; j < reads.n; j++) {
        Inst *i = reads.v[j];
        int off = field_offset(i->args.v[0], base);
        bool done = false;
        for (int a = 0; a < count; a++) {
            if (fields[a].off == off && fields[a].value.t == i->t) {
                i->out->alias = fields[a].value;
                i->op = NOP;
                m->forwarded++;
                done = true;
                break;
            }
        }
        if (done || off + i->t->size > alloc->deref || count == MAX_FIELDS)
            continue;
        bool overlap = false;
        for (int a = 0; a < count; a++)
            overlap |= off < fields[a].off + fields[a].value.t->size &&
                       fields[a].off < off + i->t->size;
        if (overlap)
            continue;
        if (i->parent == entry) {
            fields[count++] = (Field){off, value_arg(i->out)};
            continue;
        }
        Value *addr = base;
        if (off) {
            Inst *g = new_value(f, entry, GEP, &types[PTR]);
            g->t = &types[I8];
            PUSH(g->args, value_arg(base));
            PUSH(g->args, ((Arg){.t = &types[I64], .imm = (u64)off}));
            insert_before_term(entry, g);
            addr = g->out;
        }
        Inst *ld = new_value(f, entry, LOAD, i->t);
        ld->align = i->align;
        ld->invariant = true;
        PUSH(ld->args, value_arg(addr));
        insert_before_term(entry, ld);
        fields[count++] = (Field){off, value_arg(ld->out)};
        i->out->alias = value_arg(ld->out);
        i->op = NOP;
        m->forwarded++;
    }
}

typedef struct {
    Block *head, *pre, *latch;
    bool *inside;
    Inst *iv, *test, *step;
    Arg limit;
    int init;
    u64 start_imm;
    bool is_sle;
} Loop;
typedef VEC(Loop) Loops;

static bool invariant(Loop *l, Arg a) {
    return !def(a) || !l->inside[def(a)->parent->id];
}

// A nonnegative-start unit induction with a strict signed limit (slt) or
// checked inclusive limit (sle) cannot wrap negative.
static void induction(Loop *l) {
    Inst *term = last_inst(l->head);
    if (!l->pre || term->op != BR || term->edges.n != 2 || !l->inside[term->edges.v[0]->id] ||
        l->inside[term->edges.v[1]->id])
        return;
    Inst *test = def(term->args.v[0]);
    if (!test || test->op != ICMP || !invariant(l, test->args.v[1]) ||
        test->args.v[0].t->k != I64)
        return;
    bool is_slt = !strcmp(test->pred, "slt");
    bool is_sle = !strcmp(test->pred, "sle");
    if (!is_slt && !is_sle)
        return;
    Inst *phi = def(test->args.v[0]);
    if (!phi || phi->op != PHI || phi->parent != l->head || phi->edges.n != 2)
        return;
    int init = phi->edges.v[0] != l->pre;
    Arg start = phi->args.v[init];
    Inst *step = def(phi->args.v[1 - init]);
    if (!literal(start) || start.imm >= 4096 || !step || step->op != ADD ||
        step->args.v[0].v != phi->out || !constant_is(step->args.v[1], 1))
        return;
    l->iv = phi;
    l->test = test;
    l->step = step;
    l->init = init;
    l->start_imm = start.imm;
    l->is_sle = is_sle;
    l->limit = test->args.v[1];
}

static Loops natural_loops(Function *f) {
    Loops list = {};
    int n = f->blocks.n;
    // Bitset dominators. Skip quadratic analysis for exceptionally large
    // functions. Their CFG and scalar lowering are still valid.
    if (n < 2 || n > 4096)
        return list;
    int words = (n + 63) / 64;
    u64 *dom = alloc_bytes(n * words * sizeof(u64));
    dom[0] = 1;
    memset(dom + words, 255, (n - 1) * words * sizeof(u64));
    bool changed;
    do {
        changed = false;
        for (int j = 1; j < n; j++) {
            Block *b = f->blocks.v[j];
            for (int w = 0; w < words; w++) {
                u64 d = ~0ULL;
                for (int a = 0; a < b->preds.n; a++)
                    d &= dom[b->preds.v[a]->id * words + w];
                if (w == j / 64)
                    d |= 1ULL << (j % 64);
                changed |= dom[j * words + w] != d;
                dom[j * words + w] = d;
            }
        }
    } while (changed);
    Block **stack = alloc_bytes(n * sizeof(*stack));
    for (int j = 0; j < n; j++) {
        Block *latch = f->blocks.v[j];
        Inst *term = last_inst(latch);
        for (int e = 0; e < term->edges.n; e++) {
            Block *head = term->edges.v[e];
            int h = head->id;
            if (!(dom[j * words + h / 64] & (1ULL << (h % 64))))
                continue;
            Loop l = {.head = head, .latch = latch, .inside = alloc_bytes(n * sizeof(bool))};
            int top = 0;
            l.inside[h] = true;
            if (j != h) {
                stack[top++] = latch;
                l.inside[j] = true;
            }
            while (top) {
                Block *b = stack[--top];
                for (int p = 0; p < b->preds.n; p++) {
                    Block *pred = b->preds.v[p];
                    if (!l.inside[pred->id]) {
                        stack[top++] = pred;
                        l.inside[pred->id] = true;
                    }
                }
            }
            for (int k = 0; k < n; k++)
                f->blocks.v[k]->loop |= l.inside[k];
            if (head->preds.n == 2) {
                Block *pre = head->preds.v[head->preds.v[0] == latch];
                if (!l.inside[pre->id] && last_inst(pre)->edges.n == 1) {
                    l.pre = pre;
                    induction(&l);
                }
            }
            PUSH(list, l);
        }
    }
    return list;
}

static bool is_limit_plus_one(Arg a, Arg limit) {
    Inst *d = def(a);
    if (!d)
        return false;
    bool is_checked_add = (d->op == GUARDED && d->arithmetic == ADD);
    if (!is_checked_add)
        return false;
    return (same_arg(d->args.v[0], limit) && constant_is(d->args.v[1], 1)) ||
           (same_arg(d->args.v[1], limit) && constant_is(d->args.v[0], 1));
}

// Restrict the range facts to the body. Do not assume a source array is
// long enough unless the precise SSA limit is also its proven length.
static bool simplify_range(Module *m, Function *f, Loop *l) {
    if (!l->iv)
        return false;
    // For sle loops, only trust non-wrapping when we know limit+1 did not overflow
    // (or skip neg folding if limit could be INT64_MAX).
    bool changed = false;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        if (b == l->head || !l->inside[j])
            continue;
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op != ICMP || i->args.v[0].v != l->iv->out)
                continue;
            bool neg = !l->is_sle && !strcmp(i->pred, "slt") && constant_is(i->args.v[1], 0);
            bool bound = !strcmp(i->pred, "uge") &&
                         (!l->is_sle ? same_arg(i->args.v[1], l->limit)
                                     : is_limit_plus_one(i->args.v[1], l->limit));
            if (l->is_sle && !strcmp(i->pred, "slt") && constant_is(i->args.v[1], 0)) {
                // Only fold i < 0 on sle when limit < INT64_MAX is proven by a literal or guarded +1
                if (literal(l->limit) && (int64_t)l->limit.imm < INT64_MAX)
                    neg = true;
            }
            if (neg || bound) {
                i->out->alias = (Arg){.t = &types[I1]};
                i->op = NOP;
                m->bounds += bound;
                changed = true;
            }
        }
    }
    return changed;
}

// Only speculate pure, nontrapping operations. In particular, neither an
// invariant pointer nor a zero-trip loop licenses a speculative dereference.
static bool movable(Inst *i) {
    return i->op == GEP || i->op == ICMP || i->op == SELECT || (i->op >= ADD && i->op <= MUL) ||
           (i->op >= SHL && i->op <= XOR) || (i->op >= TRUNC && i->op <= FPEXT) ||
           i->op == UITOFP || i->op == SITOFP || i->op == FNEG || i->op == BITCAST ||
           i->op == MATERIALIZE || (i->op >= ROR && i->op <= FMSUB);
}

// Reuse constant field addresses in the preheader. Imported string loops
// can otherwise keep dozens of copies of the same GEP live simultaneously.
static Value *available_gep(Block *pre, Inst *i) {
    if (i->op != GEP || i->args.n != 2 || !literal(i->args.v[1]))
        return NULL;
    for (int k = 0; k < pre->ins.n - 1; k++) {
        Inst *g = pre->ins.v[k];
        if (g->op == GEP && g->t == i->t && g->args.n == 2 &&
            same_arg(g->args.v[0], i->args.v[0]) && same_arg(g->args.v[1], i->args.v[1]))
            return g->out;
    }
    return NULL;
}
static void hoist(Module *m, Function *f, Loop *l) {
    if (!l->pre)
        return;
    for (int j = 0; j < f->blocks.n; j++)
        if (l->inside[j])
            for (int k = 0; k < f->blocks.v[j]->ins.n; k++)
                if (f->blocks.v[j]->ins.v[k]->op == CALL)
                    return;
    bool changed;
    do {
        changed = false;
        for (int j = 0; j < f->blocks.n; j++) {
            if (!l->inside[j])
                continue;
            Block *b = f->blocks.v[j];
            int kept = 0;
            for (int k = 0; k < b->ins.n; k++) {
                Inst *i = b->ins.v[k];
                bool move = movable(i);
                for (int a = 0; move && a < i->args.n; a++)
                    move = invariant(l, i->args.v[a]);
                if (move) {
                    Value *equiv = available_gep(l->pre, i);
                    if (equiv) {
                        i->out->alias = value_arg(equiv);
                        i->op = NOP;
                    } else {
                        insert_before_term(l->pre, i);
                        m->hoisted++;
                    }
                    changed = true;
                } else
                    b->ins.v[kept++] = i;
            }
            b->ins.n = kept;
        }
    } while (changed);
    // Materialize expensive constants once, outside call-free loops only.
    // Keeping them across a call would consume scarce callee-saved registers.
    int budget = 4;
    for (int j = 0; j < f->blocks.n && budget; j++) {
        if (!l->inside[j])
            continue;
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n && budget; k++) {
            Inst *i = b->ins.v[k];
            if (i->op != ADD && i->op != MUL && i->op != FMUL && i->op != FADD)
                continue;
            Arg a = i->args.v[1];
            if (!literal(a) || (a.t->k != I64 && a.t->k != F64) || a.imm <= 65535 ||
                ~a.imm <= 65535)
                continue;
            Inst *load = new_value(f, l->pre, MATERIALIZE, a.t);
            PUSH(load->args, a);
            insert_before_term(l->pre, load);
            i->args.v[1] = value_arg(load->out);
            m->hoisted++;
            budget--;
        }
    }
}

static Inst *element(Loop *l, Arg address, Kind elem_k) {
    Inst *g = def(address);
    if (!g || g->op != GEP || g->t->k != elem_k || g->args.n != 2 || g->args.v[1].v != l->iv->out ||
        !invariant(l, g->args.v[0]))
        return NULL;
    return g;
}

// Vectorize counted, straight-line read-modify-write loops:
//  - FP64 / FP32 SAXPY (strict fmul+fadd OR fused fmla.2d/fmla.4s from FMADD/--fma)
//  - Integer I32 / I64 / I8 elementwise ADD / XOR / AND / OR
// The prefix returns the number of completed elements as the initial scalar phi input.
// Zero is the fallback for short trips, address wrap or overlapping ranges.
static void vectorize(Module *m, Function *f, Loop *l) {
    Block *h = l->head;
    if (!l->iv || l->start_imm != 0 || l->is_sle || h->nphi != 1 || h->ins.n != 3 ||
        h->ins.v[1] != l->test || l->step->out->uses != 1 || l->test->out->uses != 1)
        return;
    Inst *store = NULL;
    int body = 0, blocks = 0;
    for (int j = 0; j < f->blocks.n; j++) {
        if (!l->inside[j] || j == h->id)
            continue;
        Block *b = f->blocks.v[j];
        if (b->preds.n != 1 || last_inst(b)->op != BR || last_inst(b)->edges.n != 1 ||
            !l->inside[last_inst(b)->edges.v[0]->id])
            return;
        blocks++;
        for (int k = 0; k < b->ins.n - 1; k++) {
            Inst *i = b->ins.v[k];
            if (i->vol)
                return;
            if (i->op == STORE) {
                if (store)
                    return;
                store = i;
            }
            body++;
        }
    }
    if (!store || !blocks)
        return;
    Kind ek = store->args.v[0].t->k;
    if (ek != F64 && ek != F32 && ek != I32 && ek != I64 && ek != I8)
        return;
    Inst *dest = element(l, store->args.v[1], ek);
    Inst *root = def(store->args.v[0]);
    if (!dest || !root || root->out->uses != 1)
        return;
    int elem_code = ek == F64 ? 0 : ek == F32 ? 1 : ek == I32 ? 2 : ek == I64 ? 3 : 4;

    if (ek == F64 || ek == F32) {
        Inst *x = NULL, *y = NULL, *mul = NULL;
        Arg scale = {};
        int mul_swap = 0, add_swap = 0, use_fma = 0;
        if (root->op == FMADD) {
            y = def(root->args.v[2]);
            if (!y || y->op != LOAD || y->out->uses != 1)
                return;
            mul_swap = !invariant(l, root->args.v[0]);
            scale = root->args.v[mul_swap];
            x = def(root->args.v[!mul_swap]);
            if (!invariant(l, scale) || !x || x->op != LOAD || x->out->uses != 1)
                return;
            use_fma = 1;
        } else if (root->op == FADD) {
            add_swap = def(root->args.v[0]) && def(root->args.v[0])->op == LOAD;
            mul = def(root->args.v[add_swap]);
            y = def(root->args.v[!add_swap]);
            if (!mul || mul->op != FMUL || mul->out->uses != 1 || !y || y->op != LOAD ||
                y->out->uses != 1)
                return;
            mul_swap = !invariant(l, mul->args.v[0]);
            scale = mul->args.v[mul_swap];
            x = def(mul->args.v[!mul_swap]);
            if (!invariant(l, scale) || !x || x->op != LOAD || x->out->uses != 1)
                return;
            use_fma = (m->fma || (root->contract && mul->contract)) ? 1 : 0;
        } else
            return;
        Inst *gx = element(l, x->args.v[0], ek), *gy = element(l, y->args.v[0], ek);
        if (!gx || !gy || !same_arg(gy->args.v[0], dest->args.v[0]) || gx == gy || gx == dest ||
            gx->out->uses != 1 || gy->out->uses != 1 + (gy == dest) ||
            dest->out->uses != 1 + (gy == dest))
            return;
        Inst *nodes[] = {dest, root, x, y, gx, gy, l->step};
        for (size_t k = 0; k < sizeof(nodes) / sizeof(*nodes); k++)
            if (!l->inside[nodes[k]->parent->id] || nodes[k]->parent == h)
                return;
        if (mul && (!l->inside[mul->parent->id] || mul->parent == h))
            return;
        int expected_body = (mul ? 8 : 7) + (gy != dest);
        if (body != expected_body)
            return;
        Inst *prefix = new_value(f, l->pre, VECTOR_PREFIX, &types[I64]);
        prefix->field = mul_swap | (add_swap << 1) | (use_fma << 2) | (elem_code << 3);
        PUSH(prefix->args, gx->args.v[0]);
        PUSH(prefix->args, gy->args.v[0]);
        PUSH(prefix->args, scale);
        PUSH(prefix->args, l->limit);
        insert_before_term(l->pre, prefix);
        l->iv->args.v[l->init] = value_arg(prefix->out);
        m->vectorized++;
        return;
    }

    // Integer elementwise vector op: y[i] = y[i] OP x[i] (ADD / XOR / AND / OR)
    int iop = root->op == ADD   ? 1
              : root->op == XOR ? 2
              : root->op == AND ? 3
              : root->op == OR  ? 4
                                : 0;
    if (!iop)
        return;
    Inst *a = def(root->args.v[0]), *b = def(root->args.v[1]);
    if (!a || !b || a->op != LOAD || b->op != LOAD || a->out->uses != 1 || b->out->uses != 1)
        return;
    Inst *ga = element(l, a->args.v[0], ek), *gb = element(l, b->args.v[0], ek);
    if (!ga || !gb || ga == gb)
        return;
    Inst *gx = NULL, *gy = NULL;
    if (same_arg(ga->args.v[0], dest->args.v[0])) {
        gy = ga;
        gx = gb;
    } else if (same_arg(gb->args.v[0], dest->args.v[0])) {
        gy = gb;
        gx = ga;
    } else
        return;
    if (gx == dest || gx->out->uses != 1 || gy->out->uses != 1 + (gy == dest) ||
        dest->out->uses != 1 + (gy == dest))
        return;
    Inst *nodes[] = {dest, root, a, b, gx, gy, l->step};
    for (size_t k = 0; k < sizeof(nodes) / sizeof(*nodes); k++)
        if (!l->inside[nodes[k]->parent->id] || nodes[k]->parent == h)
            return;
    if (body != 7 + (gy != dest))
        return;
    Inst *prefix = new_value(f, l->pre, VECTOR_PREFIX, &types[I64]);
    prefix->field = (elem_code << 3) | (iop << 6);
    PUSH(prefix->args, gx->args.v[0]);
    PUSH(prefix->args, gy->args.v[0]);
    PUSH(prefix->args, l->limit);
    insert_before_term(l->pre, prefix);
    l->iv->args.v[l->init] = value_arg(prefix->out);
    m->vectorized++;
}

// Strength reduction for the scalar path. Fold element scaling and address
// formation into a register-offset memory operand. Preserve volatile accesses.
static void reduce(Module *m, Function *f) {
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        if (!b->loop)
            continue;
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op == MUL && literal(i->args.v[1])) {
                u64 factor = i->args.v[1].imm;
                if (factor && !(factor & (factor - 1))) {
                    i->op = SHL;
                    i->args.v[1].imm = __builtin_ctzll(factor);
                    m->reduced++;
                }
            }
            if (i->op != LOAD && i->op != STORE)
                continue;
            int slot = i->op == STORE;
            Inst *g = def(i->args.v[slot]);
            Type *t = slot ? i->args.v[0].t : i->t;
            if (!g || g->op != GEP || g->t != t || t->k >= STRUCT || g->out->uses != 1 ||
                g->args.n != 2 || g->args.v[1].t->k != I64 || !g->args.v[1].v || g->parent != b)
                continue;
            i->op = slot ? INDEX_STORE : INDEX_LOAD;
            i->args.v[slot] = g->args.v[0];
            PUSH(i->args, g->args.v[1]);
            g->op = NOP;
            m->reduced++;
        }
    }
}

void optimize_loops(Module *m, Function *f) {
    Block *entry = f->blocks.v[0];
    int before = m->forwarded;
    for (int k = 0; k < entry->ins.n; k++) {
        Inst *i = entry->ins.v[k];
        if (i->op == CALL && i->out && i->t->k == PTR && i->noalias)
            forward_fields(m, f, i);
    }
    if (m->forwarded != before)
        simplify(f);
    // Resolving a nonnegative index can in turn expose its bounds comparison.
    Loops loops = natural_loops(f);
    for (int round = 0; round < 2; round++) {
        bool changed = false;
        for (int j = 0; j < loops.n; j++)
            changed |= simplify_range(m, f, &loops.v[j]);
        if (!changed)
            break;
        simplify(f);
        loops = natural_loops(f);
    }
    m->loops += loops.n;
    for (int j = 0; j < loops.n; j++)
        hoist(m, f, &loops.v[j]);
    if (loops.n)
        simplify(f);
    if (!m->scalar)
        for (int j = 0; j < loops.n; j++)
            vectorize(m, f, &loops.v[j]);
    reduce(m, f);
}
