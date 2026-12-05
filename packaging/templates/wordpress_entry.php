<?php
/**
 * Generic WordPress Snapshot Entrypoint (php84-unified-v5).
 * Falls back cleanly to standard wp-blog-header.php if opcache.snapshot_boot is inactive.
 */
$wpRoot = getenv('SNAPSHOT_APP_ROOT') ?: '__APP_ROOT__';
define('WP_USE_THEMES', true);
global $wpdb, $wp_the_query, $wp_query, $wp, $wp_rewrite;
if (!isset($wpdb) || !is_object($wpdb)) {
    require $wpRoot . '/wp-blog-header.php';
    return;
}

// Reconnect cleanly (uses p: host in ~1 us when mysqli.persistent_reset=1 is enabled!)
$wpdb->db_connect();
$wpdb->num_queries = 0;
$wpdb->queries = [];
wp();
require_once ABSPATH . WPINC . '/template-loader.php';
