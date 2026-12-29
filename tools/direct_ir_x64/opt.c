#include "ir.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================================
 * CFG Construction & Dominator Tree (Cooper-Harvey-Kennedy)
 * ============================================================================ */

static void bb_add_edge(BasicBlock *from, BasicBlock *to) {
    /* Avoid duplicate edges */
    for (uint32_t i = 0; i < from->nsuccs; i++) {
        if (from->succs[i] == to->id) return;
    }
    if (from->nsuccs == from->succs_cap) {
        from->succs_cap = from->succs_cap ? from->succs_cap * 2 : 4;
        from->succs = (int32_t *)realloc(from->succs, from->succs_cap * sizeof(int32_t));
    }
    from->succs[from->nsuccs++] = to->id;

    if (to->npreds == to->preds_cap) {
        to->preds_cap = to->preds_cap ? to->preds_cap * 2 : 4;
        to->preds = (int32_t *)realloc(to->preds, to->preds_cap * sizeof(int32_t));
    }
    to->preds[to->npreds++] = from->id;
}

void ir_rebuild_cfg(IrModule *m, IrFunction *f) {
    (void)m;
    for (uint32_t i = 0; i < f->nblocks; i++) {
        f->blocks[i]->id = (int32_t)i;
        f->blocks[i]->npreds = 0;
        f->blocks[i]->nsuccs = 0;
        f->blocks[i]->reachable = false;
        f->blocks[i]->idom = -1;
    }
    for (uint32_t i = 0; i < f->nblocks; i++) {
        BasicBlock *bb = f->blocks[i];
        Inst *term = bb->last;
        if (!term) continue;
        if (term->op == IR_BR) {
            if (term->br_true >= 0 && (uint32_t)term->br_true < f->nblocks)
                bb_add_edge(bb, f->blocks[term->br_true]);
        } else if (term->op == IR_CONDBR) {
            if (term->br_true >= 0 && (uint32_t)term->br_true < f->nblocks)
                bb_add_edge(bb, f->blocks[term->br_true]);
            if (term->br_false >= 0 && (uint32_t)term->br_false < f->nblocks)
                bb_add_edge(bb, f->blocks[term->br_false]);
        } else if (term->op == IR_SWITCH) {
            if (term->br_true >= 0 && (uint32_t)term->br_true < f->nblocks)
                bb_add_edge(bb, f->blocks[term->br_true]);
            for (uint32_t c = 0; c < term->sw_ncases; c++) {
                int32_t tid = term->sw_cases[c].block_id;
                if (tid >= 0 && (uint32_t)tid < f->nblocks)
                    bb_add_edge(bb, f->blocks[tid]);
            }
        }
    }
    if (f->nblocks == 0) return;
    /* BFS reachability from block 0 */
    int32_t *q = (int32_t *)malloc(f->nblocks * sizeof(int32_t));
    uint32_t qh = 0, qt = 0;
    f->blocks[0]->reachable = true;
    q[qt++] = 0;
    while (qh < qt) {
        BasicBlock *bb = f->blocks[q[qh++]];
        for (uint32_t i = 0; i < bb->nsuccs; i++) {
            int32_t s = bb->succs[i];
            if (!f->blocks[s]->reachable) {
                f->blocks[s]->reachable = true;
                q[qt++] = s;
            }
        }
    }
    free(q);
}

static void dfs_postorder(IrFunction *f, int32_t b, bool *vis, int32_t *po, uint32_t *po_cnt) {
    vis[b] = true;
    BasicBlock *bb = f->blocks[b];
    for (uint32_t i = 0; i < bb->nsuccs; i++) {
        int32_t s = bb->succs[i];
        if (!vis[s]) dfs_postorder(f, s, vis, po, po_cnt);
    }
    po[(*po_cnt)++] = b;
}

/* Reorder reachable blocks into Reverse Postorder (RPO) from block 0 so every
 * dominating SSA definition precedes all dominated uses even after inlining splits blocks. */
static void order_blocks_rpo(IrModule *m, IrFunction *f) {
    uint32_t nb = f->nblocks;
    if (nb <= 1) return;
    ir_rebuild_cfg(m, f);

    bool *vis = (bool *)calloc(nb, sizeof(bool));
    int32_t *po = (int32_t *)malloc(nb * sizeof(int32_t));
    uint32_t po_cnt = 0;
    dfs_postorder(f, 0, vis, po, &po_cnt);

    BasicBlock **reord = (BasicBlock **)malloc(nb * sizeof(BasicBlock *));
    int32_t *remap = (int32_t *)malloc(nb * sizeof(int32_t));
    uint32_t out = 0;

    for (uint32_t i = 0; i < po_cnt; i++) {
        int32_t bid = po[po_cnt - 1u - i];
        remap[bid] = (int32_t)out;
        reord[out] = f->blocks[bid];
        reord[out]->id = (int32_t)out;
        out++;
    }
    for (uint32_t i = 0; i < nb; i++) {
        if (!vis[i]) {
            remap[i] = (int32_t)out;
            reord[out] = f->blocks[i];
            reord[out]->id = (int32_t)out;
            out++;
        }
    }

    memcpy(f->blocks, reord, nb * sizeof(BasicBlock *));
    for (uint32_t i = 0; i < nb; i++) {
        for (Inst *in = f->blocks[i]->first; in; in = in->next) {
            if (in->op == IR_BR || in->op == IR_CONDBR || in->op == IR_SWITCH) {
                if (in->br_true >= 0) in->br_true = remap[in->br_true];
                if (in->br_false >= 0) in->br_false = remap[in->br_false];
                for (uint32_t c = 0; c < in->sw_ncases; c++)
                    if (in->sw_cases[c].block_id >= 0)
                        in->sw_cases[c].block_id = remap[in->sw_cases[c].block_id];
            } else if (in->op == IR_PHI) {
                for (uint32_t k = 0; k < in->phi_nin; k++)
                    if (in->phi_in[k].block_id >= 0)
                        in->phi_in[k].block_id = remap[in->phi_in[k].block_id];
            }
        }
    }
    free(vis);
    free(po);
    free(reord);
    free(remap);
    ir_rebuild_cfg(m, f);
}

static int32_t dom_intersect(int32_t b1, int32_t b2, const int32_t *idom, const int32_t *rpo_idx) {
    while (b1 != b2) {
        while (rpo_idx[b1] > rpo_idx[b2]) b1 = idom[b1];
        while (rpo_idx[b2] > rpo_idx[b1]) b2 = idom[b2];
    }
    return b1;
}

static void compute_dominators(IrFunction *f) {
    uint32_t nb = f->nblocks;
    if (nb == 0) return;
    bool *vis = (bool *)calloc(nb, sizeof(bool));
    int32_t *po = (int32_t *)malloc(nb * sizeof(int32_t));
    uint32_t po_cnt = 0;
    dfs_postorder(f, 0, vis, po, &po_cnt);

    int32_t *rpo = (int32_t *)malloc(po_cnt * sizeof(int32_t));
    int32_t *rpo_idx = (int32_t *)malloc(nb * sizeof(int32_t));
    int32_t *idom = (int32_t *)malloc(nb * sizeof(int32_t));
    for (uint32_t i = 0; i < nb; i++) { rpo_idx[i] = -1; idom[i] = -1; }
    for (uint32_t i = 0; i < po_cnt; i++) {
        rpo[i] = po[po_cnt - 1 - i];
        rpo_idx[rpo[i]] = (int32_t)i;
    }
    idom[0] = 0;

    bool changed = true;
    while (changed) {
        changed = false;
        for (uint32_t i = 1; i < po_cnt; i++) {
            int32_t b = rpo[i];
            BasicBlock *bb = f->blocks[b];
            int32_t new_idom = -1;
            for (uint32_t p = 0; p < bb->npreds; p++) {
                int32_t pred = bb->preds[p];
                if (idom[pred] != -1) {
                    if (new_idom == -1) new_idom = pred;
                    else new_idom = dom_intersect(pred, new_idom, idom, rpo_idx);
                }
            }
            if (new_idom != -1 && idom[b] != new_idom) {
                idom[b] = new_idom;
                changed = true;
            }
        }
    }

    for (uint32_t i = 0; i < nb; i++) {
        f->blocks[i]->idom = idom[i];
    }
    free(vis);
    free(po);
    free(rpo);
    free(rpo_idx);
    free(idom);
}

/* ============================================================================
 * Pass 1: Reachability from @main & Honest Unsupported Feature Checking
 * ============================================================================ */

static void mark_global_reachable(IrModule *m, int32_t gidx);
static void mark_func_reachable(IrModule *m, int32_t fidx);

static void mark_operand_reachable(IrModule *m, const Operand *op) {
    if (op->kind != OP_GLOBAL) return;
    if (op->sym.global_idx >= 0) mark_global_reachable(m, op->sym.global_idx);
    if (op->sym.func_idx >= 0) mark_func_reachable(m, op->sym.func_idx);
}

static void mark_global_reachable(IrModule *m, int32_t gidx) {
    if (gidx < 0 || (uint32_t)gidx >= m->nglobals) return;
    IrGlobal *g = &m->globals[gidx];
    if (g->reachable) return;
    g->reachable = true;
    for (uint32_t r = 0; r < g->nrelocs; r++) {
        if (g->relocs[r].target_global >= 0) mark_global_reachable(m, g->relocs[r].target_global);
        if (g->relocs[r].target_func >= 0) mark_func_reachable(m, g->relocs[r].target_func);
    }
}

static void mark_func_reachable(IrModule *m, int32_t fidx) {
    if (fidx < 0 || (uint32_t)fidx >= m->nfuncs) return;
    IrFunction *f = &m->funcs[fidx];
    if (f->reachable) return;
    f->reachable = true;
    if (!f->is_defined) return;
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            mark_operand_reachable(m, &in->a);
            mark_operand_reachable(m, &in->b);
            mark_operand_reachable(m, &in->c);
            mark_operand_reachable(m, &in->callee_ptr);
            if (in->op == IR_CALL && in->callee_func_idx >= 0) {
                mark_func_reachable(m, in->callee_func_idx);
            }
            for (uint32_t k = 0; k < in->gep_nindices; k++)
                mark_operand_reachable(m, &in->gep_indices[k]);
            for (uint32_t k = 0; k < in->phi_nin; k++)
                mark_operand_reachable(m, &in->phi_in[k].val);
            for (uint32_t k = 0; k < in->call_nargs; k++)
                mark_operand_reachable(m, &in->call_args[k]);
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                mark_operand_reachable(m, &in->vec_loop->init);
                mark_operand_reachable(m, &in->vec_loop->ub);
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) {
                    mark_operand_reachable(m, &in->vec_loop->bases[k]);
                    if (in->vec_loop->base_offs) mark_operand_reachable(m, &in->vec_loop->base_offs[k]);
                }
                for (uint32_t k = 0; k < in->vec_loop->ninv_fps; k++)
                    mark_operand_reachable(m, &in->vec_loop->inv_fps[k]);
                for (uint32_t k = 0; k < in->vec_loop->nchecks; k++) {
                    if (in->vec_loop->checks[k].has_off)
                        mark_operand_reachable(m, &in->vec_loop->checks[k].off);
                    mark_operand_reachable(m, &in->vec_loop->checks[k].limit);
                }
            }
        }
    }
}

static bool validate_type_supported(IrModule *m, IrFunction *f, IrType *t, int line) {
    if (!t) return true;
    if (t->kind == TY_VECTOR) {
        ir_set_error(&m->err, line, "function '@%s': unsupported vector/wide type (SIMD vectors not lowered yet)", f->name);
        return false;
    }
    if (t->kind == TY_STRUCT) {
        for (uint32_t i = 0; i < t->nfields; i++) {
            if (!validate_type_supported(m, f, t->fields[i], line)) return false;
        }
    }
    if (t->kind == TY_ARRAY) {
        return validate_type_supported(m, f, t->elem, line);
    }
    return true;
}

static void refresh_reachability(IrModule *m) {
    for (uint32_t i = 0; i < m->nfuncs; i++) m->funcs[i].reachable = false;
    for (uint32_t i = 0; i < m->nglobals; i++) m->globals[i].reachable = false;
    mark_func_reachable(m, m->main_func_idx);
    /* A relocatable object may export functions and data used by other objects. */
    if (m->target == TARGET_SYSV_LINUX) {
        for (uint32_t i = 0; i < m->nfuncs; i++)
            if (m->funcs[i].is_defined && !m->funcs[i].is_internal) mark_func_reachable(m, (int32_t)i);
        for (uint32_t i = 0; i < m->nglobals; i++)
            if (!m->globals[i].is_internal && !m->globals[i].is_external) mark_global_reachable(m, (int32_t)i);
    }
}

static bool check_reachable_validity(IrModule *m) {
    if (m->main_func_idx < 0 && m->target == TARGET_WIN64) {
        ir_set_error(&m->err, 1, "module does not define '@main'");
        return false;
    }
    refresh_reachability(m);

    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->reachable) continue;
        if (f->has_unsupported) {
            ir_set_error(&m->err, f->unsupported_line, "function '@%s': %s", f->name, f->unsupported_msg);
            return false;
        }
        if (!f->is_defined) continue;
        if (!validate_type_supported(m, f, f->ret_ty, 0)) return false;
        for (uint32_t p = 0; p < f->nparams; p++) {
            if (!validate_type_supported(m, f, f->params[p].ty, 0)) return false;
        }
        for (uint32_t bi = 0; bi < f->nblocks; bi++) {
            for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
                if (!validate_type_supported(m, f, in->ty, in->line)) return false;
                if (in->op == IR_ALLOCA && !validate_type_supported(m, f, in->alloca_ty, in->line))
                    return false;
            }
        }
    }
    return true;
}

/* ============================================================================
 * Pass 2: Struct Value & Internal Struct ABI Scalarization
 * ============================================================================ */

static Operand make_zero_operand(IrType *ty) {
    Operand op;
    memset(&op, 0, sizeof(op));
    op.ty = ty;
    if (type_is_float(ty)) {
        op.kind = OP_IMM_F;
        op.imm_f_bits = 0;
    } else if (type_is_ptr(ty)) {
        op.kind = OP_NULL;
    } else {
        op.kind = OP_IMM_I;
        op.imm_i = 0;
    }
    return op;
}

static Operand make_vreg_operand(int32_t vreg, IrType *ty) {
    Operand op;
    memset(&op, 0, sizeof(op));
    op.kind = OP_VREG;
    op.vreg = vreg;
    op.ty = ty;
    return op;
}

#define MAX_STRUCT_LEAVES 64

static bool struct_collect_leaves_rec(const IrType *t, uint32_t base_off,
                                      IrType **out_tys, uint32_t *out_offs,
                                      uint32_t *cnt, int depth) {
    if (!t || depth > 16) return false;
    if (type_is_scalar(t)) {
        if (*cnt >= MAX_STRUCT_LEAVES) return false;
        if (out_tys) out_tys[*cnt] = (IrType *)t;
        if (out_offs) out_offs[*cnt] = base_off;
        (*cnt)++;
        return true;
    }
    if (t->kind == TY_STRUCT && !t->is_opaque) {
        for (uint32_t i = 0; i < t->nfields; i++) {
            if (!struct_collect_leaves_rec(t->fields[i], base_off + t->field_offsets[i],
                                           out_tys, out_offs, cnt, depth + 1)) {
                return false;
            }
        }
        return true;
    }
    return false;
}

static bool struct_can_flatten(const IrType *t) {
    if (!t || t->kind != TY_STRUCT || t->is_opaque) return false;
    uint32_t cnt = 0;
    return struct_collect_leaves_rec(t, 0, NULL, NULL, &cnt, 0);
}

static uint32_t struct_collect_leaves(const IrType *t, IrType **out_tys, uint32_t *out_offs) {
    uint32_t cnt = 0;
    if (!struct_collect_leaves_rec(t, 0, out_tys, out_offs, &cnt, 0)) return UINT32_MAX;
    return cnt;
}

static bool struct_sub_range(const IrType *t, const uint32_t *indices, uint32_t nindices,
                             IrType **out_sub_ty, uint32_t *out_start, uint32_t *out_cnt) {
    const IrType *cur = t;
    uint32_t start = 0;
    for (uint32_t d = 0; d < nindices; d++) {
        if (!cur || cur->kind != TY_STRUCT || indices[d] >= cur->nfields) return false;
        for (uint32_t k = 0; k < indices[d]; k++) {
            uint32_t sub = 0;
            if (!struct_collect_leaves_rec(cur->fields[k], 0, NULL, NULL, &sub, 0)) return false;
            start += sub;
        }
        cur = cur->fields[indices[d]];
    }
    uint32_t cnt = 0;
    if (!struct_collect_leaves_rec(cur, 0, NULL, NULL, &cnt, 0)) return false;
    *out_sub_ty = (IrType *)cur;
    *out_start = start;
    *out_cnt = cnt;
    return true;
}

static bool is_overflow_intrinsic_name(const char *n) {
    if (!n || strncmp(n, "llvm.", 5) != 0) return false;
    return strcmp(n, "llvm.sadd.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.ssub.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.smul.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.uadd.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.usub.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.umul.with.overflow.i64") == 0 ||
           strcmp(n, "llvm.sadd.with.overflow.i32") == 0 ||
           strcmp(n, "llvm.ssub.with.overflow.i32") == 0 ||
           strcmp(n, "llvm.smul.with.overflow.i32") == 0 ||
           strcmp(n, "llvm.uadd.with.overflow.i32") == 0 ||
           strcmp(n, "llvm.usub.with.overflow.i32") == 0 ||
           strcmp(n, "llvm.umul.with.overflow.i32") == 0;
}

/* LLVM IR exposes scalar leaves (including C ABI coercions), not C source
 * structs. X86 returns integer leaves in RAX/RDX/RCX and scalar floats in
 * XMM0/1. Larger Thea records use a hidden pointer before ordinary args. */
static bool register_result(TargetABI target, IrType **types, uint32_t n) {
    uint32_t fp = 0;
    for (uint32_t i = 0; i < n; i++) fp += type_is_float(types[i]);
    if (target == TARGET_WIN64) return n == 2 && !fp;
    return n >= 2 && n - fp <= 3 && fp <= 2;
}

static bool prepare_struct_abis(IrModule *m) {
    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->reachable || !f->is_defined || !f->ret_ty || f->ret_ty->kind != TY_STRUCT) continue;
        IrType *types[MAX_STRUCT_LEAVES];
        uint32_t offsets[MAX_STRUCT_LEAVES];
        uint32_t n = struct_collect_leaves(f->ret_ty, types, offsets);
        if (n == UINT32_MAX) {
            ir_set_error(&m->err, 0, "function '@%s': unsupported aggregate return type", f->name);
            return false;
        }
        f->returns_multi = register_result(m->target, types, n);
        f->uses_sret = n > 1 && !f->returns_multi;
    }
    return true;
}

typedef struct FieldTuple {
    Operand *elems;
    uint32_t count;
} FieldTuple;

static bool lower_structs_in_function(IrModule *m, IrFunction *f) {
    /* Quick check: does this function touch any TY_STRUCT at all? */
    bool has_struct = (f->ret_ty && f->ret_ty->kind == TY_STRUCT);
    for (uint32_t p = 0; p < f->nparams && !has_struct; p++)
        if (f->params[p].ty && f->params[p].ty->kind == TY_STRUCT) has_struct = true;
    for (uint32_t bi = 0; bi < f->nblocks && !has_struct; bi++) {
        for (Inst *in = f->blocks[bi]->first; in && !has_struct; in = in->next) {
            if ((in->ty && in->ty->kind == TY_STRUCT) ||
                (in->op == IR_ALLOCA && in->alloca_ty && in->alloca_ty->kind == TY_STRUCT)) {
                has_struct = true;
            }
            if (in->op == IR_CALL && !has_struct) {
                for (uint32_t k = 0; k < in->call_nargs; k++) {
                    if (in->call_args[k].ty && in->call_args[k].ty->kind == TY_STRUCT) {
                        has_struct = true;
                        break;
                    }
                }
            }
        }
    }
    if (!has_struct) return true;

    uint32_t orig_nvregs = f->nvregs;
    FieldTuple *vmap = (FieldTuple *)calloc(orig_nvregs + 64, sizeof(FieldTuple));
    uint32_t vmap_cap = orig_nvregs + 64;

    /* Map struct allocas that can be SROA'd to array of scalar leaf alloca vregs */
    int32_t **sroa_allocas = (int32_t **)calloc(orig_nvregs + 64, sizeof(int32_t *));
    IrType **sroa_types = (IrType **)calloc(orig_nvregs + 64, sizeof(IrType *));

    /* Check which struct allocas only have load/store of that exact struct type */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_ALLOCA && in->alloca_count == 1 && struct_can_flatten(in->alloca_ty)) {
                int32_t av = in->dst;
                bool ok = true;
                for (uint32_t b2 = 0; b2 < f->nblocks && ok; b2++) {
                    for (Inst *u = f->blocks[b2]->first; u; u = u->next) {
                        if (u == in) continue;
                        if (u->op == IR_LOAD && u->a.kind == OP_VREG && u->a.vreg == av) {
                            if (u->ty != in->alloca_ty) ok = false;
                            continue;
                        }
                        if (u->op == IR_STORE && u->b.kind == OP_VREG && u->b.vreg == av) {
                            if (u->ty != in->alloca_ty) ok = false;
                            if (u->a.kind == OP_VREG && u->a.vreg == av) ok = false;
                            continue;
                        }
                        if ((u->a.kind == OP_VREG && u->a.vreg == av) ||
                            (u->b.kind == OP_VREG && u->b.vreg == av) ||
                            (u->c.kind == OP_VREG && u->c.vreg == av) ||
                            (u->callee_ptr.kind == OP_VREG && u->callee_ptr.vreg == av)) ok = false;
                        for (uint32_t k = 0; k < u->gep_nindices; k++)
                            if (u->gep_indices[k].kind == OP_VREG && u->gep_indices[k].vreg == av) ok = false;
                        for (uint32_t k = 0; k < u->phi_nin; k++)
                            if (u->phi_in[k].val.kind == OP_VREG && u->phi_in[k].val.vreg == av) ok = false;
                        for (uint32_t k = 0; k < u->call_nargs; k++)
                            if (u->call_args[k].kind == OP_VREG && u->call_args[k].vreg == av) ok = false;
                    }
                }
                if (ok) {
                    IrType *ltys[MAX_STRUCT_LEAVES];
                    uint32_t loffs[MAX_STRUCT_LEAVES];
                    uint32_t nl = struct_collect_leaves(in->alloca_ty, ltys, loffs);
                    if (nl != UINT32_MAX && nl > 0) {
                        sroa_allocas[av] = (int32_t *)arena_alloc(&m->arena, nl * sizeof(int32_t), _Alignof(int32_t));
                        sroa_types[av] = in->alloca_ty;
                        for (uint32_t k = 0; k < nl; k++) {
                            int32_t sv = func_new_vreg(m, f, m->ty_ptr, NULL);
                            Inst *sa = inst_new(m, IR_ALLOCA, m->ty_ptr, sv, in->line);
                            sa->alloca_ty = ltys[k];
                            sa->alloca_count = 1;
                            bb_insert_before(f->blocks[bi], in, sa);
                            sroa_allocas[av][k] = sv;
                        }
                        in->dead = true;
                    }
                }
            }
        }
    }

    /* Rewrite function parameters: flatten struct params into scalar leaves, prepend sret if needed */
    IrParam *new_params = NULL;
    uint32_t nnew = 0, cap = 0;
    if (f->uses_sret) {
        int32_t sv = func_new_vreg(m, f, m->ty_ptr, "__sret");
        f->vregs[sv].is_param = true;
        f->vregs[sv].param_index = 0;
        f->sret_vreg = sv;
        cap = 8;
        new_params = (IrParam *)malloc(cap * sizeof(IrParam));
        new_params[nnew].name = "__sret";
        new_params[nnew].ty = m->ty_ptr;
        new_params[nnew].vreg = sv;
        nnew++;
    }
    for (uint32_t p = 0; p < f->nparams; p++) {
        IrType *pty = f->params[p].ty;
        if (pty->kind == TY_STRUCT) {
            IrType *ltys[MAX_STRUCT_LEAVES];
            uint32_t loffs[MAX_STRUCT_LEAVES];
            uint32_t nl = struct_collect_leaves(pty, ltys, loffs);
            if (nl == UINT32_MAX) {
                free(new_params); free(vmap); free(sroa_allocas); free(sroa_types);
                ir_set_error(&m->err, 0, "function '@%s': unsupported aggregate parameter type", f->name);
                return false;
            }
            Operand *elems = nl ? (Operand *)arena_alloc(&m->arena, nl * sizeof(Operand), _Alignof(Operand)) : NULL;
            for (uint32_t k = 0; k < nl; k++) {
                int32_t fv = func_new_vreg(m, f, ltys[k], NULL);
                f->vregs[fv].is_param = true;
                f->vregs[fv].param_index = (int32_t)nnew;
                if (nnew == cap) { cap = cap ? cap * 2 : 8; new_params = (IrParam *)realloc(new_params, cap * sizeof(IrParam)); }
                new_params[nnew].name = NULL;
                new_params[nnew].ty = ltys[k];
                new_params[nnew].vreg = fv;
                nnew++;
                elems[k] = make_vreg_operand(fv, ltys[k]);
            }
            int32_t orig_v = f->params[p].vreg;
            if (orig_v >= 0 && (uint32_t)orig_v < vmap_cap) {
                vmap[orig_v].elems = elems;
                vmap[orig_v].count = nl;
            }
        } else {
            int32_t orig_v = f->params[p].vreg;
            if (orig_v >= 0) {
                f->vregs[orig_v].is_param = true;
                f->vregs[orig_v].param_index = (int32_t)nnew;
            }
            if (nnew == cap) { cap = cap ? cap * 2 : 8; new_params = (IrParam *)realloc(new_params, cap * sizeof(IrParam)); }
            new_params[nnew] = f->params[p];
            nnew++;
        }
    }
    if (nnew > 0) {
        f->params = (IrParam *)arena_alloc(&m->arena, nnew * sizeof(IrParam), _Alignof(IrParam));
        memcpy(f->params, new_params, nnew * sizeof(IrParam));
        f->nparams = nnew;
    } else {
        f->params = NULL;
        f->nparams = 0;
    }
    free(new_params);

    /* Pre-create leaf vregs for struct PHIs so forward/cyclic references work */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_PHI && in->ty && in->ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                if (nl == UINT32_MAX) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported aggregate PHI", f->name);
                    return false;
                }
                Operand *elems = nl ? (Operand *)arena_alloc(&m->arena, nl * sizeof(Operand), _Alignof(Operand)) : NULL;
                for (uint32_t k = 0; k < nl; k++) {
                    int32_t fv = func_new_vreg(m, f, ltys[k], NULL);
                    elems[k] = make_vreg_operand(fv, ltys[k]);
                }
                vmap[in->dst].elems = elems;
                vmap[in->dst].count = nl;
            }
        }
    }

    /* Helper macro to look up struct operand's k-th scalar leaf */
    #define GET_STRUCT_LEAF(op_expr, leaf_ty_expr, k_idx) \
        (((op_expr).kind == OP_VREG && (uint32_t)(op_expr).vreg < vmap_cap && vmap[(op_expr).vreg].elems && \
          (k_idx) < vmap[(op_expr).vreg].count) \
            ? vmap[(op_expr).vreg].elems[(k_idx)] \
            : make_zero_operand((leaf_ty_expr)))

    /* Walk instructions to scalarize all (possibly nested) struct operations */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        for (Inst *in = bb->first; in; ) {
            Inst *next = in->next;
            if (in->dead) {
                bb_remove(bb, in);
                in = next;
                continue;
            }

            if (in->op == IR_INSERTVALUE && in->ty && in->ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                IrType *sub_ty = NULL;
                uint32_t sub_start = 0, sub_cnt = 0;
                if (nl == UINT32_MAX ||
                    !struct_sub_range(in->ty, in->agg_indices, in->agg_nindices, &sub_ty, &sub_start, &sub_cnt)) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported insertvalue aggregate", f->name);
                    return false;
                }
                Operand *elems = nl ? (Operand *)arena_alloc(&m->arena, nl * sizeof(Operand), _Alignof(Operand)) : NULL;
                for (uint32_t k = 0; k < nl; k++) {
                    elems[k] = GET_STRUCT_LEAF(in->a, ltys[k], k);
                }
                if (sub_ty->kind == TY_STRUCT) {
                    for (uint32_t k = 0; k < sub_cnt; k++) {
                        elems[sub_start + k] = GET_STRUCT_LEAF(in->b, ltys[sub_start + k], k);
                    }
                } else if (sub_cnt == 1) {
                    elems[sub_start] = in->b;
                }
                vmap[in->dst].elems = elems;
                vmap[in->dst].count = nl;
                bb_remove(bb, in);
                in = next;
                continue;
            }

            if (in->op == IR_EXTRACTVALUE && in->a.ty && in->a.ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->a.ty, ltys, loffs);
                IrType *sub_ty = NULL;
                uint32_t sub_start = 0, sub_cnt = 0;
                if (nl == UINT32_MAX ||
                    !struct_sub_range(in->a.ty, in->agg_indices, in->agg_nindices, &sub_ty, &sub_start, &sub_cnt)) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported extractvalue aggregate", f->name);
                    return false;
                }
                if (sub_ty->kind == TY_STRUCT) {
                    Operand *elems = sub_cnt ? (Operand *)arena_alloc(&m->arena, sub_cnt * sizeof(Operand), _Alignof(Operand)) : NULL;
                    for (uint32_t k = 0; k < sub_cnt; k++) {
                        elems[k] = GET_STRUCT_LEAF(in->a, ltys[sub_start + k], sub_start + k);
                    }
                    vmap[in->dst].elems = elems;
                    vmap[in->dst].count = sub_cnt;
                    bb_remove(bb, in);
                    in = next;
                    continue;
                }
                Operand val = GET_STRUCT_LEAF(in->a, ltys[sub_start], sub_start);
                in->op = IR_COPY;
                in->a = val;
                in->b.kind = OP_NONE;
                in = next;
                continue;
            }

            if (in->op == IR_LOAD && in->ty && in->ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                if (nl == UINT32_MAX) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported aggregate load", f->name);
                    return false;
                }
                Operand *elems = nl ? (Operand *)arena_alloc(&m->arena, nl * sizeof(Operand), _Alignof(Operand)) : NULL;
                int32_t av = (in->a.kind == OP_VREG && (uint32_t)in->a.vreg < orig_nvregs) ? in->a.vreg : -1;
                if (av >= 0 && sroa_allocas[av]) {
                    for (uint32_t k = 0; k < nl; k++) {
                        int32_t fv = func_new_vreg(m, f, ltys[k], NULL);
                        Inst *ld = inst_new(m, IR_LOAD, ltys[k], fv, in->line);
                        ld->a = make_vreg_operand(sroa_allocas[av][k], m->ty_ptr);
                        ld->align = ltys[k]->align;
                        bb_insert_before(bb, in, ld);
                        elems[k] = make_vreg_operand(fv, ltys[k]);
                    }
                } else {
                    for (uint32_t k = 0; k < nl; k++) {
                        Operand ptr_op = in->a;
                        if (loffs[k] != 0) {
                            int32_t pv = func_new_vreg(m, f, m->ty_ptr, NULL);
                            Inst *gep = inst_new(m, IR_GEP, m->ty_ptr, pv, in->line);
                            gep->gep_base_ty = m->ty_i8;
                            gep->a = in->a;
                            gep->gep_nindices = 1;
                            gep->gep_indices = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
                            gep->gep_indices[0].kind = OP_IMM_I;
                            gep->gep_indices[0].ty = m->ty_i64;
                            gep->gep_indices[0].imm_i = loffs[k];
                            bb_insert_before(bb, in, gep);
                            ptr_op = make_vreg_operand(pv, m->ty_ptr);
                        }
                        int32_t fv = func_new_vreg(m, f, ltys[k], NULL);
                        Inst *ld = inst_new(m, IR_LOAD, ltys[k], fv, in->line);
                        ld->a = ptr_op;
                        ld->align = ltys[k]->align;
                        bb_insert_before(bb, in, ld);
                        elems[k] = make_vreg_operand(fv, ltys[k]);
                    }
                }
                vmap[in->dst].elems = elems;
                vmap[in->dst].count = nl;
                bb_remove(bb, in);
                in = next;
                continue;
            }

            if (in->op == IR_STORE && in->ty && in->ty->kind == TY_STRUCT) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                if (nl == UINT32_MAX) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported aggregate store", f->name);
                    return false;
                }
                int32_t av = (in->b.kind == OP_VREG && (uint32_t)in->b.vreg < orig_nvregs) ? in->b.vreg : -1;
                if (av >= 0 && sroa_allocas[av]) {
                    for (uint32_t k = 0; k < nl; k++) {
                        Inst *st = inst_new(m, IR_STORE, ltys[k], -1, in->line);
                        st->a = GET_STRUCT_LEAF(in->a, ltys[k], k);
                        st->b = make_vreg_operand(sroa_allocas[av][k], m->ty_ptr);
                        st->align = ltys[k]->align;
                        bb_insert_before(bb, in, st);
                    }
                } else {
                    for (uint32_t k = 0; k < nl; k++) {
                        Operand ptr_op = in->b;
                        if (loffs[k] != 0) {
                            int32_t pv = func_new_vreg(m, f, m->ty_ptr, NULL);
                            Inst *gep = inst_new(m, IR_GEP, m->ty_ptr, pv, in->line);
                            gep->gep_base_ty = m->ty_i8;
                            gep->a = in->b;
                            gep->gep_nindices = 1;
                            gep->gep_indices = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
                            gep->gep_indices[0].kind = OP_IMM_I;
                            gep->gep_indices[0].ty = m->ty_i64;
                            gep->gep_indices[0].imm_i = loffs[k];
                            bb_insert_before(bb, in, gep);
                            ptr_op = make_vreg_operand(pv, m->ty_ptr);
                        }
                        Inst *st = inst_new(m, IR_STORE, ltys[k], -1, in->line);
                        st->a = GET_STRUCT_LEAF(in->a, ltys[k], k);
                        st->b = ptr_op;
                        st->align = ltys[k]->align;
                        bb_insert_before(bb, in, st);
                    }
                }
                bb_remove(bb, in);
                in = next;
                continue;
            }

            if (in->op == IR_SELECT && in->ty && in->ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                if (nl == UINT32_MAX) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported aggregate select", f->name);
                    return false;
                }
                Operand *elems = nl ? (Operand *)arena_alloc(&m->arena, nl * sizeof(Operand), _Alignof(Operand)) : NULL;
                for (uint32_t k = 0; k < nl; k++) {
                    int32_t fv = func_new_vreg(m, f, ltys[k], NULL);
                    Inst *sel = inst_new(m, IR_SELECT, ltys[k], fv, in->line);
                    sel->a = in->a;
                    sel->b = GET_STRUCT_LEAF(in->b, ltys[k], k);
                    sel->c = GET_STRUCT_LEAF(in->c, ltys[k], k);
                    bb_insert_before(bb, in, sel);
                    elems[k] = make_vreg_operand(fv, ltys[k]);
                }
                vmap[in->dst].elems = elems;
                vmap[in->dst].count = nl;
                bb_remove(bb, in);
                in = next;
                continue;
            }

            if (in->op == IR_CALL) {
                bool has_sarg = false;
                for (uint32_t k = 0; k < in->call_nargs; k++)
                    if (in->call_args[k].ty && in->call_args[k].ty->kind == TY_STRUCT) has_sarg = true;
                bool has_sret = (in->ty && in->ty->kind == TY_STRUCT);
                if (has_sarg || has_sret) {
                    IrFunction *callee = (in->callee_func_idx >= 0) ? &m->funcs[in->callee_func_idx] : NULL;
                    IrType *rty = in->ty;
                    IrType *r_ltys[MAX_STRUCT_LEAVES];
                    uint32_t r_loffs[MAX_STRUCT_LEAVES];
                    uint32_t r_nl = 0;
                    bool call_uses_sret = false;
                    if (has_sret) {
                        r_nl = struct_collect_leaves(rty, r_ltys, r_loffs);
                        if (r_nl == UINT32_MAX) {
                            ir_set_error(&m->err, in->line,
                                         "function '@%s': unsupported aggregate return type in call",
                                         f->name);
                            free(vmap); free(sroa_allocas); free(sroa_types);
                            return false;
                        }
                        if (m->target == TARGET_WIN64 && callee && !callee->is_defined &&
                            !is_overflow_intrinsic_name(callee->name)) {
                            ir_set_error(&m->err, in->line,
                                         "function '@%s': external function '@%s' returning struct by value is not supported",
                                         f->name, callee->name);
                            free(vmap); free(sroa_allocas); free(sroa_types);
                            return false;
                        }
                        call_uses_sret = r_nl > 1 && !register_result(m->target, r_ltys, r_nl);
                    }
                    Operand *fargs = NULL;
                    uint32_t nfargs = 0, acap = 0;
                    int32_t sret_alloca_v = -1;
                    if (has_sret && call_uses_sret) {
                        sret_alloca_v = func_new_vreg(m, f, m->ty_ptr, NULL);
                        Inst *sa = inst_new(m, IR_ALLOCA, m->ty_ptr, sret_alloca_v, in->line);
                        sa->alloca_ty = rty;
                        sa->alloca_count = 1;
                        bb_insert_before(f->blocks[0], f->blocks[0]->first, sa);
                        acap = 8;
                        fargs = (Operand *)malloc(acap * sizeof(Operand));
                        fargs[nfargs++] = make_vreg_operand(sret_alloca_v, m->ty_ptr);
                    }
                    for (uint32_t k = 0; k < in->call_nargs; k++) {
                        IrType *aty = in->call_args[k].ty;
                        if (aty && aty->kind == TY_STRUCT) {
                            IrType *a_ltys[MAX_STRUCT_LEAVES];
                            uint32_t a_loffs[MAX_STRUCT_LEAVES];
                            uint32_t a_nl = struct_collect_leaves(aty, a_ltys, a_loffs);
                            if (a_nl == UINT32_MAX) {
                                ir_set_error(&m->err, in->line,
                                             "function '@%s': unsupported aggregate argument type in call",
                                             f->name);
                                free(fargs); free(vmap); free(sroa_allocas); free(sroa_types);
                                return false;
                            }
                            for (uint32_t j = 0; j < a_nl; j++) {
                                if (nfargs == acap) { acap = acap ? acap * 2 : 8; fargs = (Operand *)realloc(fargs, acap * sizeof(Operand)); }
                                fargs[nfargs++] = GET_STRUCT_LEAF(in->call_args[k], a_ltys[j], j);
                            }
                        } else {
                            if (nfargs == acap) { acap = acap ? acap * 2 : 8; fargs = (Operand *)realloc(fargs, acap * sizeof(Operand)); }
                            fargs[nfargs++] = in->call_args[k];
                        }
                    }
                    if (nfargs > 0) {
                        in->call_args = (Operand *)arena_alloc(&m->arena, nfargs * sizeof(Operand), _Alignof(Operand));
                        memcpy(in->call_args, fargs, nfargs * sizeof(Operand));
                        in->call_nargs = nfargs;
                    } else {
                        in->call_args = NULL;
                        in->call_nargs = 0;
                    }
                    free(fargs);

                    if (has_sret) {
                        int32_t orig_dst = in->dst;
                        if (r_nl == 0) {
                            in->ty = m->ty_void;
                            in->dst = -1;
                            if (orig_dst >= 0) {
                                vmap[orig_dst].elems = NULL;
                                vmap[orig_dst].count = 0;
                            }
                        } else if (r_nl == 1) {
                            in->ty = r_ltys[0];
                            if (orig_dst >= 0) {
                                int32_t r0 = func_new_vreg(m, f, r_ltys[0], NULL);
                                in->dst = r0;
                                Operand *elems = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
                                elems[0] = make_vreg_operand(r0, r_ltys[0]);
                                vmap[orig_dst].elems = elems;
                                vmap[orig_dst].count = 1;
                            }
                        } else if (!call_uses_sret) {
                            in->ty = r_ltys[0];
                            if (orig_dst >= 0) {
                                Operand *elems = arena_alloc(&m->arena, r_nl * sizeof(Operand), _Alignof(Operand));
                                in->call_nresults = r_nl;
                                in->call_dsts = arena_alloc(&m->arena, r_nl * sizeof(int32_t), _Alignof(int32_t));
                                for (uint32_t k = 0; k < r_nl; k++) {
                                    int32_t v = func_new_vreg(m, f, r_ltys[k], NULL);
                                    in->call_dsts[k] = v;
                                    elems[k] = make_vreg_operand(v, r_ltys[k]);
                                    if (!k) in->dst = v;
                                    else bb_insert_before(bb, next, inst_new(m, IR_GET_RET1, r_ltys[k], v, in->line));
                                }
                                vmap[orig_dst] = (FieldTuple){elems, r_nl};
                            }
                        } else {
                            /* call_uses_sret: sret_alloca_v is guaranteed >= 0 */
                            in->ty = m->ty_void;
                            in->dst = -1;
                            in->call_has_sret = true;
                            if (orig_dst >= 0) {
                                Operand *elems = (Operand *)arena_alloc(&m->arena, r_nl * sizeof(Operand), _Alignof(Operand));
                                for (uint32_t k = 0; k < r_nl; k++) {
                                    Operand ptr_op = make_vreg_operand(sret_alloca_v, m->ty_ptr);
                                    if (r_loffs[k] != 0) {
                                        int32_t pv = func_new_vreg(m, f, m->ty_ptr, NULL);
                                        Inst *gep = inst_new(m, IR_GEP, m->ty_ptr, pv, in->line);
                                        gep->gep_base_ty = m->ty_i8;
                                        gep->a = ptr_op;
                                        gep->gep_nindices = 1;
                                        gep->gep_indices = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
                                        gep->gep_indices[0].kind = OP_IMM_I;
                                        gep->gep_indices[0].ty = m->ty_i64;
                                        gep->gep_indices[0].imm_i = r_loffs[k];
                                        bb_insert_before(bb, next, gep);
                                        ptr_op = make_vreg_operand(pv, m->ty_ptr);
                                    }
                                    int32_t fv = func_new_vreg(m, f, r_ltys[k], NULL);
                                    Inst *ld = inst_new(m, IR_LOAD, r_ltys[k], fv, in->line);
                                    ld->a = ptr_op;
                                    ld->align = r_ltys[k]->align;
                                    bb_insert_before(bb, next, ld);
                                    elems[k] = make_vreg_operand(fv, r_ltys[k]);
                                }
                                vmap[orig_dst].elems = elems;
                                vmap[orig_dst].count = r_nl;
                            }
                        }
                    }
                }
                in = next;
                continue;
            }

            if (in->op == IR_RET && in->ty && in->ty->kind == TY_STRUCT) {
                IrType *r_ltys[MAX_STRUCT_LEAVES];
                uint32_t r_loffs[MAX_STRUCT_LEAVES];
                uint32_t r_nl = struct_collect_leaves(in->ty, r_ltys, r_loffs);
                if (r_nl == UINT32_MAX) {
                    free(vmap); free(sroa_allocas); free(sroa_types);
                    ir_set_error(&m->err, in->line, "function '@%s': unsupported aggregate ret", f->name);
                    return false;
                }
                if (r_nl == 0) {
                    in->ty = m->ty_void;
                    in->a.kind = OP_NONE;
                } else if (r_nl == 1) {
                    in->ty = r_ltys[0];
                    in->a = GET_STRUCT_LEAF(in->a, r_ltys[0], 0);
                } else if (f->returns_multi) {
                    in->call_nargs = r_nl;
                    in->call_args = arena_alloc(&m->arena, r_nl * sizeof(Operand), _Alignof(Operand));
                    for (uint32_t k = 0; k < r_nl; k++)
                        in->call_args[k] = GET_STRUCT_LEAF(in->a, r_ltys[k], k);
                    in->ty = m->ty_void;
                    in->a.kind = OP_NONE;
                } else {
                    for (uint32_t k = 0; k < r_nl; k++) {
                        Operand ptr_op = make_vreg_operand(f->sret_vreg, m->ty_ptr);
                        if (r_loffs[k] != 0) {
                            int32_t pv = func_new_vreg(m, f, m->ty_ptr, NULL);
                            Inst *gep = inst_new(m, IR_GEP, m->ty_ptr, pv, in->line);
                            gep->gep_base_ty = m->ty_i8;
                            gep->a = ptr_op;
                            gep->gep_nindices = 1;
                            gep->gep_indices = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
                            gep->gep_indices[0].kind = OP_IMM_I;
                            gep->gep_indices[0].ty = m->ty_i64;
                            gep->gep_indices[0].imm_i = r_loffs[k];
                            bb_insert_before(bb, in, gep);
                            ptr_op = make_vreg_operand(pv, m->ty_ptr);
                        }
                        Inst *st = inst_new(m, IR_STORE, r_ltys[k], -1, in->line);
                        st->a = GET_STRUCT_LEAF(in->a, r_ltys[k], k);
                        st->b = ptr_op;
                        st->align = r_ltys[k]->align;
                        bb_insert_before(bb, in, st);
                    }
                    /* SysV also returns the caller's result buffer address in RAX. */
                    if (m->target == TARGET_SYSV_LINUX) {
                        in->ty = m->ty_ptr;
                        in->a = make_vreg_operand(f->sret_vreg, m->ty_ptr);
                    } else {
                        in->ty = m->ty_void;
                        in->a.kind = OP_NONE;
                    }
                }
                in = next;
                continue;
            }

            in = next;
        }
    }

    /* Second pass: lower struct PHIs now that all vmap entries are populated */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        for (Inst *in = bb->first; in; ) {
            Inst *next = in->next;
            if (in->op == IR_PHI && in->ty && in->ty->kind == TY_STRUCT && in->dst >= 0) {
                IrType *ltys[MAX_STRUCT_LEAVES];
                uint32_t loffs[MAX_STRUCT_LEAVES];
                uint32_t nl = struct_collect_leaves(in->ty, ltys, loffs);
                for (uint32_t k = 0; k < nl; k++) {
                    int32_t dst_k = vmap[in->dst].elems[k].vreg;
                    Inst *phi = inst_new(m, IR_PHI, ltys[k], dst_k, in->line);
                    phi->phi_nin = in->phi_nin;
                    phi->phi_in = (PhiIncoming *)arena_alloc(&m->arena, in->phi_nin * sizeof(PhiIncoming), _Alignof(PhiIncoming));
                    for (uint32_t j = 0; j < in->phi_nin; j++) {
                        phi->phi_in[j].block_id = in->phi_in[j].block_id;
                        phi->phi_in[j].val = GET_STRUCT_LEAF(in->phi_in[j].val, ltys[k], k);
                    }
                    bb_insert_before(bb, in, phi);
                }
                bb_remove(bb, in);
            }
            in = next;
        }
    }

    #undef GET_STRUCT_LEAF

    if (f->ret_ty && f->ret_ty->kind == TY_STRUCT) {
        IrType *ltys[MAX_STRUCT_LEAVES];
        uint32_t loffs[MAX_STRUCT_LEAVES];
        uint32_t nl = struct_collect_leaves(f->ret_ty, ltys, loffs);
        if (nl == 0 || nl == UINT32_MAX || f->uses_sret) f->ret_ty = m->ty_void;
        else f->ret_ty = ltys[0];
    }

    free(vmap);
    free(sroa_allocas);
    free(sroa_types);
    return true;
}

/* ============================================================================
 * Pass 3: Classic SSA mem2reg (Promote Non-Escaping Scalar Allocas)
 * ============================================================================ */

typedef struct M2RCtx {
    IrModule *m;
    IrFunction *f;
    uint32_t nslots;
    int32_t *slot_vreg;
    IrType **slot_ty;
    int32_t *v2s;
    int32_t *dom_head;
    int32_t *dom_next;
    Operand **val_stack;
    uint32_t *stack_len;
    uint32_t *stack_cap;
    Inst **phi_for_block;
} M2RCtx;

static void m2r2_push(M2RCtx *c, uint32_t s, Operand op) {
    if (c->stack_len[s] == c->stack_cap[s]) {
        c->stack_cap[s] = c->stack_cap[s] ? c->stack_cap[s] * 2 : 16;
        c->val_stack[s] = (Operand *)realloc(c->val_stack[s], c->stack_cap[s] * sizeof(Operand));
    }
    c->val_stack[s][c->stack_len[s]++] = op;
}

static Operand m2r2_top(M2RCtx *c, uint32_t s) {
    if (c->stack_len[s] == 0) return make_zero_operand(c->slot_ty[s]);
    return c->val_stack[s][c->stack_len[s] - 1];
}

static void m2r2_rename(M2RCtx *c, int32_t bid) {
    BasicBlock *bb = c->f->blocks[bid];
    uint32_t *saved_depth = (uint32_t *)malloc(c->nslots * sizeof(uint32_t));
    memcpy(saved_depth, c->stack_len, c->nslots * sizeof(uint32_t));

    for (uint32_t s = 0; s < c->nslots; s++) {
        Inst *phi = c->phi_for_block[(uint32_t)bid * c->nslots + s];
        if (phi) m2r2_push(c, s, make_vreg_operand(phi->dst, c->slot_ty[s]));
    }

    for (Inst *in = bb->first; in; ) {
        Inst *next = in->next;
        if (in->op == IR_LOAD && in->a.kind == OP_VREG && in->a.vreg >= 0 &&
            (uint32_t)in->a.vreg < c->f->nvregs && c->v2s[in->a.vreg] >= 0) {
            int32_t s = c->v2s[in->a.vreg];
            in->op = IR_COPY;
            in->a = m2r2_top(c, (uint32_t)s);
            in->b.kind = OP_NONE;
            in->invariant_load = false;
        } else if (in->op == IR_STORE && in->b.kind == OP_VREG && in->b.vreg >= 0 &&
                   (uint32_t)in->b.vreg < c->f->nvregs && c->v2s[in->b.vreg] >= 0) {
            int32_t s = c->v2s[in->b.vreg];
            m2r2_push(c, (uint32_t)s, in->a);
            bb_remove(bb, in);
        } else if (in->op == IR_ALLOCA && in->dst >= 0 && (uint32_t)in->dst < c->f->nvregs &&
                   c->v2s[in->dst] >= 0) {
            bb_remove(bb, in);
        }
        in = next;
    }

    for (uint32_t i = 0; i < bb->nsuccs; i++) {
        int32_t sid = bb->succs[i];
        for (uint32_t s = 0; s < c->nslots; s++) {
            Inst *phi = c->phi_for_block[(uint32_t)sid * c->nslots + s];
            if (!phi) continue;
            for (uint32_t k = 0; k < phi->phi_nin; k++) {
                if (phi->phi_in[k].block_id == bid) {
                    phi->phi_in[k].val = m2r2_top(c, s);
                    break;
                }
            }
        }
    }

    for (int32_t ch = c->dom_head[bid]; ch != -1; ch = c->dom_next[ch]) {
        m2r2_rename(c, ch);
    }

    memcpy(c->stack_len, saved_depth, c->nslots * sizeof(uint32_t));
    free(saved_depth);
}

static void run_mem2reg_clean(IrModule *m, IrFunction *f) {
    if (f->nblocks == 0) return;
    ir_rebuild_cfg(m, f);
    compute_dominators(f);

    uint32_t orig_nv = f->nvregs;
    int32_t *v2s = (int32_t *)malloc(orig_nv * sizeof(int32_t));
    for (uint32_t i = 0; i < orig_nv; i++) v2s[i] = -1;

    int32_t *slot_vreg = NULL;
    IrType **slot_ty = NULL;
    uint32_t nslots = 0, scap = 0;

    BasicBlock *entry = f->blocks[0];
    for (Inst *in = entry->first; in; in = in->next) {
        if (in->op != IR_ALLOCA || in->alloca_count != 1 || !type_is_scalar(in->alloca_ty) || in->dst < 0)
            continue;
        int32_t av = in->dst;
        bool ok = true;
        for (uint32_t bi = 0; bi < f->nblocks && ok; bi++) {
            if (!f->blocks[bi]->reachable) continue;
            for (Inst *u = f->blocks[bi]->first; u; u = u->next) {
                if (u == in) continue;
                if (u->op == IR_LOAD && u->a.kind == OP_VREG && u->a.vreg == av) {
                    if (u->ty != in->alloca_ty) ok = false;
                    continue;
                }
                if (u->op == IR_STORE && u->b.kind == OP_VREG && u->b.vreg == av) {
                    if (u->ty != in->alloca_ty) ok = false;
                    if (u->a.kind == OP_VREG && u->a.vreg == av) ok = false;
                    continue;
                }
                if ((u->a.kind == OP_VREG && u->a.vreg == av) ||
                    (u->b.kind == OP_VREG && u->b.vreg == av) ||
                    (u->c.kind == OP_VREG && u->c.vreg == av) ||
                    (u->callee_ptr.kind == OP_VREG && u->callee_ptr.vreg == av)) ok = false;
                for (uint32_t k = 0; k < u->gep_nindices; k++)
                    if (u->gep_indices[k].kind == OP_VREG && u->gep_indices[k].vreg == av) ok = false;
                for (uint32_t k = 0; k < u->phi_nin; k++)
                    if (u->phi_in[k].val.kind == OP_VREG && u->phi_in[k].val.vreg == av) ok = false;
                for (uint32_t k = 0; k < u->call_nargs; k++)
                    if (u->call_args[k].kind == OP_VREG && u->call_args[k].vreg == av) ok = false;
            }
        }
        if (ok) {
            if (nslots == scap) {
                scap = scap ? scap * 2 : 16;
                slot_vreg = (int32_t *)realloc(slot_vreg, scap * sizeof(int32_t));
                slot_ty = (IrType **)realloc(slot_ty, scap * sizeof(IrType *));
            }
            v2s[av] = (int32_t)nslots;
            slot_vreg[nslots] = av;
            slot_ty[nslots] = in->alloca_ty;
            nslots++;
        }
    }

    if (nslots == 0) {
        free(v2s);
        free(slot_vreg);
        free(slot_ty);
        return;
    }

    uint32_t nb = f->nblocks;
    int32_t **df = (int32_t **)calloc(nb, sizeof(int32_t *));
    uint32_t *df_len = (uint32_t *)calloc(nb, sizeof(uint32_t));
    uint32_t *df_cap = (uint32_t *)calloc(nb, sizeof(uint32_t));

    for (uint32_t b = 0; b < nb; b++) {
        BasicBlock *bb = f->blocks[b];
        if (!bb->reachable || bb->npreds < 2) continue;
        for (uint32_t p = 0; p < bb->npreds; p++) {
            int32_t runner = bb->preds[p];
            if (!f->blocks[runner]->reachable) continue;
            while (runner != -1 && runner != bb->idom) {
                bool dup = false;
                for (uint32_t k = 0; k < df_len[runner]; k++) {
                    if (df[runner][k] == (int32_t)b) { dup = true; break; }
                }
                if (!dup) {
                    if (df_len[runner] == df_cap[runner]) {
                        df_cap[runner] = df_cap[runner] ? df_cap[runner] * 2 : 8;
                        df[runner] = (int32_t *)realloc(df[runner], df_cap[runner] * sizeof(int32_t));
                    }
                    df[runner][df_len[runner]++] = (int32_t)b;
                }
                int32_t next_r = f->blocks[runner]->idom;
                if (next_r == runner) break;
                runner = next_r;
            }
        }
    }

    Inst **phi_for_block = (Inst **)calloc((size_t)nb * nslots, sizeof(Inst *));
    int32_t *wl = (int32_t *)malloc(nb * sizeof(int32_t));
    bool *in_wl = (bool *)malloc(nb * sizeof(bool));

    for (uint32_t s = 0; s < nslots; s++) {
        memset(in_wl, 0, nb * sizeof(bool));
        uint32_t qh = 0, qt = 0;
        for (uint32_t b = 0; b < nb; b++) {
            if (!f->blocks[b]->reachable) continue;
            for (Inst *in = f->blocks[b]->first; in; in = in->next) {
                if (in->op == IR_STORE && in->b.kind == OP_VREG && in->b.vreg == slot_vreg[s]) {
                    if (!in_wl[b]) { in_wl[b] = true; wl[qt++] = (int32_t)b; }
                    break;
                }
            }
        }
        while (qh < qt) {
            int32_t b = wl[qh++];
            for (uint32_t k = 0; k < df_len[b]; k++) {
                int32_t y = df[b][k];
                if (!phi_for_block[(uint32_t)y * nslots + s]) {
                    BasicBlock *ybb = f->blocks[y];
                    int32_t pv = func_new_vreg(m, f, slot_ty[s], NULL);
                    Inst *phi = inst_new(m, IR_PHI, slot_ty[s], pv, 0);
                    uint32_t rpreds = 0;
                    for (uint32_t p = 0; p < ybb->npreds; p++)
                        if (f->blocks[ybb->preds[p]]->reachable) rpreds++;
                    phi->phi_nin = rpreds;
                    phi->phi_in = (PhiIncoming *)arena_alloc(&m->arena, rpreds * sizeof(PhiIncoming), _Alignof(PhiIncoming));
                    uint32_t pi = 0;
                    for (uint32_t p = 0; p < ybb->npreds; p++) {
                        int32_t pid = ybb->preds[p];
                        if (!f->blocks[pid]->reachable) continue;
                        phi->phi_in[pi].block_id = pid;
                        phi->phi_in[pi].val = make_zero_operand(slot_ty[s]);
                        pi++;
                    }
                    bb_insert_before(ybb, ybb->first, phi);
                    phi_for_block[(uint32_t)y * nslots + s] = phi;
                    if (!in_wl[y]) { in_wl[y] = true; wl[qt++] = y; }
                }
            }
        }
    }

    int32_t *v2s_full = (int32_t *)malloc(f->nvregs * sizeof(int32_t));
    for (uint32_t i = 0; i < f->nvregs; i++) v2s_full[i] = (i < orig_nv) ? v2s[i] : -1;
    free(v2s);

    int32_t *dom_head = (int32_t *)malloc(nb * sizeof(int32_t));
    int32_t *dom_next = (int32_t *)malloc(nb * sizeof(int32_t));
    for (uint32_t i = 0; i < nb; i++) { dom_head[i] = -1; dom_next[i] = -1; }
    for (uint32_t i = 1; i < nb; i++) {
        if (!f->blocks[i]->reachable) continue;
        int32_t id = f->blocks[i]->idom;
        if (id >= 0 && (uint32_t)id < nb && id != (int32_t)i) {
            dom_next[i] = dom_head[id];
            dom_head[id] = (int32_t)i;
        }
    }

    M2RCtx ctx;
    ctx.m = m;
    ctx.f = f;
    ctx.nslots = nslots;
    ctx.slot_vreg = slot_vreg;
    ctx.slot_ty = slot_ty;
    ctx.v2s = v2s_full;
    ctx.dom_head = dom_head;
    ctx.dom_next = dom_next;
    ctx.val_stack = (Operand **)calloc(nslots, sizeof(Operand *));
    ctx.stack_len = (uint32_t *)calloc(nslots, sizeof(uint32_t));
    ctx.stack_cap = (uint32_t *)calloc(nslots, sizeof(uint32_t));
    ctx.phi_for_block = phi_for_block;

    m2r2_rename(&ctx, 0);

    for (uint32_t s = 0; s < nslots; s++) free(ctx.val_stack[s]);
    free(ctx.val_stack);
    free(ctx.stack_len);
    free(ctx.stack_cap);
    free(dom_head);
    free(dom_next);
    free(v2s_full);
    free(wl);
    free(in_wl);
    free(phi_for_block);
    for (uint32_t b = 0; b < nb; b++) free(df[b]);
    free(df);
    free(df_len);
    free(df_cap);
    free(slot_vreg);
    free(slot_ty);
}

/* ============================================================================
 * Pass 4: Copy Propagation, Constant Folding, Branch Folding,
 *         !invariant.load Forwarding, CFG Simplification & DCE
 * ============================================================================ */

static int64_t mask_int(int64_t v, int bits) {
    if (bits >= 64) return v;
    uint64_t mask = (1ULL << bits) - 1ULL;
    return (int64_t)((uint64_t)v & mask);
}

static int64_t sext_int(int64_t v, int bits) {
    if (bits >= 64) return v;
    int shift = 64 - bits;
    return (int64_t)(((uint64_t)v) << shift) >> shift;
}

static bool eval_icmp(IcmpPred p, int bits, int64_t a, int64_t b) {
    int64_t sa = sext_int(a, bits), sb = sext_int(b, bits);
    uint64_t ua = (uint64_t)mask_int(a, bits), ub = (uint64_t)mask_int(b, bits);
    switch (p) {
        case ICMP_EQ:  return ua == ub;
        case ICMP_NE:  return ua != ub;
        case ICMP_SLT: return sa < sb;
        case ICMP_SLE: return sa <= sb;
        case ICMP_SGT: return sa > sb;
        case ICMP_SGE: return sa >= sb;
        case ICMP_ULT: return ua < ub;
        case ICMP_ULE: return ua <= ub;
        case ICMP_UGT: return ua > ub;
        case ICMP_UGE: return ua >= ub;
    }
    return false;
}

static bool eval_fcmp(FcmpPred p, double a, double b) {
    bool uno = isnan(a) || isnan(b);
    switch (p) {
        case FCMP_FALSE: return false;
        case FCMP_TRUE:  return true;
        case FCMP_ORD:   return !uno;
        case FCMP_UNO:   return uno;
        case FCMP_OEQ:   return !uno && a == b;
        case FCMP_OGT:   return !uno && a > b;
        case FCMP_OGE:   return !uno && a >= b;
        case FCMP_OLT:   return !uno && a < b;
        case FCMP_OLE:   return !uno && a <= b;
        case FCMP_ONE:   return !uno && a != b;
        case FCMP_UEQ:   return uno || a == b;
        case FCMP_UGT:   return uno || a > b;
        case FCMP_UGE:   return uno || a >= b;
        case FCMP_ULT:   return uno || a < b;
        case FCMP_ULE:   return uno || a <= b;
        case FCMP_UNE:   return uno || a != b;
    }
    return false;
}

static bool operands_equal(const Operand *x, const Operand *y) {
    if (x->kind != y->kind) return false;
    switch (x->kind) {
        case OP_NONE:
        case OP_NULL:
        case OP_UNDEF:  return true;
        case OP_VREG:   return x->vreg == y->vreg;
        case OP_IMM_I:  return x->imm_i == y->imm_i;
        case OP_IMM_F:  return x->imm_f_bits == y->imm_f_bits;
        case OP_GLOBAL: return x->sym.global_idx == y->sym.global_idx &&
                               x->sym.func_idx == y->sym.func_idx && x->sym.addend == y->sym.addend;
        case OP_LABEL:  return x->block_id == y->block_id;
    }
    return false;
}

static void subst_operand(Operand *op, const Operand *repl, const bool *has_repl, uint32_t nv) {
    int guard = 0;
    while (op->kind == OP_VREG && op->vreg >= 0 && (uint32_t)op->vreg < nv && has_repl[op->vreg] && guard++ < 32) {
        IrType *keep_ty = op->ty;
        *op = repl[op->vreg];
        if (!op->ty) op->ty = keep_ty;
    }
}

static bool copy_prop_and_fold(IrModule *m, IrFunction *f) {
    bool changed = false;
    uint32_t nv = f->nvregs;
    Operand *repl = (Operand *)calloc(nv, sizeof(Operand));
    bool *has_repl = (bool *)calloc(nv, sizeof(bool));

    /* Collect copies and trivial phis */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in; in = in->next) {
            if (in->op == IR_COPY && in->dst >= 0) {
                repl[in->dst] = in->a;
                has_repl[in->dst] = true;
            } else if (in->op == IR_PHI && in->dst >= 0 && in->phi_nin > 0) {
                Operand uniq = {0};
                bool have_uniq = false, same = true;
                for (uint32_t k = 0; k < in->phi_nin; k++) {
                    Operand v = in->phi_in[k].val;
                    if (v.kind == OP_VREG && v.vreg == in->dst) continue;
                    if (!have_uniq) { uniq = v; have_uniq = true; }
                    else if (!operands_equal(&uniq, &v)) { same = false; break; }
                }
                if (same && have_uniq) {
                    in->op = IR_COPY;
                    in->a = uniq;
                    in->phi_nin = 0;
                    repl[in->dst] = uniq;
                    has_repl[in->dst] = true;
                    changed = true;
                }
            }
        }
    }

    /* Apply substitutions and fold constants / identities */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in; ) {
            Inst *next = in->next;
            if (in->op == IR_COPY) {
                bb_remove(bb, in);
                changed = true;
                in = next;
                continue;
            }
            /* Drop @llvm.assume calls */
            if (in->op == IR_CALL && in->callee_name && strcmp(in->callee_name, "llvm.assume") == 0) {
                bb_remove(bb, in);
                changed = true;
                in = next;
                continue;
            }

            subst_operand(&in->a, repl, has_repl, nv);
            subst_operand(&in->b, repl, has_repl, nv);
            subst_operand(&in->c, repl, has_repl, nv);
            subst_operand(&in->callee_ptr, repl, has_repl, nv);
            for (uint32_t k = 0; k < in->gep_nindices; k++)
                subst_operand(&in->gep_indices[k], repl, has_repl, nv);
            for (uint32_t k = 0; k < in->phi_nin; k++)
                subst_operand(&in->phi_in[k].val, repl, has_repl, nv);
            for (uint32_t k = 0; k < in->call_nargs; k++)
                subst_operand(&in->call_args[k], repl, has_repl, nv);
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                subst_operand(&in->vec_loop->init, repl, has_repl, nv);
                subst_operand(&in->vec_loop->ub, repl, has_repl, nv);
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) {
                    subst_operand(&in->vec_loop->bases[k], repl, has_repl, nv);
                    if (in->vec_loop->base_offs) subst_operand(&in->vec_loop->base_offs[k], repl, has_repl, nv);
                }
                for (uint32_t k = 0; k < in->vec_loop->ninv_fps; k++)
                    subst_operand(&in->vec_loop->inv_fps[k], repl, has_repl, nv);
                for (uint32_t k = 0; k < in->vec_loop->nchecks; k++) {
                    if (in->vec_loop->checks[k].has_off) subst_operand(&in->vec_loop->checks[k].off, repl, has_repl, nv);
                    subst_operand(&in->vec_loop->checks[k].limit, repl, has_repl, nv);
                }
            }

            /* Constant folding for checked overflow arithmetic intrinsics (e.g. rotr32 `32 - 7 = 25`!) */
            if (in->op == IR_CALL && in->callee_name && in->dst >= 0 &&
                strstr(in->callee_name, ".with.overflow.") != NULL && in->call_nargs == 2 &&
                in->call_args[0].kind == OP_IMM_I && in->call_args[1].kind == OP_IMM_I) {
                const char *cn = in->callee_name;
                bool is64 = (strstr(cn, ".i64") != NULL);
                bool is_signed = (cn[5] == 's');
                char kch = cn[6]; /* 'a', 's', 'm' */
                int64_t a = in->call_args[0].imm_i, b = in->call_args[1].imm_i;
                int64_t res = 0;
                bool ovf = false;
                if (is64) {
                    uint64_t ua = (uint64_t)a, ub = (uint64_t)b;
                    if (is_signed) {
                        if (kch == 'a') {
                            uint64_t r = ua + ub;
                            res = (int64_t)r;
                            ovf = ((((ua ^ r) & (ub ^ r)) >> 63) != 0);
                        } else if (kch == 's') {
                            uint64_t r = ua - ub;
                            res = (int64_t)r;
                            ovf = ((((ua ^ ub) & (ua ^ r)) >> 63) != 0);
                        } else {
                            uint64_t r = ua * ub;
                            res = (int64_t)r;
                            ovf = (a != 0 && ((a == -1 && b == INT64_MIN) ||
                                              (b == -1 && a == INT64_MIN) || (res / a != b)));
                        }
                    } else {
                        if (kch == 'a') { uint64_t r = ua + ub; res = (int64_t)r; ovf = (r < ua); }
                        else if (kch == 's') { uint64_t r = ua - ub; res = (int64_t)r; ovf = (ua < ub); }
                        else { uint64_t r = ua * ub; res = (int64_t)r; ovf = (ua != 0 && (r / ua != ub)); }
                    }
                } else {
                    if (is_signed) {
                        int64_t sa = (int32_t)a, sb = (int32_t)b;
                        int64_t w = (kch == 'a') ? (sa + sb) : ((kch == 's') ? (sa - sb) : (sa * sb));
                        res = (int64_t)(uint32_t)(int32_t)w;
                        ovf = (w < INT32_MIN || w > INT32_MAX);
                    } else {
                        uint64_t ua = (uint32_t)a, ub = (uint32_t)b;
                        uint64_t w = (kch == 'a') ? (ua + ub) : ((kch == 's') ? (ua - ub) : (ua * ub));
                        res = (int64_t)(uint32_t)w;
                        ovf = (kch == 's') ? (ua < ub) : (w > 0xFFFFFFFFULL);
                    }
                }
                if (in->call_nresults >= 2) {
                    int32_t d2 = in->call_dsts[1];
                    Operand ov_op;
                    ov_op.kind = OP_IMM_I;
                    ov_op.ty = m->ty_i1;
                    ov_op.imm_i = ovf ? 1 : 0;
                    repl[d2] = ov_op;
                    has_repl[d2] = true;
                    if (next && next->op == IR_GET_RET1 && next->dst == d2) {
                        Inst *g2 = next;
                        next = g2->next;
                        bb_remove(bb, g2);
                    }
                }
                in->op = IR_COPY;
                in->a.kind = OP_IMM_I;
                in->a.ty = in->ty;
                in->a.imm_i = res;
                in->b.kind = OP_NONE;
                in->call_nargs = 0;
                in->call_nresults = 0;
                in->call_dsts = NULL;
                in->callee_name = NULL;
                in->callee_func_idx = -1;
                repl[in->dst] = in->a;
                has_repl[in->dst] = true;
                changed = true;
                in = next;
                continue;
            }

            /* Constant folding for integer binary ops */
            if (in->dst >= 0 && in->a.kind == OP_IMM_I && in->b.kind == OP_IMM_I) {
                int bits = type_int_bits(in->ty);
                int64_t a = in->a.imm_i, b = in->b.imm_i, res = 0;
                bool folded = true;
                switch (in->op) {
                    case IR_ADD:  res = mask_int(a + b, bits); break;
                    case IR_SUB:  res = mask_int(a - b, bits); break;
                    case IR_MUL:  res = mask_int(a * b, bits); break;
                    case IR_AND:  res = mask_int(a & b, bits); break;
                    case IR_OR:   res = mask_int(a | b, bits); break;
                    case IR_XOR:  res = mask_int(a ^ b, bits); break;
                    case IR_SHL:  res = mask_int((int64_t)((uint64_t)a << (b & 63)), bits); break;
                    case IR_LSHR: res = (int64_t)((uint64_t)mask_int(a, bits) >> (b & 63)); break;
                    case IR_ASHR: res = mask_int(sext_int(a, bits) >> (b & 63), bits); break;
                    case IR_ROTR: {
                        uint64_t ua = (uint64_t)mask_int(a, bits);
                        unsigned sh = (unsigned)(b & (bits - 1));
                        if (bits == 32) res = (int64_t)(uint32_t)(sh ? ((ua >> sh) | (ua << (32u - sh))) : ua);
                        else if (bits == 64) res = (int64_t)(sh ? ((ua >> sh) | (ua << (64u - sh))) : ua);
                        else folded = false;
                        break;
                    }
                    case IR_ROTL: {
                        uint64_t ua = (uint64_t)mask_int(a, bits);
                        unsigned sh = (unsigned)(b & (bits - 1));
                        if (bits == 32) res = (int64_t)(uint32_t)(sh ? ((ua << sh) | (ua >> (32u - sh))) : ua);
                        else if (bits == 64) res = (int64_t)(sh ? ((ua << sh) | (ua >> (64u - sh))) : ua);
                        else folded = false;
                        break;
                    }
                    case IR_SDIV: {
                        int64_t sa = sext_int(a, bits), sb = sext_int(b, bits);
                        if (sb == 0 || (bits == 64 && sa == INT64_MIN && sb == -1)) folded = false;
                        else res = mask_int(sa / sb, bits);
                        break;
                    }
                    case IR_SREM: {
                        int64_t sa = sext_int(a, bits), sb = sext_int(b, bits);
                        if (sb == 0 || (bits == 64 && sa == INT64_MIN && sb == -1)) folded = false;
                        else res = mask_int(sa % sb, bits);
                        break;
                    }
                    case IR_UDIV: {
                        uint64_t ua = (uint64_t)mask_int(a, bits), ub = (uint64_t)mask_int(b, bits);
                        if (ub == 0) folded = false;
                        else res = (int64_t)(ua / ub);
                        break;
                    }
                    case IR_UREM: {
                        uint64_t ua = (uint64_t)mask_int(a, bits), ub = (uint64_t)mask_int(b, bits);
                        if (ub == 0) folded = false;
                        else res = (int64_t)(ua % ub);
                        break;
                    }
                    case IR_ICMP:
                        res = eval_icmp(in->icmp_pred, type_int_bits(in->a.ty), a, b) ? 1 : 0;
                        break;
                    default:
                        folded = false;
                        break;
                }
                if (folded) {
                    in->op = IR_COPY;
                    in->a.kind = OP_IMM_I;
                    in->a.ty = in->ty;
                    in->a.imm_i = res;
                    in->b.kind = OP_NONE;
                    repl[in->dst] = in->a;
                    has_repl[in->dst] = true;
                    changed = true;
                }
            }
            /* Constant folding for integer casts (trunc / zext / sext) */
            else if (in->dst >= 0 && in->a.kind == OP_IMM_I &&
                     (in->op == IR_TRUNC || in->op == IR_ZEXT || in->op == IR_SEXT)) {
                int src_bits = type_int_bits(in->a.ty);
                int dst_bits = type_int_bits(in->ty);
                if (src_bits > 0 && dst_bits > 0) {
                    int64_t val = in->a.imm_i;
                    int64_t res = 0;
                    if (in->op == IR_TRUNC) res = mask_int(val, dst_bits);
                    else if (in->op == IR_ZEXT) res = mask_int(mask_int(val, src_bits), dst_bits);
                    else res = mask_int(sext_int(val, src_bits), dst_bits);
                    in->op = IR_COPY;
                    in->a.kind = OP_IMM_I;
                    in->a.ty = in->ty;
                    in->a.imm_i = res;
                    in->b.kind = OP_NONE;
                    repl[in->dst] = in->a;
                    has_repl[in->dst] = true;
                    changed = true;
                }
            }
            /* Constant folding for FP ops */
            else if (in->dst >= 0 && in->op == IR_FNEG && in->a.kind == OP_IMM_F) {
                in->op = IR_COPY;
                in->a.imm_f_bits ^= (1ULL << 63);
                repl[in->dst] = in->a;
                has_repl[in->dst] = true;
                changed = true;
            } else if (in->dst >= 0 && in->op == IR_FCMP && in->a.kind == OP_IMM_F && in->b.kind == OP_IMM_F) {
                double da, db;
                memcpy(&da, &in->a.imm_f_bits, 8);
                memcpy(&db, &in->b.imm_f_bits, 8);
                in->op = IR_COPY;
                in->a.kind = OP_IMM_I;
                in->a.ty = m->ty_i1;
                in->a.imm_i = eval_fcmp(in->fcmp_pred, da, db) ? 1 : 0;
                in->b.kind = OP_NONE;
                repl[in->dst] = in->a;
                has_repl[in->dst] = true;
                changed = true;
            }
            /* Algebraic simplifications */
            else if (in->dst >= 0 && in->b.kind == OP_IMM_I) {
                int64_t bv = in->b.imm_i;
                if ((in->op == IR_ADD || in->op == IR_SUB || in->op == IR_OR || in->op == IR_XOR ||
                     in->op == IR_SHL || in->op == IR_LSHR || in->op == IR_ASHR) && bv == 0) {
                    in->op = IR_COPY; in->b.kind = OP_NONE;
                    repl[in->dst] = in->a; has_repl[in->dst] = true; changed = true;
                } else if (in->op == IR_MUL && bv == 1) {
                    in->op = IR_COPY; in->b.kind = OP_NONE;
                    repl[in->dst] = in->a; has_repl[in->dst] = true; changed = true;
                } else if ((in->op == IR_MUL || in->op == IR_AND) && bv == 0) {
                    in->op = IR_COPY; in->a.kind = OP_IMM_I; in->a.ty = in->ty; in->a.imm_i = 0; in->b.kind = OP_NONE;
                    repl[in->dst] = in->a; has_repl[in->dst] = true; changed = true;
                }
            }
            /* Constant select */
            else if (in->dst >= 0 && in->op == IR_SELECT) {
                if (in->a.kind == OP_IMM_I) {
                    in->op = IR_COPY;
                    in->a = in->a.imm_i ? in->b : in->c;
                    in->b.kind = OP_NONE; in->c.kind = OP_NONE;
                    repl[in->dst] = in->a; has_repl[in->dst] = true; changed = true;
                } else if (operands_equal(&in->b, &in->c)) {
                    in->op = IR_COPY;
                    in->a = in->b;
                    in->b.kind = OP_NONE; in->c.kind = OP_NONE;
                    repl[in->dst] = in->a; has_repl[in->dst] = true; changed = true;
                }
            }
            /* Constant conditional branch folding */
            else if (in->op == IR_CONDBR && in->a.kind == OP_IMM_I) {
                int32_t target = in->a.imm_i ? in->br_true : in->br_false;
                in->op = IR_BR;
                in->a.kind = OP_NONE;
                in->br_true = target;
                in->br_false = -1;
                changed = true;
            } else if (in->op == IR_CONDBR && in->br_true == in->br_false) {
                in->op = IR_BR;
                in->a.kind = OP_NONE;
                in->br_false = -1;
                changed = true;
            }

            in = next;
        }
    }

    free(repl);
    free(has_repl);
    return changed;
}

/* Prune unreachable blocks and simplify single-pred fallthrough merges */
static bool simplify_cfg(IrModule *m, IrFunction *f) {
    bool changed = false;
    ir_rebuild_cfg(m, f);

    /* Remove unreachable predecessor entries from PHIs */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in && in->op == IR_PHI; in = in->next) {
            uint32_t out = 0;
            for (uint32_t k = 0; k < in->phi_nin; k++) {
                int32_t pid = in->phi_in[k].block_id;
                bool is_pred = false;
                for (uint32_t p = 0; p < bb->npreds; p++) {
                    if (bb->preds[p] == pid && f->blocks[pid]->reachable) { is_pred = true; break; }
                }
                if (is_pred) in->phi_in[out++] = in->phi_in[k];
            }
            if (out != in->phi_nin) {
                in->phi_nin = out;
                changed = true;
            }
        }
    }

    /* Compact out unreachable blocks */
    bool has_unreach = false;
    for (uint32_t i = 0; i < f->nblocks; i++)
        if (!f->blocks[i]->reachable) { has_unreach = true; break; }
    if (has_unreach) {
        int32_t *remap = (int32_t *)malloc(f->nblocks * sizeof(int32_t));
        uint32_t nnew = 0;
        for (uint32_t i = 0; i < f->nblocks; i++) {
            if (f->blocks[i]->reachable) {
                remap[i] = (int32_t)nnew;
                f->blocks[nnew] = f->blocks[i];
                f->blocks[nnew]->id = (int32_t)nnew;
                nnew++;
            } else {
                remap[i] = -1;
                free(f->blocks[i]->preds);
                free(f->blocks[i]->succs);
                f->blocks[i]->preds = NULL;
                f->blocks[i]->succs = NULL;
            }
        }
        f->nblocks = nnew;
        for (uint32_t i = 0; i < f->nblocks; i++) {
            for (Inst *in = f->blocks[i]->first; in; in = in->next) {
                if (in->op == IR_BR || in->op == IR_CONDBR || in->op == IR_SWITCH) {
                    if (in->br_true >= 0) in->br_true = remap[in->br_true];
                    if (in->br_false >= 0) in->br_false = remap[in->br_false];
                    for (uint32_t c = 0; c < in->sw_ncases; c++)
                        in->sw_cases[c].block_id = remap[in->sw_cases[c].block_id];
                } else if (in->op == IR_PHI) {
                    for (uint32_t k = 0; k < in->phi_nin; k++)
                        in->phi_in[k].block_id = remap[in->phi_in[k].block_id];
                }
            }
        }
        free(remap);
        ir_rebuild_cfg(m, f);
        changed = true;
    }

    /* Merge linear chains in one sweep: A (br B) -> B (only pred A, B != 0, no PHIs) */
    bool merged_any = false;
    bool *merged_away = (bool *)calloc(f->nblocks ? f->nblocks : 1, sizeof(bool));
    int32_t *phi_redirect = (int32_t *)malloc((f->nblocks ? f->nblocks : 1) * sizeof(int32_t));
    for (uint32_t i = 0; i < f->nblocks; i++) phi_redirect[i] = (int32_t)i;

    for (uint32_t i = 0; i < f->nblocks; i++) {
        if (merged_away[i]) continue;
        BasicBlock *a = f->blocks[i];
        if (!a->reachable) continue;
        while (a->last && a->last->op == IR_BR) {
            int32_t bid = a->last->br_true;
            if (bid <= 0 || bid == (int32_t)i || merged_away[bid]) break;
            BasicBlock *b = f->blocks[bid];
            if (!b->reachable || b->npreds != 1) break;
            if (b->first && b->first->op == IR_PHI) break;

            bb_remove(a, a->last);
            while (b->first) {
                Inst *mv = b->first;
                bb_remove(b, mv);
                bb_append(a, mv);
            }
            merged_away[bid] = true;
            phi_redirect[bid] = (int32_t)i;
            merged_any = true;
            changed = true;
        }
    }
    if (merged_any) {
        for (uint32_t j = 0; j < f->nblocks; j++) {
            if (merged_away[j]) continue;
            for (Inst *in = f->blocks[j]->first; in && in->op == IR_PHI; in = in->next) {
                for (uint32_t k = 0; k < in->phi_nin; k++) {
                    int32_t pid = in->phi_in[k].block_id;
                    while (pid >= 0 && phi_redirect[pid] != pid) pid = phi_redirect[pid];
                    in->phi_in[k].block_id = pid;
                }
            }
        }
        ir_rebuild_cfg(m, f);
    }
    free(merged_away);
    free(phi_redirect);

    return changed;
}

/* ============================================================================
 * !invariant.load Store-to-Load Forwarding & Dominator GVN
 * (Sound by LLVM !invariant.load semantics: eliminates repeated header len/data
 *  loads in tight array loops like sieve_v2 and saxpy_f64_v2!)
 * ============================================================================ */

typedef struct PtrBaseOff {
    int32_t base_vreg;
    int64_t offset;
    bool valid;
} PtrBaseOff;

typedef struct InvEntry {
    int32_t base_vreg;
    int64_t offset;
    IrType *ty;
    Operand val;
    bool from_invariant_load; /* true: safe across whole dom subtree; false: same-BB only unless unique fresh alloc */
} InvEntry;

typedef struct InvCtx {
    IrFunction *f;
    PtrBaseOff *pinfo;
    bool *fresh_unescaped; /* true if base_vreg is a non-escaping @thea_ll_alloc/@thea_ll_alloc_obj */
    int32_t *dom_head;
    int32_t *dom_next;
    InvEntry *entries;
    uint32_t nentries;
    uint32_t cap;
    bool changed;
} InvCtx;

static void inv_push(InvCtx *c, int32_t base, int64_t off, IrType *ty, Operand val, bool dom_safe) {
    if (c->nentries == c->cap) {
        c->cap = c->cap ? c->cap * 2 : 32;
        c->entries = (InvEntry *)realloc(c->entries, c->cap * sizeof(InvEntry));
    }
    c->entries[c->nentries].base_vreg = base;
    c->entries[c->nentries].offset = off;
    c->entries[c->nentries].ty = ty;
    c->entries[c->nentries].val = val;
    c->entries[c->nentries].from_invariant_load = dom_safe;
    c->nentries++;
}

static bool is_array_hdr_alloc_call(const Inst *in) {
    if (!in || in->op != IR_CALL || in->dst < 0 || !in->callee_name || in->call_nargs < 1) return false;
    if (!in->call_args[0].ty || type_int_bits(in->call_args[0].ty) != 64) return false;
    return strcmp(in->callee_name, "thea_ll_array_alloc") == 0 ||
           strcmp(in->callee_name, "thea_ll_array_alloc_overwrite") == 0 ||
           strncmp(in->callee_name, "thea_ll_array_filled_", 21) == 0;
}

static int fresh_store_count(const IrFunction *f, const PtrBaseOff *pinfo,
                             int32_t base_vreg, int64_t offset) {
    int cnt = 0;
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        if (!f->blocks[bi]->reachable) continue;
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_STORE && in->b.kind == OP_VREG && in->b.vreg >= 0 &&
                (uint32_t)in->b.vreg < f->nvregs) {
                PtrBaseOff pb = pinfo[in->b.vreg];
                if (pb.valid && pb.base_vreg == base_vreg && pb.offset == offset) {
                    cnt++;
                    if (cnt > 1) return cnt;
                }
            }
        }
    }
    return cnt;
}

static bool fresh_store_is_unique(const IrFunction *f, const PtrBaseOff *pinfo,
                                  int32_t base_vreg, int64_t offset) {
    return fresh_store_count(f, pinfo, base_vreg, offset) == 1;
}

static void inv_dfs(InvCtx *c, int32_t bid) {
    BasicBlock *bb = c->f->blocks[bid];
    uint32_t saved_dom = c->nentries;

    /* Track local (same-BB) non-escaping store entries separately; invalidate on ANY call or aliasing store! */
    InvEntry local_st[32] = {0};
    uint32_t nlocal = 0;

    for (Inst *in = bb->first; in; in = in->next) {
        if (in->op == IR_CALL || in->op == IR_VEC_LOOP_F64) {
            /* Any call may mutate arbitrary escaping memory -> clear same-BB local store cache */
            nlocal = 0;
            if (is_array_hdr_alloc_call(in) && (uint32_t)in->dst < c->f->nvregs &&
                c->fresh_unescaped[in->dst] &&
                fresh_store_count(c->f, c->pinfo, in->dst, 0) == 0) {
                inv_push(c, in->dst, 0, in->call_args[0].ty, in->call_args[0], true);
            }
            continue;
        }
        if (in->op == IR_STORE && in->b.kind == OP_VREG && in->b.vreg >= 0 &&
            (uint32_t)in->b.vreg < c->f->nvregs) {
            PtrBaseOff pb = c->pinfo[in->b.vreg];
            if (pb.valid && c->fresh_unescaped[pb.base_vreg] &&
                fresh_store_is_unique(c->f, c->pinfo, pb.base_vreg, pb.offset)) {
                /* 100% sound: non-escaping noalias allocation with single dominating store to (base, offset)! */
                inv_push(c, pb.base_vreg, pb.offset, in->ty, in->a, true);
            } else {
                /* Arbitrary store may alias unknown pointers -> reset local cache and keep only this store */
                nlocal = 0;
                if (pb.valid && nlocal < 32) {
                    local_st[nlocal].base_vreg = pb.base_vreg;
                    local_st[nlocal].offset = pb.offset;
                    local_st[nlocal].ty = in->ty;
                    local_st[nlocal].val = in->a;
                    local_st[nlocal].from_invariant_load = false;
                    nlocal++;
                }
            }
        } else if (in->op == IR_LOAD && in->invariant_load && in->dst >= 0 &&
                   in->a.kind == OP_VREG && in->a.vreg >= 0 && (uint32_t)in->a.vreg < c->f->nvregs) {
            PtrBaseOff pb = c->pinfo[in->a.vreg];
            if (pb.valid) {
                bool found = false;
                /* 1. Check same-BB unaliased store cache first */
                for (int32_t k = (int32_t)nlocal - 1; k >= 0; k--) {
                    if (local_st[k].base_vreg == pb.base_vreg &&
                        local_st[k].offset == pb.offset &&
                        local_st[k].ty == in->ty) {
                        in->op = IR_COPY;
                        in->a = local_st[k].val;
                        in->invariant_load = false;
                        c->changed = true;
                        found = true;
                        break;
                    }
                }
                /* 2. Check dominator-tree !invariant.load / unique-fresh-alloc table */
                for (int32_t k = (int32_t)c->nentries - 1; !found && k >= 0; k--) {
                    if (c->entries[k].base_vreg == pb.base_vreg &&
                        c->entries[k].offset == pb.offset &&
                        c->entries[k].ty == in->ty) {
                        in->op = IR_COPY;
                        in->a = c->entries[k].val;
                        in->invariant_load = false;
                        c->changed = true;
                        found = true;
                        break;
                    }
                }
                if (!found) {
                    /* !invariant.load -> !invariant.load GVN is always sound across dominated subtree */
                    inv_push(c, pb.base_vreg, pb.offset, in->ty, make_vreg_operand(in->dst, in->ty), true);
                }
            }
        }
    }

    for (int32_t ch = c->dom_head[bid]; ch != -1; ch = c->dom_next[ch]) {
        inv_dfs(c, ch);
    }
    c->nentries = saved_dom;
}

static void analyze_fresh_alloc_ptrs(const IrFunction *f, uint32_t nv,
                                     PtrBaseOff *pinfo, bool *fresh_unescaped) {
    for (uint32_t i = 0; i < nv; i++) {
        pinfo[i].base_vreg = (int32_t)i;
        pinfo[i].offset = 0;
        pinfo[i].valid = true;
        fresh_unescaped[i] = false;
    }
    /* Identify fresh noalias allocations (@thea_ll_alloc / @thea_ll_alloc_obj / @thea_ll_array_*) & resolve const GEPs */
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        if (!f->blocks[bi]->reachable) continue;
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_CALL && in->dst >= 0 && (uint32_t)in->dst < nv && in->callee_name &&
                (strcmp(in->callee_name, "thea_ll_alloc") == 0 ||
                 strcmp(in->callee_name, "thea_ll_alloc_obj") == 0 ||
                 is_array_hdr_alloc_call(in))) {
                fresh_unescaped[in->dst] = true;
            }
        }
    }
    bool gep_ch = true;
    for (int pass = 0; gep_ch && pass < 8; pass++) {
        gep_ch = false;
        for (uint32_t bi = 0; bi < f->nblocks; bi++) {
            if (!f->blocks[bi]->reachable) continue;
            for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
                if (in->op == IR_GEP && in->dst >= 0 && (uint32_t)in->dst < nv &&
                    in->a.kind == OP_VREG && in->a.vreg >= 0 &&
                    (uint32_t)in->a.vreg < nv && in->gep_nindices == 1 && in->gep_indices[0].kind == OP_IMM_I &&
                    in->gep_base_ty) {
                    PtrBaseOff base = pinfo[in->a.vreg];
                    if (base.valid) {
                        int64_t noff = base.offset + in->gep_indices[0].imm_i * (int64_t)in->gep_base_ty->size;
                        if (!pinfo[in->dst].valid || pinfo[in->dst].base_vreg != base.base_vreg ||
                            pinfo[in->dst].offset != noff) {
                            pinfo[in->dst].base_vreg = base.base_vreg;
                            pinfo[in->dst].offset = noff;
                            pinfo[in->dst].valid = true;
                            gep_ch = true;
                        }
                    }
                }
            }
        }
    }
    /* Mark any fresh allocation whose pointer (or derived GEP) escapes to a call, store-value, ret, phi, or cast */
    #define MARK_ESC(op) do { \
        if ((op).kind == OP_VREG && (op).vreg >= 0 && (uint32_t)(op).vreg < nv) { \
            int32_t b = pinfo[(op).vreg].base_vreg; \
            if (b >= 0 && (uint32_t)b < nv) fresh_unescaped[b] = false; \
        } \
    } while (0)
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        if (!f->blocks[bi]->reachable) continue;
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_LOAD) continue; /* reading from pointer does not escape it */
            if (in->op == IR_STORE) { MARK_ESC(in->a); continue; } /* storing ptr as VALUE escapes it; storing INTO ptr does not */
            if (in->op == IR_GEP && in->gep_nindices == 1 && in->gep_indices[0].kind == OP_IMM_I && in->gep_base_ty) continue;
            MARK_ESC(in->a); MARK_ESC(in->b); MARK_ESC(in->c); MARK_ESC(in->callee_ptr);
            for (uint32_t k = 0; k < in->gep_nindices; k++) MARK_ESC(in->gep_indices[k]);
            for (uint32_t k = 0; k < in->phi_nin; k++) MARK_ESC(in->phi_in[k].val);
            for (uint32_t k = 0; k < in->call_nargs; k++) MARK_ESC(in->call_args[k]);
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) MARK_ESC(in->vec_loop->bases[k]);
            }
        }
    }
    #undef MARK_ESC
}

static bool forward_invariant_loads(IrModule *m, IrFunction *f) {
    if (f->nblocks == 0 || f->nvregs == 0) return false;
    ir_rebuild_cfg(m, f);
    compute_dominators(f);

    uint32_t nv = f->nvregs;
    PtrBaseOff *pinfo = (PtrBaseOff *)calloc(nv, sizeof(PtrBaseOff));
    bool *fresh_unescaped = (bool *)calloc(nv, sizeof(bool));
    analyze_fresh_alloc_ptrs(f, nv, pinfo, fresh_unescaped);

    /* Hoist invariant data-pointer load (offset +8) to the allocation site for non-escaping
     * dereferenceable(24) @thea_ll_array_alloc / @thea_ll_array_filled_* headers so inner loops
     * share one dominating data pointer SSA vreg and remain pure straight-line FP64 bodies. */
    bool hoisted_hdr_data = false;
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in; in = in->next) {
            if (!is_array_hdr_alloc_call(in) || (uint32_t)in->dst >= nv || !fresh_unescaped[in->dst])
                continue;
            if (fresh_store_count(f, pinfo, in->dst, 8) != 0)
                continue;
            bool local_has = false, remote_has = false;
            for (Inst *u = in->next; u; u = u->next) {
                if (u->op == IR_LOAD && u->invariant_load && u->ty == m->ty_ptr &&
                    u->a.kind == OP_VREG && u->a.vreg >= 0 && (uint32_t)u->a.vreg < nv &&
                    pinfo[u->a.vreg].valid && pinfo[u->a.vreg].base_vreg == in->dst &&
                    pinfo[u->a.vreg].offset == 8) {
                    local_has = true;
                    break;
                }
            }
            if (local_has) continue;
            for (uint32_t obi = 0; obi < f->nblocks && !remote_has; obi++) {
                if (obi == bi || !f->blocks[obi]->reachable) continue;
                for (Inst *u = f->blocks[obi]->first; u; u = u->next) {
                    if (u->op == IR_LOAD && u->invariant_load && u->ty == m->ty_ptr &&
                        u->a.kind == OP_VREG && u->a.vreg >= 0 && (uint32_t)u->a.vreg < nv &&
                        pinfo[u->a.vreg].valid && pinfo[u->a.vreg].base_vreg == in->dst &&
                        pinfo[u->a.vreg].offset == 8) {
                        remote_has = true;
                        break;
                    }
                }
            }
            if (!remote_has) continue;

            int32_t gep_v = func_new_vreg(m, f, m->ty_ptr, "hdr_dp");
            Inst *gep = inst_new(m, IR_GEP, m->ty_ptr, gep_v, in->line);
            gep->a = make_vreg_operand(in->dst, m->ty_ptr);
            gep->gep_base_ty = m->ty_i8;
            gep->gep_nindices = 1;
            gep->gep_indices = (Operand *)arena_alloc(&m->arena, sizeof(Operand), _Alignof(Operand));
            memset(&gep->gep_indices[0], 0, sizeof(Operand));
            gep->gep_indices[0].kind = OP_IMM_I;
            gep->gep_indices[0].ty = m->ty_i64;
            gep->gep_indices[0].imm_i = 8;

            int32_t ld_v = func_new_vreg(m, f, m->ty_ptr, "hdr_data");
            Inst *ld = inst_new(m, IR_LOAD, m->ty_ptr, ld_v, in->line);
            ld->a = make_vreg_operand(gep_v, m->ty_ptr);
            ld->invariant_load = true;
            ld->align = 8;

            bb_insert_before(bb, in->next, gep);
            bb_insert_before(bb, gep->next, ld);
            hoisted_hdr_data = true;
        }
    }
    if (hoisted_hdr_data) {
        free(fresh_unescaped);
        free(pinfo);
        nv = f->nvregs;
        pinfo = (PtrBaseOff *)calloc(nv, sizeof(PtrBaseOff));
        fresh_unescaped = (bool *)calloc(nv, sizeof(bool));
        analyze_fresh_alloc_ptrs(f, nv, pinfo, fresh_unescaped);
    }

    uint32_t nb = f->nblocks;
    int32_t *dom_head = (int32_t *)malloc(nb * sizeof(int32_t));
    int32_t *dom_next = (int32_t *)malloc(nb * sizeof(int32_t));
    for (uint32_t i = 0; i < nb; i++) { dom_head[i] = -1; dom_next[i] = -1; }
    for (uint32_t i = 1; i < nb; i++) {
        if (!f->blocks[i]->reachable) continue;
        int32_t id = f->blocks[i]->idom;
        if (id >= 0 && (uint32_t)id < nb && id != (int32_t)i) {
            dom_next[i] = dom_head[id];
            dom_head[id] = (int32_t)i;
        }
    }

    InvCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.f = f;
    ctx.pinfo = pinfo;
    ctx.fresh_unescaped = fresh_unescaped;
    ctx.dom_head = dom_head;
    ctx.dom_next = dom_next;

    inv_dfs(&ctx, 0);

    free(ctx.entries);
    free(dom_head);
    free(dom_next);
    free(fresh_unescaped);
    free(pinfo);
    return ctx.changed;
}

/* ============================================================================
 * Dead Code Elimination (removes side-effect-free unused instructions)
 * ============================================================================ */

static bool inst_has_side_effect(const Inst *in) {
    switch (in->op) {
        case IR_RET:
        case IR_BR:
        case IR_CONDBR:
        case IR_SWITCH:
        case IR_UNREACHABLE:
        case IR_STORE:
        case IR_CALL:
        case IR_GET_RET1:
        case IR_VEC_LOOP_F64:
        case IR_SDIV:
        case IR_UDIV:
        case IR_SREM:
        case IR_UREM:
            return true;
        default:
            return false;
    }
}

static bool run_dce(IrFunction *f) {
    if (f->nvregs == 0) return false;
    uint32_t *uses = (uint32_t *)calloc(f->nvregs, sizeof(uint32_t));
    #define COUNT_USE(op) do { if ((op).kind == OP_VREG && (op).vreg >= 0 && (uint32_t)(op).vreg < f->nvregs) uses[(op).vreg]++; } while (0)
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            COUNT_USE(in->a);
            COUNT_USE(in->b);
            COUNT_USE(in->c);
            COUNT_USE(in->callee_ptr);
            for (uint32_t k = 0; k < in->gep_nindices; k++) COUNT_USE(in->gep_indices[k]);
            for (uint32_t k = 0; k < in->phi_nin; k++) COUNT_USE(in->phi_in[k].val);
            for (uint32_t k = 0; k < in->call_nargs; k++) COUNT_USE(in->call_args[k]);
            if (in->op == IR_VEC_LOOP_F64 && in->vec_loop) {
                COUNT_USE(in->vec_loop->init);
                COUNT_USE(in->vec_loop->ub);
                for (uint32_t k = 0; k < in->vec_loop->nbases; k++) {
                    COUNT_USE(in->vec_loop->bases[k]);
                    if (in->vec_loop->base_offs) COUNT_USE(in->vec_loop->base_offs[k]);
                }
                for (uint32_t k = 0; k < in->vec_loop->ninv_fps; k++) COUNT_USE(in->vec_loop->inv_fps[k]);
                for (uint32_t k = 0; k < in->vec_loop->nchecks; k++) {
                    if (in->vec_loop->checks[k].has_off) COUNT_USE(in->vec_loop->checks[k].off);
                    COUNT_USE(in->vec_loop->checks[k].limit);
                }
            }
        }
    }
    #undef COUNT_USE

    bool changed = false;
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        for (Inst *in = bb->first; in; ) {
            Inst *next = in->next;
            if (!inst_has_side_effect(in) && in->dst >= 0 && uses[in->dst] == 0) {
                bb_remove(bb, in);
                changed = true;
            }
            in = next;
        }
    }
    free(uses);
    return changed;
}

/* ============================================================================
 * Pass 5: Critical Edge Splitting (guarantees clean PHI edge lowering!)
 * ============================================================================ */

static void split_critical_edges(IrModule *m, IrFunction *f) {
    ir_rebuild_cfg(m, f);
    uint32_t orig_nb = f->nblocks;
    for (uint32_t pi = 0; pi < orig_nb; pi++) {
        BasicBlock *p = f->blocks[pi];
        if (!p->reachable || !p->last) continue;
        Inst *term = p->last;
        if (term->op != IR_CONDBR && term->op != IR_SWITCH) continue;
        if (p->nsuccs <= 1) continue;

        /* Helper to split edge p -> target if target has PHIs and >1 pred */
        if (term->op == IR_CONDBR) {
            int32_t *targets[2] = { &term->br_true, &term->br_false };
            for (int t = 0; t < 2; t++) {
                int32_t sid = *targets[t];
                if (sid < 0) continue;
                BasicBlock *s = f->blocks[sid];
                if (s->npreds <= 1) continue;
                if (!s->first || s->first->op != IR_PHI) continue;

                BasicBlock *edge = func_new_block(m, f, "crit");
                Inst *br = inst_new(m, IR_BR, m->ty_void, -1, term->line);
                br->br_true = sid;
                bb_append(edge, br);
                *targets[t] = edge->id;

                /* Update PHIs in S: replace incoming block pi with edge->id */
                for (Inst *phi = s->first; phi && phi->op == IR_PHI; phi = phi->next) {
                    for (uint32_t k = 0; k < phi->phi_nin; k++) {
                        if (phi->phi_in[k].block_id == (int32_t)pi) {
                            phi->phi_in[k].block_id = edge->id;
                        }
                    }
                }
            }
        } else if (term->op == IR_SWITCH) {
            /* Split default + any case pointing to a multi-pred PHI block */
            uint32_t nslots = 1 + term->sw_ncases;
            for (uint32_t idx = 0; idx < nslots; idx++) {
                int32_t *slot = (idx == 0) ? &term->br_true : &term->sw_cases[idx - 1].block_id;
                int32_t sid = *slot;
                if (sid < 0 || (uint32_t)sid >= orig_nb) continue;
                BasicBlock *s = f->blocks[sid];
                if (s->npreds <= 1 || !s->first || s->first->op != IR_PHI) continue;

                BasicBlock *edge = func_new_block(m, f, "sw_crit");
                Inst *br = inst_new(m, IR_BR, m->ty_void, -1, term->line);
                br->br_true = sid;
                bb_append(edge, br);
                /* Redirect ALL switch slots pointing to sid to edge so PHI only gets 1 entry */
                if (term->br_true == sid) term->br_true = edge->id;
                for (uint32_t c = 0; c < term->sw_ncases; c++)
                    if (term->sw_cases[c].block_id == sid) term->sw_cases[c].block_id = edge->id;

                for (Inst *phi = s->first; phi && phi->op == IR_PHI; phi = phi->next) {
                    for (uint32_t k = 0; k < phi->phi_nin; k++) {
                        if (phi->phi_in[k].block_id == (int32_t)pi) {
                            phi->phi_in[k].block_id = edge->id;
                        }
                    }
                }
            }
        }
    }
    ir_rebuild_cfg(m, f);
}

/* ============================================================================
 * Dominator-Tree Value Numbering (GVN), Path-Sensitive Branch Facts &
 * Sound Induction-Variable Bounds-Check Elimination
 * ============================================================================ */

typedef struct GvnEntry {
    Opcode op;
    IrType *ty;
    int32_t pred;
    Operand a, b, c;
    int32_t dst_vreg;
} GvnEntry;

typedef struct BranchFact {
    int32_t cond_vreg;
    bool value; /* known true or false along this dominated path */
} BranchFact;

typedef struct GvnCtx {
    IrModule *m;
    IrFunction *f;
    int32_t *dom_head;
    int32_t *dom_next;
    bool *nonneg;          /* provably >= 0 (signed i64) */
    int32_t *slt_ub_vreg;  /* if >= 0, dominating path proved this vreg < slt_ub_vreg (signed i64) */
    Inst **def_inst;

    GvnEntry *gvn;
    uint32_t ngvn, gvn_cap;

    BranchFact *facts;
    uint32_t nfacts, facts_cap;

    bool changed;
} GvnCtx;

static void gvn_push(GvnCtx *c, const Inst *in) {
    if (c->ngvn == c->gvn_cap) {
        c->gvn_cap = c->gvn_cap ? c->gvn_cap * 2 : 64;
        c->gvn = (GvnEntry *)realloc(c->gvn, c->gvn_cap * sizeof(GvnEntry));
    }
    GvnEntry *e = &c->gvn[c->ngvn++];
    e->op = in->op;
    e->ty = in->ty;
    e->pred = (in->op == IR_ICMP) ? (int32_t)in->icmp_pred : (in->op == IR_FCMP ? (int32_t)in->fcmp_pred : 0);
    e->a = in->a;
    e->b = in->b;
    e->c = in->c;
    e->dst_vreg = in->dst;
}

static void fact_push(GvnCtx *c, int32_t cv, bool val) {
    if (c->nfacts == c->facts_cap) {
        c->facts_cap = c->facts_cap ? c->facts_cap * 2 : 32;
        c->facts = (BranchFact *)realloc(c->facts, c->facts_cap * sizeof(BranchFact));
    }
    c->facts[c->nfacts].cond_vreg = cv;
    c->facts[c->nfacts].value = val;
    c->nfacts++;
}

static bool is_gvn_pure(const Inst *in) {
    switch (in->op) {
        case IR_ADD: case IR_SUB: case IR_MUL:
        case IR_AND: case IR_OR:  case IR_XOR:
        case IR_SHL: case IR_LSHR: case IR_ASHR:
        case IR_ICMP: case IR_FCMP: case IR_SELECT:
        case IR_TRUNC: case IR_ZEXT: case IR_SEXT:
        case IR_SITOFP: case IR_UITOFP: case IR_BITCAST:
            return in->dst >= 0;
        default:
            return false;
    }
}

static bool operand_is_nonneg(const GvnCtx *c, const Operand *op) {
    if (op->kind == OP_IMM_I) return op->imm_i >= 0;
    if (op->kind == OP_VREG && op->vreg >= 0 && (uint32_t)op->vreg < c->f->nvregs)
        return c->nonneg[op->vreg];
    return false;
}

static void gvn_dfs(GvnCtx *c, int32_t bid) {
    BasicBlock *bb = c->f->blocks[bid];
    uint32_t saved_gvn = c->ngvn;
    uint32_t saved_facts = c->nfacts;

    /* Check if this block has a SINGLE predecessor ending in IR_CONDBR -> learn branch fact! */
    int32_t learned_ub_var = -1;
    int32_t prev_ub_val = -1;
    if (bb->npreds == 1) {
        BasicBlock *pred = c->f->blocks[bb->preds[0]];
        if (pred->last && pred->last->op == IR_CONDBR && pred->last->a.kind == OP_VREG &&
            pred->last->br_true != pred->last->br_false) {
            int32_t cv = pred->last->a.vreg;
            bool val = (pred->last->br_true == bid);
            fact_push(c, cv, val);
            /* If val==true and cv is `icmp slt %v, %ub`, record path-dominated upper bound %v < %ub! */
            if (val && cv >= 0 && (uint32_t)cv < c->f->nvregs) {
                Inst *ci = c->def_inst[cv];
                if (ci && ci->op == IR_ICMP && ci->icmp_pred == ICMP_SLT &&
                    ci->a.kind == OP_VREG && ci->a.vreg >= 0 &&
                    ci->b.kind == OP_VREG && ci->b.vreg >= 0) {
                    learned_ub_var = ci->a.vreg;
                    prev_ub_val = c->slt_ub_vreg[learned_ub_var];
                    c->slt_ub_vreg[learned_ub_var] = ci->b.vreg;
                }
            }
        }
    }

    for (Inst *in = bb->first; in; in = in->next) {
        /* 1. Simplify `icmp slt %v, 0` -> false if %v is provably non-negative! */
        if (in->op == IR_ICMP && in->dst >= 0) {
            if (in->icmp_pred == ICMP_SLT && in->b.kind == OP_IMM_I && in->b.imm_i == 0 &&
                operand_is_nonneg(c, &in->a)) {
                in->op = IR_COPY;
                in->a.kind = OP_IMM_I; in->a.ty = c->m->ty_i1; in->a.imm_i = 0;
                in->b.kind = OP_NONE;
                c->changed = true;
                continue;
            }
            /* 2. Simplify `icmp uge %v, %ub` -> false if %v >= 0 AND dominating guard proved %v < %ub (signed)! */
            if (in->icmp_pred == ICMP_UGE &&
                in->a.kind == OP_VREG && in->a.vreg >= 0 && (uint32_t)in->a.vreg < c->f->nvregs &&
                in->b.kind == OP_VREG && in->b.vreg >= 0 &&
                c->nonneg[in->a.vreg] && c->slt_ub_vreg[in->a.vreg] == in->b.vreg) {
                in->op = IR_COPY;
                in->a.kind = OP_IMM_I; in->a.ty = c->m->ty_i1; in->a.imm_i = 0;
                in->b.kind = OP_NONE;
                c->changed = true;
                continue;
            }
        }

        /* 3. Fold IR_CONDBR if condition is already known from a dominating branch! */
        if (in->op == IR_CONDBR && in->a.kind == OP_VREG) {
            for (int32_t k = (int32_t)c->nfacts - 1; k >= 0; k--) {
                if (c->facts[k].cond_vreg == in->a.vreg) {
                    in->op = IR_BR;
                    in->br_true = c->facts[k].value ? in->br_true : in->br_false;
                    in->br_false = -1;
                    in->a.kind = OP_NONE;
                    c->changed = true;
                    break;
                }
            }
            continue;
        }

        /* 4. Dominator-tree GVN for pure instructions */
        if (is_gvn_pure(in)) {
            int32_t pred_v = (in->op == IR_ICMP) ? (int32_t)in->icmp_pred : (in->op == IR_FCMP ? (int32_t)in->fcmp_pred : 0);
            bool hit = false;
            for (int32_t k = (int32_t)c->ngvn - 1; k >= 0; k--) {
                const GvnEntry *e = &c->gvn[k];
                if (e->op == in->op && e->ty == in->ty && e->pred == pred_v &&
                    operands_equal(&e->a, &in->a) && operands_equal(&e->b, &in->b) &&
                    operands_equal(&e->c, &in->c)) {
                    in->op = IR_COPY;
                    in->a = make_vreg_operand(e->dst_vreg, in->ty);
                    in->b.kind = OP_NONE;
                    in->c.kind = OP_NONE;
                    c->changed = true;
                    hit = true;
                    break;
                }
            }
            if (!hit) gvn_push(c, in);
        }
    }

    for (int32_t ch = c->dom_head[bid]; ch != -1; ch = c->dom_next[ch]) {
        gvn_dfs(c, ch);
    }

    if (learned_ub_var >= 0) c->slt_ub_vreg[learned_ub_var] = prev_ub_val;
    c->ngvn = saved_gvn;
    c->nfacts = saved_facts;
}

static bool run_gvn_and_bounds(IrModule *m, IrFunction *f) {
    if (f->nblocks == 0 || f->nvregs == 0) return false;
    ir_rebuild_cfg(m, f);
    compute_dominators(f);

    uint32_t nv = f->nvregs;
    uint32_t nb = f->nblocks;

    Inst **def_inst = (Inst **)calloc(nv, sizeof(Inst *));
    int32_t *def_bb = (int32_t *)malloc(nv * sizeof(int32_t));
    for (uint32_t i = 0; i < nv; i++) def_bb[i] = -1;
    for (uint32_t bi = 0; bi < nb; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->dst >= 0 && (uint32_t)in->dst < nv) {
                def_inst[in->dst] = in;
                def_bb[in->dst] = (int32_t)bi;
            }
        }
    }

    /* Sound non-negative analysis for signed i64 values:
     *   - zext from <64-bit to i64 is always >= 0
     *   - 2-input PHI [ init >= 0 ], [ add(%phi, +1) ] where %phi is guarded by `icmp slt %phi, %ub`
     *     (since %phi < %ub <= INT64_MAX => %phi + 1 <= INT64_MAX, signed overflow is impossible!)
     */
    bool *nonneg = (bool *)calloc(nv, sizeof(bool));
    bool nn_changed = true;
    while (nn_changed) {
        nn_changed = false;
        for (uint32_t v = 0; v < nv; v++) {
            if (nonneg[v] || !def_inst[v]) continue;
            Inst *in = def_inst[v];
            if (in->op == IR_ZEXT && in->a.ty && type_int_bits(in->a.ty) < 64) {
                nonneg[v] = true;
                nn_changed = true;
            } else if (in->op == IR_PHI && in->phi_nin == 2 && type_int_bits(in->ty) == 64) {
                /* Check if one input is >= 0 and the other is `add %v, 1` in a loop guarded by `slt %v, %ub` */
                int32_t phi_bb = def_bb[v];
                BasicBlock *pbb = f->blocks[phi_bb];
                bool has_slt_guard = false;
                if (pbb->last && pbb->last->op == IR_CONDBR && pbb->last->a.kind == OP_VREG &&
                    pbb->last->br_true >= 0 && pbb->last->br_true != pbb->last->br_false &&
                    f->blocks[pbb->last->br_true]->npreds == 1) {
                    Inst *ci = def_inst[pbb->last->a.vreg];
                    if (ci && ci->op == IR_ICMP && ci->icmp_pred == ICMP_SLT &&
                        ci->a.kind == OP_VREG && ci->a.vreg == (int32_t)v) {
                        has_slt_guard = true;
                    }
                }
                if (has_slt_guard) {
                    bool ok_init = false, ok_step = false;
                    for (uint32_t k = 0; k < 2; k++) {
                        Operand op = in->phi_in[k].val;
                        if (op.kind == OP_IMM_I && op.imm_i >= 0) ok_init = true;
                        else if (op.kind == OP_VREG && op.vreg >= 0 && nonneg[op.vreg]) ok_init = true;
                        else if (op.kind == OP_VREG && op.vreg >= 0 && def_inst[op.vreg]) {
                            Inst *st = def_inst[op.vreg];
                            bool is_inc1 =
                                (st->op == IR_ADD && st->a.kind == OP_VREG && st->a.vreg == (int32_t)v &&
                                 st->b.kind == OP_IMM_I && st->b.imm_i == 1) ||
                                (st->op == IR_CALL && st->callee_name &&
                                 strcmp(st->callee_name, "llvm.sadd.with.overflow.i64") == 0 &&
                                 st->call_nargs == 2 &&
                                 st->call_args[0].kind == OP_VREG && st->call_args[0].vreg == (int32_t)v &&
                                 st->call_args[1].kind == OP_IMM_I && st->call_args[1].imm_i == 1);
                            if (is_inc1) {
                                /* Verify step is NOT on the exit edge (must be dominated by br_true) */
                                int32_t sbb = def_bb[op.vreg];
                                int32_t cur = sbb;
                                while (cur >= 0 && cur != phi_bb) {
                                    if (cur == pbb->last->br_true) { ok_step = true; break; }
                                    int32_t id = f->blocks[cur]->idom;
                                    if (id == cur) break;
                                    cur = id;
                                }
                            }
                        }
                    }
                    if (ok_init && ok_step) {
                        nonneg[v] = true;
                        nn_changed = true;
                    }
                }
            }
        }
    }

    int32_t *dom_head = (int32_t *)malloc(nb * sizeof(int32_t));
    int32_t *dom_next = (int32_t *)malloc(nb * sizeof(int32_t));
    for (uint32_t i = 0; i < nb; i++) { dom_head[i] = -1; dom_next[i] = -1; }
    for (uint32_t i = 1; i < nb; i++) {
        if (!f->blocks[i]->reachable) continue;
        int32_t id = f->blocks[i]->idom;
        if (id >= 0 && (uint32_t)id < nb && id != (int32_t)i) {
            dom_next[i] = dom_head[id];
            dom_head[id] = (int32_t)i;
        }
    }

    int32_t *slt_ub = (int32_t *)malloc(nv * sizeof(int32_t));
    for (uint32_t i = 0; i < nv; i++) slt_ub[i] = -1;

    GvnCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.m = m;
    ctx.f = f;
    ctx.dom_head = dom_head;
    ctx.dom_next = dom_next;
    ctx.nonneg = nonneg;
    ctx.slt_ub_vreg = slt_ub;
    ctx.def_inst = def_inst;

    gvn_dfs(&ctx, 0);

    free(ctx.gvn);
    free(ctx.facts);
    free(slt_ub);
    free(dom_head);
    free(dom_next);
    free(nonneg);
    free(def_bb);
    free(def_inst);
    return ctx.changed;
}

/* ============================================================================
 * RPO Hot-Block Ordering + Cold Block Sinking
 * (Orders hot blocks in Reverse Postorder for straight-line fallthrough with
 *  zero unnecessary jmp instructions, and sinks IR_UNREACHABLE trap blocks to end!)
 * ============================================================================ */

static bool is_fast_ret_bb(const IrFunction *f, int32_t bid) {
    if (bid <= 0 || (uint32_t)bid >= f->nblocks) return false;
    const BasicBlock *bb = f->blocks[bid];
    if (!bb->first || bb->first != bb->last) return false;
    if (bb->last->op == IR_RET) return true;
    if (bb->last->op == IR_BR && bb->last->br_true >= 0 && (uint32_t)bb->last->br_true < f->nblocks) {
        const BasicBlock *tb = f->blocks[bb->last->br_true];
        if (tb->last && tb->last->op == IR_RET) {
            /* Single-branch to a small ret block (e.g. PHI + RET) */
            for (const Inst *in = tb->first; in; in = in->next) {
                if (in->op != IR_PHI && in->op != IR_RET) return false;
            }
            return true;
        }
    }
    return false;
}

static void rpo_dfs_hot(IrFunction *f, int32_t b, bool *vis, int32_t *po, uint32_t *po_cnt) {
    vis[b] = true;
    BasicBlock *bb = f->blocks[b];
    /* If entry block branches to a fast-return block and a continuation block,
     * visit the fast-ret block FIRST in postorder so continuation lands at index 1 in RPO
     * -> zero unconditional jmp after shrink-wrapped prolog! */
    if (b == 0 && bb->nsuccs == 2) {
        int32_t s0 = bb->succs[0], s1 = bb->succs[1];
        bool s0_ret = is_fast_ret_bb(f, s0);
        bool s1_ret = is_fast_ret_bb(f, s1);
        if (s0_ret && !s1_ret) {
            bool s1_cold = (s1 > 0 && f->blocks[s1]->last && f->blocks[s1]->last->op == IR_UNREACHABLE);
            if (!vis[s0]) rpo_dfs_hot(f, s0, vis, po, po_cnt);
            if (!s1_cold && !vis[s1]) rpo_dfs_hot(f, s1, vis, po, po_cnt);
            po[(*po_cnt)++] = b;
            return;
        }
    }
    /* Visit hot (non-unreachable) successors in reverse order so preferred fallthrough comes first in RPO */
    for (int32_t i = (int32_t)bb->nsuccs - 1; i >= 0; i--) {
        int32_t s = bb->succs[i];
        if (!vis[s]) {
            bool cold = (s > 0 && f->blocks[s]->last && f->blocks[s]->last->op == IR_UNREACHABLE);
            if (!cold) rpo_dfs_hot(f, s, vis, po, po_cnt);
        }
    }
    po[(*po_cnt)++] = b;
}

static void sink_cold_blocks(IrModule *m, IrFunction *f) {
    uint32_t nb = f->nblocks;
    if (nb <= 2) return;
    ir_rebuild_cfg(m, f);

    bool *vis = (bool *)calloc(nb, sizeof(bool));
    int32_t *po = (int32_t *)malloc(nb * sizeof(int32_t));
    uint32_t po_cnt = 0;
    rpo_dfs_hot(f, 0, vis, po, &po_cnt);

    BasicBlock **reord = (BasicBlock **)malloc(nb * sizeof(BasicBlock *));
    int32_t *remap = (int32_t *)malloc(nb * sizeof(int32_t));
    uint32_t out = 0;

    /* Emit hot reachable blocks in RPO */
    for (uint32_t i = 0; i < po_cnt; i++) {
        int32_t bid = po[po_cnt - 1u - i];
        remap[bid] = (int32_t)out;
        reord[out] = f->blocks[bid];
        reord[out]->id = (int32_t)out;
        out++;
    }
    /* Append cold (unreachable) & any remaining blocks at the end */
    for (uint32_t i = 0; i < nb; i++) {
        if (!vis[i]) {
            remap[i] = (int32_t)out;
            reord[out] = f->blocks[i];
            reord[out]->id = (int32_t)out;
            out++;
        }
    }

    memcpy(f->blocks, reord, nb * sizeof(BasicBlock *));
    for (uint32_t i = 0; i < nb; i++) {
        for (Inst *in = f->blocks[i]->first; in; in = in->next) {
            if (in->op == IR_BR || in->op == IR_CONDBR || in->op == IR_SWITCH) {
                if (in->br_true >= 0) in->br_true = remap[in->br_true];
                if (in->br_false >= 0) in->br_false = remap[in->br_false];
                for (uint32_t c = 0; c < in->sw_ncases; c++)
                    in->sw_cases[c].block_id = remap[in->sw_cases[c].block_id];
            } else if (in->op == IR_PHI) {
                for (uint32_t k = 0; k < in->phi_nin; k++)
                    in->phi_in[k].block_id = remap[in->phi_in[k].block_id];
            }
        }
    }
    free(vis);
    free(po);
    free(reord);
    free(remap);
    ir_rebuild_cfg(m, f);
}

/* ============================================================================
 * Pass 1.5: Small `alwaysinline` Helper Inliner (inlines @thea_ll_checked_add/sub/mul
 * etc. so checked arithmetic has ZERO call overhead!)
 * ============================================================================ */

static bool callee_can_inline(const IrFunction *callee, int32_t callee_idx) {
    if (!callee->is_defined || !callee->is_alwaysinline) return false;
    if (callee->nblocks == 0 || callee->nblocks > 12) return false;
    int inst_cnt = 0;
    for (uint32_t bi = 0; bi < callee->nblocks; bi++) {
        for (Inst *in = callee->blocks[bi]->first; in; in = in->next) {
            if (in->op == IR_PHI || in->op == IR_ALLOCA) return false;
            if (in->op == IR_CALL && in->callee_func_idx == callee_idx) return false;
            inst_cnt++;
        }
    }
    return inst_cnt <= 48;
}

static Operand remap_inline_op(const Operand *op, const Operand *vmap, uint32_t nv) {
    if (op->kind == OP_VREG && op->vreg >= 0 && (uint32_t)op->vreg < nv) {
        return vmap[op->vreg];
    }
    return *op;
}

static void inline_small_alwaysinline(IrModule *m, IrFunction *f) {
    /* Inline up to 256 small alwaysinline calls per function in a single O(N) forward sweep */
    int budget = 256;
    for (uint32_t bi = 0; bi < f->nblocks && budget > 0; bi++) {
        BasicBlock *bb = f->blocks[bi];
        for (Inst *in = bb->first; in && budget > 0; ) {
            if (in->op != IR_CALL || in->callee_func_idx < 0) { in = in->next; continue; }
            int32_t cidx = in->callee_func_idx;
            if (&m->funcs[cidx] == f) { in = in->next; continue; }
            IrFunction *callee = &m->funcs[cidx];
            if (!callee_can_inline(callee, cidx) || in->call_nargs != callee->nparams) {
                in = in->next;
                continue;
            }

            /* Create continuation block holding instructions AFTER `in` */
            BasicBlock *cont = func_new_block(m, f, "inl_cont");
            Inst *after = in->next;
            while (after) {
                Inst *nxt = after->next;
                bb_remove(bb, after);
                bb_append(cont, after);
                after = nxt;
            }
            /* Update any PHI in successors of `cont` (former successors of `bb`) referencing `bb->id` */
            Inst *cterm = cont->last;
            if (cterm) {
                uint32_t max_t = (cterm->op == IR_SWITCH) ? (1u + cterm->sw_ncases) : 2u;
                int32_t small_t[16];
                int32_t *targets = (max_t <= 16) ? small_t : (int32_t *)malloc(max_t * sizeof(int32_t));
                uint32_t nt = 0;
                if (cterm->op == IR_BR && cterm->br_true >= 0) targets[nt++] = cterm->br_true;
                else if (cterm->op == IR_CONDBR) {
                    if (cterm->br_true >= 0) targets[nt++] = cterm->br_true;
                    if (cterm->br_false >= 0) targets[nt++] = cterm->br_false;
                } else if (cterm->op == IR_SWITCH) {
                    if (cterm->br_true >= 0) targets[nt++] = cterm->br_true;
                    for (uint32_t c = 0; c < cterm->sw_ncases; c++)
                        targets[nt++] = cterm->sw_cases[c].block_id;
                }
                for (uint32_t t = 0; t < nt; t++) {
                    BasicBlock *sbb = f->blocks[targets[t]];
                    for (Inst *p = sbb->first; p && p->op == IR_PHI; p = p->next) {
                        for (uint32_t k = 0; k < p->phi_nin; k++) {
                            if (p->phi_in[k].block_id == bb->id) p->phi_in[k].block_id = cont->id;
                        }
                    }
                }
                if (targets != small_t) free(targets);
            }

            /* Map callee vregs -> fresh caller vregs / call arg operands */
            uint32_t cnv = callee->nvregs;
            Operand *vmap = (Operand *)calloc(cnv ? cnv : 1, sizeof(Operand));
            for (uint32_t v = 0; v < cnv; v++) {
                int32_t fv = func_new_vreg(m, f, callee->vregs[v].ty, NULL);
                vmap[v] = make_vreg_operand(fv, callee->vregs[v].ty);
            }
            for (uint32_t p = 0; p < callee->nparams; p++) {
                int32_t pv = callee->params[p].vreg;
                if (pv >= 0 && (uint32_t)pv < cnv) vmap[pv] = in->call_args[p];
            }

            int32_t *bmap = (int32_t *)malloc(callee->nblocks * sizeof(int32_t));
            bmap[0] = bb->id;
            for (uint32_t cb = 1; cb < callee->nblocks; cb++) {
                BasicBlock *nb = func_new_block(m, f, "inl");
                bmap[cb] = nb->id;
            }

            int32_t call_dst = in->dst;
            IrType *call_ty = in->ty;
            int call_line = in->line;
            bb_remove(bb, in);

            PhiIncoming ret_vals[16];
            uint32_t nrets = 0;

            for (uint32_t cb = 0; cb < callee->nblocks; cb++) {
                BasicBlock *dst_bb = f->blocks[bmap[cb]];
                for (Inst *ci = callee->blocks[cb]->first; ci; ci = ci->next) {
                    if (ci->op == IR_RET) {
                        if (call_dst >= 0 && call_ty && call_ty->kind != TY_VOID && nrets < 16) {
                            ret_vals[nrets].val = remap_inline_op(&ci->a, vmap, cnv);
                            ret_vals[nrets].block_id = dst_bb->id;
                            nrets++;
                        }
                        Inst *br = inst_new(m, IR_BR, m->ty_void, -1, call_line);
                        br->br_true = cont->id;
                        bb_append(dst_bb, br);
                        continue;
                    }
                    int32_t ndst = (ci->dst >= 0 && (uint32_t)ci->dst < cnv) ? vmap[ci->dst].vreg : -1;
                    Inst *ni = inst_new(m, ci->op, ci->ty, ndst, call_line);
                    ni->a = remap_inline_op(&ci->a, vmap, cnv);
                    ni->b = remap_inline_op(&ci->b, vmap, cnv);
                    ni->c = remap_inline_op(&ci->c, vmap, cnv);
                    ni->icmp_pred = ci->icmp_pred;
                    ni->fcmp_pred = ci->fcmp_pred;
                    ni->align = ci->align;
                    ni->invariant_load = ci->invariant_load;
                    ni->fp_flags = ci->fp_flags;
                    ni->agg_nindices = ci->agg_nindices;
                    memcpy(ni->agg_indices, ci->agg_indices, sizeof(ni->agg_indices));
                    if (ci->op == IR_BR) {
                        ni->br_true = bmap[ci->br_true];
                    } else if (ci->op == IR_CONDBR) {
                        ni->br_true = bmap[ci->br_true];
                        ni->br_false = bmap[ci->br_false];
                    } else if (ci->op == IR_SWITCH) {
                        ni->br_true = bmap[ci->br_true];
                        ni->sw_ncases = ci->sw_ncases;
                        if (ci->sw_ncases > 0) {
                            ni->sw_cases = (SwitchCase *)arena_alloc(&m->arena, ci->sw_ncases * sizeof(SwitchCase), _Alignof(SwitchCase));
                            for (uint32_t c = 0; c < ci->sw_ncases; c++) {
                                ni->sw_cases[c].val = ci->sw_cases[c].val;
                                ni->sw_cases[c].block_id = bmap[ci->sw_cases[c].block_id];
                            }
                        }
                    } else if (ci->op == IR_GEP) {
                        ni->gep_base_ty = ci->gep_base_ty;
                        ni->gep_nindices = ci->gep_nindices;
                        if (ci->gep_nindices > 0) {
                            ni->gep_indices = (Operand *)arena_alloc(&m->arena, ci->gep_nindices * sizeof(Operand), _Alignof(Operand));
                            for (uint32_t k = 0; k < ci->gep_nindices; k++)
                                ni->gep_indices[k] = remap_inline_op(&ci->gep_indices[k], vmap, cnv);
                        }
                    } else if (ci->op == IR_CALL) {
                        ni->callee_name = ci->callee_name;
                        ni->callee_func_idx = ci->callee_func_idx;
                        ni->callee_ptr = remap_inline_op(&ci->callee_ptr, vmap, cnv);
                        ni->call_is_vararg = ci->call_is_vararg;
                        ni->call_nargs = ci->call_nargs;
                        if (ci->call_nargs > 0) {
                            ni->call_args = (Operand *)arena_alloc(&m->arena, ci->call_nargs * sizeof(Operand), _Alignof(Operand));
                            for (uint32_t k = 0; k < ci->call_nargs; k++)
                                ni->call_args[k] = remap_inline_op(&ci->call_args[k], vmap, cnv);
                        }
                    }
                    bb_append(dst_bb, ni);
                }
            }

            if (call_dst >= 0 && call_ty && call_ty->kind != TY_VOID) {
                if (nrets == 1) {
                    Inst *cp = inst_new(m, IR_COPY, call_ty, call_dst, call_line);
                    cp->a = ret_vals[0].val;
                    bb_insert_before(cont, cont->first, cp);
                } else if (nrets > 1) {
                    Inst *phi = inst_new(m, IR_PHI, call_ty, call_dst, call_line);
                    phi->phi_nin = nrets;
                    phi->phi_in = (PhiIncoming *)arena_alloc(&m->arena, nrets * sizeof(PhiIncoming), _Alignof(PhiIncoming));
                    memcpy(phi->phi_in, ret_vals, nrets * sizeof(PhiIncoming));
                    bb_insert_before(cont, cont->first, phi);
                }
            }

            free(bmap);
            free(vmap);
            budget--;
            /* Done with `bb` (its remainder is now in `cont`, which will be visited at a later `bi`) */
            break;
        }
    }
}

/* ============================================================================
 * Pass 4.2: Hardware Idiom Recognizer (Rotate ror/rol, Byte-Swap bswap, & FMA3)
 *   - Lowers @llvm.fma / @llvm.fmuladd -> IR_FMA (always IEEE-754 bit-exact!)
 *   - Lowers @llvm.bswap -> IR_BSWAP, @llvm.fshr/@llvm.fshl (a==b) -> IR_ROTR/IR_ROTL
 *   - Recognizes `(lshr x, c) | (shl x, W-c)` & variable `(lshr x, n) | (shl x, W-n)` -> IR_ROTR/IR_ROTL
 *   - Recognizes 32-bit 4-lane byte-swap OR tree -> IR_BSWAP
 *   - Contracts single-use `fmul` + `fadd/fsub` -> IR_FMA/IR_FMSUB/IR_FNMADD ONLY when
 *     `m->allow_fp_contract` (--fma) OR explicit `contract`/`fast` LLVM IR flag is set!
 * ============================================================================ */

static int match_bswap32_lane(const Inst *in, Inst **def_inst, uint32_t nv, int32_t *out_src) {
    if (!in || type_int_bits(in->ty) != 32) return -1;
    /* Lane 3 (MSB -> LSB): lshr x, 24 */
    if (in->op == IR_LSHR && in->a.kind == OP_VREG && in->b.kind == OP_IMM_I && in->b.imm_i == 24) {
        *out_src = in->a.vreg;
        return 3;
    }
    /* Lane 0 (LSB -> MSB): shl x, 24 OR shl (and x, 0xff), 24 */
    if (in->op == IR_SHL && in->b.kind == OP_IMM_I && in->b.imm_i == 24 && in->a.kind == OP_VREG) {
        int32_t sv = in->a.vreg;
        if ((uint32_t)sv < nv && def_inst[sv] && def_inst[sv]->op == IR_AND &&
            def_inst[sv]->a.kind == OP_VREG && def_inst[sv]->b.kind == OP_IMM_I &&
            (def_inst[sv]->b.imm_i & 0xFFFFFFFFLL) == 0xFFLL) {
            *out_src = def_inst[sv]->a.vreg;
            return 0;
        }
        *out_src = sv;
        return 0;
    }
    /* Lane 1: (x & 0xff00) << 8 OR (x << 8) & 0xff0000 */
    if (in->op == IR_SHL && in->b.kind == OP_IMM_I && in->b.imm_i == 8 && in->a.kind == OP_VREG) {
        int32_t sv = in->a.vreg;
        if ((uint32_t)sv < nv && def_inst[sv] && def_inst[sv]->op == IR_AND &&
            def_inst[sv]->a.kind == OP_VREG && def_inst[sv]->b.kind == OP_IMM_I &&
            (def_inst[sv]->b.imm_i & 0xFFFFFFFFLL) == 0xFF00LL) {
            *out_src = def_inst[sv]->a.vreg;
            return 1;
        }
    }
    if (in->op == IR_AND && in->b.kind == OP_IMM_I && (in->b.imm_i & 0xFFFFFFFFLL) == 0xFF0000LL &&
        in->a.kind == OP_VREG && (uint32_t)in->a.vreg < nv) {
        Inst *sh = def_inst[in->a.vreg];
        if (sh && sh->op == IR_SHL && sh->a.kind == OP_VREG && sh->b.kind == OP_IMM_I && sh->b.imm_i == 8) {
            *out_src = sh->a.vreg;
            return 1;
        }
    }
    /* Lane 2: (x >> 8) & 0xff00 OR (x & 0xff0000) >> 8 */
    if (in->op == IR_AND && in->b.kind == OP_IMM_I && (in->b.imm_i & 0xFFFFFFFFLL) == 0xFF00LL &&
        in->a.kind == OP_VREG && (uint32_t)in->a.vreg < nv) {
        Inst *sh = def_inst[in->a.vreg];
        if (sh && sh->op == IR_LSHR && sh->a.kind == OP_VREG && sh->b.kind == OP_IMM_I && sh->b.imm_i == 8) {
            *out_src = sh->a.vreg;
            return 2;
        }
    }
    if (in->op == IR_LSHR && in->b.kind == OP_IMM_I && in->b.imm_i == 8 && in->a.kind == OP_VREG) {
        int32_t sv = in->a.vreg;
        if ((uint32_t)sv < nv && def_inst[sv] && def_inst[sv]->op == IR_AND &&
            def_inst[sv]->a.kind == OP_VREG && def_inst[sv]->b.kind == OP_IMM_I &&
            (def_inst[sv]->b.imm_i & 0xFFFFFFFFLL) == 0xFF0000LL) {
            *out_src = def_inst[sv]->a.vreg;
            return 2;
        }
    }
    return -1;
}

static bool collect_or_bswap32(const Inst *in, Inst **def_inst, uint32_t nv,
                               uint32_t *mask, int32_t *src_vreg, int depth) {
    if (!in || depth > 4) return false;
    if (in->op == IR_OR && in->a.kind == OP_VREG && in->b.kind == OP_VREG &&
        (uint32_t)in->a.vreg < nv && (uint32_t)in->b.vreg < nv) {
        return collect_or_bswap32(def_inst[in->a.vreg], def_inst, nv, mask, src_vreg, depth + 1) &&
               collect_or_bswap32(def_inst[in->b.vreg], def_inst, nv, mask, src_vreg, depth + 1);
    }
    int32_t sv = -1;
    int lane = match_bswap32_lane(in, def_inst, nv, &sv);
    if (lane < 0 || sv < 0) return false;
    if (*src_vreg < 0) *src_vreg = sv;
    else if (*src_vreg != sv) return false;
    *mask |= (1u << lane);
    return true;
}

/* Check if `s_comp` computes `W - s_base` (optionally through matching i64->i32 truncs) */
static bool is_complementary_shift(const Operand *s_comp, const Operand *s_base,
                                   int W, Inst **def_inst, uint32_t nv) {
    if (s_comp->kind != OP_VREG || s_comp->vreg < 0 || (uint32_t)s_comp->vreg >= nv) return false;
    Inst *ci = def_inst[s_comp->vreg];
    if (!ci) return false;
    /* Unwrap matching truncs: trunc(sub(W, n64)) vs trunc(n64) */
    if (ci->op == IR_TRUNC && ci->a.kind == OP_VREG && ci->a.vreg >= 0 && (uint32_t)ci->a.vreg < nv &&
        s_base->kind == OP_VREG && s_base->vreg >= 0 && (uint32_t)s_base->vreg < nv &&
        def_inst[s_base->vreg] && def_inst[s_base->vreg]->op == IR_TRUNC) {
        Operand inner_comp = ci->a;
        Operand inner_base = def_inst[s_base->vreg]->a;
        return is_complementary_shift(&inner_comp, &inner_base, W, def_inst, nv);
    }
    if (ci->op == IR_SUB && ci->a.kind == OP_IMM_I && ci->a.imm_i == (int64_t)W &&
        operands_equal(&ci->b, s_base)) {
        return true;
    }
    if (ci->op == IR_CALL && ci->callee_name && strstr(ci->callee_name, "sub.with.overflow.") != NULL &&
        ci->call_nargs == 2 && ci->call_args[0].kind == OP_IMM_I && ci->call_args[0].imm_i == (int64_t)W &&
        operands_equal(&ci->call_args[1], s_base)) {
        return true;
    }
    return false;
}

static bool recognize_hw_idioms(IrModule *m, IrFunction *f) {
    uint32_t nv = f->nvregs;
    if (nv == 0) return false;

    Inst **def_inst = (Inst **)calloc(nv, sizeof(Inst *));
    int32_t *def_bb = (int32_t *)malloc(nv * sizeof(int32_t));
    uint32_t *uses = (uint32_t *)calloc(nv, sizeof(uint32_t));
    for (uint32_t i = 0; i < nv; i++) def_bb[i] = -1;

    #define HWI_USE(op) do { if ((op).kind == OP_VREG && (op).vreg >= 0 && (uint32_t)(op).vreg < nv) uses[(op).vreg]++; } while (0)
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in; in = in->next) {
            if (in->dst >= 0 && (uint32_t)in->dst < nv) {
                def_inst[in->dst] = in;
                def_bb[in->dst] = (int32_t)bi;
            }
            HWI_USE(in->a); HWI_USE(in->b); HWI_USE(in->c); HWI_USE(in->callee_ptr);
            for (uint32_t k = 0; k < in->gep_nindices; k++) HWI_USE(in->gep_indices[k]);
            for (uint32_t k = 0; k < in->phi_nin; k++) HWI_USE(in->phi_in[k].val);
            for (uint32_t k = 0; k < in->call_nargs; k++) HWI_USE(in->call_args[k]);
        }
    }
    #undef HWI_USE

    bool changed = false;
    for (uint32_t bi = 0; bi < f->nblocks; bi++) {
        BasicBlock *bb = f->blocks[bi];
        if (!bb->reachable) continue;
        for (Inst *in = bb->first; in; in = in->next) {
            /* 1. Direct LLVM intrinsics -> native IR ops */
            if (in->op == IR_CALL && in->callee_name && in->dst >= 0) {
                const char *cn = in->callee_name;
                if (m->allow_fma3 &&
                    (strcmp(cn, "llvm.fma.f64") == 0 || strcmp(cn, "llvm.fma.f32") == 0 ||
                     strcmp(cn, "llvm.fmuladd.f64") == 0 || strcmp(cn, "llvm.fmuladd.f32") == 0) &&
                    in->call_nargs == 3) {
                    in->op = IR_FMA;
                    in->a = in->call_args[0];
                    in->b = in->call_args[1];
                    in->c = in->call_args[2];
                    in->call_nargs = 0;
                    in->callee_name = NULL;
                    in->callee_func_idx = -1;
                    changed = true;
                    continue;
                }
                if ((strcmp(cn, "llvm.bswap.i16") == 0 || strcmp(cn, "llvm.bswap.i32") == 0 ||
                     strcmp(cn, "llvm.bswap.i64") == 0) && in->call_nargs == 1) {
                    in->op = IR_BSWAP;
                    in->a = in->call_args[0];
                    in->b.kind = OP_NONE;
                    in->call_nargs = 0;
                    in->callee_name = NULL;
                    in->callee_func_idx = -1;
                    changed = true;
                    continue;
                }
                if ((strcmp(cn, "llvm.fshr.i32") == 0 || strcmp(cn, "llvm.fshr.i64") == 0 ||
                     strcmp(cn, "llvm.fshl.i32") == 0 || strcmp(cn, "llvm.fshl.i64") == 0) &&
                    in->call_nargs == 3 && operands_equal(&in->call_args[0], &in->call_args[1])) {
                    in->op = (cn[8] == 'r') ? IR_ROTR : IR_ROTL;
                    in->a = in->call_args[0];
                    in->b = in->call_args[2];
                    in->call_nargs = 0;
                    in->callee_name = NULL;
                    in->callee_func_idx = -1;
                    changed = true;
                    continue;
                }
            }

            /* 2. Rotate (ror / rol) & 32-bit Byte-Swap (bswap) recognition on IR_OR */
            if (in->op == IR_OR && in->dst >= 0 && in->a.kind == OP_VREG && in->b.kind == OP_VREG &&
                (uint32_t)in->a.vreg < nv && (uint32_t)in->b.vreg < nv) {
                int bits = type_int_bits(in->ty);
                if (bits == 32 || bits == 64) {
                    Inst *ia = def_inst[in->a.vreg];
                    Inst *ib = def_inst[in->b.vreg];
                    Inst *rsh = NULL, *lsh = NULL;
                    if (ia && ib) {
                        if (ia->op == IR_LSHR && ib->op == IR_SHL) { rsh = ia; lsh = ib; }
                        else if (ia->op == IR_SHL && ib->op == IR_LSHR) { lsh = ia; rsh = ib; }
                    }
                    if (rsh && lsh && operands_equal(&rsh->a, &lsh->a) &&
                        type_int_bits(rsh->ty) == bits && type_int_bits(lsh->ty) == bits) {
                        if (rsh->b.kind == OP_IMM_I && lsh->b.kind == OP_IMM_I &&
                            rsh->b.imm_i > 0 && lsh->b.imm_i > 0 &&
                            rsh->b.imm_i + lsh->b.imm_i == (int64_t)bits) {
                            in->op = IR_ROTR;
                            in->a = rsh->a;
                            in->b = rsh->b;
                            changed = true;
                            continue;
                        }
                        if (is_complementary_shift(&lsh->b, &rsh->b, bits, def_inst, nv)) {
                            in->op = IR_ROTR;
                            in->a = rsh->a;
                            in->b = rsh->b;
                            changed = true;
                            continue;
                        }
                        if (is_complementary_shift(&rsh->b, &lsh->b, bits, def_inst, nv)) {
                            in->op = IR_ROTL;
                            in->a = lsh->a;
                            in->b = lsh->b;
                            changed = true;
                            continue;
                        }
                    }
                    if (bits == 32) {
                        uint32_t mask = 0;
                        int32_t bsrc = -1;
                        if (collect_or_bswap32(in, def_inst, nv, &mask, &bsrc, 0) &&
                            mask == 0xFu && bsrc >= 0) {
                            in->op = IR_BSWAP;
                            in->a = make_vreg_operand(bsrc, m->ty_i32);
                            in->b.kind = OP_NONE;
                            changed = true;
                            continue;
                        }
                    }
                }
            }

            /* 3. Sound FMA3 contraction: ONLY if hardware FMA3 is available AND (--fma OR explicit `contract`/`fast` IR flag)! */
            if (m->allow_fma3 && (in->op == IR_FADD || in->op == IR_FSUB) && in->dst >= 0 &&
                in->ty && (in->ty->kind == TY_F64 || in->ty->kind == TY_F32)) {
                Inst *ma = (in->a.kind == OP_VREG && in->a.vreg >= 0 && (uint32_t)in->a.vreg < nv)
                               ? def_inst[in->a.vreg] : NULL;
                Inst *mb = (in->b.kind == OP_VREG && in->b.vreg >= 0 && (uint32_t)in->b.vreg < nv)
                               ? def_inst[in->b.vreg] : NULL;
                bool a_is_mul = (ma && ma->op == IR_FMUL && uses[ma->dst] == 1 && def_bb[ma->dst] == (int32_t)bi &&
                                 (m->allow_fp_contract || ((in->fp_flags | ma->fp_flags) & 3u)));
                bool b_is_mul = (mb && mb->op == IR_FMUL && uses[mb->dst] == 1 && def_bb[mb->dst] == (int32_t)bi &&
                                 (m->allow_fp_contract || ((in->fp_flags | mb->fp_flags) & 3u)));
                if (in->op == IR_FADD && a_is_mul) {
                    in->op = IR_FMA;
                    in->c = in->b;
                    in->a = ma->a;
                    in->b = ma->b;
                    changed = true;
                    continue;
                }
                if (in->op == IR_FADD && b_is_mul) {
                    in->op = IR_FMA;
                    in->c = in->a;
                    in->a = mb->a;
                    in->b = mb->b;
                    changed = true;
                    continue;
                }
                if (in->op == IR_FSUB && a_is_mul) {
                    in->op = IR_FMSUB;
                    in->c = in->b;
                    in->a = ma->a;
                    in->b = ma->b;
                    changed = true;
                    continue;
                }
                if (in->op == IR_FSUB && b_is_mul) {
                    in->op = IR_FNMADD;
                    in->c = in->a;
                    in->a = mb->a;
                    in->b = mb->b;
                    changed = true;
                    continue;
                }
            }
        }
    }

    free(def_inst);
    free(def_bb);
    free(uses);
    return changed;
}

/* ============================================================================
 * Pass 4.5: General SSA AVX2+FMA3 FP64 (4/8-wide) & FP32 (8/16-wide) Loop Vectorizer
 *
 * Recognizes any clean 2-block counted loop (H -> B -> H) with:
 *   - single induction PHI `%iv = phi [ %init, %P ], [ add(%iv, 1), %B ]`
 *   - loop guard `icmp slt %iv, %ub`
 *   - unit-stride `double` or `float` GEPs (either `[base + iv]` or `[base + (inv_off + iv)]`
 *     for 2D matmul rows!) + loads/stores + pure FP DAG (`fadd/fsub/fmul/fdiv/fneg/fsqrt/fma`)
 * Inserts a preheader block `V` materializing any shifted row bases and executing
 * `IR_VEC_LOOP_F64` (with overflow-safe trip guard + O(1) runtime aliasing guard +
 * 2x-unrolled AVX2/FMA3 + `vzeroupper`) and hands off the remaining tail (or full scalar
 * loop on overlap) to `H`!
 * ============================================================================ */

static int vec_find_or_add_op(Operand *arr, uint32_t *cnt, uint32_t max_cnt, Operand op) {
    for (uint32_t i = 0; i < *cnt; i++) {
        if (operands_equal(&arr[i], &op)) return (int)i;
    }
    if (*cnt >= max_cnt) return -1;
    arr[*cnt] = op;
    return (int)(*cnt)++;
}

static int vec_find_or_add_base(Operand *base_arr, Operand *off_arr, bool *is_hdr_arr,
                                uint32_t *cnt, uint32_t max_cnt,
                                Operand base_op, bool is_hdr, Operand off_op) {
    for (uint32_t i = 0; i < *cnt; i++) {
        if (operands_equal(&base_arr[i], &base_op) && is_hdr_arr[i] == is_hdr &&
            operands_equal(&off_arr[i], &off_op)) {
            return (int)i;
        }
    }
    if (*cnt >= max_cnt) return -1;
    uint32_t idx = (*cnt)++;
    base_arr[idx] = base_op;
    is_hdr_arr[idx] = is_hdr;
    off_arr[idx] = off_op;
    return (int)idx;
}

static bool vec_add_range_check(VecRangeCheck *arr, uint32_t *cnt, uint32_t max_cnt,
                                bool has_off, Operand off, Operand limit, bool limit_is_hdr) {
    for (uint32_t i = 0; i < *cnt; i++) {
        if (arr[i].has_off == has_off && arr[i].limit_is_hdr == limit_is_hdr &&
            (!has_off || operands_equal(&arr[i].off, &off)) &&
            operands_equal(&arr[i].limit, &limit)) {
            return true;
        }
    }
    if (*cnt >= max_cnt) return false;
    arr[*cnt].has_off = has_off;
    arr[*cnt].off = off;
    arr[*cnt].limit = limit;
    arr[*cnt].limit_is_hdr = limit_is_hdr;
    (*cnt)++;
    return true;
}

static bool vec_is_in_chain(int32_t b, const int32_t *chain, int nchain) {
    for (int i = 0; i < nchain; i++) if (chain[i] == b) return true;
    return false;
}

static void vectorize_f64_loops(IrModule *m, IrFunction *f) {
    if (f->nblocks < 2 || f->nvregs == 0) return;
    ir_rebuild_cfg(m, f);

    uint32_t orig_nb = f->nblocks;
    uint32_t nv = f->nvregs;

    int32_t *def_bb = (int32_t *)malloc(nv * sizeof(int32_t));
    for (uint32_t v = 0; v < nv; v++) def_bb[v] = -1;
    for (uint32_t bi = 0; bi < orig_nb; bi++) {
        for (Inst *in = f->blocks[bi]->first; in; in = in->next) {
            if (in->dst >= 0 && (uint32_t)in->dst < nv) def_bb[in->dst] = (int32_t)bi;
        }
    }

    for (uint32_t hi = 0; hi < orig_nb; hi++) {
        BasicBlock *H = f->blocks[hi];
        if (!H->reachable || H->npreds != 2 || H->nsuccs != 2) continue;
        if (!H->last || H->last->op != IR_CONDBR || H->last->a.kind != OP_VREG) continue;

        Inst *iv_phi = NULL;
        int nphis = 0;
        Inst *cmp_inst = NULL;
        bool header_ok = true;
        for (Inst *in = H->first; in; in = in->next) {
            if (in->op == IR_PHI) { nphis++; iv_phi = in; }
            else if (in->op == IR_ICMP && in->dst == H->last->a.vreg) cmp_inst = in;
            else if (in == H->last) continue;
            else { header_ok = false; break; }
        }
        if (!header_ok || nphis != 1 || !iv_phi || !cmp_inst || iv_phi->phi_nin != 2) continue;
        if (type_int_bits(iv_phi->ty) != 64 || iv_phi->dst < 0) continue;

        if (cmp_inst->icmp_pred != ICMP_SLT) continue;
        if (cmp_inst->a.kind != OP_VREG || cmp_inst->a.vreg != iv_phi->dst) continue;

        /* Walk linear hot body chain B0 -> B1 -> ... -> Blatch -> H where every side edge
         * leads strictly to an IR_UNREACHABLE trap block! */
        int32_t chain[16];
        int32_t trap_cond_vreg[16];
        bool trap_on_true[16];
        int nchain = 0;
        int32_t cur_id = H->last->br_true;
        bool chain_ok = false;
        while (cur_id >= 0 && (uint32_t)cur_id < orig_nb && cur_id != (int32_t)hi && nchain < 16) {
            BasicBlock *cb = f->blocks[cur_id];
            if (!cb->reachable || cb->npreds != 1) break;
            if (nchain == 0 && cb->preds[0] != (int32_t)hi) break;
            if (nchain > 0 && cb->preds[0] != chain[nchain - 1]) break;
            if (cb->first && cb->first->op == IR_PHI) break;
            chain[nchain] = cur_id;
            trap_cond_vreg[nchain] = -1;
            trap_on_true[nchain] = false;
            nchain++;
            if (!cb->last) break;
            if (cb->last->op == IR_BR) {
                if (cb->last->br_true == (int32_t)hi) { chain_ok = true; break; }
                cur_id = cb->last->br_true;
            } else if (cb->last->op == IR_CONDBR && cb->last->a.kind == OP_VREG && cb->last->a.vreg >= 0) {
                int32_t t_id = cb->last->br_true, f_id = cb->last->br_false;
                bool t_trap = (t_id >= 0 && (uint32_t)t_id < orig_nb &&
                               f->blocks[t_id]->last && f->blocks[t_id]->last->op == IR_UNREACHABLE);
                bool f_trap = (f_id >= 0 && (uint32_t)f_id < orig_nb &&
                               f->blocks[f_id]->last && f->blocks[f_id]->last->op == IR_UNREACHABLE);
                if (t_trap && !f_trap) {
                    trap_cond_vreg[nchain - 1] = cb->last->a.vreg;
                    trap_on_true[nchain - 1] = true;
                    cur_id = f_id;
                } else if (f_trap && !t_trap) {
                    trap_cond_vreg[nchain - 1] = cb->last->a.vreg;
                    trap_on_true[nchain - 1] = false;
                    cur_id = t_id;
                } else {
                    break;
                }
            } else {
                break;
            }
        }
        if (!chain_ok || nchain == 0) continue;
        int32_t latch_id = chain[nchain - 1];

        int32_t pre_id = -1;
        Operand init_op = {0}, latch_op = {0};
        for (uint32_t k = 0; k < 2; k++) {
            if (iv_phi->phi_in[k].block_id == latch_id) latch_op = iv_phi->phi_in[k].val;
            else { pre_id = iv_phi->phi_in[k].block_id; init_op = iv_phi->phi_in[k].val; }
        }
        if (pre_id < 0 || latch_op.kind != OP_VREG || latch_op.vreg < 0) continue;

        Operand ub_op = cmp_inst->b;
        if (ub_op.kind == OP_VREG && ub_op.vreg >= 0 &&
            (def_bb[ub_op.vreg] == (int32_t)hi || vec_is_in_chain(def_bb[ub_op.vreg], chain, nchain))) continue;

        /* Verify no vreg defined in chain (other than latch_op -> iv_phi) escapes outside chain */
        bool escapes = false;
        for (uint32_t oi = 0; oi < f->nblocks && !escapes; oi++) {
            if (vec_is_in_chain((int32_t)oi, chain, nchain)) continue;
            for (Inst *u = f->blocks[oi]->first; u && !escapes; u = u->next) {
                #define CHK_ESC(op) do { \
                    if ((op).kind == OP_VREG && (op).vreg >= 0 && (uint32_t)(op).vreg < nv && \
                        vec_is_in_chain(def_bb[(op).vreg], chain, nchain) && \
                        !((int32_t)oi == (int32_t)hi && u == iv_phi && (op).vreg == latch_op.vreg)) \
                        escapes = true; \
                } while (0)
                CHK_ESC(u->a); CHK_ESC(u->b); CHK_ESC(u->c); CHK_ESC(u->callee_ptr);
                for (uint32_t k = 0; k < u->gep_nindices; k++) CHK_ESC(u->gep_indices[k]);
                for (uint32_t k = 0; k < u->phi_nin; k++) CHK_ESC(u->phi_in[k].val);
                for (uint32_t k = 0; k < u->call_nargs; k++) CHK_ESC(u->call_args[k]);
                #undef CHK_ESC
            }
        }
        if (escapes) continue;

        /* Determine element type (TY_F64 or TY_F32) from first FP load/store in chain */
        TypeKind elem_kind = TY_VOID;
        for (int ci = 0; ci < nchain && elem_kind == TY_VOID; ci++) {
            BasicBlock *cb = f->blocks[chain[ci]];
            for (Inst *in = cb->first; in && in != cb->last; in = in->next) {
                if ((in->op == IR_LOAD || in->op == IR_STORE) && in->ty &&
                    (in->ty->kind == TY_F64 || in->ty->kind == TY_F32)) {
                    elem_kind = in->ty->kind;
                    break;
                }
            }
        }
        if (elem_kind != TY_F64 && elem_kind != TY_F32) continue;
        bool is_f32 = (elem_kind == TY_F32);

        Operand bases[4];
        Operand base_offs[4];
        bool base_is_hdr[4] = {false, false, false, false};
        bool base_read[4] = {false, false, false, false};
        bool base_written[4] = {false, false, false, false};
        uint32_t nbases = 0;

        Operand inv_fps[3];
        uint32_t ninv_fps = 0;

        VecRangeCheck checks[8];
        uint32_t nchecks = 0;

        VecNode nodes[24];
        uint32_t nnodes = 0;

        int32_t *gep_to_base = (int32_t *)malloc(nv * sizeof(int32_t));
        int32_t *vreg_to_node = (int32_t *)malloc(nv * sizeof(int32_t));
        bool *idx_add_ok = (bool *)calloc(nv, sizeof(bool));
        Operand *idx_add_off = (Operand *)calloc(nv, sizeof(Operand));
        bool *is_hdr_len = (bool *)calloc(nv, sizeof(bool));
        Operand *hdr_len_ptr = (Operand *)calloc(nv, sizeof(Operand));
        bool *is_hdr_dp = (bool *)calloc(nv, sizeof(bool));
        Operand *hdr_dp_ptr = (Operand *)calloc(nv, sizeof(Operand));
        bool *is_hdr_data = (bool *)calloc(nv, sizeof(bool));
        Operand *hdr_data_ptr = (Operand *)calloc(nv, sizeof(Operand));
        int32_t *neg_cmp_of = (int32_t *)malloc(nv * sizeof(int32_t));
        int32_t *adj_add_of = (int32_t *)malloc(nv * sizeof(int32_t));
        int32_t *norm_idx_of = (int32_t *)malloc(nv * sizeof(int32_t));
        int32_t *oob_idx_of = (int32_t *)malloc(nv * sizeof(int32_t));
        Operand *oob_len_of = (Operand *)calloc(nv, sizeof(Operand));
        bool *ovf_guard_ok = (bool *)calloc(nv, sizeof(bool));
        Operand *ovf_guard_off = (Operand *)calloc(nv, sizeof(Operand));
        for (uint32_t v = 0; v < nv; v++) {
            gep_to_base[v] = -1; vreg_to_node[v] = -1;
            neg_cmp_of[v] = -1; adj_add_of[v] = -1; norm_idx_of[v] = -1; oob_idx_of[v] = -1;
        }

        #define IS_LOOP_INV(op) ((op).kind == OP_IMM_I || (op).kind == OP_IMM_F || (op).kind == OP_GLOBAL || \
            ((op).kind == OP_VREG && (op).vreg >= 0 && def_bb[(op).vreg] != (int32_t)hi && \
             !vec_is_in_chain(def_bb[(op).vreg], chain, nchain)))

        bool body_ok = true;
        bool saw_iv_inc = false;
        bool has_store = false;
        bool has_fp_op = false;

        for (int ci = 0; ci < nchain && body_ok; ci++) {
            BasicBlock *cb = f->blocks[chain[ci]];
            for (Inst *in = cb->first; in && body_ok; in = in->next) {
                if (in == cb->last) {
                    /* Validate trap guard if this block ends with IR_CONDBR to a trap */
                    if (trap_cond_vreg[ci] >= 0) {
                        int32_t cv = trap_cond_vreg[ci];
                        if (!trap_on_true[ci]) { body_ok = false; break; }
                        if ((uint32_t)cv < nv && ovf_guard_ok[cv]) {
                            if (!vec_add_range_check(checks, &nchecks, 8,
                                                     ovf_guard_off[cv].kind != OP_NONE, ovf_guard_off[cv],
                                                     (Operand){0}, false)) {
                                body_ok = false; break;
                            }
                        } else if ((uint32_t)cv < nv && oob_idx_of[cv] >= 0) {
                            int32_t ixv = oob_idx_of[cv];
                            while (ixv >= 0 && (uint32_t)ixv < nv && norm_idx_of[ixv] >= 0) ixv = norm_idx_of[ixv];
                            bool h_off = false;
                            Operand o_op = {0};
                            if (ixv == iv_phi->dst) { h_off = false; }
                            else if (ixv >= 0 && (uint32_t)ixv < nv && idx_add_ok[ixv]) {
                                h_off = true; o_op = idx_add_off[ixv];
                            } else { body_ok = false; break; }
                            Operand lim = oob_len_of[cv];
                            bool lim_hdr = false;
                            if (lim.kind == OP_VREG && lim.vreg >= 0 && (uint32_t)lim.vreg < nv && is_hdr_len[lim.vreg]) {
                                lim = hdr_len_ptr[lim.vreg];
                                lim_hdr = true;
                            } else if (!IS_LOOP_INV(lim)) { body_ok = false; break; }
                            if (!vec_add_range_check(checks, &nchecks, 8, h_off, o_op, lim, lim_hdr)) {
                                body_ok = false; break;
                            }
                        } else {
                            body_ok = false; break;
                        }
                    }
                    break;
                }
                if (in->op == IR_GET_RET1 || in->op == IR_NOP) continue;

                /* Checked overflow add: `sadd.with.overflow.i64(inv_off, iv)` or `(iv, 1)` */
                if (in->op == IR_CALL && in->callee_name &&
                    strcmp(in->callee_name, "llvm.sadd.with.overflow.i64") == 0 &&
                    in->call_nargs == 2 && in->dst >= 0 && in->call_nresults >= 2) {
                    if (in->dst == latch_op.vreg &&
                        in->call_args[0].kind == OP_VREG && in->call_args[0].vreg == iv_phi->dst &&
                        in->call_args[1].kind == OP_IMM_I && in->call_args[1].imm_i == 1) {
                        saw_iv_inc = true;
                        ovf_guard_ok[in->call_dsts[1]] = true;
                        ovf_guard_off[in->call_dsts[1]].kind = OP_NONE;
                        continue;
                    }
                    Operand inv = {0};
                    bool ok_ov = false;
                    if (in->call_args[0].kind == OP_VREG && in->call_args[0].vreg == iv_phi->dst && IS_LOOP_INV(in->call_args[1])) {
                        inv = in->call_args[1]; ok_ov = true;
                    } else if (in->call_args[1].kind == OP_VREG && in->call_args[1].vreg == iv_phi->dst && IS_LOOP_INV(in->call_args[0])) {
                        inv = in->call_args[0]; ok_ov = true;
                    }
                    if (ok_ov) {
                        idx_add_ok[in->dst] = true;
                        idx_add_off[in->dst] = inv;
                        ovf_guard_ok[in->call_dsts[1]] = true;
                        ovf_guard_off[in->call_dsts[1]] = inv;
                        continue;
                    }
                }

                if (in->op == IR_ADD && in->dst == latch_op.vreg &&
                    in->a.kind == OP_VREG && in->a.vreg == iv_phi->dst &&
                    in->b.kind == OP_IMM_I && in->b.imm_i == 1) {
                    saw_iv_inc = true;
                    continue;
                }
                /* Recognize `idx = inv_off + iv` or negative-index `adj = idx + len` */
                if (in->op == IR_ADD && in->dst >= 0 && type_int_bits(in->ty) == 64 && in->dst != latch_op.vreg) {
                    Operand inv = {0};
                    bool ok_add = false;
                    if (in->a.kind == OP_VREG && in->a.vreg == iv_phi->dst && IS_LOOP_INV(in->b)) {
                        inv = in->b; ok_add = true;
                    } else if (in->b.kind == OP_VREG && in->b.vreg == iv_phi->dst && IS_LOOP_INV(in->a)) {
                        inv = in->a; ok_add = true;
                    }
                    if (ok_add) {
                        idx_add_ok[in->dst] = true;
                        idx_add_off[in->dst] = inv;
                        continue;
                    }
                    /* Negative-index adjustment `adj = idx + len` (where idx is iv or idx_add) */
                    if (in->a.kind == OP_VREG && in->a.vreg >= 0 &&
                        (in->a.vreg == iv_phi->dst || idx_add_ok[in->a.vreg]) &&
                        (IS_LOOP_INV(in->b) || (in->b.kind == OP_VREG && in->b.vreg >= 0 && is_hdr_len[in->b.vreg]))) {
                        adj_add_of[in->dst] = in->a.vreg;
                        continue;
                    }
                }

                /* Recognize `!invariant.load` array header len `[hdr + 0]` and data ptr `[hdr + 8]` */
                if (in->op == IR_LOAD && in->dst >= 0 && in->invariant_load &&
                    in->ty && type_int_bits(in->ty) == 64 && IS_LOOP_INV(in->a)) {
                    is_hdr_len[in->dst] = true;
                    hdr_len_ptr[in->dst] = in->a;
                    continue;
                }
                if (in->op == IR_GEP && in->dst >= 0 && in->gep_base_ty && in->gep_base_ty->kind == TY_I8 &&
                    in->gep_nindices == 1 && in->gep_indices[0].kind == OP_IMM_I && in->gep_indices[0].imm_i == 8 &&
                    IS_LOOP_INV(in->a)) {
                    is_hdr_dp[in->dst] = true;
                    hdr_dp_ptr[in->dst] = in->a;
                    continue;
                }
                if (in->op == IR_LOAD && in->dst >= 0 && in->invariant_load &&
                    in->ty && in->ty->kind == TY_PTR &&
                    in->a.kind == OP_VREG && in->a.vreg >= 0 && is_hdr_dp[in->a.vreg]) {
                    is_hdr_data[in->dst] = true;
                    hdr_data_ptr[in->dst] = hdr_dp_ptr[in->a.vreg];
                    continue;
                }

                /* Recognize negative-index `icmp slt idx, 0`, `select neg, adj, idx`, `icmp uge pos, len` */
                if (in->op == IR_ICMP && in->dst >= 0) {
                    if (in->icmp_pred == ICMP_SLT && in->a.kind == OP_VREG && in->a.vreg >= 0 &&
                        (in->a.vreg == iv_phi->dst || idx_add_ok[in->a.vreg]) &&
                        in->b.kind == OP_IMM_I && in->b.imm_i == 0) {
                        neg_cmp_of[in->dst] = in->a.vreg;
                        continue;
                    }
                    if (in->icmp_pred == ICMP_UGE && in->a.kind == OP_VREG && in->a.vreg >= 0 &&
                        (in->a.vreg == iv_phi->dst || idx_add_ok[in->a.vreg] || norm_idx_of[in->a.vreg] >= 0) &&
                        (IS_LOOP_INV(in->b) || (in->b.kind == OP_VREG && in->b.vreg >= 0 && is_hdr_len[in->b.vreg]))) {
                        oob_idx_of[in->dst] = in->a.vreg;
                        oob_len_of[in->dst] = in->b;
                        continue;
                    }
                }
                if (in->op == IR_SELECT && in->dst >= 0 &&
                    in->a.kind == OP_VREG && in->a.vreg >= 0 && neg_cmp_of[in->a.vreg] >= 0 &&
                    in->b.kind == OP_VREG && in->b.vreg >= 0 && adj_add_of[in->b.vreg] == neg_cmp_of[in->a.vreg] &&
                    in->c.kind == OP_VREG && in->c.vreg == neg_cmp_of[in->a.vreg]) {
                    norm_idx_of[in->dst] = neg_cmp_of[in->a.vreg];
                    continue;
                }

                if (in->op == IR_GEP && in->dst >= 0 && in->gep_base_ty &&
                    in->gep_base_ty->kind == elem_kind && in->gep_nindices == 1 &&
                    in->gep_indices[0].kind == OP_VREG) {
                    int32_t iv_v = in->gep_indices[0].vreg;
                    bool used_norm = false;
                    while (iv_v >= 0 && (uint32_t)iv_v < nv && norm_idx_of[iv_v] >= 0) {
                        iv_v = norm_idx_of[iv_v];
                        used_norm = true;
                    }
                    bool direct_iv = (iv_v == iv_phi->dst);
                    bool shifted_iv = (!direct_iv && iv_v >= 0 && (uint32_t)iv_v < nv && idx_add_ok[iv_v]);
                    if (!direct_iv && !shifted_iv) { body_ok = false; break; }
                    if (used_norm) {
                        Operand off_chk = shifted_iv ? idx_add_off[iv_v] : (Operand){0};
                        if (!vec_add_range_check(checks, &nchecks, 8, shifted_iv, off_chk, (Operand){0}, false)) {
                            body_ok = false; break;
                        }
                    }
                    Operand base_op = in->a;
                    bool is_hdr = false;
                    if (in->a.kind == OP_VREG && in->a.vreg >= 0 && (uint32_t)in->a.vreg < nv && is_hdr_data[in->a.vreg]) {
                        base_op = hdr_data_ptr[in->a.vreg];
                        is_hdr = true;
                    } else if (!IS_LOOP_INV(in->a)) {
                        body_ok = false; break;
                    }
                    Operand off_op = shifted_iv ? idx_add_off[iv_v] : (Operand){0};
                    int bidx = vec_find_or_add_base(bases, base_offs, base_is_hdr, &nbases, 3,
                                                    base_op, is_hdr, off_op);
                    if (bidx < 0) { body_ok = false; break; }
                    gep_to_base[in->dst] = bidx;
                    continue;
                }
                if (in->op == IR_LOAD && in->dst >= 0 && in->ty && in->ty->kind == elem_kind &&
                    in->a.kind == OP_VREG && in->a.vreg >= 0 && gep_to_base[in->a.vreg] >= 0) {
                    if (nnodes >= 24) { body_ok = false; break; }
                    int bidx = gep_to_base[in->a.vreg];
                    base_read[bidx] = true;
                    nodes[nnodes].kind = VOP_LOAD;
                    nodes[nnodes].a = bidx; nodes[nnodes].b = -1; nodes[nnodes].c = -1;
                    nodes[nnodes].f64_bits = 0;
                    vreg_to_node[in->dst] = (int32_t)nnodes++;
                    continue;
                }
                if (in->op == IR_CALL && in->dst >= 0 && in->callee_name && in->call_nargs == 1 &&
                    in->ty && in->ty->kind == elem_kind &&
                    ((!is_f32 && strcmp(in->callee_name, "llvm.sqrt.f64") == 0) ||
                     (is_f32 && strcmp(in->callee_name, "llvm.sqrt.f32") == 0))) {
                    Operand op0 = in->call_args[0];
                    int32_t n0 = (op0.kind == OP_VREG && op0.vreg >= 0) ? vreg_to_node[op0.vreg] : -1;
                    if (n0 < 0 || nnodes >= 24) { body_ok = false; break; }
                    nodes[nnodes].kind = VOP_FSQRT;
                    nodes[nnodes].a = n0; nodes[nnodes].b = -1; nodes[nnodes].c = -1;
                    nodes[nnodes].f64_bits = 0;
                    vreg_to_node[in->dst] = (int32_t)nnodes++;
                    has_fp_op = true;
                    continue;
                }
                if ((in->op == IR_FADD || in->op == IR_FSUB || in->op == IR_FMUL ||
                     in->op == IR_FDIV || in->op == IR_FNEG ||
                     in->op == IR_FMA || in->op == IR_FMSUB ||
                     in->op == IR_FNMADD || in->op == IR_FNMSUB) &&
                    in->dst >= 0 && in->ty && in->ty->kind == elem_kind) {
                    Operand ops[3] = { in->a, in->b, in->c };
                    int32_t nidx[3] = { -1, -1, -1 };
                    int nops = (in->op == IR_FNEG) ? 1 :
                               ((in->op == IR_FMA || in->op == IR_FMSUB ||
                                 in->op == IR_FNMADD || in->op == IR_FNMSUB) ? 3 : 2);
                    for (int k = 0; k < nops && body_ok; k++) {
                        if (ops[k].kind == OP_VREG && ops[k].vreg >= 0 && vreg_to_node[ops[k].vreg] >= 0) {
                            nidx[k] = vreg_to_node[ops[k].vreg];
                        } else if (ops[k].kind == OP_VREG && ops[k].vreg >= 0 && IS_LOOP_INV(ops[k])) {
                            int iidx = vec_find_or_add_op(inv_fps, &ninv_fps, 3, ops[k]);
                            if (iidx < 0 || nnodes >= 24) { body_ok = false; break; }
                            nodes[nnodes].kind = VOP_INV_FP;
                            nodes[nnodes].a = iidx; nodes[nnodes].b = -1; nodes[nnodes].c = -1;
                            nodes[nnodes].f64_bits = 0;
                            nidx[k] = (int32_t)nnodes++;
                        } else if (ops[k].kind == OP_IMM_F) {
                            if (nnodes >= 24) { body_ok = false; break; }
                            nodes[nnodes].kind = VOP_CONST_FP;
                            nodes[nnodes].a = -1; nodes[nnodes].b = -1; nodes[nnodes].c = -1;
                            nodes[nnodes].f64_bits = ops[k].imm_f_bits;
                            nidx[k] = (int32_t)nnodes++;
                        } else {
                            body_ok = false;
                        }
                    }
                    if (!body_ok || nnodes >= 24) { body_ok = false; break; }
                    VecOpKind vk = VOP_FADD;
                    switch (in->op) {
                        case IR_FADD:   vk = VOP_FADD; break;
                        case IR_FSUB:   vk = VOP_FSUB; break;
                        case IR_FMUL:   vk = VOP_FMUL; break;
                        case IR_FDIV:   vk = VOP_FDIV; break;
                        case IR_FNEG:   vk = VOP_FNEG; break;
                        case IR_FMA:    vk = VOP_FMA; break;
                        case IR_FMSUB:  vk = VOP_FMSUB; break;
                        case IR_FNMADD: vk = VOP_FNMADD; break;
                        case IR_FNMSUB: vk = VOP_FNMSUB; break;
                        default: break;
                    }
                    nodes[nnodes].kind = vk;
                    nodes[nnodes].a = nidx[0]; nodes[nnodes].b = nidx[1]; nodes[nnodes].c = nidx[2];
                    nodes[nnodes].f64_bits = 0;
                    vreg_to_node[in->dst] = (int32_t)nnodes++;
                    has_fp_op = true;
                    continue;
                }
                if (in->op == IR_STORE && in->ty && in->ty->kind == elem_kind &&
                    in->b.kind == OP_VREG && in->b.vreg >= 0 && gep_to_base[in->b.vreg] >= 0) {
                    int32_t vnode = -1;
                    if (in->a.kind == OP_VREG && in->a.vreg >= 0 && vreg_to_node[in->a.vreg] >= 0) {
                        vnode = vreg_to_node[in->a.vreg];
                    } else if (in->a.kind == OP_VREG && in->a.vreg >= 0 && IS_LOOP_INV(in->a)) {
                        int iidx = vec_find_or_add_op(inv_fps, &ninv_fps, 3, in->a);
                        if (iidx >= 0 && nnodes < 24) {
                            nodes[nnodes].kind = VOP_INV_FP;
                            nodes[nnodes].a = iidx; nodes[nnodes].b = -1; nodes[nnodes].c = -1;
                            nodes[nnodes].f64_bits = 0;
                            vnode = (int32_t)nnodes++;
                        }
                    }
                    if (vnode < 0 || nnodes >= 24) { body_ok = false; break; }
                    int bidx = gep_to_base[in->b.vreg];
                    base_written[bidx] = true;
                    nodes[nnodes].kind = VOP_STORE;
                    nodes[nnodes].a = bidx; nodes[nnodes].b = vnode; nodes[nnodes].c = -1;
                    nodes[nnodes].f64_bits = 0;
                    nnodes++;
                    has_store = true;
                    continue;
                }
                body_ok = false;
            }
        }
        #undef IS_LOOP_INV

        free(gep_to_base); free(vreg_to_node);
        free(idx_add_ok); free(idx_add_off);
        free(is_hdr_len); free(hdr_len_ptr);
        free(is_hdr_dp); free(hdr_dp_ptr);
        free(is_hdr_data); free(hdr_data_ptr);
        free(neg_cmp_of); free(adj_add_of); free(norm_idx_of);
        free(oob_idx_of); free(oob_len_of);
        free(ovf_guard_ok); free(ovf_guard_off);

        if (!body_ok || !saw_iv_inc || !has_store || !has_fp_op || nbases == 0) continue;

        BasicBlock *V = func_new_block(m, f, "avx2_pre");
        VecLoopDesc *desc = (VecLoopDesc *)arena_alloc(&m->arena, sizeof(VecLoopDesc), _Alignof(VecLoopDesc));
        memset(desc, 0, sizeof(*desc));
        desc->is_f32 = is_f32;
        desc->init = init_op;
        desc->ub = ub_op;
        desc->nbases = nbases;
        desc->bases = (Operand *)arena_alloc(&m->arena, nbases * sizeof(Operand), _Alignof(Operand));
        desc->base_offs = (Operand *)arena_alloc(&m->arena, nbases * sizeof(Operand), _Alignof(Operand));
        desc->base_is_hdr = (bool *)arena_alloc(&m->arena, nbases * sizeof(bool), _Alignof(bool));
        desc->base_read = (bool *)arena_alloc(&m->arena, nbases * sizeof(bool), _Alignof(bool));
        desc->base_written = (bool *)arena_alloc(&m->arena, nbases * sizeof(bool), _Alignof(bool));
        memcpy(desc->bases, bases, nbases * sizeof(Operand));
        memcpy(desc->base_offs, base_offs, nbases * sizeof(Operand));
        memcpy(desc->base_is_hdr, base_is_hdr, nbases * sizeof(bool));
        memcpy(desc->base_read, base_read, nbases * sizeof(bool));
        memcpy(desc->base_written, base_written, nbases * sizeof(bool));

        desc->ninv_fps = ninv_fps;
        if (ninv_fps > 0) {
            desc->inv_fps = (Operand *)arena_alloc(&m->arena, ninv_fps * sizeof(Operand), _Alignof(Operand));
            memcpy(desc->inv_fps, inv_fps, ninv_fps * sizeof(Operand));
        }
        desc->nchecks = nchecks;
        if (nchecks > 0) {
            desc->checks = (VecRangeCheck *)arena_alloc(&m->arena, nchecks * sizeof(VecRangeCheck), _Alignof(VecRangeCheck));
            memcpy(desc->checks, checks, nchecks * sizeof(VecRangeCheck));
        }
        desc->nnodes = nnodes;
        desc->nodes = (VecNode *)arena_alloc(&m->arena, nnodes * sizeof(VecNode), _Alignof(VecNode));
        memcpy(desc->nodes, nodes, nnodes * sizeof(VecNode));

        int32_t iv_vec = func_new_vreg(m, f, m->ty_i64, "iv_vec");
        Inst *vi = inst_new(m, IR_VEC_LOOP_F64, m->ty_i64, iv_vec, iv_phi->line);
        vi->vec_loop = desc;
        bb_append(V, vi);
        Inst *vbr = inst_new(m, IR_BR, m->ty_void, -1, iv_phi->line);
        vbr->br_true = (int32_t)hi;
        bb_append(V, vbr);

        BasicBlock *P = f->blocks[pre_id];
        if (P->last) {
            if (P->last->op == IR_BR && P->last->br_true == (int32_t)hi) P->last->br_true = V->id;
            else if (P->last->op == IR_CONDBR) {
                if (P->last->br_true == (int32_t)hi) P->last->br_true = V->id;
                if (P->last->br_false == (int32_t)hi) P->last->br_false = V->id;
            } else if (P->last->op == IR_SWITCH) {
                if (P->last->br_true == (int32_t)hi) P->last->br_true = V->id;
                for (uint32_t c = 0; c < P->last->sw_ncases; c++)
                    if (P->last->sw_cases[c].block_id == (int32_t)hi) P->last->sw_cases[c].block_id = V->id;
            }
        }
        for (uint32_t k = 0; k < 2; k++) {
            if (iv_phi->phi_in[k].block_id == pre_id) {
                iv_phi->phi_in[k].block_id = V->id;
                iv_phi->phi_in[k].val = make_vreg_operand(iv_vec, m->ty_i64);
                break;
            }
        }
    }

    free(def_bb);
    ir_rebuild_cfg(m, f);
}

/* ============================================================================
 * Module Optimization Driver
 * ============================================================================ */

bool ir_optimize_module(IrModule *m, bool enable_opt) {
    if (!check_reachable_validity(m)) return false;

    if (enable_opt) {
        /* Two passes of small alwaysinline inlining so nested helpers (e.g. rotr32 -> checked_sub)
         * both inline cleanly before constant folding & rotate idiom recognition! */
        for (int pass = 0; pass < 2; pass++) {
            for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
                IrFunction *f = &m->funcs[fi];
                if (!f->reachable || !f->is_defined) continue;
                inline_small_alwaysinline(m, f);
            }
        }
        /* Refresh reachability so inlined overflow intrinsics are marked reachable! */
        refresh_reachability(m);
    }

    if (!prepare_struct_abis(m)) return false;

    for (uint32_t fi = 0; fi < m->nfuncs; fi++) {
        IrFunction *f = &m->funcs[fi];
        if (!f->reachable || !f->is_defined) continue;

        order_blocks_rpo(m, f);
        if (!lower_structs_in_function(m, f)) return false;

        if (enable_opt) {
            run_mem2reg_clean(m, f);
            for (int iter = 0; iter < 6; iter++) {
                bool ch = false;
                if (copy_prop_and_fold(m, f)) ch = true;
                if (forward_invariant_loads(m, f)) ch = true;
                if (run_gvn_and_bounds(m, f)) ch = true;
                if (copy_prop_and_fold(m, f)) ch = true;
                if (recognize_hw_idioms(m, f)) ch = true;
                if (simplify_cfg(m, f)) ch = true;
                while (run_dce(f)) ch = true;
                if (!ch) break;
            }
            if (m->allow_avx2) vectorize_f64_loops(m, f);
            sink_cold_blocks(m, f);
        } else {
            ir_rebuild_cfg(m, f);
            simplify_cfg(m, f);
            for (uint32_t bi = 0; bi < f->nblocks; bi++) {
                for (Inst *in = f->blocks[bi]->first; in; ) {
                    Inst *next = in->next;
                    if (in->op == IR_CALL && in->callee_name && strcmp(in->callee_name, "llvm.assume") == 0)
                        bb_remove(f->blocks[bi], in);
                    in = next;
                }
            }
        }

        split_critical_edges(m, f);
    }

    /* Re-run reachability after constant branch folding (e.g., dead error strings/calls eliminated!) */
    refresh_reachability(m);
    return true;
}
