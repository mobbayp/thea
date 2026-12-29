#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "ir.h"

#include <errno.h>
#include <stdio.h>
#include <string.h>

#if defined(__linux__) && defined(__x86_64__)
#include <dlfcn.h>
#include <sys/mman.h>
#include <unistd.h>
#endif

/* Use the on-disk ELF64 types on all three little-endian build hosts. No
 * dependency on a target SDK or on the host's <elf.h> definitions. */
typedef struct {
    uint8_t ident[16];
    uint16_t type, machine;
    uint32_t version;
    uint64_t entry, phoff, shoff;
    uint32_t flags;
    uint16_t ehsize, phentsize, phnum, shentsize, shnum, shstrndx;
} ElfHeader;

typedef struct {
    uint32_t name, type;
    uint64_t flags, addr, offset, size;
    uint32_t link, info;
    uint64_t align, entsize;
} Section;

typedef struct {
    uint32_t name;
    uint8_t info, other;
    uint16_t section;
    uint64_t value, size;
} Symbol;

typedef struct {
    uint64_t offset, info;
    int64_t addend;
} Rela;

_Static_assert(sizeof(ElfHeader) == 64 && sizeof(Section) == 64 &&
               sizeof(Symbol) == 24 && sizeof(Rela) == 24, "unexpected ELF64 layout");

enum { UNDEF, TEXT, RODATA, DATA, BSS, REL_TEXT, REL_DATA, SYMTAB, STRTAB, SHSTRTAB,
       GNU_STACK, SECTION_COUNT };
enum { SHT_PROGBITS = 1, SHT_SYMTAB = 2, SHT_STRTAB = 3, SHT_RELA = 4, SHT_NOBITS = 8 };
enum { SHF_WRITE = 1, SHF_ALLOC = 2, SHF_EXECINSTR = 4, SHF_INFO_LINK = 64 };
enum { STB_LOCAL = 0, STB_GLOBAL = 1, STT_OBJECT = 1, STT_FUNC = 2, STT_SECTION = 3 };
enum { R_X86_64_64 = 1, R_X86_64_PC32 = 2, R_X86_64_PLT32 = 4 };

typedef struct {
    Section sh[SECTION_COUNT];
    char section_names[256];
    const void *contents[SECTION_COUNT];
    Symbol *symbols;
    char *strings;
    uint32_t nsym;
    Rela *text_rels, *data_rels;
    uint32_t ntext, ndata;
} ElfImage;

static uint64_t align_up(uint64_t value, uint64_t alignment) {
    return (value + alignment - 1) & ~(alignment - 1);
}

static void section(ElfImage *e, int index, const char *name, int type, int flags,
                    uint64_t alignment, uint64_t entsize) {
    Section *s = &e->sh[index];
    s->name = (uint32_t)e->sh[SHSTRTAB].size;
    size_t len = strlen(name) + 1;
    memcpy(e->section_names + s->name, name, len);
    e->sh[SHSTRTAB].size += len;
    s->type = type;
    s->flags = flags;
    s->align = alignment;
    s->entsize = entsize;
}

static uint32_t symbol(ElfImage *e, const char *name, int bind, int type, int shndx,
                       uint64_t value, uint64_t size) {
    uint32_t index = e->nsym++;
    Symbol *s = &e->symbols[index];
    if (name) {
        s->name = (uint32_t)e->sh[STRTAB].size;
        size_t len = strlen(name) + 1;
        memcpy(e->strings + s->name, name, len);
        e->sh[STRTAB].size += len;
    }
    s->info = (uint8_t)((bind << 4) | type);
    s->section = (uint16_t)shndx;
    s->value = value;
    s->size = size;
    return index;
}

static Rela relocation(uint64_t offset, uint32_t sym, uint32_t type, int64_t addend) {
    return (Rela){offset, ((uint64_t)sym << 32) | type, addend};
}

static int global_section(const IrGlobal *g) {
    if (g->is_external) return UNDEF;
    /* Keep absolute pointers out of .rodata so a PIE needs no text relocations. */
    if (g->nrelocs) return DATA;
    if (g->is_const) return RODATA;
    if (g->is_zeroinit) return BSS;
    for (uint32_t i = 0; i < g->data_size; i++)
        if (g->data[i]) return DATA;
    return BSS;
}

/* Both publication paths use these exact symbols, addends and sections.
 * All temporary tables have module lifetime. Section zero and symbol zero
 * stay all-zero, as do padding, relocation fields and string offset zero. */
static bool build_elf(IrModule *m, const CompiledImage *img, ElfImage *e) {
    Arena *a = &m->arena;
    e->contents[SHSTRTAB] = e->section_names;
    e->sh[SHSTRTAB].size = e->sh[STRTAB].size = 1;
    section(e, TEXT, ".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 16, 0);
    section(e, RODATA, ".rodata", SHT_PROGBITS, SHF_ALLOC, 16, 0);
    section(e, DATA, ".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 8, 0);
    section(e, BSS, ".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 8, 0);
    section(e, REL_TEXT, ".rela.text", SHT_RELA, SHF_INFO_LINK, 8, sizeof(Rela));
    section(e, REL_DATA, ".rela.data", SHT_RELA, SHF_INFO_LINK, 8, sizeof(Rela));
    section(e, SYMTAB, ".symtab", SHT_SYMTAB, 0, 8, sizeof(Symbol));
    section(e, STRTAB, ".strtab", SHT_STRTAB, 0, 1, 0);
    section(e, SHSTRTAB, ".shstrtab", SHT_STRTAB, 0, 1, 0);
    section(e, GNU_STACK, ".note.GNU-stack", SHT_PROGBITS, 0, 1, 0);
    e->sh[REL_TEXT].link = e->sh[REL_DATA].link = SYMTAB;
    e->sh[REL_TEXT].info = TEXT;
    e->sh[REL_DATA].info = DATA;
    e->sh[SYMTAB].link = STRTAB;
    e->contents[TEXT] = img->text;
    e->sh[TEXT].size = img->text_len;
    e->sh[RODATA].size = img->roblob_len;

    size_t names = 1, ptr_count = 0;
    uint32_t *globals = arena_alloc(a, m->nglobals * sizeof(uint32_t), 4);
    uint32_t *funcs = arena_alloc(a, m->nfuncs * sizeof(uint32_t), 4);
    uint32_t *imports = arena_alloc(a, img->nimports * sizeof(uint32_t), 4);
    for (uint32_t i = 0; i < m->nglobals; i++) {
        IrGlobal *g = &m->globals[i];
        if (!g->reachable) continue;
        names += strlen(g->name) + 1;
        ptr_count += g->nrelocs;
        int index = global_section(g);
        if (!index) continue;
        Section *s = &e->sh[index];
        if (!g->align || (g->align & (g->align - 1))) {
            ir_set_error(&m->err, 0, "invalid alignment of '@%s'", g->name);
            return false;
        }
        if (g->align > s->align) s->align = g->align;
        uint64_t off = align_up(s->size, g->align);
        s->size = off + g->data_size;
        if (s->size > INT32_MAX) goto too_large;
        g->section_off = (uint32_t)off;
    }
    for (uint32_t i = 0; i < m->nfuncs; i++)
        if (m->funcs[i].reachable && m->funcs[i].is_defined) names += strlen(m->funcs[i].name) + 1;
    for (uint32_t i = 0; i < img->nimports; i++) names += strlen(img->imports[i].name) + 1;
    if (names > UINT32_MAX) goto too_large;

    size_t capacity = 1u + BSS + (size_t)m->nfuncs + m->nglobals + img->nimports;
    e->symbols = arena_alloc(a, capacity * sizeof(Symbol), 8);
    e->strings = arena_alloc(a, names, 1);
    e->nsym = 1;
    /* The first four symbol indexes equal their section indexes. */
    for (int i = TEXT; i <= BSS; i++) symbol(e, NULL, STB_LOCAL, STT_SECTION, i, 0, 0);
    for (int bind = STB_LOCAL; bind <= STB_GLOBAL; bind++) {
        if (bind == STB_GLOBAL) e->sh[SYMTAB].info = e->nsym;
        for (uint32_t i = 0; i < m->nglobals; i++) {
            const IrGlobal *g = &m->globals[i];
            if (!g->reachable || (g->is_internal ? STB_LOCAL : STB_GLOBAL) != bind) continue;
            globals[i] = symbol(e, g->name, bind, STT_OBJECT, global_section(g), g->section_off,
                                g->is_external ? 0 : g->data_size);
        }
        for (uint32_t i = 0; i < m->nfuncs; i++) {
            const IrFunction *f = &m->funcs[i];
            if (!f->reachable || !f->is_defined || (f->is_internal ? STB_LOCAL : STB_GLOBAL) != bind) continue;
            funcs[i] = symbol(e, f->name, bind, STT_FUNC, TEXT, f->code_start, f->code_end - f->code_start);
        }
    }
    for (uint32_t i = 0; i < img->nimports; i++)
        imports[i] = symbol(e, img->imports[i].name, STB_GLOBAL, STT_FUNC, UNDEF, 0, 0);
    for (uint32_t i = 0; i < m->nfuncs; i++)
        if (m->funcs[i].import_idx >= 0) funcs[i] = imports[m->funcs[i].import_idx];

    e->text_rels = arena_alloc(a, img->ncrelocs * sizeof(Rela), 8);
    e->data_rels = arena_alloc(a, (ptr_count + e->nsym) * sizeof(Rela), 8);
    uint32_t *cells = arena_alloc(a, e->nsym * sizeof(uint32_t), 4);
    for (uint32_t i = 0; i < img->ncrelocs; i++) {
        const CodeReloc *r = &img->crelocs[i];
        uint32_t sym = 0, type = R_X86_64_PC32;
        int64_t addend = (int64_t)r->addend + r->text_off - r->next_ip_off;
        switch (r->kind) {
            case CRELOC_FUNC: sym = funcs[r->target_idx]; break;
            case CRELOC_GLOBAL: sym = globals[r->target_idx]; break;
            case CRELOC_ROBLOB: sym = RODATA; break;
            case CRELOC_IMPORT:
                sym = imports[r->target_idx];
                type = R_X86_64_PLT32;
                break;
        }
        if (!sym || (uint64_t)r->text_off + 4 > img->text_len) {
            ir_set_error(&m->err, 0, "invalid .text relocation at offset %u", r->text_off);
            return false;
        }
        if (type == R_X86_64_PC32 && !e->symbols[sym].section) {
            /* A MOV of an imported address must work under PIE, including
             * data symbols and function pointers compared for equality. */
            if (!cells[sym]) {
                uint64_t off = align_up(e->sh[DATA].size, 8);
                if (off + 8 > INT32_MAX) goto too_large;
                cells[sym] = (uint32_t)off + 1;
                e->sh[DATA].size = off + 8;
                e->data_rels[e->ndata++] = relocation(off, sym, R_X86_64_64, 0);
            }
            addend += cells[sym] - 1;
            sym = DATA;
        }
        e->text_rels[e->ntext++] = relocation(r->text_off, sym, type, addend);
    }

    uint8_t *ro = arena_alloc(a, e->sh[RODATA].size, 8);
    uint8_t *data = arena_alloc(a, e->sh[DATA].size, 8);
    if (img->roblob_len) memcpy(ro, img->roblob, img->roblob_len);
    for (uint32_t i = 0; i < m->nglobals; i++) {
        const IrGlobal *g = &m->globals[i];
        if (!g->reachable || g->is_external) continue;
        int index = e->symbols[globals[i]].section;
        if (index == BSS) continue;
        memcpy((index == RODATA ? ro : data) + g->section_off, g->data, g->data_size);
        for (uint32_t j = 0; j < g->nrelocs; j++) {
            const GlobalReloc *r = &g->relocs[j];
            uint32_t sym = r->target_global >= 0 ? globals[r->target_global] :
                           r->target_func >= 0 ? funcs[r->target_func] : 0;
            if (!sym || (uint64_t)r->offset + 8 > g->data_size) {
                ir_set_error(&m->err, 0, "invalid pointer to '@%s' in '@%s'", r->target_name, g->name);
                return false;
            }
            e->data_rels[e->ndata++] = relocation(g->section_off + r->offset, sym, R_X86_64_64, r->addend);
        }
    }
    e->contents[RODATA] = ro;
    e->contents[DATA] = data;
    e->contents[REL_TEXT] = e->text_rels;
    e->contents[REL_DATA] = e->data_rels;
    e->contents[SYMTAB] = e->symbols;
    e->contents[STRTAB] = e->strings;
    e->sh[REL_TEXT].size = e->ntext * sizeof(Rela);
    e->sh[REL_DATA].size = e->ndata * sizeof(Rela);
    e->sh[SYMTAB].size = e->nsym * sizeof(Symbol);
    return true;

too_large:
    ir_set_error(&m->err, 0, "ELF image exceeds the small code model");
    return false;
}

bool elf_write_object(IrModule *m, CompiledImage *img, const char *out_path, uint32_t *out_file_size) {
    ElfImage e = {0};
    if (!build_elf(m, img, &e)) return false;
    ElfHeader h = {
        .ident = {0x7f, 'E', 'L', 'F', 2, 1, 1}, /* ELFCLASS64, ELFDATA2LSB, EV_CURRENT */
        .type = 1, .machine = 62, .version = 1, /* ET_REL, EM_X86_64 */
        .ehsize = sizeof(ElfHeader), .shentsize = sizeof(Section),
        .shnum = SECTION_COUNT, .shstrndx = SHSTRTAB
    };
    uint64_t end = sizeof(h);
    for (int i = 1; i < SECTION_COUNT; i++) {
        Section *s = &e.sh[i];
        s->offset = align_up(end, s->align);
        if (s->type != SHT_NOBITS) end = s->offset + s->size;
    }
    h.shoff = align_up(end, 8);
    end = h.shoff + sizeof(e.sh);
    if (end > UINT32_MAX) {
        ir_set_error(&m->err, 0, "ELF object too large");
        return false;
    }
    uint8_t *file = arena_alloc(&m->arena, (size_t)end, 8);
    memcpy(file, &h, sizeof(h));
    memcpy(file + h.shoff, e.sh, sizeof(e.sh));
    for (int i = 1; i < SECTION_COUNT; i++)
        if (e.sh[i].size && e.contents[i]) memcpy(file + e.sh[i].offset, e.contents[i], e.sh[i].size);
    FILE *fp = fopen(out_path, "wb");
    bool ok = fp && fwrite(file, 1, (size_t)end, fp) == end;
    if (fp && fclose(fp)) ok = false;
    if (!ok) ir_set_error(&m->err, 0, "cannot write '%s': %s", out_path, strerror(errno));
    if (out_file_size) *out_file_size = (uint32_t)end;
    return ok;
}

#if defined(__linux__) && defined(__x86_64__)
/* A rel32 CALL cannot generally reach the process's existing code. Put
 * one JMP [RIP+0] / address pair per import alongside .text. The jump
 * leaves all argument registers (notably AL on variadic calls) untouched. */
static bool relocate_jit(IrModule *m, ElfImage *e, uint8_t **base, uint8_t *stubs) {
    uintptr_t *address = arena_alloc(&m->arena, e->nsym * sizeof(uintptr_t), 8);
    for (uint32_t i = 1; i < e->nsym; i++) {
        const Symbol *s = &e->symbols[i];
        if (s->section) {
            address[i] = (uintptr_t)(base[s->section] + s->value);
            continue;
        }
        const char *name = e->strings + s->name;
        dlerror();
        address[i] = (uintptr_t)dlsym(RTLD_DEFAULT, name);
        const char *error = dlerror();
        if (error || !address[i]) {
            ir_set_error(&m->err, 0, "cannot resolve '%s': %s", name, error ? error : "null address");
            return false;
        }
    }
    for (uint32_t i = 0; i < e->ndata; i++) {
        const Rela *r = &e->data_rels[i];
        uintptr_t value = address[r->info >> 32] + r->addend;
        memcpy(base[DATA] + r->offset, &value, 8);
    }
    /* Keep real addresses for pointer relocations, even when the same
     * symbol is also the destination of a direct call. */
    for (uint32_t i = e->sh[SYMTAB].info; i < e->nsym; i++) {
        const Symbol *s = &e->symbols[i];
        if (s->section || (s->info & 15) != STT_FUNC) continue;
        stubs[0] = 0xff;
        stubs[1] = 0x25;
        memset(stubs + 2, 0, 4);
        memcpy(stubs + 6, &address[i], 8);
        address[i] = (uintptr_t)stubs;
        stubs += 16;
    }
    for (uint32_t i = 0; i < e->ntext; i++) {
        const Rela *r = &e->text_rels[i];
        uint8_t *place = base[TEXT] + r->offset;
        int64_t disp = (int64_t)address[r->info >> 32] + r->addend - (int64_t)(uintptr_t)place;
        if (disp < INT32_MIN || disp > INT32_MAX) {
            ir_set_error(&m->err, 0, "JIT displacement out of range at .text+%llu",
                         (unsigned long long)r->offset);
            return false;
        }
        int32_t rel32 = (int32_t)disp;
        memcpy(place, &rel32, 4);
    }
    return true;
}
#endif

bool linux_jit_execute(IrModule *m, CompiledImage *img, int argc, char **argv,
                       int *exit_code, double *load_ms, double *exec_ms) {
#if defined(__linux__) && defined(__x86_64__)
    double start = now_ms();
    ElfImage e = {0};
    if (!build_elf(m, img, &e)) return false;
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0 || m->main_func_idx < 0 || img->entry_main_off >= img->text_len) {
        ir_set_error(&m->err, 0, "invalid JIT page size or missing entry point");
        return false;
    }
    uint64_t page = (uint64_t)page_size;
    uint64_t stub_off = align_up(img->text_len, 16);
    uint64_t rx = align_up(stub_off + 16ull * img->nimports, page);
    uint64_t size = rx;
    for (int i = RODATA; i <= BSS; i++) {
        if (e.sh[i].align > page) size += e.sh[i].align;
        size += align_up(e.sh[i].size, page);
    }
    if (size > INT32_MAX) {
        ir_set_error(&m->err, 0, "JIT image exceeds the small code model");
        return false;
    }
    uint8_t *mem = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mem == MAP_FAILED) {
        ir_set_error(&m->err, 0, "mmap: %s", strerror(errno));
        return false;
    }
    bool ok = false;
    uint8_t *base[BSS + 1] = {[TEXT] = mem};
    memcpy(mem, img->text, img->text_len);
    uintptr_t next = (uintptr_t)mem + rx;
    for (int i = RODATA; i <= BSS; i++) {
        next = align_up(next, e.sh[i].align);
        base[i] = (uint8_t *)next;
        if (i != BSS && e.sh[i].size) memcpy(base[i], e.contents[i], e.sh[i].size);
        next += align_up(e.sh[i].size, page);
    }
    if (!relocate_jit(m, &e, base, mem + stub_off)) goto done;
    if (mprotect(mem, rx, PROT_READ | PROT_EXEC) ||
        (e.sh[RODATA].size && mprotect(base[RODATA], e.sh[RODATA].size, PROT_READ))) {
        ir_set_error(&m->err, 0, "mprotect: %s", strerror(errno));
        goto done;
    }
    typedef int (*Entry)(int, char **);
    Entry entry = (Entry)(uintptr_t)(mem + img->entry_main_off);
    double ready = now_ms();
    *exit_code = entry(argc, argv);
    fflush(NULL);
    *exec_ms = now_ms() - ready;
    *load_ms = ready - start;
    ok = true;
done:
    munmap(mem, size);
    return ok;
#else
    (void)img; (void)argc; (void)argv; (void)exit_code; (void)load_ms; (void)exec_ms;
    ir_set_error(&m->err, 0, "Linux --jit requires a Linux x86-64 host");
    return false;
#endif
}
