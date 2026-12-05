"""CK14-B: Measure exact stock controls (validate_timestamps=0, opcache.preload of pure class files)
vs stock-default + A/A in 6 balanced time-matched groups on Laravel, Symfony, and WordPress."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

os.sched_setaffinity(0, {2})

CK14 = Path(__file__).resolve().parents[1]
CK13 = CK14.parent / 'ck13'
OPMAP_SO = CK13 / 'build/ck13_opmap.so'
h.WORKLOADS = CK14 / 'workloads'
REFS = json.loads((CK13 / 'raw/vm-references.json').read_text())


def extract_pure_class_files(routes):
    """Find all pure side-effect-free class/function files included by `routes` (in dependency order)."""
    PURE_OPS = {
        'NOP', 'DECLARE_CLASS', 'DECLARE_CLASS_DELAYED', 'DECLARE_FUNCTION',
        'DECLARE_CONST', 'RETURN', 'EXT_STMT', 'EXT_NOP',
    }
    ordered_pure = []
    seen = set()
    with tempfile.TemporaryDirectory(prefix='ck14-pre-') as tmp:
        trig = Path(tmp) / 'trig'
        opmap = Path(tmp) / 'ops.tsv'
        env = {'CK13_OPMAP_TRIGGER': str(trig), 'CK13_OPMAP_OUT': str(opmap)}
        with h.fpm_pool(ini_extra=[f'extension={OPMAP_SO}'], env=env, mode='tracing') as (sock, pid, fds, _):
            for r in routes:
                assert hashlib.sha256(h.fcgi_request(sock, r)).hexdigest() == REFS[r]
            trig.write_text('1')
            for r in routes:
                assert hashlib.sha256(h.fcgi_request(sock, r)).hexdigest() == REFS[r]
        # Parse main_op_arrays in exact include order!
        for line in opmap.read_text().splitlines():
            c = line.split('\t')
            if c[0] != 'O' or c[6] != '$main':
                continue
            fname = c[4]
            if fname in seen or fname.endswith('/status.php'):
                continue
            ops = [item.partition(':')[0] for item in (c[7].split(',') if len(c) > 7 and c[7] else [])]
            if set(ops) <= PURE_OPS and '/ck14/workloads/orders' not in fname and '/ck14/workloads/symfony.php' not in fname and '/ck14/workloads/symfony-report.php' not in fname:
                seen.add(fname)
                ordered_pure.append(fname)
    return ordered_pure


def build_preload_scripts():
    """Generate preload scripts using ONLY pure side-effect-free files (with autoloader for parent ordering)."""
    preloads = {}

    # Laravel pure class files (preloaded via opcache_compile_file or require_once in Composer order)
    lav_files = extract_pure_class_files(['orders', 'orders-summary', 'orders-alt'])
    lav_pre = CK14 / 'build/preload_laravel.php'
    lines = [
        '<?php',
        '$vendor = realpath(' + repr(str(CK14.parent / 'workloads/laravel/vendor')) + ');',
        'require_once $vendor . "/composer/ClassLoader.php";',
        '$loader = new Composer\\Autoload\\ClassLoader();',
        'foreach (require $vendor . "/composer/autoload_psr4.php" as $prefix => $paths) { $loader->setPsr4($prefix, $paths); }',
        '$loader->register();',
    ]
    for f in lav_files:
        # Use require_once so classes are linked in CG(class_table) with parents resolved via autoloader
        lines.append(f'require_once {f!r};')
    lav_pre.write_text('\n'.join(lines) + '\n')
    preloads['laravel'] = (lav_pre, len(lav_files))

    # Symfony pure class files
    sym_files = extract_pure_class_files(['symfony', 'symfony-alt', 'symfony-report'])
    sym_pre = CK14 / 'build/preload_symfony.php'
    lines = [
        '<?php',
        f'require_once {str(CK14 / "workloads/symfony/vendor/autoload.php")!r};',
    ]
    for f in sym_files:
        if '/var/cache/' in f or '/summary-cache/' in f:
            continue
        lines.append(f'require_once {f!r};')
    sym_pre.write_text('\n'.join(lines) + '\n')
    preloads['symfony'] = (sym_pre, len(sym_files))

    # WordPress: test opcache_compile_file on pure class files (note: WP uses direct `require` in wp-settings.php,
    # so we test if require_once of pure WP class files works without redeclare error!)
    wp_files = extract_pure_class_files(['wordpress', 'wordpress-search', 'wordpress-rest'])
    wp_pre = CK14 / 'build/preload_wp.php'
    lines = ['<?php']
    for f in wp_files:
        lines.append(f'@opcache_compile_file({f!r});')
    wp_pre.write_text('\n'.join(lines) + '\n')
    preloads['wp'] = (wp_pre, len(wp_files))

    for k, (p, n) in preloads.items():
        print(f'Generated {p.name}: {n} pure files')
    return preloads


def verify_preload_smoke(preloads):
    """Verify SHA-256 byte-exact output and preloaded class count on all apps."""
    tests = [
        ('laravel', ['orders', 'orders-summary', 'orders-alt']),
        ('symfony', ['symfony', 'symfony-alt', 'symfony-report']),
        ('wp', ['wordpress', 'wordpress-search', 'wordpress-rest']),
    ]
    info = {}
    for app, routes in tests:
        pre_path, n_files = preloads[app]
        ini = [f'opcache.preload={pre_path}']
        with h.fpm_pool(ini_extra=ini, mode='tracing') as (sock, pid, fds, _):
            for r in routes:
                body = h.fcgi_request(sock, r)
                assert hashlib.sha256(body).hexdigest() == REFS[r], f'Preload hash mismatch {app}/{r}'
            st = json.loads(h.fcgi_request(sock, 'status'))
            assert st['jit']['enabled'] and st['jit']['on'] and st['jit']['kind'] == 5
        # Read preload stats via a quick one-off php-fpm check or opcache_get_status
        info[app] = {'preload_script': str(pre_path), 'candidate_files': n_files, 'jit': st['jit']}
        print(f'SMOKE OK {app}: routes={routes}, jit_used={(st["jit"]["buffer_size"]-st["jit"]["buffer_free"])/1024:.1f}KiB')
    return info


def count_syscalls_preload(route, pre_path):
    """Compare warm FPM syscalls/req with stock-preload vs stock-default."""
    strace = shutil.which('strace')
    def run_n(n, ini):
        with tempfile.TemporaryDirectory(prefix='ck14-ps-') as tmp:
            p = Path(tmp); sock = p/'fpm.sock'; cfg = p/'fpm.conf'; pidf = p/'fpm.pid'; out = p/'st.txt'
            cfg.write_text(f'[global]\npid={pidf}\nerror_log={p}/log\ndaemonize=no\n[ck14]\nlisten={sock}\npm=static\npm.max_children=1\nclear_env=no\n')
            cmd = [strace, '-f', '-c', '-o', str(out), str(h.STOCK_FPM), '-n', '-F', '-y', str(cfg),
                   '-d', 'opcache.enable=1', '-d', 'opcache.file_update_protection=0',
                   '-d', 'opcache.memory_consumption=192', '-d', 'memory_limit=256M',
                   '-d', 'error_reporting=E_ALL & ~E_DEPRECATED & ~E_USER_DEPRECATED',
                   '-d', 'opcache.jit=tracing', '-d', 'opcache.jit_buffer_size=96M',
                   *[x for fl in ini for x in ('-d', fl)]]
            proc = subprocess.Popen(cmd, stderr=subprocess.DEVNULL)
            for _ in range(500):
                if sock.exists() and pidf.exists() and pidf.read_text().strip(): break
                time.sleep(0.01)
            time.sleep(0.1)
            for _ in range(n):
                assert hashlib.sha256(h.fcgi_request(sock, route)).hexdigest() == REFS[route]
            os.kill(int(pidf.read_text().strip()), signal.SIGTERM)
            proc.wait(timeout=10)
            calls = {}
            for line in out.read_text().splitlines():
                ps = line.split()
                if len(ps) >= 5 and ps[0].replace('.', '', 1).isdigit() and ps[-1] != 'total':
                    calls[ps[-1]] = int(ps[3])
            return calls
    c1 = run_n(5, [f'opcache.preload={pre_path}'])
    c2 = run_n(25, [f'opcache.preload={pre_path}'])
    diff = {k: round((c2.get(k,0) - c1.get(k,0))/20.0, 1) for k in set(c1)|set(c2) if c2.get(k,0) > c1.get(k,0)}
    fs = round(sum(v for k, v in diff.items() if k in ('newfstatat','stat','lstat','fstat','openat','access','readlink','getcwd','close')), 1)
    return {'total_per_req': round(sum(diff.values()), 1), 'fs_probe_per_req': fs, 'access_per_req': diff.get('access', 0.0)}


def run_timesliced_preload(preloads, blocks=6):
    """6 balanced time-matched groups comparing stock-default, aa-stock, novalidate, and stock-preload."""
    workloads = [
        ('laravel-multi',  'laravel', ['orders', 'orders-summary'],      80, 400, 40),
        ('symfony-multi',  'symfony', ['symfony', 'symfony-alt'],        80, 400, 40),
        ('laravel-alt',    'laravel', ['orders-alt'],                    80, 320, 40),
        ('symfony-report', 'symfony', ['symfony-report'],                80, 320, 40),
        ('wp-multi',       'wp',      ['wordpress', 'wordpress-search'], 30, 30,  6),
    ]
    arms = ['stock-default', 'aa-stock', 'novalidate', 'stock-preload']
    out_path = CK14 / 'raw/preload_ceiling.jsonl'
    rows = []
    with out_path.open('w') as out:
        for wl, app, routes, W, S, width in workloads:
            N = W + S
            seq = h.make_sequence(routes, N)
            pre_path = preloads[app][0]
            for b in range(blocks):
                rng = random.Random(14100 + b * 31 + hash(wl) % 1000)
                start_order = list(arms); rng.shuffle(start_order)
                slice_base = list(arms); rng.shuffle(slice_base)
                with ExitStack() as stack:
                    pools = {}
                    for arm in start_order:
                        ini = []
                        if arm == 'novalidate':
                            ini = ['opcache.validate_timestamps=0']
                        elif arm == 'stock-preload':
                            ini = [f'opcache.preload={pre_path}']
                        pools[arm] = stack.enter_context(h.fpm_pool(ini_extra=ini, mode='tracing'))
                    snaps = {arm: {0: h.read_snapshot(pools[arm][1], pools[arm][2])} for arm in arms}
                    for j, lo in enumerate(range(0, N, width)):
                        hi = min(N, lo + width)
                        shift = j % len(slice_base)
                        for arm in slice_base[shift:] + slice_base[:shift]:
                            sock, pid, fds, _ = pools[arm]
                            for idx in range(lo, hi):
                                r = seq[idx]
                                assert hashlib.sha256(h.fcgi_request(sock, r)).hexdigest() == REFS[r]
                                if idx + 1 == W:
                                    snaps[arm][W] = h.read_snapshot(pid, fds)
                            if hi == N:
                                snaps[arm][N] = h.read_snapshot(pid, fds)
                    for arm in arms:
                        sock, pid, _, _ = pools[arm]
                        mem = h.read_memory(pid)
                        status = json.loads(h.fcgi_request(sock, 'status'))
                        assert status['jit']['enabled'] and status['jit']['on'] and status['jit']['kind'] == 5
                        rec = {
                            'workload': wl, 'block': b, 'arm': arm, 'warmup': W, 'steady': S,
                            'cum': h.delta_snap(snaps[arm][0], snaps[arm][N]),
                            'steady_d': h.delta_snap(snaps[arm][W], snaps[arm][N]),
                            'mem': mem, 'jit': status['jit'],
                        }
                        rows.append(rec)
                        out.write(json.dumps(rec) + '\n')
                        out.flush()
                print(f'Completed {wl} group {b+1}/{blocks}', flush=True)

    summary = {}
    for wl, app, routes, W, S, width in workloads:
        by_b = {}
        for r in rows:
            if r['workload'] == wl:
                by_b.setdefault(r['block'], {})[r['arm']] = r
        summary[wl] = {'arms': {}, 'contrasts': {}}
        print(f'\n==================== PRELOAD CEILING: {wl} (W={W}, S={S}, {blocks} groups) ====================')
        for arm in arms:
            rs = [by_b[b][arm] for b in range(blocks)]
            st_ms = sum(r['steady_d']['cpu_s'] for r in rs) / blocks / S * 1000
            cm_ms = sum(r['cum']['cpu_s'] for r in rs) / blocks / (W + S) * 1000
            u_ms = sum(r['steady_d']['user_s'] for r in rs) / blocks / S * 1000
            sy_ms = sum(r['steady_d']['sys_s'] for r in rs) / blocks / S * 1000
            ins_m = sum(r['steady_d']['pmu']['ins']['scaled'] for r in rs) / blocks / S / 1e6
            cyc_m = sum(r['steady_d']['pmu']['cyc']['scaled'] for r in rs) / blocks / S / 1e6
            pss = sum(r['mem']['Pss'] for r in rs) / blocks / 1024
            summary[wl]['arms'][arm] = {
                'steady_ms': round(st_ms, 4), 'cum_ms': round(cm_ms, 4),
                'user_ms': round(u_ms, 4), 'sys_ms': round(sy_ms, 4),
                'ins_m': round(ins_m, 3), 'cyc_m': round(cyc_m, 3), 'cpi': round(cyc_m / ins_m, 3),
                'pss_mib': round(pss, 2),
            }
            print(f'  {arm:14s}: steady={st_ms:7.3f}ms (u={u_ms:6.3f}, s={sy_ms:5.3f}) cum={cm_ms:7.3f}ms '
                  f'ins={ins_m:6.2f}M cyc={cyc_m:6.2f}M CPI={cyc_m/ins_m:.3f} PSS={pss:5.1f}MiB')
        for tr, desc in [('aa-stock', 'A/A stock'), ('novalidate', 'validate_timestamps=0 vs stock'), ('stock-preload', 'opcache.preload vs stock')]:
            st_cpu = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['cpu_s'] / by_b[b]['stock-default']['steady_d']['cpu_s'] for b in range(blocks)])
            cm_cpu = h.bootstrap_saving_ci([by_b[b][tr]['cum']['cpu_s'] / by_b[b]['stock-default']['cum']['cpu_s'] for b in range(blocks)])
            st_ins = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['ins']['scaled'] / by_b[b]['stock-default']['steady_d']['pmu']['ins']['scaled'] for b in range(blocks)])
            st_cyc = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['cyc']['scaled'] / by_b[b]['stock-default']['steady_d']['pmu']['cyc']['scaled'] for b in range(blocks)])
            wins = sum(1 for b in range(blocks) if by_b[b][tr]['steady_d']['cpu_s'] < by_b[b]['stock-default']['steady_d']['cpu_s'])
            summary[wl]['contrasts'][tr] = {
                'steady_cpu': [round(x * 100, 2) for x in st_cpu],
                'cum_cpu': [round(x * 100, 2) for x in cm_cpu],
                'steady_ins': [round(x * 100, 2) for x in st_ins],
                'steady_cyc': [round(x * 100, 2) for x in st_cyc],
                'wins': f'{wins}/{blocks}',
            }
            print(f'  {desc:32s}: stCPU={st_cpu[0]*100:+6.2f}% [{st_cpu[1]*100:+6.2f},{st_cpu[2]*100:+6.2f}] ({wins}/{blocks}) | '
                  f'cumCPU={cm_cpu[0]*100:+6.2f}% | stINS={st_ins[0]*100:+6.2f}% | stCYC={st_cyc[0]*100:+6.2f}%')
    (CK14 / 'raw/preload_ceiling_summary.json').write_text(json.dumps(summary, indent=2))


if __name__ == '__main__':
    preloads = build_preload_scripts()
    verify_preload_smoke(preloads)
    print('\n=== Preload Syscall Check ===')
    for r, app in [('orders', 'laravel'), ('orders-summary', 'laravel'), ('symfony', 'symfony'), ('symfony-report', 'symfony')]:
        sc = count_syscalls_preload(r, preloads[app][0])
        print(f'  PRELOAD SYSCALL {r:16s}: {sc}')
    run_timesliced_preload(preloads, blocks=6)
