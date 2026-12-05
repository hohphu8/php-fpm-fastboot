#!/usr/bin/env python3
r"""CK20 Lab C: Set up isolated real WordPress (latest 6.x) + official sqlite-database-integration
in `/opt/pab-lab/apps/wordpress` on CPX42, seed 250 posts + 10 categories + 150 comments,
and verify HTTP/CLI rendering & heap profile.
"""
import os
from pathlib import Path
import shutil
import subprocess

LAB = Path('/opt/pab-lab')
WP_DIR = LAB / 'apps/wordpress'
PHP_BIN = str(LAB / 'php84-stock/bin/php')
TMP = Path('/tmp/ck20-wp-dl')


def main():
    TMP.mkdir(parents=True, exist_ok=True)
    wp_tgz = TMP / 'wordpress-latest.tar.gz'
    sq_zip = TMP / 'sqlite-database-integration.zip'

    if not wp_tgz.exists():
        print('Downloading official WordPress latest ...', flush=True)
        subprocess.run(['curl', '-fsSL', '-o', str(wp_tgz), 'https://wordpress.org/latest.tar.gz'], check=True)
    if not sq_zip.exists():
        print('Downloading official sqlite-database-integration ...', flush=True)
        subprocess.run(['curl', '-fsSL', '-o', str(sq_zip), 'https://downloads.wordpress.org/plugin/sqlite-database-integration.latest-stable.zip'], check=True)

    if WP_DIR.exists():
        shutil.rmtree(WP_DIR)
    WP_DIR.parent.mkdir(parents=True, exist_ok=True)

    print('Extracting WordPress ...', flush=True)
    subprocess.run(['tar', '-xzf', str(wp_tgz), '-C', str(WP_DIR.parent)], check=True)
    # Tarball extracts to WP_DIR.parent / 'wordpress'
    assert WP_DIR.exists(), f'Expected {WP_DIR}'

    print('Installing sqlite-database-integration drop-in ...', flush=True)
    plug_dir = WP_DIR / 'wp-content/plugins'
    subprocess.run(['unzip', '-q', '-o', str(sq_zip), '-d', str(plug_dir)], check=True)
    sq_plug = plug_dir / 'sqlite-database-integration'
    db_copy = (sq_plug / 'db.copy').read_text()
    db_php = db_copy.replace('{SQLITE_IMPLEMENTATION_FOLDER_PATH}', str(sq_plug))
    db_php = db_php.replace('{SQLITE_PLUGIN}', 'sqlite-database-integration/load.php')
    (WP_DIR / 'wp-content/db.php').write_text(db_php)
    (WP_DIR / 'wp-content/database').mkdir(parents=True, exist_ok=True)

    wp_config = f"""<?php
define( 'DB_NAME', 'wordpress_lab' );
define( 'DB_USER', 'wp_lab' );
define( 'DB_PASSWORD', 'not_used_sqlite' );
define( 'DB_HOST', 'localhost' );
define( 'DB_CHARSET', 'utf8mb4' );
define( 'DB_COLLATE', '' );
define( 'DB_DIR', '{WP_DIR}/wp-content/database/' );
define( 'DB_FILE', '.ht.sqlite' );
define( 'AUTH_KEY',         'ck20-lab-auth-key-0001' );
define( 'SECURE_AUTH_KEY',  'ck20-lab-sec-auth-key-0002' );
define( 'LOGGED_IN_KEY',    'ck20-lab-logged-in-key-0003' );
define( 'NONCE_KEY',        'ck20-lab-nonce-key-0004' );
define( 'AUTH_SALT',        'ck20-lab-auth-salt-0005' );
define( 'SECURE_AUTH_SALT', 'ck20-lab-sec-auth-salt-0006' );
define( 'LOGGED_IN_SALT',   'ck20-lab-logged-in-salt-0007' );
define( 'NONCE_SALT',       'ck20-lab-nonce-salt-0008' );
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
    (WP_DIR / 'wp-config.php').write_text(wp_config)

    seed_php = f"""<?php
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
define('WP_INSTALLING', true);
require '{WP_DIR}/wp-load.php';
require_once ABSPATH . 'wp-admin/includes/upgrade.php';

$res = wp_install('CK20 Research Blog', 'admin', 'admin@example.test', true, '', 'LabPass123!@#');
echo "Installed user_id=" . $res['user_id'] . "\\n";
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
global $wp_version;
echo "Seeded 250 posts + 150 comments on WordPress $wp_version!\\n";
echo "mem_used=" . memory_get_usage(false) . " mem_real=" . memory_get_usage(true) . "\\n";
"""
    seed_file = TMP / 'seed_wp.php'
    seed_file.write_text(seed_php)
    print('Running WordPress install + seeding 250 posts ...', flush=True)
    subprocess.run([PHP_BIN, str(seed_file)], check=True)

    # Set ownership to www:www so FPM workers can read/write SQLite cleanly
    subprocess.run(['chown', '-R', 'www:www', str(WP_DIR)], check=True)

    # Quick smoke test of wp-load.php memory & internal objects
    probe_php = f"""<?php
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
require '{WP_DIR}/wp-load.php';
echo "wp-load mem_used=" . round(memory_get_usage(false)/1024) . " KiB, mem_real=" . round(memory_get_usage(true)/1024) . " KiB\\n";
echo "included_files=" . count(get_included_files()) . " classes=" . count(get_declared_classes()) . " funcs=" . count(get_defined_functions()['user']) . "\\n";
echo "wpdb class=" . get_class($wpdb) . " dbh_type=" . (is_object($wpdb->dbh) ? get_class($wpdb->dbh) : gettype($wpdb->dbh)) . "\\n";
"""
    probe_file = TMP / 'probe_wp.php'
    probe_file.write_text(probe_php)
    subprocess.run([PHP_BIN, str(probe_file)], check=True)
    print('LAB C WORDPRESS SETUP COMPLETE!', flush=True)


if __name__ == '__main__':
    main()
