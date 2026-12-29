#include "ir.h"

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PE_FILE_ALIGN 0x200u
#define PE_SECT_ALIGN 0x1000u
#define PE_TEXT_RVA   0x1000u
#define PE_IMAGE_BASE 0x140000000ULL

static inline uint32_t align_u32(uint32_t v, uint32_t a) {
    return (v + (a - 1u)) & ~(a - 1u);
}

static const char *const DLL_NAMES[DLL_MAX] = {
    "kernel32.dll",
    "ucrtbase.dll",
    "thea_runtime_win.dll"
};

/* ============================================================================
 * Portable PE32+ Header Structs (exact Windows WinNT layout)
 * ============================================================================ */

#ifndef _WIN32
/* Allow syntax checking on macOS/Linux while full Win32 API runs on Windows */
#pragma pack(push, 1)
typedef struct {
    uint16_t e_magic; uint16_t e_cblp; uint16_t e_cp; uint16_t e_crlc;
    uint16_t e_cparhdr; uint16_t e_minalloc; uint16_t e_maxalloc; uint16_t e_ss;
    uint16_t e_sp; uint16_t e_csum; uint16_t e_ip; uint16_t e_cs;
    uint16_t e_lfarlc; uint16_t e_ovno; uint16_t e_res[4]; uint16_t e_oemid;
    uint16_t e_oeminfo; uint16_t e_res2[10]; int32_t e_lfanew;
} IMAGE_DOS_HEADER;
typedef struct { uint32_t VirtualAddress; uint32_t Size; } IMAGE_DATA_DIRECTORY;
typedef struct {
    uint16_t Machine; uint16_t NumberOfSections; uint32_t TimeDateStamp;
    uint32_t PointerToSymbolTable; uint32_t NumberOfSymbols;
    uint16_t SizeOfOptionalHeader; uint16_t Characteristics;
} IMAGE_FILE_HEADER;
typedef struct {
    uint16_t Magic; uint8_t MajorLinkerVersion; uint8_t MinorLinkerVersion;
    uint32_t SizeOfCode; uint32_t SizeOfInitializedData; uint32_t SizeOfUninitializedData;
    uint32_t AddressOfEntryPoint; uint32_t BaseOfCode; uint64_t ImageBase;
    uint32_t SectionAlignment; uint32_t FileAlignment;
    uint16_t MajorOperatingSystemVersion; uint16_t MinorOperatingSystemVersion;
    uint16_t MajorImageVersion; uint16_t MinorImageVersion;
    uint16_t MajorSubsystemVersion; uint16_t MinorSubsystemVersion;
    uint32_t Win32VersionValue; uint32_t SizeOfImage; uint32_t SizeOfHeaders;
    uint32_t CheckSum; uint16_t Subsystem; uint16_t DllCharacteristics;
    uint64_t SizeOfStackReserve; uint64_t SizeOfStackCommit;
    uint64_t SizeOfHeapReserve; uint64_t SizeOfHeapCommit;
    uint32_t LoaderFlags; uint32_t NumberOfRvaAndSizes;
    IMAGE_DATA_DIRECTORY DataDirectory[16];
} IMAGE_OPTIONAL_HEADER64;
typedef struct {
    uint32_t Signature;
    IMAGE_FILE_HEADER FileHeader;
    IMAGE_OPTIONAL_HEADER64 OptionalHeader;
} IMAGE_NT_HEADERS64;
typedef struct {
    uint8_t Name[8];
    union { uint32_t PhysicalAddress; uint32_t VirtualSize; } Misc;
    uint32_t VirtualAddress; uint32_t SizeOfRawData; uint32_t PointerToRawData;
    uint32_t PointerToRelocations; uint32_t PointerToLinenumbers;
    uint16_t NumberOfRelocations; uint16_t NumberOfLinenumbers; uint32_t Characteristics;
} IMAGE_SECTION_HEADER;
typedef struct {
    uint32_t OriginalFirstThunk; uint32_t TimeDateStamp; uint32_t ForwarderChain;
    uint32_t Name; uint32_t FirstThunk;
} IMAGE_IMPORT_DESCRIPTOR;
typedef struct { uint32_t VirtualAddress; uint32_t SizeOfBlock; } IMAGE_BASE_RELOCATION;
typedef struct { uint32_t BeginAddress; uint32_t EndAddress; uint32_t UnwindData; } RUNTIME_FUNCTION;
#pragma pack(pop)
#define IMAGE_DOS_SIGNATURE 0x5A4D
#define IMAGE_NT_SIGNATURE  0x00004550
#define IMAGE_FILE_MACHINE_AMD64 0x8664
#define IMAGE_FILE_EXECUTABLE_IMAGE 0x0002
#define IMAGE_FILE_LARGE_ADDRESS_AWARE 0x0020
#define IMAGE_NT_OPTIONAL_HDR64_MAGIC 0x20B
#define IMAGE_SUBSYSTEM_WINDOWS_CUI 3
#define IMAGE_DLLCHARACTERISTICS_HIGH_ENTROPY_VA 0x0020
#define IMAGE_DLLCHARACTERISTICS_DYNAMIC_BASE 0x0040
#define IMAGE_DLLCHARACTERISTICS_NX_COMPAT 0x0100
#define IMAGE_NUMBEROF_DIRECTORY_ENTRIES 16
#define IMAGE_DIRECTORY_ENTRY_IMPORT 1
#define IMAGE_DIRECTORY_ENTRY_EXCEPTION 3
#define IMAGE_DIRECTORY_ENTRY_BASERELOC 5
#define IMAGE_DIRECTORY_ENTRY_IAT 12
#define IMAGE_SCN_CNT_CODE 0x00000020
#define IMAGE_SCN_CNT_INITIALIZED_DATA 0x00000040
#define IMAGE_SCN_MEM_EXECUTE 0x20000000
#define IMAGE_SCN_MEM_READ 0x40000000
#define IMAGE_SCN_MEM_WRITE 0x80000000
#define IMAGE_REL_BASED_DIR64 10
#endif

/* ============================================================================
 * Shared Virtual Image Layout (Used by Both PE32+ Writer & VirtualAlloc JIT)
 * ============================================================================ */

typedef struct PtrRelocEntry {
    uint32_t loc_rva;
    uint32_t target_rva;
} PtrRelocEntry;

static int cmp_u32_reloc(const void *a, const void *b) {
    const PtrRelocEntry *ra = (const PtrRelocEntry *)a;
    const PtrRelocEntry *rb = (const PtrRelocEntry *)b;
    if (ra->loc_rva != rb->loc_rva) return (ra->loc_rva < rb->loc_rva) ? -1 : 1;
    return 0;
}

static int cmp_u64_page(const void *a, const void *b) {
    uint64_t va = *(const uint64_t *)a;
    uint64_t vb = *(const uint64_t *)b;
    return (va < vb) ? -1 : (va > vb ? 1 : 0);
}

static int cmp_pdata(const void *a, const void *b) {
    const UnwindFuncEntry *ea = (const UnwindFuncEntry *)a;
    const UnwindFuncEntry *eb = (const UnwindFuncEntry *)b;
    if (ea->begin_off != eb->begin_off) return (ea->begin_off < eb->begin_off) ? -1 : 1;
    return 0;
}

typedef struct BuiltLayout {
    uint32_t text_rva;
    uint32_t text_vsize;

    uint32_t rdata_rva;
    uint32_t rdata_vsize;
    uint8_t *rdata_buf;

    bool has_data;
    uint32_t data_rva;
    uint32_t data_vsize;
    uint8_t *data_buf;

    uint32_t pdata_rva;
    uint32_t pdata_vsize;
    RUNTIME_FUNCTION *pdata_buf;

    uint32_t iat_size;
    uint32_t imp_dir_rva;
    uint32_t imp_dir_size;
    uint32_t reloc_dir_rva;
    uint32_t reloc_dir_size;
    uint32_t roblob_off;
    uint32_t unwind_off;

    uint32_t size_of_image;

    PtrRelocEntry *ptr_relocs;
    uint32_t nptr_relocs;
} BuiltLayout;

static void built_layout_free(BuiltLayout *L) {
    free(L->rdata_buf);
    free(L->data_buf);
    free(L->pdata_buf);
    free(L->ptr_relocs);
    memset(L, 0, sizeof(*L));
}

static void build_image_layout(IrModule *m, CompiledImage *img, BuiltLayout *L, uint64_t base_addr_for_data) {
    memset(L, 0, sizeof(*L));
    L->text_rva = PE_TEXT_RVA;
    L->text_vsize = img->text_len > 0 ? img->text_len : 1;
    L->rdata_rva = align_u32(L->text_rva + L->text_vsize, PE_SECT_ALIGN);

    /* 1. Group imports by DLL */
    uint32_t dll_counts[DLL_MAX] = {0, 0, 0};
    for (uint32_t i = 0; i < img->nimports; i++) {
        dll_counts[img->imports[i].dll]++;
    }
    uint32_t active_dlls[DLL_MAX];
    uint32_t nactive_dlls = 0;
    uint32_t iat_qwords = 0;
    uint32_t dll_iat_start[DLL_MAX] = {0, 0, 0};
    for (uint32_t d = 0; d < DLL_MAX; d++) {
        if (dll_counts[d] > 0) {
            active_dlls[nactive_dlls++] = d;
            dll_iat_start[d] = iat_qwords * 8u;
            iat_qwords += dll_counts[d] + 1u; /* NULL-terminated per DLL */
        }
    }

    uint32_t iat_bytes = iat_qwords * 8u;
    uint32_t ilt_off = iat_bytes;
    uint32_t imp_dir_off = iat_bytes * 2u;
    uint32_t imp_dir_bytes = (nactive_dlls + 1u) * (uint32_t)sizeof(IMAGE_IMPORT_DESCRIPTOR);
    uint32_t cur = imp_dir_off + imp_dir_bytes;

    /* Assign IAT RVA to each import and compute import string table size */
    uint32_t dll_cursor[DLL_MAX] = {0, 0, 0};
    uint32_t dll_name_off[DLL_MAX] = {0, 0, 0};
    for (uint32_t ad = 0; ad < nactive_dlls; ad++) {
        uint32_t d = active_dlls[ad];
        dll_name_off[d] = cur;
        cur += (uint32_t)strlen(DLL_NAMES[d]) + 1u;
    }
    uint32_t *imp_ibn_off = (uint32_t *)calloc(img->nimports ? img->nimports : 1, sizeof(uint32_t));
    for (uint32_t ad = 0; ad < nactive_dlls; ad++) {
        uint32_t d = active_dlls[ad];
        for (uint32_t i = 0; i < img->nimports; i++) {
            if ((uint32_t)img->imports[i].dll != d) continue;
            uint32_t slot = dll_iat_start[d] + dll_cursor[d] * 8u;
            img->imports[i].iat_slot_off = slot;
            img->imports[i].iat_rva = L->rdata_rva + slot;
            dll_cursor[d]++;
            cur = align_u32(cur, 2);
            imp_ibn_off[i] = cur;
            cur += 2u + (uint32_t)strlen(img->imports[i].name) + 1u;
        }
    }

    /* Compiler roblob */
    cur = align_u32(cur, 16);
    L->roblob_off = cur;
    cur += img->roblob_len;

    /* Reachable const globals in .rdata */
    for (uint32_t i = 0; i < m->nglobals; i++) {
        IrGlobal *g = &m->globals[i];
        if (!g->reachable || !g->is_const) continue;
        uint32_t al = g->align > 0 ? g->align : 1u;
        if (al > 16) al = 16;
        cur = align_u32(cur, al);
        g->in_rdata = true;
        g->section_off = cur;
        g->rva = L->rdata_rva + cur;
        cur += g->data_size;
    }

    /* Win64 UNWIND_INFO bytes */
    cur = align_u32(cur, 4);
    L->unwind_off = cur;
    cur += img->unwind_len;

    /* Assign relative offsets within writable .data first (independent of data_rva!)
     * so we can compute the EXACT page-grouped .reloc size before placing .data/.pdata.
     * This prevents any 4 KB virtual-address gap between .rdata and the next section! */
    uint32_t data_cur = 0;
    L->has_data = false;
    for (uint32_t i = 0; i < m->nglobals; i++) {
        IrGlobal *g = &m->globals[i];
        if (!g->reachable || g->is_const) continue;
        L->has_data = true;
        uint32_t al = g->align > 0 ? g->align : 1u;
        if (al > 16) al = 16;
        data_cur = align_u32(data_cur, al);
        g->in_rdata = false;
        g->section_off = data_cur;
        data_cur += g->data_size;
    }

    uint32_t total_ptr_relocs = 0;
    for (uint32_t i = 0; i < m->nglobals; i++) {
        if (m->globals[i].reachable) total_ptr_relocs += m->globals[i].nrelocs;
    }

    /* Compute EXACT page-grouped PE Base Relocation table size (in bytes).
     * Because both .rdata and .data start on disjoint 4 KB-aligned RVAs, the page
     * grouping depends ONLY on (section_tag, (section_off + reloc_off) >> 12). */
    uint32_t exact_reloc_bytes = 12u;
    if (total_ptr_relocs > 0) {
        uint64_t *page_keys = (uint64_t *)malloc(total_ptr_relocs * sizeof(uint64_t));
        uint32_t pk = 0;
        for (uint32_t i = 0; i < m->nglobals; i++) {
            const IrGlobal *g = &m->globals[i];
            if (!g->reachable) continue;
            uint64_t stag = g->in_rdata ? 0ULL : 1ULL;
            for (uint32_t r = 0; r < g->nrelocs; r++) {
                uint32_t page_in_sect = (g->section_off + g->relocs[r].offset) >> 12;
                page_keys[pk++] = (stag << 32) | (uint64_t)page_in_sect;
            }
        }
        qsort(page_keys, pk, sizeof(uint64_t), cmp_u64_page);
        exact_reloc_bytes = 0;
        for (uint32_t i = 0; i < pk; ) {
            uint32_t j = i;
            while (j < pk && page_keys[j] == page_keys[i]) j++;
            uint32_t count = j - i;
            uint32_t padded = (count + 1u) & ~1u;
            exact_reloc_bytes += 8u + padded * 2u;
            i = j;
        }
        free(page_keys);
    }

    cur = align_u32(cur, 4);
    uint32_t reloc_off = cur;
    uint32_t rdata_exact_end = reloc_off + exact_reloc_bytes;

    /* 2. Finalize writable .data section directly on the page immediately after .rdata */
    uint32_t next_rva = align_u32(L->rdata_rva + rdata_exact_end, PE_SECT_ALIGN);
    if (L->has_data) {
        L->data_rva = next_rva;
        L->data_vsize = data_cur > 0 ? data_cur : 1;
        L->data_buf = (uint8_t *)calloc(1, L->data_vsize);
        for (uint32_t i = 0; i < m->nglobals; i++) {
            IrGlobal *g = &m->globals[i];
            if (!g->reachable || g->is_const) continue;
            g->rva = L->data_rva + g->section_off;
            memcpy(L->data_buf + g->section_off, g->data, g->data_size);
        }
        next_rva = align_u32(L->data_rva + L->data_vsize, PE_SECT_ALIGN);
    }

    /* 3. Collect & sort all DIR64 pointer relocations across .rdata and .data */
    if (total_ptr_relocs > 0) {
        L->ptr_relocs = (PtrRelocEntry *)malloc(total_ptr_relocs * sizeof(PtrRelocEntry));
        uint32_t pr = 0;
        for (uint32_t i = 0; i < m->nglobals; i++) {
            IrGlobal *g = &m->globals[i];
            if (!g->reachable) continue;
            for (uint32_t r = 0; r < g->nrelocs; r++) {
                uint32_t loc_rva = g->rva + g->relocs[r].offset;
                uint32_t tgt_rva = 0;
                if (g->relocs[r].target_global >= 0) {
                    tgt_rva = m->globals[g->relocs[r].target_global].rva;
                } else if (g->relocs[r].target_func >= 0) {
                    tgt_rva = L->text_rva + m->funcs[g->relocs[r].target_func].code_start;
                }
                L->ptr_relocs[pr].loc_rva = loc_rva;
                L->ptr_relocs[pr].target_rva = tgt_rva + (uint32_t)g->relocs[r].addend;
                pr++;
            }
        }
        L->nptr_relocs = pr;
        qsort(L->ptr_relocs, pr, sizeof(PtrRelocEntry), cmp_u32_reloc);
    }

    /* 4. Allocate & populate .rdata buffer */
    L->rdata_buf = (uint8_t *)calloc(1, rdata_exact_end + 64u);
    uint8_t *rd = L->rdata_buf;

    /* Fill IAT, ILT, Import Descriptors, DLL names, Import-By-Name entries */
    IMAGE_IMPORT_DESCRIPTOR *descs = (IMAGE_IMPORT_DESCRIPTOR *)(rd + imp_dir_off);
    for (uint32_t ad = 0; ad < nactive_dlls; ad++) {
        uint32_t d = active_dlls[ad];
        descs[ad].OriginalFirstThunk = L->rdata_rva + ilt_off + dll_iat_start[d];
        descs[ad].FirstThunk = L->rdata_rva + dll_iat_start[d];
        descs[ad].Name = L->rdata_rva + dll_name_off[d];
        memcpy(rd + dll_name_off[d], DLL_NAMES[d], strlen(DLL_NAMES[d]) + 1u);
    }
    for (uint32_t i = 0; i < img->nimports; i++) {
        uint64_t entry_rva = (uint64_t)(L->rdata_rva + imp_ibn_off[i]);
        memcpy(rd + img->imports[i].iat_slot_off, &entry_rva, 8);
        memcpy(rd + ilt_off + img->imports[i].iat_slot_off, &entry_rva, 8);
        /* 2-byte hint = 0 already zeroed, write ASCII name */
        memcpy(rd + imp_ibn_off[i] + 2u, img->imports[i].name, strlen(img->imports[i].name) + 1u);
    }
    free(imp_ibn_off);

    /* Copy roblob, const globals, unwind bytes */
    if (img->roblob_len > 0) memcpy(rd + L->roblob_off, img->roblob, img->roblob_len);
    for (uint32_t i = 0; i < m->nglobals; i++) {
        IrGlobal *g = &m->globals[i];
        if (!g->reachable || !g->is_const) continue;
        memcpy(rd + g->section_off, g->data, g->data_size);
    }
    if (img->unwind_len > 0) memcpy(rd + L->unwind_off, img->unwind, img->unwind_len);

    /* Apply pointer relocations into .rdata/.data buffers AND emit PE Base Relocation Directory */
    for (uint32_t i = 0; i < L->nptr_relocs; i++) {
        uint64_t patched = base_addr_for_data + L->ptr_relocs[i].target_rva;
        uint32_t loc = L->ptr_relocs[i].loc_rva;
        if (loc >= L->rdata_rva && loc + 8 <= L->rdata_rva + rdata_exact_end) {
            memcpy(rd + (loc - L->rdata_rva), &patched, 8);
        } else if (L->has_data && loc >= L->data_rva && loc + 8 <= L->data_rva + L->data_vsize) {
            memcpy(L->data_buf + (loc - L->data_rva), &patched, 8);
        }
    }

    uint32_t rcur = reloc_off;
    if (L->nptr_relocs == 0) {
        /* Empty valid relocation block for Windows ASLR */
        IMAGE_BASE_RELOCATION *br = (IMAGE_BASE_RELOCATION *)(rd + rcur);
        br->VirtualAddress = PE_TEXT_RVA;
        br->SizeOfBlock = 12; /* 8B header + 2 ABSOLUTE (0x0000) padding entries */
        rcur += 12;
    } else {
        uint32_t idx = 0;
        while (idx < L->nptr_relocs) {
            uint32_t page = L->ptr_relocs[idx].loc_rva & ~0xFFFu;
            uint32_t j = idx;
            while (j < L->nptr_relocs && (L->ptr_relocs[j].loc_rva & ~0xFFFu) == page) j++;
            uint32_t count = j - idx;
            uint32_t padded = (count + 1u) & ~1u;
            uint32_t blk_sz = 8u + padded * 2u;
            IMAGE_BASE_RELOCATION *br = (IMAGE_BASE_RELOCATION *)(rd + rcur);
            br->VirtualAddress = page;
            br->SizeOfBlock = blk_sz;
            uint16_t *entries = (uint16_t *)(rd + rcur + 8u);
            for (uint32_t k = 0; k < count; k++) {
                uint16_t off12 = (uint16_t)(L->ptr_relocs[idx + k].loc_rva & 0xFFFu);
                entries[k] = (uint16_t)((IMAGE_REL_BASED_DIR64 << 12) | off12);
            }
            if (padded > count) entries[count] = 0; /* IMAGE_REL_BASED_ABSOLUTE pad */
            rcur += blk_sz;
            idx = j;
        }
    }

    L->iat_size = iat_bytes;
    L->imp_dir_rva = L->rdata_rva + imp_dir_off;
    L->imp_dir_size = imp_dir_bytes;
    L->reloc_dir_rva = L->rdata_rva + reloc_off;
    L->reloc_dir_size = rcur - reloc_off;
    /* Defensive invariant: never let .rdata shrink to an earlier 4 KB page than next_rva! */
    L->rdata_vsize = (rcur < rdata_exact_end) ? rdata_exact_end : rcur;

    /* 5. Build sorted .pdata section */
    if (img->npdata > 1) qsort(img->pdata, img->npdata, sizeof(UnwindFuncEntry), cmp_pdata);
    L->pdata_rva = next_rva;
    L->pdata_vsize = img->npdata * (uint32_t)sizeof(RUNTIME_FUNCTION);
    if (L->pdata_vsize == 0) L->pdata_vsize = (uint32_t)sizeof(RUNTIME_FUNCTION);
    L->pdata_buf = (RUNTIME_FUNCTION *)calloc(1, L->pdata_vsize);
    for (uint32_t i = 0; i < img->npdata; i++) {
        L->pdata_buf[i].BeginAddress = L->text_rva + img->pdata[i].begin_off;
        L->pdata_buf[i].EndAddress   = L->text_rva + img->pdata[i].end_off;
        L->pdata_buf[i].UnwindData   = L->rdata_rva + L->unwind_off + img->pdata[i].unwind_off;
    }

    L->size_of_image = align_u32(L->pdata_rva + L->pdata_vsize, PE_SECT_ALIGN);
}

static void patch_text_relocs(IrModule *m, const CompiledImage *img, const BuiltLayout *L, uint8_t *text_copy) {
    for (uint32_t i = 0; i < img->ncrelocs; i++) {
        const CodeReloc *r = &img->crelocs[i];
        uint32_t target_rva = 0;
        switch (r->kind) {
            case CRELOC_FUNC:
                continue; /* already patched intra-.text */
            case CRELOC_IMPORT:
                target_rva = img->imports[r->target_idx].iat_rva;
                break;
            case CRELOC_ROBLOB:
                target_rva = L->rdata_rva + L->roblob_off + (uint32_t)r->addend;
                break;
            case CRELOC_GLOBAL:
                target_rva = m->globals[r->target_idx].rva + (uint32_t)r->addend;
                break;
        }
        int32_t disp = (int32_t)(target_rva - (L->text_rva + r->next_ip_off));
        memcpy(text_copy + r->text_off, &disp, 4);
    }
}

/* ============================================================================
 * 1. Standalone Windows PE32+ Executable Writer
 * ============================================================================ */

static void fill_section(IMAGE_SECTION_HEADER *s, const char *name,
                         uint32_t vsize, uint32_t rva, uint32_t raw, uint32_t flags) {
    memset(s, 0, sizeof(*s));
    size_t n = strlen(name);
    if (n > 8) n = 8;
    memcpy(s->Name, name, n);
    s->Misc.VirtualSize = vsize;
    s->VirtualAddress = rva;
    s->SizeOfRawData = align_u32(vsize, PE_FILE_ALIGN);
    s->PointerToRawData = raw;
    s->Characteristics = IMAGE_SCN_MEM_READ | flags;
}

bool pe_write_executable(IrModule *m, CompiledImage *img, const char *out_path,
                         uint32_t *out_file_size) {
    BuiltLayout L;
    build_image_layout(m, img, &L, PE_IMAGE_BASE);

    uint32_t nsect = L.has_data ? 4u : 3u;
    uint32_t text_raw  = PE_FILE_ALIGN;
    uint32_t text_rsize = align_u32(L.text_vsize, PE_FILE_ALIGN);
    uint32_t rdata_raw = text_raw + text_rsize;
    uint32_t rdata_rsize = align_u32(L.rdata_vsize, PE_FILE_ALIGN);
    uint32_t cur_raw = rdata_raw + rdata_rsize;

    uint32_t data_raw = 0, data_rsize = 0;
    if (L.has_data) {
        data_raw = cur_raw;
        data_rsize = align_u32(L.data_vsize, PE_FILE_ALIGN);
        cur_raw += data_rsize;
    }
    uint32_t pdata_raw = cur_raw;
    uint32_t pdata_rsize = align_u32(L.pdata_vsize, PE_FILE_ALIGN);
    uint32_t total_file = pdata_raw + pdata_rsize;

    uint8_t *file_buf = (uint8_t *)calloc(1, total_file);
    if (!file_buf) {
        built_layout_free(&L);
        ir_set_error(&m->err, 0, "out of memory allocating PE image buffer");
        return false;
    }

    /* DOS Header */
    IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER *)file_buf;
    dos->e_magic = IMAGE_DOS_SIGNATURE;
    dos->e_lfanew = (int32_t)sizeof(IMAGE_DOS_HEADER);

    /* NT Headers64 */
    IMAGE_NT_HEADERS64 *nt = (IMAGE_NT_HEADERS64 *)(file_buf + dos->e_lfanew);
    nt->Signature = IMAGE_NT_SIGNATURE;
    nt->FileHeader.Machine = IMAGE_FILE_MACHINE_AMD64;
    nt->FileHeader.NumberOfSections = (uint16_t)nsect;
    nt->FileHeader.SizeOfOptionalHeader = (uint16_t)sizeof(IMAGE_OPTIONAL_HEADER64);
    nt->FileHeader.Characteristics = IMAGE_FILE_EXECUTABLE_IMAGE | IMAGE_FILE_LARGE_ADDRESS_AWARE;

    IMAGE_OPTIONAL_HEADER64 *opt = &nt->OptionalHeader;
    opt->Magic = IMAGE_NT_OPTIONAL_HDR64_MAGIC;
    opt->SizeOfCode = text_rsize;
    opt->SizeOfInitializedData = rdata_rsize + data_rsize + pdata_rsize;
    opt->AddressOfEntryPoint = L.text_rva + img->entry_start_off;
    opt->BaseOfCode = L.text_rva;
    opt->ImageBase = PE_IMAGE_BASE;
    opt->SectionAlignment = PE_SECT_ALIGN;
    opt->FileAlignment = PE_FILE_ALIGN;
    opt->MajorOperatingSystemVersion = 6;
    opt->MajorSubsystemVersion = 6;
    opt->SizeOfImage = L.size_of_image;
    opt->SizeOfHeaders = PE_FILE_ALIGN;
    opt->Subsystem = IMAGE_SUBSYSTEM_WINDOWS_CUI;
    opt->DllCharacteristics = IMAGE_DLLCHARACTERISTICS_DYNAMIC_BASE |
                              IMAGE_DLLCHARACTERISTICS_HIGH_ENTROPY_VA |
                              IMAGE_DLLCHARACTERISTICS_NX_COMPAT;
    opt->SizeOfStackReserve = 32u * 1024u * 1024u;
    opt->SizeOfStackCommit = 4096u;
    opt->SizeOfHeapReserve = 1024u * 1024u;
    opt->SizeOfHeapCommit = 4096u;
    opt->NumberOfRvaAndSizes = IMAGE_NUMBEROF_DIRECTORY_ENTRIES;

    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress = L.imp_dir_rva;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT].Size = L.imp_dir_size;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_IAT].VirtualAddress = L.rdata_rva;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_IAT].Size = L.iat_size;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_BASERELOC].VirtualAddress = L.reloc_dir_rva;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_BASERELOC].Size = L.reloc_dir_size;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_EXCEPTION].VirtualAddress = L.pdata_rva;
    opt->DataDirectory[IMAGE_DIRECTORY_ENTRY_EXCEPTION].Size = img->npdata * (uint32_t)sizeof(RUNTIME_FUNCTION);

    /* Section Table */
    IMAGE_SECTION_HEADER *sh = (IMAGE_SECTION_HEADER *)(nt + 1);
    uint32_t si = 0;
    fill_section(&sh[si++], ".text", L.text_vsize, L.text_rva, text_raw,
                 IMAGE_SCN_CNT_CODE | IMAGE_SCN_MEM_EXECUTE);
    fill_section(&sh[si++], ".rdata", L.rdata_vsize, L.rdata_rva, rdata_raw,
                 IMAGE_SCN_CNT_INITIALIZED_DATA);
    if (L.has_data) {
        fill_section(&sh[si++], ".data", L.data_vsize, L.data_rva, data_raw,
                     IMAGE_SCN_CNT_INITIALIZED_DATA | IMAGE_SCN_MEM_WRITE);
    }
    fill_section(&sh[si++], ".pdata", L.pdata_vsize, L.pdata_rva, pdata_raw,
                 IMAGE_SCN_CNT_INITIALIZED_DATA);

    /* Strict PE32+ contiguous-section invariant check (prevents WinError 193 section gaps!) */
    for (uint32_t k = 0; k + 1u < si; k++) {
        uint32_t exp_next_rva = align_u32(sh[k].VirtualAddress + sh[k].Misc.VirtualSize, PE_SECT_ALIGN);
        if (sh[k + 1u].VirtualAddress != exp_next_rva) {
            ir_set_error(&m->err, 0,
                         "internal PE32+ layout error: non-contiguous sections %u->%u (0x%x != 0x%x)",
                         k, k + 1u, sh[k + 1u].VirtualAddress, exp_next_rva);
            free(file_buf);
            built_layout_free(&L);
            return false;
        }
    }
    if (align_u32(sh[si - 1u].VirtualAddress + sh[si - 1u].Misc.VirtualSize, PE_SECT_ALIGN) != L.size_of_image) {
        free(file_buf);
        built_layout_free(&L);
        ir_set_error(&m->err, 0, "internal PE32+ layout error: SizeOfImage mismatch");
        return false;
    }

    /* Copy section payloads and patch RIP-relative text relocations */
    memcpy(file_buf + text_raw, img->text, img->text_len);
    patch_text_relocs(m, img, &L, file_buf + text_raw);
    memcpy(file_buf + rdata_raw, L.rdata_buf, L.rdata_vsize);
    if (L.has_data) memcpy(file_buf + data_raw, L.data_buf, L.data_vsize);
    memcpy(file_buf + pdata_raw, L.pdata_buf, L.pdata_vsize);

    /* Write output PE32+ file */
    bool ok = false;
#ifdef _WIN32
    HANDLE hf = CreateFileA(out_path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (hf != INVALID_HANDLE_VALUE) {
        DWORD written = 0;
        if (WriteFile(hf, file_buf, total_file, &written, NULL) && written == total_file) {
            ok = true;
        }
        CloseHandle(hf);
    }
#else
    FILE *fp = fopen(out_path, "wb");
    if (fp) {
        ok = (fwrite(file_buf, 1, total_file, fp) == total_file);
        fclose(fp);
    }
#endif
    if (!ok) {
        ir_set_error(&m->err, 0, "failed to write PE executable '%s'", out_path);
    }
    if (out_file_size) *out_file_size = total_file;

    free(file_buf);
    built_layout_free(&L);
    return ok;
}

/* ============================================================================
 * 2. In-Memory VirtualAlloc --jit Executor (Win64 Native)
 * ============================================================================ */

#ifdef _WIN32
static double qpc_ms(void) {
    static double inv_freq = 0.0;
    if (inv_freq == 0.0) {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        inv_freq = 1000.0 / (double)f.QuadPart;
    }
    LARGE_INTEGER t;
    QueryPerformanceCounter(&t);
    return (double)t.QuadPart * inv_freq;
}

static HMODULE load_dll_for_jit(DllKind d) {
    if (d == DLL_KERNEL32) return GetModuleHandleA("kernel32.dll");
    HMODULE h = GetModuleHandleA(DLL_NAMES[d]);
    if (h) return h;
    /* For thea_runtime_win.dll, check alongside thea-direct-x64.exe FIRST! */
    if (d == DLL_THEA_RT) {
        char exe_path[MAX_PATH];
        DWORD n = GetModuleFileNameA(NULL, exe_path, MAX_PATH);
        if (n > 0 && n < MAX_PATH) {
            char *slash = strrchr(exe_path, '\\');
            if (!slash) slash = strrchr(exe_path, '/');
            if (slash) {
                snprintf(slash + 1, (size_t)(MAX_PATH - (slash + 1 - exe_path)), "%s", DLL_NAMES[d]);
                h = LoadLibraryA(exe_path);
                if (h) return h;
            }
        }
    }
    return LoadLibraryA(DLL_NAMES[d]);
}
#endif

bool jit_execute_module(IrModule *m, CompiledImage *img, int prog_argc, char **prog_argv,
                        int *out_exit_code, double *out_jit_load_ms, double *out_exec_ms) {
#ifndef _WIN32
    (void)img; (void)prog_argc; (void)prog_argv; (void)out_exit_code;
    (void)out_jit_load_ms; (void)out_exec_ms;
    ir_set_error(&m->err, 0, "--jit requires Windows x64 host");
    return false;
#else
    double t0 = qpc_ms();
    BuiltLayout L;
    /* Reserve virtual image spanning [0 .. size_of_image) so RVAs map 1:1 to jit_base + rva! */
    build_image_layout(m, img, &L, 0);

    uint8_t *jit_mem = (uint8_t *)VirtualAlloc(NULL, L.size_of_image,
                                               MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    if (!jit_mem) {
        built_layout_free(&L);
        ir_set_error(&m->err, 0, "VirtualAlloc(%u bytes) failed (err=%lu)",
                     L.size_of_image, (unsigned long)GetLastError());
        return false;
    }

    /* Copy sections into exact RVA offsets */
    memcpy(jit_mem + L.text_rva, img->text, img->text_len);
    patch_text_relocs(m, img, &L, jit_mem + L.text_rva);
    memcpy(jit_mem + L.rdata_rva, L.rdata_buf, L.rdata_vsize);
    if (L.has_data) memcpy(jit_mem + L.data_rva, L.data_buf, L.data_vsize);
    memcpy(jit_mem + L.pdata_rva, L.pdata_buf, L.pdata_vsize);

    /* Patch DIR64 pointer relocations directly to jit_mem + target_rva */
    for (uint32_t i = 0; i < L.nptr_relocs; i++) {
        uint64_t addr = (uint64_t)(uintptr_t)(jit_mem + L.ptr_relocs[i].target_rva);
        memcpy(jit_mem + L.ptr_relocs[i].loc_rva, &addr, 8);
    }

    /* Bind every imported symbol in the IAT via GetProcAddress */
    HMODULE dll_mods[DLL_MAX] = {NULL, NULL, NULL};
    for (uint32_t i = 0; i < img->nimports; i++) {
        DllKind d = img->imports[i].dll;
        if (!dll_mods[d]) {
            dll_mods[d] = load_dll_for_jit(d);
            if (!dll_mods[d]) {
                VirtualFree(jit_mem, 0, MEM_RELEASE);
                built_layout_free(&L);
                ir_set_error(&m->err, 0, "JIT failed to load DLL '%s'", DLL_NAMES[d]);
                return false;
            }
        }
        FARPROC fn = GetProcAddress(dll_mods[d], img->imports[i].name);
        if (!fn) {
            VirtualFree(jit_mem, 0, MEM_RELEASE);
            built_layout_free(&L);
            ir_set_error(&m->err, 0, "JIT GetProcAddress('%s', '%s') failed",
                         DLL_NAMES[d], img->imports[i].name);
            return false;
        }
        uint64_t faddr = (uint64_t)(uintptr_t)fn;
        memcpy(jit_mem + img->imports[i].iat_rva, &faddr, 8);
    }

    /* Set W^X page protections and flush I-cache */
    DWORD old_prot = 0;
    uint32_t text_pages  = align_u32(L.text_vsize, PE_SECT_ALIGN);
    uint32_t rdata_pages = align_u32(L.rdata_vsize, PE_SECT_ALIGN);
    uint32_t pdata_pages = align_u32(L.pdata_vsize, PE_SECT_ALIGN);
    if (!VirtualProtect(jit_mem + L.text_rva, text_pages, PAGE_EXECUTE_READ, &old_prot) ||
        !VirtualProtect(jit_mem + L.rdata_rva, rdata_pages, PAGE_READONLY, &old_prot) ||
        !VirtualProtect(jit_mem + L.pdata_rva, pdata_pages, PAGE_READONLY, &old_prot) ||
        !FlushInstructionCache(GetCurrentProcess(), jit_mem + L.text_rva, img->text_len)) {
        VirtualFree(jit_mem, 0, MEM_RELEASE);
        built_layout_free(&L);
        ir_set_error(&m->err, 0, "JIT VirtualProtect/FlushInstructionCache failed");
        return false;
    }

    /* Register Win64 unwind table for clean stack walking during JIT execution */
    RUNTIME_FUNCTION *rt_funcs = (RUNTIME_FUNCTION *)(jit_mem + L.pdata_rva);
    bool added_ft = (img->npdata > 0) &&
                    (RtlAddFunctionTable(rt_funcs, img->npdata, (DWORD64)(uintptr_t)jit_mem) != 0);

    typedef int (*MainFn)(int, char **);
    MainFn entry = (MainFn)(uintptr_t)(jit_mem + L.text_rva + img->entry_main_off);

    double t_ready = qpc_ms();
    int rc = entry(prog_argc, prog_argv);
    fflush(NULL);
    double t_done = qpc_ms();

    if (added_ft) RtlDeleteFunctionTable(rt_funcs);
    VirtualFree(jit_mem, 0, MEM_RELEASE);
    built_layout_free(&L);

    if (out_exit_code) *out_exit_code = rc;
    if (out_jit_load_ms) *out_jit_load_ms = t_ready - t0;
    if (out_exec_ms) *out_exec_ms = t_done - t_ready;
    return true;
#endif
}
