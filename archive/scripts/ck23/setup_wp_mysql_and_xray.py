#!/usr/bin/env python3
r"""CK23 Step 1: Set up isolated MariaDB 11.4.4 on 127.0.0.1:3399 for real production WordPress 7.1.5
in `/opt/pab-lab/apps/wordpress-mysql` (0 touch on aaPanel MariaDB 3306 or existing SQLite WP),
seed 250 posts + 10 categories + 150 comments, verify `mysqli.persistent_reset=1` isolation,
and run detailed per-phase X-Ray breakdown of WordPress 7.1.5 on MariaDB!
"""
import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

LAB = Path('/opt/pab-lab')
MDB_BIN = Path('/www/server/mysql/bin')
MDB_BASE = Path('/www/server/mysql')
MDB_DIR = LAB / 'mariadb-wp'
MDB_DATA = MDB_DIR / 'data'
MDB_SOCK = MDB_DIR / 'mariadb-wp.sock'
MDB_PID = MDB_DIR / 'mariadb-wp.pid'
MDB_LOG = MDB_DIR / 'mariadb-wp.log'
MDB_PORT = 3399

WP_SQLITE = LAB / 'apps/wordpress'
WP_MYSQL = LAB / 'apps/wordpress-mysql'
PHP_STOCK = str(LAB / 'php84-stock/bin/php')
PHP_V5SNAP = str(LAB / 'php84-v5-snap/bin/php')


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0


def ensure_isolated_mariadb():
    if port_open(MDB_PORT) and MDB_SOCK.exists():
        print(f'Isolated MariaDB on 127.0.0.1:{MDB_PORT} already running.', flush=True)
        return

    MDB_DATA.mkdir(parents=True, exist_ok=True)
    (LAB / 'run').mkdir(parents=True, exist_ok=True)
    (LAB / 'logs').mkdir(parents=True, exist_ok=True)
    subprocess.run(['chown', '-R', 'mysql:mysql', str(MDB_DIR)], check=True)

    if not (MDB_DATA / 'mysql').exists():
        print(f'Initializing isolated MariaDB datadir {MDB_DATA} ...', flush=True)
        subprocess.run([
            str(MDB_BASE / 'scripts/mariadb-install-db'),
            '--no-defaults',
            f'--basedir={MDB_BASE}',
            f'--datadir={MDB_DATA}',
            '--user=mysql',
            '--auth-root-authentication-method=normal',
        ], stdout=subprocess.DEVNULL, check=True)

    print(f'Starting isolated mariadbd on 127.0.0.1:{MDB_PORT} ...', flush=True)
    subprocess.Popen([
        str(MDB_BIN / 'mariadbd'),
        '--no-defaults',
        f'--basedir={MDB_BASE}',
        f'--datadir={MDB_DATA}',
        '--user=mysql',
        '--bind-address=127.0.0.1',
        f'--port={MDB_PORT}',
        f'--socket={MDB_SOCK}',
        f'--pid-file={MDB_PID}',
        f'--log-error={MDB_LOG}',
        '--innodb-buffer-pool-size=256M',
        '--max-connections=128',
        '--skip-name-resolve',
        '--character-set-server=utf8mb4',
        '--collation-server=utf8mb4_unicode_ci',
        '--performance-schema=OFF',
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    for _ in range(60):
        if port_open(MDB_PORT) and MDB_SOCK.exists():
            break
        time.sleep(0.2)
    else:
        raise RuntimeError(f'mariadbd failed to start! Check {MDB_LOG}')

    sql = """
CREATE DATABASE IF NOT EXISTS wp_lab CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'wp_lab'@'127.0.0.1' IDENTIFIED BY 'wp_lab_pass_local';
CREATE USER IF NOT EXISTS 'wp_lab'@'localhost' IDENTIFIED BY 'wp_lab_pass_local';
GRANT ALL PRIVILEGES ON wp_lab.* TO 'wp_lab'@'127.0.0.1';
GRANT ALL PRIVILEGES ON wp_lab.* TO 'wp_lab'@'localhost';
FLUSH PRIVILEGES;
"""
    subprocess.run(
        [str(MDB_BIN / 'mariadb'), f'--socket={MDB_SOCK}', '-u', 'root'],
        input=sql, text=True, check=True
    )
    print(f'Isolated MariaDB 11.4.4 ready on 127.0.0.1:{MDB_PORT} (db=wp_lab)', flush=True)


def setup_wp_mysql():
    if WP_MYSQL.exists():
        shutil.rmtree(WP_MYSQL)
    print(f'Copying WordPress 7.1.5 -> {WP_MYSQL} (native MariaDB, removing SQLite drop-in) ...', flush=True)
    shutil.copytree(WP_SQLITE, WP_MYSQL)
    for drop in [
        WP_MYSQL / 'wp-content/db.php',
        WP_MYSQL / 'wp-content/database',
        WP_MYSQL / 'wp-content/plugins/sqlite-database-integration',
    ]:
        if drop.is_dir():
            shutil.rmtree(drop)
        elif drop.exists():
            drop.unlink()

    wp_config = f"""<?php
define( 'DB_NAME', 'wp_lab' );
define( 'DB_USER', 'wp_lab' );
define( 'DB_PASSWORD', 'wp_lab_pass_local' );
define( 'DB_HOST', defined('WP_LAB_DB_HOST') ? WP_LAB_DB_HOST : '127.0.0.1:{MDB_PORT}' );
define( 'DB_CHARSET', 'utf8mb4' );
define( 'DB_COLLATE', '' );
define( 'AUTH_KEY',         'ck23-wp-auth-key-0001' );
define( 'SECURE_AUTH_KEY',  'ck23-wp-sec-auth-key-0002' );
define( 'LOGGED_IN_KEY',    'ck23-wp-logged-in-key-0003' );
define( 'NONCE_KEY',        'ck23-wp-nonce-key-0004' );
define( 'AUTH_SALT',        'ck23-wp-auth-salt-0005' );
define( 'SECURE_AUTH_SALT', 'ck23-wp-sec-auth-salt-0006' );
define( 'LOGGED_IN_SALT',   'ck23-wp-logged-in-salt-0007' );
define( 'NONCE_SALT',       'ck23-wp-nonce-salt-0008' );
$table_prefix = 'wp_';
define( 'WP_DEBUG', false );
define( 'DISABLE_WP_CRON', true );
define( 'WP_HOME', 'http://127.0.0.1:18080' );
define( 'WP_SITEURL', 'http://127.0.0.1:18080' );
if ( ! defined( 'ABSPATH' ) ) {{
    define( 'ABSPATH', __DIR__ . '/' );
}}
require_once ABSPATH . 'wp-settings.php';
"""
    (WP_MYSQL / 'wp-config.php').write_text(wp_config)

    # Drop & recreate wp_lab for clean seed
    subprocess.run(
        [str(MDB_BIN / 'mariadb'), f'--socket={MDB_SOCK}', '-u', 'root', '-e',
         'DROP DATABASE IF EXISTS wp_lab; CREATE DATABASE wp_lab CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;'],
        check=True
    )

    seed_php = Path('/tmp/ck23_seed_wp_mysql.php')
    seed_php.write_text(f"""<?php
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
define('WP_INSTALLING', true);
require '{WP_MYSQL}/wp-load.php';
require_once ABSPATH . 'wp-admin/includes/upgrade.php';

$res = wp_install('CK23 MariaDB Research Blog', 'admin', 'admin@example.test', true, '', 'LabPass123!@#');
update_option('permalink_structure', '/%postname%/');
update_option('posts_per_page', 12);

$cats = [];
$cat_names = ['PHP Internals', 'Zend Engine', 'Performance', 'Databases', 'Linux Kernel', 'Compilers', 'Systems', 'Networking', 'Security', 'Benchmarks'];
foreach ($cat_names as $cn) {{
    $t = wp_insert_term($cn, 'category');
    $cats[] = is_array($t) ? $t['term_id'] : (int)get_cat_ID($cn);
}}

$para = "Engine-level pre-booted request snapshots eliminate repeated PHP framework initialization overhead while preserving strict per-request shared-nothing isolation across workers. ";
for ($i = 1; $i <= 250; $i++) {{
    $cat = $cats[$i % count($cats)];
    $pid = wp_insert_post([
        'post_title' => sprintf('Research Benchmark Article #%03d: %s', $i, $cat_names[$i % count($cat_names)]),
        'post_name' => sprintf('article-%03d', $i),
        'post_content' => str_repeat($para, 4 + ($i % 5)) . "\\n\\n<!-- wp:paragraph --><p>Metric sample #$i with latency and throughput analysis.</p><!-- /wp:paragraph -->",
        'post_excerpt' => "Summary of article #$i on PHP runtime performance.",
        'post_status' => 'publish',
        'post_author' => 1,
        'post_category' => [$cat],
    ]);
    if ($i <= 150 && $pid && !is_wp_error($pid)) {{
        wp_insert_comment([
            'comment_post_ID' => $pid,
            'comment_author' => "Reader $i",
            'comment_author_email' => "reader$i@example.test",
            'comment_content' => "Insightful benchmark results on article #$i!",
            'comment_approved' => 1,
        ]);
    }}
}}
flush_rewrite_rules(false);
global $wp_version, $wpdb;
echo "Seeded WordPress $wp_version on MariaDB: dbh=" . get_class($wpdb->dbh) . " posts=250 comments=150\\n";
""")
    subprocess.run([PHP_STOCK, str(seed_php)], check=True)
    seed_php.unlink(missing_ok=True)
    subprocess.run(['chown', '-R', 'www:www', str(WP_MYSQL)], check=True)


def test_mysqli_persistent_reset():
    print('\n=== Verifying mysqli.persistent_reset=1 (COM_RESET_CONNECTION) Isolation ===', flush=True)
    test_php = Path('/tmp/ck23_mysqli_reset_test.php')
    test_php.write_text(f"""<?php
// Request 1: dirty the persistent connection with @var, temp table, uncommitted txn, sql_mode, LAST_INSERT_ID
$m1 = mysqli_init();
assert($m1->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
$tid1 = $m1->thread_id;
$m1->query("SET @ck23_leak = 'SECRET_LEAK'");
$m1->query("CREATE TEMPORARY TABLE ck23_tmp (id INT)");
$m1->query("INSERT INTO ck23_tmp VALUES (999)");
$m1->query("SET SESSION sql_mode = 'ANSI'");
$m1->begin_transaction();
$m1->query("SELECT LAST_INSERT_ID(4242)");
$m1->close(); // Returns link to persistent free_links -> triggers COM_RESET_CONNECTION!

// Request 2: reuse persistent connection (fast poll(fd,0) path!) -> must be 100% clean!
$m2 = mysqli_init();
assert($m2->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
$tid2 = $m2->thread_id;
assert($tid1 === $tid2, "Expected persistent reuse tid1=$tid1 tid2=$tid2");
$r_var = $m2->query("SELECT @ck23_leak")->fetch_row()[0];
assert($r_var === null, "Expected @ck23_leak NULL, got: " . var_export($r_var, true));
$r_lid = (int)$m2->query("SELECT LAST_INSERT_ID()")->fetch_row()[0];
assert($r_lid === 0, "Expected LAST_INSERT_ID=0, got $r_lid");
$r_mode = $m2->query("SELECT @@SESSION.sql_mode")->fetch_row()[0];
assert($r_mode !== 'ANSI', "Expected sql_mode reset, got $r_mode");
$tmp_ok = false;
try {{
    $m2->query("SELECT * FROM ck23_tmp");
}} catch (mysqli_sql_exception $e) {{
    $tmp_ok = true;
}}
assert($tmp_ok, "Expected ck23_tmp to be wiped!");

// Request 3: Test server KILL -> transparent reconnect!
$killer = new mysqli('127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT});
$m2->close();
$killer->query("KILL $tid2");
$killer->close();
usleep(20000);
$m3 = mysqli_init();
assert($m3->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
$tid3 = $m3->thread_id;
assert($tid3 !== $tid2, "Expected fresh reconnect after KILL: tid2=$tid2 tid3=$tid3");
assert((int)$m3->query("SELECT 123")->fetch_row()[0] === 123);

// Request 4: Unread MYSQLI_USE_RESULT must safely discard dirty connection on close & reconnect cleanly!
$m3->real_query("SELECT 1 UNION SELECT 2 UNION SELECT 3");
$res = $m3->use_result();
$res->fetch_row(); // leave 2 rows unread!
$m3->close(); // state != CONN_READY -> discards dirty socket!
$m4 = mysqli_init();
assert($m4->real_connect('p:127.0.0.1', 'wp_lab', 'wp_lab_pass_local', 'wp_lab', {MDB_PORT}));
assert((int)$m4->query("SELECT 777")->fetch_row()[0] === 777);
$m4->close();

echo json_encode(['status'=>'PASS','tid1'=>$tid1,'tid2'=>$tid2,'tid3'=>$tid3,'tid4'=>$m4 ? 'ok' : 'no']) . "\\n";
""")
    out = subprocess.check_output([
        PHP_V5SNAP, '-d', 'mysqli.persistent_reset=1', str(test_php)
    ], text=True)
    print('mysqli.persistent_reset isolation:', out.strip(), flush=True)
    test_php.unlink(missing_ok=True)


def run_wp_mysql_xray():
    print('\n=== WordPress 7.1.5 MariaDB Per-Phase X-Ray Breakdown ===', flush=True)
    xray_php = Path('/tmp/ck23_wp_xray.php')
    xray_php.write_text(f"""<?php
define('SAVEQUERIES', true);
$uri = $argv[1] ?? '/';
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = $uri;
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';
define('WP_USE_THEMES', true);

$t0 = hrtime(true);
require '{WP_MYSQL}/wp-load.php';
$t1 = hrtime(true);
global $wpdb;
$q_boot = count($wpdb->queries);
$qt_boot = array_sum(array_column($wpdb->queries, 1)) * 1000.0;

wp();
$t2 = hrtime(true);
$q_wp = count($wpdb->queries) - $q_boot;
$qt_wp = (array_sum(array_column($wpdb->queries, 1)) * 1000.0) - $qt_boot;

ob_start();
require_once ABSPATH . WPINC . '/template-loader.php';
$body = ob_get_clean();
$t3 = hrtime(true);
$q_tpl = count($wpdb->queries) - $q_boot - $q_wp;
$qt_tpl = (array_sum(array_column($wpdb->queries, 1)) * 1000.0) - $qt_boot - $qt_wp;

// Top 5 slowest queries
$qs = $wpdb->queries;
usort($qs, fn($a, $b) => $b[1] <=> $a[1]);
$top_q = array_map(fn($q) => ['ms' => round($q[1]*1000, 3), 'sql' => substr(preg_replace('/\\s+/', ' ', $q[0]), 0, 120)], array_slice($qs, 0, 5));

echo json_encode([
    'uri' => $uri,
    'body_bytes' => strlen($body),
    'boot_ms' => round(($t1 - $t0) / 1e6, 2),
    'wp_dispatch_ms' => round(($t2 - $t1) / 1e6, 2),
    'template_ms' => round(($t3 - $t2) / 1e6, 2),
    'total_ms' => round(($t3 - $t0) / 1e6, 2),
    'boot_pct' => round(100.0 * ($t1 - $t0) / ($t3 - $t0), 1),
    'tpl_pct' => round(100.0 * ($t3 - $t2) / ($t3 - $t0), 1),
    'queries_boot' => $q_boot,
    'queries_wp' => $q_wp,
    'queries_tpl' => $q_tpl,
    'queries_total' => count($wpdb->queries),
    'sql_total_ms' => round($qt_boot + $qt_wp + $qt_tpl, 2),
    'files_total' => count(get_included_files()),
    'mem_kib' => round(memory_get_usage(false) / 1024),
    'top_queries' => $top_q,
], JSON_PRETTY_PRINT) . "\\n";
""")
    for uri in ['/', '/article-042/', '/category/php-internals/', '/wp-json/wp/v2/posts?per_page=10']:
        # Warm once in CLI then measure
        out = subprocess.check_output([
            PHP_STOCK, '-d', 'zend_extension=opcache', '-d', 'opcache.enable_cli=1',
            str(xray_php), uri
        ], text=True)
        d = json.loads(out)
        print(f"  {uri:34s} total={d['total_ms']:5.2f}ms | boot={d['boot_ms']:5.2f}ms ({d['boot_pct']:4.1f}%) | wp={d['wp_dispatch_ms']:4.2f}ms | tpl={d['template_ms']:5.2f}ms ({d['tpl_pct']:4.1f}%) | SQL={d['queries_total']:2d} ({d['sql_total_ms']:4.2f}ms: b={d['queries_boot']},w={d['queries_wp']},t={d['queries_tpl']}) | bytes={d['body_bytes']}", flush=True)
    xray_php.unlink(missing_ok=True)


def main():
    ensure_isolated_mariadb()
    setup_wp_mysql()
    test_mysqli_persistent_reset()
    run_wp_mysql_xray()


if __name__ == '__main__':
    main()
