// Standalone arm64 executable writer. No object files or external signing step.
#include "ir.h"
#include <limits.h>
#include <arm_neon.h>
#include <errno.h>
#include <mach-o/fixup-chains.h>
#include <mach-o/loader.h>
#include <mach-o/nlist.h>
#include <mach/vm_prot.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

// SHA-256, CodeDirectory and load-command helpers adapted from thea-direct-a64-v2.
static const u32 K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

// FIPS 180-4 with the ARM SHA2 extension. The schedule is a rotating window
// of four vectors. Each iteration consumes four words and performs four rounds.
// Explicit target("sha2") keeps Apple Silicon builds green even on virtualized
// CI runners where `-mcpu=native` does not advertise `+sha2`.
__attribute__((target("sha2"))) static void compress(uint32x4_t state[2], const u8 *p) {
    uint32x4_t w[4], a = state[0], e = state[1];
    for (int i = 0; i < 4; i++)
        w[i] = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(p + 16 * i)));
    for (int i = 0; i < 16; i++) {
        int j = i & 3;
        uint32x4_t wk = vaddq_u32(w[j], vld1q_u32(K + i * 4)), prev = a;
        a = vsha256hq_u32(a, e, wk);
        e = vsha256h2q_u32(e, prev, wk);
        if (i < 12)
            w[j] = vsha256su1q_u32(vsha256su0q_u32(w[j], w[(i + 1) & 3]), w[(i + 2) & 3],
                                   w[(i + 3) & 3]);
    }
    state[0] = vaddq_u32(state[0], a);
    state[1] = vaddq_u32(state[1], e);
}
static void sha256(const u8 *p, size_t n, u8 *out) {
    uint32x4_t state[2] = {{0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a},
                           {0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19}};
    u64 bits = __builtin_bswap64(n * 8);
    while (n >= 64) {
        compress(state, p);
        p += 64;
        n -= 64;
    }
    u8 block[128] = {0};
    memcpy(block, p, n);
    block[n] = 0x80;
    memcpy(block + (n < 56 ? 56 : 120), &bits, 8);
    compress(state, block);
    if (n >= 56)
        compress(state, block + 64);
    for (int i = 0; i < 2; i++)
        vst1q_u8(out + 16 * i, vrev32q_u8(vreinterpretq_u8_u32(state[i])));
}

enum { SLOT = 4096, CD_HEADER = 88, CD_HASH = CD_HEADER + 24, SUPER = 20 };
static u32 slots(u32 end) {
    return (end + SLOT - 1) / SLOT;
}
static u32 signature_size(u32 end) {
    return SUPER + CD_HASH + 32 * slots(end);
}
static void sign_pages(u8 *file, u32 end, u32 executable_size) {
    // Big-endian embedded signature SuperBlob containing one v0x20400
    // CodeDirectory, CS_ADHOC | CS_LINKER_SIGNED, no special slots.
    u32 size = signature_size(end);
    u32 words[] = {
        0xfade0cc0,
        size,
        1,
        0,
        SUPER,
        0xfade0c02,
        size - SUPER,
        0x20400,
        0x20002,
        CD_HASH,
        CD_HEADER,
        0,
        slots(end),
        end,
        0x2002000c, // 32 bytes, SHA-256, platform 0, 2^12
        0,
        0,
        0,
        0,
        0,
        0, // spare2, scatter, team, spare3, codeLimit64
        0,
        0,
        0,
        executable_size,
        0,
        1 // execSegBase, execSegLimit, MAIN_BINARY
    };
    static_assert(sizeof(words) == SUPER + CD_HEADER);
    u8 *s = file + end;
    for (size_t i = 0; i < sizeof(words) / 4; i++) {
        u32 be = __builtin_bswap32(words[i]);
        memcpy(s + 4 * i, &be, 4);
    }
    memcpy(s + sizeof(words), "thea-direct-ir-a64", sizeof("thea-direct-ir-a64"));
    for (u32 i = 0; i < slots(end); i++) {
        u32 off = i * SLOT, left = end - off;
        sha256(file + off, left < SLOT ? left : SLOT, s + SUPER + CD_HASH + i * 32);
    }
}

static const u64 base = 0x100000000ULL;
typedef struct {
    struct mach_header_64 *hdr;
    u8 *next;
} Commands;
static void *command(Commands *c, u32 kind, u32 len) {
    len = align_to(len, 8);
    if (sizeof(*c->hdr) + c->hdr->sizeofcmds + len > TEXT_OFF)
        fail(0, "Mach-O load commands too large");
    struct load_command *lc = (void *)c->next;
    lc->cmd = kind;
    lc->cmdsize = len;
    c->hdr->ncmds++;
    c->hdr->sizeofcmds += len;
    c->next += len;
    return lc;
}
static struct section_64 *segment(Commands *c, const char *name, u32 off, u32 bytes, int prot,
                                  const char *section) {
    struct segment_command_64 *s =
        command(c, LC_SEGMENT_64, sizeof(*s) + (section ? sizeof(struct section_64) : 0));
    strcpy(s->segname, name);
    s->vmaddr = prot ? base + off : 0;
    s->vmsize = prot ? page_up(bytes) : base;
    s->fileoff = off;
    s->filesize = bytes;
    s->maxprot = s->initprot = prot;
    if (!section)
        return NULL;
    s->nsects = 1;
    struct section_64 *sec = (void *)(s + 1);
    strcpy(sec->sectname, section);
    strcpy(sec->segname, name);
    sec->offset = off;
    sec->addr = base + off;
    sec->align = 3;
    return sec;
}

// Never truncate an already signed inode. The kernel can retain mappings
// and cached validation results across rapid edit/build/run cycles.
static int publish(const char *path, const u8 *file, size_t n) {
    char tmp[PATH_MAX];
    if (snprintf(tmp, sizeof(tmp), "%s.XXXXXX", path) >= (int)sizeof(tmp)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    int fd = mkstemp(tmp);
    if (fd < 0)
        return -1;
    while (n) {
        ssize_t count = write(fd, file, n);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            break;
        file += count;
        n -= count;
    }
    mode_t mask = umask(0);
    umask(mask);
    int fail = n || fchmod(fd, 0755 & ~mask);
    if (close(fd) < 0)
        fail = 1;
    if (!fail && rename(tmp, path) == 0) {
        return 0;
    }
    int err = errno;
    unlink(tmp);
    errno = err;
    return -1;
}

static void library(Commands *c, const char *path) {
    u32 len = strlen(path) + 1;
    struct dylib_command *d = command(c, LC_LOAD_DYLIB, sizeof(*d) + len);
    d->dylib.name.offset = sizeof(*d);
    memcpy(d + 1, path, len);
}
static u32 put_name(u8 *buf, Symbol *s) {
    *buf = '_';
    strcpy((char *)buf + 1, s->link_name);
    return strlen(s->link_name) + 2;
}
// __DATA starts with globals, followed by the GOT. Pointer initializers
// are collected in address order. Each 16 KiB page owns a separate chain.
static u32 fixups(Module *m, u8 *file, u32 data, u32 link) {
    u8 *p = file + link;
    struct dyld_chained_fixups_header *h = (void *)p;
    h->starts_offset = 32;
    u32 starts[] = {4, 0, 0, 24, 0};
    memcpy(p + 32, starts, sizeof(starts));
    struct dyld_chained_starts_in_segment *seg = (void *)(p + 56);
    int pages = (link - data) / PAGE;
    seg->size = offsetof(struct dyld_chained_starts_in_segment, page_start) + 2 * pages;
    seg->page_size = PAGE;
    seg->pointer_format = DYLD_CHAINED_PTR_64_OFFSET;
    seg->segment_offset = data;
    seg->page_count = pages;
    uint16_t *first =
        (void *)(p + 56 + offsetof(struct dyld_chained_starts_in_segment, page_start));
    memset(first, 0xff, pages * 2);
    h->imports_offset = align_to(56 + seg->size, 8);
    h->imports_count = m->imports.n;
    h->imports_format = DYLD_CHAINED_IMPORT;
    h->symbols_offset = h->imports_offset + 4 * m->imports.n;
    u32 names = 0;
    int prev = -PAGE;
    for (int i = 0; i < m->rebases.n + m->imports.n; i++) {
        int off;
        u64 word;
        if (i < m->rebases.n) {
            Rebase r = m->rebases.v[i];
            off = r.offset;
            Symbol *s = r.target;
            word = s->fn       ? TEXT_OFF + 4 * s->fn->pc
                   : s->global ? data + s->offset
                               : (1ULL << 63) | s->import_id;
        } else {
            int idx = i - m->rebases.n;
            Symbol *s = m->imports.v[idx];
            off = s->offset;
            word = (1ULL << 63) | idx;
            u32 imp = s->ordinal | (names << 9);
            memcpy(p + h->imports_offset + 4 * idx, &imp, 4);
            names += put_name(p + h->symbols_offset + names, s);
        }
        if (off <= prev || (off & 7))
            fail(0, "invalid chained pointer offset");
        if (off / PAGE != prev / PAGE)
            first[off / PAGE] = off % PAGE;
        else {
            u64 last;
            memcpy(&last, file + data + prev, 8);
            last |= (u64)((off - prev) / 4) << 51;
            memcpy(file + data + prev, &last, 8);
        }
        memcpy(file + data + off, &word, 8);
        prev = off;
    }
    return align_to(h->symbols_offset + names, 8);
}
void write_macho(Module *m, const char *path) {
    u32 bytes = 4 * m->words, entry = 4 * m->main->fn->pc;
    u32 data = page_up(TEXT_OFF + bytes), link = data + page_up(m->data_size ? m->data_size : 1);
    u32 names = 0;
    for (int i = 0; i < m->imports.n; i++)
        names += strlen(m->imports.v[i]->link_name) + 2;
    if (names >= 1u << 23)
        fail(0, "import string pool too large");
    u32 limit = link + 2 * names + 20 * m->imports.n + PAGE;
    u8 *file = alloc_bytes(limit + align_to(signature_size(limit), 16));
    patch_addresses(m, TEXT_OFF, data);
    memcpy(file + TEXT_OFF, m->code, bytes);
    memcpy(file + data, m->data, m->data_size);
    u32 fixsize = fixups(m, file, data, link);
    u32 symoff = link + fixsize, stroff = symoff + sizeof(struct nlist_64) * (1 + m->imports.n);
    struct nlist_64 *sym = (void *)(file + symoff);
    sym[0] = (struct nlist_64){.n_un.n_strx = 1,
                               .n_type = N_SECT | N_EXT,
                               .n_sect = 1,
                               .n_value = base + TEXT_OFF + entry};
    memcpy(file + stroff + 1, "_main", 6);
    u32 strings = 7;
    for (int i = 0; i < m->imports.n; i++) {
        Symbol *s = m->imports.v[i];
        sym[i + 1] = (struct nlist_64){
            .n_un.n_strx = strings, .n_type = N_UNDF | N_EXT, .n_desc = s->ordinal << 8};
        strings += put_name(file + stroff + strings, s);
    }
    u32 sig = align_to(stroff + strings, 16), sigsize = align_to(signature_size(sig), 16),
        end = sig + sigsize;
    if (sig > limit)
        fail(0, "Mach-O layout overflow");
    struct mach_header_64 *h = (void *)file;
    *h = (struct mach_header_64){.magic = MH_MAGIC_64,
                                 .cputype = CPU_TYPE_ARM64,
                                 .cpusubtype = CPU_SUBTYPE_ARM64_ALL,
                                 .filetype = MH_EXECUTE,
                                 .flags = MH_NOUNDEFS | MH_DYLDLINK | MH_TWOLEVEL | MH_PIE};
    Commands c = {h, file + sizeof(*h)};
    segment(&c, "__PAGEZERO", 0, 0, 0, NULL);
    struct section_64 *text =
        segment(&c, "__TEXT", 0, data, VM_PROT_READ | VM_PROT_EXECUTE, "__text");
    text->addr += TEXT_OFF;
    text->offset += TEXT_OFF;
    text->size = bytes;
    text->flags = S_ATTR_PURE_INSTRUCTIONS | S_ATTR_SOME_INSTRUCTIONS;
    struct section_64 *globals =
        segment(&c, "__DATA", data, link - data, VM_PROT_READ | VM_PROT_WRITE, "__data");
    globals->size = m->data_size;
    segment(&c, "__LINKEDIT", link, end - link, VM_PROT_READ, NULL);
    struct linkedit_data_command *ch = command(&c, LC_DYLD_CHAINED_FIXUPS, sizeof(*ch));
    ch->dataoff = link;
    ch->datasize = fixsize;
    struct symtab_command *st = command(&c, LC_SYMTAB, sizeof(*st));
    st->symoff = symoff;
    st->nsyms = 1 + m->imports.n;
    st->stroff = stroff;
    st->strsize = sig - stroff;
    struct dysymtab_command *ds = command(&c, LC_DYSYMTAB, sizeof(*ds));
    ds->nextdefsym = 1;
    ds->iundefsym = 1;
    ds->nundefsym = m->imports.n;
    const char dyld[] = "/usr/lib/dyld";
    struct dylinker_command *dl = command(&c, LC_LOAD_DYLINKER, sizeof(*dl) + sizeof(dyld));
    dl->name.offset = sizeof(*dl);
    memcpy(dl + 1, dyld, sizeof(dyld));
    struct uuid_command *uuid = command(&c, LC_UUID, sizeof(*uuid));
    struct build_version_command *v = command(&c, LC_BUILD_VERSION, sizeof(*v));
    v->platform = PLATFORM_MACOS;
    v->minos = v->sdk = 13 << 16;
    struct entry_point_command *entry_cmd = command(&c, LC_MAIN, sizeof(*entry_cmd));
    entry_cmd->entryoff = TEXT_OFF + entry;
    entry_cmd->stacksize = 0x2000000ULL;
    library(&c, "/usr/lib/libSystem.B.dylib");
    if (m->need_runtime)
        library(&c, m->runtime);
    struct linkedit_data_command *cs = command(&c, LC_CODE_SIGNATURE, sizeof(*cs));
    cs->dataoff = sig;
    cs->datasize = sigsize;
    u8 digest[32];
    sha256(file, sig, digest);
    memcpy(uuid->uuid, digest, 16);
    uuid->uuid[6] = (uuid->uuid[6] & 15) | 0x50;
    uuid->uuid[8] = (uuid->uuid[8] & 63) | 0x80;
    sign_pages(file, sig, data);
    if (publish(path, file, end))
        fail(0, "cannot publish %s: %s", path, strerror(errno));
}
