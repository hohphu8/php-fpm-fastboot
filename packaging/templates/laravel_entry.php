<?php
/**
 * Generic Laravel Snapshot Entrypoint (php84-unified-v5).
 * Falls back cleanly to standard public/index.php if opcache.snapshot_boot is inactive.
 */
$appRoot = getenv('SNAPSHOT_APP_ROOT') ?: '__APP_ROOT__';
if (!isset($GLOBALS['__snap_app']) || !($GLOBALS['__snap_app'] instanceof \Illuminate\Foundation\Application)) {
    require $appRoot . '/public/index.php';
    return;
}

if (file_exists($maintenance = $appRoot . '/storage/framework/maintenance.php')) {
    require $maintenance;
}

/** @var \Illuminate\Foundation\Application $app */
$app = $GLOBALS['__snap_app'];
/** @var \Illuminate\Contracts\Http\Kernel $kernel */
$kernel = $GLOBALS['__snap_kernel'];

// Restore app timezone set during boot (ext/date RINIT resets default_timezone per request)
if (!empty($GLOBALS['__snap_tz'])) {
    date_default_timezone_set($GLOBALS['__snap_tz']);
}

$request = \Illuminate\Http\Request::capture();
$app->instance('request', $request);
\Illuminate\Support\Facades\Facade::clearResolvedInstance('request');

$response = $kernel->handle($request);
$response->send();
$kernel->terminate($request, $response);
