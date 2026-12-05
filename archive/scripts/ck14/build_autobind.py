"""Build ck14/build/php-fpm-autobind and php-cli-autobind from pinned php-src (untouched)."""
import difflib
import re
import subprocess
from pathlib import Path

CK14 = Path(__file__).resolve().parents[1]
ROOT = CK14.parent
SRC = ROOT / 'php-src'
BUILD = CK14 / 'build/src'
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

/* CK14 OPcache transparent pure-class autoload fast-path hooks */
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

static zend_always_inline uint64_t ck14_mix_u64(uint64_t h, uint64_t v)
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
\t\tprefix_sig = ck14_mix_u64(prefix_sig, (uintptr_t)func_info->function_handler);
\t\tprefix_sig = ck14_mix_u64(prefix_sig, (uintptr_t)func_info->called_scope);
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
/* ==================== CK14 Transparent Pure-Class Autoload Fast-Path ==================== */
#include "Zend/zend_autoload.h"
#include "Zend/zend_observer.h"

typedef struct _ck14_autobind_entry {
	zend_persistent_script *ps;
	uint64_t sig;
	time_t restart_time;
	bool trivially_linked;
} ck14_autobind_entry;

static int ck14_mode = -1; /* 0=off, 1=active, 2=lookup-only */
/* 2-level persistent cache: sig (zend_ulong) -> HashTable*(lc_name -> ck14_autobind_entry*) */
static HashTable ck14_sig_caches;
static bool ck14_cache_inited = false;
static time_t ck14_cache_restart_time = 0;
static uint64_t ck14_stat_hits = 0;
static uint64_t ck14_stat_misses = 0;
static uint64_t ck14_stat_learns = 0;
static uint64_t ck14_stat_invalidations = 0;
static uint64_t ck14_stat_triv = 0;
static uint64_t ck14_stat_linked = 0;

static void ck14_entry_dtor(zval *zv)
{
	pefree(Z_PTR_P(zv), 1);
}

static void ck14_subtable_dtor(zval *zv)
{
	HashTable *ht = Z_PTR_P(zv);
	zend_hash_destroy(ht);
	pefree(ht, 1);
}

static void ck14_init_mode(void)
{
	if (ck14_mode >= 0) return;
	const char *env = getenv("CK14_AUTOBIND");
	if (env && strcmp(env, "lookup") == 0) {
		ck14_mode = 2;
	} else if (env && atoi(env) > 0) {
		ck14_mode = 1;
	} else {
		ck14_mode = 0;
	}
	if (ck14_mode > 0 && !ck14_cache_inited) {
		zend_hash_init(&ck14_sig_caches, 16, NULL, ck14_subtable_dtor, 1);
		ck14_cache_inited = true;
		ck14_cache_restart_time = ZCSG(last_restart_time);
	}
}

static void ck14_dump_stats(void)
{
	const char *sf = getenv("CK14_AUTOBIND_STAT");
	if (sf && *sf && ck14_mode > 0) {
		uint32_t total_entries = 0;
		if (ck14_cache_inited) {
			HashTable *sub;
			ZEND_HASH_FOREACH_PTR(&ck14_sig_caches, sub) {
				total_entries += zend_hash_num_elements(sub);
			} ZEND_HASH_FOREACH_END();
		}
		FILE *f = fopen(sf, "w");
		if (f) {
			fprintf(f, "hits=%lu misses=%lu learns=%lu inv=%lu triv=%lu linked=%lu sigs=%u entries=%u\n",
				(unsigned long)ck14_stat_hits, (unsigned long)ck14_stat_misses,
				(unsigned long)ck14_stat_learns, (unsigned long)ck14_stat_invalidations,
				(unsigned long)ck14_stat_triv, (unsigned long)ck14_stat_linked,
				ck14_cache_inited ? zend_hash_num_elements(&ck14_sig_caches) : 0,
				total_entries);
			fclose(f);
		}
	}
}

static void ck14_shutdown(void)
{
	ck14_dump_stats();
	if (ck14_cache_inited) {
		zend_hash_destroy(&ck14_sig_caches);
		ck14_cache_inited = false;
	}
	zend_autoload_fast_hook = NULL;
	zend_autoload_before_hook = NULL;
	zend_autoload_after_hook = NULL;
}

static zend_always_inline uint64_t ck14_fnv_u64(uint64_t h, uint64_t v)
{
	h ^= v;
	h *= UINT64_C(1099511628211);
	return h;
}

static zend_always_inline uint64_t ck14_fnv_str(uint64_t h, const char *s, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		h ^= (unsigned char)s[i];
		h *= UINT64_C(1099511628211);
	}
	return h;
}

/* Conservative eligibility: Composer\Autoload\ClassLoader::loadClass only.
 * Any custom/side-effectful autoloader runs 100% untouched. */
static zend_always_inline bool ck14_is_eligible_loader(const zend_fcall_info_cache *fcc)
{
	if (!fcc || !fcc->function_handler || !fcc->object) return false;
	const zend_function *fn = fcc->function_handler;
	if (fn->type != ZEND_USER_FUNCTION || !fn->common.scope || !fn->common.function_name) return false;
	return zend_string_equals_literal(fn->common.scope->name, "Composer\\Autoload\\ClassLoader")
		&& zend_string_equals_literal(fn->common.function_name, "loadClass");
}

/* Per-request O(1) fast cache for active loader signature & subtable (reset on RINIT) */
static zend_object *ck14_req_obj = NULL;
static uint64_t ck14_req_prefix = 0;
static uint64_t ck14_req_sig = 0;
static HashTable *ck14_req_sub = NULL;
static int ck14_req_slot_psr4 = -1;
static int ck14_req_slot_fb4 = -1;
static int ck14_req_slot_psr0 = -1;
static uint32_t ck14_req_n_psr4 = 0;
static uint32_t ck14_req_n_fb4 = 0;
static uint32_t ck14_req_n_psr0 = 0;

static zend_always_inline uint32_t ck14_prop_arr_count(zend_object *obj, int slot)
{
	if (slot < 0) return 0;
	zval *zv = OBJ_PROP_NUM(obj, slot);
	return (Z_TYPE_P(zv) == IS_ARRAY) ? zend_hash_num_elements(Z_ARRVAL_P(zv)) : 0;
}

static uint64_t ck14_compute_sig_and_cache(const zend_fcall_info_cache *fcc, uint64_t prefix_sig)
{
	uint64_t h = prefix_sig;
	h = ck14_fnv_u64(h, (uintptr_t)fcc->function_handler->op_array.opcodes);
	zend_object *obj = fcc->object;
	zend_class_entry *ce = obj->ce;
	uint32_t nprops = ce->default_properties_count;
	int s_psr4 = -1, s_fb4 = -1, s_psr0 = -1;
	for (uint32_t i = 0; i < nprops; i++) {
		zend_property_info *pi = ce->properties_info_table[i];
		const char *base = NULL;
		if (pi && pi->name) {
			const char *pn = ZSTR_VAL(pi->name);
			size_t pl = ZSTR_LEN(pi->name);
			base = (pl > 0 && pn[0] == '\0') ? (const char*)memrchr(pn, '\0', pl) + 1 : pn;
			if (strcmp(base, "missingClasses") == 0 || strcmp(base, "classMap") == 0) {
				continue;
			}
			if (strcmp(base, "prefixDirsPsr4") == 0) s_psr4 = (int)i;
			else if (strcmp(base, "fallbackDirsPsr4") == 0) s_fb4 = (int)i;
			else if (strcmp(base, "prefixesPsr0") == 0) s_psr0 = (int)i;
		}
		zval *zv = OBJ_PROP_NUM(obj, i);
		if (Z_TYPE_P(zv) == IS_ARRAY) {
			h = ck14_fnv_u64(h, (uint64_t)zend_hash_num_elements(Z_ARRVAL_P(zv)));
		} else if (Z_TYPE_P(zv) == IS_STRING) {
			h = ck14_fnv_str(h, Z_STRVAL_P(zv), Z_STRLEN_P(zv));
		} else if (Z_TYPE_P(zv) == IS_TRUE || Z_TYPE_P(zv) == IS_FALSE) {
			h = ck14_fnv_u64(h, (uint64_t)Z_TYPE_P(zv));
		}
	}
	ck14_req_obj = obj;
	ck14_req_prefix = prefix_sig;
	ck14_req_sig = h;
	ck14_req_slot_psr4 = s_psr4;
	ck14_req_slot_fb4 = s_fb4;
	ck14_req_slot_psr0 = s_psr0;
	ck14_req_n_psr4 = ck14_prop_arr_count(obj, s_psr4);
	ck14_req_n_fb4 = ck14_prop_arr_count(obj, s_fb4);
	ck14_req_n_psr0 = ck14_prop_arr_count(obj, s_psr0);
	ck14_req_sub = zend_hash_index_find_ptr(&ck14_sig_caches, (zend_ulong)h);
	return h;
}

static zend_always_inline HashTable *ck14_get_subtable_fast(const zend_fcall_info_cache *fcc, uint64_t prefix_sig)
{
	if (EXPECTED(fcc->object == ck14_req_obj && prefix_sig == ck14_req_prefix
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_psr4) == ck14_req_n_psr4
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_fb4) == ck14_req_n_fb4
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_psr0) == ck14_req_n_psr0)) {
		return ck14_req_sub;
	}
	if (!ck14_is_eligible_loader(fcc)) {
		return NULL;
	}
	ck14_compute_sig_and_cache(fcc, prefix_sig);
	return ck14_req_sub;
}

/* Sound compile-time purity proof for a cached SHM script:
 * ZERO top-level side effects, ZERO functions, >= 1 class, only DECLARE_CLASS* / NOP / RETURN 1. */
static bool ck14_is_pure_class_script(const zend_persistent_script *ps, bool *trivially_linked_out)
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
	bool has_declare = false;
	for (uint32_t i = 0; i < oa->last; i++) {
		const zend_op *op = &oa->opcodes[i];
		switch (op->opcode) {
			case ZEND_NOP:
			case ZEND_EXT_NOP:
			case ZEND_EXT_STMT:
				break;
			case ZEND_DECLARE_CLASS:
			case ZEND_DECLARE_CLASS_DELAYED:
				has_declare = true;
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
	*trivially_linked_out = (!has_declare && ps->num_early_bindings == 0);
	return true;
}

static void ck14_fast_copy_classes(HashTable *target, const HashTable *source)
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

static zend_class_entry *ck14_autoload_fast(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig)
{
	if (ck14_mode <= 0 || !ck14_cache_inited) return NULL;
	if (UNEXPECTED(!ZCG(accelerator_enabled) || file_cache_only || ZCSG(restart_in_progress))) {
		return NULL;
	}
	if (UNEXPECTED(ZCSG(last_restart_time) != ck14_cache_restart_time)) {
		zend_hash_clean(&ck14_sig_caches);
		ck14_cache_restart_time = ZCSG(last_restart_time);
		ck14_req_obj = NULL;
		ck14_req_sub = NULL;
		ck14_stat_invalidations++;
		return NULL;
	}

	HashTable *sub = ck14_get_subtable_fast(fcc, prefix_sig);
	if (!sub) {
		ck14_stat_misses++;
		return NULL;
	}

	ck14_autobind_entry *ent = zend_hash_find_ptr(sub, lc_name);
	if (!ent || UNEXPECTED(ent->restart_time != ZCSG(last_restart_time))) {
		ck14_stat_misses++;
		return NULL;
	}

	/* Lookup-only control arm: performs exact O(1) hash/sig check, falls through to stock PHP autoloader */
	if (UNEXPECTED(ck14_mode == 2)) {
		ck14_stat_misses++;
		return NULL;
	}

	zend_persistent_script *ps = ent->ps;
	/* O(1) invalidation check: zend_accel_discard_script() sets ps->corrupted = true in SHM */
	if (UNEXPECTED(ps->corrupted)) {
		zend_hash_del(sub, lc_name);
		ck14_stat_invalidations++;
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
				ck14_stat_invalidations++;
				return NULL;
			}
		}
	}

	/* Honor opcache.validate_permission if enabled */
	if (UNEXPECTED(ZCG(accel_directives).validate_permission)) {
		if (check_persistent_script_access(ps)) {
			zend_hash_del(sub, lc_name);
			ck14_stat_invalidations++;
			return NULL;
		}
	}

	/* If file was already included manually in this request, fall back to normal autoloader */
	if (UNEXPECTED(zend_hash_exists(&EG(included_files), ps->script.filename))) {
		ck14_stat_misses++;
		return NULL;
	}

	/* Register filename in EG(included_files) for 100% get_included_files()/require_once parity */
	zend_hash_add_empty_element(&EG(included_files), ps->script.filename);

	if (UNEXPECTED(ps->ping_auto_globals_mask & ~ZCG(auto_globals_mask))) {
		zend_accel_set_auto_globals(ps->ping_auto_globals_mask & ~ZCG(auto_globals_mask));
	}

	ck14_stat_hits++;
	if (ent->trivially_linked) {
		/* Parentless / early-bound class(es): zero op_array alloc, zero VM execute! */
		ck14_stat_triv++;
		if (ZCSG(map_ptr_last) > CG(map_ptr_last)) {
			zend_map_ptr_extend(ZCSG(map_ptr_last));
		}
		ck14_fast_copy_classes(EG(class_table), &ps->script.class_table);
	} else {
		/* Class with extends/implements/traits: load from SHM and run tiny 2-op DECLARE_CLASS + RETURN */
		ck14_stat_linked++;
		zend_op_array *oa = zend_accel_load_script(ps, true);
		uint32_t orig_jit_trace_num = EG(jit_trace_num);
		zval result;
		ZVAL_UNDEF(&result);
		zend_execute(oa, &result);
		EG(jit_trace_num) = orig_jit_trace_num;
		zend_destroy_static_vars(oa);
		destroy_op_array(oa);
		efree(oa);
		zval_ptr_dtor(&result);
		if (UNEXPECTED(EG(exception))) {
			return NULL;
		}
	}

	zend_class_entry *ce = zend_hash_find_ptr(EG(class_table), lc_name);
	if (UNEXPECTED(!ce || !(ce->ce_flags & ZEND_ACC_LINKED))) {
		return NULL;
	}
	return ce;
}

static void ck14_autoload_before(void)
{
	if (ck14_mode <= 0) return;
	if (ck14_depth < CK14_MAX_AUTOLOAD_DEPTH) {
		ck14_frames[ck14_depth].ps = NULL;
		ck14_frames[ck14_depth].count = 0;
	}
	ck14_depth++;
}

static void ck14_autoload_after(
	zend_string *class_name, zend_string *lc_name,
	const zend_fcall_info_cache *fcc, uint64_t prefix_sig,
	zend_class_entry *ce)
{
	if (ck14_mode <= 0) return;
	if (ck14_depth > 0) ck14_depth--;
	if (!ce || !ck14_cache_inited || ck14_depth >= CK14_MAX_AUTOLOAD_DEPTH) return;
	if (!ZCG(accelerator_enabled) || file_cache_only || ZCSG(restart_in_progress)) return;
	if (!ck14_is_eligible_loader(fcc)) return;

	ck14_load_frame *fr = &ck14_frames[ck14_depth];
	if (fr->count != 1 || !fr->ps) return;
	if (ce->type != ZEND_USER_CLASS || !ce->info.user.filename || !zend_string_equals(ce->info.user.filename, fr->ps->script.filename)) return;

	bool triv = false;
	if (!ck14_is_pure_class_script(fr->ps, &triv)) return;

	if (ZCSG(last_restart_time) != ck14_cache_restart_time) {
		zend_hash_clean(&ck14_sig_caches);
		ck14_cache_restart_time = ZCSG(last_restart_time);
		ck14_req_obj = NULL;
		ck14_req_sub = NULL;
	}

	uint64_t sig = (fcc->object == ck14_req_obj && prefix_sig == ck14_req_prefix
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_psr4) == ck14_req_n_psr4
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_fb4) == ck14_req_n_fb4
		&& ck14_prop_arr_count(fcc->object, ck14_req_slot_psr0) == ck14_req_n_psr0)
		? ck14_req_sig
		: ck14_compute_sig_and_cache(fcc, prefix_sig);
	HashTable *sub = ck14_req_sub;
	if (!sub) {
		sub = pemalloc(sizeof(HashTable), 1);
		zend_hash_init(sub, 128, NULL, ck14_entry_dtor, 1);
		zend_hash_index_update_ptr(&ck14_sig_caches, (zend_ulong)sig, sub);
		ck14_req_sub = sub;
	}
	/* In lookup-only mode (ck14_mode==2), skip re-inserting if entry already exists so lookup arm doesn't pay learn overhead every request! */
	if (ck14_mode == 2 && zend_hash_exists(sub, lc_name)) {
		return;
	}

	ck14_autobind_entry *ent = pemalloc(sizeof(ck14_autobind_entry), 1);
	ent->ps = fr->ps;
	ent->sig = sig;
	ent->restart_time = ZCSG(last_restart_time);
	ent->trivially_linked = triv;

	zend_string *pkey = zend_string_init(ZSTR_VAL(lc_name), ZSTR_LEN(lc_name), 1);
	zend_hash_update_ptr(sub, pkey, ent);
	zend_string_release_ex(pkey, 1);
	ck14_stat_learns++;
}
/* ==================== End CK14 ==================== */
'''

# Forward-declare ck14_frames/ck14_depth and wrapper above all zend_accel_load_script calls
new_acc = replace_once(
    orig_acc,
    'zend_result validate_timestamp_and_record(',
    '''#define CK14_MAX_AUTOLOAD_DEPTH 32
typedef struct _ck14_load_frame {
	zend_persistent_script *ps;
	uint32_t count;
} ck14_load_frame;
static ck14_load_frame ck14_frames[CK14_MAX_AUTOLOAD_DEPTH];
static int ck14_depth = 0;

static zend_always_inline zend_op_array *ck14_record_load(zend_persistent_script *ps, bool from_shm)
{
	if (ck14_depth > 0 && ck14_depth <= CK14_MAX_AUTOLOAD_DEPTH && from_shm && ps) {
		ck14_load_frame *fr = &ck14_frames[ck14_depth - 1];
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
    '\t\treturn ck14_record_load(persistent_script, 1);\n\t}\n\n\tzend_begin_record_errors();'
)

new_acc = replace_once(
    new_acc,
    '\t\treturn zend_accel_load_script(persistent_script, from_memory);\n\t}\n\n\tzend_emit_recorded_errors();',
    '\t\treturn ck14_record_load(persistent_script, from_memory);\n\t}\n\n\tzend_emit_recorded_errors();'
)

new_acc = replace_once(
    new_acc,
    '\treturn zend_accel_load_script(persistent_script, from_shared_memory);\n}',
    '''\treturn ck14_record_load(persistent_script, from_shared_memory);
}
''' + autobind_code
)

# Register hooks in accel_activate (or accel_startup) and cleanup in accel_shutdown
new_acc = replace_once(
    new_acc,
    '\taccel_startup_ok = true;',
    '''\taccel_startup_ok = true;
\tck14_init_mode();
\tif (ck14_mode > 0) {
\t\tzend_autoload_fast_hook = ck14_autoload_fast;
\t\tzend_autoload_before_hook = ck14_autoload_before;
\t\tzend_autoload_after_hook = ck14_autoload_after;
\t}'''
)

new_acc = replace_once(
    new_acc,
    '\tzend_jit_deactivate();',
    '\tck14_dump_stats();\n\tzend_jit_deactivate();'
)

new_acc = replace_once(
    new_acc,
    '\tzend_accel_blacklist_shutdown(&accel_blacklist);',
    '''\tck14_shutdown();
\tzend_accel_blacklist_shutdown(&accel_blacklist);'''
)

# Reset depth & request-local loader cache safely on RINIT
new_acc = replace_once(
    new_acc,
    '\tZCG(auto_globals_mask) = 0;\n\tZCG(request_time) = (time_t)sapi_get_request_time();',
    '''\tck14_depth = 0;
\tck14_req_obj = NULL;
\tck14_req_sub = NULL;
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
(CK14 / 'patches/ck14_autobind.patch').write_text(''.join(patch))

(BUILD / 'Zend/zend_autoload.h').write_text(new_h)
(BUILD / 'Zend/zend_autoload.c').write_text(new_c)
(BUILD / 'ext/opcache/ZendAccelerator.c').write_text(new_acc)

# Compile objects with exact release flags from builds/release-mbregex/Makefile
mk = (CORE / 'Makefile').read_text()
def var(k):
    return re.search('^' + k + r' = (.*)$', mk, re.M)[1].split()

inc = var('INCLUDES')
base_flags = [
    'clang', '-O2', '-g', '-fno-omit-frame-pointer', '-ffp-contract=off',
    '-fvisibility=hidden', '-DNDEBUG', '-DZEND_SIGNALS', '-D_GNU_SOURCE',
    '-DZEND_ENABLE_STATIC_TSRMLS_CACHE=1',
    '-I' + str(BUILD), '-I' + str(BUILD / 'Zend'),
    *inc,
]

subprocess.run([*base_flags, '-c', str(BUILD / 'Zend/zend_autoload.c'), '-o', str(BUILD / 'zend_autoload.o')], check=True)
subprocess.run([
    *base_flags, '-DIR_TARGET_X64', '-DIR_PHP',
    '-I' + str(CORE / 'ext/opcache'), '-I' + str(SRC / 'ext/opcache'),
    '-c', str(BUILD / 'ext/opcache/ZendAccelerator.c'), '-o', str(BUILD / 'ZendAccelerator.o'),
], check=True)

repl = {
    'Zend/zend_autoload.lo': BUILD / 'zend_autoload.o',
    'ext/opcache/ZendAccelerator.lo': BUILD / 'ZendAccelerator.o',
}
objs = [repl.get(x, CORE / x.replace('.lo', '.o')) for x in var('PHP_GLOBAL_OBJS') + var('PHP_BINARY_OBJS')]

# Link FPM binary
fpm_bin = CK14 / 'build/php-fpm-autobind'
subprocess.run(
    ['clang', '-Wl,--export-dynamic', *[str(o) for o in objs],
     *[str(o) for o in sorted(FPM_OBJ_DIR.glob('*.o'))], *var('EXTRA_LIBS'), '-o', str(fpm_bin)],
    check=True,
)

# Link CLI binary (for PHPT suite)
cli_objs = [CORE / x.replace('.lo', '.o') for x in var('PHP_CLI_OBJS')]
cli_bin = CK14 / 'build/php-cli-autobind'
subprocess.run(
    ['clang', '-Wl,--export-dynamic', *[str(o) for o in objs],
     *[str(o) for o in cli_objs], *var('EXTRA_LIBS'), '-o', str(cli_bin)],
    check=True,
)
print('Built', fpm_bin, 'and', cli_bin)
print('Saved patch ck14/patches/ck14_autobind.patch')
