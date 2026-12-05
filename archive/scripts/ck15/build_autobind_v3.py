"""Build CK15 Auto-Bind v3 (hardened + direct zero-execute C class binding for linked classes)
from pinned php-src (kept 100% untouched). Emits exact unified patch ck15/patches/ck15_autobind_v3.patch
and builds release + ASan/UBSan/ZEND_DEBUG binaries for both FPM and CLI."""
import difflib
import re
import subprocess
from pathlib import Path

CK15 = Path(__file__).resolve().parents[1]
ROOT = CK15.parent
SRC = ROOT / 'php-src'
BUILD = CK15 / 'build/src'
BUILD.mkdir(parents=True, exist_ok=True)
(BUILD / 'Zend').mkdir(exist_ok=True)
(BUILD / 'ext/opcache').mkdir(parents=True, exist_ok=True)
CORE = ROOT / 'builds/release-mbregex'
FPM_OBJ_DIR = ROOT / 'ck9/build/fpm-baseline/sapi/fpm'


def replace_once(text, old, new):
    cnt = text.count(old)
    assert cnt == 1, f'Expected 1 occurrence of anchor, got {cnt}: {old[:80]!r}'
    return text.replace(old, new, 1)


orig_h = (SRC / 'Zend/zend_autoload.h').read_text()
orig_c = (SRC / 'Zend/zend_autoload.c').read_text()
orig_acc = (SRC / 'ext/opcache/ZendAccelerator.c').read_text()

# --- 1. Patch Zend/zend_autoload.h ---
new_h = replace_once(
    orig_h,
    'void zend_autoload_shutdown(void);',
    '''void zend_autoload_shutdown(void);

/* CK15 OPcache transparent pure-class autoload fast-path hooks */
typedef zend_class_entry *(*zend_autoload_fast_hook_t)(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig);
typedef void (*zend_autoload_before_hook_t)(void);
typedef void (*zend_autoload_after_hook_t)(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig,
	zend_class_entry *ce);

extern ZEND_API zend_autoload_fast_hook_t zend_autoload_fast_hook;
extern ZEND_API zend_autoload_before_hook_t zend_autoload_before_hook;
extern ZEND_API zend_autoload_after_hook_t zend_autoload_after_hook;'''
)

# --- 2. Patch Zend/zend_autoload.c ---
new_c = replace_once(
    orig_c,
    'ZEND_TLS HashTable *zend_class_autoload_functions;',
    '''ZEND_TLS HashTable *zend_class_autoload_functions;

ZEND_API zend_autoload_fast_hook_t zend_autoload_fast_hook = NULL;
ZEND_API zend_autoload_before_hook_t zend_autoload_before_hook = NULL;
ZEND_API zend_autoload_after_hook_t zend_autoload_after_hook = NULL;

static zend_always_inline uint64_t ck15_mix_u64(uint64_t h, uint64_t v)
{
	h ^= v;
	h *= UINT64_C(1099511628211);
	return h;
}'''
)

new_c = replace_once(
    new_c,
    '''\tHashPosition pos;
\tzend_hash_internal_pointer_reset_ex(class_autoload_functions, &pos);
\twhile (true) {
\t\tzend_fcall_info_cache *func_info = zend_hash_get_current_data_ptr_ex(class_autoload_functions, &pos);
\t\tif (!func_info) {
\t\t\tbreak;
\t\t}
\t\tzend_call_known_fcc(func_info, /* retval */ NULL, /* param_count */ 1, /* params */ &zname, /* named_params */ NULL);

\t\tif (EG(exception)) {
\t\t\treturn NULL;
\t\t}
\t\tif (ZSTR_HAS_CE_CACHE(class_name) && ZSTR_GET_CE_CACHE(class_name)) {
\t\t\treturn (zend_class_entry*)ZSTR_GET_CE_CACHE(class_name);
\t\t}

\t\tzend_class_entry *ce = zend_hash_find_ptr(EG(class_table), lc_name);
\t\tif (ce) {
\t\t\treturn ce;
\t\t}

\t\tzend_hash_move_forward_ex(class_autoload_functions, &pos);
\t}''',
    '''\tHashPosition pos;
\tzend_hash_internal_pointer_reset_ex(class_autoload_functions, &pos);
\tuint64_t prefix_sig = UINT64_C(14695981039346656037);
\twhile (true) {
\t\tzend_fcall_info_cache *func_info = zend_hash_get_current_data_ptr_ex(class_autoload_functions, &pos);
\t\tif (!func_info) {
\t\t\tbreak;
\t\t}
\t\tprefix_sig = ck15_mix_u64(prefix_sig, (uintptr_t)func_info->function_handler);
\t\tprefix_sig = ck15_mix_u64(prefix_sig, (uintptr_t)func_info->called_scope);
\t\tif (EXPECTED(zend_autoload_fast_hook != NULL)) {
\t\t\tzend_class_entry *fast_ce = zend_autoload_fast_hook(class_name, lc_name, func_info, prefix_sig);
\t\t\tif (fast_ce) {
\t\t\t\treturn fast_ce;
\t\t\t}
\t\t\tif (UNEXPECTED(EG(exception))) {
\t\t\t\treturn NULL;
\t\t\t}
\t\t}
\t\tif (EXPECTED(zend_autoload_before_hook != NULL)) {
\t\t\tzend_autoload_before_hook();
\t\t}
\t\tzend_call_known_fcc(func_info, /* retval */ NULL, /* param_count */ 1, /* params */ &zname, /* named_params */ NULL);

\t\tzend_class_entry *found_ce = NULL;
\t\tif (!EG(exception)) {
\t\t\tif (ZSTR_HAS_CE_CACHE(class_name) && ZSTR_GET_CE_CACHE(class_name)) {
\t\t\t\tfound_ce = (zend_class_entry*)ZSTR_GET_CE_CACHE(class_name);
\t\t\t} else {
\t\t\t\tfound_ce = zend_hash_find_ptr(EG(class_table), lc_name);
\t\t\t}
\t\t}
\t\tif (EXPECTED(zend_autoload_after_hook != NULL)) {
\t\t\tzend_autoload_after_hook(class_name, lc_name, func_info, prefix_sig, found_ce);
\t\t}
\t\tif (EG(exception)) {
\t\t\treturn NULL;
\t\t}
\t\tif (found_ce) {
\t\t\treturn found_ce;
\t\t}

\t\tzend_hash_move_forward_ex(class_autoload_functions, &pos);
\t}'''
)

# --- 3. Patch ext/opcache/ZendAccelerator.c ---
autobind_code = r'''
/* ==================== CK15 Auto-Bind v3: Transparent Pure-Class Autoload Fast-Path ==================== */
#include "Zend/zend_autoload.h"
#include "Zend/zend_observer.h"

#define CK15_MAX_SIGS 64
#define CK15_MAX_ENTRIES_PER_SIG 8192

typedef struct _ck15_autobind_entry {
	zend_persistent_script *ps;
	uint64_t sig;
	uint64_t shm_epoch;
	time_t restart_time;
	/* Fast single-class metadata (immutable SHM pointers valid for shm_epoch) */
	zend_class_entry *single_triv_ce;   /* non-NULL iff 1 trivially-linked class in file */
	zend_string *single_triv_key;       /* SHM interned lcname key for single_triv_ce */
	const zend_op *single_decl_op;      /* non-NULL iff 1 DECLARE_CLASS(_DELAYED) op in file */
	bool trivially_linked;
} ck15_autobind_entry;

static int ck15_mode = -1; /* 0=off, 1=active, 2=lookup-only */
static HashTable ck15_sig_caches;
static bool ck15_cache_inited = false;
static uint64_t ck15_cache_epoch = 0;
static time_t ck15_cache_restart_time = 0;
static uint64_t ck15_stat_hits = 0;
static uint64_t ck15_stat_misses = 0;
static uint64_t ck15_stat_learns = 0;
static uint64_t ck15_stat_invalidations = 0;
static uint64_t ck15_stat_triv = 0;
static uint64_t ck15_stat_direct_link = 0;

/* Monotonic SHM restart generation counter (handles multiple opcache_reset() calls within 1 second) */
static zend_always_inline uint64_t ck15_shm_epoch(void)
{
	return (uint64_t)ZCSG(oom_restarts)
		+ (uint64_t)ZCSG(hash_restarts)
		+ (uint64_t)ZCSG(manual_restarts);
}

static void ck15_entry_dtor(zval *zv)
{
	pefree(Z_PTR_P(zv), 1);
}

static void ck15_subtable_dtor(zval *zv)
{
	HashTable *ht = Z_PTR_P(zv);
	zend_hash_destroy(ht);
	pefree(ht, 1);
}

/* Per-request O(1) fast guard for active Composer\Autoload\ClassLoader (reset on RINIT) */
static zend_object *ck15_req_obj = NULL;
static uint64_t ck15_req_prefix = 0;
static uint64_t ck15_req_sig = 0;
static HashTable *ck15_req_sub = NULL;

typedef struct _ck15_arr_guard {
	int slot;
	zend_array *arr;
	uint32_t count;
} ck15_arr_guard;

static ck15_arr_guard ck15_g_psr4;
static ck15_arr_guard ck15_g_fb4;
static ck15_arr_guard ck15_g_psr0;
static ck15_arr_guard ck15_g_fb0;
static ck15_arr_guard ck15_g_cmap;
static int ck15_slot_incpath = -1;
static int ck15_slot_auth = -1;
static int ck15_slot_apcu = -1;
static uint8_t ck15_val_incpath = 0;
static uint8_t ck15_val_auth = 0;

static zend_always_inline void ck15_reset_req_cache(void)
{
	ck15_req_obj = NULL;
	ck15_req_sub = NULL;
}

static zend_always_inline void ck15_check_epoch_and_clean(void)
{
	uint64_t ep = ck15_shm_epoch();
	time_t rt = ZCSG(last_restart_time);
	if (UNEXPECTED(ep != ck15_cache_epoch || rt != ck15_cache_restart_time)) {
		if (ck15_cache_inited) {
			zend_hash_clean(&ck15_sig_caches);
		}
		ck15_cache_epoch = ep;
		ck15_cache_restart_time = rt;
		ck15_reset_req_cache();
		ck15_stat_invalidations++;
	}
}

static void ck15_init_mode(void)
{
	if (ck15_mode >= 0) return;
	const char *env = getenv("CK15_AUTOBIND");
	if (!env) env = getenv("CK14_AUTOBIND");
	if (env && strcmp(env, "lookup") == 0) {
		ck15_mode = 2;
	} else if (env && atoi(env) > 0) {
		ck15_mode = 1;
	} else {
		ck15_mode = 0;
	}
	if (ck15_mode > 0 && !ck15_cache_inited) {
		zend_hash_init(&ck15_sig_caches, 16, NULL, ck15_subtable_dtor, 1);
		ck15_cache_inited = true;
		ck15_cache_epoch = ck15_shm_epoch();
		ck15_cache_restart_time = ZCSG(last_restart_time);
	}
}

static void ck15_dump_stats(void)
{
	const char *sf = getenv("CK15_AUTOBIND_STAT");
	if (!sf) sf = getenv("CK14_AUTOBIND_STAT");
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
			fprintf(f, "hits=%lu misses=%lu learns=%lu inv=%lu triv=%lu direct_link=%lu sigs=%u entries=%u\n",
				(unsigned long)ck15_stat_hits, (unsigned long)ck15_stat_misses,
				(unsigned long)ck15_stat_learns, (unsigned long)ck15_stat_invalidations,
				(unsigned long)ck15_stat_triv, (unsigned long)ck15_stat_direct_link,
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
		ck15_cache_inited = false;
	}
	zend_autoload_fast_hook = NULL;
	zend_autoload_before_hook = NULL;
	zend_autoload_after_hook = NULL;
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

/* Conservative eligibility: Composer\Autoload\ClassLoader::loadClass only. */
static zend_always_inline bool ck15_is_eligible_loader(const zend_fcall_info_cache *fcc)
{
	if (!fcc || !fcc->function_handler || !fcc->object) return false;
	const zend_function *fn = fcc->function_handler;
	if (fn->type != ZEND_USER_FUNCTION || !fn->common.scope || !fn->common.function_name) return false;
	return zend_string_equals_literal(fn->common.scope->name, "Composer\\Autoload\\ClassLoader")
		&& zend_string_equals_literal(fn->common.function_name, "loadClass");
}

static zend_always_inline void ck15_capture_arr_guard(ck15_arr_guard *g, zend_object *obj, int slot)
{
	g->slot = slot;
	if (slot >= 0) {
		zval *zv = OBJ_PROP_NUM(obj, slot);
		if (Z_TYPE_P(zv) == IS_ARRAY) {
			g->arr = Z_ARR_P(zv);
			g->count = zend_hash_num_elements(g->arr);
			return;
		}
	}
	g->arr = NULL;
	g->count = 0;
}

static zend_always_inline bool ck15_check_arr_guard(const ck15_arr_guard *g, zend_object *obj)
{
	if (g->slot < 0) return true;
	zval *zv = OBJ_PROP_NUM(obj, g->slot);
	if (UNEXPECTED(Z_TYPE_P(zv) != IS_ARRAY)) {
		return g->arr == NULL;
	}
	return Z_ARR_P(zv) == g->arr && zend_hash_num_elements(Z_ARR_P(zv)) == g->count;
}

static zend_always_inline bool ck15_req_guard_valid(zend_object *obj, uint64_t prefix_sig)
{
	if (UNEXPECTED(obj != ck15_req_obj || prefix_sig != ck15_req_prefix)) return false;
	if (UNEXPECTED(!ck15_check_arr_guard(&ck15_g_psr4, obj))) return false;
	if (UNEXPECTED(!ck15_check_arr_guard(&ck15_g_fb4, obj))) return false;
	if (UNEXPECTED(!ck15_check_arr_guard(&ck15_g_psr0, obj))) return false;
	if (UNEXPECTED(!ck15_check_arr_guard(&ck15_g_fb0, obj))) return false;
	if (UNEXPECTED(!ck15_check_arr_guard(&ck15_g_cmap, obj))) return false;
	if (ck15_slot_incpath >= 0 && UNEXPECTED(Z_TYPE_P(OBJ_PROP_NUM(obj, ck15_slot_incpath)) != ck15_val_incpath)) return false;
	if (ck15_slot_auth >= 0 && UNEXPECTED(Z_TYPE_P(OBJ_PROP_NUM(obj, ck15_slot_auth)) != ck15_val_auth)) return false;
	if (ck15_slot_apcu >= 0 && UNEXPECTED(Z_TYPE_P(OBJ_PROP_NUM(obj, ck15_slot_apcu)) != IS_NULL)) return false;
	return true;
}

/* Compute configuration signature for Composer\Autoload\ClassLoader.
 * Returns false if loader uses unsupported dynamic/external features (e.g., APCu prefix). */
static bool ck15_compute_sig_and_cache(const zend_fcall_info_cache *fcc, uint64_t prefix_sig, uint64_t *sig_out)
{
	zend_object *obj = fcc->object;
	zend_class_entry *ce = obj->ce;
	uint32_t nprops = ce->default_properties_count;
	uint64_t h = prefix_sig;
	h = ck15_fnv_u64(h, (uintptr_t)fcc->function_handler->op_array.opcodes);

	int s_psr4 = -1, s_fb4 = -1, s_psr0 = -1, s_fb0 = -1, s_cmap = -1;
	int s_incpath = -1, s_auth = -1, s_apcu = -1;

	for (uint32_t i = 0; i < nprops; i++) {
		zend_property_info *pi = ce->properties_info_table[i];
		const char *base = NULL;
		if (pi && pi->name) {
			const char *pn = ZSTR_VAL(pi->name);
			size_t pl = ZSTR_LEN(pi->name);
			base = (pl > 0 && pn[0] == '\0') ? (const char*)memrchr(pn, '\0', pl) + 1 : pn;
			if (strcmp(base, "missingClasses") == 0) {
				/* Runtime miss-memoization cache mutated inside findFile(); safe to ignore */
				continue;
			}
			if (strcmp(base, "apcuPrefix") == 0) {
				s_apcu = (int)i;
				if (Z_TYPE_P(OBJ_PROP_NUM(obj, i)) != IS_NULL) {
					/* External APCu cache enabled: conservatively bypass Auto-Bind */
					ck15_reset_req_cache();
					return false;
				}
				continue;
			}
			if (strcmp(base, "prefixDirsPsr4") == 0) s_psr4 = (int)i;
			else if (strcmp(base, "fallbackDirsPsr4") == 0) s_fb4 = (int)i;
			else if (strcmp(base, "prefixesPsr0") == 0) s_psr0 = (int)i;
			else if (strcmp(base, "fallbackDirsPsr0") == 0) s_fb0 = (int)i;
			else if (strcmp(base, "classMap") == 0) s_cmap = (int)i;
			else if (strcmp(base, "useIncludePath") == 0) s_incpath = (int)i;
			else if (strcmp(base, "classMapAuthoritative") == 0) s_auth = (int)i;
		}
		zval *zv = OBJ_PROP_NUM(obj, i);
		if (Z_TYPE_P(zv) == IS_ARRAY) {
			HashTable *ht = Z_ARRVAL_P(zv);
			h = ck15_fnv_u64(h, (uint64_t)zend_hash_num_elements(ht));
			/* Mix first & last string key/path to distinguish identical-count configs */
			if (ht->nNumUsed > 0 && !HT_IS_PACKED(ht)) {
				Bucket *b0 = ht->arData;
				Bucket *b1 = ht->arData + ht->nNumUsed - 1;
				if (b0->key) h = ck15_fnv_str(h, ZSTR_VAL(b0->key), ZSTR_LEN(b0->key));
				if (b1->key) h = ck15_fnv_str(h, ZSTR_VAL(b1->key), ZSTR_LEN(b1->key));
				if (Z_TYPE(b0->val) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL(b0->val), Z_STRLEN(b0->val));
				if (Z_TYPE(b1->val) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL(b1->val), Z_STRLEN(b1->val));
			} else if (ht->nNumUsed > 0 && HT_IS_PACKED(ht)) {
				zval *z0 = &ht->arPacked[0];
				zval *z1 = &ht->arPacked[ht->nNumUsed - 1];
				if (Z_TYPE_P(z0) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL_P(z0), Z_STRLEN_P(z0));
				if (Z_TYPE_P(z1) == IS_STRING) h = ck15_fnv_str(h, Z_STRVAL_P(z1), Z_STRLEN_P(z1));
			}
		} else if (Z_TYPE_P(zv) == IS_STRING) {
			h = ck15_fnv_str(h, Z_STRVAL_P(zv), Z_STRLEN_P(zv));
		} else if (Z_TYPE_P(zv) == IS_TRUE || Z_TYPE_P(zv) == IS_FALSE) {
			h = ck15_fnv_u64(h, (uint64_t)Z_TYPE_P(zv));
		}
	}

	ck15_req_obj = obj;
	ck15_req_prefix = prefix_sig;
	ck15_req_sig = h;
	ck15_capture_arr_guard(&ck15_g_psr4, obj, s_psr4);
	ck15_capture_arr_guard(&ck15_g_fb4, obj, s_fb4);
	ck15_capture_arr_guard(&ck15_g_psr0, obj, s_psr0);
	ck15_capture_arr_guard(&ck15_g_fb0, obj, s_fb0);
	ck15_capture_arr_guard(&ck15_g_cmap, obj, s_cmap);
	ck15_slot_incpath = s_incpath;
	ck15_slot_auth = s_auth;
	ck15_slot_apcu = s_apcu;
	ck15_val_incpath = (s_incpath >= 0) ? Z_TYPE_P(OBJ_PROP_NUM(obj, s_incpath)) : 0;
	ck15_val_auth = (s_auth >= 0) ? Z_TYPE_P(OBJ_PROP_NUM(obj, s_auth)) : 0;
	ck15_req_sub = zend_hash_index_find_ptr(&ck15_sig_caches, (zend_ulong)h);
	if (sig_out) *sig_out = h;
	return true;
}

static zend_always_inline HashTable *ck15_get_subtable_fast(const zend_fcall_info_cache *fcc, uint64_t prefix_sig)
{
	if (EXPECTED(ck15_req_guard_valid(fcc->object, prefix_sig))) {
		return ck15_req_sub;
	}
	if (!ck15_is_eligible_loader(fcc)) {
		return NULL;
	}
	if (!ck15_compute_sig_and_cache(fcc, prefix_sig, NULL)) {
		return NULL;
	}
	return ck15_req_sub;
}

/* Sound compile-time purity proof for a cached SHM script:
 * ZERO top-level side effects, ZERO functions, >= 1 class, only DECLARE_CLASS* / NOP / RETURN (const). */
static bool ck15_is_pure_class_script(
	const zend_persistent_script *ps,
	bool *trivially_linked_out,
	const zend_op **single_decl_op_out)
{
	if (!ps || ps->corrupted || ps->is_phar || ps->num_warnings != 0 || ps->compiler_halt_offset != 0) {
		return false;
	}
	if (!zend_accel_in_shm((void*)ps)) {
		return false;
	}
	if (zend_hash_num_elements(&ps->script.function_table) != 0) {
		return false;
	}
	if (zend_hash_num_elements(&ps->script.class_table) == 0) {
		return false;
	}
	const zend_op_array *oa = &ps->script.main_op_array;
	if (oa->num_dynamic_func_defs != 0 || oa->static_variables != NULL || oa->last_try_catch != 0) {
		return false;
	}
	uint32_t decl_count = 0;
	const zend_op *last_decl = NULL;
	for (uint32_t i = 0; i < oa->last; i++) {
		const zend_op *op = &oa->opcodes[i];
		switch (op->opcode) {
			case ZEND_NOP:
			case ZEND_EXT_NOP:
			case ZEND_EXT_STMT:
				break;
			case ZEND_DECLARE_CLASS:
			case ZEND_DECLARE_CLASS_DELAYED:
				decl_count++;
				last_decl = op;
				break;
			case ZEND_RETURN:
				if (op->op1_type == IS_CONST) {
					zval *rv = RT_CONSTANT(op, op->op1);
					if (Z_TYPE_P(rv) != IS_LONG && Z_TYPE_P(rv) != IS_NULL && Z_TYPE_P(rv) != IS_TRUE) {
						return false;
					}
				} else if (op->op1_type != IS_UNUSED) {
					return false;
				}
				break;
			default:
				return false;
		}
	}
	*trivially_linked_out = (decl_count == 0 && ps->num_early_bindings == 0);
	*single_decl_op_out = (decl_count == 1) ? last_decl : NULL;
	return true;
}

static zend_always_inline void ck15_fast_copy_classes(HashTable *target, const HashTable *source)
{
	const Bucket *p, *end;
	bool notify = zend_observer_class_linked_observed;
	zend_hash_extend(target, target->nNumUsed + source->nNumUsed, 0);
	p = source->arData;
	end = p + source->nNumUsed;
	for (; p != end; p++) {
		if (UNEXPECTED(zend_hash_find_known_hash(target, p->key) != NULL)) {
			continue;
		}
		zend_class_entry *ce = Z_PTR(p->val);
		_zend_hash_append_ptr_ex(target, p->key, ce, 1);
		if ((ce->ce_flags & ZEND_ACC_LINKED) && ZSTR_VAL(p->key)[0]) {
			if (ZSTR_HAS_CE_CACHE(ce->name)) {
				ZSTR_SET_CE_CACHE_EX(ce->name, ce, 0);
			}
			if (UNEXPECTED(notify)) {
				_zend_observer_class_linked_notify(ce, p->key);
			}
		}
	}
	target->nInternalPointer = 0;
}

/* Direct C execution of pure DECLARE_CLASS / DECLARE_CLASS_DELAYED opcodes directly from SHM:
 * ZERO emalloc(zend_op_array), ZERO memcpy(main_op_array), ZERO zend_execute(), ZERO destroy_op_array/efree! */
static zend_always_inline zend_class_entry *ck15_direct_bind_op(const zend_op *op)
{
	zval *lcname = RT_CONSTANT(op, op->op1);
	if (EXPECTED(op->opcode == ZEND_DECLARE_CLASS_DELAYED)) {
		zval *zv = zend_hash_find_known_hash(EG(class_table), Z_STR_P(lcname + 1));
		if (EXPECTED(zv != NULL)) {
			return zend_bind_class_in_slot(zv, lcname, Z_STR_P(RT_CONSTANT(op, op->op2)));
		}
		return NULL;
	} else {
		zend_string *lc_parent = (op->op2_type == IS_CONST) ? Z_STR_P(RT_CONSTANT(op, op->op2)) : NULL;
		if (do_bind_class(lcname, lc_parent) == SUCCESS) {
			return zend_hash_find_known_hash(EG(class_table), Z_STR_P(lcname))
				? Z_CE_P(zend_hash_find_known_hash(EG(class_table), Z_STR_P(lcname)))
				: NULL;
		}
		return NULL;
	}
}

static zend_class_entry *ck15_autoload_fast(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig)
{
	if (ck15_mode <= 0 || !ck15_cache_inited) return NULL;
	if (UNEXPECTED(!ZCG(accelerator_enabled) || file_cache_only
		|| ZCSG(restart_in_progress) || ZCSG(restart_pending)
		|| ZEND_OBSERVER_ENABLED)) {
		return NULL;
	}
	ck15_check_epoch_and_clean();

	HashTable *sub = ck15_get_subtable_fast(fcc, prefix_sig);
	if (!sub) {
		ck15_stat_misses++;
		return NULL;
	}

	ck15_autobind_entry *ent = zend_hash_find_ptr(sub, lc_name);
	if (!ent || UNEXPECTED(ent->shm_epoch != ck15_cache_epoch || ent->restart_time != ck15_cache_restart_time)) {
		ck15_stat_misses++;
		return NULL;
	}

	/* Lookup-only control arm: performs exact O(1) guard/hash check, falls through to stock PHP */
	if (UNEXPECTED(ck15_mode == 2)) {
		ck15_stat_misses++;
		return NULL;
	}

	zend_persistent_script *ps = ent->ps;
	/* O(1) invalidation check: zend_accel_discard_script() sets ps->corrupted = true in SHM */
	if (UNEXPECTED(ps->corrupted)) {
		zend_hash_del(sub, lc_name);
		ck15_stat_invalidations++;
		return NULL;
	}

	/* Honor opcache.validate_timestamps and revalidate_freq identically to persistent_compile_file */
	if (UNEXPECTED(ZCG(accel_directives).validate_timestamps)) {
		if (ps->timestamp != 0 && (!ZCG(accel_directives).revalidate_freq || ps->dynamic_members.revalidate < ZCG(request_time))) {
			zend_file_handle fh;
			zend_stream_init_filename_ex(&fh, ps->script.filename);
			fh.opened_path = ps->script.filename;
			zend_result vr = validate_timestamp_and_record_ex(ps, &fh);
			zend_destroy_file_handle(&fh);
			if (vr == FAILURE) {
				zend_hash_del(sub, lc_name);
				ck15_stat_invalidations++;
				return NULL;
			}
		}
	}

	/* Honor opcache.validate_permission if enabled */
	if (UNEXPECTED(ZCG(accel_directives).validate_permission)) {
		if (check_persistent_script_access(ps)) {
			zend_hash_del(sub, lc_name);
			ck15_stat_invalidations++;
			return NULL;
		}
	}

	/* Single-lookup EG(included_files) check + insert (returns NULL if file was already included manually) */
	if (UNEXPECTED(zend_hash_add_empty_element(&EG(included_files), ps->script.filename) == NULL)) {
		ck15_stat_misses++;
		return NULL;
	}

	if (UNEXPECTED(ps->ping_auto_globals_mask & ~ZCG(auto_globals_mask))) {
		zend_accel_set_auto_globals(ps->ping_auto_globals_mask & ~ZCG(auto_globals_mask));
	}

	if (UNEXPECTED(ZCSG(map_ptr_last) > CG(map_ptr_last))) {
		zend_map_ptr_extend(ZCSG(map_ptr_last));
	}

	ck15_stat_hits++;
	if (ent->single_triv_ce) {
		/* Fast-path #1: Single parentless/early-bound class — 1 direct append, zero VM frame */
		ck15_stat_triv++;
		zend_class_entry *ce = ent->single_triv_ce;
		if (EXPECTED(zend_hash_add_ptr(EG(class_table), ent->single_triv_key, ce) != NULL)) {
			if (ZSTR_HAS_CE_CACHE(ce->name)) {
				ZSTR_SET_CE_CACHE_EX(ce->name, ce, 0);
			}
			if (UNEXPECTED(zend_observer_class_linked_observed)) {
				_zend_observer_class_linked_notify(ce, ent->single_triv_key);
			}
			if (EXPECTED(zend_string_equals(ent->single_triv_key, lc_name))) {
				return ce;
			}
		}
	} else if (ent->trivially_linked) {
		/* Fast-path #2: Multiple trivially-linked classes in one pure file */
		ck15_stat_triv++;
		ck15_fast_copy_classes(EG(class_table), &ps->script.class_table);
	} else if (ent->single_decl_op) {
		/* Fast-path #3 (NEW in v3): Single inherited/interface/trait class — direct C zend_bind_class_in_slot!
		 * Zero op_array allocation, zero zend_execute() VM frame, zero destroy_op_array/efree! */
		ck15_stat_direct_link++;
		ck15_fast_copy_classes(EG(class_table), &ps->script.class_table);
		zend_class_entry *bound = ck15_direct_bind_op(ent->single_decl_op);
		if (UNEXPECTED(EG(exception))) {
			return NULL;
		}
		if (EXPECTED(bound && (bound->ce_flags & ZEND_ACC_LINKED))) {
			zval *lc_decl = RT_CONSTANT(ent->single_decl_op, ent->single_decl_op->op1);
			if (EXPECTED(zend_string_equals(Z_STR_P(lc_decl), lc_name))) {
				return bound;
			}
		}
	} else {
		/* Fast-path #4 (NEW in v3): Multiple DECLARE_CLASS* ops in one pure file — direct C walk */
		ck15_stat_direct_link++;
		ck15_fast_copy_classes(EG(class_table), &ps->script.class_table);
		const zend_op_array *oa = &ps->script.main_op_array;
		for (uint32_t i = 0; i < oa->last; i++) {
			const zend_op *op = &oa->opcodes[i];
			if (op->opcode == ZEND_DECLARE_CLASS_DELAYED || op->opcode == ZEND_DECLARE_CLASS) {
				ck15_direct_bind_op(op);
				if (UNEXPECTED(EG(exception))) {
					return NULL;
				}
			}
		}
	}

	zend_class_entry *ce = zend_hash_find_ptr(EG(class_table), lc_name);
	if (UNEXPECTED(!ce || !(ce->ce_flags & ZEND_ACC_LINKED))) {
		return NULL;
	}
	return ce;
}

static void ck15_autoload_before(void)
{
	if (ck15_mode <= 0) return;
	if (ck15_depth < CK15_MAX_AUTOLOAD_DEPTH) {
		ck15_frames[ck15_depth].ps = NULL;
		ck15_frames[ck15_depth].count = 0;
	}
	ck15_depth++;
}

static void ck15_autoload_after(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig,
	zend_class_entry *ce)
{
	if (ck15_mode <= 0) return;
	if (ck15_depth > 0) ck15_depth--;
	if (!ce || !ck15_cache_inited || ck15_depth >= CK15_MAX_AUTOLOAD_DEPTH) return;
	if (!ZCG(accelerator_enabled) || file_cache_only
		|| ZCSG(restart_in_progress) || ZCSG(restart_pending)
		|| ZEND_OBSERVER_ENABLED) return;
	if (!ck15_is_eligible_loader(fcc)) return;

	ck15_load_frame *fr = &ck15_frames[ck15_depth];
	if (fr->count != 1 || !fr->ps) return;
	if (ce->type != ZEND_USER_CLASS || !ce->info.user.filename || !zend_string_equals(ce->info.user.filename, fr->ps->script.filename)) return;

	bool triv = false;
	const zend_op *single_decl = NULL;
	if (!ck15_is_pure_class_script(fr->ps, &triv, &single_decl)) return;

	ck15_check_epoch_and_clean();

	uint64_t sig = 0;
	if (ck15_req_guard_valid(fcc->object, prefix_sig)) {
		sig = ck15_req_sig;
	} else {
		if (!ck15_compute_sig_and_cache(fcc, prefix_sig, &sig)) {
			return;
		}
	}

	HashTable *sub = ck15_req_sub;
	if (!sub) {
		if (zend_hash_num_elements(&ck15_sig_caches) >= CK15_MAX_SIGS) {
			return;
		}
		sub = pemalloc(sizeof(HashTable), 1);
		zend_hash_init(sub, 128, NULL, ck15_entry_dtor, 1);
		zend_hash_index_update_ptr(&ck15_sig_caches, (zend_ulong)sig, sub);
		ck15_req_sub = sub;
	}
	if (ck15_mode == 2 && zend_hash_exists(sub, lc_name)) {
		return;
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
/* ==================== End CK15 ==================== */
'''

# Forward-declare ck15_frames/ck15_depth and wrapper above all zend_accel_load_script calls
new_acc = replace_once(
    orig_acc,
    'zend_result validate_timestamp_and_record(',
    '''#define CK15_MAX_AUTOLOAD_DEPTH 32
typedef struct _ck15_load_frame {
	zend_persistent_script *ps;
	uint32_t count;
} ck15_load_frame;
static ck15_load_frame ck15_frames[CK15_MAX_AUTOLOAD_DEPTH];
static int ck15_depth = 0;

static zend_always_inline zend_op_array *ck15_record_load(zend_persistent_script *ps, bool from_shm)
{
	if (ck15_depth > 0 && ck15_depth <= CK15_MAX_AUTOLOAD_DEPTH && from_shm && ps) {
		ck15_load_frame *fr = &ck15_frames[ck15_depth - 1];
		fr->count++;
		fr->ps = ps;
	}
	return zend_accel_load_script(ps, from_shm);
}

zend_result validate_timestamp_and_record('''
)

new_acc = replace_once(
    new_acc,
    '\t\treturn zend_accel_load_script(persistent_script, 1);\n\t}\n\n\tzend_begin_record_errors();',
    '\t\treturn ck15_record_load(persistent_script, 1);\n\t}\n\n\tzend_begin_record_errors();'
)

new_acc = replace_once(
    new_acc,
    '\t\treturn zend_accel_load_script(persistent_script, from_memory);\n\t}\n\n\tzend_emit_recorded_errors();',
    '\t\treturn ck15_record_load(persistent_script, from_memory);\n\t}\n\n\tzend_emit_recorded_errors();'
)

new_acc = replace_once(
    new_acc,
    '\treturn zend_accel_load_script(persistent_script, from_shared_memory);\n}',
    '''\treturn ck15_record_load(persistent_script, from_shared_memory);
}
''' + autobind_code
)

new_acc = replace_once(
    new_acc,
    '\taccel_startup_ok = true;',
    '''\taccel_startup_ok = true;
\tck15_init_mode();
\tif (ck15_mode > 0) {
\t\tzend_autoload_fast_hook = ck15_autoload_fast;
\t\tzend_autoload_before_hook = ck15_autoload_before;
\t\tzend_autoload_after_hook = ck15_autoload_after;
\t}'''
)

new_acc = replace_once(
    new_acc,
    '\tzend_jit_deactivate();',
    '\tck15_dump_stats();\n\tzend_jit_deactivate();'
)

new_acc = replace_once(
    new_acc,
    '\tzend_accel_blacklist_shutdown(&accel_blacklist);',
    '''\tck15_shutdown();
\tzend_accel_blacklist_shutdown(&accel_blacklist);'''
)

# Reset depth, request-local loader cache, and check SHM epoch safely on RINIT
new_acc = replace_once(
    new_acc,
    '\tZCG(auto_globals_mask) = 0;\n\tZCG(request_time) = (time_t)sapi_get_request_time();',
    '''\tck15_depth = 0;
\tck15_reset_req_cache();
\tif (ck15_mode > 0 && ck15_cache_inited && ZCG(accelerator_enabled) && !file_cache_only) {
\t\tck15_check_epoch_and_clean();
\t}
\tZCG(auto_globals_mask) = 0;
\tZCG(request_time) = (time_t)sapi_get_request_time();'''
)

# Save exact unified diff
patch = []
for rel, old_s, new_s in [
    ('Zend/zend_autoload.h', orig_h, new_h),
    ('Zend/zend_autoload.c', orig_c, new_c),
    ('ext/opcache/ZendAccelerator.c', orig_acc, new_acc),
]:
    patch.extend(difflib.unified_diff(old_s.splitlines(True), new_s.splitlines(True), fromfile='a/' + rel, tofile='b/' + rel))
patch_path = CK15 / 'patches/ck15_autobind_v3.patch'
patch_path.write_text(''.join(patch))

(BUILD / 'Zend/zend_autoload.h').write_text(new_h)
(BUILD / 'Zend/zend_autoload.c').write_text(new_c)
(BUILD / 'ext/opcache/ZendAccelerator.c').write_text(new_acc)


def build_variant(core_dir, fpm_obj_dir, out_dir, fpm_name, cli_name, flags, link_extra):
    mk = (core_dir / 'Makefile').read_text()
    def var(k):
        return re.search('^' + k + r' = (.*)$', mk, re.M)[1].split()

    out_dir.mkdir(parents=True, exist_ok=True)
    inc = var('INCLUDES')
    c_base = [*flags, '-I' + str(BUILD), '-I' + str(BUILD / 'Zend'), *inc]

    subprocess.run([*c_base, '-c', str(BUILD / 'Zend/zend_autoload.c'), '-o', str(out_dir / 'zend_autoload.o')], check=True)
    subprocess.run([
        *c_base, '-DIR_TARGET_X64', '-DIR_PHP',
        '-I' + str(core_dir / 'ext/opcache'), '-I' + str(SRC / 'ext/opcache'),
        '-c', str(BUILD / 'ext/opcache/ZendAccelerator.c'), '-o', str(out_dir / 'ZendAccelerator.o'),
    ], check=True)

    repl = {
        'Zend/zend_autoload.lo': out_dir / 'zend_autoload.o',
        'ext/opcache/ZendAccelerator.lo': out_dir / 'ZendAccelerator.o',
    }
    objs = [repl.get(x, core_dir / x.replace('.lo', '.o')) for x in var('PHP_GLOBAL_OBJS') + var('PHP_BINARY_OBJS')]
    extra_libs = var('EXTRA_LIBS')

    fpm_bin = CK15 / 'build' / fpm_name
    subprocess.run(
        ['clang', *link_extra, '-Wl,--export-dynamic', *[str(o) for o in objs],
         *[str(o) for o in sorted(fpm_obj_dir.glob('*.o'))], *extra_libs, '-o', str(fpm_bin)],
        check=True,
    )
    cli_objs = [core_dir / x.replace('.lo', '.o') for x in var('PHP_CLI_OBJS')]
    cli_bin = CK15 / 'build' / cli_name
    subprocess.run(
        ['clang', *link_extra, '-Wl,--export-dynamic', *[str(o) for o in objs],
         *[str(o) for o in cli_objs], *extra_libs, '-o', str(cli_bin)],
        check=True,
    )
    print(f'Built {fpm_bin} and {cli_bin}')


# 1. Release build (identical flags to stock baseline)
build_variant(
    CORE, FPM_OBJ_DIR, CK15 / 'build/rel',
    'php-fpm-autobind-v3', 'php-cli-autobind-v3',
    ['clang', '-O2', '-g', '-fno-omit-frame-pointer', '-ffp-contract=off',
     '-fvisibility=hidden', '-DNDEBUG', '-DZEND_SIGNALS', '-D_GNU_SOURCE',
     '-DZEND_ENABLE_STATIC_TSRMLS_CACHE=1'],
    [],
)

# 2. ASan + UBSan + ZEND_DEBUG build (-no-pie for WSL2 ASLR stability)
san_core = ROOT / 'builds/sanitize'
san_fpm = ROOT / 'ck10/build/san-fpm'
if (san_core / 'Makefile').exists() and san_fpm.exists():
    build_variant(
        san_core, san_fpm, CK15 / 'build/san',
        'php-fpm-san-v3', 'php-cli-san-v3',
        ['clang', '-O1', '-g', '-fno-omit-frame-pointer', '-no-pie',
         '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
         '-fvisibility=hidden', '-DZEND_SIGNALS', '-D_GNU_SOURCE',
         '-DZEND_ENABLE_STATIC_TSRMLS_CACHE=1'],
        ['-no-pie', '-fsanitize=address,undefined'],
    )

print(f'Saved exact patch ({len(patch)} lines): {patch_path}')
