#include "ir.h"
#include <limits.h>

Location abi_next(ABI *abi, Type *t, bool variadic) {
    int *count = fp(t) ? &abi->simd : &abi->gp;
    if (!variadic && *count < 8)
        return (Location){(*count)++, 0};
    int off = align_to(abi->stack, variadic ? 8 : t->align);
    abi->stack = off + (variadic ? 8 : t->size);
    return (Location){-1, off};
}
static void prepare(Function *f) {
    for (int j = 0; j < f->values.n; j++) {
        Value *v = f->values.v[j];
        Inst *d = v->def;
        v->start = v->end = d ? d->pos : 0;
    }
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (b->loop && i->out)
                i->out->loop_use = true;
            for (int a = 0; a < i->args.n; a++)
                if (i->args.v[a].v && (i->op == PHI ? i->edges.v[a]->loop : b->loop))
                    i->args.v[a].v->loop_use = true;
            if (i->op == CALL) {
                f->calls = true;
                ABI abi = {};
                for (int a = 0; a < call_args(i); a++) {
                    Type *t = i->args.v[a].t;
                    for (int l = 0; l < fields(t); l++)
                        abi_next(&abi, field_type(t, l), i->callee && a >= i->callee->nparam);
                }
                if (f->outgoing < abi.stack)
                    f->outgoing = abi.stack;
            }
        }
    }
}
static void touch(Value *v, int pos) {
    if (pos < v->start)
        v->start = pos;
    if (pos > v->end)
        v->end = pos;
}
static u64 bit(int id) {
    return 1ULL << (id % 64);
}
static void add_use(Block *b, Value *v, int pos) {
    if (!v)
        return;
    touch(v, pos);
    int w = v->id / 64;
    if (!(b->def[w] & bit(v->id)))
        b->use[w] |= bit(v->id);
}
static void expand(Function *f, u64 set, int word, int pos) {
    while (set) {
        int id = 64 * word + __builtin_ctzll(set);
        Value *v = f->values.v[id];
        if (pos < 0)
            v->across = true;
        else
            touch(v, pos);
        set &= set - 1;
    }
}
static void intervals(Function *f) {
    int words = (f->values.n + 63) / 64;
    if (!words)
        return;
    size_t bytes = words * sizeof(u64);
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        b->use = alloc_bytes(bytes * 4);
        b->def = b->use + words;
        b->in = b->def + words;
        b->out = b->in + words;
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            if (i->op != PHI && i->op != NOP)
                for (int a = 0; a < i->args.n; a++)
                    add_use(b, i->args.v[a].v, i->pos);
            if (i->out) {
                int id = i->out->id;
                b->def[id / 64] |= bit(id);
                if (i->op == PHI)
                    i->out->start = b->first;
            }
        }
    }
    // Phi arguments are reads on a predecessor edge, never in the header.
    // Seed live-out with those reads before iterating around backedges.
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int k = 0; k < b->nphi; k++) {
            Inst *i = b->ins.v[k];
            for (int a = 0; a < i->args.n; a++) {
                Value *v = i->args.v[a].v;
                Block *pred = i->edges.v[a];
                if (v)
                    pred->out[v->id / 64] |= bit(v->id);
            }
        }
    }
    bool changed;
    do {
        changed = false;
        for (int j = f->blocks.n - 1; j >= 0; j--) {
            Block *b = f->blocks.v[j];
            Inst *term = b->ins.v[b->ins.n - 1];
            for (int w = 0; w < words; w++) {
                u64 out = b->out[w];
                for (int e = 0; e < term->edges.n; e++)
                    out |= term->edges.v[e]->in[w];
                b->out[w] = out;
                u64 in = b->use[w] | (out & ~b->def[w]);
                changed |= b->in[w] != in;
                b->in[w] = in;
            }
        }
    } while (changed);

    u64 *live = alloc_bytes(bytes);
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        for (int w = 0; w < words; w++) {
            expand(f, b->in[w], w, b->first);
            expand(f, b->out[w], w, b->last);
        }
        memcpy(live, b->out, bytes);
        // At a call, exclude the result and dying arguments. A noreturn
        // bounds trap need not force unrelated loop values to the stack.
        for (int k = b->ins.n - 1; k >= 0; k--) {
            Inst *i = b->ins.v[k];
            if (i->out)
                live[i->out->id / 64] &= ~bit(i->out->id);
            if (i->op == CALL)
                for (int w = 0; w < words; w++)
                    expand(f, live[w], w, -1);
            if (i->op != PHI && i->op != NOP)
                for (int a = 0; a < i->args.n; a++) {
                    Value *v = i->args.v[a].v;
                    if (v)
                        live[v->id / 64] |= bit(v->id);
                }
        }
    }
}
static int by_start(const void *a, const void *b) {
    const Value *v = *(Value *const *)a, *u = *(Value *const *)b;
    return v->start != u->start ? v->start - u->start : v->id - u->id;
}
static bool fixed(Value *v) {
    return v->t->k == STRUCT || (v->def && v->def->op == ALLOCA);
}
static void linear_scan(Function *f) {
    Value **sorted = alloc_bytes((f->values.n + 1) * sizeof(*sorted));
    int n = 0;
    for (int j = 0; j < f->values.n; j++) {
        Value *v = f->values.v[j];
        v->is_fp = fp(v->t);
        if (!fixed(v))
            sorted[n++] = v;
    }
    qsort(sorted, n, sizeof(*sorted), by_start);
    // x0-x7/v0-v7 stay free for the call ABI. x14-x17 and v29-v31 are
    // selector temporaries. x18 is reserved by the platform.
    Value *active[2][32] = {};
    for (int j = 0; j < n; j++) {
        Value *v = sorted[j], **bank = active[v->is_fp];
        u32 saved = v->is_fp ? 0x0000ff00u : 0x1ff80000u;
        u32 scratch = v->is_fp ? 0x1fff0000u : 0x00003f00u;
        u32 allowed = v->across ? saved : saved | scratch, free_regs = allowed;
        int victim = -1;
        for (u32 set = allowed; set; set &= set - 1) {
            int r = __builtin_ctz(set);
            if (!bank[r] || bank[r]->end < v->start)
                continue;
            free_regs &= ~(1u << r);
            if (victim < 0 || (bank[victim]->loop_use && !bank[r]->loop_use) ||
                (bank[victim]->loop_use == bank[r]->loop_use &&
                 bank[r]->end > bank[victim]->end))
                victim = r;
        }
        if (free_regs)
            v->reg = __builtin_ctz(free_regs & scratch ? free_regs & scratch : free_regs);
        else if (victim >= 0 &&
                 ((v->loop_use && !bank[victim]->loop_use) ||
                  (v->loop_use == bank[victim]->loop_use && bank[victim]->end > v->end))) {
            bank[victim]->reg = -1;
            v->reg = victim;
        }
        if (v->reg >= 0)
            bank[v->reg] = v;
    }
}
// If linear scan runs out of registers, use exact interference at instruction
// and edge boundaries. A contiguous interval can otherwise span both arms of
// a large conditional. GP live ranges may borrow unused D registers, whose
// low 64 bits (d8-d15) Darwin also preserves across calls.
static void interfere(u64 *adj, int words, int id, u64 *live) {
    for (int w = 0; w < words; w++) {
        u64 others = live[w];
        if (w == id / 64)
            others &= ~bit(id);
        adj[id * words + w] |= others;
        for (; others; others &= others - 1) {
            int peer = 64 * w + __builtin_ctzll(others);
            adj[peer * words + id / 64] |= bit(id);
        }
    }
}
typedef struct {
    Value *v;
    int degree;
} Candidate;
static int priority(const void *a, const void *b) {
    const Candidate *x = a, *y = b;
    if (x->v->is_fp != y->v->is_fp)
        return y->v->is_fp - x->v->is_fp;
    if (x->v->across != y->v->across)
        return y->v->across - x->v->across;
    if (x->v->loop_use != y->v->loop_use)
        return y->v->loop_use - x->v->loop_use;
    if (x->degree != y->degree)
        return y->degree - x->degree;
    return x->v->id - y->v->id;
}
static void color(Function *f) {
    int count = f->values.n, words = (count + 63) / 64;
    if (!count || count > 4096)
        return;
    int j = 0;
    while (j < count && (f->values.v[j]->reg >= 0 || fixed(f->values.v[j])))
        j++;
    if (j == count)
        return;
    size_t bytes = words * sizeof(u64);
    u64 *adj = alloc_bytes(bytes * count), *live = alloc_bytes(bytes);
    for (j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        memcpy(live, b->out, bytes);
        for (int k = b->ins.n - 1; k >= b->nphi; k--) {
            Inst *i = b->ins.v[k];
            if (i->out)
                live[i->out->id / 64] &= ~bit(i->out->id);
            for (int a = 0; a < i->args.n; a++) {
                Value *v = i->args.v[a].v;
                if (v)
                    live[v->id / 64] |= bit(v->id);
            }
            // Keep the result distinct even from dying inputs. Selection
            // can expand a single instruction into a multiword sequence.
            if (i->out)
                interfere(adj, words, i->out->id, live);
        }
        // Phi destinations are defined simultaneously. Sources have been
        // added to their respective predecessor live-out sets already.
        for (int k = 0; k < b->nphi; k++) {
            int id = b->ins.v[k]->out->id;
            live[id / 64] |= bit(id);
        }
        for (int k = 0; k < b->nphi; k++)
            interfere(adj, words, b->ins.v[k]->out->id, live);
    }
    for (int a = 0; a < f->sym->nparam; a++)
        for (int z = 0; z < f->sym->nparam; z++)
            if (a != z)
                adj[a * words + z / 64] |= bit(z);
    Candidate *order = alloc_bytes(count * sizeof(Candidate));
    int n = 0;
    for (j = 0; j < count; j++) {
        Value *v = f->values.v[j];
        if (fixed(v))
            continue;
        v->reg = -1;
        int degree = 0;
        for (int w = 0; w < words; w++)
            degree += __builtin_popcountll(adj[j * words + w]);
        order[n++] = (Candidate){v, degree};
    }
    qsort(order, n, sizeof(Candidate), priority);
    for (j = 0; j < n; j++) {
        Value *v = order[j].v;
        u64 used = 0;
        for (int w = 0; w < words; w++) {
            for (u64 set = adj[v->id * words + w]; set; set &= set - 1) {
                Value *other = f->values.v[64 * w + __builtin_ctzll(set)];
                if (other->reg >= 0)
                    used |= 1ULL << physical(other);
            }
        }
        u64 gtmp = 0x3f00, gsave = 0x1ff80000;
        u64 ftmp = 0x1fff0000ULL << 32, fsave = 0xff00ULL << 32;
        u64 choices[4] = {gtmp, gsave, ftmp, fsave};
        for (int k = v->is_fp ? 2 : 0; k < 4; k++) {
            if (v->across && !(k & 1))
                continue;
            u64 available = choices[k] & ~used;
            if (available) {
                v->reg = __builtin_ctzll(available) - (v->is_fp ? 32 : 0);
                break;
            }
        }
    }
}
static int reserve(Function *f, int size, int align) {
    int off = align_to(f->frame, align);
    if (size > MAX_FRAME - off)
        fail(f->sym->line, "stack frame too large for @%s", f->sym->name);
    f->frame = off + size;
    return off;
}
void allocate_registers(Module *m, Function *f) {
    prepare(f);
    intervals(f);
    linear_scan(f);
    color(f);
    f->frame = align_to(f->outgoing, 16);
    for (int j = 0; j < f->values.n; j++) {
        Value *v = f->values.v[j];
        if (v->reg < 0) {
            if (v->def && v->def->op == ALLOCA) {
                v->stack = reserve(f, v->def->bytes, v->def->align);
            } else {
                v->stack = reserve(f, v->t->size, v->t->align);
                if (v->t->k != STRUCT) {
                    m->spills++;
                    m->loop_spills += v->loop_use;
                }
            }
        } else {
            int p = physical(v);
            if (p >= 40 && p < 48)
                f->fsave |= 1u << (p - 32);
            if (p >= 19 && p < 29)
                f->gsave |= 1u << p;
            m->cross_bank += v->reg >= 32;
        }
    }
    int parallel = 0;
    for (int j = 0; j < f->blocks.n; j++) {
        Block *b = f->blocks.v[j];
        int count = 0;
        m->phis += b->nphi;
        for (int k = 0; k < b->nphi; k++) {
            Type *t = b->ins.v[k]->t;
            m->record_phis += t->k == STRUCT;
            if (b->ins.v[k]->out->reg < 0)
                count += fields(t);
        }
        if (count > parallel)
            parallel = count;
    }
    if (parallel)
        f->phi_temp = reserve(f, parallel * 8, 8);
    f->saved = reserve(f, 8 * (__builtin_popcount(f->gsave) + __builtin_popcount(f->fsave)), 8);
    f->frame = align_to(f->frame, 16);
    if (f->frame > m->max_frame)
        m->max_frame = f->frame;
}
