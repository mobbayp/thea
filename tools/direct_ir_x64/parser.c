#include "ir.h"

#include <ctype.h>
#include <errno.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================================
 * Arena, Error & IR Construction Utilities
 * ============================================================================ */

#define ARENA_DEFAULT_CHUNK (64u * 1024u)

void arena_init(Arena *a) {
    a->head = NULL;
}

void arena_free(Arena *a) {
    ArenaChunk *c = a->head;
    while (c) {
        ArenaChunk *next = c->next;
        free(c);
        c = next;
    }
    a->head = NULL;
}

void *arena_alloc(Arena *a, size_t size, size_t align) {
    if (align < 1) align = 1;
    if (size == 0) size = 1;
    ArenaChunk *c = a->head;
    if (c) {
        size_t off = (c->used + (align - 1)) & ~(align - 1);
        if (off + size <= c->cap) {
            void *p = c->data + off;
            memset(p, 0, size);
            c->used = off + size;
            return p;
        }
    }
    size_t cap = ARENA_DEFAULT_CHUNK;
    if (size + align > cap) cap = size + align + 4096u;
    ArenaChunk *nc = (ArenaChunk *)malloc(sizeof(ArenaChunk) + cap);
    if (!nc) {
        fprintf(stderr, "thea-direct-ir-x64: out of memory\n");
        exit(1);
    }
    nc->next = a->head;
    nc->used = 0;
    nc->cap = cap;
    a->head = nc;
    size_t off = (nc->used + (align - 1)) & ~(align - 1);
    void *p = nc->data + off;
    memset(p, 0, size);
    nc->used = off + size;
    return p;
}

char *arena_strdup(Arena *a, const char *s, size_t len) {
    char *dst = (char *)arena_alloc(a, len + 1, 1);
    if (len > 0) memcpy(dst, s, len);
    dst[len] = '\0';
    return dst;
}

char *arena_strdupc(Arena *a, const char *s) {
    return arena_strdup(a, s, strlen(s));
}

void ir_set_error(IrError *err, int line, const char *fmt, ...) {
    if (err->has_error) return;
    err->has_error = true;
    err->line = line;
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(err->message, sizeof(err->message), fmt, ap);
    va_end(ap);
}

void type_compute_layout(IrType *t) {
    if (!t) return;
    switch (t->kind) {
        case TY_VOID:   t->size = 0; t->align = 1; break;
        case TY_I1:
        case TY_I8:     t->size = 1; t->align = 1; break;
        case TY_I16:    t->size = 2; t->align = 2; break;
        case TY_I32:
        case TY_F32:    t->size = 4; t->align = 4; break;
        case TY_I64:
        case TY_F64:
        case TY_PTR:    t->size = 8; t->align = 8; break;
        case TY_ARRAY:
            type_compute_layout(t->elem);
            t->align = t->elem ? t->elem->align : 1;
            t->size = (uint32_t)(t->array_len * (t->elem ? t->elem->size : 0));
            break;
        case TY_VECTOR:
            type_compute_layout(t->elem);
            t->size = (uint32_t)(t->array_len * (t->elem ? t->elem->size : 0));
            t->align = t->size > 0 ? t->size : 1;
            break;
        case TY_STRUCT: {
            if (t->is_opaque) {
                t->size = 0;
                t->align = 1;
                break;
            }
            uint32_t off = 0;
            uint32_t max_a = 1;
            for (uint32_t i = 0; i < t->nfields; i++) {
                type_compute_layout(t->fields[i]);
                uint32_t fa = t->is_packed ? 1u : (t->fields[i]->align ? t->fields[i]->align : 1u);
                if (fa > max_a) max_a = fa;
                off = (off + fa - 1u) & ~(fa - 1u);
                if (t->field_offsets) t->field_offsets[i] = off;
                off += t->fields[i]->size;
            }
            if (!t->is_packed) {
                off = (off + max_a - 1u) & ~(max_a - 1u);
            }
            t->size = off;
            t->align = max_a;
            break;
        }
    }
}

static IrType *make_prim_type(IrModule *m, TypeKind k) {
    IrType *t = (IrType *)arena_alloc(&m->arena, sizeof(IrType), _Alignof(IrType));
    t->kind = k;
    type_compute_layout(t);
    return t;
}

void module_init(IrModule *m) {
    memset(m, 0, sizeof(*m));
    arena_init(&m->arena);
    m->target = DEFAULT_TARGET;
    m->ty_void = make_prim_type(m, TY_VOID);
    m->ty_i1   = make_prim_type(m, TY_I1);
    m->ty_i8   = make_prim_type(m, TY_I8);
    m->ty_i16  = make_prim_type(m, TY_I16);
    m->ty_i32  = make_prim_type(m, TY_I32);
    m->ty_i64  = make_prim_type(m, TY_I64);
    m->ty_f32  = make_prim_type(m, TY_F32);
    m->ty_f64  = make_prim_type(m, TY_F64);
    m->ty_ptr  = make_prim_type(m, TY_PTR);
    m->main_func_idx = -1;
    m->allow_sse41  = true;
    m->allow_popcnt = true;
    m->allow_bmi1   = true;
    m->allow_lzcnt  = true;
    m->allow_avx    = true;
    m->allow_avx2   = true;
    m->allow_fma3   = true;
}

void module_free(IrModule *m) {
    for (uint32_t i = 0; i < m->nfuncs; i++) {
        IrFunction *f = &m->funcs[i];
        for (uint32_t b = 0; b < f->nblocks; b++) {
            free(f->blocks[b]->preds);
            free(f->blocks[b]->succs);
        }
        free(f->blocks);
        free(f->vregs);
    }
    free(m->funcs);
    free(m->globals);
    free(m->named_types);
    arena_free(&m->arena);
    memset(m, 0, sizeof(*m));
}

IrType *module_find_named_type(IrModule *m, const char *name) {
    for (uint32_t i = 0; i < m->nnamed_types; i++) {
        if (strcmp(m->named_types[i]->name, name) == 0) return m->named_types[i];
    }
    return NULL;
}

IrType *module_add_named_type(IrModule *m, const char *name) {
    IrType *ex = module_find_named_type(m, name);
    if (ex) return ex;
    if (m->nnamed_types == m->named_types_cap) {
        m->named_types_cap = m->named_types_cap ? m->named_types_cap * 2 : 16;
        m->named_types = (IrType **)realloc(m->named_types, m->named_types_cap * sizeof(IrType *));
    }
    IrType *t = (IrType *)arena_alloc(&m->arena, sizeof(IrType), _Alignof(IrType));
    t->kind = TY_STRUCT;
    t->name = arena_strdupc(&m->arena, name);
    t->is_opaque = true;
    t->align = 1;
    m->named_types[m->nnamed_types++] = t;
    return t;
}

int32_t module_find_global(const IrModule *m, const char *name) {
    for (uint32_t i = 0; i < m->nglobals; i++) {
        if (strcmp(m->globals[i].name, name) == 0) return (int32_t)i;
    }
    return -1;
}

int32_t module_find_func(const IrModule *m, const char *name) {
    for (uint32_t i = 0; i < m->nfuncs; i++) {
        if (strcmp(m->funcs[i].name, name) == 0) return (int32_t)i;
    }
    return -1;
}

int32_t func_new_vreg(IrModule *m, IrFunction *f, IrType *ty, const char *name) {
    if (f->nvregs == f->vregs_cap) {
        f->vregs_cap = f->vregs_cap ? f->vregs_cap * 2 : 64;
        f->vregs = (VRegInfo *)realloc(f->vregs, f->vregs_cap * sizeof(VRegInfo));
    }
    int32_t id = (int32_t)f->nvregs++;
    VRegInfo *v = &f->vregs[id];
    memset(v, 0, sizeof(*v));
    v->ty = ty;
    v->name = name ? arena_strdupc(&m->arena, name) : NULL;
    v->phys_reg = -1;
    v->spill_slot = 0;
    v->is_fp = type_is_float(ty);
    v->param_index = -1;
    return id;
}

BasicBlock *func_new_block(IrModule *m, IrFunction *f, const char *name) {
    if (f->nblocks == f->blocks_cap) {
        f->blocks_cap = f->blocks_cap ? f->blocks_cap * 2 : 16;
        f->blocks = (BasicBlock **)realloc(f->blocks, f->blocks_cap * sizeof(BasicBlock *));
    }
    BasicBlock *bb = (BasicBlock *)arena_alloc(&m->arena, sizeof(BasicBlock), _Alignof(BasicBlock));
    bb->id = (int32_t)f->nblocks;
    bb->name = name ? arena_strdupc(&m->arena, name) : "";
    bb->idom = -1;
    f->blocks[f->nblocks++] = bb;
    return bb;
}

Inst *inst_new(IrModule *m, Opcode op, IrType *ty, int32_t dst, int line) {
    Inst *in = (Inst *)arena_alloc(&m->arena, sizeof(Inst), _Alignof(Inst));
    in->op = op;
    in->ty = ty;
    in->dst = dst;
    in->line = line;
    in->br_true = -1;
    in->br_false = -1;
    in->callee_func_idx = -1;
    return in;
}

void bb_append(BasicBlock *bb, Inst *in) {
    in->prev = bb->last;
    in->next = NULL;
    if (bb->last) bb->last->next = in;
    else bb->first = in;
    bb->last = in;
}

void bb_insert_before(BasicBlock *bb, Inst *pos, Inst *in) {
    if (!pos) {
        bb_append(bb, in);
        return;
    }
    in->next = pos;
    in->prev = pos->prev;
    if (pos->prev) pos->prev->next = in;
    else bb->first = in;
    pos->prev = in;
}

void bb_remove(BasicBlock *bb, Inst *in) {
    if (in->prev) in->prev->next = in->next;
    else bb->first = in->next;
    if (in->next) in->next->prev = in->prev;
    else bb->last = in->prev;
    in->prev = NULL;
    in->next = NULL;
}

/* ============================================================================
 * Lexer & Parser State
 * ============================================================================ */

static uint32_t fnv1a_str(const char *s) {
    uint32_t h = 2166136261u;
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        h ^= *p;
        h *= 16777619u;
    }
    return h ? h : 1u;
}

typedef struct SymSlot {
    const char *name;
    uint32_t hash;
    int32_t id;
} SymSlot;

typedef struct SymMap {
    SymSlot *slots;
    uint32_t count;
    uint32_t cap; /* power of 2 */
} SymMap;

static void symmap_reset(SymMap *s) {
    if (s->slots && s->cap > 0) memset(s->slots, 0, s->cap * sizeof(SymSlot));
    s->count = 0;
}

static void symmap_free(SymMap *s) {
    free(s->slots);
    s->slots = NULL;
    s->count = s->cap = 0;
}

static void symmap_grow(SymMap *s, uint32_t new_cap) {
    SymSlot *ns = (SymSlot *)calloc(new_cap, sizeof(SymSlot));
    uint32_t mask = new_cap - 1u;
    for (uint32_t i = 0; i < s->cap; i++) {
        if (!s->slots[i].name) continue;
        uint32_t idx = s->slots[i].hash & mask;
        while (ns[idx].name) idx = (idx + 1u) & mask;
        ns[idx] = s->slots[i];
    }
    free(s->slots);
    s->slots = ns;
    s->cap = new_cap;
}

static int32_t symmap_find(const SymMap *s, const char *name) {
    if (s->count == 0) return -1;
    uint32_t h = fnv1a_str(name);
    uint32_t mask = s->cap - 1u;
    uint32_t idx = h & mask;
    while (s->slots[idx].name) {
        if (s->slots[idx].hash == h && strcmp(s->slots[idx].name, name) == 0)
            return s->slots[idx].id;
        idx = (idx + 1u) & mask;
    }
    return -1;
}

static void symmap_put(SymMap *s, const char *name, int32_t id) {
    if (s->cap == 0) symmap_grow(s, 256);
    else if ((s->count + 1u) * 2u >= s->cap) symmap_grow(s, s->cap * 2u);
    uint32_t h = fnv1a_str(name);
    uint32_t mask = s->cap - 1u;
    uint32_t idx = h & mask;
    while (s->slots[idx].name) {
        if (s->slots[idx].hash == h && strcmp(s->slots[idx].name, name) == 0) {
            s->slots[idx].id = id;
            return;
        }
        idx = (idx + 1u) & mask;
    }
    s->slots[idx].name = name;
    s->slots[idx].hash = h;
    s->slots[idx].id = id;
    s->count++;
}

typedef struct Parser {
    IrModule *m;
    const char *src;
    size_t len;
    size_t pos;
    int line;

    /* Module-level symbol hash maps (O(1) lookup for 200+ declares & globals!) */
    SymMap func_map;
    SymMap global_map;

    /* Per-function symbol maps */
    IrFunction *cur_fn;
    SymMap vreg_map;
    SymMap block_map;
} Parser;

static inline bool p_eof(const Parser *p) { return p->pos >= p->len; }
static inline char p_peek(const Parser *p) { return p->pos < p->len ? p->src[p->pos] : '\0'; }

static inline char p_get(Parser *p) {
    if (p->pos >= p->len) return '\0';
    char c = p->src[p->pos++];
    if (c == '\n') p->line++;
    return c;
}

static void p_skip_ws(Parser *p) {
    while (!p_eof(p)) {
        char c = p_peek(p);
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
            p_get(p);
        } else if (c == ';') {
            while (!p_eof(p) && p_peek(p) != '\n') p_get(p);
        } else {
            break;
        }
    }
}

static void p_skip_hspace(Parser *p) {
    while (!p_eof(p)) {
        char c = p_peek(p);
        if (c == ' ' || c == '\t' || c == '\r') {
            p_get(p);
        } else if (c == ';') {
            while (!p_eof(p) && p_peek(p) != '\n') p_get(p);
        } else {
            break;
        }
    }
}

static void p_skip_line(Parser *p) {
    while (!p_eof(p)) {
        if (p_get(p) == '\n') break;
    }
}

static bool is_ident_char(char c) {
    return isalnum((unsigned char)c) || c == '_' || c == '.' || c == '$' || c == '-';
}

static bool p_match_char(Parser *p, char ch) {
    p_skip_ws(p);
    if (p_peek(p) == ch) {
        p_get(p);
        return true;
    }
    return false;
}

static bool p_expect_char(Parser *p, char ch) {
    if (!p_match_char(p, ch)) {
        ir_set_error(&p->m->err, p->line, "expected '%c', got '%c'", ch, p_peek(p));
        return false;
    }
    return true;
}

static bool p_peek_kw(Parser *p, const char *kw) {
    p_skip_ws(p);
    size_t klen = strlen(kw);
    if (p->pos + klen > p->len) return false;
    if (memcmp(p->src + p->pos, kw, klen) != 0) return false;
    if (p->pos + klen < p->len && is_ident_char(p->src[p->pos + klen])) return false;
    return true;
}

static bool p_match_kw(Parser *p, const char *kw) {
    if (p_peek_kw(p, kw)) {
        p->pos += strlen(kw);
        return true;
    }
    return false;
}

/* Read identifier or quoted identifier (without leading % or @) */
static const char *p_read_name(Parser *p) {
    if (p_peek(p) == '"') {
        p_get(p);
        size_t start = p->pos;
        while (!p_eof(p) && p_peek(p) != '"') {
            if (p_peek(p) == '\\' && p->pos + 1 < p->len) p_get(p);
            p_get(p);
        }
        size_t len = p->pos - start;
        if (p_peek(p) == '"') p_get(p);
        return arena_strdup(&p->m->arena, p->src + start, len);
    }
    size_t start = p->pos;
    while (!p_eof(p) && is_ident_char(p_peek(p))) p_get(p);
    return arena_strdup(&p->m->arena, p->src + start, p->pos - start);
}

static const char *p_read_word(Parser *p) {
    p_skip_ws(p);
    size_t start = p->pos;
    while (!p_eof(p) && is_ident_char(p_peek(p))) p_get(p);
    return arena_strdup(&p->m->arena, p->src + start, p->pos - start);
}

static const char *p_read_sigil_name(Parser *p, char sigil) {
    p_skip_ws(p);
    if (p_peek(p) != sigil) {
        ir_set_error(&p->m->err, p->line, "expected '%c'", sigil);
        return NULL;
    }
    p_get(p);
    return p_read_name(p);
}

/* Skip balanced (...) or {...} or [...] */
static void p_skip_balanced(Parser *p, char open_c, char close_c) {
    if (p_peek(p) != open_c) return;
    int depth = 0;
    while (!p_eof(p)) {
        char c = p_get(p);
        if (c == '"') {
            while (!p_eof(p)) {
                char sc = p_get(p);
                if (sc == '\\' && !p_eof(p)) p_get(p);
                else if (sc == '"') break;
            }
            continue;
        }
        if (c == open_c) depth++;
        else if (c == close_c) {
            depth--;
            if (depth == 0) break;
        }
    }
}

static inline bool tok_eq(const char *w, size_t n, const char *lit) {
    size_t ln = strlen(lit);
    return n == ln && memcmp(w, lit, ln) == 0;
}

/* Fast O(1) first-char-switched attribute skipper (avoids 70x linear scans!) */
static bool p_skip_one_attr(Parser *p) {
    p_skip_ws(p);
    if (p_eof(p)) return false;
    char c = p_peek(p);
    if (c == '#') {
        p_get(p);
        while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) p_get(p);
        return true;
    }
    if (c == '"') {
        p_get(p);
        while (!p_eof(p) && p_peek(p) != '"') p_get(p);
        if (p_peek(p) == '"') p_get(p);
        p_skip_ws(p);
        if (p_peek(p) == '=') {
            p_get(p);
            p_skip_ws(p);
            if (p_peek(p) == '"') {
                p_get(p);
                while (!p_eof(p) && p_peek(p) != '"') p_get(p);
                if (p_peek(p) == '"') p_get(p);
            }
        }
        return true;
    }
    if (!isalpha((unsigned char)c)) return false;

    size_t start = p->pos;
    size_t q = start;
    while (q < p->len && is_ident_char(p->src[q])) q++;
    const char *w = p->src + start;
    size_t n = q - start;

    /* Fast reject common non-attribute types/keywords */
    if ((n == 3 && (memcmp(w, "i64", 3) == 0 || memcmp(w, "i32", 3) == 0 || memcmp(w, "ptr", 3) == 0)) ||
        (n == 2 && (memcmp(w, "i8", 2) == 0 || memcmp(w, "i1", 2) == 0)) ||
        (n == 4 && memcmp(w, "void", 4) == 0) ||
        (n == 6 && memcmp(w, "double", 6) == 0) ||
        (n == 5 && memcmp(w, "float", 5) == 0)) {
        return false;
    }

    bool matched = false;
    bool may_paren = false;
    bool has_num = false;
    switch (c) {
        case 'a':
            if (tok_eq(w, n, "align")) { matched = true; has_num = true; }
            else if (tok_eq(w, n, "addrspace") || tok_eq(w, n, "alignstack") || tok_eq(w, n, "allocsize")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "alwaysinline") || tok_eq(w, n, "arcp") || tok_eq(w, n, "afn") ||
                     tok_eq(w, n, "atomic") || tok_eq(w, n, "appending") || tok_eq(w, n, "available_externally")) matched = true;
            break;
        case 'b':
            if (tok_eq(w, n, "byval") || tok_eq(w, n, "byref")) { matched = true; may_paren = true; }
            break;
        case 'c':
            if (tok_eq(w, n, "captures")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "cold") || tok_eq(w, n, "ccc") || tok_eq(w, n, "coldcc") ||
                     tok_eq(w, n, "common") || tok_eq(w, n, "contract") || tok_eq(w, n, "convergent")) matched = true;
            break;
        case 'd':
            if (tok_eq(w, n, "dereferenceable") || tok_eq(w, n, "dereferenceable_or_null")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "dso_local") || tok_eq(w, n, "dso_preemptable") || tok_eq(w, n, "default") ||
                     tok_eq(w, n, "disjoint") || tok_eq(w, n, "dllimport") || tok_eq(w, n, "dllexport")) matched = true;
            break;
        case 'e':
            if (tok_eq(w, n, "elementtype")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "exact") || tok_eq(w, n, "external") || tok_eq(w, n, "extern_weak")) matched = true;
            break;
        case 'f':
            if (tok_eq(w, n, "fastcc") || tok_eq(w, n, "fast")) matched = true;
            break;
        case 'h':
            if (tok_eq(w, n, "hidden") || tok_eq(w, n, "hot")) matched = true;
            break;
        case 'i':
            if (tok_eq(w, n, "inalloca")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "internal") || tok_eq(w, n, "inbounds") || tok_eq(w, n, "immarg") ||
                     tok_eq(w, n, "inreg") || tok_eq(w, n, "inlinehint")) matched = true;
            break;
        case 'l':
            if (tok_eq(w, n, "local_unnamed_addr") || tok_eq(w, n, "linkonce") || tok_eq(w, n, "linkonce_odr")) matched = true;
            break;
        case 'm':
            if (tok_eq(w, n, "memory")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "musttail") || tok_eq(w, n, "minsize") || tok_eq(w, n, "mustprogress")) matched = true;
            break;
        case 'n':
            if (tok_eq(w, n, "nofpclass")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "nounwind") || tok_eq(w, n, "noundef") || tok_eq(w, n, "nonnull") ||
                     tok_eq(w, n, "noalias") || tok_eq(w, n, "noreturn") || tok_eq(w, n, "nsw") ||
                     tok_eq(w, n, "nuw") || tok_eq(w, n, "nocapture") || tok_eq(w, n, "nofree") ||
                     tok_eq(w, n, "nosync") || tok_eq(w, n, "noinline") || tok_eq(w, n, "notail") ||
                     tok_eq(w, n, "nnan") || tok_eq(w, n, "ninf") || tok_eq(w, n, "nsz") ||
                     tok_eq(w, n, "nest") || tok_eq(w, n, "noredzone")) matched = true;
            break;
        case 'o':
            if (tok_eq(w, n, "optnone") || tok_eq(w, n, "optsize")) matched = true;
            break;
        case 'p':
            if (tok_eq(w, n, "preallocated")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "private") || tok_eq(w, n, "protected")) matched = true;
            break;
        case 'r':
            if (tok_eq(w, n, "range")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "readonly") || tok_eq(w, n, "readnone") ||
                     tok_eq(w, n, "returned") || tok_eq(w, n, "reassoc")) matched = true;
            break;
        case 's':
            if (tok_eq(w, n, "sret")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "signext") || tok_eq(w, n, "speculatable") ||
                     tok_eq(w, n, "swiftself") || tok_eq(w, n, "swifterror") ||
                     tok_eq(w, n, "ssp") || tok_eq(w, n, "sspstrong")) matched = true;
            break;
        case 't':
            if (tok_eq(w, n, "tail")) matched = true;
            break;
        case 'u':
            if (tok_eq(w, n, "uwtable") || tok_eq(w, n, "unnamed_addr")) { matched = true; may_paren = true; }
            break;
        case 'v':
            if (tok_eq(w, n, "vscale_range")) { matched = true; may_paren = true; }
            else if (tok_eq(w, n, "volatile")) matched = true;
            break;
        case 'w':
            if (tok_eq(w, n, "writeonly") || tok_eq(w, n, "willreturn") ||
                tok_eq(w, n, "weak") || tok_eq(w, n, "weak_odr") || tok_eq(w, n, "win64cc")) matched = true;
            break;
        case 'x':
            if (tok_eq(w, n, "x86_64_sysvcc")) matched = true;
            break;
        case 'z':
            if (tok_eq(w, n, "zeroext")) matched = true;
            break;
        default:
            break;
    }

    if (!matched) return false;
    p->pos = q;
    if (has_num) {
        p_skip_ws(p);
        while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) p_get(p);
    } else if (may_paren) {
        p_skip_hspace(p);
        if (p_peek(p) == '(') p_skip_balanced(p, '(', ')');
    }
    return true;
}

static void p_skip_attrs(Parser *p) {
    while (p_skip_one_attr(p)) {}
}

/* Parse trailing metadata & align on an instruction line: `, align 8, !tbaa !22, !invariant.load !0` */
static void p_parse_trailing_meta(Parser *p, Inst *in) {
    for (;;) {
        p_skip_hspace(p);
        if (p_peek(p) != ',') break;
        size_t save_pos = p->pos;
        int save_line = p->line;
        p_get(p); /* ',' */
        p_skip_hspace(p);
        if (p_match_kw(p, "align")) {
            p_skip_hspace(p);
            uint32_t al = 0;
            while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) {
                al = al * 10u + (uint32_t)(p_get(p) - '0');
            }
            if (in) in->align = al;
            continue;
        }
        if (p_peek(p) == '!') {
            p_get(p);
            const char *mname = p_read_name(p);
            if (in && strcmp(mname, "invariant.load") == 0) {
                in->invariant_load = true;
            }
            p_skip_hspace(p);
            if (p_peek(p) == '!') {
                p_get(p);
                while (!p_eof(p) && is_ident_char(p_peek(p))) p_get(p);
                if (p_peek(p) == '{') p_skip_balanced(p, '{', '}');
            }
            continue;
        }
        /* Not trailing metadata/align — restore comma! */
        p->pos = save_pos;
        p->line = save_line;
        break;
    }
}

/* ============================================================================
 * Type Parser
 * ============================================================================ */

static IrType *p_parse_type(Parser *p);

static IrType *p_parse_type(Parser *p) {
    p_skip_ws(p);
    char c = p_peek(p);
    if (c == '[') {
        p_get(p);
        p_skip_ws(p);
        uint64_t count = 0;
        while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) {
            count = count * 10 + (uint64_t)(p_get(p) - '0');
        }
        if (!p_match_kw(p, "x")) {
            ir_set_error(&p->m->err, p->line, "expected 'x' in array type");
            return NULL;
        }
        IrType *elem = p_parse_type(p);
        if (!elem || !p_expect_char(p, ']')) return NULL;
        IrType *t = (IrType *)arena_alloc(&p->m->arena, sizeof(IrType), _Alignof(IrType));
        t->kind = TY_ARRAY;
        t->elem = elem;
        t->array_len = count;
        type_compute_layout(t);
        return t;
    }
    if (c == '<') {
        p_get(p);
        p_skip_ws(p);
        if (p_peek(p) == '{') {
            /* Packed struct <{ ... }> */
            p_get(p);
            IrType *t = (IrType *)arena_alloc(&p->m->arena, sizeof(IrType), _Alignof(IrType));
            t->kind = TY_STRUCT;
            t->is_packed = true;
            IrType **fields = NULL;
            uint32_t nf = 0, cap = 0;
            p_skip_ws(p);
            if (p_peek(p) != '}') {
                for (;;) {
                    IrType *ft = p_parse_type(p);
                    if (!ft) { free(fields); return NULL; }
                    if (nf == cap) { cap = cap ? cap * 2 : 8; fields = (IrType **)realloc(fields, cap * sizeof(IrType *)); }
                    fields[nf++] = ft;
                    if (!p_match_char(p, ',')) break;
                }
            }
            if (!p_expect_char(p, '}') || !p_expect_char(p, '>')) { free(fields); return NULL; }
            t->nfields = nf;
            if (nf > 0) {
                t->fields = (IrType **)arena_alloc(&p->m->arena, nf * sizeof(IrType *), _Alignof(IrType *));
                t->field_offsets = (uint32_t *)arena_alloc(&p->m->arena, nf * sizeof(uint32_t), _Alignof(uint32_t));
                memcpy(t->fields, fields, nf * sizeof(IrType *));
            }
            free(fields);
            type_compute_layout(t);
            return t;
        }
        /* Vector <N x T> */
        uint64_t count = 0;
        if (p_match_kw(p, "vscale")) p_match_kw(p, "x");
        while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) {
            count = count * 10 + (uint64_t)(p_get(p) - '0');
        }
        if (!p_match_kw(p, "x")) {
            ir_set_error(&p->m->err, p->line, "expected 'x' in vector type");
            return NULL;
        }
        IrType *elem = p_parse_type(p);
        if (!elem || !p_expect_char(p, '>')) return NULL;
        IrType *t = (IrType *)arena_alloc(&p->m->arena, sizeof(IrType), _Alignof(IrType));
        t->kind = TY_VECTOR;
        t->elem = elem;
        t->array_len = count;
        type_compute_layout(t);
        return t;
    }
    if (c == '{') {
        p_get(p);
        IrType *t = (IrType *)arena_alloc(&p->m->arena, sizeof(IrType), _Alignof(IrType));
        t->kind = TY_STRUCT;
        IrType **fields = NULL;
        uint32_t nf = 0, cap = 0;
        p_skip_ws(p);
        if (p_peek(p) != '}') {
            for (;;) {
                IrType *ft = p_parse_type(p);
                if (!ft) { free(fields); return NULL; }
                if (nf == cap) { cap = cap ? cap * 2 : 8; fields = (IrType **)realloc(fields, cap * sizeof(IrType *)); }
                fields[nf++] = ft;
                if (!p_match_char(p, ',')) break;
            }
        }
        if (!p_expect_char(p, '}')) { free(fields); return NULL; }
        t->nfields = nf;
        if (nf > 0) {
            t->fields = (IrType **)arena_alloc(&p->m->arena, nf * sizeof(IrType *), _Alignof(IrType *));
            t->field_offsets = (uint32_t *)arena_alloc(&p->m->arena, nf * sizeof(uint32_t), _Alignof(uint32_t));
            memcpy(t->fields, fields, nf * sizeof(IrType *));
        }
        free(fields);
        type_compute_layout(t);
        return t;
    }
    if (c == '%') {
        const char *name = p_read_sigil_name(p, '%');
        if (!name) return NULL;
        IrType *t = module_add_named_type(p->m, name);
        /* Typed pointer suffix `*` (legacy LLVM) */
        p_skip_hspace(p);
        while (p_peek(p) == '*') { p_get(p); t = p->m->ty_ptr; }
        return t;
    }

    const char *w = p_read_word(p);
    IrType *res = NULL;
    if (strcmp(w, "void") == 0) res = p->m->ty_void;
    else if (strcmp(w, "i1") == 0) res = p->m->ty_i1;
    else if (strcmp(w, "i8") == 0) res = p->m->ty_i8;
    else if (strcmp(w, "i16") == 0) res = p->m->ty_i16;
    else if (strcmp(w, "i32") == 0) res = p->m->ty_i32;
    else if (strcmp(w, "i64") == 0) res = p->m->ty_i64;
    else if (strcmp(w, "float") == 0) res = p->m->ty_f32;
    else if (strcmp(w, "double") == 0) res = p->m->ty_f64;
    else if (strcmp(w, "ptr") == 0) {
        p_skip_hspace(p);
        if (p->pos + 9 <= p->len && memcmp(p->src + p->pos, "addrspace", 9) == 0 &&
            (p->pos + 9 == p->len || !is_ident_char(p->src[p->pos + 9]))) {
            p->pos += 9;
            p_skip_ws(p);
            if (p_peek(p) == '(') p_skip_balanced(p, '(', ')');
        }
        res = p->m->ty_ptr;
    } else if (strcmp(w, "opaque") == 0) {
        res = p->m->ty_void;
    } else if (w[0] == 'i' && isdigit((unsigned char)w[1])) {
        /* Unsupported integer width like i128 — parse cleanly as vector-like or fail if reachable */
        IrType *t = (IrType *)arena_alloc(&p->m->arena, sizeof(IrType), _Alignof(IrType));
        t->kind = TY_VECTOR;
        t->name = w;
        res = t;
    } else {
        ir_set_error(&p->m->err, p->line, "unknown LLVM type '%s'", w);
        return NULL;
    }

    /* Handle legacy typed pointer `*` or function pointer `(...)*` */
    p_skip_hspace(p);
    while (p_peek(p) == '*') { p_get(p); res = p->m->ty_ptr; }
    return res;
}

/* ============================================================================
 * Function & Global Table Lookup / Registration
 * ============================================================================ */

static int32_t ensure_func_slot(Parser *p, const char *name) {
    int32_t idx = symmap_find(&p->func_map, name);
    if (idx >= 0) return idx;
    IrModule *m = p->m;
    if (m->nfuncs == m->funcs_cap) {
        /* A forward call in a function body can grow this array. */
        ptrdiff_t active = p->cur_fn ? p->cur_fn - m->funcs : -1;
        m->funcs_cap = m->funcs_cap ? m->funcs_cap * 2 : 128;
        m->funcs = (IrFunction *)realloc(m->funcs, m->funcs_cap * sizeof(IrFunction));
        if (active >= 0) p->cur_fn = &m->funcs[active];
    }
    idx = (int32_t)m->nfuncs++;
    memset(&m->funcs[idx], 0, sizeof(IrFunction));
    m->funcs[idx].name = arena_strdupc(&m->arena, name);
    m->funcs[idx].sret_vreg = -1;
    m->funcs[idx].import_idx = -1;
    symmap_put(&p->func_map, m->funcs[idx].name, idx);
    return idx;
}

static int32_t ensure_vreg(Parser *p, const char *name, IrType *ty) {
    int32_t id = symmap_find(&p->vreg_map, name);
    if (id >= 0) {
        if (ty && !p->cur_fn->vregs[id].ty) {
            p->cur_fn->vregs[id].ty = ty;
            p->cur_fn->vregs[id].is_fp = type_is_float(ty);
        }
        return id;
    }
    id = func_new_vreg(p->m, p->cur_fn, ty, name);
    symmap_put(&p->vreg_map, p->cur_fn->vregs[id].name, id);
    return id;
}

static int32_t ensure_block(Parser *p, const char *name) {
    int32_t id = symmap_find(&p->block_map, name);
    if (id >= 0) return id;
    BasicBlock *bb = func_new_block(p->m, p->cur_fn, name);
    symmap_put(&p->block_map, bb->name, bb->id);
    return bb->id;
}

/* ============================================================================
 * Constant & Operand Parsing
 * ============================================================================ */

static bool p_parse_int_or_float_literal(Parser *p, IrType *ty, Operand *out) {
    p_skip_ws(p);
    size_t start = p->pos;
    if (p_peek(p) == '-' || p_peek(p) == '+') p_get(p);
    if (p_peek(p) == '0' && (p->pos + 1 < p->len) && (p->src[p->pos + 1] == 'x' || p->src[p->pos + 1] == 'X')) {
        p_get(p);
        p_get(p);
        size_t hex_start = p->pos;
        while (!p_eof(p) && isxdigit((unsigned char)p_peek(p))) p_get(p);
        char buf[64];
        size_t hlen = p->pos - hex_start;
        if (hlen >= sizeof(buf)) hlen = sizeof(buf) - 1;
        memcpy(buf, p->src + hex_start, hlen);
        buf[hlen] = '\0';
        uint64_t bits = strtoull(buf, NULL, 16);
        if (type_is_float(ty)) {
            out->kind = OP_IMM_F;
            out->ty = ty;
            out->imm_f_bits = bits;
        } else {
            out->kind = OP_IMM_I;
            out->ty = ty;
            out->imm_i = (int64_t)bits;
        }
        return true;
    }
    while (!p_eof(p) && (isdigit((unsigned char)p_peek(p)) || p_peek(p) == '.' ||
                         p_peek(p) == 'e' || p_peek(p) == 'E')) {
        char c = p_get(p);
        if ((c == 'e' || c == 'E') && (p_peek(p) == '+' || p_peek(p) == '-')) p_get(p);
    }
    size_t nlen = p->pos - start;
    if (nlen == 0) return false;
    char buf[128];
    if (nlen >= sizeof(buf)) nlen = sizeof(buf) - 1;
    memcpy(buf, p->src + start, nlen);
    buf[nlen] = '\0';
    if (type_is_float(ty)) {
        double dv = strtod(buf, NULL);
        uint64_t bits = 0;
        memcpy(&bits, &dv, sizeof(bits));
        out->kind = OP_IMM_F;
        out->ty = ty;
        out->imm_f_bits = bits;
    } else {
        /* Parse signed or large unsigned 64-bit integer */
        int64_t iv;
        if (buf[0] == '-') {
            iv = strtoll(buf, NULL, 10);
        } else {
            uint64_t uv = strtoull(buf, NULL, 10);
            iv = (int64_t)uv;
        }
        out->kind = OP_IMM_I;
        out->ty = ty;
        out->imm_i = iv;
    }
    return true;
}

static bool p_parse_operand(Parser *p, IrType *ty, Operand *out) {
    memset(out, 0, sizeof(*out));
    out->ty = ty;
    p_skip_ws(p);
    char c = p_peek(p);
    if (c == '%') {
        const char *name = p_read_sigil_name(p, '%');
        if (!name) return false;
        out->kind = OP_VREG;
        out->vreg = ensure_vreg(p, name, ty);
        return true;
    }
    if (c == '@') {
        const char *name = p_read_sigil_name(p, '@');
        if (!name) return false;
        out->kind = OP_GLOBAL;
        out->sym.name = name;
        out->sym.global_idx = -1;
        out->sym.func_idx = -1;
        return true;
    }
    if (p_match_kw(p, "true")) {
        out->kind = OP_IMM_I;
        out->imm_i = 1;
        return true;
    }
    if (p_match_kw(p, "false")) {
        out->kind = OP_IMM_I;
        out->imm_i = 0;
        return true;
    }
    if (p_match_kw(p, "null")) {
        out->kind = OP_NULL;
        return true;
    }
    if (p_match_kw(p, "zeroinitializer")) {
        out->kind = OP_UNDEF; /* zero-initialized */
        out->imm_i = 0;
        out->imm_f_bits = 0;
        return true;
    }
    if (p_match_kw(p, "undef") || p_match_kw(p, "poison")) {
        out->kind = OP_UNDEF;
        out->imm_i = 0;
        out->imm_f_bits = 0;
        return true;
    }
    if (p_match_kw(p, "getelementptr")) {
        /* A constant GEP in a pointer initializer or argument contributes
         * a byte addend to the symbol, including nested array/field offsets. */
        while (p_match_kw(p, "inbounds") || p_match_kw(p, "nuw") || p_match_kw(p, "nusw")) {}
        if (!p_expect_char(p, '(')) return false;
        IrType *elem = p_parse_type(p);
        if (!elem || !p_expect_char(p, ',')) return false;
        IrType *ptr = p_parse_type(p);
        if (!ptr || !p_parse_operand(p, ptr, out)) return false;
        uint64_t offset = 0;
        bool first = true;
        while (p_match_char(p, ',')) {
            p_match_kw(p, "inrange");
            IrType *index_ty = p_parse_type(p);
            Operand index;
            if (!type_is_int(index_ty) || !p_parse_operand(p, index_ty, &index) || index.kind != OP_IMM_I)
                goto bad_gep;
            int bits = type_int_bits(index_ty);
            uint64_t u = (uint64_t)index.imm_i;
            int64_t i = (bits < 64) ? (int64_t)((u << (64 - bits)) >> (64 - bits)) : (int64_t)u;
            if (bits < 64 && (u & (1ULL << (bits - 1)))) i |= (int64_t)(~0ULL << bits);
            if (first) {
                first = false;
            } else if (elem->kind == TY_STRUCT) {
                if ((uint64_t)i >= elem->nfields) goto bad_gep;
                offset += elem->field_offsets[i];
                elem = elem->fields[i];
                continue;
            } else if (elem->kind == TY_ARRAY) {
                elem = elem->elem;
            } else {
                goto bad_gep;
            }
            offset += (uint64_t)i * elem->size;
        }
        if (!p_expect_char(p, ')')) return false;
        out->ty = ty;
        if (out->kind == OP_GLOBAL) {
            offset += (uint64_t)(int64_t)out->sym.addend;
            if ((int64_t)offset != (int32_t)offset) goto bad_gep;
            out->sym.addend = (int32_t)offset;
        } else if (out->kind == OP_NULL || out->kind == OP_IMM_I) {
            out->kind = OP_IMM_I;
            out->imm_i = (int64_t)(offset + (uint64_t)out->imm_i);
        } else {
            goto bad_gep;
        }
        return true;
bad_gep:
        ir_set_error(&p->m->err, p->line, "unsupported constant getelementptr");
        return false;
    }
    bool is_bc = p_match_kw(p, "bitcast");
    bool is_i2p = !is_bc && p_match_kw(p, "inttoptr");
    bool is_p2i = !is_bc && !is_i2p && p_match_kw(p, "ptrtoint");
    if (is_bc || is_i2p || is_p2i) {
        const char *opname = is_bc ? "bitcast" : (is_i2p ? "inttoptr" : "ptrtoint");
        if (!p_expect_char(p, '(')) return false;
        IrType *src_ty = p_parse_type(p);
        if (!src_ty) return false;
        Operand src;
        if (!p_parse_operand(p, src_ty, &src)) return false;
        if (!p_match_kw(p, "to")) {
            ir_set_error(&p->m->err, p->line, "expected 'to' in constant %s", opname);
            return false;
        }
        IrType *dst_ty = p_parse_type(p);
        if (!dst_ty || !p_expect_char(p, ')')) return false;

        if (ty && ty->kind != TY_VOID && dst_ty->kind != ty->kind) {
            ir_set_error(&p->m->err, p->line, "type mismatch in constant %s expression", opname);
            return false;
        }

        /* Validate cast type legality up front so undef/null cannot bypass type rules. */
        bool valid_types = false;
        if (is_i2p) {
            valid_types = type_is_int(src_ty) && dst_ty->kind == TY_PTR;
        } else if (is_p2i) {
            valid_types = src_ty->kind == TY_PTR && type_is_int(dst_ty);
        } else { /* bitcast */
            if (src_ty->kind == TY_PTR && dst_ty->kind == TY_PTR) {
                valid_types = true;
            } else if (type_is_scalar(src_ty) && type_is_scalar(dst_ty) &&
                       src_ty->kind != TY_PTR && dst_ty->kind != TY_PTR) {
                int sb = type_is_int(src_ty) ? type_int_bits(src_ty)
                                             : (src_ty->kind == TY_F32 ? 32 : 64);
                int db = type_is_int(dst_ty) ? type_int_bits(dst_ty)
                                             : (dst_ty->kind == TY_F32 ? 32 : 64);
                valid_types = (sb > 0 && sb == db);
            }
        }
        if (!valid_types) {
            ir_set_error(&p->m->err, p->line, "unsupported constant %s expression", opname);
            return false;
        }

        IrType *res_ty = (ty && ty->kind != TY_VOID) ? ty : dst_ty;
        if (src.kind == OP_UNDEF) {
            *out = src;
            out->ty = res_ty;
            return true;
        }
        if (src.kind == OP_GLOBAL) {
            bool ok_sym = (is_bc && src_ty->kind == TY_PTR && dst_ty->kind == TY_PTR) ||
                          (is_p2i && src_ty->kind == TY_PTR && dst_ty->kind == TY_I64);
            if (!ok_sym) {
                ir_set_error(&p->m->err, p->line, "unsupported constant %s of symbol '@%s'",
                             opname, src.sym.name ? src.sym.name : "");
                return false;
            }
            *out = src;
            out->ty = res_ty;
            return true;
        }
        if (src.kind == OP_NULL) {
            if (src_ty->kind != TY_PTR) {
                ir_set_error(&p->m->err, p->line, "unsupported constant %s of null", opname);
                return false;
            }
            if (is_bc && dst_ty->kind == TY_PTR) {
                out->kind = OP_NULL;
                out->ty = res_ty;
                return true;
            }
            if (is_p2i && type_is_int(dst_ty)) {
                out->kind = OP_IMM_I;
                out->ty = res_ty;
                out->imm_i = 0;
                return true;
            }
            ir_set_error(&p->m->err, p->line, "unsupported constant %s of null", opname);
            return false;
        }
        if (src.kind == OP_IMM_I) {
            int sbits = type_is_int(src_ty) ? type_int_bits(src_ty) : (src_ty->kind == TY_PTR ? 64 : 0);
            uint64_t uval = (uint64_t)src.imm_i;
            if (sbits > 0 && sbits < 64) uval &= (1ULL << sbits) - 1ULL;
            if (is_i2p) {
                if (uval == 0) {
                    out->kind = OP_NULL;
                } else {
                    out->kind = OP_IMM_I;
                    out->imm_i = (int64_t)uval;
                }
                out->ty = res_ty;
                return true;
            }
            if (is_p2i) {
                int dbits = type_int_bits(dst_ty);
                if (dbits < 64) uval &= (1ULL << dbits) - 1ULL;
                out->kind = OP_IMM_I;
                out->ty = res_ty;
                out->imm_i = (int64_t)uval;
                return true;
            }
            /* Constant bitcast from pointer-valued or integer immediate */
            if (src_ty->kind == TY_PTR && dst_ty->kind == TY_PTR) {
                if (uval == 0) {
                    out->kind = OP_NULL;
                } else {
                    out->kind = OP_IMM_I;
                    out->imm_i = (int64_t)uval;
                }
                out->ty = res_ty;
                return true;
            }
            if (type_is_int(src_ty) && type_is_int(dst_ty) && type_int_bits(src_ty) == type_int_bits(dst_ty)) {
                out->kind = OP_IMM_I;
                out->ty = res_ty;
                out->imm_i = (int64_t)uval;
                return true;
            }
            if (src_ty->kind == TY_I64 && dst_ty->kind == TY_F64) {
                out->kind = OP_IMM_F;
                out->ty = res_ty;
                out->imm_f_bits = uval;
                return true;
            }
            if (src_ty->kind == TY_I32 && dst_ty->kind == TY_F32) {
                uint32_t fb = (uint32_t)uval;
                float fv = 0.0f;
                memcpy(&fv, &fb, sizeof(fv));
                double dv = (double)fv;
                float rt = (float)dv;
                uint32_t rt_bits = 0;
                memcpy(&rt_bits, &rt, sizeof(rt_bits));
                if (rt_bits != fb) {
                    ir_set_error(&p->m->err, p->line,
                                 "unsupported non-canonical float constant bitcast (0x%08x)", fb);
                    return false;
                }
                uint64_t dbits = 0;
                memcpy(&dbits, &dv, sizeof(dbits));
                out->kind = OP_IMM_F;
                out->ty = res_ty;
                out->imm_f_bits = dbits;
                return true;
            }
            ir_set_error(&p->m->err, p->line, "unsupported constant bitcast expression");
            return false;
        }
        if (src.kind == OP_IMM_F && is_bc) {
            if (src_ty->kind == TY_F64 && dst_ty->kind == TY_I64) {
                out->kind = OP_IMM_I;
                out->ty = res_ty;
                out->imm_i = (int64_t)src.imm_f_bits;
                return true;
            }
            if (src_ty->kind == TY_F32 && dst_ty->kind == TY_I32) {
                double dv = 0.0;
                memcpy(&dv, &src.imm_f_bits, sizeof(dv));
                float fv = (float)dv;
                uint32_t fb = 0;
                memcpy(&fb, &fv, sizeof(fb));
                out->kind = OP_IMM_I;
                out->ty = res_ty;
                out->imm_i = (int64_t)(uint64_t)fb;
                return true;
            }
            if (src_ty->kind == dst_ty->kind && type_is_float(dst_ty)) {
                out->kind = OP_IMM_F;
                out->ty = res_ty;
                out->imm_f_bits = src.imm_f_bits;
                return true;
            }
        }
        ir_set_error(&p->m->err, p->line, "unsupported constant %s expression", opname);
        return false;
    }
    if (isdigit((unsigned char)c) || c == '-' || c == '+') {
        return p_parse_int_or_float_literal(p, ty, out);
    }
    ir_set_error(&p->m->err, p->line, "unexpected token in operand starting with '%c'", c);
    return false;
}

/* ============================================================================
 * Global Initializer Parser (handles c"...", { i64 15, ptr @.str.b.0 }, etc.)
 * ============================================================================ */

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

typedef struct RelocVec {
    GlobalReloc *items;
    uint32_t count;
    uint32_t cap;
} RelocVec;

static void relocvec_push(RelocVec *rv, uint32_t off, const Operand *target) {
    if (rv->count == rv->cap) {
        rv->cap = rv->cap ? rv->cap * 2 : 4;
        rv->items = (GlobalReloc *)realloc(rv->items, rv->cap * sizeof(GlobalReloc));
    }
    rv->items[rv->count].offset = off;
    rv->items[rv->count].target_name = target->sym.name;
    rv->items[rv->count].addend = target->sym.addend;
    rv->items[rv->count].target_global = -1;
    rv->items[rv->count].target_func = -1;
    rv->count++;
}

static bool p_parse_global_init(Parser *p, IrType *ty, uint8_t *buf, uint32_t base_off, RelocVec *rv) {
    p_skip_ws(p);
    if (p_match_kw(p, "zeroinitializer") || p_match_kw(p, "undef") || p_match_kw(p, "poison")) {
        /* buffer is already zeroed */
        return true;
    }
    if (p_peek(p) == 'c' && p->pos + 1 < p->len && p->src[p->pos + 1] == '"') {
        p_get(p); /* 'c' */
        p_get(p); /* '"' */
        uint32_t idx = 0;
        while (!p_eof(p) && p_peek(p) != '"') {
            uint8_t byte_val = 0;
            char ch = p_get(p);
            if (ch == '\\') {
                char h1 = p_get(p);
                if (h1 == '\\') {
                    byte_val = '\\';
                } else {
                    char h2 = p_get(p);
                    int v1 = hex_val(h1), v2 = hex_val(h2);
                    if (v1 >= 0 && v2 >= 0) byte_val = (uint8_t)((v1 << 4) | v2);
                    else byte_val = (uint8_t)h1;
                }
            } else {
                byte_val = (uint8_t)ch;
            }
            if (idx < ty->size) buf[base_off + idx] = byte_val;
            idx++;
        }
        if (p_peek(p) == '"') p_get(p);
        return true;
    }
    if (ty->kind == TY_STRUCT && p_peek(p) == '{') {
        p_get(p);
        for (uint32_t i = 0; i < ty->nfields; i++) {
            if (i > 0 && !p_expect_char(p, ',')) return false;
            IrType *ft = p_parse_type(p);
            if (!ft) return false;
            if (!p_parse_global_init(p, ty->fields[i], buf, base_off + ty->field_offsets[i], rv))
                return false;
        }
        return p_expect_char(p, '}');
    }
    if (ty->kind == TY_ARRAY && p_peek(p) == '[') {
        p_get(p);
        for (uint64_t i = 0; i < ty->array_len; i++) {
            if (i > 0 && !p_expect_char(p, ',')) return false;
            IrType *et = p_parse_type(p);
            if (!et) return false;
            if (!p_parse_global_init(p, ty->elem, buf, base_off + (uint32_t)(i * ty->elem->size), rv))
                return false;
        }
        return p_expect_char(p, ']');
    }
    Operand op;
    if (!p_parse_operand(p, ty, &op)) return false;
    if (op.kind == OP_GLOBAL) {
        relocvec_push(rv, base_off, &op);
        return true;
    }
    if (op.kind == OP_NULL || op.kind == OP_UNDEF) {
        return true;
    }
    if (op.kind == OP_IMM_I) {
        uint64_t u = (uint64_t)op.imm_i;
        memcpy(buf + base_off, &u, ty->size <= 8 ? ty->size : 8);
        return true;
    }
    if (op.kind == OP_IMM_F) {
        if (ty->kind == TY_F64) {
            memcpy(buf + base_off, &op.imm_f_bits, 8);
        } else if (ty->kind == TY_F32) {
            double dv;
            memcpy(&dv, &op.imm_f_bits, 8);
            float fv = (float)dv;
            memcpy(buf + base_off, &fv, 4);
        }
        return true;
    }
    return true;
}

static bool p_parse_global(Parser *p, const char *name) {
    if (!p_expect_char(p, '=')) return false;
    bool is_const = false;
    bool is_external = false;
    bool is_internal = false;
    for (;;) {
        p_skip_ws(p);
        if (p_match_kw(p, "private") || p_match_kw(p, "internal")) { is_internal = true; continue; }
        if (p_match_kw(p, "external")) { is_external = true; continue; }
        if (p_match_kw(p, "constant")) { is_const = true; break; }
        if (p_match_kw(p, "global")) { is_const = false; break; }
        if (p_skip_one_attr(p)) continue;
        break;
    }
    IrType *ty = p_parse_type(p);
    if (!ty) return false;

    uint32_t sz = ty->size > 0 ? ty->size : 1;
    uint8_t *data = (uint8_t *)arena_alloc(&p->m->arena, sz, 8);
    RelocVec rv = {0};
    bool is_zeroinit = false;

    p_skip_hspace(p);
    if (!is_external && !p_eof(p) && p_peek(p) != ',' && p_peek(p) != '\n') {
        if (p_peek_kw(p, "zeroinitializer")) is_zeroinit = true;
        if (!p_parse_global_init(p, ty, data, 0, &rv)) {
            free(rv.items);
            return false;
        }
    }

    uint32_t align = ty->align > 0 ? ty->align : 1;
    for (;;) {
        p_skip_hspace(p);
        if (p_peek(p) != ',') break;
        p_get(p);
        p_skip_hspace(p);
        if (p_match_kw(p, "align")) {
            p_skip_hspace(p);
            align = 0;
            while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) {
                align = align * 10u + (uint32_t)(p_get(p) - '0');
            }
        } else {
            /* skip section / comdat / metadata */
            while (!p_eof(p) && p_peek(p) != ',' && p_peek(p) != '\n') p_get(p);
        }
    }

    IrModule *m = p->m;
    if (m->nglobals == m->globals_cap) {
        m->globals_cap = m->globals_cap ? m->globals_cap * 2 : 32;
        m->globals = (IrGlobal *)realloc(m->globals, m->globals_cap * sizeof(IrGlobal));
    }
    IrGlobal *g = &m->globals[m->nglobals++];
    memset(g, 0, sizeof(*g));
    g->name = name;
    g->ty = ty;
    g->is_const = is_const;
    g->is_external = is_external;
    g->is_internal = is_internal;
    g->is_zeroinit = is_zeroinit;
    g->align = align;
    g->data = data;
    g->data_size = sz;
    symmap_put(&p->global_map, g->name, (int32_t)(m->nglobals - 1u));
    if (rv.count > 0) {
        g->relocs = (GlobalReloc *)arena_alloc(&m->arena, rv.count * sizeof(GlobalReloc), _Alignof(GlobalReloc));
        memcpy(g->relocs, rv.items, rv.count * sizeof(GlobalReloc));
        g->nrelocs = rv.count;
    }
    free(rv.items);
    return true;
}

/* ============================================================================
 * Function Body / Instruction Parser
 * ============================================================================ */

static void mark_fn_unsupported(IrFunction *f, int line, const char *fmt, ...) {
    if (f->has_unsupported) return;
    f->has_unsupported = true;
    f->unsupported_line = line;
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(f->unsupported_msg, sizeof(f->unsupported_msg), fmt, ap);
    va_end(ap);
}

static bool p_parse_icmp_pred(Parser *p, IcmpPred *out) {
    const char *w = p_read_word(p);
    if (strcmp(w, "eq") == 0) *out = ICMP_EQ;
    else if (strcmp(w, "ne") == 0) *out = ICMP_NE;
    else if (strcmp(w, "slt") == 0) *out = ICMP_SLT;
    else if (strcmp(w, "sle") == 0) *out = ICMP_SLE;
    else if (strcmp(w, "sgt") == 0) *out = ICMP_SGT;
    else if (strcmp(w, "sge") == 0) *out = ICMP_SGE;
    else if (strcmp(w, "ult") == 0) *out = ICMP_ULT;
    else if (strcmp(w, "ule") == 0) *out = ICMP_ULE;
    else if (strcmp(w, "ugt") == 0) *out = ICMP_UGT;
    else if (strcmp(w, "uge") == 0) *out = ICMP_UGE;
    else {
        ir_set_error(&p->m->err, p->line, "unknown icmp predicate '%s'", w);
        return false;
    }
    return true;
}

static bool p_parse_fcmp_pred(Parser *p, FcmpPred *out) {
    const char *w = p_read_word(p);
    if (strcmp(w, "false") == 0) *out = FCMP_FALSE;
    else if (strcmp(w, "oeq") == 0) *out = FCMP_OEQ;
    else if (strcmp(w, "ogt") == 0) *out = FCMP_OGT;
    else if (strcmp(w, "oge") == 0) *out = FCMP_OGE;
    else if (strcmp(w, "olt") == 0) *out = FCMP_OLT;
    else if (strcmp(w, "ole") == 0) *out = FCMP_OLE;
    else if (strcmp(w, "one") == 0) *out = FCMP_ONE;
    else if (strcmp(w, "ord") == 0) *out = FCMP_ORD;
    else if (strcmp(w, "uno") == 0) *out = FCMP_UNO;
    else if (strcmp(w, "ueq") == 0) *out = FCMP_UEQ;
    else if (strcmp(w, "ugt") == 0) *out = FCMP_UGT;
    else if (strcmp(w, "uge") == 0) *out = FCMP_UGE;
    else if (strcmp(w, "ult") == 0) *out = FCMP_ULT;
    else if (strcmp(w, "ule") == 0) *out = FCMP_ULE;
    else if (strcmp(w, "une") == 0) *out = FCMP_UNE;
    else if (strcmp(w, "true") == 0) *out = FCMP_TRUE;
    else {
        ir_set_error(&p->m->err, p->line, "unknown fcmp predicate '%s'", w);
        return false;
    }
    return true;
}

/* A front end may have lowered the result buffer to an explicit sret
 * parameter already. That pointer must also be live at every SysV return. */
static bool p_argument_attrs(Parser *p) {
    bool sret = false;
    do {
        if (p->m->target == TARGET_SYSV_LINUX) {
            if (p_peek_kw(p, "sret")) sret = true;
            if (p_peek_kw(p, "byval"))
                mark_fn_unsupported(p->cur_fn, p->line, "explicit byval stack copies are unsupported");
        }
    } while (p_skip_one_attr(p));
    return sret;
}

static bool p_parse_call(Parser *p, BasicBlock *bb, int32_t dst, int line) {
    /* Optional calling conv and return attributes */
    p_skip_attrs(p);
    IrType *ret_ty = p_parse_type(p);
    if (!ret_ty) return false;
    /* An indirect variadic call has no declaration to consult. */
    bool vararg = false;
    p_skip_ws(p);
    if (p_peek(p) == '(') {
        size_t begin = p->pos;
        p_skip_balanced(p, '(', ')');
        for (size_t i = begin; i + 3 <= p->pos; i++)
            if (memcmp(p->src + i, "...", 3) == 0) vararg = true;
        p_skip_ws(p);
        if (p_peek(p) == '*') p_get(p);
    }

    p_skip_ws(p);
    Inst *in = inst_new(p->m, IR_CALL, ret_ty, dst, line);
    in->call_is_vararg = vararg;
    if (dst >= 0) {
        p->cur_fn->vregs[dst].ty = ret_ty;
        p->cur_fn->vregs[dst].is_fp = type_is_float(ret_ty);
    }
    if (p_peek(p) == '@') {
        const char *cname = p_read_sigil_name(p, '@');
        if (!cname) return false;
        in->callee_name = cname;
        in->callee_func_idx = ensure_func_slot(p, cname);
    } else if (p_peek(p) == '%') {
        if (!p_parse_operand(p, p->m->ty_ptr, &in->callee_ptr)) return false;
        in->callee_func_idx = -1;
    } else if (p_match_kw(p, "asm")) {
        /* Accept empty inline asm compiler barrier (`call void asm [sideeffect] "", "..."(...)`) as no-op */
        if (dst < 0 && ret_ty->kind == TY_VOID) {
            while (p_match_kw(p, "sideeffect") || p_match_kw(p, "alignstack") ||
                   p_match_kw(p, "inteldialect") || p_match_kw(p, "unwind")) {}
            p_skip_ws(p);
            if (p->pos + 1 < p->len && p->src[p->pos] == '"' && p->src[p->pos + 1] == '"') {
                p_skip_line(p);
                return true;
            }
        }
        mark_fn_unsupported(p->cur_fn, line, "inline asm call is not supported");
        p_skip_line(p);
        return true;
    } else {
        ir_set_error(&p->m->err, line, "expected callee @name or %%ptr in call");
        return false;
    }

    if (!p_expect_char(p, '(')) return false;
    Operand *args = NULL;
    uint32_t nargs = 0, cap = 0;
    p_skip_ws(p);
    if (p_peek(p) != ')') {
        for (;;) {
            p_skip_attrs(p);
            IrType *aty = p_parse_type(p);
            if (!aty) { free(args); return false; }
            p_argument_attrs(p);
            Operand aop;
            if (!p_parse_operand(p, aty, &aop)) { free(args); return false; }
            if (nargs == cap) { cap = cap ? cap * 2 : 8; args = (Operand *)realloc(args, cap * sizeof(Operand)); }
            args[nargs++] = aop;
            if (!p_match_char(p, ',')) break;
        }
    }
    if (!p_expect_char(p, ')')) { free(args); return false; }
    if (nargs > 0) {
        in->call_args = (Operand *)arena_alloc(&p->m->arena, nargs * sizeof(Operand), _Alignof(Operand));
        memcpy(in->call_args, args, nargs * sizeof(Operand));
        in->call_nargs = nargs;
    }
    free(args);

    /* Optional trailing call attributes & metadata */
    p_skip_attrs(p);
    p_parse_trailing_meta(p, in);
    bb_append(bb, in);
    return true;
}

static bool p_parse_instruction(Parser *p, BasicBlock *bb) {
    p_skip_ws(p);
    int line = p->line;
    int32_t dst = -1;

    /* Check for `%dst = ...` */
    if (p_peek(p) == '%') {
        const char *vname = p_read_sigil_name(p, '%');
        if (!vname) return false;
        if (!p_expect_char(p, '=')) return false;
        dst = ensure_vreg(p, vname, NULL);
    }

    /* Optional `tail` / `musttail` / `notail` before `call` */
    if (p_match_kw(p, "tail") || p_match_kw(p, "musttail") || p_match_kw(p, "notail")) {
        /* fall through to call */
    }

    const char *op = p_read_word(p);
    if (strcmp(op, "call") == 0) {
        return p_parse_call(p, bb, dst, line);
    }

    if (strcmp(op, "ret") == 0) {
        if (p_match_kw(p, "void")) {
            Inst *in = inst_new(p->m, IR_RET, p->m->ty_void, -1, line);
            if (p->cur_fn->sret_vreg >= 0) {
                in->ty = p->m->ty_ptr;
                in->a = (Operand){.kind = OP_VREG, .ty = in->ty, .vreg = p->cur_fn->sret_vreg};
            }
            p_parse_trailing_meta(p, in);
            bb_append(bb, in);
            return true;
        }
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_RET, ty, -1, line);
        if (!p_parse_operand(p, ty, &in->a)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "br") == 0) {
        if (p_match_kw(p, "label")) {
            const char *lname = p_read_sigil_name(p, '%');
            if (!lname) return false;
            Inst *in = inst_new(p->m, IR_BR, p->m->ty_void, -1, line);
            in->br_true = ensure_block(p, lname);
            p_parse_trailing_meta(p, in);
            bb_append(bb, in);
            return true;
        }
        IrType *cty = p_parse_type(p);
        if (!cty) return false;
        Inst *in = inst_new(p->m, IR_CONDBR, p->m->ty_void, -1, line);
        if (!p_parse_operand(p, cty, &in->a)) return false;
        if (!p_expect_char(p, ',') || !p_match_kw(p, "label")) {
            ir_set_error(&p->m->err, line, "expected ', label' in conditional br");
            return false;
        }
        const char *lt = p_read_sigil_name(p, '%');
        if (!lt) return false;
        if (!p_expect_char(p, ',') || !p_match_kw(p, "label")) {
            ir_set_error(&p->m->err, line, "expected ', label' for false branch");
            return false;
        }
        const char *lf = p_read_sigil_name(p, '%');
        if (!lf) return false;
        in->br_true = ensure_block(p, lt);
        in->br_false = ensure_block(p, lf);
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "switch") == 0) {
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_SWITCH, ty, -1, line);
        if (!p_parse_operand(p, ty, &in->a)) return false;
        if (!p_expect_char(p, ',') || !p_match_kw(p, "label")) return false;
        const char *ldef = p_read_sigil_name(p, '%');
        if (!ldef) return false;
        in->br_true = ensure_block(p, ldef);
        if (!p_expect_char(p, '[')) return false;
        SwitchCase *cases = NULL;
        uint32_t nc = 0, cap = 0;
        for (;;) {
            p_skip_ws(p);
            if (p_peek(p) == ']') { p_get(p); break; }
            IrType *cty = p_parse_type(p);
            if (!cty) { free(cases); return false; }
            Operand cv;
            if (!p_parse_operand(p, cty, &cv)) { free(cases); return false; }
            if (!p_expect_char(p, ',') || !p_match_kw(p, "label")) { free(cases); return false; }
            const char *cl = p_read_sigil_name(p, '%');
            if (!cl) { free(cases); return false; }
            if (nc == cap) { cap = cap ? cap * 2 : 8; cases = (SwitchCase *)realloc(cases, cap * sizeof(SwitchCase)); }
            cases[nc].val = cv.imm_i;
            cases[nc].block_id = ensure_block(p, cl);
            nc++;
        }
        if (nc > 0) {
            in->sw_cases = (SwitchCase *)arena_alloc(&p->m->arena, nc * sizeof(SwitchCase), _Alignof(SwitchCase));
            memcpy(in->sw_cases, cases, nc * sizeof(SwitchCase));
            in->sw_ncases = nc;
        }
        free(cases);
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "unreachable") == 0) {
        Inst *in = inst_new(p->m, IR_UNREACHABLE, p->m->ty_void, -1, line);
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    /* Binary ops: int and float */
    Opcode binop = IR_NOP;
    if (strcmp(op, "add") == 0) binop = IR_ADD;
    else if (strcmp(op, "sub") == 0) binop = IR_SUB;
    else if (strcmp(op, "mul") == 0) binop = IR_MUL;
    else if (strcmp(op, "sdiv") == 0) binop = IR_SDIV;
    else if (strcmp(op, "udiv") == 0) binop = IR_UDIV;
    else if (strcmp(op, "srem") == 0) binop = IR_SREM;
    else if (strcmp(op, "urem") == 0) binop = IR_UREM;
    else if (strcmp(op, "shl") == 0) binop = IR_SHL;
    else if (strcmp(op, "lshr") == 0) binop = IR_LSHR;
    else if (strcmp(op, "ashr") == 0) binop = IR_ASHR;
    else if (strcmp(op, "and") == 0) binop = IR_AND;
    else if (strcmp(op, "or") == 0) binop = IR_OR;
    else if (strcmp(op, "xor") == 0) binop = IR_XOR;
    else if (strcmp(op, "fadd") == 0) binop = IR_FADD;
    else if (strcmp(op, "fsub") == 0) binop = IR_FSUB;
    else if (strcmp(op, "fmul") == 0) binop = IR_FMUL;
    else if (strcmp(op, "fdiv") == 0) binop = IR_FDIV;
    else if (strcmp(op, "frem") == 0) binop = IR_FREM;

    if (binop != IR_NOP) {
        uint8_t fpf = 0;
        for (;;) {
            if (p_match_kw(p, "contract")) { fpf |= 1u; continue; }
            if (p_match_kw(p, "fast")) { fpf |= 3u; continue; }
            if (p_match_kw(p, "nsw") || p_match_kw(p, "nuw") || p_match_kw(p, "exact") ||
                p_match_kw(p, "disjoint") || p_match_kw(p, "nnan") || p_match_kw(p, "ninf") ||
                p_match_kw(p, "nsz") || p_match_kw(p, "arcp") || p_match_kw(p, "afn") ||
                p_match_kw(p, "reassoc")) continue;
            break;
        }
        p_skip_attrs(p); /* any remaining flags */
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        if (ty->kind == TY_VECTOR) {
            mark_fn_unsupported(p->cur_fn, line, "vector type in '%s' is not supported", op);
        }
        Inst *in = inst_new(p->m, binop, ty, dst, line);
        in->fp_flags = fpf;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = ty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(ty);
        }
        if (!p_parse_operand(p, ty, &in->a)) return false;
        if (!p_expect_char(p, ',')) return false;
        if (!p_parse_operand(p, ty, &in->b)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "fneg") == 0) {
        p_skip_attrs(p);
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_FNEG, ty, dst, line);
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = ty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(ty);
        }
        if (!p_parse_operand(p, ty, &in->a)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "icmp") == 0) {
        IcmpPred pred;
        if (!p_parse_icmp_pred(p, &pred)) return false;
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_ICMP, p->m->ty_i1, dst, line);
        in->icmp_pred = pred;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = p->m->ty_i1;
            p->cur_fn->vregs[dst].is_fp = false;
        }
        if (!p_parse_operand(p, ty, &in->a)) return false;
        if (!p_expect_char(p, ',')) return false;
        if (!p_parse_operand(p, ty, &in->b)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "fcmp") == 0) {
        p_skip_attrs(p); /* fast-math flags */
        FcmpPred pred;
        if (!p_parse_fcmp_pred(p, &pred)) return false;
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_FCMP, p->m->ty_i1, dst, line);
        in->fcmp_pred = pred;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = p->m->ty_i1;
            p->cur_fn->vregs[dst].is_fp = false;
        }
        if (!p_parse_operand(p, ty, &in->a)) return false;
        if (!p_expect_char(p, ',')) return false;
        if (!p_parse_operand(p, ty, &in->b)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "select") == 0) {
        p_skip_attrs(p);
        IrType *cty = p_parse_type(p);
        if (!cty) return false;
        Operand cond;
        if (!p_parse_operand(p, cty, &cond)) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *vty = p_parse_type(p);
        if (!vty) return false;
        Operand tv;
        if (!p_parse_operand(p, vty, &tv)) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *vty2 = p_parse_type(p);
        if (!vty2) return false;
        Operand fv;
        if (!p_parse_operand(p, vty2, &fv)) return false;
        Inst *in = inst_new(p->m, IR_SELECT, vty, dst, line);
        in->a = cond;
        in->b = tv;
        in->c = fv;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = vty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(vty);
        }
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "alloca") == 0) {
        p_match_kw(p, "inalloca");
        IrType *aty = p_parse_type(p);
        if (!aty) return false;
        Inst *in = inst_new(p->m, IR_ALLOCA, p->m->ty_ptr, dst, line);
        in->alloca_ty = aty;
        in->alloca_count = 1;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = p->m->ty_ptr;
            p->cur_fn->vregs[dst].is_fp = false;
        }
        /* Optional `, <intty> <count>` before `, align N` */
        p_skip_hspace(p);
        if (p_peek(p) == ',') {
            size_t sv_pos = p->pos;
            int sv_line = p->line;
            p_get(p);
            p_skip_hspace(p);
            if (!p_peek_kw(p, "align") && p_peek(p) != '!') {
                IrType *cnt_ty = p_parse_type(p);
                Operand cnt;
                if (cnt_ty && p_parse_operand(p, cnt_ty, &cnt) && cnt.kind == OP_IMM_I && cnt.imm_i > 0) {
                    in->alloca_count = (uint32_t)cnt.imm_i;
                } else {
                    mark_fn_unsupported(p->cur_fn, line, "dynamic alloca count is not supported");
                }
            } else {
                p->pos = sv_pos;
                p->line = sv_line;
            }
        }
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "load") == 0) {
        p_match_kw(p, "volatile");
        if (p_match_kw(p, "atomic")) {
            mark_fn_unsupported(p->cur_fn, line, "atomic load is not supported");
        }
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *pty = p_parse_type(p);
        if (!pty) return false;
        Inst *in = inst_new(p->m, IR_LOAD, ty, dst, line);
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = ty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(ty);
        }
        if (!p_parse_operand(p, pty, &in->a)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "store") == 0) {
        p_match_kw(p, "volatile");
        if (p_match_kw(p, "atomic")) {
            mark_fn_unsupported(p->cur_fn, line, "atomic store is not supported");
        }
        IrType *vty = p_parse_type(p);
        if (!vty) return false;
        Inst *in = inst_new(p->m, IR_STORE, vty, -1, line);
        if (!p_parse_operand(p, vty, &in->a)) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *pty = p_parse_type(p);
        if (!pty) return false;
        if (!p_parse_operand(p, pty, &in->b)) return false;
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "getelementptr") == 0) {
        while (p_match_kw(p, "inbounds") || p_match_kw(p, "nuw") || p_match_kw(p, "nusw")) {}
        IrType *base_ty = p_parse_type(p);
        if (!base_ty) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *pty = p_parse_type(p);
        if (!pty) return false;
        Inst *in = inst_new(p->m, IR_GEP, p->m->ty_ptr, dst, line);
        in->gep_base_ty = base_ty;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = p->m->ty_ptr;
            p->cur_fn->vregs[dst].is_fp = false;
        }
        if (!p_parse_operand(p, pty, &in->a)) return false;

        Operand *idxs = NULL;
        uint32_t nidx = 0, cap = 0;
        for (;;) {
            p_skip_hspace(p);
            if (p_peek(p) != ',') break;
            size_t sv_pos = p->pos;
            int sv_line = p->line;
            p_get(p);
            p_skip_hspace(p);
            if (p_peek(p) == '!') {
                p->pos = sv_pos;
                p->line = sv_line;
                break;
            }
            p_match_kw(p, "inrange");
            IrType *ity = p_parse_type(p);
            if (!ity) { free(idxs); return false; }
            Operand iop;
            if (!p_parse_operand(p, ity, &iop)) { free(idxs); return false; }
            if (nidx == cap) { cap = cap ? cap * 2 : 4; idxs = (Operand *)realloc(idxs, cap * sizeof(Operand)); }
            idxs[nidx++] = iop;
        }
        if (nidx > 0) {
            in->gep_indices = (Operand *)arena_alloc(&p->m->arena, nidx * sizeof(Operand), _Alignof(Operand));
            memcpy(in->gep_indices, idxs, nidx * sizeof(Operand));
            in->gep_nindices = nidx;
        }
        free(idxs);
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    /* Cast operations: `<op> <src_ty> <val> to <dst_ty>` */
    Opcode castop = IR_NOP;
    if (strcmp(op, "trunc") == 0) castop = IR_TRUNC;
    else if (strcmp(op, "zext") == 0) castop = IR_ZEXT;
    else if (strcmp(op, "sext") == 0) castop = IR_SEXT;
    else if (strcmp(op, "fptrunc") == 0) castop = IR_FPTRUNC;
    else if (strcmp(op, "fpext") == 0) castop = IR_FPEXT;
    else if (strcmp(op, "fptosi") == 0) castop = IR_FPTOSI;
    else if (strcmp(op, "fptoui") == 0) castop = IR_FPTOUI;
    else if (strcmp(op, "sitofp") == 0) castop = IR_SITOFP;
    else if (strcmp(op, "uitofp") == 0) castop = IR_UITOFP;
    else if (strcmp(op, "bitcast") == 0) castop = IR_BITCAST;
    else if (strcmp(op, "ptrtoint") == 0) castop = IR_PTRTOINT;
    else if (strcmp(op, "inttoptr") == 0) castop = IR_INTTOPTR;

    if (castop != IR_NOP) {
        p_match_kw(p, "nneg");
        IrType *sty = p_parse_type(p);
        if (!sty) return false;
        Operand srcv;
        if (!p_parse_operand(p, sty, &srcv)) return false;
        if (!p_match_kw(p, "to")) {
            ir_set_error(&p->m->err, line, "expected 'to' in cast '%s'", op);
            return false;
        }
        IrType *dty = p_parse_type(p);
        if (!dty) return false;
        Inst *in = inst_new(p->m, castop, dty, dst, line);
        in->a = srcv;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = dty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(dty);
        }
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "phi") == 0) {
        p_skip_attrs(p);
        IrType *ty = p_parse_type(p);
        if (!ty) return false;
        Inst *in = inst_new(p->m, IR_PHI, ty, dst, line);
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = ty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(ty);
        }
        PhiIncoming *pins = NULL;
        uint32_t np = 0, cap = 0;
        for (;;) {
            if (!p_expect_char(p, '[')) { free(pins); return false; }
            Operand val;
            if (!p_parse_operand(p, ty, &val)) { free(pins); return false; }
            if (!p_expect_char(p, ',')) { free(pins); return false; }
            const char *bname = p_read_sigil_name(p, '%');
            if (!bname) { free(pins); return false; }
            if (!p_expect_char(p, ']')) { free(pins); return false; }
            if (np == cap) { cap = cap ? cap * 2 : 4; pins = (PhiIncoming *)realloc(pins, cap * sizeof(PhiIncoming)); }
            pins[np].val = val;
            pins[np].block_id = ensure_block(p, bname);
            np++;
            /* Check if another `[` follows a comma */
            p_skip_hspace(p);
            if (p_peek(p) != ',') break;
            size_t sv_pos = p->pos;
            int sv_line = p->line;
            p_get(p);
            p_skip_ws(p);
            if (p_peek(p) != '[') {
                p->pos = sv_pos;
                p->line = sv_line;
                break;
            }
        }
        if (np > 0) {
            in->phi_in = (PhiIncoming *)arena_alloc(&p->m->arena, np * sizeof(PhiIncoming), _Alignof(PhiIncoming));
            memcpy(in->phi_in, pins, np * sizeof(PhiIncoming));
            in->phi_nin = np;
        }
        free(pins);
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "extractvalue") == 0) {
        IrType *aty = p_parse_type(p);
        if (!aty) return false;
        Operand agg;
        if (!p_parse_operand(p, aty, &agg)) return false;
        Inst *in = inst_new(p->m, IR_EXTRACTVALUE, NULL, dst, line);
        in->a = agg;
        IrType *cur_ty = aty;
        for (;;) {
            p_skip_hspace(p);
            if (p_peek(p) != ',') break;
            size_t sv_pos = p->pos;
            int sv_line = p->line;
            p_get(p);
            p_skip_hspace(p);
            if (p_peek(p) == '!') { p->pos = sv_pos; p->line = sv_line; break; }
            uint32_t idx = 0;
            while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) idx = idx * 10u + (uint32_t)(p_get(p) - '0');
            if (in->agg_nindices < 4) in->agg_indices[in->agg_nindices++] = idx;
            if (cur_ty && cur_ty->kind == TY_STRUCT && idx < cur_ty->nfields) cur_ty = cur_ty->fields[idx];
            else if (cur_ty && cur_ty->kind == TY_ARRAY) cur_ty = cur_ty->elem;
        }
        in->ty = cur_ty ? cur_ty : p->m->ty_i64;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = in->ty;
            p->cur_fn->vregs[dst].is_fp = type_is_float(in->ty);
        }
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    if (strcmp(op, "insertvalue") == 0) {
        IrType *aty = p_parse_type(p);
        if (!aty) return false;
        Operand agg;
        if (!p_parse_operand(p, aty, &agg)) return false;
        if (!p_expect_char(p, ',')) return false;
        IrType *vty = p_parse_type(p);
        if (!vty) return false;
        Operand val;
        if (!p_parse_operand(p, vty, &val)) return false;
        Inst *in = inst_new(p->m, IR_INSERTVALUE, aty, dst, line);
        in->a = agg;
        in->b = val;
        if (dst >= 0) {
            p->cur_fn->vregs[dst].ty = aty;
            p->cur_fn->vregs[dst].is_fp = false;
        }
        for (;;) {
            p_skip_hspace(p);
            if (p_peek(p) != ',') break;
            size_t sv_pos = p->pos;
            int sv_line = p->line;
            p_get(p);
            p_skip_hspace(p);
            if (p_peek(p) == '!') { p->pos = sv_pos; p->line = sv_line; break; }
            uint32_t idx = 0;
            while (!p_eof(p) && isdigit((unsigned char)p_peek(p))) idx = idx * 10u + (uint32_t)(p_get(p) - '0');
            if (in->agg_nindices < 4) in->agg_indices[in->agg_nindices++] = idx;
        }
        p_parse_trailing_meta(p, in);
        bb_append(bb, in);
        return true;
    }

    /* A vector operation can be the first use of a vector in a scalar
       function. Report the same limitation as the type validator. */
    if (strcmp(op, "insertelement") == 0 || strcmp(op, "extractelement") == 0 ||
        strcmp(op, "shufflevector") == 0) {
        mark_fn_unsupported(p->cur_fn, line, "unsupported vector/wide type (SIMD opcode '%s')", op);
    } else {
        mark_fn_unsupported(p->cur_fn, line, "unsupported LLVM IR opcode '%s'", op);
    }
    p_skip_line(p);
    return true;
}

static bool p_parse_func_header_and_body(Parser *p, bool is_define) {
    bool is_internal = false;
    bool is_fastcc = false;
    bool is_alwaysinline = false;

    for (;;) {
        p_skip_ws(p);
        if (p_match_kw(p, "internal") || p_match_kw(p, "private")) { is_internal = true; continue; }
        if (p_match_kw(p, "fastcc")) { is_fastcc = true; continue; }
        if (p_match_kw(p, "alwaysinline")) { is_alwaysinline = true; continue; }
        if (p_skip_one_attr(p)) continue;
        break;
    }

    IrType *ret_ty = p_parse_type(p);
    if (!ret_ty) return false;

    const char *fname = p_read_sigil_name(p, '@');
    if (!fname) return false;

    int32_t fidx = ensure_func_slot(p, fname);
    IrFunction *f = &p->m->funcs[fidx];
    f->ret_ty = ret_ty;
    if (is_define) {
        f->is_defined = true;
        f->is_internal = is_internal;
        f->is_fastcc = is_fastcc;
        f->is_alwaysinline = is_alwaysinline;
        if (strcmp(fname, "main") == 0) p->m->main_func_idx = fidx;
    }

    if (!p_expect_char(p, '(')) return false;

    p->cur_fn = f;
    symmap_reset(&p->vreg_map);
    symmap_reset(&p->block_map);

    IrParam *params = NULL;
    uint32_t nparams = 0, cap = 0;
    p_skip_ws(p);
    if (p_peek(p) != ')') {
        for (;;) {
            p_skip_ws(p);
            if (p->pos + 3 <= p->len && memcmp(p->src + p->pos, "...", 3) == 0) {
                p->pos += 3;
                f->is_vararg = true;
                break;
            }
            p_skip_attrs(p);
            IrType *pty = p_parse_type(p);
            if (!pty) { free(params); return false; }
            bool sret = p_argument_attrs(p);
            const char *pname = NULL;
            p_skip_ws(p);
            if (p_peek(p) == '%') {
                pname = p_read_sigil_name(p, '%');
            }
            if (nparams == cap) { cap = cap ? cap * 2 : 8; params = (IrParam *)realloc(params, cap * sizeof(IrParam)); }
            params[nparams].ty = pty;
            params[nparams].name = pname;
            params[nparams].vreg = -1;
            if (is_define) {
                char anon[32];
                if (!pname) {
                    snprintf(anon, sizeof(anon), "%u", nparams);
                    pname = arena_strdupc(&p->m->arena, anon);
                    params[nparams].name = pname;
                }
                int32_t vid = ensure_vreg(p, pname, pty);
                if (sret) f->sret_vreg = vid;
                f->vregs[vid].is_param = true;
                f->vregs[vid].param_index = (int32_t)nparams;
                params[nparams].vreg = vid;
            }
            nparams++;
            if (!p_match_char(p, ',')) break;
        }
    }
    if (!p_expect_char(p, ')')) { free(params); return false; }
    if (nparams > 0) {
        f->params = (IrParam *)arena_alloc(&p->m->arena, nparams * sizeof(IrParam), _Alignof(IrParam));
        memcpy(f->params, params, nparams * sizeof(IrParam));
        f->nparams = nparams;
    }
    free(params);

    /* Trailing function attributes before '{' or newline */
    for (;;) {
        p_skip_hspace(p);
        if (p_peek(p) == '\n' || p_peek(p) == '{' || p_eof(p)) break;
        if (p_match_kw(p, "alwaysinline")) { f->is_alwaysinline = true; continue; }
        if (p_skip_one_attr(p)) continue;
        if (p_peek(p) == '!') {
            p_get(p);
            p_read_name(p);
            p_skip_hspace(p);
            if (p_peek(p) == '!') { p_get(p); p_read_name(p); }
            continue;
        }
        if (p_match_kw(p, "personality") || p_match_kw(p, "section") || p_match_kw(p, "comdat")) {
            p_skip_line(p);
            break;
        }
        break;
    }

    if (!is_define) {
        p->cur_fn = NULL;
        return true;
    }

    if (!p_expect_char(p, '{')) return false;

    BasicBlock *cur_bb = NULL;
    for (;;) {
        p_skip_ws(p);
        if (p_eof(p)) {
            ir_set_error(&p->m->err, p->line, "unexpected EOF in function '@%s'", fname);
            return false;
        }
        if (p_peek(p) == '}') {
            p_get(p);
            break;
        }
        /* Check if this line starts with a basic block label `label_name:` */
        size_t save_pos = p->pos;
        int save_line = p->line;
        bool is_label = false;
        const char *label_name = NULL;
        if (p_peek(p) == '"') {
            label_name = p_read_name(p);
            if (p_peek(p) == ':') { p_get(p); is_label = true; }
        } else if (is_ident_char(p_peek(p))) {
            size_t ls = p->pos;
            while (!p_eof(p) && is_ident_char(p_peek(p))) p_get(p);
            if (p_peek(p) == ':') {
                label_name = arena_strdup(&p->m->arena, p->src + ls, p->pos - ls);
                p_get(p);
                is_label = true;
            }
        }
        if (is_label) {
            int32_t bid = ensure_block(p, label_name);
            cur_bb = f->blocks[bid];
            continue;
        }
        p->pos = save_pos;
        p->line = save_line;

        if (!cur_bb) {
            int32_t bid = ensure_block(p, "entry");
            cur_bb = f->blocks[bid];
        }
        if (!p_parse_instruction(p, cur_bb)) return false;
        f = p->cur_fn;
    }

    p->cur_fn = NULL;
    return true;
}

/* ============================================================================
 * Symbol Resolution Pass (resolves @sym operand references after full parse)
 * ============================================================================ */

static void resolve_operand_sym(const Parser *p, Operand *op) {
    if (op->kind != OP_GLOBAL || !op->sym.name) return;
    op->sym.global_idx = symmap_find(&p->global_map, op->sym.name);
    if (op->sym.global_idx < 0) {
        op->sym.func_idx = symmap_find(&p->func_map, op->sym.name);
    }
    if (p->m->target == TARGET_SYSV_LINUX) {
        if (op->sym.global_idx >= 0)
            op->sym.load_address = p->m->globals[op->sym.global_idx].is_external;
        else if (op->sym.func_idx >= 0)
            op->sym.load_address = !p->m->funcs[op->sym.func_idx].is_defined;
        else
            ir_set_error(&p->m->err, 0, "undeclared symbol '@%s'", op->sym.name);
    }
}

static void resolve_all_symbols(const Parser *p) {
    IrModule *m = p->m;
    for (uint32_t i = 0; i < m->nglobals; i++) {
        IrGlobal *g = &m->globals[i];
        for (uint32_t r = 0; r < g->nrelocs; r++) {
            g->relocs[r].target_global = symmap_find(&p->global_map, g->relocs[r].target_name);
            if (g->relocs[r].target_global < 0) {
                g->relocs[r].target_func = symmap_find(&p->func_map, g->relocs[r].target_name);
            }
        }
    }
    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->is_defined) continue;
        for (uint32_t bi = 0; bi < f->nblocks; bi++) {
            for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
                resolve_operand_sym(p, &in->a);
                resolve_operand_sym(p, &in->b);
                resolve_operand_sym(p, &in->c);
                resolve_operand_sym(p, &in->callee_ptr);
                for (uint32_t k = 0; k < in->gep_nindices; k++)
                    resolve_operand_sym(p, &in->gep_indices[k]);
                for (uint32_t k = 0; k < in->phi_nin; k++)
                    resolve_operand_sym(p, &in->phi_in[k].val);
                for (uint32_t k = 0; k < in->call_nargs; k++)
                    resolve_operand_sym(p, &in->call_args[k]);
            }
        }
    }
}

/* ============================================================================
 * Top-Level Module Parser Entry Point
 * ============================================================================ */

bool ir_parse_module(IrModule *m, const char *src, size_t len) {
    Parser p;
    memset(&p, 0, sizeof(p));
    p.m = m;
    p.src = src;
    p.len = len;
    p.pos = 0;
    p.line = 1;

    while (true) {
        p_skip_ws(&p);
        if (p_eof(&p)) break;
        char c = p_peek(&p);

        if (c == '!') {
            /* Metadata definition `!0 = ...` */
            p_skip_line(&p);
            continue;
        }
        if (c == '%') {
            /* Named struct type: `%struct.Counter = type { i64, i64 }` */
            const char *tname = p_read_sigil_name(&p, '%');
            if (!tname) goto fail;
            if (!p_expect_char(&p, '=')) goto fail;
            if (!p_match_kw(&p, "type")) {
                ir_set_error(&m->err, p.line, "expected 'type' after '%%%s ='", tname);
                goto fail;
            }
            IrType *nt = module_add_named_type(m, tname);
            if (p_match_kw(&p, "opaque")) {
                nt->is_opaque = true;
                nt->size = 0;
                nt->align = 1;
            } else {
                IrType *def = p_parse_type(&p);
                if (!def) goto fail;
                nt->kind = def->kind;
                nt->elem = def->elem;
                nt->array_len = def->array_len;
                nt->fields = def->fields;
                nt->field_offsets = def->field_offsets;
                nt->nfields = def->nfields;
                nt->is_packed = def->is_packed;
                nt->is_opaque = false;
                type_compute_layout(nt);
            }
            continue;
        }
        if (c == '@') {
            const char *gname = p_read_sigil_name(&p, '@');
            if (!gname) goto fail;
            if (!p_parse_global(&p, gname)) goto fail;
            continue;
        }

        if (p_match_kw(&p, "source_filename") || p_match_kw(&p, "target") ||
            p_match_kw(&p, "attributes") || p_match_kw(&p, "module") ||
            p_match_kw(&p, "comdat")) {
            p_skip_line(&p);
            continue;
        }
        if (p_match_kw(&p, "declare")) {
            if (!p_parse_func_header_and_body(&p, false)) goto fail;
            continue;
        }
        if (p_match_kw(&p, "define")) {
            if (!p_parse_func_header_and_body(&p, true)) goto fail;
            continue;
        }

        const char *unk = p_read_word(&p);
        ir_set_error(&m->err, p.line, "unexpected top-level token '%s'", unk);
        goto fail;
    }

    /* Recompute all named struct layouts in case of forward references */
    for (uint32_t i = 0; i < m->nnamed_types; i++) {
        type_compute_layout(m->named_types[i]);
    }
    resolve_all_symbols(&p);

    symmap_free(&p.func_map);
    symmap_free(&p.global_map);
    symmap_free(&p.vreg_map);
    symmap_free(&p.block_map);
    return !m->err.has_error;

fail:
    symmap_free(&p.func_map);
    symmap_free(&p.global_map);
    symmap_free(&p.vreg_map);
    symmap_free(&p.block_map);
    return false;
}
