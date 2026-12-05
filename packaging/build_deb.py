#!/usr/bin/env python3
r"""CK24: Build & Package Production-Ready `php84-unified-v5` (PHP 8.4.28 + Auto-Bind v5 +
Engine-Level Snapshot v2+ + Safe Persistent PDO + Safe Persistent mysqli, 0% hardcode)
with 100% extension parity with aaPanel PHP 8.4 (`gd`+jpeg/freetype/webp, `sodium`, `soap`,
`ftp`, `gettext`, `shmop`, `sysvsem`, `fileinfo`, `exif`, `intl`, `bcmath`, `mbstring`,
`pcntl`, `sockets`, `pdo_mysql`, `mysqli`, `pdo_sqlite`, `sqlite3`, `curl`, `openssl`,
`zlib`, `zip`, `opcache`+JIT, `redis`, `igbinary`, `zstd`).

Outputs:
  - Installed runtime : `/opt/php84-unified-v5`
  - Config & templates: `/etc/php84-unified-v5`
  - Systemd template  : `/etc/systemd/system/php84-unified-fpm@.service`
  - Debian package    : `/opt/pab-lab/packages/php84-unified-v5_8.4.28-1_amd64.deb`
"""
import os
import shutil
import subprocess
from pathlib import Path

LAB = Path('/opt/pab-lab')
SRC_BASE = LAB / 'src/php-8.4-base'
PATCH_FILE = Path(__file__).resolve().parent.parent / 'patches/php84/unified_stack.patch'
SRC_PKG = LAB / 'build/src-pkg-v5'
PREFIX = Path('/opt/php84-unified-v5')
ETC_DIR = Path('/etc/php84-unified-v5')
PKG_OUT_DIR = LAB / 'packages'
PKG_STAGE = LAB / 'build/deb-stage-php84-unified-v5'
AAPANEL_EXT = Path('/www/server/php/84/lib/php/extensions/no-debug-non-zts-20240924')

PHP_INI_TEMPLATE = """[PHP]
engine = On
short_open_tag = Off
expose_php = Off
max_execution_time = 60
max_input_time = 60
memory_limit = 256M
error_reporting = E_ALL & ~E_DEPRECATED & ~E_STRICT
display_errors = Off
display_startup_errors = Off
log_errors = On
post_max_size = 64M
upload_max_filesize = 64M
default_charset = "UTF-8"
date.timezone = UTC

[opcache]
zend_extension = opcache.so
opcache.enable = 1
opcache.enable_cli = 0
opcache.memory_consumption = 256
opcache.interned_strings_buffer = 32
opcache.max_accelerated_files = 20000
opcache.validate_timestamps = 1
opcache.revalidate_freq = 2
opcache.jit = tracing
opcache.jit_buffer_size = 128M
; Auto-Bind v5 (100% generic, zero Composer/framework hardcoding)
opcache.autobind = 1

[pdo_mysql]
; Safe Persistent PDO (COM_RESET_CONNECTION post-response + ~1 us poll(fd,0))
pdo_mysql.persistent_reset = 1

[mysqli]
; Safe Persistent mysqli (COM_RESET_CONNECTION post-response + ~1 us poll(fd,0))
mysqli.persistent_reset = 1

[extensions]
extension = igbinary.so
extension = zstd.so
extension = redis.so
"""

SYSTEMD_UNIT = """[Unit]
Description=PHP 8.4 Unified v5 FPM Pool (%i)
After=network.target mariadb.service mysql.service redis-server.service

[Service]
Type=simple
RuntimeDirectory=php84-unified-v5
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStart=/opt/php84-unified-v5/sbin/php-fpm --nodaemonize --fpm-config /etc/php84-unified-v5/pools/%i.conf -c /etc/php84-unified-v5/php.ini
ExecReload=/bin/kill -USR2 $MAINPID
Restart=on-failure
RestartSec=2
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
"""

LARAVEL_BOOT_TPL = r'''<?php
/**
 * Generic Laravel Pre-Booted Request Snapshot Boot Script (php84-unified-v5).
 * Executed ONCE per FPM worker before capturing clean zend_mm_heap snapshot.
 * Set env APP_ROOT=/path/to/laravel (or edit $appRoot below).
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

// Pre-warm stateless container singletons (zero open sockets / zero per-user state!)
foreach (['router', 'url', 'view', 'blade.compiler', 'validator', 'translator', 'hash', 'encrypter', 'cookie', 'events', 'db'] as $svc) {
    try {
        if ($app->bound($svc)) {
            $app->make($svc);
        }
    } catch (\Throwable $e) {
    }
}

// Ensure ZERO open DB/Redis sockets exist before snapshot capture!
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

$GLOBALS['__snap_app'] = $app;
$GLOBALS['__snap_kernel'] = $kernel;
$GLOBALS['__snap_tz'] = (string) $cfg->get('app.timezone', date_default_timezone_get());
gc_collect_cycles();
'''

LARAVEL_ENTRY_TPL = r'''<?php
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

// Restore app timezone set during boot (ext/date RINIT resets date_default_timezone to php.ini per request)
if (!empty($GLOBALS['__snap_tz'])) {
    date_default_timezone_set($GLOBALS['__snap_tz']);
}

$request = \Illuminate\Http\Request::capture();
$app->instance('request', $request);
\Illuminate\Support\Facades\Facade::clearResolvedInstance('request');

$response = $kernel->handle($request);
$response->send();
$kernel->terminate($request, $response);
'''

CTL_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
PHP=/opt/php84-unified-v5/bin/php
INI=/etc/php84-unified-v5/php.ini
case "${1:-status}" in
  version) "$PHP" -c "$INI" -v ;;
  modules) "$PHP" -c "$INI" -m ;;
  config)
    "$PHP" -c "$INI" -d opcache.enable_cli=1 -r '
      $c = opcache_get_configuration()["directives"];
      echo json_encode([
        "php" => PHP_VERSION,
        "opcache.enable" => $c["opcache.enable"],
        "opcache.autobind" => $c["opcache.autobind"],
        "opcache.snapshot_boot" => $c["opcache.snapshot_boot"],
        "pdo_mysql.persistent_reset" => ini_get("pdo_mysql.persistent_reset"),
        "mysqli.persistent_reset" => ini_get("mysqli.persistent_reset"),
      ], JSON_PRETTY_PRINT) . "\\n";'
    ;;
  *)
    echo "Usage: php84-unified-ctl {version|modules|config}"
    exit 1
    ;;
esac
"""


def main():
    # 1. Fresh copy from clean php-8.4-base + apply single unified zero-hardcode patch
    if SRC_PKG.exists():
        shutil.rmtree(SRC_PKG)
    print(f'Copying {SRC_BASE} -> {SRC_PKG} ...', flush=True)
    shutil.copytree(SRC_BASE, SRC_PKG)

    print(f'Applying unified zero-hardcode patch {PATCH_FILE.name} ...', flush=True)
    subprocess.run(['patch', '-p1', '-i', str(PATCH_FILE)], cwd=SRC_PKG, check=True)

    print('Running buildconf + configure (100% aaPanel PHP 8.4 extension parity) ...', flush=True)
    subprocess.run(['./buildconf', '--force'], cwd=SRC_PKG, stdout=subprocess.DEVNULL, check=True)

    env = os.environ.copy()
    env['CC'] = 'clang'
    env['CFLAGS'] = '-O2 -g -fno-omit-frame-pointer'
    extra_pc = '/usr/local/libsodium/lib/pkgconfig'
    env['PKG_CONFIG_PATH'] = f"{extra_pc}:{env.get('PKG_CONFIG_PATH', '')}"

    cfg = [
        './configure',
        f'--prefix={PREFIX}',
        f'--with-config-file-path={ETC_DIR}',
        f'--with-config-file-scan-dir={ETC_DIR}/conf.d',
        '--enable-fpm', '--with-fpm-user=www', '--with-fpm-group=www',
        '--enable-cli', '--disable-cgi', '--disable-phpdbg',
        '--enable-opcache', '--enable-opcache-jit',
        '--enable-gd', '--with-freetype', '--with-jpeg', '--with-webp',
        '--with-sodium=/usr/local/libsodium',
        '--enable-soap', '--enable-ftp', '--with-gettext',
        '--enable-shmop', '--enable-sysvsem',
        '--enable-mbstring', '--enable-mbregex', '--enable-intl',
        '--enable-bcmath', '--enable-exif', '--enable-pcntl',
        '--enable-sockets', '--enable-fileinfo', '--enable-phar',
        '--enable-ctype', '--enable-filter', '--enable-tokenizer',
        '--enable-dom', '--enable-xml', '--enable-simplexml',
        '--enable-xmlreader', '--enable-xmlwriter', '--enable-session',
        '--with-pdo-mysql=mysqlnd', '--with-mysqli=mysqlnd', '--enable-pdo',
        '--with-pdo-sqlite', '--with-sqlite3',
        '--with-curl', '--with-openssl', '--with-zlib', '--with-zip', '--with-iconv',
    ]
    subprocess.run(cfg, cwd=SRC_PKG, env=env, stdout=subprocess.DEVNULL, check=True)
    print('Compiling php84-unified-v5 with -j8 ...', flush=True)
    subprocess.run(['make', '-j8'], cwd=SRC_PKG, stdout=subprocess.DEVNULL, check=True)
    if PREFIX.exists():
        shutil.rmtree(PREFIX)
    subprocess.run(['make', 'install'], cwd=SRC_PKG, stdout=subprocess.DEVNULL, check=True)
    print(f'Installed runtime -> {PREFIX}', flush=True)

    # 2. Build phpredis fresh against PREFIX + copy ABI-identical igbinary.so & zstd.so
    rd_bld = LAB / 'build/phpredis-pkg-v5'
    if rd_bld.exists():
        shutil.rmtree(rd_bld)
    shutil.copytree(LAB / 'src/phpredis', rd_bld)
    subprocess.run([str(PREFIX / 'bin/phpize')], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(
        ['./configure', f'--with-php-config={PREFIX}/bin/php-config', '--enable-redis-igbinary=no'],
        cwd=rd_bld, stdout=subprocess.DEVNULL, check=True
    )
    subprocess.run(['make', '-j8'], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'install'], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)

    ext_dir = PREFIX / 'lib/php/extensions/no-debug-non-zts-20240924'
    for so in ('igbinary.so', 'zstd.so'):
        src_so = AAPANEL_EXT / so
        if src_so.exists():
            shutil.copy2(src_so, ext_dir / so)
            print(f'Bundled {so} -> {ext_dir / so}', flush=True)

    # 3. Install configs, templates, ctl helper, systemd unit
    for sub in ('conf.d', 'pools', 'apps', 'templates'):
        (ETC_DIR / sub).mkdir(parents=True, exist_ok=True)
    (ETC_DIR / 'php.ini').write_text(PHP_INI_TEMPLATE)
    (ETC_DIR / 'templates/laravel_boot.php').write_text(LARAVEL_BOOT_TPL)
    (ETC_DIR / 'templates/laravel_entry.php').write_text(LARAVEL_ENTRY_TPL)

    ctl_path = PREFIX / 'bin/php84-unified-ctl'
    ctl_path.write_text(CTL_SCRIPT)
    os.chmod(ctl_path, 0o755)

    unit_path = Path('/etc/systemd/system/php84-unified-fpm@.service')
    unit_path.write_text(SYSTEMD_UNIT)

    # 4. Verify 100% module load with 0 warnings/errors!
    mod_r = subprocess.run([str(PREFIX / 'bin/php'), '-c', str(ETC_DIR / 'php.ini'), '-m'],
                           capture_output=True, text=True, check=True)
    assert not mod_r.stderr.strip(), f'PHP module warnings:\n{mod_r.stderr}'
    mods = sorted({m.strip() for m in mod_r.stdout.splitlines() if m.strip() and not m.startswith('[')})
    print(f'Loaded {len(mods)} modules cleanly (0 warnings): {" ".join(mods)}', flush=True)

    # Compare vs aaPanel PHP 8.4 modules
    aa_r = subprocess.run(['/www/server/php/84/bin/php', '-m'], capture_output=True, text=True, check=True)
    aa_mods = {m.strip() for m in aa_r.stdout.splitlines() if m.strip() and not m.startswith('[')}
    missing = sorted(aa_mods - set(mods))
    print(f'Missing modules vs aaPanel PHP 8.4: {missing}', flush=True)
    assert not missing, f'Still missing modules: {missing}'

    cfg_out = subprocess.check_output([str(ctl_path), 'config'], text=True)
    print('Runtime config check:\n' + cfg_out, flush=True)

    # 5. Build real Debian package (.deb) via dpkg-deb!
    PKG_OUT_DIR.mkdir(parents=True, exist_ok=True)
    if PKG_STAGE.exists():
        shutil.rmtree(PKG_STAGE)
    (PKG_STAGE / 'DEBIAN').mkdir(parents=True)
    shutil.copytree(PREFIX, PKG_STAGE / 'opt/php84-unified-v5', symlinks=True)
    shutil.copytree(ETC_DIR, PKG_STAGE / 'etc/php84-unified-v5', symlinks=True)
    (PKG_STAGE / 'lib/systemd/system').mkdir(parents=True)
    (PKG_STAGE / 'lib/systemd/system/php84-unified-fpm@.service').write_text(SYSTEMD_UNIT)
    (PKG_STAGE / 'usr/local/bin').mkdir(parents=True)
    os.symlink('/opt/php84-unified-v5/bin/php84-unified-ctl', PKG_STAGE / 'usr/local/bin/php84-unified-ctl')

    # Calculate installed size in KiB
    size_kib = int(subprocess.check_output(['du', '-sk', str(PKG_STAGE)], text=True).split()[0])
    (PKG_STAGE / 'DEBIAN/control').write_text(f"""Package: php84-unified-v5
Version: 8.4.28-1
Section: php
Priority: optional
Architecture: amd64
Installed-Size: {size_kib}
Maintainer: Ho Hoang Phu <hohoangphu@slatepx.com>
Description: PHP 8.4.28 Unified v5 Runtime (Auto-Bind v5 + Snapshot v2+ + Safe Persistent PDO/mysqli)
 Drop-in side-by-side PHP 8.4.28 runtime installed under /opt/php84-unified-v5 with
 zero-hardcode Auto-Bind v5, Multi-Chunk Engine-Level Pre-Booted Request Snapshot v2+,
 Safe Persistent PDO (COM_RESET_CONNECTION), and Safe Persistent mysqli.
""")
    (PKG_STAGE / 'DEBIAN/postinst').write_text("""#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
fi
""")
    os.chmod(PKG_STAGE / 'DEBIAN/postinst', 0o755)
    (PKG_STAGE / 'DEBIAN/conffiles').write_text('/etc/php84-unified-v5/php.ini\n')

    deb_path = PKG_OUT_DIR / 'php84-unified-v5_8.4.28-1_amd64.deb'
    subprocess.run(['dpkg-deb', '--build', '--root-owner-group', str(PKG_STAGE), str(deb_path)], check=True)
    shutil.rmtree(PKG_STAGE)
    info = subprocess.check_output(['dpkg-deb', '-I', str(deb_path)], text=True)
    print(f'Built Debian package: {deb_path} ({deb_path.stat().st_size / (1024*1024):.1f} MiB)\n{info}', flush=True)
    print('PRODUCTION PACKAGE BUILD COMPLETE!', flush=True)


if __name__ == '__main__':
    main()
