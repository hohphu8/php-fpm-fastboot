#!/usr/bin/env python3
r"""CK19 PoC: Build PHP 8.4.28 with Engine-Level Pre-Booted Request Snapshot (zend_mm_heap
page-level restore + CG(map_ptr) + EG + SPL + OPcache epoch + post-snapshot fast_shutdown
object/resource cleanup) on top of Auto-Bind v4 into /opt/pab-lab/php84-snap on CPX42.

Activated ONLY when `PAB_SNAPSHOT_BOOT=/path/to/boot.php` is set in the FPM worker env.
Zero impact on stock FPM pools or existing live sites.
"""
import os
from pathlib import Path
import shutil
import subprocess

LAB = Path('/opt/pab-lab')
SRC_V4 = LAB / 'build/src-v4'
SRC_SNAP = LAB / 'build/src-snap'
PREFIX_SNAP = LAB / 'php84-snap'
NPROC = str(os.cpu_count() or 8)


def patch_file(path: Path, old: str, new: str):
    txt = path.read_text()
    if old not in txt:
        raise RuntimeError(f'Anchor not found in {path}:\n{old[:240]}')
    if txt.count(old) != 1:
        raise RuntimeError(f'Anchor matched {txt.count(old)} times in {path}')
    path.write_text(txt.replace(old, new, 1))


ZEND_ALLOC_H_ADD = r'''
/* ==================== CK19: Zend MM Heap Snapshot PoC ==================== */
#define ZEND_MM_SNAP_MAX_CHUNKS 8

typedef struct _zend_mm_chunk_snap {
	void     *addr;
	uint32_t  saved_pages;
	uint16_t  page_indices[512];
	unsigned char *page_data;
} zend_mm_chunk_snap;

typedef struct _zend_mm_snapshot {
	int chunks_count;
	zend_mm_chunk_snap chunks[ZEND_MM_SNAP_MAX_CHUNKS];
} zend_mm_snapshot;

ZEND_API bool zend_mm_snapshot_capture(zend_mm_heap *heap, zend_mm_snapshot *snap);
ZEND_API bool zend_mm_snapshot_restore(zend_mm_heap *heap, const zend_mm_snapshot *snap);
ZEND_API void zend_mm_snapshot_cleanup_extra(zend_mm_heap *heap, const zend_mm_snapshot *snap);
ZEND_API void zend_mm_snapshot_free(zend_mm_snapshot *snap);
'''

ZEND_ALLOC_C_ADD = r'''
/* ==================== CK19: Zend MM Heap Snapshot PoC ==================== */
ZEND_API bool zend_mm_snapshot_capture(zend_mm_heap *heap, zend_mm_snapshot *snap)
{
	memset(snap, 0, sizeof(*snap));
#if ZEND_MM_CUSTOM
	if (heap->use_custom_heap) return false;
#endif
	if (heap->huge_list != NULL) return false;
	if (heap->chunks_count < 1 || heap->chunks_count > ZEND_MM_SNAP_MAX_CHUNKS) return false;

	/* Flush all cached_chunks BEFORE capturing page 0 so restored heap_slot.cached_chunks is NULL */
	while (heap->cached_chunks) {
		zend_mm_chunk *cc = heap->cached_chunks;
		heap->cached_chunks = cc->next;
		zend_mm_chunk_free(heap, cc, ZEND_MM_CHUNK_SIZE);
		heap->cached_chunks_count--;
	}
	heap->cached_chunks = NULL;
	heap->cached_chunks_count = 0;

	/* Only allow single main_chunk in PoC for guaranteed fixed virtual address across worker life */
	if (heap->chunks_count != 1) return false;

	zend_mm_chunk *c = heap->main_chunk;
	zend_mm_chunk_snap *cs = &snap->chunks[0];
	cs->addr = (void *)c;

	uint32_t count = 0;
	cs->page_indices[count++] = 0; /* Page 0 holds chunk header, heap_slot, free_map, map[] */
	for (uint32_t p = ZEND_MM_FIRST_PAGE; p < ZEND_MM_PAGES; p++) {
		if (zend_mm_bitset_is_set(c->free_map, p)) {
			cs->page_indices[count++] = (uint16_t)p;
		}
	}
	cs->saved_pages = count;
	cs->page_data = (unsigned char *)malloc((size_t)count * ZEND_MM_PAGE_SIZE);
	if (!cs->page_data) {
		return false;
	}
	for (uint32_t i = 0; i < count; i++) {
		memcpy(
			cs->page_data + (size_t)i * ZEND_MM_PAGE_SIZE,
			((unsigned char *)c) + (size_t)cs->page_indices[i] * ZEND_MM_PAGE_SIZE,
			ZEND_MM_PAGE_SIZE
		);
	}
	snap->chunks_count = 1;
	return true;
}

ZEND_API void zend_mm_snapshot_cleanup_extra(zend_mm_heap *heap, const zend_mm_snapshot *snap)
{
	if (!heap || !snap || snap->chunks_count != 1) return;
#if ZEND_MM_CUSTOM
	if (heap->use_custom_heap) return;
#endif
	/* Free any huge allocations created during the request */
	zend_mm_huge_list *list = heap->huge_list;
	heap->huge_list = NULL;
	while (list) {
		void *hptr = list->ptr;
		size_t hsize = list->size;
		list = list->next;
		zend_mm_chunk_free(heap, hptr, hsize);
	}

	/* Free any extra chunks allocated beyond main_chunk */
	zend_mm_chunk *main_c = heap->main_chunk;
	zend_mm_chunk *p = main_c->next;
	while (p != main_c) {
		zend_mm_chunk *q = p->next;
		zend_mm_chunk_free(heap, p, ZEND_MM_CHUNK_SIZE);
		heap->chunks_count--;
		p = q;
	}
	main_c->next = main_c;
	main_c->prev = main_c;

	/* Free any cached chunks so cached_chunks stays NULL before page-0 restore */
	while (heap->cached_chunks) {
		zend_mm_chunk *cc = heap->cached_chunks;
		heap->cached_chunks = cc->next;
		zend_mm_chunk_free(heap, cc, ZEND_MM_CHUNK_SIZE);
		heap->cached_chunks_count--;
	}
	heap->cached_chunks = NULL;
	heap->cached_chunks_count = 0;
}

ZEND_API bool zend_mm_snapshot_restore(zend_mm_heap *heap, const zend_mm_snapshot *snap)
{
	if (!heap || !snap || snap->chunks_count != 1) return false;
	if ((void *)heap->main_chunk != snap->chunks[0].addr) return false;

	zend_mm_snapshot_cleanup_extra(heap, snap);

	const zend_mm_chunk_snap *cs = &snap->chunks[0];
	unsigned char *dst_base = (unsigned char *)cs->addr;
	const unsigned char *src = cs->page_data;
	for (uint32_t i = 0; i < cs->saved_pages; i++) {
		memcpy(
			dst_base + (size_t)cs->page_indices[i] * ZEND_MM_PAGE_SIZE,
			src + (size_t)i * ZEND_MM_PAGE_SIZE,
			ZEND_MM_PAGE_SIZE
		);
	}
	return true;
}

ZEND_API void zend_mm_snapshot_free(zend_mm_snapshot *snap)
{
	if (!snap) return;
	for (int i = 0; i < snap->chunks_count; i++) {
		if (snap->chunks[i].page_data) {
			free(snap->chunks[i].page_data);
			snap->chunks[i].page_data = NULL;
		}
	}
	memset(snap, 0, sizeof(*snap));
}
'''

PHP_SNAPSHOT_IMPL_H = r'''
/* ==================== CK19: Engine-Level Pre-Booted Request Snapshot PoC ==================== */
#include "ext/spl/php_spl.h"
#include "Zend/zend_map_ptr.h"
#include "Zend/zend_closures.h"
#include "Zend/zend_language_scanner.h"
#include <sys/stat.h>

typedef uint64_t (*php_snap_opcache_epoch_fn_t)(void);
typedef void (*php_snap_opcache_reset_req_fn_t)(void);

PHPAPI php_snap_opcache_epoch_fn_t php_snap_opcache_epoch_hook = NULL;
PHPAPI php_snap_opcache_reset_req_fn_t php_snap_opcache_reset_req_hook = NULL;

typedef struct _php_engine_snapshot {
	bool active;
	bool prepared_failed;
	char boot_script[MAXPATHLEN];
	time_t boot_mtime;
	uint64_t opcache_epoch;

	zend_mm_snapshot mm;
	void **map_ptr_dyn;
	size_t map_ptr_last;

	zend_executor_globals eg_snap;
	zend_php_scanner_globals scng_snap;
	zend_arena *cg_arena_snap;
	zend_stack cg_loop_var_stack_snap;
	zend_stack cg_delayed_oplines_stack_snap;
	zend_stack cg_short_circuiting_opnums_snap;
	zend_llist cg_open_files_snap;
	zend_file_context cg_file_context_snap;
	HashTable *spl_fns_snap;
	zend_string *spl_exts_snap;
	HashTable *bg_shutdown_fns_snap;

	uint32_t obj_top;
	uint8_t *obj_live_bitmap;
	uint32_t res_nNumUsed;
	uint8_t *res_live_bitmap;
	HashTable class_keys_ht;
	HashTable func_keys_ht;
	HashTable const_keys_ht;
	bool keys_hts_inited;

	/* Telemetry */
	uint64_t stat_captures;
	uint64_t stat_restores;
	uint64_t stat_restore_ns;
	uint64_t stat_teardown_ns;
	uint64_t stat_post_objs_freed;
	uint64_t stat_post_res_closed;
} php_engine_snapshot;

static php_engine_snapshot g_ck19_snap;
static bool g_ck19_in_snap_request = false;
static bool g_ck19_heap_clean = false;

static inline uint64_t ck19_now_ns(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static inline bool ck19_bit_get(const uint8_t *bm, uint32_t idx)
{
	return bm && ((bm[idx >> 3] & (1u << (idx & 7))) != 0);
}

static inline void ck19_bit_set(uint8_t *bm, uint32_t idx)
{
	bm[idx >> 3] |= (uint8_t)(1u << (idx & 7));
}

static void ck19_dump_stat(void)
{
	const char *sf = getenv("PAB_SNAPSHOT_STAT");
	if (!sf || !*sf) return;
	FILE *f = fopen(sf, "w");
	if (!f) return;
	double avg_rest = g_ck19_snap.stat_restores ? ((double)g_ck19_snap.stat_restore_ns / g_ck19_snap.stat_restores / 1000.0) : 0.0;
	double avg_tear = g_ck19_snap.stat_restores ? ((double)g_ck19_snap.stat_teardown_ns / g_ck19_snap.stat_restores / 1000.0) : 0.0;
	fprintf(f, "active=%d captures=%lu restores=%lu snap_pages=%u snap_kib=%u map_ptr_slots=%zu obj_top=%u avg_restore_us=%.1f avg_teardown_us=%.1f post_objs_freed=%lu post_res_closed=%lu\n",
		(int)g_ck19_snap.active,
		(unsigned long)g_ck19_snap.stat_captures,
		(unsigned long)g_ck19_snap.stat_restores,
		g_ck19_snap.mm.chunks_count ? g_ck19_snap.mm.chunks[0].saved_pages : 0,
		g_ck19_snap.mm.chunks_count ? g_ck19_snap.mm.chunks[0].saved_pages * 4 : 0,
		g_ck19_snap.map_ptr_last,
		g_ck19_snap.obj_top,
		avg_rest, avg_tear,
		(unsigned long)g_ck19_snap.stat_post_objs_freed,
		(unsigned long)g_ck19_snap.stat_post_res_closed);
	fclose(f);
}

static void ck19_snap_free_buffers(void)
{
	zend_mm_snapshot_free(&g_ck19_snap.mm);
	if (g_ck19_snap.map_ptr_dyn) { free(g_ck19_snap.map_ptr_dyn); g_ck19_snap.map_ptr_dyn = NULL; }
	if (g_ck19_snap.obj_live_bitmap) { free(g_ck19_snap.obj_live_bitmap); g_ck19_snap.obj_live_bitmap = NULL; }
	if (g_ck19_snap.res_live_bitmap) { free(g_ck19_snap.res_live_bitmap); g_ck19_snap.res_live_bitmap = NULL; }
	if (g_ck19_snap.keys_hts_inited) {
		zend_hash_destroy(&g_ck19_snap.class_keys_ht);
		zend_hash_destroy(&g_ck19_snap.func_keys_ht);
		zend_hash_destroy(&g_ck19_snap.const_keys_ht);
		g_ck19_snap.keys_hts_inited = false;
	}
	g_ck19_snap.active = false;
}

static void ck19_capture_ht_keys(HashTable *dst, const HashTable *src)
{
	zend_hash_init(dst, zend_hash_num_elements(src) + 16, NULL, NULL, 1);
	Bucket *p = src->arData;
	Bucket *end = p + src->nNumUsed;
	for (; p < end; p++) {
		if (Z_TYPE(p->val) != IS_UNDEF && p->key) {
			zend_string *pk = zend_string_init(ZSTR_VAL(p->key), ZSTR_LEN(p->key), 1);
			zend_hash_update_ptr(dst, pk, Z_PTR(p->val));
			zend_string_release_ex(pk, 1);
		}
	}
}

static void ck19_prune_ht_to_snap(HashTable *ht, const HashTable *snap_keys, bool is_class_table)
{
	for (uint32_t i = ht->nNumUsed; i > 0; ) {
		i--;
		Bucket *b = &ht->arData[i];
		if (Z_TYPE(b->val) == IS_UNDEF) continue;
		void *snap_ptr = b->key ? zend_hash_find_ptr(snap_keys, b->key) : NULL;
		if (!snap_ptr) {
			zend_hash_del_bucket(ht, b);
		} else if (is_class_table && Z_PTR(b->val) != snap_ptr) {
			/* An unlinked RTD/anonymous class bucket was linked in-place during the request:
			 * restore it back to its exact unlinked snapshot zend_class_entry*! */
			zval old_val = b->val;
			Z_PTR(b->val) = snap_ptr;
			if (ht->pDestructor) {
				ht->pDestructor(&old_val);
			}
		}
	}
}

static void ck19_purge_all_user_tables(void)
{
	/* Remove all non-internal classes, functions, constants so boot_script can re-run cleanly after opcache_reset() */
	for (uint32_t i = EG(class_table)->nNumUsed; i > 0; ) {
		i--;
		Bucket *b = &EG(class_table)->arData[i];
		if (Z_TYPE(b->val) == IS_PTR) {
			zend_class_entry *ce = (zend_class_entry *)Z_PTR(b->val);
			if (ce->type != ZEND_INTERNAL_CLASS) {
				zend_hash_del_bucket(EG(class_table), b);
			}
		}
	}
	for (uint32_t i = EG(function_table)->nNumUsed; i > 0; ) {
		i--;
		Bucket *b = &EG(function_table)->arData[i];
		if (Z_TYPE(b->val) == IS_PTR) {
			zend_function *fn = (zend_function *)Z_PTR(b->val);
			if (fn->type != ZEND_INTERNAL_FUNCTION) {
				zend_hash_del_bucket(EG(function_table), b);
			}
		}
	}
	for (uint32_t i = EG(zend_constants)->nNumUsed; i > 0; ) {
		i--;
		Bucket *b = &EG(zend_constants)->arData[i];
		if (Z_TYPE(b->val) == IS_PTR) {
			zend_constant *c = (zend_constant *)Z_PTR(b->val);
			if (!(ZEND_CONSTANT_FLAGS(c) & CONST_PERSISTENT)) {
				zend_hash_del_bucket(EG(zend_constants), b);
			}
		}
	}
}

static bool ck19_is_safe_snapshot_object(const zend_object *obj)
{
	if (!obj || !obj->handlers || !obj->ce) return false;
	/* Pure PHP userland objects (std_object_handlers) are 100% in zend_mm_heap */
	if (obj->handlers->free_obj == zend_object_std_dtor) return true;
	/* Closures live 100% in zend_mm_heap (with SHM opcodes) */
	if (obj->ce == zend_ce_closure) return true;
	/* ArrayIterator / ArrayObject store data in zend_mm_heap */
	if (obj->ce->name && (zend_string_equals_literal(obj->ce->name, "ArrayIterator")
		|| zend_string_equals_literal(obj->ce->name, "ArrayObject"))) {
		return true;
	}
	return false;
}

static bool ck19_verify_and_capture_snapshot(const char *boot_script, time_t boot_mtime)
{
	if (EG(exception) || CG(unclean_shutdown) || EG(current_execute_data) != NULL) {
		return false;
	}

	/* Collect any cycles and reset GC roots so no stale roots enter snapshot */
	zend_gc_collect_cycles();
	gc_reset();

	/* Remove HTTP superglobals from EG(symbol_table) and PG(http_globals) so snapshot is request-agnostic */
	static const char *const sg_names[] = { "_GET", "_POST", "_COOKIE", "_FILES", "_REQUEST", "_SERVER", "_ENV" };
	for (size_t i = 0; i < sizeof(sg_names) / sizeof(sg_names[0]); i++) {
		zend_hash_str_del(&EG(symbol_table), sg_names[i], strlen(sg_names[i]));
	}
	for (int i = 0; i < NUM_TRACK_VARS; i++) {
		zval_ptr_dtor(&PG(http_globals)[i]);
		ZVAL_UNDEF(&PG(http_globals)[i]);
	}

	/* Flush & deactivate output + SAPI before snapshot so restored heap has clean output state */
	zend_try {
		php_output_end_all();
		php_output_deactivate();
	} zend_end_try();
	zend_unset_timeout();
	zend_try {
		sapi_deactivate_module();
	} zend_end_try();
	sapi_deactivate_destroy();
	clear_last_error();

	/* Audit all live objects in EG(objects_store) */
	uint32_t top = EG(objects_store).top;
	uint8_t *obj_bm = (uint8_t *)calloc((top >> 3) + 2, 1);
	if (!obj_bm) return false;
	for (uint32_t h = 1; h < top; h++) {
		zend_object *obj = EG(objects_store).object_buckets[h];
		if (IS_OBJ_VALID(obj)) {
			if (!ck19_is_safe_snapshot_object(obj)) {
				fprintf(stderr, "[CK19-SNAP] Declining snapshot: unsafe internal object class=%s at handle=%u\n",
					obj->ce && obj->ce->name ? ZSTR_VAL(obj->ce->name) : "?", h);
				free(obj_bm);
				return false;
			}
			ck19_bit_set(obj_bm, h);
		}
	}

	/* Record live resource slots in EG(regular_list) */
	uint32_t rused = EG(regular_list).nNumUsed;
	uint8_t *res_bm = (uint8_t *)calloc((rused >> 3) + 2, 1);
	if (!res_bm) { free(obj_bm); return false; }
	for (uint32_t i = 0; i < rused; i++) {
		Bucket *b = &EG(regular_list).arData[i];
		if (Z_TYPE(b->val) == IS_RESOURCE) {
			ck19_bit_set(res_bm, i);
		}
	}

	/* Capture CG(map_ptr) dynamic region */
	size_t mp_last = CG(map_ptr_last);
	void **mp_copy = NULL;
	if (mp_last > 0) {
		mp_copy = (void **)malloc(mp_last * sizeof(void *));
		if (!mp_copy) { free(obj_bm); free(res_bm); return false; }
		memcpy(mp_copy, (void **)CG(map_ptr_real_base) + zend_map_ptr_static_size, mp_last * sizeof(void *));
	}

	/* Capture zend_mm_heap (must fit in single main_chunk, no huge_list) */
	if (!zend_mm_snapshot_capture(zend_mm_get_heap(), &g_ck19_snap.mm)) {
		fprintf(stderr, "[CK19-SNAP] Declining snapshot: zend_mm_snapshot_capture failed (heap > 1 chunk or custom heap)\n");
		free(obj_bm); free(res_bm); free(mp_copy);
		return false;
	}

	/* Commit snapshot metadata */
	snprintf(g_ck19_snap.boot_script, sizeof(g_ck19_snap.boot_script), "%s", boot_script);
	g_ck19_snap.boot_mtime = boot_mtime;
	g_ck19_snap.opcache_epoch = php_snap_opcache_epoch_hook ? php_snap_opcache_epoch_hook() : 0;
	g_ck19_snap.map_ptr_dyn = mp_copy;
	g_ck19_snap.map_ptr_last = mp_last;
	memcpy(&g_ck19_snap.eg_snap, &executor_globals, sizeof(zend_executor_globals));
	memcpy(&g_ck19_snap.scng_snap, &language_scanner_globals, sizeof(zend_php_scanner_globals));
	g_ck19_snap.cg_arena_snap = CG(arena);
	g_ck19_snap.cg_loop_var_stack_snap = CG(loop_var_stack);
	g_ck19_snap.cg_delayed_oplines_stack_snap = CG(delayed_oplines_stack);
	g_ck19_snap.cg_short_circuiting_opnums_snap = CG(short_circuiting_opnums);
	g_ck19_snap.cg_open_files_snap = CG(open_files);
	g_ck19_snap.cg_file_context_snap = CG(file_context);
	php_spl_snapshot_get(&g_ck19_snap.spl_fns_snap, &g_ck19_snap.spl_exts_snap);
	g_ck19_snap.bg_shutdown_fns_snap = BG(user_shutdown_function_names);
	g_ck19_snap.obj_top = top;
	g_ck19_snap.obj_live_bitmap = obj_bm;
	g_ck19_snap.res_nNumUsed = rused;
	g_ck19_snap.res_live_bitmap = res_bm;
	ck19_capture_ht_keys(&g_ck19_snap.class_keys_ht, EG(class_table));
	ck19_capture_ht_keys(&g_ck19_snap.func_keys_ht, EG(function_table));
	ck19_capture_ht_keys(&g_ck19_snap.const_keys_ht, EG(zend_constants));
	g_ck19_snap.keys_hts_inited = true;
	g_ck19_snap.active = true;
	g_ck19_heap_clean = true;
	g_ck19_snap.stat_captures++;
	ck19_dump_stat();
	return true;
}

static bool ck19_restore_memory_state(void)
{
	if (UNEXPECTED(!zend_mm_snapshot_restore(zend_mm_get_heap(), &g_ck19_snap.mm))) {
		return false;
	}
	void **mp_dyn = (void **)CG(map_ptr_real_base) + zend_map_ptr_static_size;
	if (g_ck19_snap.map_ptr_last > 0) {
		memcpy(mp_dyn, g_ck19_snap.map_ptr_dyn, g_ck19_snap.map_ptr_last * sizeof(void *));
	}
	if (CG(map_ptr_last) > g_ck19_snap.map_ptr_last) {
		memset(mp_dyn + g_ck19_snap.map_ptr_last, 0,
			(CG(map_ptr_last) - g_ck19_snap.map_ptr_last) * sizeof(void *));
	}
	memcpy(&executor_globals, &g_ck19_snap.eg_snap, sizeof(zend_executor_globals));
	memcpy(&language_scanner_globals, &g_ck19_snap.scng_snap, sizeof(zend_php_scanner_globals));
	EG(exit_status) = 0;
	EG(flags) = 0;
	EG(bailout) = NULL;
	EG(current_execute_data) = NULL;
	EG(exception) = NULL;
	EG(active) = 1;
	CG(arena) = g_ck19_snap.cg_arena_snap;
	CG(loop_var_stack) = g_ck19_snap.cg_loop_var_stack_snap;
	CG(delayed_oplines_stack) = g_ck19_snap.cg_delayed_oplines_stack_snap;
	CG(short_circuiting_opnums) = g_ck19_snap.cg_short_circuiting_opnums_snap;
	CG(open_files) = g_ck19_snap.cg_open_files_snap;
	CG(file_context) = g_ck19_snap.cg_file_context_snap;
	CG(active_op_array) = NULL;
	CG(active_class_entry) = NULL;
	CG(in_compilation) = 0;
	CG(delayed_variance_obligations) = NULL;
	CG(delayed_autoloads) = NULL;
	CG(unlinked_uses) = NULL;
	CG(current_linking_class) = NULL;
	CG(compiled_filename) = NULL;
	CG(doc_comment) = NULL;
	CG(parse_error) = 0;
	CG(extra_fn_flags) = 0;
	CG(memoized_exprs) = NULL;
	CG(memoize_mode) = ZEND_MEMOIZE_NONE;
	CG(unclean_shutdown) = 0;
	gc_reset();
	zend_reset_internal_run_time_cache();
	php_spl_snapshot_set(g_ck19_snap.spl_fns_snap, g_ck19_snap.spl_exts_snap);
	BG(user_shutdown_function_names) = g_ck19_snap.bg_shutdown_fns_snap;
	if (php_snap_opcache_reset_req_hook) {
		php_snap_opcache_reset_req_hook();
	}
	g_ck19_heap_clean = true;
	return true;
}

static bool ck19_prepare_snapshot(const char *boot_script)
{
	struct stat st;
	if (!boot_script || !*boot_script || stat(boot_script, &st) != 0) {
		return false;
	}

	/* Pass 1: warm up OPcache SHM by executing boot_script once and shutting down cleanly */
	for (int pass = 0; pass < 2; pass++) {
		SG(server_context) = NULL;
		memset(&SG(request_info), 0, sizeof(SG(request_info)));
		SG(request_info).no_headers = 1;
		SG(headers_sent) = 1;

		if (php_request_startup() == FAILURE) {
			return false;
		}
		SG(headers_sent) = 1;
		SG(request_info).no_headers = 1;

		zend_file_handle fh;
		zend_stream_init_filename(&fh, boot_script);
		EG(exit_status) = 0;
		bool ok = php_execute_script(&fh);
		if (!fh.in_list) {
			zend_destroy_file_handle(&fh);
		}
		if (!ok || EG(exception)) {
			php_request_shutdown(NULL);
			return false;
		}
		if (pass == 0) {
			/* Full shutdown after warmup pass so Pass 2 runs with 100% warm OPcache SHM in 1 chunk */
			php_request_shutdown(NULL);
		} else {
			/* Pass 2: capture snapshot, then run clean RSHUTDOWN so extensions start fresh on req #1! */
			if (!ck19_verify_and_capture_snapshot(boot_script, st.st_mtime)) {
				php_request_shutdown(NULL);
				return false;
			}
			php_spl_snapshot_set(NULL, NULL);
			BG(user_shutdown_function_names) = NULL;
			if (PG(modules_activated)) {
				zend_deactivate_modules();
				zend_post_deactivate_modules();
			}
			PG(modules_activated) = 0;
			SG(sapi_started) = 0;
			ck19_restore_memory_state();
			return true;
		}
	}
	return false;
}

PHPAPI bool php_snapshot_is_active(void)
{
	return g_ck19_in_snap_request;
}

PHPAPI zend_result php_snapshot_request_startup(const char *boot_script)
{
	g_ck19_in_snap_request = false;
	if (!boot_script || !*boot_script) {
		return php_request_startup();
	}

	/* Check if existing snapshot must be invalidated (OPcache restart or boot_script mtime changed) */
	if (g_ck19_snap.active) {
		uint64_t cur_ep = php_snap_opcache_epoch_hook ? php_snap_opcache_epoch_hook() : 0;
		struct stat st;
		if (UNEXPECTED(cur_ep != g_ck19_snap.opcache_epoch
			|| strcmp(g_ck19_snap.boot_script, boot_script) != 0
			|| stat(boot_script, &st) != 0
			|| st.st_mtime != g_ck19_snap.boot_mtime)) {
			/* Previous request teardown ALREADY ran extension RSHUTDOWN & freed all post-snapshot objects/FDs.
			 * Simply discard snapshot buffers and reset main_chunk cleanly without touching wiped OPcache SHM! */
			char saved_path[MAXPATHLEN];
			bool has_path = false;
			if (SG(request_info).path_translated) {
				snprintf(saved_path, sizeof(saved_path), "%s", SG(request_info).path_translated);
				has_path = true;
			}
			ck19_purge_all_user_tables();
			ck19_snap_free_buffers();
			g_ck19_heap_clean = false;
			shutdown_memory_manager(0, 0);
			if (has_path) {
				SG(request_info).path_translated = estrdup(saved_path);
			}
		}
	}

	/* Lazily prepare snapshot on first request (saving incoming FastCGI request_info on C stack) */
	if (UNEXPECTED(!g_ck19_snap.active && !g_ck19_snap.prepared_failed)) {
		void *saved_ctx = SG(server_context);
		sapi_request_info saved_ri = SG(request_info);
		char saved_path[MAXPATHLEN];
		bool has_path = false;
		if (saved_ri.path_translated) {
			snprintf(saved_path, sizeof(saved_path), "%s", saved_ri.path_translated);
			has_path = true;
			efree(saved_ri.path_translated);
			saved_ri.path_translated = NULL;
		}
		if (!ck19_prepare_snapshot(boot_script)) {
			g_ck19_snap.prepared_failed = true;
		}
		SG(server_context) = saved_ctx;
		SG(request_info) = saved_ri;
		if (has_path) {
			SG(request_info).path_translated = estrdup(saved_path);
		}
	}

	if (UNEXPECTED(!g_ck19_snap.active)) {
		return php_request_startup();
	}

	/* === FAST PATH: Restore clean pre-booted snapshot if not already restored at teardown === */
	uint64_t t0 = ck19_now_ns();

	if (UNEXPECTED(!g_ck19_heap_clean)) {
		char saved_path[MAXPATHLEN];
		bool has_path = false;
		if (SG(request_info).path_translated) {
			snprintf(saved_path, sizeof(saved_path), "%s", SG(request_info).path_translated);
			has_path = true;
		}
		if (UNEXPECTED(!ck19_restore_memory_state())) {
			g_ck19_snap.prepared_failed = true;
			return php_request_startup();
		}
		if (has_path) {
			SG(request_info).path_translated = estrdup(saved_path);
		}
	} else {
		/* Heap/EG/map_ptr/SPL already restored at end of previous request; just refresh OPcache req time */
		if (php_snap_opcache_reset_req_hook) {
			php_snap_opcache_reset_req_hook();
		}
	}
	g_ck19_heap_clean = false;

	/* Run full extension RINIT for this request (date, pcre, session, mbstring, json, intl, etc.),
	 * while preserving our snapshot's SPL autoload stack and boot shutdown handlers! */
	zend_result retval = SUCCESS;
	zend_try {
		PG(in_error_log) = 0;
		PG(during_request_startup) = 1;
		PG(modules_activated) = 0;
		PG(header_is_being_sent) = 0;
		PG(connection_status) = PHP_CONNECTION_NORMAL;
		PG(in_user_include) = 0;

		php_output_activate();
		sapi_activate();
#ifdef ZEND_SIGNALS
		zend_signal_activate();
#endif
		if (PG(max_input_time) == -1) {
			zend_set_timeout(EG(timeout_seconds), 1);
		} else {
			zend_set_timeout(PG(max_input_time), 1);
		}
		if (PG(expose_php) && !SG(headers_sent)) {
			sapi_add_header(SAPI_PHP_VERSION_HEADER, sizeof(SAPI_PHP_VERSION_HEADER) - 1, 1);
		}
		if (PG(output_buffering)) {
			php_output_start_user(NULL, PG(output_buffering) > 1 ? PG(output_buffering) : 0, PHP_OUTPUT_HANDLER_STDFLAGS);
		} else if (PG(implicit_flush)) {
			php_output_set_implicit_flush(1);
		}

		/* Fresh $_SERVER, $_GET, $_POST, $_COOKIE, $_FILES, $_REQUEST for THIS HTTP request */
		php_hash_environment();
		/* Eagerly populate JIT auto-globals since pre-booted classes won't re-trigger OPcache ping_auto_globals_mask */
		zend_is_auto_global_str("_SERVER", sizeof("_SERVER") - 1);
		zend_is_auto_global_str("_REQUEST", sizeof("_REQUEST") - 1);
		zend_is_auto_global_str("_ENV", sizeof("_ENV") - 1);

		/* Activate ALL PHP extensions cleanly, then restore snapshot SPL autoloaders & shutdown handlers */
		zend_activate_modules();
		php_spl_snapshot_set(g_ck19_snap.spl_fns_snap, g_ck19_snap.spl_exts_snap);
		BG(user_shutdown_function_names) = g_ck19_snap.bg_shutdown_fns_snap;
		PG(modules_activated) = 1;
	} zend_catch {
		retval = FAILURE;
	} zend_end_try();

	SG(sapi_started) = 1;
	g_ck19_in_snap_request = (retval == SUCCESS);
	g_ck19_snap.stat_restores++;
	g_ck19_snap.stat_restore_ns += (ck19_now_ns() - t0);
	return retval;
}

PHPAPI void php_snapshot_request_shutdown(void)
{
	if (!g_ck19_in_snap_request) {
		php_request_shutdown(NULL);
		return;
	}
	g_ck19_in_snap_request = false;
	uint64_t t0 = ck19_now_ns();

	EG(flags) |= EG_FLAGS_IN_SHUTDOWN;
	EG(current_execute_data) = NULL;
	php_deactivate_ticks();

	/* 1. Run any shutdown functions registered during this request */
	php_call_shutdown_functions();

	/* 2. Run __destruct() ONLY for post-snapshot objects */
	uint32_t top = EG(objects_store).top;
	zend_try {
		for (uint32_t h = top; h > 1; ) {
			h--;
			if (h < g_ck19_snap.obj_top && ck19_bit_get(g_ck19_snap.obj_live_bitmap, h)) {
				continue; /* Pre-snapshot object: untouched */
			}
			zend_object *obj = EG(objects_store).object_buckets[h];
			if (IS_OBJ_VALID(obj) && !(OBJ_FLAGS(obj) & IS_OBJ_DESTRUCTOR_CALLED)) {
				GC_ADD_FLAGS(obj, IS_OBJ_DESTRUCTOR_CALLED);
				if (obj->handlers->dtor_obj != zend_objects_destroy_object || obj->ce->destructor) {
					GC_ADDREF(obj);
					obj->handlers->dtor_obj(obj);
					GC_DELREF(obj);
				}
			}
		}
	} zend_end_try();

	/* 3. Flush output buffers, free post-snapshot C-backed objects & close post-snapshot resources BEFORE extension RSHUTDOWN! */
	zend_try {
		php_output_end_all();
	} zend_end_try();
	zend_try {
		zend_unset_timeout();
	} zend_end_try();

	/* 4. Free C-backed storage (PDO, Redis, DateTime, DOM, streams, etc.) ONLY for post-snapshot objects */
	top = EG(objects_store).top;
	for (uint32_t h = top; h > 1; ) {
		h--;
		if (h < g_ck19_snap.obj_top && ck19_bit_get(g_ck19_snap.obj_live_bitmap, h)) {
			continue;
		}
		zend_object *obj = EG(objects_store).object_buckets[h];
		if (IS_OBJ_VALID(obj) && !(OBJ_FLAGS(obj) & IS_OBJ_FREE_CALLED)) {
			GC_ADD_FLAGS(obj, IS_OBJ_FREE_CALLED);
			if (obj->handlers->free_obj != zend_object_std_dtor || (OBJ_FLAGS(obj) & IS_OBJ_WEAKLY_REFERENCED)) {
				GC_ADDREF(obj);
				obj->handlers->free_obj(obj);
				g_ck19_snap.stat_post_objs_freed++;
			}
		}
	}

	/* 5. Close ONLY post-snapshot resources in EG(regular_list) BEFORE extension RSHUTDOWN */
	uint32_t rused = EG(regular_list).nNumUsed;
	for (uint32_t i = rused; i > 0; ) {
		i--;
		if (i < g_ck19_snap.res_nNumUsed && ck19_bit_get(g_ck19_snap.res_live_bitmap, i)) {
			continue;
		}
		Bucket *b = &EG(regular_list).arData[i];
		if (Z_TYPE(b->val) == IS_RESOURCE) {
			zend_resource *res = Z_RES(b->val);
			if (res->type >= 0) {
				zend_list_close(res);
				g_ck19_snap.stat_post_res_closed++;
			}
		}
	}

	/* 5b. Prune ALL post-snapshot entries from persistent EG(class_table), EG(function_table), EG(zend_constants)
	 * (handles rehash compaction & tombstone slot reuse accurately!) */
	ck19_prune_ht_to_snap(EG(class_table), &g_ck19_snap.class_keys_ht, true);
	ck19_prune_ht_to_snap(EG(function_table), &g_ck19_snap.func_keys_ht, false);
	ck19_prune_ht_to_snap(EG(zend_constants), &g_ck19_snap.const_keys_ht, false);

	/* 5c. Reset any per-request ini_set() overrides (frees emalloc'd INI values cleanly & prevents INI leak!) */
	zend_try {
		zend_ini_deactivate();
	} zend_end_try();

	/* 5d. Detach snapshot SPL & shutdown-fn pointers and run full extension RSHUTDOWN */
	php_spl_snapshot_set(NULL, NULL);
	BG(user_shutdown_function_names) = NULL;
	if (PG(modules_activated)) {
		zend_deactivate_modules();
	}
	zend_try {
		php_output_deactivate();
	} zend_end_try();

	/* 6. Post-RSHUTDOWN, SAPI, CWD, error, signal teardown + immediate post-response snapshot restore! */
	zend_try {
		zend_post_deactivate_modules();
	} zend_end_try();
	zend_try {
		sapi_deactivate_module();
	} zend_end_try();
	sapi_deactivate_destroy();
	virtual_cwd_deactivate();
	clear_last_error();
#ifdef ZEND_SIGNALS
	zend_signal_deactivate();
#endif
	PG(modules_activated) = 0;

	/* Restore clean snapshot heap NOW (after HTTP response is already flushed!) so next request's
	 * init_request_info() / tsrm_realpath() always sees a 100% valid single-chunk zend_mm_heap! */
	if (!ck19_restore_memory_state()) {
		g_ck19_snap.active = false;
		g_ck19_snap.prepared_failed = true;
	}

	g_ck19_snap.stat_teardown_ns += (ck19_now_ns() - t0);
	if ((g_ck19_snap.stat_restores & 63) == 0 || g_ck19_snap.stat_restores <= 5) {
		ck19_dump_stat();
	}
}

PHPAPI void php_snapshot_worker_shutdown(void)
{
	ck19_dump_stat();
	if (g_ck19_snap.active) {
		ck19_snap_free_buffers();
		g_ck19_heap_clean = false;
		shutdown_memory_manager(0, 0);
	}
}
'''


def apply_snap_patches(src: Path):
    # 1. Zend/zend_alloc.h & Zend/zend_alloc.c
    patch_file(
        src / 'Zend/zend_alloc.h',
        'END_EXTERN_C()',
        ZEND_ALLOC_H_ADD + '\nEND_EXTERN_C()',
    )
    za_c = src / 'Zend/zend_alloc.c'
    za_c.write_text(za_c.read_text() + '\n' + ZEND_ALLOC_C_ADD + '\n')

    # 2. ext/spl/php_spl.h & ext/spl/php_spl.c
    patch_file(
        src / 'ext/spl/php_spl.h',
        '#endif /* PHP_SPL_H */',
        'PHPAPI void php_spl_snapshot_get(HashTable **fns_out, zend_string **exts_out);\n'
        'PHPAPI void php_spl_snapshot_set(HashTable *fns, zend_string *exts);\n\n'
        '#endif /* PHP_SPL_H */',
    )
    patch_file(
        src / 'ext/spl/php_spl.c',
        'PHP_RINIT_FUNCTION(spl) /* {{{ */',
        'PHPAPI void php_spl_snapshot_get(HashTable **fns_out, zend_string **exts_out)\n'
        '{\n'
        '\t*fns_out = spl_autoload_functions;\n'
        '\t*exts_out = spl_autoload_extensions;\n'
        '}\n\n'
        'PHPAPI void php_spl_snapshot_set(HashTable *fns, zend_string *exts)\n'
        '{\n'
        '\tspl_autoload_functions = fns;\n'
        '\tspl_autoload_extensions = exts;\n'
        '}\n\n'
        'PHP_RINIT_FUNCTION(spl) /* {{{ */',
    )

    # 3. main/php_main.h & main/php_snapshot_impl.h & main/main.c
    patch_file(
        src / 'main/php_main.h',
        'PHPAPI void php_request_shutdown(void *dummy);',
        'PHPAPI void php_request_shutdown(void *dummy);\n'
        'PHPAPI zend_result php_snapshot_request_startup(const char *boot_script);\n'
        'PHPAPI void php_snapshot_request_shutdown(void);\n'
        'PHPAPI void php_snapshot_worker_shutdown(void);\n'
        'PHPAPI bool php_snapshot_is_active(void);\n'
        'typedef uint64_t (*php_snap_opcache_epoch_fn_t)(void);\n'
        'typedef void (*php_snap_opcache_reset_req_fn_t)(void);\n'
        'extern PHPAPI php_snap_opcache_epoch_fn_t php_snap_opcache_epoch_hook;\n'
        'extern PHPAPI php_snap_opcache_reset_req_fn_t php_snap_opcache_reset_req_hook;',
    )
    (src / 'main/php_snapshot_impl.h').write_text(PHP_SNAPSHOT_IMPL_H)
    mc = src / 'main/main.c'
    mc.write_text(mc.read_text() + '\n#include "php_snapshot_impl.h"\n')

    # 4. ext/opcache/ZendAccelerator.c — register epoch & reset_req hooks
    patch_file(
        src / 'ext/opcache/ZendAccelerator.c',
        'static void ck15_shutdown(void)\n{',
        'static uint64_t ck19_opcache_epoch_cb(void)\n'
        '{\n'
        '\tif (!ZCG(accelerator_enabled) || file_cache_only) return 0;\n'
        '\tif (ZCSG(restart_pending) || ZCSG(restart_in_progress)) return UINT64_MAX;\n'
        '\treturn (ck15_shm_epoch() << 32) ^ (uint64_t)ZCSG(last_restart_time);\n'
        '}\n\n'
        'static void ck19_opcache_reset_req_cb(void)\n'
        '{\n'
        '\tck15_depth = 0;\n'
        '\tck15_reset_req_cache();\n'
        '\tZCG(auto_globals_mask) = 0;\n'
        '\tZCG(request_time) = (time_t)sapi_get_request_time();\n'
        '\tZCG(cache_opline) = NULL;\n'
        '}\n\n'
        'static void ck15_shutdown(void)\n{',
    )
    patch_file(
        src / 'ext/opcache/ZendAccelerator.c',
        '\taccel_startup_ok = true;\n\tck15_init_mode();',
        '\taccel_startup_ok = true;\n'
        '\tphp_snap_opcache_epoch_hook = ck19_opcache_epoch_cb;\n'
        '\tphp_snap_opcache_reset_req_hook = ck19_opcache_reset_req_cb;\n'
        '\tck15_init_mode();',
    )
    patch_file(
        src / 'ext/opcache/ZendAccelerator.c',
        '\tphp_spl_autoload_after_hook = NULL;\n}',
        '\tphp_spl_autoload_after_hook = NULL;\n'
        '\tphp_snap_opcache_epoch_hook = NULL;\n'
        '\tphp_snap_opcache_reset_req_hook = NULL;\n}',
    )

    # 5. sapi/fpm/fpm/fpm_main.c — NULL server_context guards for silent boot capture + PAB_SNAPSHOT_BOOT
    fm = src / 'sapi/fpm/fpm/fpm_main.c'
    patch_file(
        fm,
        '\tif (fpm_is_running) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\t\tret = fcgi_write(request, FCGI_STDOUT, str, str_length);',
        '\tif (fpm_is_running) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\t\tif (!request) return str_length;\n'
        '\t\tret = fcgi_write(request, FCGI_STDOUT, str, str_length);',
    )
    patch_file(
        fm,
        '\twhile (read_bytes < count_bytes) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);',
        '\twhile (read_bytes < count_bytes) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\t\tif (!request) break;',
    )
    patch_file(
        fm,
        '\tif (fpm_is_running) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\t\treturn fcgi_getenv(request, name, name_len);\n'
        '\t}',
        '\tif (fpm_is_running && SG(server_context)) {\n'
        '\t\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\t\treturn fcgi_getenv(request, name, name_len);\n'
        '\t}',
    )
    patch_file(
        fm,
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);\n\n'
        '\treturn FCGI_GETENV(request, "HTTP_COOKIE");',
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\tif (!request) return NULL;\n\n'
        '\treturn FCGI_GETENV(request, "HTTP_COOKIE");',
    )
    patch_file(
        fm,
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\tfcgi_loadenv(request, cgi_php_load_env_var_unfilterd, array_ptr);',
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\tif (request) fcgi_loadenv(request, cgi_php_load_env_var_unfilterd, array_ptr);',
    )
    patch_file(
        fm,
        '\trequest = (fcgi_request*) SG(server_context);\n'
        '\tfcgi_loadenv(request, cgi_php_load_env_var, array_ptr);',
        '\trequest = (fcgi_request*) SG(server_context);\n'
        '\tif (request) fcgi_loadenv(request, cgi_php_load_env_var, array_ptr);',
    )
    patch_file(
        fm,
        'static int sapi_cgi_activate(void) /* {{{ */\n'
        '{\n'
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);',
        'static int sapi_cgi_activate(void) /* {{{ */\n'
        '{\n'
        '\tfcgi_request *request = (fcgi_request*) SG(server_context);\n'
        '\tif (!request) return SUCCESS;',
    )
    patch_file(
        fm,
        '\tif (SG(sapi_started)) {\n'
        '\t\tif (!parent && !fcgi_finish_request((fcgi_request*)SG(server_context), 0)) {',
        '\tif (SG(sapi_started)) {\n'
        '\t\tif (!parent && SG(server_context) && !fcgi_finish_request((fcgi_request*)SG(server_context), 0)) {',
    )
    patch_file(
        fm,
        '\t\t\t/* request startup only after we\'ve done all we can to\n'
        '\t\t\t *            get path_translated */\n'
        '\t\t\tif (UNEXPECTED(php_request_startup() == FAILURE)) {',
        '\t\t\t/* CK19: Optional Pre-Booted Request Snapshot fast-path (when PAB_SNAPSHOT_BOOT is set) */\n'
        '\t\t\tconst char *ck19_snap_boot = getenv("PAB_SNAPSHOT_BOOT");\n'
        '\t\t\tif (UNEXPECTED((ck19_snap_boot && *ck19_snap_boot\n'
        '\t\t\t\t? php_snapshot_request_startup(ck19_snap_boot)\n'
        '\t\t\t\t: php_request_startup()) == FAILURE)) {',
    )
    patch_file(
        src / 'sapi/fpm/fpm/fpm_main.c',
        '\t\t\tSG(request_info).path_translated = NULL;\n\n'
        '\t\t\tphp_request_shutdown((void *) 0);',
        '\t\t\tSG(request_info).path_translated = NULL;\n\n'
        '\t\t\tif (php_snapshot_is_active()) {\n'
        '\t\t\t\tphp_snapshot_request_shutdown();\n'
        '\t\t\t} else {\n'
        '\t\t\t\tphp_request_shutdown((void *) 0);\n'
        '\t\t\t}',
    )
    patch_file(
        src / 'sapi/fpm/fpm/fpm_main.c',
        '\t\tfcgi_destroy_request(request);',
        '\t\tphp_snapshot_worker_shutdown();\n'
        '\t\tfcgi_destroy_request(request);',
    )


def main():
    if SRC_SNAP.exists():
        shutil.rmtree(SRC_SNAP)
    print('Copying src-v4 -> src-snap ...', flush=True)
    shutil.copytree(SRC_V4, SRC_SNAP, symlinks=True)
    print('Applying CK19 Engine Snapshot PoC patches ...', flush=True)
    apply_snap_patches(SRC_SNAP)

    # Reconfigure prefix to /opt/pab-lab/php84-snap and build!
    nice = (SRC_V4 / 'config.nice').read_text().replace(str(LAB / 'php84-v4'), str(PREFIX_SNAP))
    (SRC_SNAP / 'config.nice').write_text(nice)
    os.chmod(SRC_SNAP / 'config.nice', 0o755)
    subprocess.run(['./config.nice'], cwd=SRC_SNAP, stdout=subprocess.DEVNULL, check=True)
    print(f'Building php84-snap with -j{NPROC} ...', flush=True)
    subprocess.run(['make', f'-j{NPROC}'], cwd=SRC_SNAP, check=True)
    subprocess.run(['make', 'install'], cwd=SRC_SNAP, check=True)

    # Copy phpredis extension into php84-snap (same ABI 20240924!)
    ext_dir_v4 = LAB / 'php84-v4/lib/php/extensions/no-debug-non-zts-20240924'
    ext_dir_sn = PREFIX_SNAP / 'lib/php/extensions/no-debug-non-zts-20240924'
    shutil.copy2(ext_dir_v4 / 'redis.so', ext_dir_sn / 'redis.so')
    print('BUILD PHP 8.4.28 ENGINE SNAPSHOT POC COMPLETE!', flush=True)


if __name__ == '__main__':
    main()
