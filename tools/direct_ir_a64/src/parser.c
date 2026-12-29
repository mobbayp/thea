// LLVM text as emitted by the self-hosted compiler. Parse all function bodies,
// even private helpers which will be discarded after the call graph walk.
#include "ir.h"
#include <ctype.h>
#include <errno.h>
#include <limits.h>

Type types[] = {[VOID] = {.k = VOID},
                [I1] = {.k = I1, .size = 1, .align = 1},
                [I8] = {.k = I8, .size = 1, .align = 1},
                [I16] = {.k = I16, .size = 2, .align = 2},
                [I32] = {.k = I32, .size = 4, .align = 4},
                [I64] = {.k = I64, .size = 8, .align = 8},
                [PTR] = {.k = PTR, .size = 8, .align = 8},
                [F32] = {.k = F32, .size = 4, .align = 4},
                [F64] = {.k = F64, .size = 8, .align = 8}};
static const char *spelling[] = {"void", "i1", "i8", "i16", "i32", "i64", "ptr", "float", "double"};
typedef struct {
    char *s;
    int line;
} Token;
typedef struct Node {
    char *key;
    void *item;
    struct Node *next;
} Node;
typedef struct {
    Node *buckets[257];
} Map;
static void **lookup(Map *map, char *key) {
    u32 h = 0;
    for (const unsigned char *p = (void *)key; *p; p++)
        h = 33 * h + *p;
    Node **bucket = &map->buckets[h % 257];
    for (Node *p = *bucket; p; p = p->next)
        if (!strcmp(key, p->key))
            return &p->item;
    Node *n = NEW(Node);
    *n = (Node){key, NULL, *bucket};
    *bucket = n;
    return &n->item;
}

// The command-line compiler handles one module per process.
static Module *mod;
static Token *tok;
static Map globals, named_types, locals, labels;
static Function *fn;
static bool eq(const char *a, const char *b) {
    return !strcmp(a, b);
}
static bool at(const char *s) {
    return eq(tok->s, s);
}
static bool eat(const char *s) {
    if (!at(s))
        return false;
    tok++;
    return true;
}
static char *next(void) {
    if (!*tok->s)
        fail(tok->line, "unexpected end of input");
    return (tok++)->s;
}
static void want(const char *s) {
    if (!eat(s))
        fail(tok->line, "expected '%s', got '%s'", s, tok->s);
}
static void rest_of_line(int line) {
    while (tok->line == line && *tok->s)
        tok++;
}
static void skip_group(void) {
    want("(");
    int depth = 1;
    while (depth) {
        if (eat("("))
            depth++;
        else if (eat(")"))
            depth--;
        else
            next();
    }
}
static Token *lex(char *p) {
    VEC(Token) tokens = {};
    int line = 1;
    while (*p) {
        if (isspace((unsigned char)*p)) {
            line += *p++ == '\n';
            continue;
        }
        if (*p == ';') {
            while (*p && *p != '\n')
                p++;
            continue;
        }
        char *start = p;
        if (*p == '"') {
            p++;
            while (*p && *p != '"' && *p != '\n') {
                if (*p == '\\' && p[1])
                    p++;
                p++;
            }
            if (*p != '"')
                fail(line, "unterminated quoted string");
            p++;
        } else if (strchr("=,:(){}[]<>*", *p))
            p++;
        else {
            while (*p && !isspace((unsigned char)*p) && !strchr("=,:(){}[]<>*;\"", *p))
                p++;
        }
        char *s = alloc_bytes(p - start + 1);
        memcpy(s, start, p - start);
        PUSH(tokens, ((Token){s, line}));
    }
    for (int i = 0; i < 3; i++)
        PUSH(tokens, ((Token){"", line}));
    return tokens.v;
}
static int number(void) {
    int line = tok->line;
    char *s = next(), *end;
    long n = strtol(s, &end, 10);
    if (*end || n < 0 || n > INT_MAX)
        fail(line, "expected nonnegative integer, got '%s'", s);
    return (int)n;
}
static int alignment(void) {
    int a = number();
    if (!a || (a & (a - 1)) || a > PAGE)
        fail(tok->line, "unsupported alignment %d", a);
    return a;
}
static void attrs(bool *sign) {
    while (true) {
        if (eat("signext")) {
            if (sign)
                *sign = true;
        } else if (eat("align"))
            alignment();
        else if (eat("dereferenceable") || eat("dereferenceable_or_null") || eat("captures") ||
                 eat("memory") || eat("elementtype"))
            skip_group();
        else if (eat("internal") || eat("private") || eat("dso_local") || eat("unnamed_addr") ||
                 eat("local_unnamed_addr") || eat("fastcc") || eat("ccc") || eat("noundef") ||
                 eat("nonnull") || eat("noalias") || eat("nocapture") || eat("readonly") ||
                 eat("writeonly") || eat("zeroext") || eat("returned") || eat("immarg") ||
                 eat("nounwind") || eat("uwtable") || eat("alwaysinline") || eat("noinline") ||
                 eat("willreturn") || eat("noreturn") || eat("cold") || eat("hot") ||
                 eat("readnone") || eat("nofree") || eat("nosync") || eat("mustprogress") ||
                 eat("optnone"))
            continue;
        else if (*tok->s == '#')
            next();
        else
            return;
    }
}
static Type *read_type(int depth) {
    if (depth > 12)
        fail(tok->line, "type nesting is too deep");
    for (int k = 0; k <= F64; k++)
        if (eat(spelling[k]))
            return &types[k];
    if (*tok->s == '%') {
        Type *t = *lookup(&named_types, tok->s);
        if (!t)
            fail(tok->line, "undefined type %s", tok->s);
        tok++;
        return t;
    }
    Type *t = NEW(Type);
    if (at("[") || at("<")) {
        bool vec = at("<");
        next();
        t->k = vec ? VECTOR : ARRAY;
        t->n = number();
        want("x");
        t->elem = read_type(depth + 1);
        want(vec ? ">" : "]");
        if (!t->n || !t->elem->size || t->n > MAX_DATA / t->elem->size)
            fail(tok->line, "bad array length");
        t->size = t->elem->size * t->n;
        t->align = t->elem->align;
    } else if (eat("{")) {
        t->k = STRUCT;
        t->align = 1;
        do {
            if (t->n == MAX_FIELDS)
                fail(tok->line, "too many fields");
            Type *field = read_type(depth + 1);
            if (!field->size || field->k > STRUCT)
                fail(tok->line, "expected scalar or struct field");
            if (t->align < field->align)
                t->align = field->align;
            int base_off = align_to(t->size, field->align);
            t->offset[t->n] = base_off;
            t->size = base_off + field->size;
            t->field[t->n++] = field;
            if (field->k == STRUCT) {
                if (t->leaves + field->leaves > MAX_LEAVES)
                    fail(tok->line, "too many flattened struct fields");
                for (int k = 0; k < field->leaves; k++) {
                    t->leaf_ty[t->leaves] = field->leaf_ty[k];
                    t->leaf_off[t->leaves++] = base_off + field->leaf_off[k];
                }
            } else {
                if (t->leaves >= MAX_LEAVES)
                    fail(tok->line, "too many flattened struct fields");
                t->leaf_ty[t->leaves] = field;
                t->leaf_off[t->leaves++] = base_off;
            }
        } while (eat(","));
        want("}");
        t->size = align_to(t->size, t->align);
        // LLVM literal structures are structurally uniqued. Named types
        // get their own identity when the type definition is installed.
        static VEC(Type *) records;
        for (int j = 0; j < records.n; j++) {
            Type *prev = records.v[j];
            if (prev->n == t->n && !memcmp(prev->field, t->field, t->n * sizeof(Type *)))
                return prev;
        }
        PUSH(records, t);
    } else
        fail(tok->line, "unsupported type '%s'", tok->s);
    return t;
}
static Type *type(void) {
    return read_type(0);
}
static Type *value_type(void) {
    Type *t = type();
    if (t->k == VOID || t->k > STRUCT)
        fail(tok[-1].line, "unsupported first-class type");
    return t;
}
static void check(bool condition, const char *msg) {
    if (!condition)
        fail(tok[-1].line, "%s", msg);
}
static Symbol *symbol(char *name, int line) {
    if (*name != '@' || !name[1])
        fail(line, "expected global symbol, got %s", name);
    void **slot = lookup(&globals, name);
    if (*slot)
        return *slot;
    Symbol *s = NEW(Symbol);
    s->name = name + 1;
    s->line = line;
    *slot = s;
    PUSH(mod->symbols, s);
    return s;
}
static Symbol *read_symbol(void) {
    int line = tok->line;
    return symbol(next(), line);
}
static Value *local(char *name, Type *t, bool defining, Inst *def) {
    void **slot = lookup(&locals, name);
    Value *v = *slot;
    if (!v) {
        v = NEW(Value);
        v->name = name;
        v->id = fn->values.n;
        v->t = t;
        v->reg = -1;
        *slot = v;
        PUSH(fn->values, v);
    }
    if (t != v->t)
        fail(tok[-1].line, "inconsistent types for %s", name);
    if (defining) {
        if (v->defined)
            fail(tok[-1].line, "duplicate definition of %s", name);
        v->defined = true;
        v->def = def;
    } else
        v->uses++;
    return v;
}
static Block *block(char *name) {
    void **slot = lookup(&labels, name);
    if (!*slot) {
        Block *b = NEW(Block);
        b->name = name;
        b->id = -1;
        *slot = b;
    }
    return *slot;
}
static Block *label(void) {
    if (*tok->s != '%')
        fail(tok->line, "expected block label");
    return block(next() + 1);
}
static u64 constant(Type *t) {
    if (eat("zeroinitializer") || eat("undef") || eat("poison"))
        return 0;
    if (t->k == I1) {
        if (eat("true"))
            return 1;
        if (eat("false"))
            return 0;
    }
    if (t->k == PTR && eat("null"))
        return 0;
    int line = tok->line;
    char *s = next(), *e;
    errno = 0;
    if (fp(t)) {
        double d;
        u64 raw;
        if (!strncmp(s, "0x", 2)) {
            raw = strtoull(s, &e, 16);
            memcpy(&d, &raw, 8);
        } else
            d = strtod(s, &e);
        if (*e)
            fail(line, "bad floating constant '%s'", s);
        if (t->k == F64) {
            memcpy(&raw, &d, 8);
            return raw;
        }
        float f = (float)d;
        u32 word;
        memcpy(&word, &f, 4);
        return word;
    }
    u64 n = strtoull(s, &e, 10);
    if (!integer(t) || errno || *e)
        fail(line, "bad constant or unsupported expression '%s'", s);
    return n & mask(t);
}
static Arg operand(Type *t) {
    Arg a = {.t = t};
    if (*tok->s == '%')
        a.v = local(next(), t, false, NULL);
    else if (*tok->s == '@') {
        if (t->k != PTR)
            fail(tok->line, "expected ptr type for symbol");
        a.sym = read_symbol();
    } else
        a.imm = constant(t);
    return a;
}
static Arg typed(void) {
    Type *t = value_type();
    bool sign = false;
    attrs(&sign);
    Arg a = operand(t);
    a.signext = sign;
    return a;
}
static void initializer(Type *t, int offset) {
    if (eat("zeroinitializer"))
        return;
    if (t->k == ARRAY && t->elem->k == I8 && eat("c")) {
        char *s = next();
        if (*s != '"')
            fail(tok[-1].line, "expected quoted string");
        int len = 0;
        for (s++; *s && *s != '"'; s++) {
            unsigned char c = *s;
            if (c == '\\') {
                if (s[1] == '\\')
                    s++;
                else {
                    if (!isxdigit((u8)s[1]) || !isxdigit((u8)s[2]))
                        fail(tok[-1].line, "invalid byte escape");
                    char hex[] = {s[1], s[2], 0};
                    c = (u8)strtoul(hex, NULL, 16);
                    s += 2;
                }
            }
            if (len >= t->size)
                fail(tok[-1].line, "string too long");
            mod->data[offset + len++] = c;
        }
        check(len == t->size, "wrong string length");
    } else if (t->k == STRUCT || t->k == ARRAY) {
        bool array = t->k == ARRAY;
        want(array ? "[" : "{");
        for (int i = 0; i < t->n; i++) {
            if (i)
                want(",");
            Type *ft = array ? t->elem : t->field[i];
            check(type() == ft, "initializer type mismatch");
            initializer(ft, offset + (array ? i * ft->size : t->offset[i]));
        }
        want(array ? "]" : "}");
    } else if (t->k == PTR && *tok->s == '@') {
        Symbol *ref = read_symbol();
        PUSH(mod->rebases, ((Rebase){.offset = offset, .target = ref}));
    } else {
        check(t->size > 0 && t->k < STRUCT, "unsupported initializer");
        u64 n = constant(t);
        memcpy(mod->data + offset, &n, t->size);
    }
}
static void global(void) {
    Symbol *s = read_symbol();
    check(!s->t, "duplicate global");
    want("=");
    attrs(NULL);
    if (!eat("constant"))
        want("global");
    Type *t = type();
    check(t->size && t->k != VECTOR, "unsupported global type");
    s->t = t;
    s->global = true;
    int a = t->align;
    // Discover explicit over-alignment before assigning the data offset.
    for (Token *p = tok; p->line == tok->line && *p->s; p++) {
        if (eq(p->s, "align")) {
            Token *save = tok;
            tok = p + 1;
            int requested = alignment();
            tok = save;
            if (requested > a)
                a = requested;
            break;
        }
    }
    s->offset = align_to(mod->data_size, a);
    mod->data_size = s->offset + t->size;
    if (mod->data_size > MAX_DATA)
        fail(s->line, "global data exceeds %d bytes", MAX_DATA);
    s->first_ref = mod->rebases.n;
    initializer(t, s->offset);
    s->end_ref = mod->rebases.n;
    for (int j = s->first_ref; j < s->end_ref; j++)
        mod->rebases.v[j].owner = s;
    if (eat(",")) {
        want("align");
        alignment();
    }
}

static const char *ops[] = {
    "alloca", "load",        "store",        "getelementptr", "icmp",     "fcmp",    "select",
    "phi",    "insertvalue", "extractvalue", "add",           "sub",      "mul",     "udiv",
    "sdiv",   "urem",        "srem",         "shl",           "lshr",     "ashr",    "and",
    "or",     "xor",         "fadd",         "fsub",          "fmul",     "fdiv",    "frem",
    "fneg",   "trunc",       "zext",         "sext",          "fptrunc",  "fpext",   "fptoui",
    "fptosi", "uitofp",      "sitofp",       "ptrtoint",      "inttoptr", "bitcast", "call",
    "br",     "switch",      "ret",          "unreachable"};
static_assert(sizeof(ops) / sizeof(*ops) == NOP);
static void argument(Inst *i, Arg a) {
    PUSH(i->args, a);
}
static void edge(Inst *i, Block *b) {
    PUSH(i->edges, b);
}
static bool more_args(void) {
    return at(",") && tok[1].s[0] != '!';
}
static void cast_check(Op op, Type *a, Type *b) {
    bool valid = false;
    switch (op) {
    case TRUNC:
        valid = integer(a) && integer(b) && bits(a) > bits(b);
        break;
    case ZEXT:
    case SEXT:
        valid = integer(a) && integer(b) && bits(a) < bits(b);
        break;
    case SITOFP:
    case UITOFP:
        valid = integer(a) && fp(b);
        break;
    case FPTOSI:
    case FPTOUI:
        valid = fp(a) && integer(b);
        break;
    case FPTRUNC:
        valid = a->k == F64 && b->k == F32;
        break;
    case FPEXT:
        valid = a->k == F32 && b->k == F64;
        break;
    case PTRTOINT:
        valid = a->k == PTR && integer(b);
        break;
    case INTTOPTR:
        valid = integer(a) && b->k == PTR;
        break;
    case BITCAST:
        valid = a->k < STRUCT && b->k < STRUCT && bits(a) == bits(b);
        break;
    default:
        break;
    }
    check(valid, "invalid cast");
}
static void parse_call(Inst *i) {
    Token *start = tok;
    attrs(NULL);
    for (Token *p = start; p < tok; p++) {
        if (eq(p->s, "noalias"))
            i->noalias = true;
        else if (eq(p->s, "dereferenceable") && p + 2 < tok && eq(p[1].s, "(")) {
            char *end;
            long d = strtol(p[2].s, &end, 10);
            if (!*end && d > 0 && d <= INT_MAX)
                i->deref = (int)d;
        }
    }
    i->t = type();
    check(i->t->k <= STRUCT, "unsupported call result");
    bool explicit_type = at("(");
    if (explicit_type)
        skip_group();
    if (eat("asm")) {
        check(i->t->k == VOID, "inline asm value result unsupported");
        while (eat("sideeffect") || eat("alignstack") || eat("inteldialect") || eat("unwind")) {
        }
        char *asm_body = next();
        check(eq(asm_body, "\"\""), "non-empty inline asm unsupported");
        want(",");
        char *cons = next();
        check(*cons == '"', "expected inline asm constraint string");
        want("(");
        if (!eat(")")) {
            do {
                typed();
            } while (eat(","));
            want(")");
        }
        attrs(NULL);
        i->op = NOP;
        return;
    }
    Arg target = {};
    if (*tok->s == '%') {
        check(!explicit_type, "explicit indirect function type unsupported");
        target = operand(&types[PTR]);
    } else
        i->callee = read_symbol();
    want("(");
    if (!eat(")")) {
        do {
            if (i->args.n >= MAX_ARGS)
                fail(i->line, "too many arguments");
            argument(i, typed());
        } while (eat(","));
        want(")");
    }
    if (!i->callee)
        argument(i, target);
    attrs(NULL);
}
static void parse_gep(Inst *i) {
    eat("inbounds");
    i->t = type();
    Type *t = i->t;
    check(t->size && t->k != VECTOR, "unsupported GEP base");
    want(",");
    argument(i, typed());
    check(i->args.v[0].t->k == PTR, "GEP expected ptr");
    while (more_args()) {
        tok++;
        Arg idx = typed();
        check(integer(idx.t), "noninteger GEP index");
        if (i->args.n > 1) {
            if (t->k == ARRAY)
                t = t->elem;
            else if (t->k == STRUCT && literal(idx) && idx.imm < (u64)t->n)
                t = t->field[idx.imm];
            else
                fail(i->line, "invalid aggregate index");
        }
        argument(i, idx);
    }
}
static Inst *instruction(Block *b) {
    Inst *i = NEW(Inst);
    i->line = tok->line;
    char *dest = NULL;
    if (*tok->s == '%') {
        dest = next();
        want("=");
    }
    if (at("tail") || at("notail"))
        tok++;
    int op = 0;
    while (op < NOP && !at(ops[op]))
        op++;
    if (op == NOP)
        fail(i->line, "unsupported instruction '%s' in @%s", tok->s, fn->sym->name);
    tok++;
    i->op = (Op)op;
    i->t = &types[VOID];
    if (op >= ADD && op <= BITCAST) {
        for (;;) {
            if (eat("fast") || eat("contract"))
                i->contract = true;
            else if (eat("nuw") || eat("nsw") || eat("exact") || eat("disjoint") || eat("nneg") ||
                     eat("reassoc") || eat("nnan") || eat("ninf") || eat("nsz"))
                continue;
            else
                break;
        }
        Arg a = typed();
        argument(i, a);
        i->t = a.t;
        if (op >= TRUNC) {
            want("to");
            i->t = value_type();
            cast_check(i->op, a.t, i->t);
        } else {
            check(op < FADD ? integer(a.t) : fp(a.t), "bad arithmetic type");
            if (op != FNEG) {
                want(",");
                argument(i, operand(a.t));
            }
        }
    } else
        switch (i->op) {
        case ALLOCA:
            check(b->id == 0, "only static entry-block allocas supported");
            i->t = type();
            check(i->t->size && i->t->k != VECTOR, "bad alloca type");
            i->bytes = i->t->size;
            i->align = i->t->align;
            if (more_args() && !eq(tok[1].s, "align")) {
                tok++;
                Arg count = typed();
                check(integer(count.t) && literal(count) && count.imm &&
                          count.imm <= MAX_FRAME / (u64)i->bytes,
                      "unsupported dynamic or oversized alloca");
                i->bytes *= count.imm;
            }
            break;
        case STORE:
        case LOAD: {
            i->vol = eat("volatile");
            if (op == STORE)
                argument(i, typed());
            else
                i->t = value_type();
            want(",");
            Arg addr = typed();
            check(addr.t->k == PTR, "expected ptr address");
            argument(i, addr);
            break;
        }
        case GEP:
            parse_gep(i);
            break;
        case ICMP:
        case FCMP: {
            i->pred = next();
            Arg a = typed();
            check(op == ICMP ? (integer(a.t) || a.t->k == PTR) : fp(a.t), "bad comparison type");
            argument(i, a);
            want(",");
            argument(i, operand(a.t));
            i->t = &types[I1];
            break;
        }
        case SELECT:
            argument(i, typed());
            want(",");
            argument(i, typed());
            want(",");
            argument(i, typed());
            i->t = i->args.v[1].t;
            check(i->args.v[0].t->k == I1 && i->args.v[2].t == i->t && i->t->k < STRUCT,
                  "bad select");
            break;
        case PHI:
            check(b->ins.n == b->nphi, "phi must begin its block");
            b->nphi++;
            i->t = value_type();
            for (;;) {
                want("[");
                argument(i, operand(i->t));
                want(",");
                edge(i, label());
                want("]");
                if (!more_args())
                    break;
                tok++;
            }
            break;
        case EXTRACT:
        case INSERT: {
            Arg a = typed();
            check(a.t->k == STRUCT, "expected a record");
            argument(i, a);
            want(",");
            if (op == INSERT) {
                argument(i, typed());
                want(",");
            }
            i->field = number();
            check(i->field < a.t->n, "bad field number");
            Type *field = a.t->field[i->field];
            if (op == INSERT)
                check(field == i->args.v[1].t, "wrong field type");
            i->t = op == INSERT ? a.t : field;
            break;
        }
        case CALL:
            parse_call(i);
            break;
        case BR:
            if (!at("label")) {
                argument(i, typed());
                check(i->args.v[0].t->k == I1, "branch expected i1");
                want(",");
                want("label");
                edge(i, label());
                want(",");
            }
            want("label");
            edge(i, label());
            break;
        case SWITCH: {
            Arg cond = typed();
            check(integer(cond.t), "expected integer switch");
            argument(i, cond);
            want(",");
            want("label");
            edge(i, label());
            want("[");
            while (!eat("]")) {
                Arg c = typed();
                check(literal(c) && c.t == cond.t, "expected constant case");
                argument(i, c);
                want(",");
                want("label");
                edge(i, label());
            }
            break;
        }
        case RET:
            if (eat("void"))
                check(fn->sym->t->k == VOID, "expected return value");
            else {
                argument(i, typed());
                check(i->args.v[0].t == fn->sym->t, "wrong return type");
            }
            break;
        case UNREACHABLE:
            break;
        default:
            fail(i->line, "unhandled opcode");
        }
    if (more_args() && eq(tok[1].s, "align")) {
        tok += 2;
        i->align = alignment();
        if (op == ALLOCA)
            check(i->align <= 16, "stack alignment above 16 unsupported");
    }
    while (eat(",")) {
        if (*tok->s != '!' || *tok[1].s != '!')
            fail(tok->line, "expected metadata attachment");
        if (i->op == LOAD && at("!invariant.load"))
            i->invariant = true;
        tok += 2;
        if (eat("{")) {
            int depth = 1;
            while (depth) {
                if (eat("{"))
                    depth++;
                else if (eat("}"))
                    depth--;
                else
                    next();
            }
        }
    }
    Type *out = (op == ALLOCA || op == GEP) ? &types[PTR] : i->t;
    if (dest) {
        check(out->k != VOID, "void result cannot be named");
        i->out = local(dest, out, true, i);
    } else
        check(out->k == VOID || op == CALL, "missing instruction result");
    return i;
}
static bool terminator(Inst *i) {
    return i->op >= BR && i->op <= UNREACHABLE;
}
static void body(void) {
    want("{");
    int pos = 1;
    do {
        char *name = "0";
        if (eq(tok[1].s, ":")) {
            name = next();
            want(":");
        } else if (fn->blocks.n)
            fail(tok->line, "expected label, got '%s'", tok->s);
        Block *b = block(name);
        if (b->id >= 0)
            fail(tok->line, "duplicate label %s", name);
        b->id = fn->blocks.n;
        b->first = pos;
        PUSH(fn->blocks, b);
        for (;;) {
            Inst *i = instruction(b);
            i->pos = pos++;
            PUSH(b->ins, i);
            if (terminator(i))
                break;
        }
        b->last = pos - 1;
    } while (!eat("}"));
    for (int j = 0; j < fn->values.n; j++) {
        Value *v = fn->values.v[j];
        if (!v->defined)
            fail(fn->sym->line, "undefined value %s in @%s", v->name, fn->sym->name);
    }
    for (int j = 0; j < fn->blocks.n; j++) {
        Block *b = fn->blocks.v[j];
        for (int k = 0; k < b->ins.n; k++) {
            Inst *i = b->ins.v[k];
            for (int e = 0; e < i->edges.n; e++)
                if (i->edges.v[e]->id < 0)
                    fail(i->line, "unknown block %s", i->edges.v[e]->name);
        }
    }
}

static void function(bool define) {
    attrs(NULL);
    Type *ret = type();
    Symbol *s = read_symbol();
    check(!s->t, "duplicate declaration or definition");
    s->line = tok[-1].line;
    s->t = ret;
    if (define) {
        check(ret->k <= STRUCT, "unsupported return type");
        fn = s->fn = NEW(Function);
        fn->sym = s;
        memset(&locals, 0, sizeof(locals));
        memset(&labels, 0, sizeof(labels));
        mod->functions++;
    }
    want("(");
    if (!eat(")")) {
        do {
            if (eat("...")) {
                s->vararg = true;
                break;
            }
            int j = s->nparam++;
            if (j >= MAX_ARGS)
                fail(s->line, "too many parameters");
            Type *t = define ? value_type() : type();
            s->param[j] = t;
            attrs(&s->signext[j]);
            if (define && *tok->s != '%')
                fail(tok->line, "expected parameter name");
            if (*tok->s == '%') {
                char *name = next();
                if (define)
                    local(name, t, true, NULL);
            }
        } while (eat(","));
        want(")");
    }
    attrs(NULL);
    if (define) {
        check(!s->vararg, "variadic definitions unsupported");
        body();
        fn = NULL;
    }
}
void parse(Module *m, char *source) {
    tok = lex(source);
    mod = m;
    m->data = alloc_bytes(MAX_DATA);
    while (*tok->s) {
        int line = tok->line;
        if (eat("target")) {
            if (eat("triple")) {
                want("=");
                char *triple = next();
                if (strncmp(triple, "\"arm64-apple-", 13) &&
                    strncmp(triple, "\"aarch64-apple-", 15))
                    fail(line, "expected Apple arm64 target, got %s", triple);
            } else {
                want("datalayout");
                want("=");
                next();
            }
        } else if (*tok->s == '!' || at("attributes") || at("source_filename"))
            rest_of_line(line);
        else if (*tok->s == '@')
            global();
        else if (*tok->s == '%') {
            char *name = next();
            void **slot = lookup(&named_types, name);
            if (*slot)
                fail(line, "duplicate type %s", name);
            want("=");
            want("type");
            Type *record = type();
            Type *named = NEW(Type);
            *named = *record;
            *slot = named;
        } else if (eat("declare"))
            function(false);
        else if (eat("define"))
            function(true);
        else
            fail(line, "unsupported top level '%s'", tok->s);
    }
    Symbol *main_sym = *lookup(&globals, "@main");
    if (!main_sym || !main_sym->fn || main_sym->t->k != I32 ||
        (main_sym->nparam != 0 &&
         (main_sym->nparam != 2 || main_sym->param[0]->k != I32 || main_sym->param[1]->k != PTR)))
        fail(0, "expected define i32 @main() or @main(i32, ptr)");
    m->main = main_sym;
}
