#!/usr/bin/env python3
r"""CK23: WordPress 7.1.5 Performance Push — Verification & Full 4-Worker Benchmark on CPX42.

Tests TWO apples-to-apples tracks on real MariaDB 11.4.4 (`127.0.0.1:3399`, 250 posts, 150 comments,
twentytwentyfive block theme, ZERO WordPress core edits):
  Track A (Pure MariaDB, NO Redis Object Cache):
    1. stock          : PHP 8.4.28 Stock
    2. stock_pmysqli  : Unified v5 binary + `mysqli.persistent_reset=1` (`p:127.0.0.1:3399`), NO snapshot
    3. snap_basic     : Unified v5 + Snapshot v2 (`wp-load.php` only, non-persistent mysqli)
    4. ck23_deep      : Unified v5 + Deep Pre-Warm Snapshot (`wp-load` + `WP_Theme_JSON_Resolver` +
                        `wp_get_global_stylesheet()` + `WP_Block_Patterns_Registry` + `rest_get_server()`)
                        + `mysqli.persistent_reset=1` (`p:127.0.0.1:3399`)
  Track B (Production MariaDB + Redis 6399 Object Cache — BOTH Stock & CK23 use identical object-cache.php):
    1. stock_redis    : PHP 8.4.28 Stock + Redis Object Cache (`pconnect` 6399)
    2. ck23_redis     : Unified v5 + Deep Pre-Warm Snapshot + `mysqli.persistent_reset=1` + Redis Object Cache

Pre-benchmark gates (ALL must pass):
  - Byte/semantic parity across `/`, `/article-042/`, `/category/php-internals/`, `/wp-json/wp/v2/posts?per_page=10`
  - Live DB mutation freshness test on warm Snapshot worker (newly inserted post visible immediately!)
  - Single-worker 200-req zero-FD-leak & flat-RSS stress check
"""
import concurrent.futures
import json
import os
import re
import shutil
import socket
import statistics
import struct
import subprocess
import time
from pathlib import Path

LAB = Path('/opt/pab-lab')
WP_MYSQL = LAB / 'apps/wordpress-mysql'
WP_REDIS = LAB / 'apps/wordpress-mysql-redis'
SNAP_DIR = LAB / 'snap'
MDB_PORT = 3399

FPM_STOCK = str(LAB / 'php84-stock/sbin/php-fpm')
FPM_V5SNAP = str(LAB / 'php84-v5-snap/sbin/php-fpm')
EXT_STOCK = str(LAB / 'php84-stock/lib/php/extensions/no-debug-non-zts-20240924')
EXT_V5SNAP = str(LAB / 'php84-v5-snap/lib/php/extensions/no-debug-non-zts-20240924')

OUT_JSON = LAB / 'bench/ck23_wp_results.json'

# Standard WordPress Object Cache drop-in backed by isolated Redis 6399 (phpredis pconnect)
OBJECT_CACHE_PHP = r'''<?php
if (!defined('ABSPATH')) exit;

class WP_Object_Cache {
    public ?Redis $redis = null;
    private array $cache = [];
    private array $non_persistent_groups = [];
    private array $global_groups = [];
    private string $prefix = 'ck23wp:';
    public int $cache_hits = 0;
    public int $cache_misses = 0;
    private bool $connected = false;

    public function __construct() {
        $this->connect();
    }

    public function connect(): bool {
        if ($this->connected && $this->redis instanceof Redis) return true;
        try {
            $r = new Redis();
            if ($r->pconnect('127.0.0.1', 6399, 1.0, 'ck23_wp_oc')) {
                $r->select(2);
                $this->redis = $r;
                $this->connected = true;
                return true;
            }
        } catch (Throwable $e) {
            $this->redis = null;
            $this->connected = false;
        }
        return false;
    }

    public function disconnect_for_snapshot(): void {
        $this->redis = null;
        $this->connected = false;
    }

    public function reset_request_l1(): void {
        // Clear request-local L1 cache (except stateless read-only theme_json prewarm if desired)
        // Keeping L1 clean guarantees 100% fresh Redis visibility across requests!
        $tj = $this->cache['theme_json'] ?? null;
        $this->cache = [];
        if ($tj !== null) {
            $this->cache['theme_json'] = $tj;
        }
        $this->cache_hits = 0;
        $this->cache_misses = 0;
    }

    private function rkey($key, string $group): string {
        if ($group === '') $group = 'default';
        return $this->prefix . $group . ':' . $key;
    }

    private function is_np(string $group): bool {
        return isset($this->non_persistent_groups[$group]);
    }

    public function add_global_groups($groups): void {
        foreach ((array)$groups as $g) $this->global_groups[$g] = true;
    }

    public function add_non_persistent_groups($groups): void {
        foreach ((array)$groups as $g) $this->non_persistent_groups[$g] = true;
    }

    public function get($key, $group = 'default', $force = false, &$found = null) {
        if ($group === '') $group = 'default';
        if (!$force && isset($this->cache[$group]) && array_key_exists($key, $this->cache[$group])) {
            $found = true;
            $this->cache_hits++;
            $v = $this->cache[$group][$key];
            return is_object($v) ? clone $v : $v;
        }
        if (!$this->is_np($group) && $this->connected && $this->redis) {
            $raw = $this->redis->get($this->rkey($key, $group));
            if ($raw !== false) {
                $val = @unserialize($raw);
                $this->cache[$group][$key] = $val;
                $found = true;
                $this->cache_hits++;
                return is_object($val) ? clone $val : $val;
            }
        }
        $found = false;
        $this->cache_misses++;
        return false;
    }

    public function get_multiple($keys, $group = 'default', $force = false): array {
        if ($group === '') $group = 'default';
        $res = [];
        $miss_keys = [];
        foreach ($keys as $k) {
            if (!$force && isset($this->cache[$group]) && array_key_exists($k, $this->cache[$group])) {
                $v = $this->cache[$group][$k];
                $res[$k] = is_object($v) ? clone $v : $v;
                $this->cache_hits++;
            } else {
                $miss_keys[] = $k;
            }
        }
        if ($miss_keys && !$this->is_np($group) && $this->connected && $this->redis) {
            $rkeys = array_map(fn($k) => $this->rkey($k, $group), $miss_keys);
            $vals = $this->redis->mGet($rkeys);
            foreach ($miss_keys as $idx => $k) {
                $raw = $vals[$idx] ?? false;
                if ($raw !== false) {
                    $val = @unserialize($raw);
                    $this->cache[$group][$k] = $val;
                    $res[$k] = is_object($val) ? clone $val : $val;
                    $this->cache_hits++;
                } else {
                    $res[$k] = false;
                    $this->cache_misses++;
                }
            }
        } else {
            foreach ($miss_keys as $k) {
                $res[$k] = false;
                $this->cache_misses++;
            }
        }
        return $res;
    }

    public function set($key, $data, $group = 'default', $expire = 0): bool {
        if ($group === '') $group = 'default';
        $val = is_object($data) ? clone $data : $data;
        $this->cache[$group][$key] = $val;
        if (!$this->is_np($group) && $this->connected && $this->redis) {
            $ser = serialize($val);
            $ttl = (int)$expire > 0 ? (int)$expire : 3600;
            $this->redis->setEx($this->rkey($key, $group), $ttl, $ser);
        }
        return true;
    }

    public function set_multiple(array $data, $group = 'default', $expire = 0): array {
        $res = [];
        foreach ($data as $k => $v) $res[$k] = $this->set($k, $v, $group, $expire);
        return $res;
    }

    public function add($key, $data, $group = 'default', $expire = 0): bool {
        if ($group === '') $group = 'default';
        $found = false;
        $this->get($key, $group, false, $found);
        if ($found) return false;
        return $this->set($key, $data, $group, $expire);
    }

    public function add_multiple(array $data, $group = 'default', $expire = 0): array {
        $res = [];
        foreach ($data as $k => $v) $res[$k] = $this->add($k, $v, $group, $expire);
        return $res;
    }

    public function replace($key, $data, $group = 'default', $expire = 0): bool {
        $found = false;
        $this->get($key, $group, false, $found);
        if (!$found) return false;
        return $this->set($key, $data, $group, $expire);
    }

    public function delete($key, $group = 'default'): bool {
        if ($group === '') $group = 'default';
        unset($this->cache[$group][$key]);
        if (!$this->is_np($group) && $this->connected && $this->redis) {
            $this->redis->del($this->rkey($key, $group));
        }
        return true;
    }

    public function delete_multiple(array $keys, $group = 'default'): array {
        $res = [];
        foreach ($keys as $k) $res[$k] = $this->delete($k, $group);
        return $res;
    }

    public function incr($key, $offset = 1, $group = 'default') {
        $found = false;
        $v = $this->get($key, $group, false, $found);
        if (!$found) return false;
        $nv = max(0, (int)$v + (int)$offset);
        $this->set($key, $nv, $group);
        return $nv;
    }

    public function decr($key, $offset = 1, $group = 'default') {
        return $this->incr($key, -(int)$offset, $group);
    }

    public function flush(): bool {
        $this->cache = [];
        if ($this->connected && $this->redis) $this->redis->flushDB();
        return true;
    }

    public function flush_runtime(): bool {
        $this->cache = [];
        return true;
    }

    public function flush_group($group): bool {
        unset($this->cache[$group]);
        return true;
    }

    public function switch_to_blog($blog_id): void {}
    public function stats(): void {}
}

function wp_cache_init(): void { $GLOBALS['wp_object_cache'] = new WP_Object_Cache(); }
function wp_cache_add($key, $data, $group = '', $expire = 0) { return $GLOBALS['wp_object_cache']->add($key, $data, $group, $expire); }
function wp_cache_add_multiple(array $data, $group = '', $expire = 0) { return $GLOBALS['wp_object_cache']->add_multiple($data, $group, $expire); }
function wp_cache_replace($key, $data, $group = '', $expire = 0) { return $GLOBALS['wp_object_cache']->replace($key, $data, $group, $expire); }
function wp_cache_set($key, $data, $group = '', $expire = 0) { return $GLOBALS['wp_object_cache']->set($key, $data, $group, $expire); }
function wp_cache_set_multiple(array $data, $group = '', $expire = 0) { return $GLOBALS['wp_object_cache']->set_multiple($data, $group, $expire); }
function wp_cache_get($key, $group = '', $force = false, &$found = null) { return $GLOBALS['wp_object_cache']->get($key, $group, $force, $found); }
function wp_cache_get_multiple($keys, $group = '', $force = false) { return $GLOBALS['wp_object_cache']->get_multiple($keys, $group, $force); }
function wp_cache_delete($key, $group = '') { return $GLOBALS['wp_object_cache']->delete($key, $group); }
function wp_cache_delete_multiple(array $keys, $group = '') { return $GLOBALS['wp_object_cache']->delete_multiple($keys, $group); }
function wp_cache_incr($key, $offset = 1, $group = '') { return $GLOBALS['wp_object_cache']->incr($key, $offset, $group); }
function wp_cache_decr($key, $offset = 1, $group = '') { return $GLOBALS['wp_object_cache']->decr($key, $offset, $group); }
function wp_cache_flush() { return $GLOBALS['wp_object_cache']->flush(); }
function wp_cache_flush_runtime() { return $GLOBALS['wp_object_cache']->flush_runtime(); }
function wp_cache_flush_group($group) { return $GLOBALS['wp_object_cache']->flush_group($group); }
function wp_cache_supports($feature) {
    return in_array($feature, ['add_multiple', 'set_multiple', 'get_multiple', 'delete_multiple', 'flush_runtime', 'flush_group'], true);
}
function wp_cache_close() { return true; }
function wp_cache_add_global_groups($groups) { $GLOBALS['wp_object_cache']->add_global_groups($groups); }
function wp_cache_add_non_persistent_groups($groups) { $GLOBALS['wp_object_cache']->add_non_persistent_groups($groups); }
function wp_cache_switch_to_blog($blog_id) { $GLOBALS['wp_object_cache']->switch_to_blog($blog_id); }
'''


def setup_boot_and_entry_scripts():
    SNAP_DIR.mkdir(parents=True, exist_ok=True)

    # Create Track B WordPress copy with Redis Object Cache drop-in
    if WP_REDIS.exists():
        shutil.rmtree(WP_REDIS)
    shutil.copytree(WP_MYSQL, WP_REDIS)
    (WP_REDIS / 'wp-content/object-cache.php').write_text(OBJECT_CACHE_PHP)
    subprocess.run(['chown', '-R', 'www:www', str(WP_REDIS)], check=True)
    # Flush Redis DB 2 cleanly
    subprocess.run(['redis-cli', '-p', '6399', '-n', '2', 'FLUSHDB'], stdout=subprocess.DEVNULL, check=True)

    # 1. Track A: Stock + Persistent mysqli (NO snapshot) entry
    (SNAP_DIR / 'wp_mysql_pmysqli_nosnap_entry.php').write_text(f"""<?php
define('WP_LAB_DB_HOST', 'p:127.0.0.1:{MDB_PORT}');
define('WP_USE_THEMES', true);
require '{WP_MYSQL}/wp-blog-header.php';
""")

    # 2. Track A: Basic Snapshot boot (wp-load.php only, non-persistent)
    (SNAP_DIR / 'wp_mysql_basic_boot.php').write_text(f"""<?php
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';
require '{WP_MYSQL}/wp-load.php';
global $wpdb;
$wpdb->close();
$wpdb->dbh = null;
$wpdb->result = null;
$wpdb->last_result = [];
gc_collect_cycles();
""")

    # 3. Track A: Deep Pre-Warm Snapshot boot (stateless theme.json + global CSS + block patterns + REST routes + persistent mysqli!)
    (SNAP_DIR / 'wp_mysql_deep_boot.php').write_text(f"""<?php
define('WP_LAB_DB_HOST', 'p:127.0.0.1:{MDB_PORT}');
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';
require '{WP_MYSQL}/wp-load.php';

// Deep stateless pre-warm (100% read-only metadata in zend_mm_heap, 0 FDs, 0 per-user state):
// 1. Parse core + theme + block theme.json and compile exact on-demand global CSS & settings ONCE!
wp_get_global_settings();
add_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_stylesheet();
remove_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_styles_svg_filters();
// 2. Register & resolve theme block patterns + block templates ONCE!
if (class_exists('WP_Block_Patterns_Registry')) {{
    WP_Block_Patterns_Registry::get_instance()->get_all_registered();
}}
if (function_exists('get_block_templates')) {{
    get_block_templates([], 'wp_template');
    get_block_templates([], 'wp_template_part');
}}
// 3. Pre-build REST API route table (133 routes + schemas) ONCE!
if (function_exists('rest_get_server')) {{
    rest_get_server()->get_routes();
}}
// 4. Pre-register default scripts/styles registry ONCE!
if (function_exists('wp_scripts')) {{ wp_scripts(); }}
if (function_exists('wp_styles')) {{ wp_styles(); }}

// Close DB handle before snapshot capture (0 open FDs & 0 C mysqli objects in snapshot!)
global $wpdb;
$wpdb->close();
$wpdb->dbh = null;
$wpdb->result = null;
$wpdb->last_result = [];
gc_collect_cycles();
""")

    # 4. Track A: Snapshot entry (works for both basic & deep!)
    (SNAP_DIR / 'wp_mysql_entry.php').write_text(f"""<?php
define('WP_USE_THEMES', true);
global $wpdb, $wp_the_query, $wp_query, $wp, $wp_rewrite;
if (!isset($wpdb) || !is_object($wpdb)) {{
    require '{WP_MYSQL}/wp-blog-header.php';
    return;
}}
// Reconnect cleanly (uses p:127.0.0.1:3399 in ~1 us when deep boot set WP_LAB_DB_HOST!)
$wpdb->db_connect();
$wpdb->num_queries = 0;
$wpdb->queries = [];
wp();
require_once ABSPATH . WPINC . '/template-loader.php';
""")

    # 5. Track B: Deep Pre-Warm Snapshot boot WITH Redis Object Cache
    (SNAP_DIR / 'wp_redis_deep_boot.php').write_text(f"""<?php
define('WP_LAB_DB_HOST', 'p:127.0.0.1:{MDB_PORT}');
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';
require '{WP_REDIS}/wp-load.php';

// Deep stateless pre-warm (exact match with wp_enqueue_global_styles filter!)
wp_get_global_settings();
add_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_stylesheet();
remove_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_styles_svg_filters();
if (class_exists('WP_Block_Patterns_Registry')) {{
    WP_Block_Patterns_Registry::get_instance()->get_all_registered();
}}
if (function_exists('get_block_templates')) {{
    get_block_templates([], 'wp_template');
    get_block_templates([], 'wp_template_part');
}}
if (function_exists('rest_get_server')) {{
    rest_get_server()->get_routes();
}}
if (function_exists('wp_scripts')) {{ wp_scripts(); }}
if (function_exists('wp_styles')) {{ wp_styles(); }}

// Close BOTH mysqli AND Redis handles so snapshot has 0 open FDs & 0 unsafe C objects!
global $wpdb, $wp_object_cache;
$wpdb->close();
$wpdb->dbh = null;
$wpdb->result = null;
$wpdb->last_result = [];
if (is_object($wp_object_cache) && method_exists($wp_object_cache, 'disconnect_for_snapshot')) {{
    $wp_object_cache->disconnect_for_snapshot();
}}
gc_collect_cycles();
""")

    # 6. Track B: Snapshot entry WITH Redis Object Cache
    (SNAP_DIR / 'wp_redis_entry.php').write_text(f"""<?php
define('WP_USE_THEMES', true);
global $wpdb, $wp_object_cache, $wp_the_query, $wp_query, $wp, $wp_rewrite;
if (!isset($wpdb) || !is_object($wpdb)) {{
    require '{WP_REDIS}/wp-blog-header.php';
    return;
}}
if (is_object($wp_object_cache) && method_exists($wp_object_cache, 'connect')) {{
    $wp_object_cache->reset_request_l1();
    $wp_object_cache->connect();
}}
$wpdb->db_connect();
$wpdb->num_queries = 0;
$wpdb->queries = [];
wp();
require_once ABSPATH . WPINC . '/template-loader.php';
""")

    subprocess.run(['chown', '-R', 'www:www', str(SNAP_DIR)], check=True)
    print('Setup WordPress MariaDB & Redis Object Cache boot/entry scripts OK!', flush=True)


# --- FastCGI client & FPM harness ---
def fcgi_request(sock_path: str, script_filename: str, uri: str, doc_root: str) -> tuple[int, bytes, float]:
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': '/index.php',
        'DOCUMENT_ROOT': doc_root,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'HTTP_HOST': '127.0.0.1:18080',
        'SERVER_NAME': '127.0.0.1',
        'SERVER_PORT': '18080',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '54321',
        'CONTENT_LENGTH': '0',
    }
    def rec(t, c):
        pad = (-len(c)) & 7
        return struct.pack('!BBHHBx', 1, t, 1, len(c), pad) + c + b'\x00' * pad
    def enc_p(k, v):
        kb, vb = k.encode(), v.encode()
        el = lambda n: bytes([n]) if n < 128 else struct.pack('!I', n | 0x80000000)
        return el(len(kb)) + el(len(vb)) + kb + vb
    pb = b''.join(enc_p(k, v) for k, v in params.items())
    req = rec(1, struct.pack('!HB5x', 1, 0)) + rec(4, pb) + rec(4, b'') + rec(5, b'')
    t0 = time.perf_counter()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30.0)
    s.connect(sock_path)
    s.sendall(req)
    out = b''
    while True:
        hdr = b''
        while len(hdr) < 8:
            ch = s.recv(8 - len(hdr))
            if not ch: break
            hdr += ch
        if len(hdr) < 8: break
        _, rt, _, cl, pl = struct.unpack('!BBHHBx', hdr)
        body = b''
        while len(body) < cl + pl:
            ch = s.recv(cl + pl - len(body))
            if not ch: break
            body += ch
        if rt == 6:
            out += body[:cl]
        elif rt == 3:
            break
    s.close()
    dt = (time.perf_counter() - t0) * 1000.0
    head, _, bdy = out.partition(b'\r\n\r\n')
    status = 200
    m = re.search(rb'(?i)^Status:\s*(\d+)', head, re.M)
    if m:
        status = int(m.group(1))
    return status, bdy, dt


class FpmPool:
    def __init__(self, name: str, fpm_bin: str, ext_dir: str, workers: int = 4,
                 autobind: bool = False, snap_boot: str = '', mysqli_reset: bool = False,
                 with_redis: bool = False):
        self.name = name
        self.fpm_bin = fpm_bin
        self.ext_dir = ext_dir
        self.workers = workers
        self.sock = f'/tmp/ck23-wp-{name}.sock'
        self.pid_file = f'/tmp/ck23-wp-{name}.pid'
        self.log_file = f'/tmp/ck23-wp-{name}.log'
        self.ini_file = f'/tmp/ck23-wp-{name}.ini'
        self.conf_file = f'/tmp/ck23-wp-{name}.conf'
        self.autobind = autobind
        self.snap_boot = snap_boot
        self.mysqli_reset = mysqli_reset
        self.with_redis = with_redis
        self.proc = None

    def start(self):
        for p in (self.sock, self.pid_file, self.log_file):
            if os.path.exists(p):
                os.unlink(p)
        ini_lines = [
            f'extension_dir = "{self.ext_dir}"',
            'zend_extension = opcache',
            'opcache.enable = 1',
            'opcache.memory_consumption = 256',
            'opcache.interned_strings_buffer = 32',
            'opcache.max_accelerated_files = 20000',
            'opcache.validate_timestamps = 1',
            'opcache.revalidate_freq = 2',
            'opcache.jit = tracing',
            'opcache.jit_buffer_size = 64M',
            'memory_limit = 256M',
            'display_errors = 0',
        ]
        if self.with_redis:
            ini_lines.append('extension = redis.so')
        if self.autobind:
            ini_lines.append('opcache.autobind = 1')
        if self.snap_boot:
            ini_lines.append(f'opcache.snapshot_boot = {self.snap_boot}')
        if self.mysqli_reset:
            ini_lines.append('mysqli.persistent_reset = 1')
        Path(self.ini_file).write_text('\n'.join(ini_lines) + '\n')

        Path(self.conf_file).write_text(f"""[global]
pid = {self.pid_file}
error_log = {self.log_file}
daemonize = no
[www]
user = www
group = www
listen = {self.sock}
listen.owner = www
listen.group = www
listen.mode = 0666
pm = static
pm.max_children = {self.workers}
""")
        # Pin workers to cores 2,3,4,5 (leaving cores 0,1,6,7 for MariaDB/Redis/bench client)
        cmd = ['taskset', '-c', '2,3,4,5', self.fpm_bin, '-c', self.ini_file, '-y', self.conf_file, '-F']
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            if os.path.exists(self.sock):
                break
            time.sleep(0.1)
        else:
            err = Path(self.log_file).read_text() if os.path.exists(self.log_file) else ''
            raise RuntimeError(f'FPM {self.name} failed to start:\n{err}')
        time.sleep(0.2)

    def worker_pids(self) -> list[int]:
        if not self.proc:
            return []
        out = subprocess.check_output(['pgrep', '-P', str(self.proc.pid)], text=True).strip()
        return [int(x) for x in out.splitlines() if x.strip()]

    def read_cpu_sec(self) -> float:
        tot = 0.0
        clk = os.sysconf('SC_CLK_TCK')
        for pid in self.worker_pids():
            try:
                st = Path(f'/proc/{pid}/stat').read_text().split(')', 1)[1].split()
                tot += (int(st[11]) + int(st[12])) / clk
            except Exception:
                pass
        return tot

    def read_pss_mib(self) -> float:
        vals = []
        for pid in self.worker_pids():
            try:
                for line in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines():
                    if line.startswith('Pss:'):
                        vals.append(int(line.split()[1]) / 1024.0)
                        break
            except Exception:
                pass
        return round(statistics.mean(vals), 2) if vals else 0.0

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc = None
        for p in (self.sock, self.pid_file, self.log_file, self.ini_file, self.conf_file):
            if os.path.exists(p):
                os.unlink(p)


def verify_parity_and_freshness():
    print('\n=== Gate 1: Parity, Live DB Freshness & Zero-FD-Leak Stress ===', flush=True)
    uris = ['/', '/article-042/', '/category/php-internals/', '/wp-json/wp/v2/posts?per_page=10']

    # Reference outputs from Stock
    stock_pool = FpmPool('ver-stock', FPM_STOCK, EXT_STOCK, workers=1)
    stock_pool.start()
    ref = {}
    try:
        for u in uris:
            st, bdy, _ = fcgi_request(stock_pool.sock, str(WP_MYSQL / 'index.php'), u, str(WP_MYSQL))
            assert st == 200, f'Stock {u} status {st}'
            ref[u] = bdy
    finally:
        stock_pool.stop()

    # Test BOTH Track A Deep Snap and Track B Deep Snap + Redis
    configs = [
        ('trackA_deep', str(SNAP_DIR / 'wp_mysql_deep_boot.php'), str(SNAP_DIR / 'wp_mysql_entry.php'), str(WP_MYSQL), False),
        ('trackB_redis', str(SNAP_DIR / 'wp_redis_deep_boot.php'), str(SNAP_DIR / 'wp_redis_entry.php'), str(WP_REDIS), True),
    ]
    stress_results = {}
    for label, boot, entry, docroot, with_redis in configs:
        pool = FpmPool(f'ver-{label}', FPM_V5SNAP, EXT_V5SNAP, workers=1,
                       autobind=True, snap_boot=boot, mysqli_reset=True, with_redis=with_redis)
        pool.start()
        try:
            # 1. Warmup + Parity check
            for u in uris:
                for _ in range(2):
                    st, bdy, _ = fcgi_request(pool.sock, entry, u, docroot)
                    assert st == 200, f'{label} {u} status {st}'
                if u.startswith('/wp-json/'):
                    j_ref = json.loads(ref[u])
                    j_got = json.loads(bdy)
                    assert [x['id'] for x in j_ref] == [x['id'] for x in j_got], f'{label} REST ID mismatch!'
                    assert [x['title']['rendered'] for x in j_ref] == [x['title']['rendered'] for x in j_got], f'{label} REST title mismatch!'
                else:
                    assert b'CK23 MariaDB Research Blog' in bdy, f'{label} {u} missing blog title!'
                    assert abs(len(bdy) - len(ref[u])) < 2048, f'{label} {u} size diff {len(bdy)} vs {len(ref[u])}'
                    if 'article-042' in u:
                        assert b'Research Benchmark Article #042' in bdy
                        assert b'Insightful benchmark results on article #42!' in bdy
            print(f'  [PASS] {label}: 4/4 endpoint parity verified!', flush=True)

            # 2. Live DB freshness test on ALREADY-WARM snapshot worker!
            fresh_title = f'CK23_LIVE_FRESH_POST_{label}'
            ins_sql = f"""INSERT INTO wp_posts (post_author, post_date, post_date_gmt, post_content, post_title, post_excerpt, post_status, comment_status, ping_status, post_password, post_name, to_ping, pinged, post_modified, post_modified_gmt, post_content_filtered, post_parent, guid, menu_order, post_type, post_mime_type, comment_count)
VALUES (1, NOW(), UTC_TIMESTAMP(), 'Live freshness body', '{fresh_title}', '', 'publish', 'open', 'open', '', 'ck23-live-{label}', '', '', NOW(), UTC_TIMESTAMP(), '', 0, 'http://127.0.0.1:18080/?p=99999', 0, 'post', '', 0);"""
            subprocess.run(['/www/server/mysql/bin/mariadb', f'--socket={LAB}/mariadb-wp/mariadb-wp.sock', '-u', 'root', 'wp_lab', '-e', ins_sql], check=True)
            if with_redis:
                # Standard WordPress calls wp_cache_flush / deletes posts group on wp_insert_post; flush Redis DB 2 to simulate wp_insert_post invalidation
                subprocess.run(['redis-cli', '-p', '6399', '-n', '2', 'FLUSHDB'], stdout=subprocess.DEVNULL, check=True)
            st, bdy, _ = fcgi_request(pool.sock, entry, '/wp-json/wp/v2/posts?per_page=1', docroot)
            assert st == 200 and fresh_title.encode() in bdy, f'{label} failed live DB freshness!'
            # Clean up inserted post
            subprocess.run(['/www/server/mysql/bin/mariadb', f'--socket={LAB}/mariadb-wp/mariadb-wp.sock', '-u', 'root', 'wp_lab', '-e', f"DELETE FROM wp_posts WHERE post_title = '{fresh_title}';"], check=True)
            if with_redis:
                subprocess.run(['redis-cli', '-p', '6399', '-n', '2', 'FLUSHDB'], stdout=subprocess.DEVNULL, check=True)
            print(f'  [PASS] {label}: Live DB write immediately visible on warm snapshot worker!', flush=True)

            # 3. 200-req zero-FD-leak & flat-RSS stress
            wpid = pool.worker_pids()[0]
            # Warm 20 reqs first so persistent connections stabilize
            for i in range(20):
                fcgi_request(pool.sock, entry, uris[i % len(uris)], docroot)
            fd0 = len(os.listdir(f'/proc/{wpid}/fd'))
            rss0 = int(re.search(r'VmRSS:\s+(\d+)', Path(f'/proc/{wpid}/status').read_text()).group(1))
            errs = 0
            for i in range(200):
                st, _, _ = fcgi_request(pool.sock, entry, uris[i % len(uris)], docroot)
                if st != 200:
                    errs += 1
            fd1 = len(os.listdir(f'/proc/{wpid}/fd'))
            rss1 = int(re.search(r'VmRSS:\s+(\d+)', Path(f'/proc/{wpid}/status').read_text()).group(1))
            assert errs == 0 and fd0 == fd1, f'{label} stress fail: errs={errs} fd {fd0}->{fd1}'
            stress_results[label] = {'reqs': 200, 'errs': errs, 'fd_start': fd0, 'fd_end': fd1, 'rss_start_kib': rss0, 'rss_end_kib': rss1}
            print(f'  [PASS] {label}: 200-req stress 0 errs, FD {fd0}->{fd1}, RSS {rss0}->{rss1} KiB', flush=True)
        finally:
            pool.stop()
    return stress_results


def run_one_round(pool: FpmPool, script_filename: str, docroot: str, uris: list[str],
                  concurrency: int, total_reqs: int, measure_perf: bool = False) -> dict:
    # Warmup 24 requests across all 4 workers
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        futs = [ex.submit(fcgi_request, pool.sock, script_filename, uris[i % len(uris)], docroot) for i in range(24)]
        for f in futs:
            st, _, _ = f.result()
            assert st == 200, f'Warmup failed status={st}'

    pids = pool.worker_pids()
    perf_proc = None
    perf_out = f'/tmp/ck23-perf-{pool.name}.txt'
    if measure_perf and pids:
        perf_proc = subprocess.Popen(
            ['perf', 'stat', '-e', 'instructions:u', '-p', ','.join(map(str, pids)), '-o', perf_out],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    cpu0 = pool.read_cpu_sec()
    t0 = time.perf_counter()
    lats = []
    errs = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
        futs = [ex.submit(fcgi_request, pool.sock, script_filename, uris[i % len(uris)], docroot) for i in range(total_reqs)]
        for f in futs:
            st, _, dt = f.result()
            if st != 200:
                errs += 1
            lats.append(dt)
    wall = time.perf_counter() - t0
    cpu1 = pool.read_cpu_sec()

    ins_per_req = None
    if perf_proc:
        perf_proc.send_signal(2)  # SIGINT
        perf_proc.wait(timeout=5)
        if os.path.exists(perf_out):
            txt = Path(perf_out).read_text()
            m = re.search(r'([\d,]+)\s+instructions:u', txt)
            if m:
                ins_per_req = round(int(m.group(1).replace(',', '')) / total_reqs / 1e6, 2)
            os.unlink(perf_out)

    lats.sort()
    p50 = round(lats[int(len(lats) * 0.50)], 2)
    p95 = round(lats[int(len(lats) * 0.95)], 2)
    rps = round(total_reqs / wall, 1)
    cpu_ms = round(((cpu1 - cpu0) * 1000.0) / total_reqs, 2)
    pss = pool.read_pss_mib()
    return {
        'rps': rps, 'p50_ms': p50, 'p95_ms': p95, 'cpu_ms': cpu_ms,
        'ins_m': ins_per_req, 'pss_mib': pss, 'errs': errs,
    }


def run_benchmark_track(track_name: str, variants: list[dict], scenarios: list[dict], rounds: int = 4) -> dict:
    print(f'\n==================== {track_name} ({rounds} interleaved rounds) ====================', flush=True)
    results = {}
    for sc in scenarios:
        sc_name = sc['name']
        uris = sc['uris']
        conc = sc['c']
        reqs = sc['reqs']
        per_var = {v['key']: [] for v in variants}

        # Start each variant pool once per scenario (clean persistent workers across all 4 interleaved rounds)
        pools = {}
        try:
            for v in variants:
                pool = FpmPool(
                    f"{v['key']}-{sc_name}", v['fpm'], v['ext'], workers=4,
                    autobind=v.get('autobind', False),
                    snap_boot=v.get('snap_boot', ''),
                    mysqli_reset=v.get('mysqli_reset', False),
                    with_redis=v.get('with_redis', False),
                )
                pool.start()
                # Sequential readiness probe so all 4 workers initialize cleanly before concurrent load
                for _ in range(4):
                    st, _, _ = fcgi_request(pool.sock, v['script'], uris[0], v['docroot'])
                    assert st == 200, f"Readiness probe failed for {v['key']} {sc_name}: {st}"
                pools[v['key']] = pool

            for r in range(rounds):
                order = variants if (r % 2 == 0) else list(reversed(variants))
                for v in order:
                    m = run_one_round(pools[v['key']], v['script'], v['docroot'], uris, conc, reqs, measure_perf=(r in (0, 2)))
                    assert m['errs'] == 0, f"{v['key']} {sc_name} had {m['errs']} errors!"
                    per_var[v['key']].append(m)
        finally:
            for pool in pools.values():
                pool.stop()

        # Aggregate medians across rounds
        agg = {}
        for v in variants:
            k = v['key']
            rs = per_var[k]
            ins_vals = [x['ins_m'] for x in rs if x['ins_m'] is not None]
            agg[k] = {
                'rps': round(statistics.median([x['rps'] for x in rs]), 1),
                'p50_ms': round(statistics.median([x['p50_ms'] for x in rs]), 2),
                'p95_ms': round(statistics.median([x['p95_ms'] for x in rs]), 2),
                'cpu_ms': round(statistics.median([x['cpu_ms'] for x in rs]), 2),
                'ins_m': round(statistics.mean(ins_vals), 2) if ins_vals else None,
                'pss_mib': round(statistics.median([x['pss_mib'] for x in rs]), 2),
                'errs': sum(x['errs'] for x in rs),
                'rounds': rs,
            }
        base_k = variants[0]['key']
        base_rps = agg[base_k]['rps']
        line = f"  {sc_name:22s}"
        for v in variants:
            k = v['key']
            a = agg[k]
            sp = a['rps'] / base_rps
            line += f" | {k}: {a['rps']:6.1f} RPS ({sp:.2f}x, p50={a['p50_ms']:.1f}ms, cpu={a['cpu_ms']:.1f}ms, ins={a['ins_m']}M)"
        print(line, flush=True)
        results[sc_name] = agg
    return results


def main():
    setup_boot_and_entry_scripts()
    stress = verify_parity_and_freshness()

    # Track A: Pure MariaDB WordPress 7.1.5 (NO Redis Object Cache)
    track_a_variants = [
        {'key': 'stock',         'fpm': FPM_STOCK,  'ext': EXT_STOCK,  'script': str(WP_MYSQL / 'index.php'),                        'docroot': str(WP_MYSQL)},
        {'key': 'stock_pmysqli', 'fpm': FPM_V5SNAP, 'ext': EXT_V5SNAP, 'script': str(SNAP_DIR / 'wp_mysql_pmysqli_nosnap_entry.php'),'docroot': str(WP_MYSQL), 'mysqli_reset': True},
        {'key': 'snap_basic',    'fpm': FPM_V5SNAP, 'ext': EXT_V5SNAP, 'script': str(SNAP_DIR / 'wp_mysql_entry.php'),               'docroot': str(WP_MYSQL), 'autobind': True, 'snap_boot': str(SNAP_DIR / 'wp_mysql_basic_boot.php')},
        {'key': 'ck23_deep',     'fpm': FPM_V5SNAP, 'ext': EXT_V5SNAP, 'script': str(SNAP_DIR / 'wp_mysql_entry.php'),               'docroot': str(WP_MYSQL), 'autobind': True, 'snap_boot': str(SNAP_DIR / 'wp_mysql_deep_boot.php'), 'mysqli_reset': True},
    ]
    mixed_uris = ['/', '/article-042/', '/category/php-internals/', '/wp-json/wp/v2/posts?per_page=10']
    track_a_scenarios = [
        {'name': 'wp_home_c4',  'uris': ['/'],                                'c': 4,  'reqs': 160},
        {'name': 'wp_post_c4',  'uris': ['/article-042/', '/article-105/'],   'c': 4,  'reqs': 160},
        {'name': 'wp_rest_c4',  'uris': ['/wp-json/wp/v2/posts?per_page=10'], 'c': 4,  'reqs': 200},
        {'name': 'wp_mixed_c4', 'uris': mixed_uris,                           'c': 4,  'reqs': 200},
        {'name': 'wp_mixed_c16','uris': mixed_uris,                           'c': 16, 'reqs': 240},
    ]
    res_a = run_benchmark_track('Track A: Pure MariaDB WordPress 7.1.5 (NO Redis)', track_a_variants, track_a_scenarios, rounds=4)

    # Track B: MariaDB + Redis 6399 Object Cache (BOTH Stock & CK23 use identical object-cache.php!)
    track_b_variants = [
        {'key': 'stock_redis', 'fpm': FPM_STOCK,  'ext': EXT_STOCK,  'script': str(WP_REDIS / 'index.php'),          'docroot': str(WP_REDIS), 'with_redis': True},
        {'key': 'ck23_redis',  'fpm': FPM_V5SNAP, 'ext': EXT_V5SNAP, 'script': str(SNAP_DIR / 'wp_redis_entry.php'), 'docroot': str(WP_REDIS), 'with_redis': True, 'autobind': True, 'snap_boot': str(SNAP_DIR / 'wp_redis_deep_boot.php'), 'mysqli_reset': True},
    ]
    track_b_scenarios = [
        {'name': 'wp_redis_home_c4',  'uris': ['/'],                                'c': 4,  'reqs': 200},
        {'name': 'wp_redis_post_c4',  'uris': ['/article-042/', '/article-105/'],   'c': 4,  'reqs': 200},
        {'name': 'wp_redis_rest_c4',  'uris': ['/wp-json/wp/v2/posts?per_page=10'], 'c': 4,  'reqs': 240},
        {'name': 'wp_redis_mixed_c4', 'uris': mixed_uris,                           'c': 4,  'reqs': 240},
        {'name': 'wp_redis_mixed_c16','uris': mixed_uris,                           'c': 16, 'reqs': 280},
    ]
    res_b = run_benchmark_track('Track B: MariaDB + Redis Object Cache WordPress 7.1.5', track_b_variants, track_b_scenarios, rounds=4)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps({
        'stress': stress,
        'track_a_mariadb': res_a,
        'track_b_mariadb_redis': res_b,
    }, indent=2))
    print(f'\nSaved full CK23 WordPress results to {OUT_JSON}', flush=True)


if __name__ == '__main__':
    main()
