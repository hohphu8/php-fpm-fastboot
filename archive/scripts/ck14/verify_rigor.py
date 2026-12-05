"""CK14 Rigor Verification:
1. Targeted PHPT test suite (Zend autoload + SPL autoload + OPcache invalidate) on php-cli-autobind.
2. ASan + UBSan build (against builds/sanitize) running differential + semantics + invalidation checks.
3. Multi-worker FPM concurrency & worker-recycling stress test (3 workers, pm.max_requests=17, concurrent clients).
"""
import concurrent.futures
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

CK14 = Path(__file__).resolve().parents[1]
CK13 = CK14.parent / 'ck13'
ROOT = CK14.parent
SRC = ROOT / 'php-src'
h.WORKLOADS = CK14 / 'workloads'
REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())
CLI_BIN = CK14 / 'build/php-cli-autobind'
FPM_BIN = CK14 / 'build/php-fpm-autobind'


def run_phpt_suite():
    print('=== 1. Targeted PHPT Suite (all Zend/SPL autoload + OPcache invalidate) with CK14_AUTOBIND=1 ===')
    tests = sorted(set(
        [str(p) for p in (SRC / 'Zend/tests').rglob('*autoload*.phpt')]
        + [str(p) for p in (SRC / 'ext/spl/tests').rglob('*autoload*.phpt')]
        + [str(p) for p in (SRC / 'ext/opcache/tests').rglob('*invalidate*.phpt')]
    ))
    print(f'  Found {len(tests)} targeted PHPT tests')
    env = {
        **os.environ,
        'TEST_PHP_EXECUTABLE': str(CLI_BIN),
        'CK14_AUTOBIND': '1',
        'NO_INTERACTION': '1',
    }
    cmd = [
        str(CLI_BIN), '-n', str(SRC / 'run-tests.php'),
        '-q', '-p', str(CLI_BIN),
        '-d', 'opcache.enable=1',
        '-d', 'opcache.enable_cli=1',
        '-d', 'opcache.jit=tracing',
        '-d', 'opcache.jit_buffer_size=32M',
        *tests,
    ]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
    log_path = CK14 / 'raw/phpt-autobind.log'
    log_path.write_text(res.stdout + '\n' + res.stderr)
    # Parse summary lines
    summary = {}
    for line in res.stdout.splitlines():
        for k in ('Tests passed', 'Tests failed', 'Tests skipped', 'Tests warned'):
            if line.strip().startswith(k):
                summary[k] = line.strip()
    print('  PHPT summary:', summary)
    if res.returncode != 0:
        for line in res.stdout.splitlines():
            if 'FAIL ' in line:
                print('   ', line)
    return {'total_tests': len(tests), 'returncode': res.returncode, 'summary': summary}


def build_and_run_sanitizer():
    print('\n=== 2. ASan + UBSan Build & Semantic/Differential Check ===')
    san_core = ROOT / 'builds/sanitize'
    san_fpm_dir = ROOT / 'ck10/build/san-fpm'
    if not (san_core / 'Makefile').exists():
        print('  builds/sanitize not found; skipping')
        return {'available': False}

    mk = (san_core / 'Makefile').read_text()
    def var(k):
        return re.search('^' + k + r' = (.*)$', mk, re.M)[1].split()

    build_src = CK14 / 'build/src'
    san_out = CK14 / 'build/san'
    san_out.mkdir(parents=True, exist_ok=True)
    inc = var('INCLUDES')
    flags = [
        'clang', '-O1', '-g', '-fno-omit-frame-pointer',
        '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
        '-fvisibility=hidden', '-DZEND_SIGNALS', '-D_GNU_SOURCE',
        '-DZEND_ENABLE_STATIC_TSRMLS_CACHE=1',
        '-I' + str(build_src), '-I' + str(build_src / 'Zend'),
        *inc,
    ]
    subprocess.run([*flags, '-c', str(build_src / 'Zend/zend_autoload.c'), '-o', str(san_out / 'zend_autoload.o')], check=True)
    subprocess.run([
        *flags, '-DIR_TARGET_X64', '-DIR_PHP',
        '-I' + str(san_core / 'ext/opcache'), '-I' + str(SRC / 'ext/opcache'),
        '-c', str(build_src / 'ext/opcache/ZendAccelerator.c'), '-o', str(san_out / 'ZendAccelerator.o'),
    ], check=True)

    repl = {
        'Zend/zend_autoload.lo': san_out / 'zend_autoload.o',
        'ext/opcache/ZendAccelerator.lo': san_out / 'ZendAccelerator.o',
    }
    objs = [repl.get(x, san_core / x.replace('.lo', '.o')) for x in var('PHP_GLOBAL_OBJS') + var('PHP_BINARY_OBJS')]
    san_cli_objs = [san_core / x.replace('.lo', '.o') for x in var('PHP_CLI_OBJS')]
    san_cli = san_out / 'php-cli-autobind-san'
    subprocess.run(
        ['clang', '-no-pie', '-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-Wl,--export-dynamic',
         *[str(o) for o in objs], *[str(o) for o in san_cli_objs], *var('EXTRA_LIBS'), '-o', str(san_cli)],
        check=True,
    )

    # Run CLI sanitizer + ZEND_DEBUG check on routes not requiring mbregex (builds/sanitize omits mbregex)
    san_env = {
        **os.environ,
        'CK14_AUTOBIND': '1',
        'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1:abort_on_error=1',
        'UBSAN_OPTIONS': 'print_stacktrace=1:halt_on_error=1',
    }
    results = {}
    for route in ('orders-summary', 'symfony', 'symfony-report'):
        r = subprocess.run(
            [str(san_cli), '-n', '-d', 'opcache.enable=1', '-d', 'opcache.enable_cli=1',
             '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=32M',
             '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
             str(CK14 / 'workloads' / f'{route}.php')],
            env=san_env, capture_output=True, timeout=60,
        )
        assert r.returncode == 0, f'ASan/UBSan CLI fail on {route}: {r.stderr.decode()[-400:]}'
        got = hashlib.sha256(r.stdout).hexdigest()
        assert got == REFS[route], f'ASan/UBSan SHA mismatch on {route}: {got} != {REFS[route]}'
        results[route] = 'PASS'

    # Also build sanitized + ZEND_DEBUG FPM if san-fpm objects exist!
    fpm_ok = 'skipped'
    if san_fpm_dir.exists() and list(san_fpm_dir.glob('*.o')):
        san_fpm = san_out / 'php-fpm-autobind-san'
        subprocess.run(
            ['clang', '-no-pie', '-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-Wl,--export-dynamic',
             *[str(o) for o in objs], *[str(o) for o in sorted(san_fpm_dir.glob('*.o'))], *var('EXTRA_LIBS'), '-o', str(san_fpm)],
            check=True,
        )
        # Run 21 multi-app requests across orders-summary + symfony + symfony-report (exercises hits, multi-sig, ZEND_ASSERT, ASan/UBSan, shutdown!)
        with h.fpm_pool(binary=san_fpm, env=san_env, mode='tracing') as (sock, pid, fds, _):
            for _ in range(7):
                for route in ('orders-summary', 'symfony', 'symfony-report'):
                    body = h.fcgi_request(sock, route)
                    assert hashlib.sha256(body).hexdigest() == REFS[route], f'ASan FPM mismatch {route}'
        fpm_ok = 'PASS (21 multi-app FPM requests, 0 ASan/UBSan/ZEND_DEBUG errors)'
    print(f'  ASan/UBSan+DEBUG CLI: {results} | FPM: {fpm_ok}')
    return {'available': True, 'cli': results, 'fpm': fpm_ok}


def multiworker_concurrency_test():
    print('\n=== 3. Multi-Worker FPM Concurrency & Recycling Stress Test (3 workers, max_requests=17) ===')
    with tempfile.TemporaryDirectory(prefix='ck14-mw-') as tmp:
        p = Path(tmp)
        sock = p / 'fpm.sock'
        cfg = p / 'fpm.conf'
        log = p / 'fpm.log'
        pidf = p / 'fpm.pid'
        cfg.write_text(
            f'[global]\npid={pidf}\nerror_log={log}\ndaemonize=no\n'
            f'[ck14mw]\nlisten={sock}\npm=static\npm.max_children=3\npm.max_requests=17\nclear_env=no\n'
        )
        # Tiny helper script returning worker PID
        pid_php = p / 'pid.php'
        pid_php.write_text('<?php echo getmypid();')

        cmd = [
            str(FPM_BIN), '-n', '-F', '-y', str(cfg),
            '-d', 'opcache.enable=1', '-d', 'opcache.file_update_protection=0',
            '-d', 'opcache.memory_consumption=192', '-d', 'memory_limit=256M',
            '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
            '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=96M',
        ]
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, env={**os.environ, 'CK14_AUTOBIND': '1'})
        try:
            for _ in range(500):
                if sock.exists() and pidf.exists() and pidf.read_text().strip():
                    break
                time.sleep(0.01)
            time.sleep(0.1)

            routes = ['orders', 'orders-summary', 'symfony', 'symfony-report'] * 30  # 120 concurrent requests
            def call_one(r):
                body = h.fcgi_request(sock, r)
                assert hashlib.sha256(body).hexdigest() == REFS[r], f'MW hash mismatch {r}'
                return True

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                res = list(ex.map(call_one, routes))
            assert len(res) == 120 and all(res)

            # Observe worker PIDs after recycling
            pids = set()
            for _ in range(12):
                b = h.fcgi_request(sock, 'status', {'SCRIPT_FILENAME': str(pid_php), 'SCRIPT_NAME': '/pid.php'})
                pids.add(int(b.strip()))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        log_txt = log.read_text() if log.exists() else ''
        bad_lines = [l for l in log_txt.splitlines() if any(w in l for w in ('SIGSEGV', 'SIGABRT', 'Fatal', 'ERROR'))]
        assert not bad_lines, f'Errors in FPM log: {bad_lines}'
        print(f'  PASS: 120/120 concurrent multi-tenant responses byte-exact, 0 errors, observed PIDs={sorted(pids)}')
        return {'requests': 120, 'passed': 120, 'errors': 0, 'observed_pids_tail': len(pids)}


if __name__ == '__main__':
    phpt = run_phpt_suite()
    san = build_and_run_sanitizer()
    mw = multiworker_concurrency_test()
    (CK14 / 'raw/rigor_verification.json').write_text(json.dumps({
        'phpt': phpt, 'sanitizer': san, 'multiworker': mw,
    }, indent=2))
    print('\nSaved ck14/raw/rigor_verification.json')
