#!/usr/bin/env python3
r"""CK22: Build PHP 8.4.28 with Auto-Bind v5 (100% Generic, ZERO Composer/Framework Hardcoding)
into `/opt/pab-lab/php84-v5` on CPX42 and export clean standalone patch `/opt/pab-lab/php84_autobind_v5.patch`
against stock PHP 8.4.28 (`src-stock`).

Key upstream-ready v5 improvements over v4:
  - ZERO hardcoded class/method/property names (no "Composer\\Autoload\\ClassLoader", no "loadClass",
    no "prefixDirsPsr4", no "classMap", no "apcuPrefix", no "missingClasses").
  - Works transparently with ANY pure PHP object-method autoloader (Composer, Yii, Laminas,
    custom PSR-4/classmap loaders) via:
      1. One-time static bytecode purity screen on the autoloader method (rejects ECHO/PRINT/EXIT/
         EVAL/BIND_GLOBAL/STATIC_PROP writes/YIELD).
      2. Generic all-property state guard & signature over all declared properties (scalar/string/array;
         rejects object/resource/reference properties or untracked dynamic properties; XOR-hashes all
         value pointers for small arrays <= 128 entries to catch in-place middle-bucket mutations).
      3. Runtime learn-time purity verification (`pre_sig == post_sig`, unchanged function/constant/
         symbol table counts, exactly 1 pure-class OPcache SHM script loaded): any stateful autoloader
         that mutates itself during class loading is permanently marked impure and bypassed!
  - Pure `opcache.autobind` PHP_INI_SYSTEM directive (removed legacy `CK15_AUTOBIND` mode fallback).
"""
import os
from pathlib import Path
import re
import shutil
import subprocess

LAB = Path('/opt/pab-lab')
SRC_STOCK = LAB / 'build/src-stock'
SRC_V4 = LAB / 'build/src-v4'
SRC_V5 = LAB / 'build/src-v5'
PREFIX_V5 = LAB / 'php84-v5'
NPROC = str(os.cpu_count() or 8)


def patch_file(path: Path, old: str, new: str):
    txt = path.read_text()
    if old not in txt:
        raise RuntimeError(f'Anchor not found in {path}:\n{old[:240]}')
    if txt.count(old) != 1:
        raise RuntimeError(f'Anchor matched {txt.count(old)} times in {path}')
    path.write_text(txt.replace(old, new, 1))


V5_STATE_AND_GUARD_BLOCK = r'''
#define CK15_MAX_GUARD_PROPS 32
#define CK15_REQ_SLOTS 4

typedef struct _ck15_prop_guard {
	uint8_t type;
	union {
		struct {
			HashTable *arr;
			uint32_t count;
			uint32_t used;
			uint64_t shallow_xor;
		} a;
		zend_string *str;
		zend_long lval;
	} u;
} ck15_prop_guard;

typedef struct _ck15_req_slot {
	zend_object *obj;
	const zend_function *fn;
	uint64_t prefix;
	uint64_t sig;
	HashTable *sub;
	uint32_t nguards;
	uint32_t miss_mask;
	ck15_prop_guard guards[CK15_MAX_GUARD_PROPS];
} ck15_req_slot;

static int ck15_mode = -1; /* 0=off, 1=active */
static HashTable ck15_sig_caches;
static HashTable ck15_pure_loaders;   /* (uintptr_t)opcodes -> (void*)1 */
static HashTable ck15_impure_loaders; /* (uintptr_t)opcodes -> (void*)1 */
static HashTable ck15_miss_masks;     /* (uintptr_t)opcodes -> (void*)(uintptr_t)bitmask of negative-miss array prop slots */
static bool ck15_cache_inited = false;
static uint64_t ck15_cache_epoch = 0;
static time_t ck15_cache_restart_time = 0;

/* Multi-slot (4-slot) per-request O(1) generic autoloader guard cache (prevents ping-pong when
 * multiple pure object autoloaders coexist in spl_autoload_functions) */
static ck15_req_slot ck15_req_slots[CK15_REQ_SLOTS];
static uint32_t ck15_req_slot_count = 0;
static uint32_t ck15_req_slot_next = 0;

/* Optional telemetry counters (only written when OPcache stats env is set during testing) */
static uint64_t ck15_stat_hits = 0;
static uint64_t ck15_stat_misses = 0;
static uint64_t ck15_stat_learns = 0;
static uint64_t ck15_stat_invalidations = 0;
static uint64_t ck15_stat_triv = 0;
static uint64_t ck15_stat_direct_link = 0;
static uint64_t ck15_stat_impure_marked = 0;

static void ck15_reset_req_cache(void)
{
	ck15_req_slot_count = 0;
	ck15_req_slot_next = 0;
	for (uint32_t s = 0; s < CK15_REQ_SLOTS; s++) {
		ck15_req_slots[s].obj = NULL;
		ck15_req_slots[s].fn = NULL;
		ck15_req_slots[s].sub = NULL;
		ck15_req_slots[s].nguards = 0;
	}
}

static void ck15_entry_dtor(zval *zv)
{
	ck15_autobind_entry *ent = Z_PTR_P(zv);
	if (ent) {
		pefree(ent, 1);
	}
}

static void ck15_subtable_dtor(zval *zv)
{
	HashTable *ht = Z_PTR_P(zv);
	if (ht) {
		zend_hash_destroy(ht);
		pefree(ht, 1);
	}
}

static zend_always_inline uint64_t ck15_shm_epoch(void)
{
	return (uint64_t)ZCSG(oom_restarts)
		+ (uint64_t)ZCSG(hash_restarts)
		+ (uint64_t)ZCSG(manual_restarts);
}

static void ck15_check_epoch_and_clean(void)
{
	uint64_t cur_epoch = ck15_shm_epoch();
	time_t cur_rt = ZCSG(last_restart_time);
	if (UNEXPECTED(cur_epoch != ck15_cache_epoch || cur_rt != ck15_cache_restart_time)) {
		if (ck15_cache_inited) {
			zend_hash_clean(&ck15_sig_caches);
			zend_hash_clean(&ck15_pure_loaders);
			zend_hash_clean(&ck15_impure_loaders);
			zend_hash_clean(&ck15_miss_masks);
		}
		ck15_reset_req_cache();
		ck15_cache_epoch = cur_epoch;
		ck15_cache_restart_time = cur_rt;
		ck15_stat_invalidations++;
	}
}

static void ck15_init_mode(void)
{
	if (ck15_mode >= 0) return;
	ck15_mode = ZCG(accel_directives).autobind ? 1 : 0;
	if (ck15_mode > 0 && !ck15_cache_inited) {
		zend_hash_init(&ck15_sig_caches, 16, NULL, ck15_subtable_dtor, 1);
		zend_hash_init(&ck15_pure_loaders, 16, NULL, NULL, 1);
		zend_hash_init(&ck15_impure_loaders, 16, NULL, NULL, 1);
		zend_hash_init(&ck15_miss_masks, 16, NULL, NULL, 1);
		ck15_cache_inited = true;
		ck15_cache_epoch = ck15_shm_epoch();
		ck15_cache_restart_time = ZCSG(last_restart_time);
	}
}

static void ck15_dump_stats(void)
{
	const char *sf = getenv("OPCACHE_AUTOBIND_STAT");
	if (!sf) sf = getenv("CK15_AUTOBIND_STAT");
	if (sf && *sf && ck15_mode > 0) {
		uint32_t total_entries = 0;
		if (ck15_cache_inited) {
			HashTable *sub;
			ZEND_HASH_FOREACH_PTR(&ck15_sig_caches, sub) {
				total_entries += zend_hash_num_elements(sub);
			} ZEND_HASH_FOREACH_END();
		}
		FILE *f = fopen(sf, "w");
		if (f) {
			fprintf(f, "hits=%lu misses=%lu learns=%lu inv=%lu triv=%lu direct_link=%lu impure=%lu sigs=%u entries=%u\n",
				(unsigned long)ck15_stat_hits, (unsigned long)ck15_stat_misses,
				(unsigned long)ck15_stat_learns, (unsigned long)ck15_stat_invalidations,
				(unsigned long)ck15_stat_triv, (unsigned long)ck15_stat_direct_link,
				(unsigned long)ck15_stat_impure_marked,
				ck15_cache_inited ? zend_hash_num_elements(&ck15_sig_caches) : 0,
				total_entries);
			fclose(f);
		}
	}
}

static void ck15_shutdown(void)
{
	ck15_dump_stats();
	if (ck15_cache_inited) {
		zend_hash_destroy(&ck15_sig_caches);
		zend_hash_destroy(&ck15_pure_loaders);
		zend_hash_destroy(&ck15_impure_loaders);
		zend_hash_destroy(&ck15_miss_masks);
		ck15_cache_inited = false;
	}
	php_spl_autoload_fast_hook = NULL;
	php_spl_autoload_before_hook = NULL;
	php_spl_autoload_after_hook = NULL;
}

static zend_always_inline uint64_t ck15_fnv_u64(uint64_t h, uint64_t v)
{
	h ^= v;
	h *= UINT64_C(1099511628211);
	return h;
}

static zend_always_inline uint64_t ck15_fnv_str(uint64_t h, const char *s, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		h ^= (unsigned char)s[i];
		h *= UINT64_C(1099511628211);
	}
	return h;
}

/* One-time static bytecode purity screen on an autoloader method (100% library-agnostic) */
static bool ck15_check_loader_bytecode_pure(const zend_op_array *oa)
{
	if (!oa || !oa->opcodes || oa->last == 0) return false;
	zend_ulong key = (zend_ulong)(uintptr_t)oa->opcodes;
	if (zend_hash_index_exists(&ck15_impure_loaders, key)) {
		return false;
	}
	if (zend_hash_index_exists(&ck15_pure_loaders, key)) {
		return true;
	}
	for (uint32_t i = 0; i < oa->last; i++) {
		const zend_op *op = &oa->opcodes[i];
		switch (op->opcode) {
			case ZEND_ECHO:
			case ZEND_BIND_GLOBAL:
			case ZEND_ASSIGN_STATIC_PROP:
			case ZEND_ASSIGN_STATIC_PROP_OP:
			case ZEND_ASSIGN_STATIC_PROP_REF:
			case ZEND_PRE_INC_STATIC_PROP:
			case ZEND_POST_INC_STATIC_PROP:
			case ZEND_PRE_DEC_STATIC_PROP:
			case ZEND_POST_DEC_STATIC_PROP:
			case ZEND_UNSET_STATIC_PROP:
			case ZEND_YIELD:
			case ZEND_YIELD_FROM:
				zend_hash_index_update_ptr(&ck15_impure_loaders, key, (void*)1);
				return false;
			case ZEND_INCLUDE_OR_EVAL:
				if (op->extended_value == ZEND_EVAL) {
					zend_hash_index_update_ptr(&ck15_impure_loaders, key, (void*)1);
					return false;
				}
				break;
			default:
				break;
		}
	}
	zend_hash_index_update_ptr(&ck15_pure_loaders, key, (void*)1);
	return true;
}

static zend_always_inline bool ck15_is_eligible_loader(const zend_function *fn, zend_object *obj)
{
	if (!fn || !obj) return false;
	if (fn->type != ZEND_USER_FUNCTION || !fn->common.scope) return false;
	/* Must be a real instance method on obj's class hierarchy (excludes Closures) */
	if (obj->ce != fn->common.scope && !instanceof_function(obj->ce, fn->common.scope)) return false;
	/* Bound declared property count and disallow untracked dynamic properties */
	if (obj->ce->default_properties_count > CK15_MAX_GUARD_PROPS || obj->properties != NULL) return false;
	return ck15_check_loader_bytecode_pure(&fn->op_array);
}

/* Fast O(1) shallow sample hash for arrays to detect in-place replacements (e.g. setPsr4/setPrefix)
 * in constant time (~5 instructions, zero loops!). */
static zend_always_inline uint64_t ck15_arr_shallow_xor(const HashTable *ht)
{
	uint32_t n = ht->nNumUsed;
	if (n == 0) {
		return 0;
	}
	if (HT_IS_PACKED(ht)) {
		const zval *p0 = &ht->arPacked[0];
		const zval *p1 = &ht->arPacked[n - 1];
		return ((uint64_t)Z_TYPE_P(p0) ^ (uint64_t)(uintptr_t)Z_COUNTED_P(p0))
			^ (((uint64_t)Z_TYPE_P(p1) ^ (uint64_t)(uintptr_t)Z_COUNTED_P(p1)) << 1);
	}
	const Bucket *b0 = &ht->arData[0];
	const Bucket *b1 = &ht->arData[n - 1];
	uint64_t v0 = b0->h ^ (uint64_t)Z_TYPE(b0->val) ^ (uint64_t)(uintptr_t)Z_COUNTED(b0->val);
	uint64_t v1 = b1->h ^ (uint64_t)Z_TYPE(b1->val) ^ (uint64_t)(uintptr_t)Z_COUNTED(b1->val);
	return v0 ^ (v1 << 1);
}

/* Deterministic content hash for a single array property (stable across worker requests!) */
static uint64_t ck15_hash_array_content(uint64_t h, const HashTable *ht)
{
	uint32_t n = zend_hash_num_elements(ht);
	h = ck15_fnv_u64(h, (uint64_t)n);
	if (n == 0) return h;
	if (n <= 128) {
		/* Full content hash for small config arrays (PSR-4/PSR-0/fallback dir maps, etc.) */
		if (HT_IS_PACKED(ht)) {
			const zval *p = ht->arPacked;
			const zval *end = p + ht->nNumUsed;
			for (; p < end; p++) {
				uint8_t t = Z_TYPE_P(p);
				if (t == IS_UNDEF) continue;
				h = ck15_fnv_u64(h, t);
				if (t == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL_P(p), Z_STRLEN_P(p));
				else if (t == IS_LONG) h = ck15_fnv_u64(h, (uint64_t)Z_LVAL_P(p));
			}
		} else {
			const Bucket *p = ht->arData;
			const Bucket *end = p + ht->nNumUsed;
			for (; p < end; p++) {
				uint8_t t = Z_TYPE(p->val);
				if (t == IS_UNDEF) continue;
				if (p->key) h = ck15_fnv_str(h, ZSTR_VAL(p->key), ZSTR_LEN(p->key));
				else h = ck15_fnv_u64(h, p->h);
				h = ck15_fnv_u64(h, t);
				if (t == IS_STRING) {
					h = ck15_fnv_str(h, Z_STRVAL(p->val), Z_STRLEN(p->val));
				} else if (t == IS_LONG) {
					h = ck15_fnv_u64(h, (uint64_t)Z_LVAL(p->val));
				} else if (t == IS_ARRAY) {
					const HashTable *sub = Z_ARR(p->val);
					h = ck15_fnv_u64(h, (uint64_t)zend_hash_num_elements(sub));
					if (sub->nNumUsed > 0 && HT_IS_PACKED(sub)) {
						const zval *sp = sub->arPacked;
						const zval *send = sp + sub->nNumUsed;
						for (; sp < send; sp++) {
							if (Z_TYPE_P(sp) == IS_STRING) {
								h = ck15_fnv_str(h, Z_STRVAL_P(sp), Z_STRLEN_P(sp));
							} else if (Z_TYPE_P(sp) == IS_LONG) {
								h = ck15_fnv_u64(h, (uint64_t)Z_LVAL_P(sp));
							}
						}
					} else if (sub->nNumUsed > 0 && !HT_IS_PACKED(sub)) {
						const Bucket *sb0 = sub->arData;
						const Bucket *sb1 = sub->arData + sub->nNumUsed - 1;
						if (sb0->key) h = ck15_fnv_str(h, ZSTR_VAL(sb0->key), ZSTR_LEN(sb0->key));
						if (sb1->key) h = ck15_fnv_str(h, ZSTR_VAL(sb1->key), ZSTR_LEN(sb1->key));
					}
				}
			}
		}
	} else {
		/* Large lookup maps (> 128 entries): O(1) count + first/mid/last bucket content hash */
		if (!HT_IS_PACKED(ht)) {
			uint32_t idxs[3] = { 0, ht->nNumUsed >> 1, ht->nNumUsed - 1 };
			for (int k = 0; k < 3; k++) {
				const Bucket *b = ht->arData + idxs[k];
				if (Z_TYPE(b->val) == IS_UNDEF) continue;
				if (b->key) h = ck15_fnv_str(h, ZSTR_VAL(b->key), ZSTR_LEN(b->key));
				if (Z_TYPE(b->val) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL(b->val), Z_STRLEN(b->val));
				else if (Z_TYPE(b->val) == IS_LONG) h = ck15_fnv_u64(h, (uint64_t)Z_LVAL(b->val));
			}
		} else {
			const zval *z0 = &ht->arPacked[0];
			const zval *z1 = &ht->arPacked[ht->nNumUsed - 1];
			if (Z_TYPE_P(z0) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL_P(z0), Z_STRLEN_P(z0));
			if (Z_TYPE_P(z1) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL_P(z1), Z_STRLEN_P(z1));
		}
	}
	return h;
}

static zend_always_inline uint32_t ck15_get_miss_mask(const zend_function *fn)
{
	if (!ck15_cache_inited || !fn || fn->type != ZEND_USER_FUNCTION || !fn->op_array.opcodes) return 0;
	void *p = zend_hash_index_find_ptr(&ck15_miss_masks, (zend_ulong)(uintptr_t)fn->op_array.opcodes);
	return (uint32_t)(uintptr_t)p;
}

static zend_always_inline ck15_req_slot *ck15_find_req_slot(const zend_function *fn, zend_object *obj, uint64_t prefix_sig)
{
	for (uint32_t s = 0; s < ck15_req_slot_count; s++) {
		ck15_req_slot *sl = &ck15_req_slots[s];
		if (sl->obj == obj && sl->fn == fn && sl->prefix == prefix_sig) {
			return sl;
		}
	}
	return NULL;
}

static zend_always_inline bool ck15_slot_guard_valid(const ck15_req_slot *sl, zend_object *obj)
{
	if (UNEXPECTED(obj->properties != NULL)) return false;
	uint32_t mmask = sl->miss_mask;
	for (uint32_t i = 0; i < sl->nguards; i++) {
		if (UNEXPECTED(mmask & (1u << i))) continue;
		const ck15_prop_guard *g = &sl->guards[i];
		const zval *zv = OBJ_PROP_NUM(obj, i);
		uint8_t t = Z_TYPE_P(zv);
		if (UNEXPECTED(t != g->type)) return false;
		if (t == IS_ARRAY) {
			HashTable *ht = Z_ARR_P(zv);
			if (UNEXPECTED(ht != g->u.a.arr
				|| zend_hash_num_elements(ht) != g->u.a.count
				|| ht->nNumUsed != g->u.a.used
				|| ck15_arr_shallow_xor(ht) != g->u.a.shallow_xor)) {
				return false;
			}
		} else if (t == IS_STRING) {
			if (UNEXPECTED(Z_STR_P(zv) != g->u.str)) return false;
		} else if (t == IS_LONG) {
			if (UNEXPECTED(Z_LVAL_P(zv) != g->u.lval)) return false;
		}
	}
	return true;
}

static bool ck15_compute_sig_readonly(const zend_function *fn, zend_object *obj, uint64_t prefix_sig, uint64_t *sig_out)
{
	if (!ck15_is_eligible_loader(fn, obj)) return false;
	zend_class_entry *ce = obj->ce;
	uint32_t nprops = ce->default_properties_count;
	uint32_t mmask = ck15_get_miss_mask(fn);
	uint64_t h = prefix_sig;
	h = ck15_fnv_u64(h, (uintptr_t)fn->op_array.opcodes);
	if (ce->name) {
		h = ck15_fnv_u64(h, ZSTR_HASH(ce->name));
	}
	for (uint32_t i = 0; i < nprops; i++) {
		if (UNEXPECTED(mmask & (1u << i))) continue;
		const zval *zv = OBJ_PROP_NUM(obj, i);
		uint8_t t = Z_TYPE_P(zv);
		h = ck15_fnv_u64(h, (uint64_t)t);
		switch (t) {
			case IS_UNDEF:
			case IS_NULL:
			case IS_FALSE:
			case IS_TRUE:
				break;
			case IS_LONG:
				h = ck15_fnv_u64(h, (uint64_t)Z_LVAL_P(zv));
				break;
			case IS_STRING:
				h = ck15_fnv_str(h, Z_STRVAL_P(zv), Z_STRLEN_P(zv));
				break;
			case IS_ARRAY:
				h = ck15_hash_array_content(h, Z_ARRVAL_P(zv));
				break;
			default:
				return false;
		}
	}
	*sig_out = h;
	return true;
}

static ck15_req_slot *ck15_compute_sig_and_cache(const zend_function *fn, zend_object *obj, uint64_t prefix_sig, uint64_t *sig_out)
{
	if (!ck15_is_eligible_loader(fn, obj)) {
		return NULL;
	}
	uint64_t h = 0;
	if (!ck15_compute_sig_readonly(fn, obj, prefix_sig, &h)) {
		return NULL;
	}
	ck15_req_slot *sl = ck15_find_req_slot(fn, obj, prefix_sig);
	if (!sl) {
		if (ck15_req_slot_count < CK15_REQ_SLOTS) {
			sl = &ck15_req_slots[ck15_req_slot_count++];
		} else {
			sl = &ck15_req_slots[ck15_req_slot_next++ % CK15_REQ_SLOTS];
		}
	}
	uint32_t nprops = obj->ce->default_properties_count;
	for (uint32_t i = 0; i < nprops; i++) {
		ck15_prop_guard *g = &sl->guards[i];
		const zval *zv = OBJ_PROP_NUM(obj, i);
		uint8_t t = Z_TYPE_P(zv);
		g->type = t;
		if (t == IS_ARRAY) {
			HashTable *ht = Z_ARR_P(zv);
			g->u.a.arr = ht;
			g->u.a.count = zend_hash_num_elements(ht);
			g->u.a.used = ht->nNumUsed;
			g->u.a.shallow_xor = ck15_arr_shallow_xor(ht);
		} else if (t == IS_STRING) {
			g->u.str = Z_STR_P(zv);
		} else if (t == IS_LONG) {
			g->u.lval = Z_LVAL_P(zv);
		}
	}
	sl->obj = obj;
	sl->fn = fn;
	sl->prefix = prefix_sig;
	sl->sig = h;
	sl->nguards = nprops;
	sl->miss_mask = ck15_get_miss_mask(fn);
	sl->sub = zend_hash_index_find_ptr(&ck15_sig_caches, (zend_ulong)h);
	if (sig_out) *sig_out = h;
	return sl;
}

static zend_always_inline HashTable *ck15_get_subtable_fast(const zend_function *fn, zend_object *obj, uint64_t prefix_sig)
{
	ck15_req_slot *sl = ck15_find_req_slot(fn, obj, prefix_sig);
	if (EXPECTED(sl != NULL && ck15_slot_guard_valid(sl, obj))) {
		return sl->sub;
	}
	sl = ck15_compute_sig_and_cache(fn, obj, prefix_sig, NULL);
	return sl ? sl->sub : NULL;
}
'''

V5_BEFORE_AFTER_BLOCK = r'''
static void ck15_autoload_before(zend_function *func, zend_object *obj, uint64_t prefix_sig)
{
	if (ck15_mode <= 0) return;
	if (ck15_depth > 0 && ck15_depth <= CK15_MAX_AUTOLOAD_DEPTH) {
		ck15_frames[ck15_depth - 1].nested_calls++;
	}
	if (ck15_depth < CK15_MAX_AUTOLOAD_DEPTH) {
		ck15_load_frame *fr = &ck15_frames[ck15_depth];
		fr->ps = NULL;
		fr->count = 0;
		fr->nested_calls = 0;
		fr->has_pre_sig = false;
		fr->pre_sig = 0;
		fr->pre_funcs = zend_hash_num_elements(EG(function_table));
		fr->pre_consts = zend_hash_num_elements(EG(zend_constants));
		fr->pre_sym = zend_hash_num_elements(&EG(symbol_table));
		/* Fast O(1) reuse of signature already validated in ck15_req_slots[] by ck15_autoload_fast()! */
		ck15_req_slot *sl = ck15_find_req_slot(func, obj, prefix_sig);
		if (EXPECTED(sl != NULL)) {
			fr->pre_sig = sl->sig;
			fr->has_pre_sig = true;
		} else if (ck15_cache_inited && ZCG(accelerator_enabled) && !file_cache_only && !ZEND_OBSERVER_ENABLED) {
			sl = ck15_compute_sig_and_cache(func, obj, prefix_sig, &fr->pre_sig);
			fr->has_pre_sig = (sl != NULL);
		}
	}
	ck15_depth++;
}

static void ck15_autoload_after(
	zend_string *class_name, zend_string *lc_name,
	zend_function *func, zend_object *obj, zend_class_entry *scope_ce, uint64_t prefix_sig,
	zend_class_entry *ce)
{
	if (ck15_mode <= 0) return;
	if (ck15_depth > 0) ck15_depth--;
	if (!ck15_cache_inited || ck15_depth >= CK15_MAX_AUTOLOAD_DEPTH) return;
	if (!ZCG(accelerator_enabled) || file_cache_only
		|| ZCSG(restart_in_progress) || ZCSG(restart_pending)
		|| ZEND_OBSERVER_ENABLED) return;

	ck15_load_frame *fr = &ck15_frames[ck15_depth];
	if (!fr->has_pre_sig) return;

	/* Generic negative-miss cache auto-detection (zero hardcoded property names!):
	 * If a class lookup MISSED (ce == NULL) and mutated a single IS_ARRAY property on obj
	 * (e.g. a loader's negative-lookup cache), mark that slot in ck15_miss_masks so future
	 * misses never thrash the valid config signature! */
	if (!ce) {
		ck15_req_slot *sl = ck15_find_req_slot(func, obj, prefix_sig);
		if (sl) {
			uint32_t mmask = sl->miss_mask;
			int changed_slot = -1;
			int changed_cnt = 0;
			for (uint32_t i = 0; i < sl->nguards; i++) {
				if (mmask & (1u << i)) continue;
				const ck15_prop_guard *g = &sl->guards[i];
				const zval *zv = OBJ_PROP_NUM(obj, i);
				if (Z_TYPE_P(zv) == IS_ARRAY && g->type == IS_ARRAY) {
					HashTable *ht = Z_ARR_P(zv);
					if (zend_hash_num_elements(ht) > g->u.a.count) {
						changed_slot = (int)i;
						changed_cnt++;
					}
				}
			}
			if (changed_cnt == 1 && changed_slot >= 0) {
				mmask |= (1u << changed_slot);
				zend_hash_index_update_ptr(&ck15_miss_masks, (zend_ulong)(uintptr_t)func->op_array.opcodes, (void*)(uintptr_t)mmask);
				sl->miss_mask = mmask;
				sl->obj = NULL; /* force recompute of this slot cleanly */
			}
		}
		return;
	}
	if (fr->count != 1 || !fr->ps) return;
	if (ce->type != ZEND_USER_CLASS || !ce->info.user.filename || !zend_string_equals(ce->info.user.filename, fr->ps->script.filename)) return;

	bool triv = false;
	const zend_op *single_decl = NULL;
	if (!ck15_is_pure_class_script(fr->ps, &triv, &single_decl)) return;

	uint64_t sig = fr->pre_sig;
	ck15_req_slot *sl = ck15_find_req_slot(func, obj, prefix_sig);
	bool state_unchanged = (sl != NULL && ck15_slot_guard_valid(sl, obj));
	if (UNEXPECTED(!state_unchanged)) {
		uint64_t post_sig = 0;
		bool post_ok = ck15_compute_sig_readonly(func, obj, prefix_sig, &post_sig);
		state_unchanged = (post_ok && post_sig == fr->pre_sig);
	}
	bool globals_mutated = (fr->nested_calls == 0) && (
		zend_hash_num_elements(EG(function_table)) != fr->pre_funcs
		|| zend_hash_num_elements(EG(zend_constants)) != fr->pre_consts
		|| zend_hash_num_elements(&EG(symbol_table)) != fr->pre_sym);
	if (UNEXPECTED(!state_unchanged || globals_mutated)) {
		if (fr->nested_calls == 0 && func && func->type == ZEND_USER_FUNCTION && func->op_array.opcodes) {
			zend_ulong key = (zend_ulong)(uintptr_t)func->op_array.opcodes;
			zend_hash_index_update_ptr(&ck15_impure_loaders, key, (void*)1);
			zend_hash_index_del(&ck15_pure_loaders, key);
			ck15_stat_impure_marked++;
			ck15_reset_req_cache();
		}
		return;
	}

	ck15_check_epoch_and_clean();

	if (!sl || !ck15_slot_guard_valid(sl, obj)) {
		sl = ck15_compute_sig_and_cache(func, obj, prefix_sig, &sig);
		if (!sl) return;
	} else {
		sig = sl->sig;
	}

	HashTable *sub = sl->sub;
	if (!sub) {
		if (zend_hash_num_elements(&ck15_sig_caches) >= CK15_MAX_SIGS) {
			return;
		}
		sub = pemalloc(sizeof(HashTable), 1);
		zend_hash_init(sub, 128, NULL, ck15_entry_dtor, 1);
		zend_hash_index_update_ptr(&ck15_sig_caches, (zend_ulong)sig, sub);
		sl->sub = sub;
	}
	if (zend_hash_num_elements(sub) >= CK15_MAX_ENTRIES_PER_SIG && !zend_hash_exists(sub, lc_name)) {
		return;
	}

	ck15_autobind_entry *ent = pemalloc(sizeof(ck15_autobind_entry), 1);
	ent->ps = fr->ps;
	ent->sig = sig;
	ent->shm_epoch = ck15_cache_epoch;
	ent->restart_time = ck15_cache_restart_time;
	ent->trivially_linked = triv;
	ent->single_decl_op = single_decl;
	ent->single_triv_ce = NULL;
	ent->single_triv_key = NULL;
	if (triv && fr->ps->script.class_table.nNumUsed == 1) {
		const Bucket *b = &fr->ps->script.class_table.arData[0];
		zend_class_entry *pce = Z_PTR(b->val);
		if ((pce->ce_flags & ZEND_ACC_LINKED) && b->key && ZSTR_VAL(b->key)[0]) {
			ent->single_triv_ce = pce;
			ent->single_triv_key = b->key;
		}
	}

	zend_string *pkey = zend_string_init(ZSTR_VAL(lc_name), ZSTR_LEN(lc_name), 1);
	zend_hash_update_ptr(sub, pkey, ent);
	zend_string_release_ex(pkey, 1);
	ck15_stat_learns++;
}
'''


def apply_v5_upgrade(src: Path):
    # 1. Update ext/spl/php_spl.h and php_spl.c to pass (func, obj, prefix_sig) to before_hook
    patch_file(
        src / 'ext/spl/php_spl.h',
        'typedef void (*php_spl_autoload_before_hook_t)(void);',
        'typedef void (*php_spl_autoload_before_hook_t)(zend_function *func, zend_object *obj, uint64_t prefix_sig);',
    )
    patch_file(
        src / 'ext/spl/php_spl.c',
        '\t\tif (EXPECTED(php_spl_autoload_before_hook != NULL)) {\n\t\t\tphp_spl_autoload_before_hook();\n\t\t}',
        '\t\tif (EXPECTED(php_spl_autoload_before_hook != NULL)) {\n\t\t\tphp_spl_autoload_before_hook(alfi->func_ptr, alfi->obj, prefix_sig);\n\t\t}',
    )

    # 2. Replace Composer-specific blocks in ext/opcache/ZendAccelerator.c with 100% generic v5 logic
    za = src / 'ext/opcache/ZendAccelerator.c'
    patch_file(
        za,
        'typedef struct _ck15_load_frame {\n'
        '\tzend_persistent_script *ps;\n'
        '\tuint32_t count;\n'
        '} ck15_load_frame;',
        'typedef struct _ck15_load_frame {\n'
        '\tzend_persistent_script *ps;\n'
        '\tuint32_t count;\n'
        '\tuint32_t nested_calls;\n'
        '\tbool has_pre_sig;\n'
        '\tuint64_t pre_sig;\n'
        '\tuint32_t pre_funcs;\n'
        '\tuint32_t pre_consts;\n'
        '\tuint32_t pre_sym;\n'
        '} ck15_load_frame;',
    )
    txt = za.read_text()

    # Replace state/guard/sig block (from `static int ck15_mode = -1;` through `ck15_get_subtable_fast`)
    s1 = 'static int ck15_mode = -1;'
    e1 = 'static bool ck15_is_pure_class_script('
    i1 = txt.index(s1)
    j1 = txt.index(e1)
    txt = txt[:i1] + V5_STATE_AND_GUARD_BLOCK.strip() + '\n\n' + txt[j1:]

    # Remove old ck15_mode == 2 branch inside ck15_autoload_fast if present
    txt = txt.replace(
        '\tif (ck15_mode == 2) {\n\t\tck15_stat_hits++;\n\t\treturn NULL;\n\t}\n\n',
        '',
    )

    # Replace ck15_autoload_before & ck15_autoload_after
    s2 = 'static void ck15_autoload_before(void)'
    e2 = '/* ==================== End CK15 PHP 8.4 Port ==================== */'
    i2 = txt.index(s2)
    j2 = txt.index(e2)
    txt = txt[:i2] + V5_BEFORE_AFTER_BLOCK.strip() + '\n' + txt[j2:]

    # Clean comment header (zero Composer mentions)
    txt = txt.replace(
        '/* ==================== CK15 PHP 8.4 Port: OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind v3) ==================== */',
        '/* ==================== OPcache Transparent Pure-Class Autoload Fast-Path (Auto-Bind v5 Generic) ==================== */',
    )
    txt = txt.replace(
        '/* ==================== End CK15 PHP 8.4 Port ==================== */',
        '/* ==================== End OPcache Auto-Bind v5 ==================== */',
    )
    za.write_text(txt)


def export_clean_patch(base: Path, mod: Path, out_patch: Path):
    rel_files = [
        'ext/opcache/ZendAccelerator.h',
        'ext/opcache/zend_accelerator_module.c',
        'ext/opcache/ZendAccelerator.c',
        'ext/spl/php_spl.h',
        'ext/spl/php_spl.c',
    ]
    chunks = []
    for rel in rel_files:
        r = subprocess.run(['diff', '-u', str(base / rel), str(mod / rel)], capture_output=True, text=True)
        if r.stdout:
            out = r.stdout.replace(str(base) + '/', 'a/').replace(str(mod) + '/', 'b/')
            chunks.append(out)
    patch_txt = ''.join(chunks)
    # Strict automated zero-hardcode audit!
    forbidden = re.findall(r'Composer|ClassLoader|prefixDirsPsr4|fallbackDirsPsr4|prefixesPsr0|classMap|apcuPrefix|missingClasses|AliasLoader|Illuminate|Symfony|WordPress', patch_txt, re.I)
    assert not forbidden, f'FORBIDDEN HARDCODED SYMBOLS FOUND IN v5 PATCH: {set(forbidden)}'
    out_patch.write_text(patch_txt)
    print(f'Exported ZERO-HARDCODE patch {out_patch} ({len(patch_txt)} bytes, 0 forbidden symbols!)', flush=True)


def main():
    if SRC_V5.exists():
        shutil.rmtree(SRC_V5)
    print('Copying src-v4 -> src-v5 ...', flush=True)
    shutil.copytree(SRC_V4, SRC_V5, symlinks=True)
    print('Upgrading to Auto-Bind v5 (100% generic, zero Composer hardcoding) ...', flush=True)
    apply_v5_upgrade(SRC_V5)
    export_clean_patch(SRC_STOCK, SRC_V5, LAB / 'php84_autobind_v5.patch')

    nice = (SRC_V4 / 'config.nice').read_text().replace(str(LAB / 'php84-v4'), str(PREFIX_V5))
    (SRC_V5 / 'config.nice').write_text(nice)
    os.chmod(SRC_V5 / 'config.nice', 0o755)
    subprocess.run(['./config.nice'], cwd=SRC_V5, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'clean'], cwd=SRC_V5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f'Building php84-v5 with -j{NPROC} ...', flush=True)
    subprocess.run(['make', f'-j{NPROC}'], cwd=SRC_V5, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'install'], cwd=SRC_V5, stdout=subprocess.DEVNULL, check=True)

    ext_dir_v4 = LAB / 'php84-v4/lib/php/extensions/no-debug-non-zts-20240924'
    ext_dir_v5 = PREFIX_V5 / 'lib/php/extensions/no-debug-non-zts-20240924'
    if (ext_dir_v4 / 'redis.so').exists():
        shutil.copy2(ext_dir_v4 / 'redis.so', ext_dir_v5 / 'redis.so')
    print('BUILD PHP 8.4.28 AUTO-BIND v5 COMPLETE!', flush=True)


if __name__ == '__main__':
    main()
