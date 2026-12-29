#include "ir.h"

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================================
 * Physical Register Constants
 * ============================================================================ */

enum {
    R_RAX = 0, R_RCX = 1, R_RDX = 2, R_RBX = 3,
    R_RSP = 4, R_RBP = 5, R_RSI = 6, R_RDI = 7,
    R_R8  = 8, R_R9  = 9, R_R10 = 10, R_R11 = 11,
    R_R12 = 12, R_R13 = 13, R_R14 = 14, R_R15 = 15
};

/* Condition codes (x86-64 low nibble of 0F 8x / 0F 9x / 0F 4x) */
enum {
    CC_O  = 0x0, CC_NO = 0x1, CC_B  = 0x2, CC_AE = 0x3,
    CC_E  = 0x4, CC_NE = 0x5, CC_BE = 0x6, CC_A  = 0x7,
    CC_S  = 0x8, CC_NS = 0x9, CC_P  = 0xA, CC_NP = 0xB,
    CC_L  = 0xC, CC_GE = 0xD, CC_LE = 0xE, CC_G  = 0xF
};

/* ============================================================================
 * CompiledImage Buffer Management
 * ============================================================================ */

void compiled_image_init(CompiledImage *img) {
    memset(img, 0, sizeof(*img));
}

void compiled_image_free(CompiledImage *img) {
    free(img->text);
    free(img->roblob);
    free(img->unwind);
    free(img->pdata);
    free(img->imports);
    free(img->crelocs);
    free(img->drelocs);
    memset(img, 0, sizeof(*img));
}

static void text_reserve(CompiledImage *img, uint32_t add) {
    if (img->text_len + add <= img->text_cap) return;
    uint32_t cap = img->text_cap ? img->text_cap * 2 : 8192;
    while (cap < img->text_len + add) cap *= 2;
    img->text = (uint8_t *)realloc(img->text, cap);
    img->text_cap = cap;
}

static inline void emit8(CompiledImage *img, uint8_t b) {
    text_reserve(img, 1);
    img->text[img->text_len++] = b;
}

static inline void emit32(CompiledImage *img, uint32_t v) {
    text_reserve(img, 4);
    memcpy(img->text + img->text_len, &v, 4);
    img->text_len += 4;
}

static inline void emit64(CompiledImage *img, uint64_t v) {
    text_reserve(img, 8);
    memcpy(img->text + img->text_len, &v, 8);
    img->text_len += 8;
}

static void emit_align_text(CompiledImage *img, uint32_t align) {
    while ((img->text_len & (align - 1)) != 0) emit8(img, 0xCC); /* int3 padding between funcs */
}

static uint32_t roblob_add(CompiledImage *img, const void *data, uint32_t len, uint32_t align) {
    if (align < 1) align = 1;
    uint32_t off = (img->roblob_len + align - 1u) & ~(align - 1u);
    if (off + len > img->roblob_cap) {
        uint32_t cap = img->roblob_cap ? img->roblob_cap * 2 : 512;
        while (cap < off + len) cap *= 2;
        img->roblob = (uint8_t *)realloc(img->roblob, cap);
        img->roblob_cap = cap;
    }
    if (off > img->roblob_len) memset(img->roblob + img->roblob_len, 0, off - img->roblob_len);
    memcpy(img->roblob + off, data, len);
    img->roblob_len = off + len;
    return off;
}

static uint32_t roblob_add_cstr(CompiledImage *img, const char *s) {
    return roblob_add(img, s, (uint32_t)strlen(s) + 1u, 1);
}

static int32_t add_import(CompiledImage *img, DllKind dll, const char *name) {
    for (uint32_t i = 0; i < img->nimports; i++) {
        if (img->imports[i].dll == dll && strcmp(img->imports[i].name, name) == 0)
            return (int32_t)i;
    }
    if (img->nimports == img->imports_cap) {
        img->imports_cap = img->imports_cap ? img->imports_cap * 2 : 32;
        img->imports = (PeImport *)realloc(img->imports, img->imports_cap * sizeof(PeImport));
    }
    int32_t idx = (int32_t)img->nimports++;
    memset(&img->imports[idx], 0, sizeof(PeImport));
    img->imports[idx].dll = dll;
    img->imports[idx].name = name;
    if (dll == DLL_UCRTBASE) img->uses_ucrt = true;
    if (dll == DLL_THEA_RT) img->uses_thea_rt = true;
    return idx;
}

static void add_creloc(CompiledImage *img, uint32_t text_off, uint32_t next_ip_off,
                       int kind, int32_t target_idx, int32_t addend) {
    if (img->ncrelocs == img->crelocs_cap) {
        img->crelocs_cap = img->crelocs_cap ? img->crelocs_cap * 2 : 128;
        img->crelocs = (CodeReloc *)realloc(img->crelocs, img->crelocs_cap * sizeof(CodeReloc));
    }
    CodeReloc *r = &img->crelocs[img->ncrelocs++];
    r->text_off = text_off;
    r->next_ip_off = next_ip_off;
    r->kind = kind;
    r->target_idx = target_idx;
    r->addend = addend;
}

static uint32_t add_unwind_info(CompiledImage *img, uint8_t prolog_size,
                                const uint16_t *codes, uint8_t ncodes) {
    /* Align unwind stream to 4 bytes */
    uint32_t off = (img->unwind_len + 3u) & ~3u;
    uint32_t padded_codes = (ncodes + 1u) & ~1u;
    uint32_t need = 4u + padded_codes * 2u;
    if (off + need > img->unwind_cap) {
        uint32_t cap = img->unwind_cap ? img->unwind_cap * 2 : 512;
        while (cap < off + need) cap *= 2;
        img->unwind = (uint8_t *)realloc(img->unwind, cap);
        img->unwind_cap = cap;
    }
    memset(img->unwind + img->unwind_len, 0, (off + need) - img->unwind_len);
    uint8_t *p = img->unwind + off;
    p[0] = 1;            /* Version = 1, Flags = 0 */
    p[1] = prolog_size;
    p[2] = ncodes;
    p[3] = 0;            /* FrameRegister = 0, FrameOffset = 0 */
    if (ncodes > 0) memcpy(p + 4, codes, ncodes * 2u);
    img->unwind_len = off + need;
    return off;
}

static void add_pdata_entry(CompiledImage *img, uint32_t begin_off, uint32_t end_off, uint32_t unwind_off) {
    if (img->npdata == img->pdata_cap) {
        img->pdata_cap = img->pdata_cap ? img->pdata_cap * 2 : 32;
        img->pdata = (UnwindFuncEntry *)realloc(img->pdata, img->pdata_cap * sizeof(UnwindFuncEntry));
    }
    img->pdata[img->npdata].begin_off = begin_off;
    img->pdata[img->npdata].end_off = end_off;
    img->pdata[img->npdata].unwind_off = unwind_off;
    img->npdata++;
}

/* ============================================================================
 * Low-Level x86-64 Instruction Encoders
 * ============================================================================ */

static inline void emit_rex(CompiledImage *img, int w, int r, int x, int b, bool force) {
    uint8_t v = 0x40 | (w ? 8 : 0) | ((r & 8) ? 4 : 0) | ((x & 8) ? 2 : 0) | ((b & 8) ? 1 : 0);
    if (v != 0x40 || force) emit8(img, v);
}

static inline void emit_modrm_rr(CompiledImage *img, int reg, int rm) {
    emit8(img, (uint8_t)(0xC0 | ((reg & 7) << 3) | (rm & 7)));
}

static void emit_modrm_disp(CompiledImage *img, int reg, int base, int32_t disp) {
    int b3 = base & 7;
    int r3 = (reg & 7) << 3;
    int mod;
    if (disp == 0 && b3 != 5) mod = 0x00;
    else if (disp >= -128 && disp <= 127) mod = 0x40;
    else mod = 0x80;

    emit8(img, (uint8_t)(mod | r3 | b3));
    if (b3 == 4) emit8(img, 0x24); /* SIB for RSP/R12 */
    if (mod == 0x40) emit8(img, (uint8_t)(int8_t)disp);
    else if (mod == 0x80) emit32(img, (uint32_t)disp);
}

static void emit_modrm_sib(CompiledImage *img, int reg, int base, int index, int scale_shift, int32_t disp) {
    int b3 = base & 7;
    int i3 = index & 7;
    int r3 = (reg & 7) << 3;
    int mod;
    if (disp == 0 && b3 != 5) mod = 0x00;
    else if (disp >= -128 && disp <= 127) mod = 0x40;
    else mod = 0x80;

    emit8(img, (uint8_t)(mod | r3 | 4));
    emit8(img, (uint8_t)(((scale_shift & 3) << 6) | (i3 << 3) | b3));
    if (mod == 0x40) emit8(img, (uint8_t)(int8_t)disp);
    else if (mod == 0x80) emit32(img, (uint32_t)disp);
}

/* Basic GPR ops */
static void x_push(CompiledImage *img, int r) { emit_rex(img, 0, 0, 0, r, false); emit8(img, (uint8_t)(0x50 + (r & 7))); }
static void x_pop(CompiledImage *img, int r)  { emit_rex(img, 0, 0, 0, r, false); emit8(img, (uint8_t)(0x58 + (r & 7))); }
static void x_ret(CompiledImage *img)         { emit8(img, 0xC3); }
static void x_ud2(CompiledImage *img)         { emit8(img, 0x0F); emit8(img, 0x0B); }

static void x_mov_rr64(CompiledImage *img, int dst, int src) {
    if (dst == src) return;
    emit_rex(img, 1, src, 0, dst, false);
    emit8(img, 0x89);
    emit_modrm_rr(img, src, dst);
}

static void x_mov_rr32(CompiledImage *img, int dst, int src) {
    emit_rex(img, 0, src, 0, dst, false);
    emit8(img, 0x89);
    emit_modrm_rr(img, src, dst);
}

static void x_xor_rr32(CompiledImage *img, int dst, int src) {
    emit_rex(img, 0, src, 0, dst, false);
    emit8(img, 0x31);
    emit_modrm_rr(img, src, dst);
}

static void x_mov_ri64(CompiledImage *img, int dst, int64_t imm) {
    if (imm == 0) {
        x_xor_rr32(img, dst, dst);
    } else if (imm > 0 && imm <= 0x7FFFFFFFLL) {
        emit_rex(img, 0, 0, 0, dst, false);
        emit8(img, (uint8_t)(0xB8 + (dst & 7)));
        emit32(img, (uint32_t)imm);
    } else if (imm >= -2147483648LL && imm <= 0x7FFFFFFFLL) {
        emit_rex(img, 1, 0, 0, dst, false);
        emit8(img, 0xC7);
        emit_modrm_rr(img, 0, dst);
        emit32(img, (uint32_t)(int32_t)imm);
    } else {
        emit_rex(img, 1, 0, 0, dst, false);
        emit8(img, (uint8_t)(0xB8 + (dst & 7)));
        emit64(img, (uint64_t)imm);
    }
}

static void x_mov_ri32(CompiledImage *img, int dst, int32_t imm) {
    if (imm == 0) {
        x_xor_rr32(img, dst, dst);
    } else {
        emit_rex(img, 0, 0, 0, dst, false);
        emit8(img, (uint8_t)(0xB8 + (dst & 7)));
        emit32(img, (uint32_t)imm);
    }
}

/* Memory loads/stores */
static void x_load64(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 1, dst, 0, base, false);
    emit8(img, 0x8B);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store64(CompiledImage *img, int base, int32_t disp, int src) {
    emit_rex(img, 1, src, 0, base, false);
    emit8(img, 0x89);
    emit_modrm_disp(img, src, base, disp);
}
static void x_load32(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x8B);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store32(CompiledImage *img, int base, int32_t disp, int src) {
    emit_rex(img, 0, src, 0, base, false);
    emit8(img, 0x89);
    emit_modrm_disp(img, src, base, disp);
}
static void x_load16_zx(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0xB7);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store16(CompiledImage *img, int base, int32_t disp, int src) {
    emit8(img, 0x66);
    emit_rex(img, 0, src, 0, base, false);
    emit8(img, 0x89);
    emit_modrm_disp(img, src, base, disp);
}
static void x_load8_zx(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0xB6);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store8(CompiledImage *img, int base, int32_t disp, int src) {
    emit_rex(img, 0, src, 0, base, src >= 4);
    emit8(img, 0x88);
    emit_modrm_disp(img, src, base, disp);
}

static void x_lea_disp(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 1, dst, 0, base, false);
    emit8(img, 0x8D);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_lea_sib(CompiledImage *img, int dst, int base, int idx, int scale_shift, int32_t disp) {
    emit_rex(img, 1, dst, idx, base, false);
    emit8(img, 0x8D);
    emit_modrm_sib(img, dst, base, idx, scale_shift, disp);
}

/* RIP-relative relocations */
static void x_address_rip(CompiledImage *img, int dst, int reloc_kind, int32_t target_idx,
                          int32_t addend, bool load_address) {
    emit_rex(img, 1, dst, 0, 0, false);
    emit8(img, load_address ? 0x8B : 0x8D); /* MOV from address cell or LEA */
    emit8(img, (uint8_t)(((dst & 7) << 3) | 5));
    uint32_t off = img->text_len;
    emit32(img, 0);
    add_creloc(img, off, img->text_len, reloc_kind, target_idx, addend);
}

static void x_lea_rip(CompiledImage *img, int dst, int kind, int32_t idx, int32_t addend) {
    x_address_rip(img, dst, kind, idx, addend, false);
}

static void x_call_iat(CompiledImage *img, int32_t import_idx) {
    emit8(img, 0xFF);
    emit8(img, 0x15);
    uint32_t off = img->text_len;
    emit32(img, 0);
    add_creloc(img, off, img->text_len, CRELOC_IMPORT, import_idx, 0);
}

static void x_call_func(CompiledImage *img, int32_t func_idx) {
    emit8(img, 0xE8);
    uint32_t off = img->text_len;
    emit32(img, 0);
    add_creloc(img, off, img->text_len, CRELOC_FUNC, func_idx, 0);
}

static void x_call_reg(CompiledImage *img, int r) {
    emit_rex(img, 0, 0, 0, r, false);
    emit8(img, 0xFF);
    emit_modrm_rr(img, 2, r);
}

/* ALU r64/r32 */
static void x_alu_rr(CompiledImage *img, uint8_t op, bool is64, int dst, int src) {
    emit_rex(img, is64 ? 1 : 0, src, 0, dst, false);
    emit8(img, op);
    emit_modrm_rr(img, src, dst);
}
static void x_alu_ri(CompiledImage *img, int subop, bool is64, int dst, int32_t imm) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, dst, false);
    if (imm >= -128 && imm <= 127) {
        emit8(img, 0x83);
        emit_modrm_rr(img, subop, dst);
        emit8(img, (uint8_t)(int8_t)imm);
    } else {
        emit8(img, 0x81);
        emit_modrm_rr(img, subop, dst);
        emit32(img, (uint32_t)imm);
    }
}

static void x_add_ri64(CompiledImage *img, int dst, int32_t imm) { x_alu_ri(img, 0, true, dst, imm); }
static void x_sub_ri64(CompiledImage *img, int dst, int32_t imm) { x_alu_ri(img, 5, true, dst, imm); }
static void x_cmp_ri(CompiledImage *img, bool is64, int dst, int32_t imm) { x_alu_ri(img, 7, is64, dst, imm); }

static void x_cmp_rr8(CompiledImage *img, int a, int b) {
    emit_rex(img, 0, b, 0, a, a >= 4 || b >= 4);
    emit8(img, 0x38);
    emit_modrm_rr(img, b, a);
}
static void x_cmp_rr16(CompiledImage *img, int a, int b) {
    emit8(img, 0x66);
    emit_rex(img, 0, b, 0, a, false);
    emit8(img, 0x39);
    emit_modrm_rr(img, b, a);
}

static void x_test_rr(CompiledImage *img, bool is64, int a, int b) {
    emit_rex(img, is64 ? 1 : 0, b, 0, a, false);
    emit8(img, 0x85);
    emit_modrm_rr(img, b, a);
}

static void x_test_ri8(CompiledImage *img, int r, uint8_t imm) {
    emit_rex(img, 0, 0, 0, r, r >= 4);
    emit8(img, 0xF6);
    emit_modrm_rr(img, 0, r);
    emit8(img, imm);
}

static void x_imul_rr(CompiledImage *img, bool is64, int dst, int src) {
    emit_rex(img, is64 ? 1 : 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xAF);
    emit_modrm_rr(img, dst, src);
}
static void x_imul_rri(CompiledImage *img, bool is64, int dst, int src, int32_t imm) {
    emit_rex(img, is64 ? 1 : 0, dst, 0, src, false);
    if (imm >= -128 && imm <= 127) {
        emit8(img, 0x6B);
        emit_modrm_rr(img, dst, src);
        emit8(img, (uint8_t)(int8_t)imm);
    } else {
        emit8(img, 0x69);
        emit_modrm_rr(img, dst, src);
        emit32(img, (uint32_t)imm);
    }
}

static void x_neg(CompiledImage *img, bool is64, int r) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0xF7);
    emit_modrm_rr(img, 3, r);
}

static void x_cdq(CompiledImage *img) { emit8(img, 0x99); }
static void x_cqo(CompiledImage *img) { emit8(img, 0x48); emit8(img, 0x99); }

static void x_idiv(CompiledImage *img, bool is64, int r) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0xF7);
    emit_modrm_rr(img, 7, r);
}
static void x_div(CompiledImage *img, bool is64, int r) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0xF7);
    emit_modrm_rr(img, 6, r);
}

static void x_shift_ri(CompiledImage *img, int subop, bool is64, int r, uint8_t amt) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0xC1);
    emit_modrm_rr(img, subop, r);
    emit8(img, amt);
}
static void x_shift_cl(CompiledImage *img, int subop, bool is64, int r) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0xD3);
    emit_modrm_rr(img, subop, r);
}

static void x_movzx_r8(CompiledImage *img, int dst, int src) {
    emit_rex(img, 0, dst, 0, src, src >= 4);
    emit8(img, 0x0F); emit8(img, 0xB6);
    emit_modrm_rr(img, dst, src);
}
static void x_movzx_r16(CompiledImage *img, int dst, int src) {
    emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xB7);
    emit_modrm_rr(img, dst, src);
}
static void x_movsx_r8_64(CompiledImage *img, int dst, int src) {
    emit_rex(img, 1, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xBE);
    emit_modrm_rr(img, dst, src);
}
static void x_movsx_r16_64(CompiledImage *img, int dst, int src) {
    emit_rex(img, 1, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xBF);
    emit_modrm_rr(img, dst, src);
}
static void x_movsxd(CompiledImage *img, int dst, int src) {
    emit_rex(img, 1, dst, 0, src, false);
    emit8(img, 0x63);
    emit_modrm_rr(img, dst, src);
}

static void x_setcc(CompiledImage *img, int cc, int dst) {
    emit_rex(img, 0, 0, 0, dst, dst >= 4);
    emit8(img, 0x0F);
    emit8(img, (uint8_t)(0x90 | (cc & 0xF)));
    emit_modrm_rr(img, 0, dst);
}

static void x_cmovcc64(CompiledImage *img, int cc, int dst, int src) {
    emit_rex(img, 1, dst, 0, src, false);
    emit8(img, 0x0F);
    emit8(img, (uint8_t)(0x40 | (cc & 0xF)));
    emit_modrm_rr(img, dst, src);
}

/* Jumps with patchable rel32 (returns offset of rel32 field) */
static uint32_t x_jmp32(CompiledImage *img) {
    emit8(img, 0xE9);
    uint32_t off = img->text_len;
    emit32(img, 0);
    return off;
}
static uint32_t x_jcc32(CompiledImage *img, int cc) {
    emit8(img, 0x0F);
    emit8(img, (uint8_t)(0x80 | (cc & 0xF)));
    uint32_t off = img->text_len;
    emit32(img, 0);
    return off;
}
static void x_patch_rel32(CompiledImage *img, uint32_t rel_off, uint32_t target_off) {
    int32_t disp = (int32_t)(target_off - (rel_off + 4u));
    memcpy(img->text + rel_off, &disp, 4);
}

/* Bit ops for IEEE-754 fneg / fabs / fptoui */
static void x_btc64_imm(CompiledImage *img, int r, uint8_t bit) {
    emit_rex(img, 1, 0, 0, r, false);
    emit8(img, 0x0F); emit8(img, 0xBA);
    emit_modrm_rr(img, 7, r); emit8(img, bit);
}
static void x_btr64_imm(CompiledImage *img, int r, uint8_t bit) {
    emit_rex(img, 1, 0, 0, r, false);
    emit8(img, 0x0F); emit8(img, 0xBA);
    emit_modrm_rr(img, 6, r); emit8(img, bit);
}
static void x_bts64_imm(CompiledImage *img, int r, uint8_t bit) {
    emit_rex(img, 1, 0, 0, r, false);
    emit8(img, 0x0F); emit8(img, 0xBA);
    emit_modrm_rr(img, 5, r); emit8(img, bit);
}
static void x_btc32_imm(CompiledImage *img, int r, uint8_t bit) {
    emit_rex(img, 0, 0, 0, r, false);
    emit8(img, 0x0F); emit8(img, 0xBA);
    emit_modrm_rr(img, 7, r); emit8(img, bit);
}
static void x_btr32_imm(CompiledImage *img, int r, uint8_t bit) {
    emit_rex(img, 0, 0, 0, r, false);
    emit8(img, 0x0F); emit8(img, 0xBA);
    emit_modrm_rr(img, 6, r); emit8(img, bit);
}

/* SSE2 / SSE4.1 FP ops */
static void x_sse_rr(CompiledImage *img, uint8_t pfx, uint8_t op, int dst, int src) {
    if (pfx) emit8(img, pfx);
    emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, op);
    emit_modrm_rr(img, dst, src);
}

static void x_movsd_rr(CompiledImage *img, int dst, int src) { if (dst != src) x_sse_rr(img, 0xF2, 0x10, dst, src); }
static void x_movss_rr(CompiledImage *img, int dst, int src) { if (dst != src) x_sse_rr(img, 0xF3, 0x10, dst, src); }
static void x_xorpd_rr(CompiledImage *img, int dst, int src) { x_sse_rr(img, 0x66, 0x57, dst, src); }
static void x_ucomisd(CompiledImage *img, int a, int b)      { x_sse_rr(img, 0x66, 0x2E, a, b); }
static void x_ucomiss(CompiledImage *img, int a, int b)      { x_sse_rr(img, 0x00, 0x2E, a, b); }

static void x_load_sd(CompiledImage *img, int dst, int base, int32_t disp) {
    emit8(img, 0xF2); emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x10);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store_sd(CompiledImage *img, int base, int32_t disp, int src) {
    emit8(img, 0xF2); emit_rex(img, 0, src, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x11);
    emit_modrm_disp(img, src, base, disp);
}
static void x_load_ss(CompiledImage *img, int dst, int base, int32_t disp) {
    emit8(img, 0xF3); emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x10);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store_ss(CompiledImage *img, int base, int32_t disp, int src) {
    emit8(img, 0xF3); emit_rex(img, 0, src, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x11);
    emit_modrm_disp(img, src, base, disp);
}
static void x_load_aps(CompiledImage *img, int dst, int base, int32_t disp) {
    emit_rex(img, 0, dst, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x28);
    emit_modrm_disp(img, dst, base, disp);
}
static void x_store_aps(CompiledImage *img, int base, int32_t disp, int src) {
    emit_rex(img, 0, src, 0, base, false);
    emit8(img, 0x0F); emit8(img, 0x29);
    emit_modrm_disp(img, src, base, disp);
}

static void x_movq_gx(CompiledImage *img, int gpr, int xmm) {
    emit8(img, 0x66); emit_rex(img, 1, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x7E);
    emit_modrm_rr(img, xmm, gpr);
}
static void x_movq_xg(CompiledImage *img, int xmm, int gpr) {
    emit8(img, 0x66); emit_rex(img, 1, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x6E);
    emit_modrm_rr(img, xmm, gpr);
}
static void x_movd_gx(CompiledImage *img, int gpr, int xmm) {
    emit8(img, 0x66); emit_rex(img, 0, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x7E);
    emit_modrm_rr(img, xmm, gpr);
}
static void x_movd_xg(CompiledImage *img, int xmm, int gpr) {
    emit8(img, 0x66); emit_rex(img, 0, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x6E);
    emit_modrm_rr(img, xmm, gpr);
}

static void x_cvtsi2sd(CompiledImage *img, int xmm, int gpr, bool is64) {
    emit8(img, 0xF2); emit_rex(img, is64 ? 1 : 0, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x2A);
    emit_modrm_rr(img, xmm, gpr);
}
static void x_cvtsi2ss(CompiledImage *img, int xmm, int gpr, bool is64) {
    emit8(img, 0xF3); emit_rex(img, is64 ? 1 : 0, xmm, 0, gpr, false);
    emit8(img, 0x0F); emit8(img, 0x2A);
    emit_modrm_rr(img, xmm, gpr);
}
static void x_cvttsd2si(CompiledImage *img, int gpr, int xmm, bool is64) {
    emit8(img, 0xF2); emit_rex(img, is64 ? 1 : 0, gpr, 0, xmm, false);
    emit8(img, 0x0F); emit8(img, 0x2C);
    emit_modrm_rr(img, gpr, xmm);
}
static void x_cvttss2si(CompiledImage *img, int gpr, int xmm, bool is64) {
    emit8(img, 0xF3); emit_rex(img, is64 ? 1 : 0, gpr, 0, xmm, false);
    emit8(img, 0x0F); emit8(img, 0x2C);
    emit_modrm_rr(img, gpr, xmm);
}
static void x_sqrtsd(CompiledImage *img, int dst, int src) {
    emit8(img, 0xF2); emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0x51);
    emit_modrm_rr(img, dst, src);
}
static void x_sqrtss(CompiledImage *img, int dst, int src) {
    emit8(img, 0xF3); emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0x51);
    emit_modrm_rr(img, dst, src);
}
static void x_roundsd(CompiledImage *img, int dst, int src, uint8_t mode) {
    emit8(img, 0x66); emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0x3A); emit8(img, 0x0B);
    emit_modrm_rr(img, dst, src); emit8(img, mode);
}
static void x_roundss(CompiledImage *img, int dst, int src, uint8_t mode) {
    emit8(img, 0x66); emit_rex(img, 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0x3A); emit8(img, 0x0A);
    emit_modrm_rr(img, dst, src); emit8(img, mode);
}

/* AVX2 256-bit VEX encoders (used by general SSA FP64 loop vectorizer) */
static void emit_vex3(CompiledImage *img, int r, int x, int b, int mmmmm,
                      int w, int vvvv, int l, int pp) {
    uint8_t b1 = (uint8_t)((((r & 8) ? 0 : 1) << 7) |
                           (((x & 8) ? 0 : 1) << 6) |
                           (((b & 8) ? 0 : 1) << 5) |
                           (mmmmm & 0x1F));
    uint8_t b2 = (uint8_t)(((w & 1) << 7) |
                           (((~vvvv) & 0xF) << 3) |
                           ((l & 1) << 2) |
                           (pp & 3));
    emit8(img, 0xC4);
    emit8(img, b1);
    emit8(img, b2);
}

static void x_vzeroupper(CompiledImage *img) {
    emit8(img, 0xC5); emit8(img, 0xF8); emit8(img, 0x77);
}

static void x_vbroadcastsd_yx(CompiledImage *img, int dst_ymm, int src_xmm) {
    emit_vex3(img, dst_ymm, 0, src_xmm, 2 /*0F38*/, 0, 0, 1 /*256*/, 1 /*66*/);
    emit8(img, 0x19);
    emit_modrm_rr(img, dst_ymm, src_xmm);
}

static void x_vmovupd_load_sib(CompiledImage *img, int dst_ymm, int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 1 /*0F*/, 0, 0, 1 /*256*/, 1 /*66*/);
    emit8(img, 0x10);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

static void x_vmovupd_store_sib(CompiledImage *img, int base, int idx, int scale_shift, int32_t disp, int src_ymm) {
    emit_vex3(img, src_ymm, idx, base, 1 /*0F*/, 0, 0, 1 /*256*/, 1 /*66*/);
    emit8(img, 0x11);
    emit_modrm_sib(img, src_ymm, base, idx, scale_shift, disp);
}

static void x_vpd_rrr(CompiledImage *img, uint8_t op, int dst_ymm, int src1_ymm, int src2_ymm) {
    emit_vex3(img, dst_ymm, 0, src2_ymm, 1 /*0F*/, 0, src1_ymm, 1 /*256*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_rr(img, dst_ymm, src2_ymm);
}

static void x_vpd_rrm_sib(CompiledImage *img, uint8_t op, int dst_ymm, int src1_ymm,
                          int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 1 /*0F*/, 0, src1_ymm, 1 /*256*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

/* AVX2 256-bit FP32 (8-wide) & General FMA3 / VSQRT VEX encoders */
static void x_vbroadcastss_yx(CompiledImage *img, int dst_ymm, int src_xmm) {
    emit_vex3(img, dst_ymm, 0, src_xmm, 2 /*0F38*/, 0, 0, 1 /*256*/, 1 /*66*/);
    emit8(img, 0x18);
    emit_modrm_rr(img, dst_ymm, src_xmm);
}

static void x_vmovups_load_sib(CompiledImage *img, int dst_ymm, int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 1 /*0F*/, 0, 0, 1 /*256*/, 0 /*none*/);
    emit8(img, 0x10);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

static void x_vmovups_store_sib(CompiledImage *img, int base, int idx, int scale_shift, int32_t disp, int src_ymm) {
    emit_vex3(img, src_ymm, idx, base, 1 /*0F*/, 0, 0, 1 /*256*/, 0 /*none*/);
    emit8(img, 0x11);
    emit_modrm_sib(img, src_ymm, base, idx, scale_shift, disp);
}

static void x_vps_rrr(CompiledImage *img, uint8_t op, int dst_ymm, int src1_ymm, int src2_ymm) {
    emit_vex3(img, dst_ymm, 0, src2_ymm, 1 /*0F*/, 0, src1_ymm, 1 /*256*/, 0 /*none*/);
    emit8(img, op);
    emit_modrm_rr(img, dst_ymm, src2_ymm);
}

static void x_vps_rrm_sib(CompiledImage *img, uint8_t op, int dst_ymm, int src1_ymm,
                          int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 1 /*0F*/, 0, src1_ymm, 1 /*256*/, 0 /*none*/);
    emit8(img, op);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

static void x_vmovapd_yy(CompiledImage *img, int dst_ymm, int src_ymm) {
    if (dst_ymm == src_ymm) return;
    emit_vex3(img, dst_ymm, 0, src_ymm, 1 /*0F*/, 0, 0, 1 /*256*/, 1 /*66*/);
    emit8(img, 0x28);
    emit_modrm_rr(img, dst_ymm, src_ymm);
}

static void x_vsqrtsd(CompiledImage *img, int dst_xmm, int src_xmm) {
    /* VEX.LIG.F2.0F.WIG 51 /r: vsqrtsd dst, src, src (zero false dependency on dst!) */
    emit_vex3(img, dst_xmm, 0, src_xmm, 1 /*0F*/, 0, src_xmm, 0 /*128*/, 3 /*F2*/);
    emit8(img, 0x51);
    emit_modrm_rr(img, dst_xmm, src_xmm);
}

static void x_vsqrtss(CompiledImage *img, int dst_xmm, int src_xmm) {
    /* VEX.LIG.F3.0F.WIG 51 /r: vsqrtss dst, src, src */
    emit_vex3(img, dst_xmm, 0, src_xmm, 1 /*0F*/, 0, src_xmm, 0 /*128*/, 2 /*F3*/);
    emit8(img, 0x51);
    emit_modrm_rr(img, dst_xmm, src_xmm);
}

static void x_vsqrt_vec_rr(CompiledImage *img, bool is_f32, int dst_ymm, int src_ymm) {
    emit_vex3(img, dst_ymm, 0, src_ymm, 1 /*0F*/, 0, 0, 1 /*256*/, is_f32 ? 0 : 1);
    emit8(img, 0x51);
    emit_modrm_rr(img, dst_ymm, src_ymm);
}

static void x_vsqrt_vec_rm_sib(CompiledImage *img, bool is_f32, int dst_ymm,
                               int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 1 /*0F*/, 0, 0, 1 /*256*/, is_f32 ? 0 : 1);
    emit8(img, 0x51);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

/* FMA3 231 scalar: op = 0xB9(fmadd), 0xBB(fmsub), 0xBD(fnmadd), 0xBF(fnmsub) */
static void x_vfma_sd_ss_rrr(CompiledImage *img, uint8_t op, bool is_f32, int dst, int src1, int src2) {
    emit_vex3(img, dst, 0, src2, 2 /*0F38*/, is_f32 ? 0 : 1, src1, 0 /*128*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_rr(img, dst, src2);
}

static void x_vfma_sd_ss_rrm_disp(CompiledImage *img, uint8_t op, bool is_f32, int dst, int src1,
                                  int base, int32_t disp) {
    emit_vex3(img, dst, 0, base, 2 /*0F38*/, is_f32 ? 0 : 1, src1, 0 /*128*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_disp(img, dst, base, disp);
}

static void x_vfma_sd_ss_rrm_roblob(CompiledImage *img, uint8_t op, bool is_f32, int dst, int src1,
                                    uint32_t roblob_off) {
    emit_vex3(img, dst, 0, 0, 2 /*0F38*/, is_f32 ? 0 : 1, src1, 0 /*128*/, 1 /*66*/);
    emit8(img, op);
    emit8(img, (uint8_t)(((dst & 7) << 3) | 5)); /* [RIP + rel32] */
    uint32_t roff = img->text_len;
    emit32(img, 0);
    add_creloc(img, roff, img->text_len, CRELOC_ROBLOB, 0, (int32_t)roblob_off);
}

/* FMA3 231 256-bit vector: op = 0xB8(fmadd), 0xBA(fmsub), 0xBC(fnmadd), 0xBE(fnmsub) */
static void x_vfma_vec_rrr(CompiledImage *img, uint8_t op, bool is_f32, int dst_ymm, int src1_ymm, int src2_ymm) {
    emit_vex3(img, dst_ymm, 0, src2_ymm, 2 /*0F38*/, is_f32 ? 0 : 1, src1_ymm, 1 /*256*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_rr(img, dst_ymm, src2_ymm);
}

static void x_vfma_vec_rrm_sib(CompiledImage *img, uint8_t op, bool is_f32, int dst_ymm, int src1_ymm,
                               int base, int idx, int scale_shift, int32_t disp) {
    emit_vex3(img, dst_ymm, idx, base, 2 /*0F38*/, is_f32 ? 0 : 1, src1_ymm, 1 /*256*/, 1 /*66*/);
    emit8(img, op);
    emit_modrm_sib(img, dst_ymm, base, idx, scale_shift, disp);
}

/* Hardware integer byte-swap, double-shift, and bit-count instructions */
static void x_bswap(CompiledImage *img, bool is64, int r) {
    emit_rex(img, is64 ? 1 : 0, 0, 0, r, false);
    emit8(img, 0x0F);
    emit8(img, (uint8_t)(0xC8 | (r & 7)));
}

static void x_rol16_8(CompiledImage *img, int r) {
    emit8(img, 0x66);
    emit_rex(img, 0, 0, 0, r, false);
    emit8(img, 0xC1);
    emit_modrm_rr(img, 0, r);
    emit8(img, 8);
}

static void x_lzcnt(CompiledImage *img, bool is64, int dst, int src) {
    emit8(img, 0xF3);
    emit_rex(img, is64 ? 1 : 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xBD);
    emit_modrm_rr(img, dst, src);
}

static void x_tzcnt(CompiledImage *img, bool is64, int dst, int src) {
    emit8(img, 0xF3);
    emit_rex(img, is64 ? 1 : 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xBC);
    emit_modrm_rr(img, dst, src);
}

static void x_popcnt(CompiledImage *img, bool is64, int dst, int src) {
    emit8(img, 0xF3);
    emit_rex(img, is64 ? 1 : 0, dst, 0, src, false);
    emit8(img, 0x0F); emit8(img, 0xB8);
    emit_modrm_rr(img, dst, src);
}

static void x_shrd_cl(CompiledImage *img, bool is64, int dst, int src) {
    emit_rex(img, is64 ? 1 : 0, src, 0, dst, false);
    emit8(img, 0x0F); emit8(img, 0xAD);
    emit_modrm_rr(img, src, dst);
}

static void x_shld_cl(CompiledImage *img, bool is64, int dst, int src) {
    emit_rex(img, is64 ? 1 : 0, src, 0, dst, false);
    emit8(img, 0x0F); emit8(img, 0xA5);
    emit_modrm_rr(img, src, dst);
}

/* ============================================================================
 * External Symbol Classification & Embedded Win64 Runtime Stubs
 * ============================================================================ */

typedef enum ExtKind {
    EXT_NONE = 0,
    EXT_DEFINED,
    EXT_INTRINSIC,
    EXT_STUB_SET_ARGS,
    EXT_STUB_EXIT,
    EXT_STUB_ABORT_CSTR,
    EXT_STUB_C_STR,
    EXT_STUB_ALLOC,
    EXT_STUB_ALLOC_OBJ,
    EXT_STUB_ARRAY_ZERO,
    EXT_STUB_PRINT_I64,
    EXT_STUB_PRINT_U64,
    EXT_STUB_PRINT_F64,
    EXT_STUB_PRINT_F32,
    EXT_STUB_PRINT_BOOL,
    EXT_STUB_PRINT_STR,
    EXT_STUB_PRINT_UNIT,
    EXT_IMPORT
} ExtKind;

typedef struct ExtBinding {
    ExtKind kind;
    int32_t import_idx; /* for EXT_IMPORT */
    uint32_t stub_off;  /* for EXT_STUB_* */
} ExtBinding;

static bool is_known_ucrt_symbol(const char *name) {
#ifdef _WIN32
    HMODULE h = GetModuleHandleA("ucrtbase.dll");
    if (!h) h = LoadLibraryA("ucrtbase.dll");
    if (h && GetProcAddress(h, name) != NULL) return true;
    return false;
#else
    static const char *const tbl[] = {
        "puts", "strlen", "hypot", "malloc", "free", "calloc", "realloc",
        "memcpy", "memmove", "memset", "memcmp", "memchr", "strcmp", "strncmp",
        "fwrite", "fputc", "fflush", "exit", "abort",
        "sqrt", "fabs", "floor", "floorf", "ceil", "ceilf", "trunc", "truncf",
        "round", "roundf", "copysign", "fma", "fmaf",
        "fmod", "fmodf",
        "sin", "cos", "tan", "exp", "log", "pow",
        "__acrt_iob_func", "__stdio_common_vfprintf", "__stdio_common_vsprintf",
        NULL
    };
    for (int i = 0; tbl[i]; i++) if (strcmp(name, tbl[i]) == 0) return true;
    return false;
#endif
}

static bool is_known_kernel32_symbol(const char *name) {
#ifdef _WIN32
    HMODULE h = GetModuleHandleA("kernel32.dll");
    if (h && GetProcAddress(h, name) != NULL) return true;
    return false;
#else
    static const char *const tbl[] = {
        "ExitProcess", "GetStdHandle", "WriteFile", "GetProcessHeap",
        "HeapAlloc", "HeapFree", "VirtualAlloc", "VirtualFree",
        "QueryPerformanceCounter", "QueryPerformanceFrequency", "Sleep",
        NULL
    };
    for (int i = 0; tbl[i]; i++) if (strcmp(name, tbl[i]) == 0) return true;
    return false;
#endif
}

static bool is_supported_llvm_intrinsic(const char *name) {
    return strcmp(name, "llvm.assume") == 0 ||
           strcmp(name, "llvm.sqrt.f64") == 0 || strcmp(name, "llvm.sqrt.f32") == 0 ||
           strcmp(name, "llvm.fabs.f64") == 0 || strcmp(name, "llvm.fabs.f32") == 0 ||
           strcmp(name, "llvm.floor.f64") == 0 || strcmp(name, "llvm.floor.f32") == 0 ||
           strcmp(name, "llvm.ceil.f64") == 0 || strcmp(name, "llvm.ceil.f32") == 0 ||
           strcmp(name, "llvm.trunc.f64") == 0 || strcmp(name, "llvm.trunc.f32") == 0 ||
           strcmp(name, "llvm.round.f64") == 0 || strcmp(name, "llvm.round.f32") == 0 ||
           strcmp(name, "llvm.copysign.f64") == 0 || strcmp(name, "llvm.copysign.f32") == 0 ||
           strcmp(name, "llvm.fma.f64") == 0 || strcmp(name, "llvm.fma.f32") == 0 ||
           strcmp(name, "llvm.fmuladd.f64") == 0 || strcmp(name, "llvm.fmuladd.f32") == 0 ||
           strcmp(name, "llvm.bswap.i16") == 0 || strcmp(name, "llvm.bswap.i32") == 0 ||
           strcmp(name, "llvm.bswap.i64") == 0 ||
           strcmp(name, "llvm.fshr.i32") == 0 || strcmp(name, "llvm.fshr.i64") == 0 ||
           strcmp(name, "llvm.fshl.i32") == 0 || strcmp(name, "llvm.fshl.i64") == 0 ||
           strcmp(name, "llvm.ctlz.i32") == 0 || strcmp(name, "llvm.ctlz.i64") == 0 ||
           strcmp(name, "llvm.cttz.i32") == 0 || strcmp(name, "llvm.cttz.i64") == 0 ||
           strcmp(name, "llvm.ctpop.i32") == 0 || strcmp(name, "llvm.ctpop.i64") == 0 ||
           strcmp(name, "llvm.memset.p0.i64") == 0 || strcmp(name, "llvm.memcpy.p0.p0.i64") == 0 ||
           strcmp(name, "llvm.sadd.with.overflow.i64") == 0 || strcmp(name, "llvm.ssub.with.overflow.i64") == 0 ||
           strcmp(name, "llvm.smul.with.overflow.i64") == 0 || strcmp(name, "llvm.uadd.with.overflow.i64") == 0 ||
           strcmp(name, "llvm.usub.with.overflow.i64") == 0 || strcmp(name, "llvm.umul.with.overflow.i64") == 0 ||
           strcmp(name, "llvm.sadd.with.overflow.i32") == 0 || strcmp(name, "llvm.ssub.with.overflow.i32") == 0 ||
           strcmp(name, "llvm.smul.with.overflow.i32") == 0 || strcmp(name, "llvm.uadd.with.overflow.i32") == 0 ||
           strcmp(name, "llvm.usub.with.overflow.i32") == 0 || strcmp(name, "llvm.umul.with.overflow.i32") == 0;
}

static bool classify_externals(IrModule *m, CompiledImage *img, ExtBinding *binds) {
    bool win = m->target == TARGET_WIN64;
    DllKind libc = win ? DLL_UCRTBASE : IMPORT_ELF;
    if (win) add_import(img, DLL_KERNEL32, "ExitProcess");

    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        binds[fi].kind = EXT_NONE;
        binds[fi].import_idx = -1;
        if (!f->reachable) continue;
        if (f->is_defined) {
            binds[fi].kind = EXT_DEFINED;
            continue;
        }
        const char *n = f->name;
        if (strncmp(n, "llvm.", 5) == 0) {
            if (!is_supported_llvm_intrinsic(n)) {
                ir_set_error(&m->err, 0, "unsupported LLVM intrinsic '@%s'", n);
                return false;
            }
            if (!m->allow_lzcnt && (strcmp(n, "llvm.ctlz.i32") == 0 || strcmp(n, "llvm.ctlz.i64") == 0)) {
                ir_set_error(&m->err, 0, "host CPU lacks LZCNT for '@%s'", n);
                return false;
            }
            if (!m->allow_bmi1 && (strcmp(n, "llvm.cttz.i32") == 0 || strcmp(n, "llvm.cttz.i64") == 0)) {
                ir_set_error(&m->err, 0, "host CPU lacks BMI1 for '@%s'", n);
                return false;
            }
            if (!m->allow_popcnt && (strcmp(n, "llvm.ctpop.i32") == 0 || strcmp(n, "llvm.ctpop.i64") == 0)) {
                ir_set_error(&m->err, 0, "host CPU lacks POPCNT for '@%s'", n);
                return false;
            }
            binds[fi].kind = EXT_INTRINSIC;
            if (strcmp(n, "llvm.round.f64") == 0) { binds[fi].import_idx = add_import(img, libc, "round"); }
            else if (strcmp(n, "llvm.round.f32") == 0) { binds[fi].import_idx = add_import(img, libc, "roundf"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.floor.f64") == 0) { binds[fi].import_idx = add_import(img, libc, "floor"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.floor.f32") == 0) { binds[fi].import_idx = add_import(img, libc, "floorf"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.ceil.f64") == 0) { binds[fi].import_idx = add_import(img, libc, "ceil"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.ceil.f32") == 0) { binds[fi].import_idx = add_import(img, libc, "ceilf"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.trunc.f64") == 0) { binds[fi].import_idx = add_import(img, libc, "trunc"); }
            else if (!m->allow_sse41 && strcmp(n, "llvm.trunc.f32") == 0) { binds[fi].import_idx = add_import(img, libc, "truncf"); }
            else if (!m->allow_fma3 && (strcmp(n, "llvm.fma.f64") == 0 || strcmp(n, "llvm.fmuladd.f64") == 0)) { binds[fi].import_idx = add_import(img, libc, "fma"); }
            else if (!m->allow_fma3 && (strcmp(n, "llvm.fma.f32") == 0 || strcmp(n, "llvm.fmuladd.f32") == 0)) { binds[fi].import_idx = add_import(img, libc, "fmaf"); }
            else if (strcmp(n, "llvm.memset.p0.i64") == 0) { binds[fi].import_idx = add_import(img, libc, "memset"); }
            else if (strcmp(n, "llvm.memcpy.p0.p0.i64") == 0) { binds[fi].import_idx = add_import(img, libc, "memcpy"); }
            continue;
        }
        if (!win) {
            binds[fi].kind = EXT_IMPORT;
            f->import_idx = binds[fi].import_idx = add_import(img, IMPORT_ELF, n);
            continue;
        }
        if (strcmp(n, "thea_ll_set_args") == 0)              { binds[fi].kind = EXT_STUB_SET_ARGS; continue; }
        if (strcmp(n, "thea_ll_exit") == 0)                  { binds[fi].kind = EXT_STUB_EXIT; continue; }
        if (strcmp(n, "thea_ll_abort_cstr") == 0)            { binds[fi].kind = EXT_STUB_ABORT_CSTR; continue; }
        if (strcmp(n, "thea_ll_c_str") == 0)                 { binds[fi].kind = EXT_STUB_C_STR; continue; }
        if (strcmp(n, "thea_ll_alloc") == 0)                 { binds[fi].kind = EXT_STUB_ALLOC; continue; }
        if (strcmp(n, "thea_ll_alloc_obj") == 0)             { binds[fi].kind = EXT_STUB_ALLOC_OBJ; continue; }
        if (strcmp(n, "thea_ll_array_alloc_zero_data") == 0) { binds[fi].kind = EXT_STUB_ARRAY_ZERO; continue; }
        if (strcmp(n, "thea_ll_print_i64") == 0)             { binds[fi].kind = EXT_STUB_PRINT_I64; continue; }
        if (strcmp(n, "thea_ll_print_u64") == 0)             { binds[fi].kind = EXT_STUB_PRINT_U64; continue; }
        if (strcmp(n, "thea_ll_print_f64") == 0)             { binds[fi].kind = EXT_STUB_PRINT_F64; img->uses_ucrt = true; continue; }
        if (strcmp(n, "thea_ll_print_f32") == 0)             { binds[fi].kind = EXT_STUB_PRINT_F32; img->uses_ucrt = true; continue; }
        if (strcmp(n, "thea_ll_print_bool") == 0)            { binds[fi].kind = EXT_STUB_PRINT_BOOL; continue; }
        if (strcmp(n, "thea_ll_print_str") == 0)             { binds[fi].kind = EXT_STUB_PRINT_STR; continue; }
        if (strcmp(n, "thea_ll_print_unit") == 0)            { binds[fi].kind = EXT_STUB_PRINT_UNIT; continue; }

        if (is_known_ucrt_symbol(n)) {
            binds[fi].kind = EXT_IMPORT;
            binds[fi].import_idx = add_import(img, DLL_UCRTBASE, n);
            continue;
        }
        if (is_known_kernel32_symbol(n)) {
            binds[fi].kind = EXT_IMPORT;
            binds[fi].import_idx = add_import(img, DLL_KERNEL32, n);
            continue;
        }
        if (strncmp(n, "thea_", 5) == 0) {
            binds[fi].kind = EXT_IMPORT;
            binds[fi].import_idx = add_import(img, DLL_THEA_RT, n);
            continue;
        }
        ir_set_error(&m->err, 0, "unresolved external symbol '@%s'", n);
        return false;
    }

    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->reachable || !f->is_defined) continue;
        for (uint32_t bi = 0; bi < f->nblocks; bi++) {
            for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
                if (in->op == IR_FREM) {
                    if (!type_is_float(in->ty)) {
                        ir_set_error(&m->err, in->line, "function '@%s': frem requires float or double type", f->name);
                        return false;
                    }
                    add_import(img, libc, in->ty->kind == TY_F32 ? "fmodf" : "fmod");
                }
            }
        }
    }

    if (win) {
        /* When the module imports thea_runtime_win.dll (e.g. thea_ll_arguments),
         * forward thea_ll_set_args directly to the runtime DLL so arguments()
         * receives the CLI vector passed to main(argc, argv). Standalone
         * zero-DLL programs retain the lightweight no-op stub. */
        bool uses_thea_rt = false;
        for (uint32_t i = 0; i < img->nimports; i++) {
            if (img->imports[i].dll == DLL_THEA_RT) {
                uses_thea_rt = true;
                break;
            }
        }
        if (uses_thea_rt) {
            for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
                if (binds[fi].kind == EXT_STUB_SET_ARGS) {
                    binds[fi].kind = EXT_IMPORT;
                    binds[fi].import_idx = add_import(img, DLL_THEA_RT, "thea_ll_set_args");
                }
            }
        }
    }

    if (img->uses_ucrt) {
        add_import(img, DLL_UCRTBASE, "fflush");
    }
    return true;
}

/* ============================================================================
 * Embedded Mini-Runtime Stub Generators (Win64 ABI, 16-byte aligned + UNWIND)
 * ============================================================================ */

static void record_simple_unwind(CompiledImage *img, uint32_t fn_start, uint32_t fn_end,
                                 uint8_t prolog_sz, uint32_t stack_alloc,
                                 const int *pushed_regs, int npushed) {
    uint16_t codes[16] = {0};
    uint8_t nc = 0;
    /* Codes in descending prolog offset order: alloc first, then pushes in reverse */
    if (stack_alloc > 0) {
        if (stack_alloc <= 128) {
            /* UWOP_ALLOC_SMALL = 2, info = (size/8) - 1 */
            codes[nc++] = (uint16_t)((((stack_alloc / 8u) - 1u) << 12) | (2u << 8) | prolog_sz);
        } else {
            /* UWOP_ALLOC_LARGE = 1, info = 0, next slot = size/8 */
            codes[nc++] = (uint16_t)((1u << 8) | prolog_sz);
            codes[nc++] = (uint16_t)(stack_alloc / 8u);
        }
    }
    for (int i = npushed - 1; i >= 0; i--) {
        /* UWOP_PUSH_NONVOL = 0 */
        uint8_t off = (uint8_t)(i + 1);
        codes[nc++] = (uint16_t)(((pushed_regs[i] & 15) << 12) | (0u << 8) | off);
    }
    uint32_t uoff = add_unwind_info(img, prolog_sz, codes, nc);
    add_pdata_entry(img, fn_start, fn_end, uoff);
}

/* Helper: emit a leaf-like stub calling ucrtbase!__stdio_common_vfprintf with 1 64-bit arg */
static uint32_t emit_ucrt_vfprintf1_stub(CompiledImage *img, const char *fmt, bool arg_is_fp, bool arg_is_f32) {
    emit_align_text(img, 16);
    uint32_t start = img->text_len;
    uint32_t fmt_off = roblob_add_cstr(img, fmt);
    int32_t imp_iob = add_import(img, DLL_UCRTBASE, "__acrt_iob_func");
    int32_t imp_vf  = add_import(img, DLL_UCRTBASE, "__stdio_common_vfprintf");

    /* sub rsp, 56 -> [rsp+0..31]=shadow, [rsp+32]=va_list arg5, [rsp+40]=saved val */
    x_sub_ri64(img, R_RSP, 56);
    uint8_t psz = (uint8_t)(img->text_len - start);
    if (arg_is_fp) {
        if (arg_is_f32) x_sse_rr(img, 0xF3, 0x5A, 0, 0); /* cvtss2sd xmm0, xmm0 */
        x_store_sd(img, R_RSP, 40, 0);
    } else {
        x_store64(img, R_RSP, 40, R_RCX);
    }
    x_mov_ri32(img, R_RCX, 1); /* stdout */
    x_call_iat(img, imp_iob);
    x_mov_rr64(img, R_RDX, R_RAX); /* stream */
    x_xor_rr32(img, R_RCX, R_RCX); /* options = 0 */
    x_lea_rip(img, R_R8, CRELOC_ROBLOB, 0, (int32_t)fmt_off); /* format */
    x_xor_rr32(img, R_R9, R_R9);   /* locale = NULL */
    x_lea_disp(img, R_RAX, R_RSP, 40);
    x_store64(img, R_RSP, 32, R_RAX); /* arg5 = va_list */
    x_call_iat(img, imp_vf);
    x_add_ri64(img, R_RSP, 56);
    x_ret(img);
    record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
    return start;
}

/* Kernel32 pure WriteFile(GetStdHandle(-11), buf, len) helper stub (RCX=buf, RDX=len) */
static uint32_t emit_k32_write_stdout_stub(CompiledImage *img) {
    emit_align_text(img, 16);
    uint32_t start = img->text_len;
    int32_t imp_std = add_import(img, DLL_KERNEL32, "GetStdHandle");
    int32_t imp_wf  = add_import(img, DLL_KERNEL32, "WriteFile");

    /* sub rsp, 72: [rsp+32]=lpOverlapped(0), [rsp+40]=written, [rsp+48]=buf, [rsp+56]=len */
    x_sub_ri64(img, R_RSP, 72);
    uint8_t psz = (uint8_t)(img->text_len - start);
    x_store64(img, R_RSP, 48, R_RCX);
    x_store64(img, R_RSP, 56, R_RDX);
    x_mov_ri32(img, R_RCX, -11); /* STD_OUTPUT_HANDLE */
    x_call_iat(img, imp_std);
    x_mov_rr64(img, R_RCX, R_RAX);       /* hFile */
    x_load64(img, R_RDX, R_RSP, 48);     /* lpBuffer */
    x_load32(img, R_R8, R_RSP, 56);      /* nNumberOfBytesToWrite */
    x_lea_disp(img, R_R9, R_RSP, 40);    /* lpNumberOfBytesWritten */
    x_xor_rr32(img, R_RAX, R_RAX);
    x_store64(img, R_RSP, 32, R_RAX);    /* lpOverlapped = NULL */
    x_call_iat(img, imp_wf);
    x_add_ri64(img, R_RSP, 72);
    x_ret(img);
    record_simple_unwind(img, start, img->text_len, psz, 72, NULL, 0);
    return start;
}

static uint32_t emit_k32_print_int_stub(CompiledImage *img, bool is_signed, uint32_t write_stdout_off) {
    emit_align_text(img, 16);
    uint32_t start = img->text_len;
    /* Stack frame: sub rsp, 72 -> buffer at [rsp+32..63], write from end backwards */
    x_sub_ri64(img, R_RSP, 72);
    uint8_t psz = (uint8_t)(img->text_len - start);

    x_lea_disp(img, R_R8, R_RSP, 63);   /* r8 = ptr to end of buffer */
    x_mov_ri32(img, R_R9, '\n');
    x_store8(img, R_R8, 0, R_R9);       /* *r8 = '\n' */
    x_mov_rr64(img, R_RAX, R_RCX);      /* rax = value */
    x_xor_rr32(img, R_R11, R_R11);      /* r11 = is_neg (0) */

    uint32_t j_nonneg = 0;
    if (is_signed) {
        x_test_rr(img, true, R_RAX, R_RAX);
        j_nonneg = x_jcc32(img, CC_GE);
        x_neg(img, true, R_RAX);        /* handles INT64_MIN cleanly as unsigned 2^63! */
        x_mov_ri32(img, R_R11, 1);
        x_patch_rel32(img, j_nonneg, img->text_len);
    }

    x_mov_ri32(img, R_R10, 10);         /* divisor = 10 */
    uint32_t loop_top = img->text_len;
    x_xor_rr32(img, R_RDX, R_RDX);
    x_div(img, true, R_R10);            /* rax = q, rdx = r */
    x_add_ri64(img, R_RDX, '0');
    x_sub_ri64(img, R_R8, 1);
    x_store8(img, R_R8, 0, R_RDX);
    x_test_rr(img, true, R_RAX, R_RAX);
    uint32_t j_loop = x_jcc32(img, CC_NE);
    x_patch_rel32(img, j_loop, loop_top);

    if (is_signed) {
        x_test_rr(img, false, R_R11, R_R11);
        uint32_t j_no_sign = x_jcc32(img, CC_E);
        x_sub_ri64(img, R_R8, 1);
        x_mov_ri32(img, R_R9, '-');
        x_store8(img, R_R8, 0, R_R9);
        x_patch_rel32(img, j_no_sign, img->text_len);
    }

    /* len = (&buf[64]) - r8 */
    x_lea_disp(img, R_RDX, R_RSP, 64);
    x_alu_rr(img, 0x29, true, R_RDX, R_R8); /* sub rdx, r8 */
    x_mov_rr64(img, R_RCX, R_R8);
    /* Direct relative call to write_stdout_off */
    emit8(img, 0xE8);
    uint32_t coff = img->text_len;
    emit32(img, 0);
    x_patch_rel32(img, coff, write_stdout_off);

    x_add_ri64(img, R_RSP, 72);
    x_ret(img);
    record_simple_unwind(img, start, img->text_len, psz, 72, NULL, 0);
    return start;
}

static void emit_runtime_stubs(IrModule *m, CompiledImage *img, ExtBinding *binds) {
    /* First check if we need kernel32 stdout helper */
    bool need_k32_stdout = false;
    if (!img->uses_ucrt) {
        for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
            ExtKind k = binds[fi].kind;
            if (k == EXT_STUB_PRINT_I64 || k == EXT_STUB_PRINT_U64 ||
                k == EXT_STUB_PRINT_BOOL || k == EXT_STUB_PRINT_STR || k == EXT_STUB_PRINT_UNIT) {
                need_k32_stdout = true;
                break;
            }
        }
    }
    uint32_t k32_stdout_off = need_k32_stdout ? emit_k32_write_stdout_stub(img) : 0;

    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        ExtKind k = binds[fi].kind;
        if (k < EXT_STUB_SET_ARGS || k > EXT_STUB_PRINT_UNIT) continue;

        switch (k) {
            case EXT_STUB_SET_ARGS: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, 0, 0, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_EXIT: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                int32_t imp_exit = add_import(img, DLL_KERNEL32, "ExitProcess");
                x_sub_ri64(img, R_RSP, 56);
                uint8_t psz = (uint8_t)(img->text_len - start);
                if (img->uses_ucrt) {
                    int32_t imp_fl = add_import(img, DLL_UCRTBASE, "fflush");
                    x_store32(img, R_RSP, 40, R_RCX);
                    x_xor_rr32(img, R_RCX, R_RCX);
                    x_call_iat(img, imp_fl);
                    x_load32(img, R_RCX, R_RSP, 40);
                }
                x_call_iat(img, imp_exit);
                x_ud2(img);
                record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_ABORT_CSTR: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                int32_t imp_std  = add_import(img, DLL_KERNEL32, "GetStdHandle");
                int32_t imp_wf   = add_import(img, DLL_KERNEL32, "WriteFile");
                int32_t imp_exit = add_import(img, DLL_KERNEL32, "ExitProcess");
                uint32_t nl_off  = roblob_add(img, "\n", 1, 1);

                x_sub_ri64(img, R_RSP, 72);
                uint8_t psz = (uint8_t)(img->text_len - start);
                x_store64(img, R_RSP, 48, R_RCX); /* msg */
                /* Compute strlen(msg) in rdx */
                x_xor_rr32(img, R_RDX, R_RDX);
                x_test_rr(img, true, R_RCX, R_RCX);
                uint32_t j_null = x_jcc32(img, CC_E);
                uint32_t sl_loop = img->text_len;
                x_load8_zx(img, R_RAX, R_RCX, 0);
                x_test_rr(img, false, R_RAX, R_RAX);
                uint32_t j_done = x_jcc32(img, CC_E);
                x_add_ri64(img, R_RCX, 1);
                x_add_ri64(img, R_RDX, 1);
                uint32_t j_back = x_jmp32(img);
                x_patch_rel32(img, j_back, sl_loop);
                x_patch_rel32(img, j_done, img->text_len);
                x_patch_rel32(img, j_null, img->text_len);
                x_store64(img, R_RSP, 56, R_RDX);

                x_mov_ri32(img, R_RCX, -12); /* STD_ERROR_HANDLE */
                x_call_iat(img, imp_std);
                x_store64(img, R_RSP, 64, R_RAX); /* hErr */

                x_mov_rr64(img, R_RCX, R_RAX);
                x_load64(img, R_RDX, R_RSP, 48);
                x_load32(img, R_R8, R_RSP, 56);
                x_lea_disp(img, R_R9, R_RSP, 40);
                x_xor_rr32(img, R_RAX, R_RAX);
                x_store64(img, R_RSP, 32, R_RAX);
                x_call_iat(img, imp_wf);

                x_load64(img, R_RCX, R_RSP, 64);
                x_lea_rip(img, R_RDX, CRELOC_ROBLOB, 0, (int32_t)nl_off);
                x_mov_ri32(img, R_R8, 1);
                x_lea_disp(img, R_R9, R_RSP, 40);
                x_xor_rr32(img, R_RAX, R_RAX);
                x_store64(img, R_RSP, 32, R_RAX);
                x_call_iat(img, imp_wf);

                x_mov_ri32(img, R_RCX, 1);
                x_call_iat(img, imp_exit);
                x_ud2(img);
                record_simple_unwind(img, start, img->text_len, psz, 72, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_C_STR: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                uint32_t empty_off = roblob_add_cstr(img, "");
                x_test_rr(img, true, R_RCX, R_RCX);
                uint32_t j_null1 = x_jcc32(img, CC_E);
                x_load64(img, R_RAX, R_RCX, 8); /* s->data */
                x_test_rr(img, true, R_RAX, R_RAX);
                uint32_t j_null2 = x_jcc32(img, CC_E);
                x_ret(img);
                x_patch_rel32(img, j_null1, img->text_len);
                x_patch_rel32(img, j_null2, img->text_len);
                x_lea_rip(img, R_RAX, CRELOC_ROBLOB, 0, (int32_t)empty_off);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, 0, 0, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_ALLOC: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                int32_t imp_heap = add_import(img, DLL_KERNEL32, "GetProcessHeap");
                int32_t imp_ha   = add_import(img, DLL_KERNEL32, "HeapAlloc");
                x_sub_ri64(img, R_RSP, 56);
                uint8_t psz = (uint8_t)(img->text_len - start);
                x_test_rr(img, true, R_RCX, R_RCX);
                uint32_t j_pos = x_jcc32(img, CC_G);
                x_mov_ri32(img, R_RCX, 1);
                x_patch_rel32(img, j_pos, img->text_len);
                x_store64(img, R_RSP, 40, R_RCX);
                x_call_iat(img, imp_heap);
                x_mov_rr64(img, R_RCX, R_RAX);
                x_mov_ri32(img, R_RDX, 8); /* HEAP_ZERO_MEMORY */
                x_load64(img, R_R8, R_RSP, 40);
                x_call_iat(img, imp_ha);
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_ALLOC_OBJ: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                int32_t imp_heap = add_import(img, DLL_KERNEL32, "GetProcessHeap");
                int32_t imp_ha   = add_import(img, DLL_KERNEL32, "HeapAlloc");
                x_sub_ri64(img, R_RSP, 56);
                uint8_t psz = (uint8_t)(img->text_len - start);
                x_store64(img, R_RSP, 40, R_RCX); /* tag */
                x_store64(img, R_RSP, 48, R_RDX); /* nfields */
                x_call_iat(img, imp_heap);
                x_mov_rr64(img, R_RCX, R_RAX);
                x_mov_ri32(img, R_RDX, 8); /* HEAP_ZERO_MEMORY */
                x_load64(img, R_R8, R_RSP, 48);
                x_shift_ri(img, 4, true, R_R8, 3); /* * 8 */
                x_add_ri64(img, R_R8, 16);
                x_call_iat(img, imp_ha);
                x_load64(img, R_RCX, R_RSP, 40);
                x_load64(img, R_RDX, R_RSP, 48);
                x_store64(img, R_RAX, 0, R_RCX);
                x_store64(img, R_RAX, 8, R_RDX);
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_ARRAY_ZERO: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                int32_t imp_heap = add_import(img, DLL_KERNEL32, "GetProcessHeap");
                int32_t imp_ha   = add_import(img, DLL_KERNEL32, "HeapAlloc");
                int32_t imp_va   = add_import(img, DLL_KERNEL32, "VirtualAlloc");
                x_sub_ri64(img, R_RSP, 56);
                uint8_t psz = (uint8_t)(img->text_len - start);
                x_movsxd(img, R_RDX, R_RDX);
                x_imul_rr(img, true, R_RCX, R_RDX); /* payload = len * elem_size */
                x_test_rr(img, true, R_RCX, R_RCX);
                uint32_t j_zero = x_jcc32(img, CC_LE);
                x_cmp_ri(img, true, R_RCX, 65536);
                uint32_t j_small = x_jcc32(img, CC_L);
                /* Large array: VirtualAlloc(NULL, payload, MEM_COMMIT|MEM_RESERVE, PAGE_READWRITE) */
                x_mov_rr64(img, R_RDX, R_RCX);
                x_xor_rr32(img, R_RCX, R_RCX);
                x_mov_ri32(img, R_R8, 0x3000);
                x_mov_ri32(img, R_R9, 4);
                x_call_iat(img, imp_va);
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                /* Small array: HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, payload) */
                x_patch_rel32(img, j_small, img->text_len);
                x_store64(img, R_RSP, 40, R_RCX);
                x_call_iat(img, imp_heap);
                x_mov_rr64(img, R_RCX, R_RAX);
                x_mov_ri32(img, R_RDX, 8);
                x_load64(img, R_R8, R_RSP, 40);
                x_call_iat(img, imp_ha);
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                /* Zero-length */
                x_patch_rel32(img, j_zero, img->text_len);
                x_xor_rr32(img, R_RAX, R_RAX);
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_PRINT_I64:
                binds[fi].stub_off = img->uses_ucrt
                    ? emit_ucrt_vfprintf1_stub(img, "%lld\n", false, false)
                    : emit_k32_print_int_stub(img, true, k32_stdout_off);
                break;
            case EXT_STUB_PRINT_U64:
                binds[fi].stub_off = img->uses_ucrt
                    ? emit_ucrt_vfprintf1_stub(img, "%llu\n", false, false)
                    : emit_k32_print_int_stub(img, false, k32_stdout_off);
                break;
            case EXT_STUB_PRINT_F64:
                binds[fi].stub_off = emit_ucrt_vfprintf1_stub(img, "%.17g\n", true, false);
                break;
            case EXT_STUB_PRINT_F32:
                binds[fi].stub_off = emit_ucrt_vfprintf1_stub(img, "%.9g\n", true, true);
                break;
            case EXT_STUB_PRINT_BOOL: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                x_sub_ri64(img, R_RSP, 40);
                uint8_t psz = (uint8_t)(img->text_len - start);
                if (img->uses_ucrt) {
                    uint32_t t_off = roblob_add_cstr(img, "true");
                    uint32_t f_off = roblob_add_cstr(img, "false");
                    int32_t imp_puts = add_import(img, DLL_UCRTBASE, "puts");
                    x_test_rr(img, false, R_RCX, R_RCX);
                    uint32_t j_f = x_jcc32(img, CC_E);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)t_off);
                    uint32_t j_c = x_jmp32(img);
                    x_patch_rel32(img, j_f, img->text_len);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)f_off);
                    x_patch_rel32(img, j_c, img->text_len);
                    x_call_iat(img, imp_puts);
                } else {
                    uint32_t t_off = roblob_add(img, "true\n", 5, 1);
                    uint32_t f_off = roblob_add(img, "false\n", 6, 1);
                    x_test_rr(img, false, R_RCX, R_RCX);
                    uint32_t j_f = x_jcc32(img, CC_E);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)t_off);
                    x_mov_ri32(img, R_RDX, 5);
                    uint32_t j_c = x_jmp32(img);
                    x_patch_rel32(img, j_f, img->text_len);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)f_off);
                    x_mov_ri32(img, R_RDX, 6);
                    x_patch_rel32(img, j_c, img->text_len);
                    emit8(img, 0xE8);
                    uint32_t coff = img->text_len; emit32(img, 0);
                    x_patch_rel32(img, coff, k32_stdout_off);
                }
                x_add_ri64(img, R_RSP, 40);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 40, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_PRINT_UNIT: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                x_sub_ri64(img, R_RSP, 40);
                uint8_t psz = (uint8_t)(img->text_len - start);
                if (img->uses_ucrt) {
                    uint32_t u_off = roblob_add_cstr(img, "unit");
                    int32_t imp_puts = add_import(img, DLL_UCRTBASE, "puts");
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)u_off);
                    x_call_iat(img, imp_puts);
                } else {
                    uint32_t u_off = roblob_add(img, "unit\n", 5, 1);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)u_off);
                    x_mov_ri32(img, R_RDX, 5);
                    emit8(img, 0xE8);
                    uint32_t coff = img->text_len; emit32(img, 0);
                    x_patch_rel32(img, coff, k32_stdout_off);
                }
                x_add_ri64(img, R_RSP, 40);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 40, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            case EXT_STUB_PRINT_STR: {
                emit_align_text(img, 16);
                uint32_t start = img->text_len;
                x_sub_ri64(img, R_RSP, 56);
                uint8_t psz = (uint8_t)(img->text_len - start);
                x_store64(img, R_RSP, 40, R_RCX); /* s */
                if (img->uses_ucrt) {
                    int32_t imp_iob = add_import(img, DLL_UCRTBASE, "__acrt_iob_func");
                    int32_t imp_fw  = add_import(img, DLL_UCRTBASE, "fwrite");
                    int32_t imp_fp  = add_import(img, DLL_UCRTBASE, "fputc");
                    x_mov_ri32(img, R_RCX, 1);
                    x_call_iat(img, imp_iob);
                    x_store64(img, R_RSP, 48, R_RAX); /* stdout */
                    x_load64(img, R_R10, R_RSP, 40);  /* s */
                    x_test_rr(img, true, R_R10, R_R10);
                    uint32_t j_skip = x_jcc32(img, CC_E);
                    x_load64(img, R_R8, R_R10, 0);    /* len */
                    x_test_rr(img, true, R_R8, R_R8);
                    uint32_t j_skip2 = x_jcc32(img, CC_LE);
                    x_load64(img, R_RCX, R_R10, 8);   /* data */
                    x_test_rr(img, true, R_RCX, R_RCX);
                    uint32_t j_skip3 = x_jcc32(img, CC_E);
                    x_mov_ri32(img, R_RDX, 1);        /* size = 1 */
                    x_load64(img, R_R9, R_RSP, 48);   /* stream */
                    x_call_iat(img, imp_fw);
                    x_patch_rel32(img, j_skip, img->text_len);
                    x_patch_rel32(img, j_skip2, img->text_len);
                    x_patch_rel32(img, j_skip3, img->text_len);
                    x_mov_ri32(img, R_RCX, '\n');
                    x_load64(img, R_RDX, R_RSP, 48);
                    x_call_iat(img, imp_fp);
                } else {
                    uint32_t nl_off = roblob_add(img, "\n", 1, 1);
                    x_test_rr(img, true, R_RCX, R_RCX);
                    uint32_t j_skip = x_jcc32(img, CC_E);
                    x_load64(img, R_RDX, R_RCX, 0);   /* len */
                    x_test_rr(img, true, R_RDX, R_RDX);
                    uint32_t j_skip2 = x_jcc32(img, CC_LE);
                    x_load64(img, R_RCX, R_RCX, 8);   /* data */
                    x_test_rr(img, true, R_RCX, R_RCX);
                    uint32_t j_skip3 = x_jcc32(img, CC_E);
                    emit8(img, 0xE8);
                    uint32_t coff1 = img->text_len; emit32(img, 0);
                    x_patch_rel32(img, coff1, k32_stdout_off);
                    x_patch_rel32(img, j_skip, img->text_len);
                    x_patch_rel32(img, j_skip2, img->text_len);
                    x_patch_rel32(img, j_skip3, img->text_len);
                    x_lea_rip(img, R_RCX, CRELOC_ROBLOB, 0, (int32_t)nl_off);
                    x_mov_ri32(img, R_RDX, 1);
                    emit8(img, 0xE8);
                    uint32_t coff2 = img->text_len; emit32(img, 0);
                    x_patch_rel32(img, coff2, k32_stdout_off);
                }
                x_add_ri64(img, R_RSP, 56);
                x_ret(img);
                record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
                binds[fi].stub_off = start;
                break;
            }
            default:
                break;
        }
    }
}

/* ============================================================================
 * Parallel Move Resolver (handles acyclic & cyclic reg/spill/imm copies!)
 * ============================================================================ */

typedef struct ParMove {
    bool is_fp;
    bool is_f32;
    /* Destination: either phys reg (>=0) or stack spill slot (dst_reg == -1, dst_rbp_off < 0) */
    int32_t dst_reg;
    int32_t dst_rbp_off;
    /* Source: Operand (vreg, imm, global, null) */
    Operand src;
    bool done;
} ParMove;

static void load_op_gpr(CompiledImage *img, IrFunction *f, const Operand *op, int dst_reg) {
    switch (op->kind) {
        case OP_VREG: {
            const VRegInfo *v = &f->vregs[op->vreg];
            if (v->phys_reg >= 0) x_mov_rr64(img, dst_reg, v->phys_reg);
            else x_load64(img, dst_reg, R_RBP, v->spill_slot);
            break;
        }
        case OP_IMM_I:
            x_mov_ri64(img, dst_reg, op->imm_i);
            break;
        case OP_NULL:
        case OP_UNDEF:
        case OP_NONE:
            x_xor_rr32(img, dst_reg, dst_reg);
            break;
        case OP_GLOBAL: {
            int32_t addend = op->sym.load_address ? 0 : op->sym.addend;
            if (op->sym.global_idx >= 0)
                x_address_rip(img, dst_reg, CRELOC_GLOBAL, op->sym.global_idx, addend, op->sym.load_address);
            else if (op->sym.func_idx >= 0)
                x_address_rip(img, dst_reg, CRELOC_FUNC, op->sym.func_idx, addend, op->sym.load_address);
            else
                x_xor_rr32(img, dst_reg, dst_reg);
            if (op->sym.load_address && op->sym.addend)
                x_lea_disp(img, dst_reg, dst_reg, op->sym.addend);
            break;
        }
        default:
            x_xor_rr32(img, dst_reg, dst_reg);
            break;
    }
}

static void load_op_xmm(CompiledImage *img, IrFunction *f, const Operand *op, int dst_xmm) {
    bool is_f32 = (op->ty && op->ty->kind == TY_F32);
    switch (op->kind) {
        case OP_VREG: {
            const VRegInfo *v = &f->vregs[op->vreg];
            if (v->phys_reg >= 0) {
                if (is_f32) x_movss_rr(img, dst_xmm, v->phys_reg);
                else x_movsd_rr(img, dst_xmm, v->phys_reg);
            } else {
                if (is_f32) x_load_ss(img, dst_xmm, R_RBP, v->spill_slot);
                else x_load_sd(img, dst_xmm, R_RBP, v->spill_slot);
            }
            break;
        }
        case OP_IMM_F: {
            if (op->imm_f_bits == 0) {
                x_xorpd_rr(img, dst_xmm, dst_xmm);
            } else if (is_f32) {
                double dv;
                memcpy(&dv, &op->imm_f_bits, 8);
                float fv = (float)dv;
                uint32_t fb;
                memcpy(&fb, &fv, 4);
                x_mov_ri32(img, R_R10, (int32_t)fb);
                x_movd_xg(img, dst_xmm, R_R10);
            } else {
                x_mov_ri64(img, R_R10, (int64_t)op->imm_f_bits);
                x_movq_xg(img, dst_xmm, R_R10);
            }
            break;
        }
        default:
            x_xorpd_rr(img, dst_xmm, dst_xmm);
            break;
    }
}

static int get_gpr_or_load(CompiledImage *img, IrFunction *f, const Operand *op, int scratch) {
    if (op->kind == OP_VREG && f->vregs[op->vreg].phys_reg >= 0) {
        return f->vregs[op->vreg].phys_reg;
    }
    load_op_gpr(img, f, op, scratch);
    return scratch;
}

static int get_xmm_or_load(CompiledImage *img, IrFunction *f, const Operand *op, int scratch) {
    if (op->kind == OP_VREG && f->vregs[op->vreg].phys_reg >= 0) {
        return f->vregs[op->vreg].phys_reg;
    }
    load_op_xmm(img, f, op, scratch);
    return scratch;
}

static void store_vreg_gpr(CompiledImage *img, IrFunction *f, int32_t vreg, int src_reg) {
    if (vreg < 0) return;
    const VRegInfo *v = &f->vregs[vreg];
    if (v->phys_reg >= 0) x_mov_rr64(img, v->phys_reg, src_reg);
    else if (v->spill_slot < 0) x_store64(img, R_RBP, v->spill_slot, src_reg);
}

static void store_vreg_xmm(CompiledImage *img, IrFunction *f, int32_t vreg, int src_xmm, bool is_f32) {
    if (vreg < 0) return;
    const VRegInfo *v = &f->vregs[vreg];
    if (v->phys_reg >= 0) {
        if (is_f32) x_movss_rr(img, v->phys_reg, src_xmm);
        else x_movsd_rr(img, v->phys_reg, src_xmm);
    } else if (v->spill_slot < 0) {
        if (is_f32) x_store_ss(img, R_RBP, v->spill_slot, src_xmm);
        else x_store_sd(img, R_RBP, v->spill_slot, src_xmm);
    }
}

/* Execute a set of simultaneous register/spill moves safely (handles arbitrary cycles!) */
static void emit_parallel_moves(CompiledImage *img, IrFunction *f, ParMove *moves, int nmoves) {
    /* Eliminate no-op self-moves first */
    for (int i = 0; i < nmoves; i++) {
        ParMove *mv = &moves[i];
        if (mv->src.kind == OP_VREG) {
            const VRegInfo *sv = &f->vregs[mv->src.vreg];
            if (mv->dst_reg >= 0 && sv->phys_reg == mv->dst_reg) mv->done = true;
            if (mv->dst_reg < 0 && sv->phys_reg < 0 && sv->spill_slot == mv->dst_rbp_off) mv->done = true;
        }
    }

    /* Repeatedly emit any move whose destination is not read as a source by any undone move */
    for (;;) {
        bool progress = false;
        int remaining = 0;
        for (int i = 0; i < nmoves; i++) {
            if (moves[i].done) continue;
            remaining++;
            bool blocked = false;
            for (int j = 0; j < nmoves; j++) {
                if (i == j || moves[j].done) continue;
                if (moves[j].is_fp != moves[i].is_fp) continue;
                if (moves[j].src.kind != OP_VREG) continue;
                const VRegInfo *sv = &f->vregs[moves[j].src.vreg];
                if (moves[i].dst_reg >= 0) {
                    if (sv->phys_reg == moves[i].dst_reg) { blocked = true; break; }
                } else {
                    if (sv->phys_reg < 0 && sv->spill_slot == moves[i].dst_rbp_off) { blocked = true; break; }
                }
            }
            if (!blocked) {
                ParMove *mv = &moves[i];
                if (mv->is_fp) {
                    if (mv->dst_reg >= 0) {
                        load_op_xmm(img, f, &mv->src, mv->dst_reg);
                    } else {
                        int sr = get_xmm_or_load(img, f, &mv->src, img->tmp_xmm[0]);
                        if (mv->is_f32) x_store_ss(img, R_RBP, mv->dst_rbp_off, sr);
                        else x_store_sd(img, R_RBP, mv->dst_rbp_off, sr);
                    }
                } else {
                    if (mv->dst_reg >= 0) {
                        load_op_gpr(img, f, &mv->src, mv->dst_reg);
                    } else {
                        int sr = get_gpr_or_load(img, f, &mv->src, R_R10);
                        x_store64(img, R_RBP, mv->dst_rbp_off, sr);
                    }
                }
                mv->done = true;
                progress = true;
            }
        }
        if (remaining == 0) break;
        if (!progress) {
            /* Break a cycle: pick first undone move, save its source to a scratch register, rewrite src to scratch! */
            int cyc = -1;
            for (int i = 0; i < nmoves; i++) if (!moves[i].done) { cyc = i; break; }
            ParMove *mv = &moves[cyc];
            int32_t old_vreg = mv->src.vreg;
            if (mv->is_fp) {
                load_op_xmm(img, f, &mv->src, img->tmp_xmm[1]);
                /* Complete the cycle step by step starting from cyc */
                int32_t cur_dst_reg = mv->dst_reg;
                int32_t cur_dst_off = mv->dst_rbp_off;
                bool cur_f32 = mv->is_f32;
                /* First find who reads cur_dst */
                int *chain = (int *)malloc((size_t)nmoves * sizeof(int));
                int nchain = 0;
                chain[nchain++] = cyc;
                mv->done = true;
                for (;;) {
                    int nxt = -1;
                    for (int j = 0; j < nmoves; j++) {
                        if (moves[j].done || moves[j].is_fp != mv->is_fp || moves[j].src.kind != OP_VREG) continue;
                        const VRegInfo *sv = &f->vregs[moves[j].src.vreg];
                        bool match = (cur_dst_reg >= 0) ? (sv->phys_reg == cur_dst_reg)
                                                        : (sv->phys_reg < 0 && sv->spill_slot == cur_dst_off);
                        if (match) { nxt = j; break; }
                    }
                    if (nxt < 0) break;
                    chain[nchain++] = nxt;
                    moves[nxt].done = true;
                    cur_dst_reg = moves[nxt].dst_reg;
                    cur_dst_off = moves[nxt].dst_rbp_off;
                    if (moves[nxt].src.vreg == old_vreg) break;
                }
                /* Emit chain in reverse order, ending with tmp -> chain[0].dst */
                for (int c = nchain - 1; c >= 1; c--) {
                    ParMove *cm = &moves[chain[c]];
                    if (cm->dst_reg >= 0) load_op_xmm(img, f, &cm->src, cm->dst_reg);
                    else {
                        int sr = get_xmm_or_load(img, f, &cm->src, img->tmp_xmm[0]);
                        if (cm->is_f32) x_store_ss(img, R_RBP, cm->dst_rbp_off, sr);
                        else x_store_sd(img, R_RBP, cm->dst_rbp_off, sr);
                    }
                }
                free(chain);
                if (mv->dst_reg >= 0) {
                    if (cur_f32) x_movss_rr(img, mv->dst_reg, img->tmp_xmm[1]);
                    else x_movsd_rr(img, mv->dst_reg, img->tmp_xmm[1]);
                } else {
                    if (cur_f32) x_store_ss(img, R_RBP, mv->dst_rbp_off, img->tmp_xmm[1]);
                    else x_store_sd(img, R_RBP, mv->dst_rbp_off, img->tmp_xmm[1]);
                }
            } else {
                load_op_gpr(img, f, &mv->src, R_R11);
                int32_t cur_dst_reg = mv->dst_reg;
                int32_t cur_dst_off = mv->dst_rbp_off;
                int *chain = (int *)malloc((size_t)nmoves * sizeof(int));
                int nchain = 0;
                chain[nchain++] = cyc;
                mv->done = true;
                for (;;) {
                    int nxt = -1;
                    for (int j = 0; j < nmoves; j++) {
                        if (moves[j].done || moves[j].is_fp != mv->is_fp || moves[j].src.kind != OP_VREG) continue;
                        const VRegInfo *sv = &f->vregs[moves[j].src.vreg];
                        bool match = (cur_dst_reg >= 0) ? (sv->phys_reg == cur_dst_reg)
                                                        : (sv->phys_reg < 0 && sv->spill_slot == cur_dst_off);
                        if (match) { nxt = j; break; }
                    }
                    if (nxt < 0) break;
                    chain[nchain++] = nxt;
                    moves[nxt].done = true;
                    cur_dst_reg = moves[nxt].dst_reg;
                    cur_dst_off = moves[nxt].dst_rbp_off;
                    if (moves[nxt].src.vreg == old_vreg) break;
                }
                for (int c = nchain - 1; c >= 1; c--) {
                    ParMove *cm = &moves[chain[c]];
                    if (cm->dst_reg >= 0) load_op_gpr(img, f, &cm->src, cm->dst_reg);
                    else {
                        int sr = get_gpr_or_load(img, f, &cm->src, R_R10);
                        x_store64(img, R_RBP, cm->dst_rbp_off, sr);
                    }
                }
                free(chain);
                if (mv->dst_reg >= 0) x_mov_rr64(img, mv->dst_reg, R_R11);
                else x_store64(img, R_RBP, mv->dst_rbp_off, R_R11);
            }
        }
    }
}

/* ============================================================================
 * Condition Code Mapping & Instruction Selection
 * ============================================================================ */

static int icmp_to_cc(IcmpPred p) {
    switch (p) {
        case ICMP_EQ:  return CC_E;
        case ICMP_NE:  return CC_NE;
        case ICMP_SLT: return CC_L;
        case ICMP_SLE: return CC_LE;
        case ICMP_SGT: return CC_G;
        case ICMP_SGE: return CC_GE;
        case ICMP_ULT: return CC_B;
        case ICMP_ULE: return CC_BE;
        case ICMP_UGT: return CC_A;
        case ICMP_UGE: return CC_AE;
    }
    return CC_E;
}

static void emit_icmp_flags(CompiledImage *img, IrFunction *f, const Inst *cmp) {
    int bits = type_int_bits(cmp->a.ty);
    int ra = get_gpr_or_load(img, f, &cmp->a, R_R10);
    if (cmp->b.kind == OP_IMM_I && cmp->b.imm_i >= -2147483648LL && cmp->b.imm_i <= 0x7FFFFFFFLL &&
        (bits == 32 || bits == 64)) {
        x_cmp_ri(img, bits == 64, ra, (int32_t)cmp->b.imm_i);
    } else if (cmp->b.kind == OP_NULL && bits == 64) {
        x_test_rr(img, true, ra, ra);
    } else {
        int rb = get_gpr_or_load(img, f, &cmp->b, R_R11);
        if (bits == 64) x_alu_rr(img, 0x39, true, ra, rb);
        else if (bits == 32) x_alu_rr(img, 0x39, false, ra, rb);
        else if (bits == 16) x_cmp_rr16(img, ra, rb);
        else x_cmp_rr8(img, ra, rb);
    }
}

static void emit_fcmp_result(CompiledImage *img, IrFunction *f, const Inst *in, int dst_gpr) {
    FcmpPred p = in->fcmp_pred;
    if (p == FCMP_FALSE) { x_xor_rr32(img, dst_gpr, dst_gpr); return; }
    if (p == FCMP_TRUE)  { x_mov_ri32(img, dst_gpr, 1); return; }

    bool is_f32 = (in->a.ty && in->a.ty->kind == TY_F32);
    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
    int xb = get_xmm_or_load(img, f, &in->b, img->tmp_xmm[1]);

    /* Swap operands for olt/ole/ugt/uge so single x86 flag works NaN-safely! */
    bool swap = (p == FCMP_OLT || p == FCMP_OLE || p == FCMP_UGT || p == FCMP_UGE);
    int lhs = swap ? xb : xa;
    int rhs = swap ? xa : xb;
    if (is_f32) x_ucomiss(img, lhs, rhs);
    else x_ucomisd(img, lhs, rhs);

    switch (p) {
        case FCMP_OGT:
        case FCMP_OLT: x_setcc(img, CC_A, dst_gpr);  x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_OGE:
        case FCMP_OLE: x_setcc(img, CC_AE, dst_gpr); x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_ULT:
        case FCMP_UGT: x_setcc(img, CC_B, dst_gpr);  x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_ULE:
        case FCMP_UGE: x_setcc(img, CC_BE, dst_gpr); x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_ORD: x_setcc(img, CC_NP, dst_gpr); x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_UNO: x_setcc(img, CC_P, dst_gpr);  x_movzx_r8(img, dst_gpr, dst_gpr); break;
        case FCMP_OEQ:
            x_setcc(img, CC_E, R_R10);
            x_setcc(img, CC_NP, R_R11);
            x_alu_rr(img, 0x21, false, R_R10, R_R11); /* and r10d, r11d */
            x_movzx_r8(img, dst_gpr, R_R10);
            break;
        case FCMP_ONE:
            x_setcc(img, CC_NE, R_R10);
            x_setcc(img, CC_NP, R_R11);
            x_alu_rr(img, 0x21, false, R_R10, R_R11);
            x_movzx_r8(img, dst_gpr, R_R10);
            break;
        case FCMP_UEQ:
            x_setcc(img, CC_E, R_R10);
            x_setcc(img, CC_P, R_R11);
            x_alu_rr(img, 0x09, false, R_R10, R_R11); /* or r10d, r11d */
            x_movzx_r8(img, dst_gpr, R_R10);
            break;
        case FCMP_UNE:
            x_setcc(img, CC_NE, R_R10);
            x_setcc(img, CC_P, R_R11);
            x_alu_rr(img, 0x09, false, R_R10, R_R11);
            x_movzx_r8(img, dst_gpr, R_R10);
            break;
        default:
            x_xor_rr32(img, dst_gpr, dst_gpr);
            break;
    }
}

/* Emit PHI parallel copies along edge pred_bb -> succ_bb (dynamic, unbounded!) */
static void emit_phi_edge_moves(CompiledImage *img, IrFunction *f, int32_t pred_id, int32_t succ_id) {
    BasicBlock *succ = f->blocks[succ_id];
    int cap = 0;
    for (Inst *phi = succ->first; phi && phi->op == IR_PHI; phi = phi->next) cap++;
    if (cap == 0) return;
    ParMove stack_buf[32];
    ParMove *buf = (cap <= 32) ? stack_buf : (ParMove *)malloc((size_t)cap * sizeof(ParMove));
    int n = 0;
    for (Inst *phi = succ->first; phi && phi->op == IR_PHI; phi = phi->next) {
        if (phi->dst < 0) continue;
        const VRegInfo *dv = &f->vregs[phi->dst];
        if (dv->phys_reg < 0 && dv->spill_slot >= 0) continue; /* unused dead phi */
        for (uint32_t k = 0; k < phi->phi_nin; k++) {
            if (phi->phi_in[k].block_id == pred_id) {
                buf[n].is_fp = dv->is_fp;
                buf[n].is_f32 = (dv->ty && dv->ty->kind == TY_F32);
                buf[n].dst_reg = dv->phys_reg;
                buf[n].dst_rbp_off = dv->spill_slot;
                buf[n].src = phi->phi_in[k].val;
                buf[n].done = false;
                n++;
                break;
            }
        }
    }
    if (n > 0) emit_parallel_moves(img, f, buf, n);
    if (buf != stack_buf) free(buf);
}

/* ============================================================================
 * General SSA AVX2 + FMA3 Vector Loop Emitter (FP64 4/8-wide & FP32 8/16-wide)
 *   - Uses ONLY volatile registers (RAX, RCX, RDX, R8..R11, YMM0..YMM5)
 *   - Emits overflow-safe trip-count guard + O(1) runtime no-overlap aliasing guard
 *   - Fuses single-use VOP_LOADs into AVX2/FMA3 memory-source operands (blocked across VOP_STORE!)
 *   - Supports FMA3 (`vfmadd231/vfmsub231/vfnmadd231/vfnmsub231` pd/ps) & `vsqrtpd`/`vsqrtps`
 *   - Emits `vzeroupper` on exit from AVX2 path to prevent AVX-SSE transition stalls
 * ============================================================================ */

static bool vec_kind_is_fma(VecOpKind k) {
    return k == VOP_FMA || k == VOP_FMSUB || k == VOP_FNMADD || k == VOP_FNMSUB;
}

static void emit_vec_dag_eval(CompiledImage *img, const VecLoopDesc *desc,
                              const int *base_regs, const int *node_ymm,
                              const bool *fused_load, int reg_offset, int32_t byte_disp,
                              int neg_mask_ymm) {
    bool is_f32 = desc->is_f32;
    int scale = is_f32 ? 2 : 3;
    for (uint32_t i = 0; i < desc->nnodes; i++) {
        const VecNode *n = &desc->nodes[i];
        if (n->kind == VOP_INV_FP || n->kind == VOP_CONST_FP) continue;
        if (n->kind == VOP_LOAD) {
            if (fused_load[i]) continue;
            if (is_f32) x_vmovups_load_sib(img, node_ymm[i] + reg_offset, base_regs[n->a], R_RAX, scale, byte_disp);
            else x_vmovupd_load_sib(img, node_ymm[i] + reg_offset, base_regs[n->a], R_RAX, scale, byte_disp);
        } else if (n->kind == VOP_FADD || n->kind == VOP_FSUB ||
                   n->kind == VOP_FMUL || n->kind == VOP_FDIV) {
            uint8_t op = (n->kind == VOP_FADD) ? 0x58 :
                         (n->kind == VOP_FSUB) ? 0x5C :
                         (n->kind == VOP_FMUL) ? 0x59 : 0x5E;
            bool comm = (n->kind == VOP_FADD || n->kind == VOP_FMUL);
            int dst = node_ymm[i] + reg_offset;
            int a_idx = n->a, b_idx = n->b;
            bool a_pinned = (desc->nodes[a_idx].kind == VOP_INV_FP || desc->nodes[a_idx].kind == VOP_CONST_FP);
            bool b_pinned = (desc->nodes[b_idx].kind == VOP_INV_FP || desc->nodes[b_idx].kind == VOP_CONST_FP);

            if (fused_load[b_idx]) {
                int src1 = node_ymm[a_idx] + (a_pinned ? 0 : reg_offset);
                if (is_f32) x_vps_rrm_sib(img, op, dst, src1, base_regs[desc->nodes[b_idx].a], R_RAX, scale, byte_disp);
                else x_vpd_rrm_sib(img, op, dst, src1, base_regs[desc->nodes[b_idx].a], R_RAX, scale, byte_disp);
            } else if (comm && fused_load[a_idx]) {
                int src1 = node_ymm[b_idx] + (b_pinned ? 0 : reg_offset);
                if (is_f32) x_vps_rrm_sib(img, op, dst, src1, base_regs[desc->nodes[a_idx].a], R_RAX, scale, byte_disp);
                else x_vpd_rrm_sib(img, op, dst, src1, base_regs[desc->nodes[a_idx].a], R_RAX, scale, byte_disp);
            } else {
                int src1 = node_ymm[a_idx] + (a_pinned ? 0 : reg_offset);
                int src2 = node_ymm[b_idx] + (b_pinned ? 0 : reg_offset);
                if (is_f32) x_vps_rrr(img, op, dst, src1, src2);
                else x_vpd_rrr(img, op, dst, src1, src2);
            }
        } else if (vec_kind_is_fma(n->kind)) {
            uint8_t op = (n->kind == VOP_FMA) ? 0xB8 :
                         (n->kind == VOP_FMSUB) ? 0xBA :
                         (n->kind == VOP_FNMADD) ? 0xBC : 0xBE;
            int dst = node_ymm[i] + reg_offset;
            int a_idx = n->a, b_idx = n->b, c_idx = n->c;
            bool a_pinned = (desc->nodes[a_idx].kind == VOP_INV_FP || desc->nodes[a_idx].kind == VOP_CONST_FP);
            bool b_pinned = (desc->nodes[b_idx].kind == VOP_INV_FP || desc->nodes[b_idx].kind == VOP_CONST_FP);
            bool c_pinned = (desc->nodes[c_idx].kind == VOP_INV_FP || desc->nodes[c_idx].kind == VOP_CONST_FP);
            int src_c = node_ymm[c_idx] + (c_pinned ? 0 : reg_offset);
            x_vmovapd_yy(img, dst, src_c);
            if (fused_load[b_idx]) {
                int src1 = node_ymm[a_idx] + (a_pinned ? 0 : reg_offset);
                x_vfma_vec_rrm_sib(img, op, is_f32, dst, src1, base_regs[desc->nodes[b_idx].a], R_RAX, scale, byte_disp);
            } else if (fused_load[a_idx]) {
                int src1 = node_ymm[b_idx] + (b_pinned ? 0 : reg_offset);
                x_vfma_vec_rrm_sib(img, op, is_f32, dst, src1, base_regs[desc->nodes[a_idx].a], R_RAX, scale, byte_disp);
            } else {
                int src1 = node_ymm[a_idx] + (a_pinned ? 0 : reg_offset);
                int src2 = node_ymm[b_idx] + (b_pinned ? 0 : reg_offset);
                x_vfma_vec_rrr(img, op, is_f32, dst, src1, src2);
            }
        } else if (n->kind == VOP_FSQRT) {
            int dst = node_ymm[i] + reg_offset;
            if (fused_load[n->a]) {
                x_vsqrt_vec_rm_sib(img, is_f32, dst, base_regs[desc->nodes[n->a].a], R_RAX, scale, byte_disp);
            } else {
                bool a_pinned = (desc->nodes[n->a].kind == VOP_INV_FP || desc->nodes[n->a].kind == VOP_CONST_FP);
                int src1 = node_ymm[n->a] + (a_pinned ? 0 : reg_offset);
                x_vsqrt_vec_rr(img, is_f32, dst, src1);
            }
        } else if (n->kind == VOP_FNEG) {
            int dst = node_ymm[i] + reg_offset;
            bool a_pinned = (desc->nodes[n->a].kind == VOP_INV_FP || desc->nodes[n->a].kind == VOP_CONST_FP);
            int src1 = node_ymm[n->a] + (a_pinned ? 0 : reg_offset);
            if (is_f32) x_vps_rrr(img, 0x57 /*vxorps*/, dst, src1, neg_mask_ymm);
            else x_vpd_rrr(img, 0x57 /*vxorpd*/, dst, src1, neg_mask_ymm);
        } else if (n->kind == VOP_STORE) {
            bool v_pinned = (desc->nodes[n->b].kind == VOP_INV_FP || desc->nodes[n->b].kind == VOP_CONST_FP);
            int src = node_ymm[n->b] + (v_pinned ? 0 : reg_offset);
            if (is_f32) x_vmovups_store_sib(img, base_regs[n->a], R_RAX, scale, byte_disp, src);
            else x_vmovupd_store_sib(img, base_regs[n->a], R_RAX, scale, byte_disp, src);
        }
    }
}

static void emit_vec_loop_f64(CompiledImage *img, IrFunction *f, const Inst *in) {
    const VecLoopDesc *desc = in->vec_loop;
    static const int BASE_REGS[3] = { R_R8, R_R9, R_R10 };
    bool is_f32 = desc->is_f32;
    int lanes = is_f32 ? 8 : 4;
    int scale = is_f32 ? 2 : 3;

    /* 1. Plan YMM register allocation across volatile YMM0..YMM5 (6 registers) */
    int node_uses[24] = {0};
    int last_use[24];
    for (uint32_t i = 0; i < desc->nnodes; i++) last_use[i] = -1;
    for (uint32_t i = 0; i < desc->nnodes; i++) {
        const VecNode *n = &desc->nodes[i];
        if (n->kind == VOP_FADD || n->kind == VOP_FSUB || n->kind == VOP_FMUL || n->kind == VOP_FDIV) {
            node_uses[n->a]++; last_use[n->a] = (int)i;
            node_uses[n->b]++; last_use[n->b] = (int)i;
        } else if (vec_kind_is_fma(n->kind)) {
            node_uses[n->a]++; last_use[n->a] = (int)i;
            node_uses[n->b]++; last_use[n->b] = (int)i;
            node_uses[n->c]++; last_use[n->c] = (int)i;
        } else if (n->kind == VOP_FNEG || n->kind == VOP_FSQRT) {
            node_uses[n->a]++; last_use[n->a] = (int)i;
        } else if (n->kind == VOP_STORE) {
            node_uses[n->b]++; last_use[n->b] = (int)i;
        }
    }

    /* Fuse single-use VOP_LOADs directly into AVX2/FMA3 memory-source operands,
     * ONLY if no intervening VOP_STORE sits between the load and its consumer! */
    bool fused_load[24] = {false};
    for (uint32_t i = 0; i < desc->nnodes; i++) {
        const VecNode *n = &desc->nodes[i];
        int cands[2] = { -1, -1 };
        if (n->kind == VOP_FADD || n->kind == VOP_FSUB || n->kind == VOP_FMUL || n->kind == VOP_FDIV) {
            bool comm = (n->kind == VOP_FADD || n->kind == VOP_FMUL);
            cands[0] = n->b;
            cands[1] = comm ? n->a : -1;
        } else if (vec_kind_is_fma(n->kind)) {
            /* In 231 FMA, a and b are commutative multiplicands (c is accumulator!) */
            cands[0] = n->b;
            cands[1] = n->a;
        } else if (n->kind == VOP_FSQRT) {
            cands[0] = n->a;
        }
        for (int c = 0; c < 2; c++) {
            int ld_idx = cands[c];
            if (ld_idx < 0 || desc->nodes[ld_idx].kind != VOP_LOAD ||
                node_uses[ld_idx] != 1 || fused_load[ld_idx]) continue;
            /* Never fuse if it's also the accumulator c in an FMA */
            if (vec_kind_is_fma(n->kind) && ld_idx == n->c) continue;
            bool blocked = false;
            for (uint32_t k = (uint32_t)ld_idx + 1; k < i; k++) {
                if (desc->nodes[k].kind == VOP_STORE) { blocked = true; break; }
            }
            if (!blocked) {
                fused_load[ld_idx] = true;
                break;
            }
        }
    }

    /* Pin loop-invariant FP broadcasts & constants from top down: YMM5, YMM4, ... */
    int next_pinned = 5;
    int inv_ymm[4] = { -1, -1, -1, -1 };
    int neg_mask_ymm = -1;
    int node_ymm[24];
    for (uint32_t i = 0; i < desc->nnodes; i++) node_ymm[i] = -1;

    bool has_fneg = false;
    for (uint32_t i = 0; i < desc->nnodes; i++) {
        const VecNode *n = &desc->nodes[i];
        if (n->kind == VOP_INV_FP) {
            if (inv_ymm[n->a] < 0) inv_ymm[n->a] = next_pinned--;
            node_ymm[i] = inv_ymm[n->a];
        } else if (n->kind == VOP_CONST_FP) {
            node_ymm[i] = next_pinned--;
        } else if (n->kind == VOP_FNEG) {
            has_fneg = true;
        }
    }
    if (has_fneg) neg_mask_ymm = next_pinned--;

    int avail_temp = next_pinned + 1; /* YMM0 .. YMM(avail_temp - 1) */
    int peak_temp = 0;
    bool plan_ok = (avail_temp >= 1 && desc->nbases <= 3);

    if (plan_ok) {
        bool reg_busy[6] = {false, false, false, false, false, false};
        int reg_owner[6] = {-1, -1, -1, -1, -1, -1};
        for (uint32_t i = 0; i < desc->nnodes; i++) {
            const VecNode *n = &desc->nodes[i];
            if (n->kind == VOP_INV_FP || n->kind == VOP_CONST_FP || n->kind == VOP_STORE || fused_load[i]) {
                for (int r = 0; r < avail_temp; r++) {
                    if (reg_busy[r] && last_use[reg_owner[r]] <= (int)i) { reg_busy[r] = false; reg_owner[r] = -1; }
                }
                continue;
            }
            int chosen = -1;
            if (vec_kind_is_fma(n->kind)) {
                /* For 231 FMA, dst starts with c and MUST NOT alias a or b before vmovapd dst, c!
                 * Reuse ONLY c's register (if c != a && c != b && last_use[c] == i), and keep a/b busy
                 * until after choosing dst! */
                int cn = n->c;
                if (cn != n->a && cn != n->b &&
                    desc->nodes[cn].kind != VOP_INV_FP && desc->nodes[cn].kind != VOP_CONST_FP &&
                    !fused_load[cn] && last_use[cn] == (int)i && node_ymm[cn] >= 0 && node_ymm[cn] < avail_temp) {
                    chosen = node_ymm[cn];
                }
                if (chosen < 0) {
                    for (int r = 0; r < avail_temp; r++) {
                        if (!reg_busy[r]) { chosen = r; break; }
                    }
                }
                /* Now release inputs ending at i */
                for (int r = 0; r < avail_temp; r++) {
                    if (reg_busy[r] && last_use[reg_owner[r]] <= (int)i) { reg_busy[r] = false; reg_owner[r] = -1; }
                }
            } else {
                if (n->kind == VOP_FADD || n->kind == VOP_FSUB || n->kind == VOP_FMUL || n->kind == VOP_FDIV) {
                    int cands[2] = { n->a, n->b };
                    for (int c = 0; c < 2 && chosen < 0; c++) {
                        int cn = cands[c];
                        if (desc->nodes[cn].kind != VOP_INV_FP && desc->nodes[cn].kind != VOP_CONST_FP &&
                            !fused_load[cn] && last_use[cn] == (int)i && node_ymm[cn] >= 0 && node_ymm[cn] < avail_temp) {
                            chosen = node_ymm[cn];
                        }
                    }
                } else if (n->kind == VOP_FNEG || n->kind == VOP_FSQRT) {
                    if (desc->nodes[n->a].kind != VOP_INV_FP && desc->nodes[n->a].kind != VOP_CONST_FP &&
                        !fused_load[n->a] && last_use[n->a] == (int)i && node_ymm[n->a] >= 0 && node_ymm[n->a] < avail_temp) {
                        chosen = node_ymm[n->a];
                    }
                }
                for (int r = 0; r < avail_temp; r++) {
                    if (reg_busy[r] && last_use[reg_owner[r]] <= (int)i) { reg_busy[r] = false; reg_owner[r] = -1; }
                }
                if (chosen < 0) {
                    for (int r = 0; r < avail_temp; r++) {
                        if (!reg_busy[r]) { chosen = r; break; }
                    }
                }
            }
            if (chosen < 0) { plan_ok = false; break; }
            node_ymm[i] = chosen;
            if (chosen + 1 > peak_temp) peak_temp = chosen + 1;
            if (last_use[i] > (int)i) { reg_busy[chosen] = true; reg_owner[chosen] = (int)i; }
        }
    }

    if (!plan_ok) {
        load_op_gpr(img, f, &desc->init, R_RAX);
        store_vreg_gpr(img, f, in->dst, R_RAX);
        return;
    }

    /* 2. Load init -> RAX and ub -> RDX (all inputs live in callee-saved regs or spills!) */
    load_op_gpr(img, f, &desc->init, R_RAX);
    load_op_gpr(img, f, &desc->ub, R_RDX);

    /* 3. Overflow-safe trip-count check:
     *    - Guard signed ub <= init (prevents signed overflow on ub - init!)
     *    - Require unsigned count = ub - init >= lanes (4 for F64, 8 for F32)
     *    - Require count < (1ULL << 60) so count * elem_bytes cannot overflow uint64_t! */
    uint32_t j_skip_list[64];
    int nskips = 0;
    #define ADD_SKIP(cc) do { if (nskips < 64) j_skip_list[nskips++] = x_jcc32(img, (cc)); } while (0)
    x_alu_rr(img, 0x39, true, R_RDX, R_RAX); /* cmp rdx, rax (ub vs init) */
    ADD_SKIP(CC_LE);
    x_mov_rr64(img, R_RCX, R_RDX);
    x_alu_rr(img, 0x29, true, R_RCX, R_RAX); /* rcx = (uint64_t)ub - (uint64_t)init > 0 */
    x_cmp_ri(img, true, R_RCX, lanes);
    ADD_SKIP(CC_B); /* unsigned < lanes */
    x_mov_rr64(img, R_R11, R_RCX);
    x_shift_ri(img, 5, true, R_R11, 60); /* shr r11, 60 */
    x_test_rr(img, true, R_R11, R_R11);
    ADD_SKIP(CC_NE);

    /* 3.5. Ordered runtime range & overflow checks (sound loop versioning!):
     *      If ANY check fails, branch to skip with RAX = init so scalar loop H traps identically! */
    if (desc->nchecks > 0) {
        /* Require init >= 0 so 0 <= init < ub */
        x_test_rr(img, true, R_RAX, R_RAX);
        ADD_SKIP(CC_S);
        for (uint32_t ci = 0; ci < desc->nchecks; ci++) {
            const VecRangeCheck *chk = &desc->checks[ci];
            if (chk->has_off) {
                load_op_gpr(img, f, &chk->off, R_R11);
                x_test_rr(img, true, R_R11, R_R11);
                ADD_SKIP(CC_S); /* off < 0 -> scalar */
            }
            if (chk->limit.kind == OP_NONE) {
                /* Signed overflow guard: off + ub <= INT64_MAX (or ub <= INT64_MAX) */
                if (chk->has_off) {
                    x_mov_rr64(img, R_RCX, R_R11);
                    x_alu_rr(img, 0x01, true, R_RCX, R_RDX); /* rcx = off + ub */
                    ADD_SKIP(CC_O);
                }
            } else {
                load_op_gpr(img, f, &chk->limit, R_RCX);
                if (chk->limit_is_hdr) {
                    x_test_rr(img, true, R_RCX, R_RCX);
                    ADD_SKIP(CC_E); /* null hdr -> scalar */
                    x_load64(img, R_RCX, R_RCX, 0); /* len = [hdr + 0] */
                }
                x_test_rr(img, true, R_RCX, R_RCX);
                ADD_SKIP(CC_S); /* len < 0 -> scalar */
                if (chk->has_off) {
                    x_alu_rr(img, 0x39, true, R_R11, R_RCX); /* cmp off, len */
                    ADD_SKIP(CC_G); /* off > len -> scalar */
                    x_alu_rr(img, 0x29, true, R_RCX, R_R11); /* rcx = len - off >= 0 */
                }
                x_alu_rr(img, 0x39, true, R_RDX, R_RCX); /* cmp ub, (len - off) */
                ADD_SKIP(CC_G); /* ub > len - off -> scalar */
            }
        }
        /* Recompute count = ub - init into RCX for aliasing check */
        x_mov_rr64(img, R_RCX, R_RDX);
        x_alu_rr(img, 0x29, true, R_RCX, R_RAX);
    }

    /* 3.8. Resolve base pointers R8..R10 (dereferencing [hdr + 8] and adding base_offs*elem_bytes!) */
    for (uint32_t k = 0; k < desc->nbases; k++) {
        load_op_gpr(img, f, &desc->bases[k], BASE_REGS[k]);
        if (desc->base_is_hdr && desc->base_is_hdr[k]) {
            x_test_rr(img, true, BASE_REGS[k], BASE_REGS[k]);
            ADD_SKIP(CC_E);
            x_load64(img, BASE_REGS[k], BASE_REGS[k], 8); /* data = [hdr + 8] */
        }
        if (desc->base_offs && desc->base_offs[k].kind != OP_NONE) {
            load_op_gpr(img, f, &desc->base_offs[k], R_R11);
            x_lea_sib(img, BASE_REGS[k], BASE_REGS[k], R_R11, scale, 0);
        }
    }

    /* 4. Runtime no-overlap aliasing guard for every pair (w, r) with w != r:
     *    len_bytes = (ub - init) * elem_bytes; overlap iff |base[w] - base[r]| < len_bytes */
    bool need_alias = false;
    for (uint32_t w = 0; w < desc->nbases; w++) {
        if (!desc->base_written[w]) continue;
        for (uint32_t r = 0; r < desc->nbases; r++) {
            if (w != r && (desc->base_read[r] || desc->base_written[r])) need_alias = true;
        }
    }
    if (need_alias) {
        x_shift_ri(img, 4, true, R_RCX, (uint8_t)scale); /* rcx = (ub - init) * elem_bytes */
        for (uint32_t w = 0; w < desc->nbases; w++) {
            if (!desc->base_written[w]) continue;
            for (uint32_t r = 0; r < desc->nbases; r++) {
                if (w == r || (!desc->base_read[r] && !desc->base_written[r])) continue;
                if (r < w && desc->base_written[r]) continue;
                x_mov_rr64(img, R_R11, BASE_REGS[w]);
                x_alu_rr(img, 0x29, true, R_R11, BASE_REGS[r]);
                uint32_t j_ge = x_jcc32(img, CC_AE);
                x_neg(img, true, R_R11);
                x_patch_rel32(img, j_ge, img->text_len);
                x_alu_rr(img, 0x39, true, R_R11, R_RCX);
                ADD_SKIP(CC_B);
            }
        }
    }
    #undef ADD_SKIP

    /* 5. Broadcast pinned loop-invariant FPs, constants, and optional -0.0 sign mask */
    for (uint32_t k = 0; k < desc->ninv_fps; k++) {
        if (inv_ymm[k] < 0) continue;
        int sx = get_xmm_or_load(img, f, &desc->inv_fps[k], inv_ymm[k]);
        if (is_f32) x_vbroadcastss_yx(img, inv_ymm[k], sx);
        else x_vbroadcastsd_yx(img, inv_ymm[k], sx);
    }
    for (uint32_t i = 0; i < desc->nnodes; i++) {
        if (desc->nodes[i].kind == VOP_CONST_FP) {
            int y = node_ymm[i];
            if (is_f32) {
                double dv;
                memcpy(&dv, &desc->nodes[i].f64_bits, 8);
                float fv = (float)dv;
                uint32_t fb;
                memcpy(&fb, &fv, 4);
                x_mov_ri32(img, R_R11, (int32_t)fb);
                x_movd_xg(img, y, R_R11);
                x_vbroadcastss_yx(img, y, y);
            } else {
                x_mov_ri64(img, R_R11, (int64_t)desc->nodes[i].f64_bits);
                x_movq_xg(img, y, R_R11);
                x_vbroadcastsd_yx(img, y, y);
            }
        }
    }
    if (neg_mask_ymm >= 0) {
        if (is_f32) {
            x_mov_ri32(img, R_R11, (int32_t)0x80000000U);
            x_movd_xg(img, neg_mask_ymm, R_R11);
            x_vbroadcastss_yx(img, neg_mask_ymm, neg_mask_ymm);
        } else {
            x_mov_ri64(img, R_R11, (int64_t)0x8000000000000000ULL);
            x_movq_xg(img, neg_mask_ymm, R_R11);
            x_vbroadcastsd_yx(img, neg_mask_ymm, neg_mask_ymm);
        }
    }

    /* 6. Emit 2x-Unrolled AVX2 Loop (8-wide F64 / 16-wide F32) when 2*peak_temp <= avail_temp */
    if (peak_temp > 0 && 2 * peak_temp <= avail_temp) {
        int step2 = lanes * 2;
        x_mov_rr64(img, R_RCX, R_RDX);
        x_alu_rr(img, 0x29, true, R_RCX, R_RAX);
        x_alu_ri(img, 4, true, R_RCX, -step2);
        x_alu_rr(img, 0x01, true, R_RCX, R_RAX);
        x_alu_rr(img, 0x39, true, R_RAX, R_RCX);
        uint32_t j_no8 = x_jcc32(img, CC_E);
        uint32_t loop8_top = img->text_len;

        emit_vec_dag_eval(img, desc, BASE_REGS, node_ymm, fused_load, 0, 0, neg_mask_ymm);
        emit_vec_dag_eval(img, desc, BASE_REGS, node_ymm, fused_load, peak_temp, 32, neg_mask_ymm);

        x_add_ri64(img, R_RAX, step2);
        x_alu_rr(img, 0x39, true, R_RAX, R_RCX);
        uint32_t j_back8 = x_jcc32(img, CC_NE);
        x_patch_rel32(img, j_back8, loop8_top);
        x_patch_rel32(img, j_no8, img->text_len);
    }

    /* 7. Emit Single-Vector AVX2 Loop (4-wide F64 / 8-wide F32) */
    x_mov_rr64(img, R_RCX, R_RDX);
    x_alu_rr(img, 0x29, true, R_RCX, R_RAX);
    x_alu_ri(img, 4, true, R_RCX, -lanes);
    x_alu_rr(img, 0x01, true, R_RCX, R_RAX);
    x_alu_rr(img, 0x39, true, R_RAX, R_RCX);
    uint32_t j_no4 = x_jcc32(img, CC_E);
    uint32_t loop4_top = img->text_len;
    emit_vec_dag_eval(img, desc, BASE_REGS, node_ymm, fused_load, 0, 0, neg_mask_ymm);
    x_add_ri64(img, R_RAX, lanes);
    x_alu_rr(img, 0x39, true, R_RAX, R_RCX);
    uint32_t j_back4 = x_jcc32(img, CC_NE);
    x_patch_rel32(img, j_back4, loop4_top);
    x_patch_rel32(img, j_no4, img->text_len);

    /* 8. Clean AVX2 -> SSE2 transition */
    x_vzeroupper(img);

    /* 9. Landing pad for skipped/aliased runs (`RAX` still holds `init`!) */
    for (int s = 0; s < nskips; s++) x_patch_rel32(img, j_skip_list[s], img->text_len);
    store_vreg_gpr(img, f, in->dst, R_RAX);
}

static void emit_scalar_fma(CompiledImage *img, IrFunction *f, uint8_t op, bool is_f32,
                            int dst_xmm, const Operand *pa, const Operand *pb, const Operand *pc) {
    if (dst_xmm != img->tmp_xmm[0]) {
        int xa = get_xmm_or_load(img, f, pa, img->tmp_xmm[0]);
        int xb = get_xmm_or_load(img, f, pb, img->tmp_xmm[1]);
        if (xa == dst_xmm) {
            if (is_f32) x_movss_rr(img, img->tmp_xmm[0], xa); else x_movsd_rr(img, img->tmp_xmm[0], xa);
            xa = img->tmp_xmm[0];
        }
        if (xb == dst_xmm) {
            if (is_f32) x_movss_rr(img, img->tmp_xmm[1], xb); else x_movsd_rr(img, img->tmp_xmm[1], xb);
            xb = img->tmp_xmm[1];
        }
        load_op_xmm(img, f, pc, dst_xmm);
        x_vfma_sd_ss_rrr(img, op, is_f32, dst_xmm, xa, xb);
        return;
    }
    load_op_xmm(img, f, pc, img->tmp_xmm[0]);
    int xa = get_xmm_or_load(img, f, pa, img->tmp_xmm[1]);
    if (pb->kind == OP_VREG && f->vregs[pb->vreg].phys_reg >= 0) {
        x_vfma_sd_ss_rrr(img, op, is_f32, img->tmp_xmm[0], xa, f->vregs[pb->vreg].phys_reg);
    } else if (pb->kind == OP_VREG && f->vregs[pb->vreg].spill_slot < 0) {
        x_vfma_sd_ss_rrm_disp(img, op, is_f32, img->tmp_xmm[0], xa, R_RBP, f->vregs[pb->vreg].spill_slot);
    } else {
        uint32_t off;
        if (is_f32) {
            float fv = 0.0f;
            if (pb->kind == OP_IMM_F) { double dv; memcpy(&dv, &pb->imm_f_bits, 8); fv = (float)dv; }
            off = roblob_add(img, &fv, 4, 4);
        } else {
            uint64_t bits = (pb->kind == OP_IMM_F) ? pb->imm_f_bits : 0ULL;
            off = roblob_add(img, &bits, 8, 8);
        }
        x_vfma_sd_ss_rrm_roblob(img, op, is_f32, img->tmp_xmm[0], xa, off);
    }
}

typedef struct BrPatch {
    uint32_t rel_off;
    int32_t target_bb;
} BrPatch;

static void emit_epilogue(CompiledImage *img, IrFunction *f, const int *saved_gprs, int ngpr,
                          const int *saved_xmms, int nxmm) {
    /* Restore XMM6..XMM15 */
    for (int i = 0; i < nxmm; i++) {
        int32_t rbp_off = -(f->rbp_to_xmm_save + (i + 1) * 16);
        x_load_aps(img, saved_xmms[i], R_RBP, rbp_off);
    }
    if (f->frame_size > 0) {
        x_add_ri64(img, R_RSP, f->frame_size);
    }
    for (int i = ngpr - 1; i >= 0; i--) {
        x_pop(img, saved_gprs[i]);
    }
    x_pop(img, R_RBP);
    x_ret(img);
}

enum { MAX_ARG_REGS = 6 + 8, MAX_RESULT_REGS = 3 + 2 };

/* Present ABI registers as the sources of a parallel copy. This uses the
 * same cycle resolver for incoming arguments, aggregate results and PHIs. */
typedef struct RegInputs {
    VRegInfo regs[MAX_ARG_REGS];
    ParMove moves[MAX_ARG_REGS];
    int count;
} RegInputs;

static void add_input(RegInputs *inputs, const VRegInfo *dst, int reg) {
    if (dst->phys_reg < 0 && dst->spill_slot >= 0) return;
    int i = inputs->count++;
    inputs->regs[i].phys_reg = reg;
    Operand src = {.kind = OP_VREG, .ty = dst->ty, .vreg = i};
    inputs->moves[i] = (ParMove){dst->is_fp, dst->ty->kind == TY_F32, dst->phys_reg,
                                 dst->spill_slot, src, false};
}

static void emit_inputs(CompiledImage *img, RegInputs *inputs) {
    IrFunction sources = {.vregs = inputs->regs};
    emit_parallel_moves(img, &sources, inputs->moves, inputs->count);
}

static void emit_parameters(CompiledImage *img, IrFunction *f) {
    RegInputs inputs = {0};
    /* Save spills before shuffling registers. Stack sources are read last
     * because their destinations can overlap any incoming register. */
    for (uint32_t i = 0; i < f->nparams; i++) {
        const IrParam *p = &f->params[i];
        int src = p->incoming.reg;
        if (p->vreg < 0 || src < 0) continue;
        const VRegInfo *dst = &f->vregs[p->vreg];
        if (dst->phys_reg >= 0) {
            if (dst->phys_reg != src) add_input(&inputs, dst, src);
        } else if (dst->is_fp) {
            store_vreg_xmm(img, f, p->vreg, src, p->ty->kind == TY_F32);
        } else {
            store_vreg_gpr(img, f, p->vreg, src);
        }
    }
    if (inputs.count) emit_inputs(img, &inputs);
    for (uint32_t i = 0; i < f->nparams; i++) {
        const IrParam *p = &f->params[i];
        if (p->vreg < 0 || p->incoming.reg >= 0) continue;
        const VRegInfo *dst = &f->vregs[p->vreg];
        int32_t off = 16 + p->incoming.stack_off; /* saved RBP and return address */
        if (dst->phys_reg < 0) {
            x_load64(img, R_R10, R_RBP, off);
            store_vreg_gpr(img, f, p->vreg, R_R10);
        } else if (!dst->is_fp) {
            x_load64(img, dst->phys_reg, R_RBP, off);
        } else if (p->ty->kind == TY_F32) {
            x_load_ss(img, dst->phys_reg, R_RBP, off);
        } else {
            x_load_sd(img, dst->phys_reg, R_RBP, off);
        }
    }
}

static int result_reg(bool fp, int *ngp, int *nfp) {
    static const int gp[] = {R_RAX, R_RDX, R_RCX};
    return fp ? (*nfp)++ : gp[(*ngp)++];
}

static int incoming_gpr(const IrFunction *f, const Operand *op) {
    if (op->kind != OP_VREG || op->vreg < 0) return -1;
    const VRegInfo *v = &f->vregs[op->vreg];
    if (!v->is_param || v->is_fp || (uint32_t)v->param_index >= f->nparams) return -1;
    return f->params[v->param_index].incoming.reg;
}

static bool emit_function(IrModule *m, CompiledImage *img, IrFunction *f, const ExtBinding *binds) {
    bool win = m->target == TARGET_WIN64;

    emit_align_text(img, 16);
    f->code_start = img->text_len;

    /* Collect saved callee-saved GPRs and XMMs in fixed order */
    int saved_gprs[8];
    int ngpr = 0;
    static const int CS_GPRS[7] = { R_RBX, R_RSI, R_RDI, R_R12, R_R13, R_R14, R_R15 };
    for (int i = 0; i < 7; i++) {
        if (f->used_callee_gprs & (1u << CS_GPRS[i])) saved_gprs[ngpr++] = CS_GPRS[i];
    }
    int saved_xmms[10];
    int nxmm = 0;
    for (int r = 6; r <= 15; r++) {
        if (f->used_callee_xmms & (1u << r)) saved_xmms[nxmm++] = r;
    }

    /* Precompute vreg use counts ONCE in O(N) for shrink-wrapping and single-use branch fusion */
    uint32_t *vreg_uses = (uint32_t *)calloc(f->nvregs ? f->nvregs : 1, sizeof(uint32_t));
    #define BUMP_USE(op) do { if ((op).kind == OP_VREG && (op).vreg >= 0 && (uint32_t)(op).vreg < f->nvregs) vreg_uses[(op).vreg]++; } while (0)
    for (uint32_t b2 = 0; b2 < f->nblocks; b2++) {
        for (Inst *u = f->blocks[b2]->first; u; u = u->next) {
            BUMP_USE(u->a); BUMP_USE(u->b); BUMP_USE(u->c); BUMP_USE(u->callee_ptr);
            for (uint32_t k = 0; k < u->gep_nindices; k++) BUMP_USE(u->gep_indices[k]);
            for (uint32_t k = 0; k < u->phi_nin; k++) BUMP_USE(u->phi_in[k].val);
            for (uint32_t k = 0; k < u->call_nargs; k++) BUMP_USE(u->call_args[k]);
            if (u->op == IR_VEC_LOOP_F64 && u->vec_loop) {
                BUMP_USE(u->vec_loop->init); BUMP_USE(u->vec_loop->ub);
                for (uint32_t k = 0; k < u->vec_loop->nbases; k++) {
                    BUMP_USE(u->vec_loop->bases[k]);
                    if (u->vec_loop->base_offs) BUMP_USE(u->vec_loop->base_offs[k]);
                }
                for (uint32_t k = 0; k < u->vec_loop->ninv_fps; k++) BUMP_USE(u->vec_loop->inv_fps[k]);
                for (uint32_t k = 0; k < u->vec_loop->nchecks; k++) {
                    if (u->vec_loop->checks[k].has_off) BUMP_USE(u->vec_loop->checks[k].off);
                    BUMP_USE(u->vec_loop->checks[k].limit);
                }
            }
        }
    }
    #undef BUMP_USE

    /* ---- General Leaf Entry Fast-Path Shrink-Wrapping ----
     * If entry block 0 has NO side effects (only `icmp(param, imm)` + `condbr`) and one arm
     * immediately returns a register param or integer constant (directly or via a
     * single-PHI ret block), emit a 0-overhead leaf fast-path BEFORE saving callee-saved regs!
     * Emits a valid Win64 0-prolog RUNTIME_FUNCTION for the fast-path + standard entry for body. */
    uint32_t prolog_base = f->code_start;
    int32_t shrink_slow_bb = -1;
    if ((ngpr > 0 || f->frame_size > 0) && !f->returns_multi && !f->uses_sret &&
        f->ret_ty && type_is_gpr(f->ret_ty) && f->nblocks >= 2 && f->nblocks <= 64 &&
        f->blocks[0]->npreds == 0) {
        BasicBlock *b0 = f->blocks[0];
        if (b0->first && b0->first->op == IR_ICMP && b0->first->next == b0->last &&
            b0->last && b0->last->op == IR_CONDBR &&
            b0->last->a.kind == OP_VREG && b0->last->a.vreg == b0->first->dst &&
            b0->first->dst >= 0 && (uint32_t)b0->first->dst < f->nvregs &&
            vreg_uses[b0->first->dst] == 1) {
            Inst *ic = b0->first;
            int cmp_reg = incoming_gpr(f, &ic->a);
            if (cmp_reg >= 0 && ic->b.kind == OP_IMM_I &&
                ic->b.imm_i >= INT32_MIN && ic->b.imm_i <= INT32_MAX &&
                (type_int_bits(ic->a.ty) == 64 || type_int_bits(ic->a.ty) == 32)) {
                /* Check if either branch target immediately returns a reg param or int constant */
                int fast_arm = -1; /* 0 = br_true, 1 = br_false */
                Operand fast_ret_op = {0};
                int32_t arms[2] = { b0->last->br_true, b0->last->br_false };
                for (int a = 0; a < 2 && fast_arm < 0; a++) {
                    if (arms[a] <= 0) continue;
                    BasicBlock *tb = f->blocks[arms[a]];
                    /* Case 1: tb is simply `ret val` */
                    if (tb->first && tb->first == tb->last && tb->first->op == IR_RET && !tb->first->call_nargs) {
                        fast_ret_op = tb->first->a;
                        fast_arm = a;
                    }
                    /* Case 2: tb is `br merge` where merge is `phi + ret phi` */
                    else if (tb->first && tb->first == tb->last && tb->first->op == IR_BR && tb->first->br_true > 0) {
                        BasicBlock *mb = f->blocks[tb->first->br_true];
                        if (mb->first && mb->first->op == IR_PHI && mb->first->next == mb->last &&
                            mb->last && mb->last->op == IR_RET && !mb->last->call_nargs &&
                            mb->last->a.kind == OP_VREG && mb->last->a.vreg == mb->first->dst) {
                            for (uint32_t k = 0; k < mb->first->phi_nin; k++) {
                                if (mb->first->phi_in[k].block_id == tb->id) {
                                    fast_ret_op = mb->first->phi_in[k].val;
                                    fast_arm = a;
                                    break;
                                }
                            }
                        }
                    }
                }
                int ret_reg = incoming_gpr(f, &fast_ret_op);
                int32_t slow_cand = (fast_arm >= 0) ? arms[1 - fast_arm] : -1;
                bool slow_ok = (slow_cand > 0 &&
                                !(f->blocks[slow_cand]->first && f->blocks[slow_cand]->first->op == IR_PHI));
                if (fast_arm >= 0 && slow_ok && (fast_ret_op.kind == OP_IMM_I || ret_reg >= 0)) {
                    int cc = icmp_to_cc(ic->icmp_pred);
                    if (fast_arm == 1) cc ^= 1; /* cc = condition to take fast return! */
                    x_cmp_ri(img, type_int_bits(ic->a.ty) == 64, cmp_reg, (int32_t)ic->b.imm_i);
                    uint32_t j_slow = x_jcc32(img, cc ^ 1);
                    if (fast_ret_op.kind == OP_IMM_I) x_mov_ri64(img, R_RAX, fast_ret_op.imm_i);
                    else x_mov_rr64(img, R_RAX, ret_reg);
                    x_ret(img);
                    x_patch_rel32(img, j_slow, img->text_len);
                    /* Record valid Win64 0-prolog leaf RUNTIME_FUNCTION for [code_start .. prolog_base)! */
                    prolog_base = img->text_len;
                    shrink_slow_bb = slow_cand;
                    if (win) record_simple_unwind(img, f->code_start, prolog_base, 0, 0, NULL, 0);
                }
            }
        }
    }

    /* ---- Win64 Prologue + UNWIND_INFO recording ---- */
    uint8_t gpr_push_off[8];
    uint8_t xmm_save_off[10];
    uint8_t alloc_off = 0;

    x_push(img, R_RBP);
    uint8_t rbp_push_off = (uint8_t)(img->text_len - prolog_base);
    x_mov_rr64(img, R_RBP, R_RSP);

    for (int i = 0; i < ngpr; i++) {
        x_push(img, saved_gprs[i]);
        gpr_push_off[i] = (uint8_t)(img->text_len - prolog_base);
    }

    if (f->frame_size >= 4096) {
        /* Inline Win64 stack probe loop (zero __chkstk dependency!) */
        x_mov_ri32(img, R_R10, f->frame_size);
        uint32_t probe_loop = img->text_len;
        x_sub_ri64(img, R_RSP, 4096);
        emit_rex(img, 0, 0, 0, R_RSP, false); emit8(img, 0x85); emit_modrm_disp(img, R_RAX, R_RSP, 0);
        x_sub_ri64(img, R_R10, 4096);
        x_cmp_ri(img, true, R_R10, 4096);
        uint32_t j_more = x_jcc32(img, CC_GE);
        x_patch_rel32(img, j_more, probe_loop);
        x_alu_rr(img, 0x29, true, R_RSP, R_R10); /* sub rsp, r10 */
        /* Final guard-page probe on remaining partial page */
        emit_rex(img, 0, 0, 0, R_RSP, false); emit8(img, 0x85); emit_modrm_disp(img, R_RAX, R_RSP, 0);
        alloc_off = (uint8_t)(img->text_len - prolog_base);
    } else if (f->frame_size > 0) {
        x_sub_ri64(img, R_RSP, f->frame_size);
        alloc_off = (uint8_t)(img->text_len - prolog_base);
    }

    int32_t total_below_rbp = ngpr * 8 + f->frame_size;
    for (int i = 0; i < nxmm; i++) {
        int32_t rbp_off = -(f->rbp_to_xmm_save + (i + 1) * 16);
        x_store_aps(img, R_RBP, rbp_off, saved_xmms[i]);
        xmm_save_off[i] = (uint8_t)(img->text_len - prolog_base);
    }
    uint8_t prolog_sz = (uint8_t)(img->text_len - prolog_base);

    /* Build Win64 UNWIND_CODE array (descending prolog offset order) */
    uint16_t ucodes[64];
    uint8_t unc = 0;
    for (int i = nxmm - 1; i >= 0; i--) {
        int32_t rsp_off = total_below_rbp - (f->rbp_to_xmm_save + (i + 1) * 16);
        /* UWOP_SAVE_XMM128 = 8, info = xmm_reg, next slot = rsp_off / 16 */
        ucodes[unc++] = (uint16_t)(((saved_xmms[i] & 15) << 12) | (8u << 8) | xmm_save_off[i]);
        ucodes[unc++] = (uint16_t)(rsp_off / 16);
    }
    if (f->frame_size > 0) {
        if (f->frame_size <= 128) {
            ucodes[unc++] = (uint16_t)((((f->frame_size / 8) - 1) << 12) | (2u << 8) | alloc_off);
        } else if (f->frame_size < 524288) {
            ucodes[unc++] = (uint16_t)((1u << 8) | alloc_off);
            ucodes[unc++] = (uint16_t)(f->frame_size / 8);
        } else {
            ucodes[unc++] = (uint16_t)((1u << 12) | (1u << 8) | alloc_off);
            ucodes[unc++] = (uint16_t)(f->frame_size & 0xFFFF);
            ucodes[unc++] = (uint16_t)((f->frame_size >> 16) & 0xFFFF);
        }
    }
    for (int i = ngpr - 1; i >= 0; i--) {
        ucodes[unc++] = (uint16_t)(((saved_gprs[i] & 15) << 12) | (0u << 8) | gpr_push_off[i]);
    }
    ucodes[unc++] = (uint16_t)(((R_RBP & 15) << 12) | (0u << 8) | rbp_push_off);

    emit_parameters(img, f);

    /* ---- Emit Basic Blocks ---- */
    BrPatch *patches = NULL;
    uint32_t npatches = 0, pcap = 0;
    #define ADD_BR_PATCH(off, bid) do { \
        if (npatches == pcap) { pcap = pcap ? pcap * 2 : 64; patches = (BrPatch *)realloc(patches, pcap * sizeof(BrPatch)); } \
        patches[npatches].rel_off = (off); patches[npatches].target_bb = (bid); npatches++; \
    } while (0)

    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        bb->code_offset = img->text_len;

        /* Check if last instruction can fuse with an immediately preceding single-use ICMP or overflow intrinsic */
        Inst *fused_icmp = NULL;
        Inst *fused_ovf = NULL;
        if (bb->last && bb->last->op == IR_CONDBR && bb->last->a.kind == OP_VREG) {
            Inst *prev_real = bb->last->prev;
            while (prev_real && (prev_real->op == IR_GET_RET1 || prev_real->op == IR_NOP))
                prev_real = prev_real->prev;
            int32_t cv = bb->last->a.vreg;
            if (cv >= 0 && (uint32_t)cv < f->nvregs && vreg_uses[cv] == 1) {
                if (prev_real && prev_real->op == IR_ICMP && prev_real->dst == cv) {
                    fused_icmp = prev_real;
                } else if (prev_real && prev_real->op == IR_CALL && prev_real->callee_name &&
                           strstr(prev_real->callee_name, ".with.overflow.") != NULL &&
                           !(prev_real->callee_name[5] == 'u' && prev_real->callee_name[6] == 'm') &&
                           prev_real->call_nresults >= 2 && prev_real->call_dsts[1] == cv) {
                    fused_ovf = prev_real;
                }
            }
        }

        if (bi == 0 && shrink_slow_bb > 0) {
            if (shrink_slow_bb != 1) {
                uint32_t off = x_jmp32(img);
                ADD_BR_PATCH(off, shrink_slow_bb);
            }
            continue;
        }
        for (Inst *in = bb->first; in; in = in->next) {
            if (in->op == IR_PHI || in->op == IR_NOP || in->op == IR_GET_RET1) continue;
            if (in == fused_icmp || in == fused_ovf) continue;

            int dst_gpr = (in->dst >= 0 && !f->vregs[in->dst].is_fp && f->vregs[in->dst].phys_reg >= 0)
                              ? f->vregs[in->dst].phys_reg : R_R10;
            int dst_xmm = (in->dst >= 0 && f->vregs[in->dst].is_fp && f->vregs[in->dst].phys_reg >= 0)
                              ? f->vregs[in->dst].phys_reg : img->tmp_xmm[0];

            switch (in->op) {
                case IR_COPY: {
                    if (in->dst < 0) break;
                    if (f->vregs[in->dst].is_fp) {
                        load_op_xmm(img, f, &in->a, dst_xmm);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, in->ty->kind == TY_F32);
                    } else {
                        load_op_gpr(img, f, &in->a, dst_gpr);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    }
                    break;
                }

                case IR_ALLOCA: {
                    x_lea_disp(img, dst_gpr, R_RBP, in->alloca_slot_offset);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_LOAD: {
                    int pr = get_gpr_or_load(img, f, &in->a, R_R10);
                    if (in->ty->kind == TY_F64) {
                        x_load_sd(img, dst_xmm, pr, 0);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                    } else if (in->ty->kind == TY_F32) {
                        x_load_ss(img, dst_xmm, pr, 0);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                    } else {
                        switch (in->ty->kind) {
                            case TY_I1:
                                x_load8_zx(img, dst_gpr, pr, 0);
                                x_alu_ri(img, 4, false, dst_gpr, 1); /* and dst, 1 */
                                break;
                            case TY_I8:  x_load8_zx(img, dst_gpr, pr, 0); break;
                            case TY_I16: x_load16_zx(img, dst_gpr, pr, 0); break;
                            case TY_I32: x_load32(img, dst_gpr, pr, 0); break;
                            default:     x_load64(img, dst_gpr, pr, 0); break;
                        }
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    }
                    break;
                }

                case IR_STORE: {
                    int pr = get_gpr_or_load(img, f, &in->b, R_R11);
                    if (in->ty->kind == TY_F64) {
                        int xr = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                        x_store_sd(img, pr, 0, xr);
                    } else if (in->ty->kind == TY_F32) {
                        int xr = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                        x_store_ss(img, pr, 0, xr);
                    } else {
                        int vr = get_gpr_or_load(img, f, &in->a, R_R10);
                        switch (in->ty->kind) {
                            case TY_I1:
                            case TY_I8:  x_store8(img, pr, 0, vr); break;
                            case TY_I16: x_store16(img, pr, 0, vr); break;
                            case TY_I32: x_store32(img, pr, 0, vr); break;
                            default:     x_store64(img, pr, 0, vr); break;
                        }
                    }
                    break;
                }

                case IR_GEP: {
                    int64_t const_off = 0;
                    int dyn_count = 0;
                    Operand dyn_op = {0};
                    int64_t dyn_scale = 0;

                    IrType *cur_ty = in->gep_base_ty;
                    for (uint32_t k = 0; k < in->gep_nindices; k++) {
                        Operand idx = in->gep_indices[k];
                        if (k == 0) {
                            int64_t elem_sz = cur_ty ? (int64_t)cur_ty->size : 1;
                            if (idx.kind == OP_IMM_I) const_off += idx.imm_i * elem_sz;
                            else { dyn_count++; dyn_op = idx; dyn_scale = elem_sz; }
                        } else if (cur_ty && cur_ty->kind == TY_STRUCT) {
                            uint32_t fi_idx = (idx.kind == OP_IMM_I) ? (uint32_t)idx.imm_i : 0;
                            if (fi_idx < cur_ty->nfields) {
                                const_off += (int64_t)cur_ty->field_offsets[fi_idx];
                                cur_ty = cur_ty->fields[fi_idx];
                            }
                        } else if (cur_ty && cur_ty->kind == TY_ARRAY) {
                            cur_ty = cur_ty->elem;
                            int64_t elem_sz = cur_ty ? (int64_t)cur_ty->size : 1;
                            if (idx.kind == OP_IMM_I) const_off += idx.imm_i * elem_sz;
                            else { dyn_count++; dyn_op = idx; dyn_scale = elem_sz; }
                        }
                    }

                    /* Fast path: 0 dynamic indices */
                    if (dyn_count == 0) {
                        int br = get_gpr_or_load(img, f, &in->a, R_R10);
                        if (const_off == 0) {
                            x_mov_rr64(img, dst_gpr, br);
                        } else if (const_off >= -2147483648LL && const_off <= 0x7FFFFFFFLL) {
                            x_lea_disp(img, dst_gpr, br, (int32_t)const_off);
                        } else {
                            x_mov_ri64(img, R_R11, const_off);
                            x_mov_rr64(img, dst_gpr, br);
                            x_alu_rr(img, 0x01, true, dst_gpr, R_R11);
                        }
                    } else if (dyn_count == 1 && (dyn_scale == 1 || dyn_scale == 2 || dyn_scale == 4 || dyn_scale == 8) &&
                               const_off >= -2147483648LL && const_off <= 0x7FFFFFFFLL) {
                        int sc = (dyn_scale == 1) ? 0 : (dyn_scale == 2 ? 1 : (dyn_scale == 4 ? 2 : 3));
                        int br = get_gpr_or_load(img, f, &in->a, R_R10);
                        int ir = get_gpr_or_load(img, f, &dyn_op, R_R11);
                        if (type_int_bits(dyn_op.ty) == 32) {
                            x_movsxd(img, R_R11, ir);
                            ir = R_R11;
                        }
                        x_lea_sib(img, dst_gpr, br, ir, sc, (int32_t)const_off);
                    } else {
                        /* General multi-index GEP fallback */
                        load_op_gpr(img, f, &in->a, R_R10);
                        if (const_off != 0) {
                            x_mov_ri64(img, R_R11, const_off);
                            x_alu_rr(img, 0x01, true, R_R10, R_R11);
                        }
                        IrType *ct = in->gep_base_ty;
                        for (uint32_t k = 0; k < in->gep_nindices; k++) {
                            Operand idx = in->gep_indices[k];
                            int64_t esz = 0;
                            if (k == 0) esz = ct ? (int64_t)ct->size : 1;
                            else if (ct && ct->kind == TY_STRUCT) {
                                uint32_t fi_idx = (idx.kind == OP_IMM_I) ? (uint32_t)idx.imm_i : 0;
                                if (fi_idx < ct->nfields) ct = ct->fields[fi_idx];
                                continue;
                            } else if (ct && ct->kind == TY_ARRAY) {
                                ct = ct->elem;
                                esz = ct ? (int64_t)ct->size : 1;
                            }
                            if (idx.kind != OP_IMM_I && esz != 0) {
                                load_op_gpr(img, f, &idx, R_R11);
                                if (type_int_bits(idx.ty) == 32) x_movsxd(img, R_R11, R_R11);
                                if (esz != 1) x_imul_rri(img, true, R_R11, R_R11, (int32_t)esz);
                                x_alu_rr(img, 0x01, true, R_R10, R_R11);
                            }
                        }
                        x_mov_rr64(img, dst_gpr, R_R10);
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                /* Integer binary ops */
                case IR_ADD:
                case IR_SUB:
                case IR_AND:
                case IR_OR:
                case IR_XOR: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    int subop = (in->op == IR_ADD) ? 0 : (in->op == IR_OR ? 1 : (in->op == IR_AND ? 4 : (in->op == IR_SUB ? 5 : 6)));
                    uint8_t rrop = (in->op == IR_ADD) ? 0x01 : (in->op == IR_OR ? 0x09 : (in->op == IR_AND ? 0x21 : (in->op == IR_SUB ? 0x29 : 0x31)));

                    if (in->op == IR_ADD && in->b.kind == OP_IMM_I &&
                        in->b.imm_i >= -2147483648LL && in->b.imm_i <= 0x7FFFFFFFLL && is64) {
                        /* Single-instruction 3-address `lea dst, [a + imm]`! */
                        int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_lea_disp(img, dst_gpr, ra, (int32_t)in->b.imm_i);
                    } else if (in->op == IR_SUB && in->b.kind == OP_IMM_I &&
                               in->b.imm_i > -2147483648LL && in->b.imm_i <= 0x7FFFFFFFLL && is64) {
                        int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_lea_disp(img, dst_gpr, ra, (int32_t)(-in->b.imm_i));
                    } else if (in->b.kind == OP_IMM_I &&
                               in->b.imm_i >= -2147483648LL && in->b.imm_i <= 0x7FFFFFFFLL) {
                        load_op_gpr(img, f, &in->a, dst_gpr);
                        x_alu_ri(img, subop, is64, dst_gpr, (int32_t)in->b.imm_i);
                    } else {
                        bool comm = (in->op != IR_SUB);
                        int rb = get_gpr_or_load(img, f, &in->b, R_R11);
                        if (rb == dst_gpr && comm) {
                            int ra = get_gpr_or_load(img, f, &in->a, R_R11);
                            x_alu_rr(img, rrop, is64, dst_gpr, ra);
                        } else {
                            if (rb == dst_gpr) {
                                x_mov_rr64(img, R_R11, rb);
                                rb = R_R11;
                            }
                            load_op_gpr(img, f, &in->a, dst_gpr);
                            x_alu_rr(img, rrop, is64, dst_gpr, rb);
                        }
                    }
                    if (in->ty->kind == TY_I1) x_alu_ri(img, 4, false, dst_gpr, 1);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_MUL: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    if (in->b.kind == OP_IMM_I && in->b.imm_i >= -2147483648LL && in->b.imm_i <= 0x7FFFFFFFLL) {
                        int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_imul_rri(img, is64, dst_gpr, ra, (int32_t)in->b.imm_i);
                    } else {
                        int rb = get_gpr_or_load(img, f, &in->b, R_R11);
                        if (rb == dst_gpr) {
                            int ra = get_gpr_or_load(img, f, &in->a, R_R11);
                            x_imul_rr(img, is64, dst_gpr, ra);
                        } else {
                            load_op_gpr(img, f, &in->a, dst_gpr);
                            x_imul_rr(img, is64, dst_gpr, rb);
                        }
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_SDIV:
                case IR_UDIV:
                case IR_SREM:
                case IR_UREM: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    bool is_signed = (in->op == IR_SDIV || in->op == IR_SREM);
                    bool is_rem = (in->op == IR_SREM || in->op == IR_UREM);
                    /* Load divisor to R11 first so moving dividend to RAX never clobbers it */
                    load_op_gpr(img, f, &in->b, R_R11);
                    load_op_gpr(img, f, &in->a, R_RAX);
                    if (in->ty->kind == TY_I8) {
                        if (is_signed) { x_movsx_r8_64(img, R_RAX, R_RAX); x_movsx_r8_64(img, R_R11, R_R11); }
                        else { x_movzx_r8(img, R_RAX, R_RAX); x_movzx_r8(img, R_R11, R_R11); }
                    } else if (in->ty->kind == TY_I16) {
                        if (is_signed) { x_movsx_r16_64(img, R_RAX, R_RAX); x_movsx_r16_64(img, R_R11, R_R11); }
                        else { x_movzx_r16(img, R_RAX, R_RAX); x_movzx_r16(img, R_R11, R_R11); }
                    }
                    if (is_signed) {
                        if (is64) x_cqo(img); else x_cdq(img);
                        x_idiv(img, is64, R_R11);
                    } else {
                        x_xor_rr32(img, R_RDX, R_RDX);
                        x_div(img, is64, R_R11);
                    }
                    store_vreg_gpr(img, f, in->dst, is_rem ? R_RDX : R_RAX);
                    break;
                }

                case IR_SHL:
                case IR_LSHR:
                case IR_ASHR: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    int subop = (in->op == IR_SHL) ? 4 : (in->op == IR_LSHR ? 5 : 7);
                    int bits = type_int_bits(in->ty);
                    if (in->b.kind == OP_IMM_I) {
                        load_op_gpr(img, f, &in->a, dst_gpr);
                        if (bits == 8) {
                            if (in->op == IR_ASHR) x_movsx_r8_64(img, dst_gpr, dst_gpr);
                            else if (in->op == IR_LSHR) x_movzx_r8(img, dst_gpr, dst_gpr);
                        } else if (bits == 16) {
                            if (in->op == IR_ASHR) x_movsx_r16_64(img, dst_gpr, dst_gpr);
                            else if (in->op == IR_LSHR) x_movzx_r16(img, dst_gpr, dst_gpr);
                        }
                        uint8_t amt = (uint8_t)(in->b.imm_i & (is64 ? 63 : 31));
                        if (amt > 0) x_shift_ri(img, subop, is64, dst_gpr, amt);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    } else {
                        /* Save RCX in R11 so we never clobber a live value held in RCX! */
                        x_mov_rr64(img, R_R11, R_RCX);
                        load_op_gpr(img, f, &in->a, R_R10);
                        /* If b was in RCX, it's still in R11 */
                        if (in->b.kind == OP_VREG && f->vregs[in->b.vreg].phys_reg == R_RCX) {
                            /* already in RCX */
                        } else {
                            load_op_gpr(img, f, &in->b, R_RCX);
                        }
                        if (bits == 8) {
                            if (in->op == IR_ASHR) x_movsx_r8_64(img, R_R10, R_R10);
                            else if (in->op == IR_LSHR) x_movzx_r8(img, R_R10, R_R10);
                        } else if (bits == 16) {
                            if (in->op == IR_ASHR) x_movsx_r16_64(img, R_R10, R_R10);
                            else if (in->op == IR_LSHR) x_movzx_r16(img, R_R10, R_R10);
                        }
                        x_shift_cl(img, subop, is64, R_R10);
                        x_mov_rr64(img, R_RCX, R_R11); /* restore RCX before storing dst! */
                        store_vreg_gpr(img, f, in->dst, R_R10);
                    }
                    break;
                }

                /* Floating-point ops */
                case IR_FADD:
                case IR_FSUB:
                case IR_FMUL:
                case IR_FDIV: {
                    bool is_f32 = (in->ty->kind == TY_F32);
                    bool comm = (in->op == IR_FADD || in->op == IR_FMUL);
                    uint8_t pfx = is_f32 ? 0xF3 : 0xF2;
                    uint8_t op = (in->op == IR_FADD) ? 0x58 : (in->op == IR_FSUB ? 0x5C : (in->op == IR_FMUL ? 0x59 : 0x5E));
                    int xb = get_xmm_or_load(img, f, &in->b, img->tmp_xmm[1]);
                    if (xb == dst_xmm && comm) {
                        int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[1]);
                        x_sse_rr(img, pfx, op, dst_xmm, xa);
                    } else {
                        if (xb == dst_xmm) {
                            if (is_f32) x_movss_rr(img, img->tmp_xmm[1], xb); else x_movsd_rr(img, img->tmp_xmm[1], xb);
                            xb = img->tmp_xmm[1];
                        }
                        load_op_xmm(img, f, &in->a, dst_xmm);
                        x_sse_rr(img, pfx, op, dst_xmm, xb);
                    }
                    store_vreg_xmm(img, f, in->dst, dst_xmm, is_f32);
                    break;
                }

                case IR_FREM: {
                    bool is_f32 = (in->ty->kind == TY_F32);
                    ParMove fm[2];
                    fm[0] = (ParMove){ true, is_f32, 0, 0, in->a, false };
                    fm[1] = (ParMove){ true, is_f32, 1, 0, in->b, false };
                    emit_parallel_moves(img, f, fm, 2);
                    int32_t imp = add_import(img, win ? DLL_UCRTBASE : IMPORT_ELF, is_f32 ? "fmodf" : "fmod");
                    if (win) {
                        x_call_iat(img, imp);
                    } else {
                        emit8(img, 0xE8);
                        uint32_t off = img->text_len;
                        emit32(img, 0);
                        add_creloc(img, off, img->text_len, CRELOC_IMPORT, imp, 0);
                    }
                    if (in->dst >= 0) store_vreg_xmm(img, f, in->dst, 0, is_f32);
                    break;
                }

                case IR_ROTR:
                case IR_ROTL: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    int subop = (in->op == IR_ROTL) ? 0 : 1;
                    if (in->b.kind == OP_IMM_I) {
                        load_op_gpr(img, f, &in->a, dst_gpr);
                        uint8_t amt = (uint8_t)(in->b.imm_i & (is64 ? 63 : 31));
                        if (amt > 0) x_shift_ri(img, subop, is64, dst_gpr, amt);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    } else {
                        x_mov_rr64(img, R_R11, R_RCX);
                        load_op_gpr(img, f, &in->a, R_R10);
                        if (!(in->b.kind == OP_VREG && f->vregs[in->b.vreg].phys_reg == R_RCX)) {
                            load_op_gpr(img, f, &in->b, R_RCX);
                        }
                        x_shift_cl(img, subop, is64, R_R10);
                        x_mov_rr64(img, R_RCX, R_R11);
                        store_vreg_gpr(img, f, in->dst, R_R10);
                    }
                    break;
                }

                case IR_BSWAP: {
                    int bits = type_int_bits(in->ty);
                    load_op_gpr(img, f, &in->a, dst_gpr);
                    if (bits == 16) {
                        x_rol16_8(img, dst_gpr);
                        x_movzx_r16(img, dst_gpr, dst_gpr);
                    } else {
                        x_bswap(img, bits == 64, dst_gpr);
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_FMA:
                case IR_FMSUB:
                case IR_FNMADD:
                case IR_FNMSUB: {
                    bool is_f32 = (in->ty->kind == TY_F32);
                    uint8_t op = (in->op == IR_FMA) ? 0xB9 :
                                 (in->op == IR_FMSUB) ? 0xBB :
                                 (in->op == IR_FNMADD) ? 0xBD : 0xBF;
                    emit_scalar_fma(img, f, op, is_f32, dst_xmm, &in->a, &in->b, &in->c);
                    store_vreg_xmm(img, f, in->dst, dst_xmm, is_f32);
                    break;
                }

                case IR_FNEG: {
                    bool is_f32 = (in->ty->kind == TY_F32);
                    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                    if (is_f32) {
                        x_movd_gx(img, R_R10, xa);
                        x_btc32_imm(img, R_R10, 31);
                        x_movd_xg(img, dst_xmm, R_R10);
                    } else {
                        x_movq_gx(img, R_R10, xa);
                        x_btc64_imm(img, R_R10, 63);
                        x_movq_xg(img, dst_xmm, R_R10);
                    }
                    store_vreg_xmm(img, f, in->dst, dst_xmm, is_f32);
                    break;
                }

                case IR_ICMP: {
                    emit_icmp_flags(img, f, in);
                    x_setcc(img, icmp_to_cc(in->icmp_pred), dst_gpr);
                    x_movzx_r8(img, dst_gpr, dst_gpr);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_FCMP: {
                    emit_fcmp_result(img, f, in, dst_gpr);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_SELECT: {
                    if (type_is_float(in->ty)) {
                        bool is_f32 = (in->ty->kind == TY_F32);
                        int rc = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_test_ri8(img, rc, 1);
                        uint32_t j_f = x_jcc32(img, CC_E);
                        load_op_xmm(img, f, &in->b, dst_xmm);
                        uint32_t j_end = x_jmp32(img);
                        x_patch_rel32(img, j_f, img->text_len);
                        load_op_xmm(img, f, &in->c, dst_xmm);
                        x_patch_rel32(img, j_end, img->text_len);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, is_f32);
                    } else if (dst_gpr == R_R10) {
                        /* Spilled destination: branch cleanly so scratch R10 never aliases */
                        int rc = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_test_ri8(img, rc, 1);
                        uint32_t j_f = x_jcc32(img, CC_E);
                        load_op_gpr(img, f, &in->b, R_R10);
                        uint32_t j_end = x_jmp32(img);
                        x_patch_rel32(img, j_f, img->text_len);
                        load_op_gpr(img, f, &in->c, R_R10);
                        x_patch_rel32(img, j_end, img->text_len);
                        store_vreg_gpr(img, f, in->dst, R_R10);
                    } else {
                        /* Branchless cmovnz! */
                        int rc = get_gpr_or_load(img, f, &in->a, R_R10);
                        if (rc == dst_gpr) { x_mov_rr64(img, R_R10, rc); rc = R_R10; }
                        int rt = get_gpr_or_load(img, f, &in->b, R_R11);
                        if (rt == dst_gpr) { x_mov_rr64(img, R_R11, rt); rt = R_R11; }
                        load_op_gpr(img, f, &in->c, dst_gpr);
                        x_test_ri8(img, rc, 1);
                        x_cmovcc64(img, CC_NE, dst_gpr, rt);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    }
                    break;
                }

                /* Casts & Conversions */
                case IR_TRUNC: {
                    load_op_gpr(img, f, &in->a, dst_gpr);
                    switch (in->ty->kind) {
                        case TY_I1:  x_alu_ri(img, 4, false, dst_gpr, 1); break;
                        case TY_I8:  x_movzx_r8(img, dst_gpr, dst_gpr); break;
                        case TY_I16: x_movzx_r16(img, dst_gpr, dst_gpr); break;
                        case TY_I32: x_mov_rr32(img, dst_gpr, dst_gpr); break;
                        default: break;
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_ZEXT: {
                    int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                    switch (in->a.ty ? in->a.ty->kind : TY_I64) {
                        case TY_I1:
                            x_mov_rr32(img, dst_gpr, ra);
                            x_alu_ri(img, 4, false, dst_gpr, 1);
                            break;
                        case TY_I8:  x_movzx_r8(img, dst_gpr, ra); break;
                        case TY_I16: x_movzx_r16(img, dst_gpr, ra); break;
                        case TY_I32: x_mov_rr32(img, dst_gpr, ra); break;
                        default:     x_mov_rr64(img, dst_gpr, ra); break;
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_SEXT: {
                    int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                    switch (in->a.ty ? in->a.ty->kind : TY_I64) {
                        case TY_I1:
                            x_mov_rr32(img, dst_gpr, ra);
                            x_alu_ri(img, 4, false, dst_gpr, 1);
                            x_neg(img, true, dst_gpr);
                            break;
                        case TY_I8:  x_movsx_r8_64(img, dst_gpr, ra); break;
                        case TY_I16: x_movsx_r16_64(img, dst_gpr, ra); break;
                        case TY_I32: x_movsxd(img, dst_gpr, ra); break;
                        default:     x_mov_rr64(img, dst_gpr, ra); break;
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_FPTRUNC: {
                    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                    x_sse_rr(img, 0xF2, 0x5A, dst_xmm, xa); /* cvtsd2ss */
                    store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                    break;
                }

                case IR_FPEXT: {
                    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                    x_sse_rr(img, 0xF3, 0x5A, dst_xmm, xa); /* cvtss2sd */
                    store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                    break;
                }

                case IR_FPTOSI: {
                    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                    bool src_f32 = (in->a.ty && in->a.ty->kind == TY_F32);
                    bool is64 = (type_int_bits(in->ty) == 64);
                    if (src_f32) x_cvttss2si(img, dst_gpr, xa, is64);
                    else x_cvttsd2si(img, dst_gpr, xa, is64);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_FPTOUI: {
                    int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                    bool src_f32 = (in->a.ty && in->a.ty->kind == TY_F32);
                    if (type_int_bits(in->ty) < 64) {
                        if (src_f32) x_cvttss2si(img, dst_gpr, xa, true);
                        else x_cvttsd2si(img, dst_gpr, xa, true);
                    } else {
                        /* Handle >= 2^63 cleanly */
                        if (src_f32) x_sse_rr(img, 0xF3, 0x5A, img->tmp_xmm[0], xa);
                        else x_movsd_rr(img, img->tmp_xmm[0], xa);
                        x_mov_ri64(img, R_R10, 0x43E0000000000000LL); /* 2^63 */
                        x_movq_xg(img, img->tmp_xmm[1], R_R10);
                        x_ucomisd(img, img->tmp_xmm[0], img->tmp_xmm[1]);
                        uint32_t j_big = x_jcc32(img, CC_AE);
                        x_cvttsd2si(img, dst_gpr, img->tmp_xmm[0], true);
                        uint32_t j_done = x_jmp32(img);
                        x_patch_rel32(img, j_big, img->text_len);
                        x_sse_rr(img, 0xF2, 0x5C, img->tmp_xmm[0], img->tmp_xmm[1]); /* subsd */
                        x_cvttsd2si(img, dst_gpr, img->tmp_xmm[0], true);
                        x_bts64_imm(img, dst_gpr, 63);
                        x_patch_rel32(img, j_done, img->text_len);
                    }
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                case IR_SITOFP: {
                    int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                    TypeKind sk = in->a.ty ? in->a.ty->kind : TY_I64;
                    if (sk == TY_I8) { x_movsx_r8_64(img, R_R10, ra); ra = R_R10; }
                    else if (sk == TY_I16) { x_movsx_r16_64(img, R_R10, ra); ra = R_R10; }
                    else if (sk == TY_I32) { x_movsxd(img, R_R10, ra); ra = R_R10; }
                    if (in->ty->kind == TY_F32) x_cvtsi2ss(img, dst_xmm, ra, true);
                    else x_cvtsi2sd(img, dst_xmm, ra, true);
                    store_vreg_xmm(img, f, in->dst, dst_xmm, in->ty->kind == TY_F32);
                    break;
                }

                case IR_UITOFP: {
                    int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                    TypeKind sk = in->a.ty ? in->a.ty->kind : TY_I64;
                    if (sk == TY_I8) { x_movzx_r8(img, R_R10, ra); ra = R_R10; }
                    else if (sk == TY_I16) { x_movzx_r16(img, R_R10, ra); ra = R_R10; }
                    else if (sk == TY_I32) { x_mov_rr32(img, R_R10, ra); ra = R_R10; }
                    if (sk != TY_I64) {
                        if (in->ty->kind == TY_F32) x_cvtsi2ss(img, dst_xmm, ra, true);
                        else x_cvtsi2sd(img, dst_xmm, ra, true);
                    } else {
                        x_mov_rr64(img, R_R10, ra);
                        x_test_rr(img, true, R_R10, R_R10);
                        uint32_t j_neg = x_jcc32(img, CC_S);
                        if (in->ty->kind == TY_F32) x_cvtsi2ss(img, dst_xmm, R_R10, true);
                        else x_cvtsi2sd(img, dst_xmm, R_R10, true);
                        uint32_t j_done = x_jmp32(img);
                        x_patch_rel32(img, j_neg, img->text_len);
                        x_mov_rr64(img, R_R11, R_R10);
                        x_shift_ri(img, 5, true, R_R10, 1); /* shr 1 */
                        x_alu_ri(img, 4, true, R_R11, 1);   /* and 1 */
                        x_alu_rr(img, 0x09, true, R_R10, R_R11); /* or */
                        if (in->ty->kind == TY_F32) {
                            x_cvtsi2ss(img, dst_xmm, R_R10, true);
                            x_sse_rr(img, 0xF3, 0x58, dst_xmm, dst_xmm);
                        } else {
                            x_cvtsi2sd(img, dst_xmm, R_R10, true);
                            x_sse_rr(img, 0xF2, 0x58, dst_xmm, dst_xmm);
                        }
                        x_patch_rel32(img, j_done, img->text_len);
                    }
                    store_vreg_xmm(img, f, in->dst, dst_xmm, in->ty->kind == TY_F32);
                    break;
                }

                case IR_BITCAST: {
                    bool src_fp = type_is_float(in->a.ty);
                    bool dst_fp = type_is_float(in->ty);
                    if (src_fp && !dst_fp) {
                        int xa = get_xmm_or_load(img, f, &in->a, img->tmp_xmm[0]);
                        if (in->a.ty->kind == TY_F32) x_movd_gx(img, dst_gpr, xa);
                        else x_movq_gx(img, dst_gpr, xa);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    } else if (!src_fp && dst_fp) {
                        int ra = get_gpr_or_load(img, f, &in->a, R_R10);
                        if (in->ty->kind == TY_F32) x_movd_xg(img, dst_xmm, ra);
                        else x_movq_xg(img, dst_xmm, ra);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, in->ty->kind == TY_F32);
                    } else if (src_fp && dst_fp) {
                        load_op_xmm(img, f, &in->a, dst_xmm);
                        store_vreg_xmm(img, f, in->dst, dst_xmm, in->ty->kind == TY_F32);
                    } else {
                        load_op_gpr(img, f, &in->a, dst_gpr);
                        store_vreg_gpr(img, f, in->dst, dst_gpr);
                    }
                    break;
                }

                case IR_PTRTOINT:
                case IR_INTTOPTR: {
                    load_op_gpr(img, f, &in->a, dst_gpr);
                    store_vreg_gpr(img, f, in->dst, dst_gpr);
                    break;
                }

                /* Calls & Intrinsics */
                case IR_CALL: {
                    /* Inline native instructions for LLVM math intrinsics! */
                    if (in->callee_func_idx >= 0 && binds[in->callee_func_idx].kind == EXT_INTRINSIC) {
                        const char *cn = in->callee_name;
                        if (strcmp(cn, "llvm.assume") == 0) break;
                        if (strcmp(cn, "llvm.sqrt.f64") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            if (m->allow_avx) x_vsqrtsd(img, dst_xmm, xa);
                            else x_sqrtsd(img, dst_xmm, xa);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                            break;
                        }
                        if (strcmp(cn, "llvm.sqrt.f32") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            if (m->allow_avx) x_vsqrtss(img, dst_xmm, xa);
                            else x_sqrtss(img, dst_xmm, xa);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                            break;
                        }
                        if (m->allow_fma3 && (strcmp(cn, "llvm.fma.f64") == 0 || strcmp(cn, "llvm.fmuladd.f64") == 0)) {
                            emit_scalar_fma(img, f, 0xB9, false, dst_xmm,
                                            &in->call_args[0], &in->call_args[1], &in->call_args[2]);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                            break;
                        }
                        if (m->allow_fma3 && (strcmp(cn, "llvm.fma.f32") == 0 || strcmp(cn, "llvm.fmuladd.f32") == 0)) {
                            emit_scalar_fma(img, f, 0xB9, true, dst_xmm,
                                            &in->call_args[0], &in->call_args[1], &in->call_args[2]);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                            break;
                        }
                        if (strcmp(cn, "llvm.bswap.i16") == 0 || strcmp(cn, "llvm.bswap.i32") == 0 ||
                            strcmp(cn, "llvm.bswap.i64") == 0) {
                            int bits = (cn[12] == '1') ? 16 : (cn[12] == '3' ? 32 : 64);
                            load_op_gpr(img, f, &in->call_args[0], dst_gpr);
                            if (bits == 16) {
                                x_rol16_8(img, dst_gpr);
                                x_movzx_r16(img, dst_gpr, dst_gpr);
                            } else {
                                x_bswap(img, bits == 64, dst_gpr);
                            }
                            store_vreg_gpr(img, f, in->dst, dst_gpr);
                            break;
                        }
                        if (strcmp(cn, "llvm.fshr.i32") == 0 || strcmp(cn, "llvm.fshr.i64") == 0 ||
                            strcmp(cn, "llvm.fshl.i32") == 0 || strcmp(cn, "llvm.fshl.i64") == 0) {
                            bool is_r = (cn[8] == 'r');
                            bool is64 = (cn[11] == '6');
                            x_push(img, R_RAX);
                            x_push(img, R_RCX);
                            x_push(img, R_RDX);
                            /* For fshr(a,b,s): shrd b, a, cl; for fshl(a,b,s): shld a, b, cl */
                            const Operand *op_dst = is_r ? &in->call_args[1] : &in->call_args[0];
                            const Operand *op_src = is_r ? &in->call_args[0] : &in->call_args[1];
                            ParMove fm[3];
                            fm[0] = (ParMove){ false, false, R_RDX, 0, *op_dst, false };
                            fm[1] = (ParMove){ false, false, R_RAX, 0, *op_src, false };
                            fm[2] = (ParMove){ false, false, R_RCX, 0, in->call_args[2], false };
                            emit_parallel_moves(img, f, fm, 3);
                            if (is_r) x_shrd_cl(img, is64, R_RDX, R_RAX);
                            else x_shld_cl(img, is64, R_RDX, R_RAX);
                            x_mov_rr64(img, R_R10, R_RDX);
                            x_pop(img, R_RDX);
                            x_pop(img, R_RCX);
                            x_pop(img, R_RAX);
                            store_vreg_gpr(img, f, in->dst, R_R10);
                            break;
                        }
                        if (strcmp(cn, "llvm.ctlz.i32") == 0 || strcmp(cn, "llvm.ctlz.i64") == 0 ||
                            strcmp(cn, "llvm.cttz.i32") == 0 || strcmp(cn, "llvm.cttz.i64") == 0 ||
                            strcmp(cn, "llvm.ctpop.i32") == 0 || strcmp(cn, "llvm.ctpop.i64") == 0) {
                            bool is64 = (strstr(cn, ".i64") != NULL);
                            int ra = get_gpr_or_load(img, f, &in->call_args[0], R_R10);
                            if (cn[7] == 'l') x_lzcnt(img, is64, dst_gpr, ra);
                            else if (cn[7] == 't') x_tzcnt(img, is64, dst_gpr, ra);
                            else x_popcnt(img, is64, dst_gpr, ra);
                            store_vreg_gpr(img, f, in->dst, dst_gpr);
                            break;
                        }
                        if (strcmp(cn, "llvm.fabs.f64") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            x_movq_gx(img, R_R10, xa); x_btr64_imm(img, R_R10, 63); x_movq_xg(img, dst_xmm, R_R10);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                            break;
                        }
                        if (strcmp(cn, "llvm.fabs.f32") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            x_movd_gx(img, R_R10, xa); x_btr32_imm(img, R_R10, 31); x_movd_xg(img, dst_xmm, R_R10);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                            break;
                        }
                        if (m->allow_sse41 && (strcmp(cn, "llvm.floor.f64") == 0 || strcmp(cn, "llvm.ceil.f64") == 0 || strcmp(cn, "llvm.trunc.f64") == 0)) {
                            uint8_t mode = (cn[5] == 'f') ? 0x09 : (cn[5] == 'c' ? 0x0A : 0x0B);
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            x_roundsd(img, dst_xmm, xa, mode);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                            break;
                        }
                        if (m->allow_sse41 && (strcmp(cn, "llvm.floor.f32") == 0 || strcmp(cn, "llvm.ceil.f32") == 0 || strcmp(cn, "llvm.trunc.f32") == 0)) {
                            uint8_t mode = (cn[5] == 'f') ? 0x09 : (cn[5] == 'c' ? 0x0A : 0x0B);
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            x_roundss(img, dst_xmm, xa, mode);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                            break;
                        }
                        if (strcmp(cn, "llvm.copysign.f64") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            int xb = get_xmm_or_load(img, f, &in->call_args[1], img->tmp_xmm[1]);
                            x_movq_gx(img, R_R10, xa); x_btr64_imm(img, R_R10, 63);
                            x_movq_gx(img, R_R11, xb);
                            x_shift_ri(img, 5, true, R_R11, 63); x_shift_ri(img, 4, true, R_R11, 63);
                            x_alu_rr(img, 0x09, true, R_R10, R_R11);
                            x_movq_xg(img, dst_xmm, R_R10);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, false);
                            break;
                        }
                        if (strcmp(cn, "llvm.copysign.f32") == 0) {
                            int xa = get_xmm_or_load(img, f, &in->call_args[0], img->tmp_xmm[0]);
                            int xb = get_xmm_or_load(img, f, &in->call_args[1], img->tmp_xmm[1]);
                            x_movd_gx(img, R_R10, xa); x_btr32_imm(img, R_R10, 31);
                            x_movd_gx(img, R_R11, xb);
                            x_shift_ri(img, 5, false, R_R11, 31); x_shift_ri(img, 4, false, R_R11, 31);
                            x_alu_rr(img, 0x09, false, R_R10, R_R11);
                            x_movd_xg(img, dst_xmm, R_R10);
                            store_vreg_xmm(img, f, in->dst, dst_xmm, true);
                            break;
                        }
                        /* Checked overflow arithmetic intrinsics: returns { i64/i32 result, i1 overflow } */
                        if (strstr(cn, ".with.overflow.") != NULL) {
                            bool is64 = (strstr(cn, ".i64") != NULL);
                            bool is_signed = (cn[5] == 's');
                            char kind_ch = cn[6]; /* 'a'dd, 's'ub, 'm'ul */
                            if (kind_ch == 'm' && !is_signed) {
                                /* Unsigned mul: use RAX/RDX mul while preserving caller regs via stack */
                                x_push(img, R_RAX);
                                x_push(img, R_RDX);
                                load_op_gpr(img, f, &in->call_args[0], R_R10);
                                load_op_gpr(img, f, &in->call_args[1], R_R11);
                                x_mov_rr64(img, R_RAX, R_R10);
                                emit_rex(img, is64 ? 1 : 0, 0, 0, R_R11, false);
                                emit8(img, 0xF7); emit_modrm_rr(img, 4, R_R11); /* mul r11 */
                                x_setcc(img, CC_O, R_R11);
                                x_movzx_r8(img, R_R11, R_R11);
                                x_mov_rr64(img, R_R10, R_RAX);
                                x_pop(img, R_RDX);
                                x_pop(img, R_RAX);
                            } else {
                                load_op_gpr(img, f, &in->call_args[0], R_R10);
                                if (kind_ch == 'a' && in->call_args[1].kind == OP_IMM_I &&
                                    in->call_args[1].imm_i >= -2147483648LL && in->call_args[1].imm_i <= 0x7FFFFFFFLL) {
                                    x_alu_ri(img, 0, is64, R_R10, (int32_t)in->call_args[1].imm_i);
                                } else if (kind_ch == 's' && in->call_args[1].kind == OP_IMM_I &&
                                           in->call_args[1].imm_i >= -2147483648LL && in->call_args[1].imm_i <= 0x7FFFFFFFLL) {
                                    x_alu_ri(img, 5, is64, R_R10, (int32_t)in->call_args[1].imm_i);
                                } else {
                                    int rb = get_gpr_or_load(img, f, &in->call_args[1], R_R11);
                                    if (kind_ch == 'a') x_alu_rr(img, 0x01, is64, R_R10, rb);
                                    else if (kind_ch == 's') x_alu_rr(img, 0x29, is64, R_R10, rb);
                                    else x_imul_rr(img, is64, R_R10, rb);
                                }
                                x_setcc(img, is_signed ? CC_O : CC_B, R_R11);
                                x_movzx_r8(img, R_R11, R_R11);
                            }
                            store_vreg_gpr(img, f, in->dst, R_R10);
                            if (in->call_nresults >= 2) {
                                store_vreg_gpr(img, f, in->call_dsts[1], R_R11);
                            }
                            break;
                        }
                        /* Fall through for round/fma/memset/memcpy via ucrtbase IAT! */
                    }

                    /* Write stack arguments before changing any argument registers.
                     * SysV may exhaust either bank first. Stack slots remain in
                     * source order even if later arguments still fit registers. */
                    uint32_t nargs = in->call_nargs;
                    if (nargs > 3 && in->callee_name &&
                        (!strcmp(in->callee_name, "llvm.memset.p0.i64") ||
                         !strcmp(in->callee_name, "llvm.memcpy.p0.p0.i64"))) {
                        nargs = 3; /* drop LLVM volatile flag */
                    }
                    ArgCursor cursor = arg_cursor(m->target);
                    ParMove moves[MAX_ARG_REGS + 1];
                    int nmoves = 0;
                    for (uint32_t k = 0; k < nargs; k++) {
                        const Operand *arg = &in->call_args[k];
                        ArgLocation loc = next_arg(&cursor, arg->ty);
                        bool fp = type_is_float(arg->ty);
                        bool single = fp && arg->ty->kind == TY_F32;
                        if (loc.reg >= 0) {
                            moves[nmoves++] = (ParMove){fp, single, loc.reg, 0, *arg, false};
                        } else if (fp) {
                            int xr = get_xmm_or_load(img, f, arg, img->tmp_xmm[0]);
                            if (single) x_store_ss(img, R_RSP, loc.stack_off, xr);
                            else x_store_sd(img, R_RSP, loc.stack_off, xr);
                        } else {
                            int rr = get_gpr_or_load(img, f, arg, R_R10);
                            x_store64(img, R_RSP, loc.stack_off, rr);
                        }
                    }
                    int indirect = R_RAX;
                    if (in->callee_func_idx < 0)
                        moves[nmoves++] = (ParMove){false, false, indirect, 0, in->callee_ptr, false};
                    if (nmoves) emit_parallel_moves(img, f, moves, nmoves);

                    bool is_va = in->call_is_vararg ||
                                 (in->callee_func_idx >= 0 && m->funcs[in->callee_func_idx].is_vararg);
                    if (is_va && win) {
                        ArgCursor mirror = arg_cursor(TARGET_WIN64);
                        for (uint32_t k = 0; k < nargs && k < 4; k++) {
                            int reg = next_arg(&mirror, m->ty_i64).reg;
                            if (type_is_float(in->call_args[k].ty)) x_movq_gx(img, reg, (int)k);
                        }
                    } else if (is_va) {
                        /* R11 is free after the move resolver. Protect an indirect
                         * target from the SysV AL vector argument count. */
                        if (in->callee_func_idx < 0) {
                            indirect = R_R11;
                            x_mov_rr64(img, indirect, R_RAX);
                        }
                        x_mov_ri32(img, R_RAX, (int32_t)cursor.fp);
                    }

                    /* Stage 3: Emit call */
                    if (in->callee_func_idx >= 0) {
                        const ExtBinding *eb = &binds[in->callee_func_idx];
                        if (eb->kind == EXT_DEFINED) {
                            x_call_func(img, in->callee_func_idx);
                        } else if (eb->kind == EXT_IMPORT || eb->kind == EXT_INTRINSIC) {
                            if (win) {
                                x_call_iat(img, eb->import_idx);
                            } else {
                                emit8(img, 0xE8);
                                uint32_t off = img->text_len;
                                emit32(img, 0);
                                add_creloc(img, off, img->text_len, CRELOC_IMPORT, eb->import_idx, 0);
                            }
                        } else {
                            /* Relative call to embedded runtime stub */
                            emit8(img, 0xE8);
                            uint32_t coff = img->text_len;
                            emit32(img, 0);
                            x_patch_rel32(img, coff, eb->stub_off);
                        }
                    } else {
                        x_call_reg(img, indirect);
                    }

                    /* Stage 4: Capture return value(s) */
                    if (win && in->call_nresults == 2) {
                        x_mov_rr64(img, R_R11, R_RDX);
                        store_vreg_gpr(img, f, in->dst, R_RAX);
                        store_vreg_gpr(img, f, in->call_dsts[1], R_R11);
                    } else if (in->call_nresults) {
                        RegInputs results = {0};
                        int gp = 0, fp = 0;
                        for (uint32_t k = 0; k < in->call_nresults; k++) {
                            const VRegInfo *dst = &f->vregs[in->call_dsts[k]];
                            add_input(&results, dst, result_reg(dst->is_fp, &gp, &fp));
                        }
                        emit_inputs(img, &results);
                    } else if (in->dst >= 0 && in->ty && in->ty->kind != TY_VOID) {
                        if (type_is_float(in->ty)) {
                            store_vreg_xmm(img, f, in->dst, 0, in->ty->kind == TY_F32);
                        } else {
                            store_vreg_gpr(img, f, in->dst, R_RAX);
                        }
                    }
                    break;
                }

                /* Terminators */
                case IR_RET: {
                    if (in->call_nargs) {
                        ParMove moves[MAX_RESULT_REGS];
                        int gp = 0, fp = 0;
                        for (uint32_t k = 0; k < in->call_nargs; k++) {
                            Operand value = in->call_args[k];
                            bool is_fp = type_is_float(value.ty);
                            int reg = result_reg(is_fp, &gp, &fp);
                            moves[k] = (ParMove){is_fp, value.ty->kind == TY_F32, reg, 0, value, false};
                        }
                        emit_parallel_moves(img, f, moves, (int)in->call_nargs);
                    } else if (in->ty && in->ty->kind != TY_VOID && in->a.kind != OP_NONE) {
                        if (type_is_float(in->ty)) load_op_xmm(img, f, &in->a, 0);
                        else load_op_gpr(img, f, &in->a, R_RAX);
                    }
                    emit_epilogue(img, f, saved_gprs, ngpr, saved_xmms, nxmm);
                    break;
                }

                case IR_BR: {
                    emit_phi_edge_moves(img, f, bb->id, in->br_true);
                    /* Fallthrough optimization: skip jmp if target is the very next block! */
                    if ((uint32_t)in->br_true != bi + 1) {
                        uint32_t off = x_jmp32(img);
                        ADD_BR_PATCH(off, in->br_true);
                    }
                    break;
                }

                case IR_CONDBR: {
                    /* Note: critical edges were split, so neither branch target can have multi-pred PHIs */
                    int cc;
                    if (fused_icmp) {
                        emit_icmp_flags(img, f, fused_icmp);
                        cc = icmp_to_cc(fused_icmp->icmp_pred);
                    } else if (fused_ovf) {
                        const char *cn = fused_ovf->callee_name;
                        bool is64 = (strstr(cn, ".i64") != NULL);
                        bool is_signed = (cn[5] == 's');
                        char kind_ch = cn[6];
                        int odst = (fused_ovf->dst >= 0 && !f->vregs[fused_ovf->dst].is_fp &&
                                    f->vregs[fused_ovf->dst].phys_reg >= 0)
                                       ? f->vregs[fused_ovf->dst].phys_reg : R_R10;
                        if (kind_ch == 'a' && fused_ovf->call_args[1].kind == OP_IMM_I &&
                            fused_ovf->call_args[1].imm_i >= -2147483648LL && fused_ovf->call_args[1].imm_i <= 0x7FFFFFFFLL) {
                            load_op_gpr(img, f, &fused_ovf->call_args[0], odst);
                            x_alu_ri(img, 0, is64, odst, (int32_t)fused_ovf->call_args[1].imm_i);
                        } else if (kind_ch == 's' && fused_ovf->call_args[1].kind == OP_IMM_I &&
                                   fused_ovf->call_args[1].imm_i >= -2147483648LL && fused_ovf->call_args[1].imm_i <= 0x7FFFFFFFLL) {
                            load_op_gpr(img, f, &fused_ovf->call_args[0], odst);
                            x_alu_ri(img, 5, is64, odst, (int32_t)fused_ovf->call_args[1].imm_i);
                        } else {
                            int rb = get_gpr_or_load(img, f, &fused_ovf->call_args[1], R_R11);
                            bool comm = (kind_ch == 'a' || kind_ch == 'm');
                            if (comm && rb == odst) {
                                int ra = get_gpr_or_load(img, f, &fused_ovf->call_args[0], R_R11);
                                if (kind_ch == 'a') x_alu_rr(img, 0x01, is64, odst, ra);
                                else x_imul_rr(img, is64, odst, ra);
                            } else {
                                if (rb == odst) {
                                    x_mov_rr64(img, R_R11, rb);
                                    rb = R_R11;
                                }
                                load_op_gpr(img, f, &fused_ovf->call_args[0], odst);
                                if (kind_ch == 'a') x_alu_rr(img, 0x01, is64, odst, rb);
                                else if (kind_ch == 's') x_alu_rr(img, 0x29, is64, odst, rb);
                                else x_imul_rr(img, is64, odst, rb);
                            }
                        }
                        /* MOV never modifies OF/CF flags! */
                        if (odst == R_R10) store_vreg_gpr(img, f, fused_ovf->dst, R_R10);
                        cc = is_signed ? CC_O : CC_B;
                    } else {
                        int rc = get_gpr_or_load(img, f, &in->a, R_R10);
                        x_test_ri8(img, rc, 1);
                        cc = CC_NE;
                    }
                    /* If true branch is next block, invert cc and jump to false branch! */
                    if ((uint32_t)in->br_true == bi + 1) {
                        uint32_t jf = x_jcc32(img, cc ^ 1);
                        ADD_BR_PATCH(jf, in->br_false);
                    } else if ((uint32_t)in->br_false == bi + 1) {
                        uint32_t jt = x_jcc32(img, cc);
                        ADD_BR_PATCH(jt, in->br_true);
                    } else {
                        uint32_t jt = x_jcc32(img, cc);
                        ADD_BR_PATCH(jt, in->br_true);
                        uint32_t jf = x_jmp32(img);
                        ADD_BR_PATCH(jf, in->br_false);
                    }
                    break;
                }

                case IR_SWITCH: {
                    bool is64 = (type_int_bits(in->ty) == 64);
                    int rv = get_gpr_or_load(img, f, &in->a, R_R10);
                    for (uint32_t c = 0; c < in->sw_ncases; c++) {
                        int64_t cv = in->sw_cases[c].val;
                        if (cv >= -2147483648LL && cv <= 0x7FFFFFFFLL) {
                            x_cmp_ri(img, is64, rv, (int32_t)cv);
                        } else {
                            x_mov_ri64(img, R_R11, cv);
                            x_alu_rr(img, 0x39, is64, rv, R_R11);
                        }
                        uint32_t je = x_jcc32(img, CC_E);
                        ADD_BR_PATCH(je, in->sw_cases[c].block_id);
                    }
                    if ((uint32_t)in->br_true != bi + 1) {
                        uint32_t jd = x_jmp32(img);
                        ADD_BR_PATCH(jd, in->br_true);
                    }
                    break;
                }

                case IR_VEC_LOOP_F64:
                    emit_vec_loop_f64(img, f, in);
                    break;

                case IR_UNREACHABLE:
                    x_ud2(img);
                    break;

                default:
                    free(vreg_uses);
                    free(patches);
                    ir_set_error(&m->err, in->line, "function '@%s': unhandled IR opcode %d in x86-64 codegen", f->name, (int)in->op);
                    return false;
            }
        }
    }

    /* Patch all intra-function branch targets */
    for (uint32_t i = 0; i < npatches; i++) {
        x_patch_rel32(img, patches[i].rel_off, f->blocks[patches[i].target_bb]->code_offset);
    }
    free(vreg_uses);
    free(patches);
    #undef ADD_BR_PATCH

    f->code_end = img->text_len;
    if (win) {
        f->unwind_info_off = add_unwind_info(img, prolog_sz, ucodes, unc);
        add_pdata_entry(img, prolog_base, f->code_end, f->unwind_info_off);
    }
    return true;
}

/* ============================================================================
 * PE32+ Entry Stub (`_start`)
 * ============================================================================ */

static void emit_start_entry(IrModule *m, CompiledImage *img) {
    emit_align_text(img, 16);
    uint32_t start = img->text_len;
    img->entry_start_off = start;

    int32_t imp_exit = add_import(img, DLL_KERNEL32, "ExitProcess");

    /* sub rsp, 56 (16-byte align + 32B shadow + saved exit code at [rsp+40]) */
    x_sub_ri64(img, R_RSP, 56);
    uint8_t psz = (uint8_t)(img->text_len - start);
    x_xor_rr32(img, R_RCX, R_RCX); /* argc = 0 */
    x_xor_rr32(img, R_RDX, R_RDX); /* argv = NULL */
    x_call_func(img, m->main_func_idx);
    x_store32(img, R_RSP, 40, R_RAX);
    if (img->uses_ucrt) {
        int32_t imp_fl = add_import(img, DLL_UCRTBASE, "fflush");
        x_xor_rr32(img, R_RCX, R_RCX);
        x_call_iat(img, imp_fl);
    }
    x_load32(img, R_RCX, R_RSP, 40);
    x_call_iat(img, imp_exit);
    x_ud2(img);
    record_simple_unwind(img, start, img->text_len, psz, 56, NULL, 0);
}

/* ============================================================================
 * Module x86-64 Emission Entry Point
 * ============================================================================ */

bool x64_emit_module(IrModule *m, CompiledImage *img) {
    ExtBinding *binds = (ExtBinding *)calloc(m->nfuncs ? m->nfuncs : 1, sizeof(ExtBinding));
    if (!classify_externals(m, img, binds)) {
        free(binds);
        return false;
    }

    /* Check if any reachable global is writable */
    img->has_writable_data = false;
    for (uint32_t i = 0; i < m->nglobals; i++) {
        if (m->globals[i].reachable && !m->globals[i].is_const) {
            img->has_writable_data = true;
            break;
        }
    }

    bool win = m->target == TARGET_WIN64;
    img->tmp_xmm[0] = win ? 4 : 14;
    img->tmp_xmm[1] = win ? 5 : 15;
    if (win) {
        emit_runtime_stubs(m, img, binds);
        emit_start_entry(m, img);
    }

    /* 3. Regalloc + emit all reachable defined functions */
    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->reachable || !f->is_defined) continue;
        if (!ir_regalloc_function(m, f)) {
            free(binds);
            return false;
        }
        if (!emit_function(m, img, f, binds)) {
            free(binds);
            return false;
        }
    }

    if (m->main_func_idx >= 0) img->entry_main_off = m->funcs[m->main_func_idx].code_start;
    free(binds);
    if (!win) return true; /* ELF and the Linux JIT consume all fixups. */

    /* 4. Resolve intra-.text CRELOC_FUNC relocations immediately! */
    for (uint32_t i = 0; i < img->ncrelocs; i++) {
        if (img->crelocs[i].kind == CRELOC_FUNC) {
            int32_t fidx = img->crelocs[i].target_idx;
            uint32_t target = m->funcs[fidx].code_start + (uint32_t)img->crelocs[i].addend;
            int32_t disp = (int32_t)(target - img->crelocs[i].next_ip_off);
            memcpy(img->text + img->crelocs[i].text_off, &disp, 4);
        }
    }

    return true;
}
