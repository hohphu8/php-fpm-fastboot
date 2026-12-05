#!/usr/bin/env python3
"""CK30 Compatibility Boundary Study Harness (5 New PHP Ecosystems).

Evaluates Stock PHP 8.4.28 vs CK28 Auto-Bind v5 Standalone vs CK28 Snapshot v2+
(both Release latency + ASan+UBSan+ZEND_DEBUG safety) across:
  1. CodeIgniter 4.7.6 (custom CodeIgniter\\Autoloader + Services)
  2. CakePHP 5.4.5     (ORM + Middleware + DI Container)
  3. Yii 2.0.55        (classic Yii::autoload static autoloader + Web Application)
  4. Slim 4.16.1       (PSR-7/15 + PHP-DI Container)
  5. Drupal 11.4.14    (Enterprise CMS + Symfony/Drupal Kernel + SQLite)

Records honest compatibility outcomes: full Snapshot PASS, Auto-Bind PASS + safe
Snapshot decline/fallback (with exact decline reason), warm latency, and 0-error ASan verification.
"""
import argparse
import json
import os
import re
import shutil
import socket
import statistics
import struct
import subprocess
import tempfile
import time
from pathlib import Path

LAB = Path('/opt/pab-lab')
CK30_APPS = LAB / 'apps/ck30'
CK30_SNAP = LAB / 'snap/ck30'
FPM_STOCK = str(LAB / 'php84-stock/sbin/php-fpm')
FPM_CK28 = str(LAB / 'php84-v5-snap/sbin/php-fpm')
FPM_ASAN = str(LAB / 'php84-snap-asan/sbin/php-fpm')


def pool_user_lines() -> str:
    if os.geteuid() == 0:
        return 'user = www\ngroup = www\nlisten.owner = www\nlisten.group = www\nlisten.mode = 0666\n'
    return ''


def fcgi_call(sock_path: str, script_filename: str, uri: str, docroot: str, script_name: str = '/index.php'):
    path, _, qs = uri.partition('?')
    params = {
        'SCRIPT_FILENAME': script_filename,
        'SCRIPT_NAME': script_name,
        'DOCUMENT_ROOT': docroot,
        'REQUEST_METHOD': 'GET',
        'REQUEST_URI': uri,
        'QUERY_STRING': qs,
        'SERVER_PROTOCOL': 'HTTP/1.1',
        'GATEWAY_INTERFACE': 'CGI/1.1',
        'HTTP_HOST': 'ck30.local',
        'SERVER_NAME': 'ck30.local',
        'SERVER_PORT': '80',
        'REMOTE_ADDR': '127.0.0.1',
        'REMOTE_PORT': '55555',
        'CONTENT_LENGTH': '0',
    }
    def rec(t, c):
        pad = (-len(c)) & 7
        return struct.pack('!BBHHBx', 1, t, 1, len(c), pad) + c + b'\x00' * pad
    def enc(k, v):
        kb, vb = k.encode(), v.encode()
        el = lambda n: bytes([n]) if n < 128 else struct.pack('!I', n | 0x80000000)
        return el(len(kb)) + el(len(vb)) + kb + vb
    pb = b''.join(enc(k, v) for k, v in params.items())
    req = rec(1, struct.pack('!HB5x', 1, 0)) + rec(4, pb) + rec(4, b'') + rec(5, b'')
    t0 = time.perf_counter()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(20.0)
    s.connect(sock_path)
    s.sendall(req)
    stdout, stderr = b'', b''
    got_end, app_st, proto_st = False, -1, -1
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
        if len(body) < cl + pl: break
        payload = body[:cl]
        if rt == 6: stdout += payload
        elif rt == 7: stderr += payload
        elif rt == 3:
            got_end = True
            if len(payload) >= 5:
                app_st, proto_st = struct.unpack('!IB', payload[:5])
            break
    s.close()
    dt_ms = (time.perf_counter() - t0) * 1000.0
    head_raw, _, bdy = stdout.partition(b'\r\n\r\n')
    status = 200
    for ln in head_raw.decode('utf-8', 'replace').splitlines():
        if ln.lower().startswith('status:'):
            status = int(ln.split(':', 1)[1].strip().split()[0])
    return {
        'ok': got_end and app_st == 0 and proto_st == 0,
        'status': status,
        'body': bdy.decode('utf-8', 'replace'),
        'stderr': stderr.decode('utf-8', 'replace').strip(),
        'ms': dt_ms,
    }


def write_ck30_snap_scripts():
    CK30_SNAP.mkdir(parents=True, exist_ok=True)

    # 1. Slim 4 (PHP-DI + PSR-7/15)
    (CK30_SNAP / 'slim4_boot.php').write_text("""<?php
declare(strict_types=1);
use DI\\ContainerBuilder;
use Slim\\Factory\\AppFactory;
use App\\Application\\Settings\\SettingsInterface;

$root = '/opt/pab-lab/apps/ck30/slim4';
require $root . '/vendor/autoload.php';
$cb = new ContainerBuilder();
(require $root . '/app/settings.php')($cb);
(require $root . '/app/dependencies.php')($cb);
(require $root . '/app/repositories.php')($cb);
$container = $cb->build();
AppFactory::setContainer($container);
$app = AppFactory::create();
(require $root . '/app/middleware.php')($app);
(require $root . '/app/routes.php')($app);
$settings = $container->get(SettingsInterface::class);
$app->addRoutingMiddleware();
$app->addBodyParsingMiddleware();

$GLOBALS['__ck30_slim_app'] = $app;
$GLOBALS['__ck30_slim_settings'] = $settings;
gc_collect_cycles();
""")
    (CK30_SNAP / 'slim4_entry.php').write_text("""<?php
declare(strict_types=1);
if (!isset($GLOBALS['__ck30_slim_app'])) {
    require '/opt/pab-lab/apps/ck30/slim4/public/index.php';
    return;
}
use App\\Application\\Handlers\\HttpErrorHandler;
use App\\Application\\ResponseEmitter\\ResponseEmitter;
use Slim\\Factory\\ServerRequestCreatorFactory;

$app = $GLOBALS['__ck30_slim_app'];
$settings = $GLOBALS['__ck30_slim_settings'];
$req = ServerRequestCreatorFactory::create()->createServerRequestFromGlobals();
$eh = new HttpErrorHandler($app->getCallableResolver(), $app->getResponseFactory());
$em = $app->addErrorMiddleware($settings->get('displayErrorDetails'), $settings->get('logError'), $settings->get('logErrorDetails'));
$em->setDefaultErrorHandler($eh);
$resp = $app->handle($req);
(new ResponseEmitter())->emit($resp);
""")

    # 2. CakePHP 5 (ORM + Middleware + DI — pre-boot Application & MiddlewareQueue once)
    (CK30_SNAP / 'cakephp5_boot.php').write_text("""<?php
$root = '/opt/pab-lab/apps/ck30/cakephp5';
require $root . '/vendor/autoload.php';
$app = new App\\Application($root . '/config');
$app->bootstrap();
$app->pluginBootstrap();
$mq = $app->middleware(new Cake\\Http\\MiddlewareQueue());
$mq = $app->pluginMiddleware($mq);
$GLOBALS['__ck30_cake_app'] = $app;
$GLOBALS['__ck30_cake_mq'] = $mq;
gc_collect_cycles();
""")
    (CK30_SNAP / 'cakephp5_entry.php').write_text("""<?php
if (!isset($GLOBALS['__ck30_cake_app'])) {
    require '/opt/pab-lab/apps/ck30/cakephp5/webroot/index.php';
    return;
}
$app = $GLOBALS['__ck30_cake_app'];
$mq = $GLOBALS['__ck30_cake_mq'];
$req = Cake\\Http\\ServerRequestFactory::fromGlobals();
$resp = (new Cake\\Http\\Runner())->run($mq, $req, $app);
(new Cake\\Http\\ResponseEmitter())->emit($resp);
""")

    # 3. Yii2 (Yii::autoload + Web Application config)
    (CK30_SNAP / 'yii2_boot.php').write_text("""<?php
declare(strict_types=1);
defined('YII_DEBUG') or define('YII_DEBUG', false);
defined('YII_ENV') or define('YII_ENV', 'prod');
$root = '/opt/pab-lab/apps/ck30/yii2';
require $root . '/vendor/autoload.php';
require $root . '/vendor/yiisoft/yii2/Yii.php';
$GLOBALS['__ck30_yii_cfg'] = require $root . '/config/web.php';
class_exists(yii\\web\\Application::class);
class_exists(yii\\web\\Request::class);
class_exists(yii\\web\\Response::class);
class_exists(yii\\web\\UrlManager::class);
class_exists(yii\\web\\View::class);
gc_collect_cycles();
""")
    (CK30_SNAP / 'yii2_entry.php').write_text("""<?php
declare(strict_types=1);
$_SERVER['SCRIPT_FILENAME'] = '/opt/pab-lab/apps/ck30/yii2/web/index.php';
if (!isset($GLOBALS['__ck30_yii_cfg'])) {
    require '/opt/pab-lab/apps/ck30/yii2/web/index.php';
    return;
}
(new yii\\web\\Application($GLOBALS['__ck30_yii_cfg']))->run();
""")

    # 4. CodeIgniter 4 (Custom Autoloader + native Boot::bootWorker)
    (CK30_SNAP / 'ci4_boot.php').write_text("""<?php
$pub = '/opt/pab-lab/apps/ck30/ci4/public';
define('FCPATH', $pub . DIRECTORY_SEPARATOR);
chdir(FCPATH);
require FCPATH . '../app/Config/Paths.php';
$paths = new Config\\Paths();
require $paths->systemDirectory . '/Boot.php';
$GLOBALS['__ck30_ci4_app'] = CodeIgniter\\Boot::bootWorker($paths);
gc_collect_cycles();
""")
    (CK30_SNAP / 'ci4_entry.php').write_text("""<?php
if (!isset($GLOBALS['__ck30_ci4_app'])) {
    require '/opt/pab-lab/apps/ck30/ci4/public/index.php';
    return;
}
chdir(FCPATH);
$app = $GLOBALS['__ck30_ci4_app'];
$app->setRequest(Config\\Services::incomingrequest(null, false));
$app->setContext('web');
$app->run();
""")

    # 5. Drupal 11 (Enterprise CMS + Symfony/DrupalKernel + SQLite)
    (CK30_SNAP / 'drupal11_boot.php').write_text("""<?php
$web = '/opt/pab-lab/apps/ck30/drupal11/web';
chdir($web);
$autoloader = require $web . '/autoload.php';
$req = Symfony\\Component\\HttpFoundation\\Request::create('/');
$kernel = Drupal\\Core\\DrupalKernel::createFromRequest($req, $autoloader, 'prod');
$kernel->boot();
$kernel->preHandle($req);
if (class_exists(Drupal\\Core\\Database\\Database::class, false)) {
    Drupal\\Core\\Database\\Database::closeConnection();
}
$GLOBALS['__ck30_drupal_kernel'] = $kernel;
$GLOBALS['__ck30_drupal_autoloader'] = $autoloader;
gc_collect_cycles();
""")
    (CK30_SNAP / 'drupal11_entry.php').write_text("""<?php
$web = '/opt/pab-lab/apps/ck30/drupal11/web';
chdir($web);
if (!isset($GLOBALS['__ck30_drupal_kernel'])) {
    $autoloader = require $web . '/autoload.php';
    $kernel = new Drupal\\Core\\DrupalKernel('prod', $autoloader);
    $request = Symfony\\Component\\HttpFoundation\\Request::createFromGlobals();
    $response = $kernel->handle($request);
    $response->send();
    $kernel->terminate($request, $response);
    return;
}
$kernel = $GLOBALS['__ck30_drupal_kernel'];
$request = Symfony\\Component\\HttpFoundation\\Request::createFromGlobals();
$response = $kernel->handle($request);
$response->send();
$kernel->terminate($request, $response);
""")

    os.system(f'chown -R www:www {CK30_SNAP}')


def normalize_body(s: str) -> str:
    # Strip dynamic timing / memory footprint / CSRF tokens / nonce / debug UUIDs for structural parity check
    s = re.sub(r'[0-9]+\.[0-9]{2,}\s*(?:ms|s|seconds|MB|KB)', '<METRIC>', s)
    s = re.sub(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', '<UUID>', s)
    s = re.sub(r'tag=[0-9a-f]{8,}', 'tag=<TAG>', s)
    s = re.sub(r'name="_csrfToken"[^>]*', 'name="_csrfToken"', s)
    s = re.sub(r'name="_csrf"[^>]*', 'name="_csrf"', s)
    s = re.sub(r'content="[A-Za-z0-9+/=_-]{24,}"', 'content="<TOK>"', s)
    s = re.sub(r'value="[A-Za-z0-9+/=_-]{24,}"', 'value="<TOK>"', s)
    return s.strip()


def run_mode(fpm_bin: str, docroot: str, script: str, uri: str, script_name: str,
             autobind: bool, snap_boot: str | None, reqs: int, asan: bool = False):
    td = Path(tempfile.mkdtemp(prefix='ck30_run_'))
    os.chmod(td, 0o777)
    try:
        sock = td / 's.sock'
        ini = td / 's.ini'
        conf = td / 's.conf'
        errlog = td / 'err.log'
        ab_stat = td / 'ab.stat'
        snap_stat = td / 'snap.stat'

        ini_txt = (
            'zend_extension=opcache.so\nopcache.enable=1\nopcache.memory_consumption=256\n'
            'opcache.interned_strings_buffer=32\nopcache.max_accelerated_files=20000\n'
            'memory_limit=256M\ndate.timezone=UTC\ndisplay_errors=0\n'
        )
        if not asan:
            ini_txt += 'opcache.jit=tracing\nopcache.jit_buffer_size=64M\n'
        if autobind:
            ini_txt += 'opcache.autobind=1\n'
        if snap_boot:
            ini_txt += f'opcache.snapshot_boot={snap_boot}\n'
        ini.write_text(ini_txt)
        conf.write_text(
            f'[global]\npid={td}/p.pid\nerror_log={errlog}\ndaemonize=no\n'
            f'[www]\n{pool_user_lines()}listen={sock}\npm=static\npm.max_children=1\n'
            f'clear_env=no\ncatch_workers_output=yes\ndecorate_workers_output=no\n'
        )
        env = os.environ.copy()
        if autobind:
            env['OPCACHE_AUTOBIND_STAT'] = str(ab_stat)
        if snap_boot:
            env['PAB_SNAPSHOT_STAT'] = str(snap_stat)
        if asan:
            env.update({
                'USE_ZEND_ALLOC': '1',
                'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1:abort_on_error=1',
                'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
            })

        p = subprocess.Popen([fpm_bin, '-n', '-c', str(ini), '-y', str(conf), '-F'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        deadline = time.time() + 12.0
        while time.time() < deadline and not sock.exists():
            if p.poll() is not None:
                _, e = p.communicate()
                raise RuntimeError(f'FPM died: {e.decode("utf-8", "replace")}')
            time.sleep(0.05)
        assert sock.exists(), 'FPM socket timeout'

        # Warmup 5 reqs, then measure `reqs` requests
        warm_resps = [fcgi_call(str(sock), script, uri, docroot, script_name) for _ in range(5)]
        meas_resps = [fcgi_call(str(sock), script, uri, docroot, script_name) for _ in range(reqs)]

        p.terminate()
        _, proc_err = p.communicate(timeout=10)
        combined_err = proc_err.decode('utf-8', 'replace') + '\n' + (errlog.read_text(errors='replace') if errlog.exists() else '')

        san_errors = [m for m in ('AddressSanitizer', 'UndefinedBehaviorSanitizer', 'runtime error:', 'LeakSanitizer') if m in combined_err]
        declines = [ln.strip() for ln in combined_err.splitlines() if 'Declining snapshot' in ln or 'Fatal: snapshot' in ln]

        ok_cnt = sum(1 for r in meas_resps if r['ok'] and r['status'] in (200, 404))
        statuses = sorted(set(r['status'] for r in meas_resps))
        med_ms = round(statistics.median(r['ms'] for r in meas_resps), 3)
        sample_body = meas_resps[-1]['body']
        return {
            'ok_200': ok_cnt,
            'total': reqs,
            'statuses': statuses,
            'median_ms': med_ms,
            'body_len': len(sample_body),
            'body_norm': normalize_body(sample_body),
            'body_preview': sample_body[:140],
            'autobind_stat': ab_stat.read_text().strip() if ab_stat.exists() else '',
            'snap_stat': snap_stat.read_text().strip() if snap_stat.exists() else '',
            'declines': declines[:3],
            'sanitizer_errors': san_errors,
            'first_stderr': warm_resps[0]['stderr'][:160],
        }
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--reqs', type=int, default=30)
    ap.add_argument('--asan-reqs', type=int, default=6)
    ap.add_argument('--json-out', default='/opt/pab-lab/bench/ck30_compat_matrix.json')
    args = ap.parse_args()

    write_ck30_snap_scripts()

    ecosystems = [
        {
            'name': 'Slim 4.16.1 (PHP-DI)',
            'key': 'slim4',
            'docroot': str(CK30_APPS / 'slim4/public'),
            'stock_script': str(CK30_APPS / 'slim4/public/index.php'),
            'snap_boot': str(CK30_SNAP / 'slim4_boot.php'),
            'snap_entry': str(CK30_SNAP / 'slim4_entry.php'),
            'uri': '/users',
            'script_name': '/index.php',
        },
        {
            'name': 'CakePHP 5.4.5',
            'key': 'cakephp5',
            'docroot': str(CK30_APPS / 'cakephp5/webroot'),
            'stock_script': str(CK30_APPS / 'cakephp5/webroot/index.php'),
            'snap_boot': str(CK30_SNAP / 'cakephp5_boot.php'),
            'snap_entry': str(CK30_SNAP / 'cakephp5_entry.php'),
            'uri': '/',
            'script_name': '/index.php',
        },
        {
            'name': 'Yii 2.0.55',
            'key': 'yii2',
            'docroot': str(CK30_APPS / 'yii2/web'),
            'stock_script': str(CK30_APPS / 'yii2/web/index.php'),
            'snap_boot': str(CK30_SNAP / 'yii2_boot.php'),
            'snap_entry': str(CK30_SNAP / 'yii2_entry.php'),
            'uri': '/',
            'script_name': '/index.php',
        },
        {
            'name': 'CodeIgniter 4.7.6',
            'key': 'ci4',
            'docroot': str(CK30_APPS / 'ci4/public'),
            'stock_script': str(CK30_APPS / 'ci4/public/index.php'),
            'snap_boot': str(CK30_SNAP / 'ci4_boot.php'),
            'snap_entry': str(CK30_SNAP / 'ci4_entry.php'),
            'uri': '/',
            'script_name': '/index.php',
        },
        {
            'name': 'Drupal 11.4.14 (SQLite)',
            'key': 'drupal11',
            'docroot': str(CK30_APPS / 'drupal11/web'),
            'stock_script': str(CK30_APPS / 'drupal11/web/index.php'),
            'snap_boot': str(CK30_SNAP / 'drupal11_boot.php'),
            'snap_entry': str(CK30_SNAP / 'drupal11_entry.php'),
            'uri': '/',
            'script_name': '/index.php',
        },
    ]

    report = {'checkpoint': 'CK30', 'php_version': '8.4.28', 'ecosystems': {}}
    print('=== CK30 Compatibility Boundary Matrix (5 New PHP Ecosystems — Release + ASan/UBSan) ===\n', flush=True)
    for eco in ecosystems:
        k = eco['key']
        print(f"--- Testing {eco['name']} ({eco['uri']}) ---", flush=True)
        r_st = run_mode(FPM_STOCK, eco['docroot'], eco['stock_script'], eco['uri'], eco['script_name'], False, None, args.reqs)
        r_ab = run_mode(FPM_CK28, eco['docroot'], eco['stock_script'], eco['uri'], eco['script_name'], True, None, args.reqs)
        r_sn = run_mode(FPM_CK28, eco['docroot'], eco['snap_entry'], eco['uri'], eco['script_name'], True, eco['snap_boot'], args.reqs)

        # ASan + UBSan + ZEND_DEBUG safety check on both Auto-Bind & Snapshot!
        r_ab_asan = run_mode(FPM_ASAN, eco['docroot'], eco['stock_script'], eco['uri'], eco['script_name'], True, None, args.asan_reqs, asan=True)
        r_sn_asan = run_mode(FPM_ASAN, eco['docroot'], eco['snap_entry'], eco['uri'], eco['script_name'], True, eco['snap_boot'], args.asan_reqs, asan=True)

        ab_parity = (r_ab['statuses'] == r_st['statuses'] and r_ab['body_norm'] == r_st['body_norm'])
        sn_parity = (r_sn['statuses'] == r_st['statuses'] and r_sn['body_norm'] == r_st['body_norm'])
        snap_active = ('active=1' in r_sn['snap_stat'])
        asan_clean = (not r_ab_asan['sanitizer_errors'] and not r_sn_asan['sanitizer_errors'] and r_ab_asan['statuses'] == r_st['statuses'] and r_sn_asan['statuses'] == r_st['statuses'])

        ab_speedup = round(r_st['median_ms'] / r_ab['median_ms'], 2) if r_ab['median_ms'] > 0 else 0
        sn_speedup = round(r_st['median_ms'] / r_sn['median_ms'], 2) if r_sn['median_ms'] > 0 else 0

        snap_verdict = 'FULL_SNAPSHOT_PASS' if (snap_active and sn_parity and asan_clean) else (
            'SAFE_FALLBACK_DECLINED' if (not snap_active and sn_parity and asan_clean) else 'ISSUE'
        )
        print(f"  Stock    : status={r_st['statuses']} med={r_st['median_ms']:.2f}ms len={r_st['body_len']}", flush=True)
        print(f"  Auto-Bind: status={r_ab['statuses']} med={r_ab['median_ms']:.2f}ms ({ab_speedup:.2f}x) parity={ab_parity} stat=({r_ab['autobind_stat']})", flush=True)
        print(f"  Snapshot : status={r_sn['statuses']} med={r_sn['median_ms']:.2f}ms ({sn_speedup:.2f}x) parity={sn_parity} active={snap_active} verdict={snap_verdict}", flush=True)
        if r_sn['snap_stat']:
            print(f"             snap_stat=({r_sn['snap_stat']})", flush=True)
        if r_sn['declines']:
            print(f"             declines={r_sn['declines']}", flush=True)
        print(f"  ASan+UBSan: ab_errs={r_ab_asan['sanitizer_errors']} snap_errs={r_sn_asan['sanitizer_errors']} clean={asan_clean}\n", flush=True)

        report['ecosystems'][k] = {
            'name': eco['name'],
            'uri': eco['uri'],
            'stock_status': r_st['statuses'],
            'stock_median_ms': r_st['median_ms'],
            'autobind_median_ms': r_ab['median_ms'],
            'autobind_speedup': ab_speedup,
            'autobind_parity': ab_parity,
            'autobind_stat': r_ab['autobind_stat'],
            'snapshot_median_ms': r_sn['median_ms'],
            'snapshot_speedup': sn_speedup,
            'snapshot_active': snap_active,
            'snapshot_parity': sn_parity,
            'snapshot_verdict': snap_verdict,
            'snapshot_stat': r_sn['snap_stat'],
            'snapshot_declines': r_sn['declines'],
            'asan_clean': asan_clean,
        }

    Path(args.json_out).write_text(json.dumps(report, indent=2))
    print(f'CK30 Compatibility Matrix saved to {args.json_out}')


if __name__ == '__main__':
    main()
