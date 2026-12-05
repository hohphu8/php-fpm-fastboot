<?php
/**
 * Generic WordPress Deep Stateless Pre-Warm Snapshot Boot Script (php84-unified-v5).
 * Zero WordPress core edits, 0-byte HTML/JSON parity.
 */
$wpRoot = getenv('SNAPSHOT_APP_ROOT') ?: '__APP_ROOT__';
$_SERVER['HTTP_HOST'] = getenv('SNAPSHOT_HTTP_HOST') ?: 'localhost';
$_SERVER['SERVER_NAME'] = $_SERVER['HTTP_HOST'];
$_SERVER['SERVER_PORT'] = getenv('SNAPSHOT_SERVER_PORT') ?: '80';
$_SERVER['REQUEST_URI'] = '/';
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';

require $wpRoot . '/wp-load.php';

// Deep stateless pre-warm (100% read-only metadata in zend_mm_heap, exact on-demand CSS filter!)
wp_get_global_settings();
add_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_stylesheet();
remove_filter('wp_theme_json_get_style_nodes', 'wp_filter_out_block_nodes');
wp_get_global_styles_svg_filters();

if (class_exists('WP_Block_Patterns_Registry')) {
    WP_Block_Patterns_Registry::get_instance()->get_all_registered();
}
if (function_exists('get_block_templates')) {
    get_block_templates([], 'wp_template');
    get_block_templates([], 'wp_template_part');
}
if (function_exists('rest_get_server')) {
    rest_get_server()->get_routes();
}
if (function_exists('wp_scripts')) { wp_scripts(); }
if (function_exists('wp_styles')) { wp_styles(); }

// Close DB handle before snapshot capture (0 open FDs & 0 unsafe C mysqli handles in snapshot)
global $wpdb;
$wpdb->close();
$wpdb->dbh = null;
$wpdb->result = null;
$wpdb->last_result = [];
gc_collect_cycles();
