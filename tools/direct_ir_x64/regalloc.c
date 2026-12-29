#include "ir.h"

#include <stdlib.h>
#include <string.h>

/* Intel register numbers. RSP/RBP belong to the frame, R10/R11 are
 * scratch. Keep both XMM temporaries outside the ABI argument registers. */
typedef struct RegPool {
    int32_t caller[14], callee[10];
    int ncaller, ncallee;
} RegPool;

static const RegPool win_gpr = {{0, 1, 2, 8, 9}, {3, 6, 7, 12, 13, 14, 15}, 5, 7};
static const RegPool win_xmm = {{0, 1, 2, 3}, {6, 7, 8, 9, 10, 11, 12, 13, 14, 15}, 4, 10};
static const RegPool sysv_gpr = {{0, 1, 2, 8, 9, 6, 7}, {3, 12, 13, 14, 15}, 7, 5};
static const RegPool sysv_xmm = {{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13}, {0}, 14, 0};

/* ============================================================================
 * Compact Bitset Helper for CFG Liveness
 * ============================================================================ */

static inline void bs_set(uint64_t *bs, uint32_t bit) {
    bs[bit >> 6] |= (1ULL << (bit & 63));
}
static inline bool bs_get(const uint64_t *bs, uint32_t bit) {
    return (bs[bit >> 6] & (1ULL << (bit & 63))) != 0;
}

/* ============================================================================
 * Live Interval Data Structure
 * ============================================================================ */

typedef struct Interval {
    int32_t vreg;
    int32_t start;
    int32_t end;
    bool is_fp;
    bool crosses_call;
    bool crosses_div;
    int32_t hint_reg; /* preferred physical register, or -1 */
    bool live;
} Interval;

static int cmp_interval_start(const void *a, const void *b) {
    const Interval *ia = (const Interval *)a;
    const Interval *ib = (const Interval *)b;
    if (ia->start != ib->start) return (ia->start < ib->start) ? -1 : 1;
    if (ia->end != ib->end) return (ia->end < ib->end) ? -1 : 1;
    return (ia->vreg < ib->vreg) ? -1 : (ia->vreg > ib->vreg ? 1 : 0);
}

static bool is_intrinsic_no_call(const IrModule *m, const Inst *in) {
    if (in->op != IR_CALL || !in->callee_name) return false;
    const char *n = in->callee_name;
    if (strcmp(n, "llvm.assume") == 0) return true;
    if (strcmp(n, "llvm.sqrt.f64") == 0 || strcmp(n, "llvm.sqrt.f32") == 0) return true;
    if (strcmp(n, "llvm.fabs.f64") == 0 || strcmp(n, "llvm.fabs.f32") == 0) return true;
    if (m->allow_sse41 &&
        (strcmp(n, "llvm.floor.f64") == 0 || strcmp(n, "llvm.floor.f32") == 0 ||
         strcmp(n, "llvm.ceil.f64") == 0 || strcmp(n, "llvm.ceil.f32") == 0 ||
         strcmp(n, "llvm.trunc.f64") == 0 || strcmp(n, "llvm.trunc.f32") == 0)) return true;
    if (strcmp(n, "llvm.copysign.f64") == 0 || strcmp(n, "llvm.copysign.f32") == 0) return true;
    if (m->allow_fma3 &&
        (strcmp(n, "llvm.fma.f64") == 0 || strcmp(n, "llvm.fma.f32") == 0 ||
         strcmp(n, "llvm.fmuladd.f64") == 0 || strcmp(n, "llvm.fmuladd.f32") == 0)) return true;
    if (strcmp(n, "llvm.bswap.i16") == 0 || strcmp(n, "llvm.bswap.i32") == 0 ||
        strcmp(n, "llvm.bswap.i64") == 0) return true;
    if (strcmp(n, "llvm.fshr.i32") == 0 || strcmp(n, "llvm.fshr.i64") == 0 ||
        strcmp(n, "llvm.fshl.i32") == 0 || strcmp(n, "llvm.fshl.i64") == 0) return true;
    if (strcmp(n, "llvm.ctlz.i32") == 0 || strcmp(n, "llvm.ctlz.i64") == 0 ||
        strcmp(n, "llvm.cttz.i32") == 0 || strcmp(n, "llvm.cttz.i64") == 0 ||
        strcmp(n, "llvm.ctpop.i32") == 0 || strcmp(n, "llvm.ctpop.i64") == 0) return true;
    if (strcmp(n, "llvm.sadd.with.overflow.i64") == 0 || strcmp(n, "llvm.ssub.with.overflow.i64") == 0 ||
        strcmp(n, "llvm.smul.with.overflow.i64") == 0 || strcmp(n, "llvm.uadd.with.overflow.i64") == 0 ||
        strcmp(n, "llvm.usub.with.overflow.i64") == 0 || strcmp(n, "llvm.umul.with.overflow.i64") == 0 ||
        strcmp(n, "llvm.sadd.with.overflow.i32") == 0 || strcmp(n, "llvm.ssub.with.overflow.i32") == 0 ||
        strcmp(n, "llvm.smul.with.overflow.i32") == 0 || strcmp(n, "llvm.uadd.with.overflow.i32") == 0 ||
        strcmp(n, "llvm.usub.with.overflow.i32") == 0 || strcmp(n, "llvm.umul.with.overflow.i32") == 0) return true;
    return false;
}

static void record_use_bs(const Operand *op, uint64_t *use_bs, const uint64_t *def_bs, uint32_t nv) {
    if (op->kind == OP_VREG && op->vreg >= 0 && (uint32_t)op->vreg < nv) {
        if (!bs_get(def_bs, (uint32_t)op->vreg)) bs_set(use_bs, (uint32_t)op->vreg);
    }
}

static void extend_iv(Interval *ivs, int32_t v, int32_t pos, uint32_t nv) {
    if (v < 0 || (uint32_t)v >= nv) return;
    if (!ivs[v].live) {
        ivs[v].live = true;
        ivs[v].start = pos;
        ivs[v].end = pos;
    } else {
        if (pos < ivs[v].start) ivs[v].start = pos;
        if (pos > ivs[v].end) ivs[v].end = pos;
    }
}

static void extend_iv_op(Interval *ivs, const Operand *op, int32_t pos, uint32_t nv) {
    if (op->kind == OP_VREG) extend_iv(ivs, op->vreg, pos, nv);
}

/* ============================================================================
 * Linear-Scan Allocator (Single Class: GPR or XMM)
 * ============================================================================ */

static void run_linear_scan_pool(IrFunction *f, Interval *sorted, uint32_t nsorted,
                                 const RegPool *pool, bool is_fp, int32_t *next_spill_off) {
    uint32_t saved = 0;
    for (int i = 0; i < pool->ncallee; i++) saved |= 1u << pool->callee[i];

    int32_t active_idx[32];
    int32_t active_reg[32];
    int nactive = 0;

    for (uint32_t i = 0; i < nsorted; i++) {
        Interval *cur = &sorted[i];
        if (!cur->live || cur->is_fp != is_fp) continue;

        /* Expire intervals that ended BEFORE cur->start */
        int w = 0;
        for (int a = 0; a < nactive; a++) {
            if (sorted[active_idx[a]].end > cur->start) {
                active_idx[w] = active_idx[a];
                active_reg[w] = active_reg[a];
                w++;
            }
        }
        nactive = w;

        uint32_t used_mask = 0;
        for (int a = 0; a < nactive; a++) used_mask |= (1u << active_reg[a]);

        /* Choose a free register respecting call/div constraints and hint */
        int32_t chosen = -1;
        if (cur->hint_reg >= 0 && !(used_mask & (1u << cur->hint_reg))) {
            bool ok = true;
            if (cur->crosses_call) {
                ok = (saved & (1u << cur->hint_reg)) != 0;
            }
            if (!is_fp && cur->crosses_div && (cur->hint_reg == 0 || cur->hint_reg == 2)) ok = false;
            if (ok) chosen = cur->hint_reg;
        }
        if (chosen < 0 && !cur->crosses_call) {
            for (int r = 0; r < pool->ncaller; r++) {
                int32_t reg = pool->caller[r];
                if (used_mask & (1u << reg)) continue;
                if (!is_fp && cur->crosses_div && (reg == 0 || reg == 2)) continue;
                chosen = reg;
                break;
            }
        }
        if (chosen < 0) {
            for (int r = 0; r < pool->ncallee; r++) {
                int32_t reg = pool->callee[r];
                if (used_mask & (1u << reg)) continue;
                chosen = reg;
                break;
            }
        }

        if (chosen >= 0) {
            f->vregs[cur->vreg].phys_reg = chosen;
            if (is_fp) {
                f->used_callee_xmms |= saved & (1u << chosen);
            } else {
                f->used_callee_gprs |= saved & (1u << chosen);
            }
            active_idx[nactive] = (int32_t)i;
            active_reg[nactive] = chosen;
            nactive++;
        } else {
            /* Spill: find the active interval with the farthest end that is eligible to be evicted */
            int victim = -1;
            int32_t best_end = cur->end;
            for (int a = 0; a < nactive; a++) {
                int32_t reg = active_reg[a];
                if (cur->crosses_call) {
                    bool cs = (saved & (1u << reg)) != 0;
                    if (!cs) continue;
                }
                if (!is_fp && cur->crosses_div && (reg == 0 || reg == 2)) continue;
                if (sorted[active_idx[a]].end > best_end) {
                    best_end = sorted[active_idx[a]].end;
                    victim = a;
                }
            }
            if (victim >= 0) {
                int32_t reg = active_reg[victim];
                int32_t victim_vreg = sorted[active_idx[victim]].vreg;
                /* Spill victim, assign its register to cur */
                *next_spill_off += 8;
                f->vregs[victim_vreg].phys_reg = -1;
                f->vregs[victim_vreg].spill_slot = -(*next_spill_off);
                f->vregs[cur->vreg].phys_reg = reg;
                active_idx[victim] = (int32_t)i;
                /* active_reg[victim] stays reg */
            } else {
                /* Spill cur */
                *next_spill_off += 8;
                f->vregs[cur->vreg].phys_reg = -1;
                f->vregs[cur->vreg].spill_slot = -(*next_spill_off);
            }
        }
    }
}

/* ============================================================================
 * Main Register Allocation & Stack Frame Layout Entry Point
 * ============================================================================ */

bool ir_regalloc_function(IrModule *m, IrFunction *f) {
    ir_rebuild_cfg(m, f);
    uint32_t nb = f->nblocks;
    uint32_t nv = f->nvregs;

    f->used_callee_gprs = 0;
    f->used_callee_xmms = 0;
    f->out_slots = 0;

    for (uint32_t v = 0; v < nv; v++) {
        f->vregs[v].phys_reg = -1;
        f->vregs[v].spill_slot = 0;
    }

    if (nb == 0) {
        f->frame_size = 0;
        return true;
    }

    /* 1. Assign linear program positions and collect call / div sites */
    int32_t *bb_start = (int32_t *)malloc(nb * sizeof(int32_t));
    int32_t *bb_end = (int32_t *)malloc(nb * sizeof(int32_t));

    int32_t *call_pos = NULL;
    uint32_t ncalls = 0, calls_cap = 0;
    int32_t *div_pos = NULL;
    uint32_t ndivs = 0, divs_cap = 0;

    int32_t pos = 2; /* 0 = entry params */
    for (uint32_t bi = 0; bi < nb; bi++) {
        BasicBlock *bb = f->blocks[bi];
        bb_start[bi] = pos;
        pos += 2;
        for (Inst *in = bb->first; in; in = in->next) {
            if (in->op == IR_PHI) continue;
            if ((in->op == IR_CALL && !is_intrinsic_no_call(m, in)) || in->op == IR_FREM || in->op == IR_VEC_LOOP_F64) {
                if (in->op == IR_CALL) {
                    ArgCursor args = arg_cursor(m->target);
                    for (uint32_t k = 0; k < in->call_nargs; k++)
                        next_arg(&args, in->call_args[k].ty);
                    if (args.stack_slots > f->out_slots) f->out_slots = args.stack_slots;
                } else if (in->op == IR_FREM && m->target == TARGET_WIN64) {
                    if (f->out_slots < 4) f->out_slots = 4;
                }
                if (ncalls == calls_cap) {
                    calls_cap = calls_cap ? calls_cap * 2 : 16;
                    call_pos = (int32_t *)realloc(call_pos, calls_cap * sizeof(int32_t));
                }
                call_pos[ncalls++] = pos;
            }
            if (in->op == IR_SDIV || in->op == IR_UDIV || in->op == IR_SREM || in->op == IR_UREM) {
                if (ndivs == divs_cap) {
                    divs_cap = divs_cap ? divs_cap * 2 : 8;
                    div_pos = (int32_t *)realloc(div_pos, divs_cap * sizeof(int32_t));
                }
                div_pos[ndivs++] = pos;
            }
            pos += 2;
        }
        bb_end[bi] = pos;
        pos += 2;
    }

    /* 2. Exact CFG Backward Liveness (SSA PHI-aware) */
    uint32_t words = (nv + 63u) >> 6;
    if (words == 0) words = 1;

    uint64_t *use_bs     = (uint64_t *)calloc((size_t)nb * words, sizeof(uint64_t));
    uint64_t *def_bs     = (uint64_t *)calloc((size_t)nb * words, sizeof(uint64_t));
    uint64_t *phidef_bs  = (uint64_t *)calloc((size_t)nb * words, sizeof(uint64_t));
    uint64_t *live_in    = (uint64_t *)calloc((size_t)nb * words, sizeof(uint64_t));
    uint64_t *live_out   = (uint64_t *)calloc((size_t)nb * words, sizeof(uint64_t));
    uint64_t *tmp_out    = (uint64_t *)malloc(words * sizeof(uint64_t));

    for (uint32_t p = 0; p < f->nparams; p++) {
        int32_t pv = f->params[p].vreg;
        if (pv >= 0 && (uint32_t)pv < nv) bs_set(def_bs, (uint32_t)pv);
    }

    for (uint32_t bi = 0; bi < nb; bi++) {
        uint64_t *ub = use_bs + (size_t)bi * words;
        uint64_t *db = def_bs + (size_t)bi * words;
        uint64_t *pb = phidef_bs + (size_t)bi * words;
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_PHI) {
                if (in->dst >= 0 && (uint32_t)in->dst < nv) {
                    bs_set(db, (uint32_t)in->dst);
                    bs_set(pb, (uint32_t)in->dst);
                }
                continue;
            }
            record_use_bs(&in->a, ub, db, nv);
            record_use_bs(&in->b, ub, db, nv);
            record_use_bs(&in->c, ub, db, nv);
            record_use_bs(&in->callee_ptr, ub, db, nv);
            for (uint32_t k = 0; k < in->gep_nindices; k++) record_use_bs(&in->gep_indices[k], ub, db, nv);
            for (uint32_t k = 0; k < in->call_nargs; k++) record_use_bs(&in->call_args[k], ub, db, nv);
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                record_use_bs(&in->vec_loop->init, ub, db, nv);
                record_use_bs(&in->vec_loop->ub, ub, db, nv);
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) {
                    record_use_bs(&in->vec_loop->bases[k], ub, db, nv);
                    if (in->vec_loop->base_offs) record_use_bs(&in->vec_loop->base_offs[k], ub, db, nv);
                }
                for (uint32_t k = 0; k < in->vec_loop->ninv_fps; k++) record_use_bs(&in->vec_loop->inv_fps[k], ub, db, nv);
                for (uint32_t k = 0; k < in->vec_loop->nchecks; k++) {
                    if (in->vec_loop->checks[k].has_off) record_use_bs(&in->vec_loop->checks[k].off, ub, db, nv);
                    record_use_bs(&in->vec_loop->checks[k].limit, ub, db, nv);
                }
            }
            if (in->dst >= 0 && (uint32_t)in->dst < nv) bs_set(db, (uint32_t)in->dst);
        }
    }

    bool changed = true;
    while (changed) {
        changed = false;
        for (int32_t bi = (int32_t)nb - 1; bi >= 0; bi--) {
            BasicBlock *bb = f->blocks[bi];
            memset(tmp_out, 0, words * sizeof(uint64_t));
            for (uint32_t s = 0; s < bb->nsuccs; s++) {
                int32_t sid = bb->succs[s];
                uint64_t *sin = live_in + (size_t)sid * words;
                uint64_t *spd = phidef_bs + (size_t)sid * words;
                for (uint32_t w = 0; w < words; w++) {
                    tmp_out[w] |= (sin[w] & ~spd[w]);
                }
                /* Add PHI operands coming from block bi */
                for (Inst *phi = f->blocks[sid]->first; phi && phi->op == IR_PHI; phi = phi->next) {
                    for (uint32_t k = 0; k < phi->phi_nin; k++) {
                        if (phi->phi_in[k].block_id == bi &&
                            phi->phi_in[k].val.kind == OP_VREG &&
                            phi->phi_in[k].val.vreg >= 0 &&
                            (uint32_t)phi->phi_in[k].val.vreg < nv) {
                            bs_set(tmp_out, (uint32_t)phi->phi_in[k].val.vreg);
                        }
                    }
                }
            }

            uint64_t *lo = live_out + (size_t)bi * words;
            uint64_t *li = live_in + (size_t)bi * words;
            uint64_t *ub = use_bs + (size_t)bi * words;
            uint64_t *db = def_bs + (size_t)bi * words;
            for (uint32_t w = 0; w < words; w++) {
                uint64_t new_out = tmp_out[w];
                uint64_t new_in = ub[w] | (new_out & ~db[w]);
                if (lo[w] != new_out || li[w] != new_in) {
                    lo[w] = new_out;
                    li[w] = new_in;
                    changed = true;
                }
            }
        }
    }

    /* 3. Build Conservative Loop-Safe Live Intervals */
    Interval *ivs = (Interval *)calloc(nv ? nv : 1, sizeof(Interval));
    for (uint32_t v = 0; v < nv; v++) {
        ivs[v].vreg = (int32_t)v;
        ivs[v].is_fp = f->vregs[v].is_fp;
        ivs[v].hint_reg = -1;
    }

    /* The same assignment drives the entry moves and shrink-wrapped fast path. */
    ArgCursor params = arg_cursor(m->target);
    for (uint32_t p = 0; p < f->nparams; p++) {
        IrParam *param = &f->params[p];
        param->incoming = next_arg(&params, param->ty);
        int32_t pv = param->vreg;
        if (pv >= 0 && (uint32_t)pv < nv) {
            extend_iv(ivs, pv, 0, nv);
            ivs[pv].hint_reg = param->incoming.reg;
        }
    }

    for (uint32_t bi = 0; bi < nb; bi++) {
        BasicBlock *bb = f->blocks[bi];
        uint64_t *li = live_in + (size_t)bi * words;
        uint64_t *lo = live_out + (size_t)bi * words;
        for (uint32_t v = 0; v < nv; v++) {
            if (bs_get(li, v)) extend_iv(ivs, (int32_t)v, bb_start[bi], nv);
            if (bs_get(lo, v)) extend_iv(ivs, (int32_t)v, bb_end[bi], nv);
        }
        int32_t ipos = bb_start[bi] + 2;
        for (Inst *in = bb->first; in; in = in->next) {
            if (in->op == IR_PHI) {
                if (in->dst >= 0) extend_iv(ivs, in->dst, bb_start[bi], nv);
                continue;
            }
            extend_iv_op(ivs, &in->a, ipos, nv);
            extend_iv_op(ivs, &in->b, ipos, nv);
            extend_iv_op(ivs, &in->c, ipos, nv);
            extend_iv_op(ivs, &in->callee_ptr, ipos, nv);
            for (uint32_t k = 0; k < in->gep_nindices; k++) extend_iv_op(ivs, &in->gep_indices[k], ipos, nv);
            for (uint32_t k = 0; k < in->call_nargs; k++) extend_iv_op(ivs, &in->call_args[k], ipos, nv);
            /* All SysV register results are captured in one parallel move.
             * Even an unused leaf must not alias a later result at the call. */
            if (m->target == TARGET_SYSV_LINUX && in->op == IR_CALL) {
                for (uint32_t k = 1; k < in->call_nresults; k++)
                    extend_iv(ivs, in->call_dsts[k], ipos, nv);
            }
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                /* Extend every input past ipos (ipos + 1) so ALL inputs get callee-saved regs or
                 * stack spills — 100% disjoint from volatile RAX/RCX/RDX/R8..R11 & YMM0..YMM5! */
                int32_t vp = ipos + 1;
                extend_iv_op(ivs, &in->vec_loop->init, vp, nv);
                extend_iv_op(ivs, &in->vec_loop->ub, vp, nv);
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) {
                    extend_iv_op(ivs, &in->vec_loop->bases[k], vp, nv);
                    if (in->vec_loop->base_offs) extend_iv_op(ivs, &in->vec_loop->base_offs[k], vp, nv);
                }
                for (uint32_t k = 0; k < in->vec_loop->ninv_fps; k++) extend_iv_op(ivs, &in->vec_loop->inv_fps[k], vp, nv);
                for (uint32_t k = 0; k < in->vec_loop->nchecks; k++) {
                    if (in->vec_loop->checks[k].has_off) extend_iv_op(ivs, &in->vec_loop->checks[k].off, vp, nv);
                    extend_iv_op(ivs, &in->vec_loop->checks[k].limit, vp, nv);
                }
            }
            if (in->dst >= 0) {
                extend_iv(ivs, in->dst, ipos, nv);
                if (in->op == IR_CALL || in->op == IR_FREM || in->op == IR_VEC_LOOP_F64) ivs[in->dst].hint_reg = 0; /* RAX or XMM0 */
                if (in->op == IR_GET_RET1) ivs[in->dst].hint_reg = ivs[in->dst].is_fp ? 1 : 2;
            }
            ipos += 2;
        }
        /* Extend PHI source uses at predecessor block end */
        for (uint32_t s = 0; s < bb->nsuccs; s++) {
            BasicBlock *sb = f->blocks[bb->succs[s]];
            for (Inst *phi = sb->first; phi && phi->op == IR_PHI; phi = phi->next) {
                for (uint32_t k = 0; k < phi->phi_nin; k++) {
                    if (phi->phi_in[k].block_id == (int32_t)bi) {
                        extend_iv_op(ivs, &phi->phi_in[k].val, bb_end[bi], nv);
                    }
                }
            }
        }
    }

    /* Mark intervals that cross calls or integer divisions */
    for (uint32_t v = 0; v < nv; v++) {
        if (!ivs[v].live) continue;
        /* Non-zero length so unused defs still hold a register at their def site */
        if (ivs[v].end == ivs[v].start) ivs[v].end = ivs[v].start + 1;
        for (uint32_t c = 0; c < ncalls; c++) {
            if (ivs[v].start < call_pos[c] && ivs[v].end > call_pos[c]) {
                ivs[v].crosses_call = true;
                break;
            }
        }
        if (!ivs[v].is_fp) {
            for (uint32_t d = 0; d < ndivs; d++) {
                if (ivs[v].start < div_pos[d] && ivs[v].end > div_pos[d]) {
                    ivs[v].crosses_div = true;
                    break;
                }
            }
        }
    }

    /* 4. Linear-Scan Allocation (GPR & XMM separately) */
    Interval *sorted = (Interval *)malloc((nv ? nv : 1) * sizeof(Interval));
    memcpy(sorted, ivs, nv * sizeof(Interval));
    qsort(sorted, nv, sizeof(Interval), cmp_interval_start);

    /* Compute stack layout below RBP:
     *   [RBP - 8*ngpr .. RBP - 8] : saved callee-saved GPRs
     *   [RBP - xmm_end .. ]       : saved XMM6..XMM15 (16-byte aligned from RBP!)
     *   [RBP - locals_end .. ]    : remaining allocas + spill slots
     *   [RSP + 0 .. out_space-1]  : outgoing arguments (includes shadow space on Win64)
     */
    int32_t ngpr_saved = 0;
    /* Run linear scan first into a relative spill offset starting at 0, then rebase below GPR+XMM save area! */
    int32_t rel_spill_bytes = 0;
    bool win = m->target == TARGET_WIN64;
    run_linear_scan_pool(f, sorted, nv, win ? &win_gpr : &sysv_gpr, false, &rel_spill_bytes);
    run_linear_scan_pool(f, sorted, nv, win ? &win_xmm : &sysv_xmm, true, &rel_spill_bytes);

    for (int r = 0; r < 16; r++) {
        if (f->used_callee_gprs & (1u << r)) ngpr_saved++;
    }
    int32_t nxmm_saved = 0;
    for (int r = 6; r < 16; r++) {
        if (f->used_callee_xmms & (1u << r)) nxmm_saved++;
    }

    int32_t off_from_rbp = ngpr_saved * 8;
    if (nxmm_saved > 0) {
        off_from_rbp = (off_from_rbp + 15) & ~15; /* 16-byte align for movaps! */
        f->rbp_to_xmm_save = off_from_rbp;        /* first XMM at [RBP - (off + 16)] */
        off_from_rbp += nxmm_saved * 16;
    } else {
        f->rbp_to_xmm_save = 0;
    }

    /* Rebase spill slots below saved GPRs + XMMs */
    int32_t spill_base = off_from_rbp;
    for (uint32_t v = 0; v < nv; v++) {
        if (f->vregs[v].spill_slot < 0) {
            f->vregs[v].spill_slot -= spill_base;
        }
    }
    off_from_rbp += rel_spill_bytes;

    /* Assign stack slots for remaining (non-promoted) IR_ALLOCAs */
    for (uint32_t bi = 0; bi < nb; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_ALLOCA) {
                uint32_t elem_sz = (in->alloca_ty && in->alloca_ty->size > 0) ? in->alloca_ty->size : 8;
                uint32_t align = (in->alloca_ty && in->alloca_ty->align > 8) ? in->alloca_ty->align : 8;
                if (in->align > align) align = in->align;
                if (align > 16) align = 16;
                uint32_t total_sz = elem_sz * (in->alloca_count > 0 ? in->alloca_count : 1);
                total_sz = (total_sz + 7u) & ~7u;
                off_from_rbp += (int32_t)total_sz;
                off_from_rbp = (off_from_rbp + (int32_t)align - 1) & ~((int32_t)align - 1);
                in->alloca_slot_offset = -off_from_rbp;
            }
        }
    }

    f->locals_size = off_from_rbp - ngpr_saved * 8;

    int32_t out_space = (int32_t)(f->out_slots * 8u);
    int32_t total_below_rbp = off_from_rbp + out_space;
    /* Align total_below_rbp to 16 bytes so RSP % 16 == 0 after prologue! */
    total_below_rbp = (total_below_rbp + 15) & ~15;
    f->frame_size = total_below_rbp - ngpr_saved * 8;
    if (f->frame_size < 0) f->frame_size = 0;

    free(sorted);
    free(ivs);
    free(tmp_out);
    free(live_out);
    free(live_in);
    free(phidef_bs);
    free(def_bs);
    free(use_bs);
    free(div_pos);
    free(call_pos);
    free(bb_end);
    free(bb_start);
    return true;
}
