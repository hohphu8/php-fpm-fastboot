<?php
/**
 * Generic Laravel Pre-Booted Request Snapshot Boot Script (php84-unified-v5).
 * Executed ONCE per FPM worker before capturing clean zend_mm_heap snapshot.
 */
$appRoot = getenv('SNAPSHOT_APP_ROOT') ?: '__APP_ROOT__';
define('LARAVEL_START', microtime(true));
require $appRoot . '/vendor/autoload.php';

/** @var \Illuminate\Foundation\Application $app */
$app = require $appRoot . '/bootstrap/app.php';
$kernel = $app->make(\Illuminate\Contracts\Http\Kernel::class);
$kernel->bootstrap();

// Enable safe persistent PDO (protected by pdo_mysql.persistent_reset=1 COM_RESET_CONNECTION)
$cfg = $app->make('config');
$defaultConn = $cfg->get('database.default', 'mysql');
if ($defaultConn === 'mysql' || $defaultConn === 'mariadb') {
    $opts = (array) $cfg->get("database.connections.$defaultConn.options", []);
    $opts[PDO::ATTR_PERSISTENT] = true;
    $cfg->set("database.connections.$defaultConn.options", $opts);
}

// Pre-warm stateless container singletons (zero open sockets / zero per-user state)
foreach (['router', 'url', 'view', 'blade.compiler', 'validator', 'translator', 'hash', 'encrypter', 'cookie', 'events', 'db'] as $svc) {
    try {
        if ($app->bound($svc)) {
            $app->make($svc);
        }
    } catch (\Throwable $e) {
    }
}

// Close all DB/Redis handles before snapshot capture (0 open FDs in snapshot)
try {
    if ($app->resolved('db')) {
        $app->make('db')->purge();
    }
} catch (\Throwable $e) {
}
try {
    if ($app->resolved('redis')) {
        $app->forgetInstance('redis');
    }
} catch (\Throwable $e) {
}
try {
    if ($app->resolved('log')) {
        foreach ($app->make('log')->getChannels() as $ch) {
            if (method_exists($ch, 'getLogger') && method_exists($ch->getLogger(), 'close')) {
                $ch->getLogger()->close();
            }
        }
        $app->forgetInstance('log');
    }
} catch (\Throwable $e) {
}

// Release VarDumper's default php://output stream resource so EG(regular_list) stays empty at capture
if (class_exists(\Symfony\Component\VarDumper\VarDumper::class, false)) {
    \Symfony\Component\VarDumper\VarDumper::setHandler(null);
}
foreach ([
    \Symfony\Component\VarDumper\Dumper\CliDumper::class,
    \Illuminate\Foundation\Console\CliDumper::class,
    \Symfony\Component\VarDumper\Dumper\HtmlDumper::class,
    \Illuminate\Foundation\Http\HtmlDumper::class,
] as $dumperCls) {
    if (class_exists($dumperCls, false)) {
        $dumperCls::$defaultOutput = 'php://output';
    }
}

$GLOBALS['__snap_app'] = $app;
$GLOBALS['__snap_kernel'] = $kernel;
$GLOBALS['__snap_tz'] = (string) $cfg->get('app.timezone', date_default_timezone_get());
gc_collect_cycles();
