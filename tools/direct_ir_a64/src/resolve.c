#include "ir.h"
#include <dlfcn.h>

// LLVM intrinsics with an exact scalar libSystem equivalent.
static char *link_name(char *s, int line) {
    if (strncmp(s, "llvm.", 5))
        return s;
    static const char *math[] = {"sqrt", "fabs", "ceil", "floor", "round", "trunc", "copysign",
                                 "fma",  "sin",  "cos",  "exp",   "log",   "pow"};
    for (size_t j = 0; j < sizeof(math) / sizeof(*math); j++) {
        size_t n = strlen(math[j]);
        if (strncmp(s + 5, math[j], n))
            continue;
        char *suffix = s + 5 + n;
        if (strcmp(suffix, ".f64") && strcmp(suffix, ".f32"))
            continue;
        char *name = alloc_bytes(n + 2);
        memcpy(name, math[j], n);
        if (suffix[2] == '3')
            name[n] = 'f';
        return name;
    }
    if (!strcmp(s, "llvm.memset.p0.i64"))
        return "memset";
    if (!strcmp(s, "llvm.memcpy.p0.p0.i64"))
        return "memcpy";
    if (!strcmp(s, "llvm.memmove.p0.p0.i64"))
        return "memmove";
    fail(line, "unsupported intrinsic @%s", s);
}
static void *system_handle, *runtime;

void preload_runtime(const char *path) {
    if (!system_handle)
        system_handle = dlopen("/usr/lib/libSystem.B.dylib", RTLD_LOCAL | RTLD_LAZY | RTLD_FIRST);
    if (!runtime && path && *path)
        runtime = dlopen(path, RTLD_LOCAL | RTLD_LAZY | RTLD_FIRST);
}

static void bind_import(Module *m, Symbol *s, int line) {
    if (s->ordinal)
        return;
    if (!system_handle) {
        system_handle = dlopen("/usr/lib/libSystem.B.dylib", RTLD_LOCAL | RTLD_LAZY | RTLD_FIRST);
        if (!system_handle)
            fail(line, "%s", dlerror());
    }
    s->link_name = link_name(s->name, line);
    s->address = dlsym(system_handle, s->link_name);
    s->ordinal = 1;
    if (!s->address) {
        if (!runtime)
            runtime = dlopen(m->runtime, RTLD_LOCAL | RTLD_LAZY | RTLD_FIRST);
        if (!runtime)
            fail(line, "unresolved @%s, runtime unavailable: %s", s->name, dlerror());
        s->address = dlsym(runtime, s->link_name);
        if (!s->address)
            fail(line, "unresolved external @%s", s->name);
        s->ordinal = 2;
        m->need_runtime = true;
    }
    if (m->data_size > MAX_DATA - 8)
        fail(line, "import table exceeds data limit");
    s->offset = m->data_size;
    m->data_size += 8;
    s->import_id = m->imports.n;
    PUSH(m->imports, s);
}
static bool unwrap_shift_count(Arg a, Type *t, Value **out_v) {
    if (a.v && a.v->t == t) {
        if (t->k == I64) {
            *out_v = a.v;
            return true;
        }
        if (a.v->def && a.v->def->op == TRUNC && a.v->def->args.v[0].t->k == I64 &&
            a.v->def->args.v[0].v) {
            *out_v = a.v->def->args.v[0].v;
            return true;
        }
    }
    return false;
}

static bool match_hardware_intrinsic(Inst *i, Symbol *s) {
    if (s->fn || strncmp(s->name, "llvm.", 5))
        return false;
    const char *n = s->name + 5;
    static const struct {
        const char *name;
        Op op;
        int nargs;
        bool is_fp;
    } table[] = {
        {"sqrt.", FSQRT, 1, true},      {"fabs.", FABS, 1, true},
        {"ceil.", FRINTP, 1, true},     {"floor.", FRINTM, 1, true},
        {"trunc.", FRINTZ, 1, true},    {"round.", FRINTA, 1, true},
        {"minnum.", FMINNM, 2, true},   {"maxnum.", FMAXNM, 2, true},
        {"minimum.", FMIN, 2, true},    {"maximum.", FMAX, 2, true},
        {"fma.", FMADD, 3, true},       {"bswap.", REV, 1, false},
        {"ctlz.", CLZ, 2, false},
    };
    for (size_t k = 0; k < sizeof(table) / sizeof(*table); k++) {
        size_t len = strlen(table[k].name);
        if (strncmp(n, table[k].name, len))
            continue;
        const char *sfx = n + len;
        bool ok_ty = table[k].is_fp ? (!strcmp(sfx, "f32") || !strcmp(sfx, "f64"))
                                    : (!strcmp(sfx, "i32") || !strcmp(sfx, "i64"));
        if (!ok_ty || i->args.n != table[k].nargs)
            return false;
        if (table[k].is_fp && !fp(i->t))
            return false;
        if (!table[k].is_fp && i->t->k != I32 && i->t->k != I64)
            return false;
        if (table[k].op == CLZ) {
            if (i->args.v[0].t != i->t || i->args.v[1].t->k != I1)
                return false;
            i->args.n = 1;
        } else {
            for (int a = 0; a < table[k].nargs; a++)
                if (i->args.v[a].t != i->t)
                    return false;
        }
        i->op = table[k].op;
        i->callee = NULL;
        return true;
    }
    if ((!strcmp(n, "fshr.i32") || !strcmp(n, "fshr.i64")) && i->args.n == 3 &&
        (i->t->k == I32 || i->t->k == I64) && i->args.v[0].t == i->t &&
        same_arg(i->args.v[0], i->args.v[1]) && i->args.v[2].t == i->t) {
        i->op = ROR;
        i->callee = NULL;
        i->args.v[1] = i->args.v[2];
        i->args.n = 2;
        return true;
    }
    if ((!strcmp(n, "fshl.i32") || !strcmp(n, "fshl.i64")) && i->args.n == 3 &&
        (i->t->k == I32 || i->t->k == I64) && i->args.v[0].t == i->t &&
        same_arg(i->args.v[0], i->args.v[1]) && i->args.v[2].t == i->t && literal(i->args.v[2])) {
        u64 w = (u64)bits(i->t);
        u64 sh = i->args.v[2].imm & (w - 1);
        i->callee = NULL;
        if (sh == 0) {
            if (i->out)
                i->out->alias = i->args.v[0];
            i->op = NOP;
        } else {
            i->op = ROR;
            i->args.v[1] = (Arg){.t = i->t, .imm = w - sh};
            i->args.n = 2;
        }
        return true;
    }
    return false;
}

static void call_check(Inst *i) {
    Symbol *s = i->callee;
    if (!s->t || s->global)
        fail(i->line, "undefined function @%s", s->name);
    if (s->t != i->t || s->nparam > i->args.n || (!s->vararg && s->nparam != i->args.n))
        fail(i->line, "wrong call signature for @%s", s->name);
    for (int a = 0; a < i->args.n; a++) {
        Type *t = i->args.v[a].t;
        if (a < s->nparam && t != s->param[a])
            fail(i->line, "parameter %d type mismatch for @%s", a + 1, s->name);
        if (!s->fn && t->k == STRUCT)
            fail(i->line, "unsupported external record parameter");
    }
    if (match_hardware_intrinsic(i, s))
        return;
    if (!s->fn && s->t->k == STRUCT) {
        if (!strcmp(s->name, "llvm.sadd.with.overflow.i64"))
            i->arithmetic = ADD;
        else if (!strcmp(s->name, "llvm.ssub.with.overflow.i64"))
            i->arithmetic = SUB;
        else if (!strcmp(s->name, "llvm.smul.with.overflow.i64"))
            i->arithmetic = MUL;
        else
            fail(i->line, "unsupported external record result @%s", s->name);
        if (i->args.n != 2 || i->args.v[0].t->k != I64 || i->args.v[1].t->k != I64 ||
            i->t->n != 2 || i->t->field[0]->k != I64 || i->t->field[1]->k != I1)
            fail(i->line, "bad overflow intrinsic signature");
        i->op = OVERFLOW;
        return;
    }
    if (!strcmp(s->name, "llvm.assume") || !strncmp(s->name, "llvm.lifetime.", 14)) {
        if (i->t->k != VOID)
            fail(i->line, "invalid hint result");
        i->op = NOP;
    } else if (!strncmp(s->name, "llvm.mem", 8)) {
        if (i->args.n != 4 || !literal(i->args.v[3]) || i->args.v[3].imm)
            fail(i->line, "expected nonvolatile memory intrinsic");
        i->args.n = 3;
    }
}
static void validate_edges(Block *b) {
    Inst *term = b->ins.v[b->ins.n - 1];
    for (int j = 0; j < term->edges.n; j++) {
        Block *to = term->edges.v[j];
        for (int k = 0; k < to->nphi; k++) {
            Inst *phi = to->ins.v[k];
            int count = 0;
            for (int a = 0; a < phi->edges.n; a++)
                count += phi->edges.v[a] == b;
            if (count != 1)
                fail(phi->line, "expected one phi input from %%%s", b->name);
        }
    }
    for (int j = 0; j < b->nphi; j++) {
        Inst *phi = b->ins.v[j];
        for (int a = 0; a < phi->edges.n; a++) {
            Block *from = phi->edges.v[a];
            Inst *last = from->ins.v[from->ins.n - 1];
            bool found = false;
            for (int k = 0; k < last->edges.n; k++)
                found |= last->edges.v[k] == b;
            if (!found)
                fail(phi->line, "phi has non-predecessor %%%s", from->name);
        }
    }
}
// Recognize a complete, side-effect-free checked operation followed by
// either a return of field zero or a noreturn external call. Match the
// instructions and SSA links, independent of function or label spelling.
static Inst *checked_operation(Symbol *s, Op *op) {
    Function *f = s->fn;
    if (!f || s->nparam != 2 || s->t->k != I64 || f->blocks.n != 3)
        return NULL;
    Block *entry = f->blocks.v[0];
    if (entry->ins.n != 3)
        return NULL;
    Inst *pair = entry->ins.v[0], *flag = entry->ins.v[1], *test = entry->ins.v[2];
    if (pair->op != OVERFLOW || !pair->out || pair->args.v[0].v != f->values.v[0] ||
        pair->args.v[1].v != f->values.v[1] || flag->op != EXTRACT || flag->field != 1 ||
        flag->args.v[0].v != pair->out || test->op != BR || test->edges.n != 2 ||
        test->args.v[0].v != flag->out)
        return NULL;
    Block *error = test->edges.v[0], *success = test->edges.v[1];
    if (error->ins.n != 2 || success->ins.n != 2)
        return NULL;
    Inst *trap = error->ins.v[0], *value = success->ins.v[0], *ret = success->ins.v[1];
    if (trap->op != CALL || !trap->callee || trap->callee->fn || trap->args.n != 1 ||
        !trap->args.v[0].sym || trap->t->k != VOID || error->ins.v[1]->op != UNREACHABLE ||
        value->op != EXTRACT || value->field != 0 || value->args.v[0].v != pair->out ||
        ret->op != RET || ret->args.v[0].v != value->out)
        return NULL;
    *op = pair->arithmetic;
    return trap;
}

// Recognize a checked 32-bit or 64-bit bitwise rotate helper:
//   (x >> n) | (x << (W - n))  or  (x << n) | (x >> (W - n))
// with standard shift-range guards n < W and (W - n) < W.
// When invoked with a compile-time constant 0 < c < W, both guards are proven
// false and the entire call folds directly to a single ARM64 ROR instruction.
static bool is_abort_block(Block *b) {
    if (b->ins.n != 2)
        return false;
    Inst *c = b->ins.v[0], *u = b->ins.v[1];
    return c->op == CALL && c->callee && !c->callee->fn && c->t->k == VOID && u->op == UNREACHABLE;
}

static bool rotate_operation(Symbol *s, bool *is_left, int *width) {
    Function *f = s->fn;
    if (!f || s->nparam != 2 || s->t != s->param[0] || (s->t->k != I32 && s->t->k != I64) ||
        s->param[1]->k != I64 || f->blocks.n != 5)
        return false;
    int w = bits(s->t);
    Value *vx = f->values.v[0], *vn = f->values.v[1];
    Block *entry = f->blocks.v[0];
    if (entry->ins.n != 2)
        return false;
    Inst *c0 = entry->ins.v[0], *br0 = entry->ins.v[1];
    if (c0->op != ICMP || strcmp(c0->pred, "uge") || c0->args.v[0].v != vn ||
        !constant_is(c0->args.v[1], (u64)w) || br0->op != BR || br0->edges.n != 2 ||
        br0->args.v[0].v != c0->out)
        return false;
    Block *trap0 = br0->edges.v[0], *ok0 = br0->edges.v[1];
    if (!is_abort_block(trap0))
        return false;
    int idx = 0;
    if (s->t->k == I32) {
        if (ok0->ins.n != 5)
            return false;
        idx = 1;
    } else if (ok0->ins.n != 4)
        return false;
    Inst *sh0 = ok0->ins.v[idx], *sub = ok0->ins.v[idx + 1], *c1 = ok0->ins.v[idx + 2],
         *br1 = ok0->ins.v[idx + 3];
    if ((sh0->op != LSHR && sh0->op != SHL) || sh0->args.v[0].v != vx)
        return false;
    Value *sh0_n = NULL;
    if (!unwrap_shift_count(sh0->args.v[1], s->t, &sh0_n) || sh0_n != vn)
        return false;
    Op sub_op = NOP;
    if (sub->op == SUB)
        sub_op = SUB;
    else if (sub->op == GUARDED && sub->arithmetic == SUB)
        sub_op = SUB;
    else if (sub->op == CALL && sub->callee && checked_operation(sub->callee, &sub_op) &&
             sub_op == SUB)
        sub_op = SUB;
    if (sub_op != SUB || !constant_is(sub->args.v[0], (u64)w) || sub->args.v[1].v != vn)
        return false;
    if (c1->op != ICMP || strcmp(c1->pred, "uge") || c1->args.v[0].v != sub->out ||
        !constant_is(c1->args.v[1], (u64)w) || br1->op != BR || br1->edges.n != 2 ||
        br1->args.v[0].v != c1->out)
        return false;
    Block *trap1 = br1->edges.v[0], *ok1 = br1->edges.v[1];
    if (!is_abort_block(trap1))
        return false;
    int idx1 = 0;
    if (s->t->k == I32) {
        if (ok1->ins.n != 4)
            return false;
        idx1 = 1;
    } else if (ok1->ins.n != 3)
        return false;
    Inst *sh1 = ok1->ins.v[idx1], *comb = ok1->ins.v[idx1 + 1], *ret = ok1->ins.v[idx1 + 2];
    Op want_sh1 = sh0->op == LSHR ? SHL : LSHR;
    if (sh1->op != want_sh1 || sh1->args.v[0].v != vx)
        return false;
    Value *sh1_n = NULL;
    if (!unwrap_shift_count(sh1->args.v[1], s->t, &sh1_n) || sh1_n != sub->out)
        return false;
    if (comb->op != OR || ret->op != RET || ret->args.v[0].v != comb->out)
        return false;
    bool match_or = (comb->args.v[0].v == sh0->out && comb->args.v[1].v == sh1->out) ||
                    (comb->args.v[0].v == sh1->out && comb->args.v[1].v == sh0->out);
    if (!match_or)
        return false;
    *is_left = (sh0->op == SHL);
    *width = w;
    return true;
}

typedef VEC(Symbol *) Work;
static void mark(Module *m, Work *work, Symbol *s) {
    if (!s || s->live)
        return;
    if (!s->fn && !s->global) {
        bind_import(m, s, s->line);
        return;
    }
    s->live = true;
    PUSH(*work, s);
}

void resolve(Module *m) {
    m->data_size = align_to(m->data_size, 8);
    Work work = {};
    mark(m, &work, m->main);
    Symbol *rem[2] = {};
    for (int n = 0; n < m->symbols.n; n++) {
        Symbol *s = m->symbols.v[n];
        if (!s->t)
            fail(s->line, "undefined symbol @%s", s->name);
        if (!s->fn)
            continue;
        Function *f = s->fn;
        for (int j = 0; j < f->blocks.n; j++) {
            Block *b = f->blocks.v[j];
            validate_edges(b);
            for (int k = 0; k < b->ins.n; k++) {
                Inst *i = b->ins.v[k];
                if (i->op == CALL && i->callee)
                    call_check(i);
                if (i->op == FREM) {
                    int d = i->t->k == F64;
                    if (!rem[d]) {
                        rem[d] = NEW(Symbol);
                        rem[d]->name = d ? "fmod" : "fmodf";
                        rem[d]->nparam = 2;
                        rem[d]->t = i->t;
                    }
                    i->op = CALL;
                    i->callee = rem[d];
                }
            }
        }
    }
    // Follow both call and address edges, including the thunk in a constant
    // closure object. No unreachable initializer may retain a dead function.
    for (int p = 0; p < work.n; p++) {
        Symbol *root = work.v[p];
        if (root->global) {
            for (int j = root->first_ref; j < root->end_ref; j++)
                mark(m, &work, m->rebases.v[j].target);
            continue;
        }
        Function *f = root->fn;
        // Convert checked helpers first. This exposes non-calling arithmetic
        // to LICM. After folding and CFG pruning, visit only surviving edges.
        for (int j = 0; j < f->blocks.n; j++) {
            Block *b = f->blocks.v[j];
            for (int k = 0; k < b->ins.n; k++) {
                Inst *i = b->ins.v[k];
                if (i->op == CALL && i->callee) {
                    bool rot_left = false;
                    int rot_w = 0;
                    i->trap = checked_operation(i->callee, &i->arithmetic);
                    if (i->trap)
                        i->op = GUARDED;
                    else if (rotate_operation(i->callee, &rot_left, &rot_w) &&
                             literal(i->args.v[1]) && i->args.v[1].imm > 0 &&
                             i->args.v[1].imm < (u64)rot_w) {
                        u64 sh = i->args.v[1].imm;
                        i->op = ROR;
                        i->callee = NULL;
                        i->args.v[1] = (Arg){.t = i->t, .imm = rot_left ? (u64)rot_w - sh : sh};
                    }
                }
            }
        }
        optimize(m, f);
        for (int j = 0; j < f->blocks.n; j++) {
            Block *b = f->blocks.v[j];
            for (int k = 0; k < b->ins.n; k++) {
                Inst *i = b->ins.v[k];
                for (int a = 0; a < i->args.n; a++)
                    mark(m, &work, i->args.v[a].sym);
                m->switches += i->op == SWITCH;
                if (i->op == GUARDED) {
                    mark(m, &work, i->trap->callee);
                    mark(m, &work, i->trap->args.v[0].sym);
                } else if (i->op == CALL) {
                    m->indirect += !i->callee;
                    mark(m, &work, i->callee);
                }
            }
        }
        allocate_registers(m, f);
        m->emitted++;
    }
    int kept = 0;
    for (int j = 0; j < m->rebases.n; j++) {
        Rebase r = m->rebases.v[j];
        if (r.owner->live)
            m->rebases.v[kept++] = r;
    }
    m->rebases.n = kept;
}
