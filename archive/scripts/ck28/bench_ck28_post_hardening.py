#!/usr/bin/env python3
"""CK28 Post-Hardening 4-Worker Production A/B Benchmark on CPX42.

Measures real-world throughput, p50 latency, FPM CPU, HW instructions (PMU), and PSS
AFTER all CK26 + CK27 + CK28 soundness and lifecycle hardening patches across:
  1. Standalone Auto-Bind v5 (Stock vs CK28 Auto-Bind v5):
     - Custom Non-Composer PSR-4 (160 classes, incl. inheritance/direct_link)
     - Laravel 12 (-o -a) cached API
     - Symfony 7.4 (-o -a) security auth
  2. Unified Full Stack (Stock vs CK28 Snapshot + Auto-Bind + Safe Persistent PDO/mysqli):
     - Laravel 12 (redis_cached_c4, mixed_c4, mixed_c16)
     - Symfony 7.4 (auth_c4, mixed_c4)
     - WordPress 7.1.5 MariaDB 11.4.4 (wp_post_c4, wp_rest_c4)
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, '/opt/pab-lab')
import bench_prod_labs as bpl
import bench_prod_scenarios as bps
import verify_and_bench_ck21 as ck21
import verify_and_bench_v5 as v5
import verify_and_bench_ck23_wp as wp23

LAB = Path('/opt/pab-lab')
PHP_STOCK = str(LAB / 'php84-stock')
PHP_CK28 = str(LAB / 'php84-v5-snap')
SNAP_DIR = LAB / 'snap'
LARAVEL_DIR = LAB / 'apps/laravel'
SYMFONY_DIR = LAB / 'apps/symfony'
WP_MYSQL = LAB / 'apps/wordpress-mysql'


def avg_metrics(rounds, arm, keys):
    return {k: round(sum(r[arm][k] for r in rounds) / len(rounds), 3) for k in keys}


def run_autobind_track():
    print('\n=== CK28 Track 1: Standalone Auto-Bind v5 (Stock vs CK28 Hardened, 4 pinned workers, 4 rounds) ===', flush=True)
    v5.setup_custom_psr4_app()
    stat_ab = '/tmp/ck28-bench-autobind.stat'
    if os.path.exists(stat_ab):
        os.unlink(stat_ab)

    def mk_custom(_):
        return ({
            'SCRIPT_FILENAME': str(v5.V5_TEST_DIR / 'bench_custom_psr4.php'),
            'SCRIPT_NAME': '/bench_custom_psr4.php',
            'DOCUMENT_ROOT': str(v5.V5_TEST_DIR),
            'REQUEST_METHOD': 'GET',
            'REQUEST_URI': '/bench_custom_psr4.php',
            'QUERY_STRING': '',
            'SERVER_PROTOCOL': 'HTTP/1.1',
            'GATEWAY_INTERFACE': 'CGI/1.1',
            'SERVER_NAME': '127.0.0.1',
            'SERVER_PORT': '80',
            'REMOTE_ADDR': '127.0.0.1',
        }, b'')

    def mk_lar(item):
        m, u, h, b = item
        return ck21.build_laravel_fcgi(m, u, h, b, str(LARAVEL_DIR / 'public/index.php'))

    def mk_sym(item):
        m, u, h, b = item
        return ck21.build_symfony_fcgi(m, u, h, b, str(SYMFONY_DIR / 'public/index.php'))

    scenarios = [
        ('custom_psr4_160cls_c4', [None] * 1200, 4, mk_custom),
        ('laravel_cached_c4_ab', bps.make_lab_a_cached(600, seed=2801), 4, mk_lar),
        ('symfony_auth_c4_ab', [('GET', '/content/author/profile', {'X-Auth-Token': f'sym-tok-{(i%50)+1}'}, None) for i in range(600)], 4, mk_sym),
    ]
    out = {}
    # Note: omit OPCACHE_AUTOBIND_STAT during timed 4-worker RPS runs to avoid per-request fopen/fclose lock contention
    with v5.FpmPool('c28-st', PHP_STOCK, workers=4, autobind=False, pin_cores='2,3,4,5') as p_st, \
         v5.FpmPool('c28-ab', PHP_CK28, workers=4, autobind=True, pin_cores='2,3,4,5') as p_ab:
        orders = [['stock', 'ck28_ab'], ['ck28_ab', 'stock'], ['stock', 'ck28_ab'], ['ck28_ab', 'stock']]
        for name, reqs, conc, mk_fn in scenarios:
            rounds = []
            wins = 0
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    pool = p_st if a == 'stock' else p_ab
                    rd[a] = v5.measure_burst(pool.sock, pool.master_pid, reqs, conc, mk_fn)
                    assert rd[a]['errs'] == 0, f'{name} r{ridx} {a} errs={rd[a]["errs"]}'
                if rd['ck28_ab']['rps'] > rd['stock']['rps']:
                    wins += 1
                rounds.append(rd)
            keys = ('rps', 'p50_ms', 'fpm_cpu_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')
            st = avg_metrics(rounds, 'stock', keys)
            ab = avg_metrics(rounds, 'ck28_ab', keys)
            speedup = round(ab['rps'] / st['rps'], 3)
            cpu_pct = round((ab['fpm_cpu_ms'] - st['fpm_cpu_ms']) / st['fpm_cpu_ms'] * 100.0, 2)
            ins_pct = round((ab['fpm_ins_m'] - st['fpm_ins_m']) / st['fpm_ins_m'] * 100.0, 2)
            print(f"  {name:24s} | RPS {st['rps']:7.1f} -> {ab['rps']:7.1f} ({speedup:.2f}x, wins {wins}/4) "
                  f"| CPU {st['fpm_cpu_ms']:.2f}->{ab['fpm_cpu_ms']:.2f}ms ({cpu_pct:+.1f}%) "
                  f"| INS {st['fpm_ins_m']:.2f}->{ab['fpm_ins_m']:.2f}M ({ins_pct:+.1f}%)", flush=True)
            out[name] = {'stock': st, 'ck28_ab': ab, 'speedup': speedup, 'cpu_delta_pct': cpu_pct, 'ins_delta_pct': ins_pct, 'round_wins': f'{wins}/4'}
    # Separate 1-worker telemetry burst (proves hits, triv, direct_link > 0, impure == 0 on custom_psr4_160cls)
    with v5.FpmPool('c28-ab-tel', PHP_CK28, workers=1, autobind=True, pin_cores='2', stat_file=stat_ab) as p_tel:
        r_tel = v5.measure_burst(p_tel.sock, p_tel.master_pid, [None] * 20, 1, mk_custom)
        assert r_tel['errs'] == 0
    out['_autobind_stat'] = Path(stat_ab).read_text().strip() if os.path.exists(stat_ab) else ''
    print(f"  Auto-Bind telemetry (20 reqs custom_psr4): {out['_autobind_stat']}", flush=True)
    return out


def run_unified_laravel_symfony_track():
    print('\n=== CK28 Track 2: Unified Full Stack (Laravel 12 & Symfony 7.4, 4 pinned workers, 4 rounds) ===', flush=True)
    out = {}
    keys = ('rps', 'p50_ms', 'p95_ms', 'fpm_cpu_ms', 'fpm_ins_m', 'fpm_cyc_m', 'pss_mib')
    orders = [['stock', 'ck28_full'], ['ck28_full', 'stock'], ['stock', 'ck28_full'], ['ck28_full', 'stock']]

    # Laravel 12
    lar_scenarios = [
        ('laravel_cached_c4', [('GET', '/api/products?cached=1', {'Authorization': 'Bearer pab-tok-1', 'Accept': 'application/json'}, None)] * 600, 4),
        ('laravel_mixed_c4', bpl.make_lab_a_workload(600, seed=2810), 4),
        ('laravel_mixed_c16', bpl.make_lab_a_workload(800, seed=2811), 16),
    ]
    stat_l = '/tmp/ck28-bench-lar-snap.stat'
    if os.path.exists(stat_l):
        os.unlink(stat_l)
    with ck21.FpmPool('c28-lst', PHP_STOCK, workers=4, autobind=False, pdo_reset=False, pin_cores='2,3,4,5') as p_st, \
         ck21.FpmPool('c28-lfl', PHP_CK28, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'laravel_deep_ppdo_boot.php'), pdo_reset=True, pin_cores='2,3,4,5', stat_file=stat_l) as p_fl:
        for name, reqs, conc in lar_scenarios:
            rounds, wins = [], 0
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    if a == 'stock':
                        rd[a] = ck21.measure_burst(p_st.sock, p_st.master_pid, reqs, conc, ck21.build_laravel_fcgi, str(LARAVEL_DIR / 'public/index.php'))
                    else:
                        rd[a] = ck21.measure_burst(p_fl.sock, p_fl.master_pid, reqs, conc, ck21.build_laravel_fcgi, str(SNAP_DIR / 'laravel_entry.php'))
                    assert rd[a]['errs'] == 0, f'{name} r{ridx} {a} errs={rd[a]["errs"]}'
                if rd['ck28_full']['rps'] > rd['stock']['rps']:
                    wins += 1
                rounds.append(rd)
            st = avg_metrics(rounds, 'stock', keys)
            fl = avg_metrics(rounds, 'ck28_full', keys)
            speedup = round(fl['rps'] / st['rps'], 3)
            p50_pct = round((fl['p50_ms'] - st['p50_ms']) / st['p50_ms'] * 100.0, 1)
            cpu_pct = round((fl['fpm_cpu_ms'] - st['fpm_cpu_ms']) / st['fpm_cpu_ms'] * 100.0, 1)
            ins_pct = round((fl['fpm_ins_m'] - st['fpm_ins_m']) / st['fpm_ins_m'] * 100.0, 1)
            pss_d = round(fl['pss_mib'] - st['pss_mib'], 2)
            print(f"  {name:20s} | RPS {st['rps']:7.1f} -> {fl['rps']:7.1f} ({speedup:.2f}x, {wins}/4) "
                  f"| p50 {st['p50_ms']:.2f}->{fl['p50_ms']:.2f}ms ({p50_pct:+.1f}%) "
                  f"| CPU {st['fpm_cpu_ms']:.2f}->{fl['fpm_cpu_ms']:.2f}ms ({cpu_pct:+.1f}%) "
                  f"| INS {st['fpm_ins_m']:.2f}->{fl['fpm_ins_m']:.2f}M ({ins_pct:+.1f}%) | PSS {pss_d:+.2f} MiB", flush=True)
            out[name] = {'stock': st, 'ck28_full': fl, 'speedup': speedup, 'p50_delta_pct': p50_pct, 'cpu_delta_pct': cpu_pct, 'ins_delta_pct': ins_pct, 'pss_delta_mib': pss_d, 'round_wins': f'{wins}/4'}
    out['_laravel_snap_stat'] = Path(stat_l).read_text().strip() if os.path.exists(stat_l) else ''
    print(f"  Laravel snap stat: {out['_laravel_snap_stat']}", flush=True)
    assert 'active=1' in out['_laravel_snap_stat'], f"Laravel snapshot NOT active: {out['_laravel_snap_stat']}"

    # Symfony 7.4
    sym_scenarios = [
        ('symfony_auth_c4', [('GET', '/content/author/profile', {'X-Auth-Token': f'sym-tok-{(i%50)+1}'}, None) for i in range(600)], 4),
        ('symfony_mixed_c4', bpl.make_lab_b_workload(600, seed=2820), 4),
    ]
    stat_s = '/tmp/ck28-bench-sym-snap.stat'
    if os.path.exists(stat_s):
        os.unlink(stat_s)
    with ck21.FpmPool('c28-sst', PHP_STOCK, workers=4, autobind=False, pdo_reset=False, pin_cores='2,3,4,5') as p_st, \
         ck21.FpmPool('c28-sfl', PHP_CK28, workers=4, autobind=True, snapshot_boot=str(SNAP_DIR / 'symfony_deep_ppdo_boot.php'), pdo_reset=True, pin_cores='2,3,4,5', stat_file=stat_s) as p_fl:
        for name, reqs, conc in sym_scenarios:
            rounds, wins = [], 0
            for ridx, order in enumerate(orders):
                rd = {'round': ridx}
                for a in order:
                    if a == 'stock':
                        rd[a] = ck21.measure_burst(p_st.sock, p_st.master_pid, reqs, conc, ck21.build_symfony_fcgi, str(SYMFONY_DIR / 'public/index.php'))
                    else:
                        rd[a] = ck21.measure_burst(p_fl.sock, p_fl.master_pid, reqs, conc, ck21.build_symfony_fcgi, str(SNAP_DIR / 'symfony_entry.php'))
                    assert rd[a]['errs'] == 0, f'{name} r{ridx} {a} errs={rd[a]["errs"]}'
                if rd['ck28_full']['rps'] > rd['stock']['rps']:
                    wins += 1
                rounds.append(rd)
            st = avg_metrics(rounds, 'stock', keys)
            fl = avg_metrics(rounds, 'ck28_full', keys)
            speedup = round(fl['rps'] / st['rps'], 3)
            p50_pct = round((fl['p50_ms'] - st['p50_ms']) / st['p50_ms'] * 100.0, 1)
            cpu_pct = round((fl['fpm_cpu_ms'] - st['fpm_cpu_ms']) / st['fpm_cpu_ms'] * 100.0, 1)
            ins_pct = round((fl['fpm_ins_m'] - st['fpm_ins_m']) / st['fpm_ins_m'] * 100.0, 1)
            pss_d = round(fl['pss_mib'] - st['pss_mib'], 2)
            print(f"  {name:20s} | RPS {st['rps']:7.1f} -> {fl['rps']:7.1f} ({speedup:.2f}x, {wins}/4) "
                  f"| p50 {st['p50_ms']:.2f}->{fl['p50_ms']:.2f}ms ({p50_pct:+.1f}%) "
                  f"| CPU {st['fpm_cpu_ms']:.2f}->{fl['fpm_cpu_ms']:.2f}ms ({cpu_pct:+.1f}%) "
                  f"| INS {st['fpm_ins_m']:.2f}->{fl['fpm_ins_m']:.2f}M ({ins_pct:+.1f}%) | PSS {pss_d:+.2f} MiB", flush=True)
            out[name] = {'stock': st, 'ck28_full': fl, 'speedup': speedup, 'p50_delta_pct': p50_pct, 'cpu_delta_pct': cpu_pct, 'ins_delta_pct': ins_pct, 'pss_delta_mib': pss_d, 'round_wins': f'{wins}/4'}
    out['_symfony_snap_stat'] = Path(stat_s).read_text().strip() if os.path.exists(stat_s) else ''
    print(f"  Symfony snap stat: {out['_symfony_snap_stat']}", flush=True)
    assert 'active=1' in out['_symfony_snap_stat'], f"Symfony snapshot NOT active: {out['_symfony_snap_stat']}"
    return out


def run_wordpress_track():
    print('\n=== CK28 Track 3: WordPress 7.1.5 MariaDB 11.4.4 (NO Redis, 4 pinned workers, 4 rounds) ===', flush=True)
    variants = [
        {'key': 'stock', 'fpm': wp23.FPM_STOCK, 'ext': wp23.EXT_STOCK, 'script': str(WP_MYSQL / 'index.php'), 'docroot': str(WP_MYSQL)},
        {'key': 'ck28_full', 'fpm': wp23.FPM_V5SNAP, 'ext': wp23.EXT_V5SNAP, 'script': str(SNAP_DIR / 'wp_mysql_entry.php'), 'docroot': str(WP_MYSQL), 'autobind': True, 'snap_boot': str(SNAP_DIR / 'wp_mysql_deep_boot.php'), 'mysqli_reset': True},
    ]
    scenarios = [
        {'name': 'wp_post_c4', 'uris': ['/article-042/', '/article-105/'], 'c': 4, 'reqs': 160},
        {'name': 'wp_rest_c4', 'uris': ['/wp-json/wp/v2/posts?per_page=10'], 'c': 4, 'reqs': 200},
    ]
    return wp23.run_benchmark_track('CK28 WordPress 7.1.5 MariaDB', variants, scenarios, rounds=4)


def main():
    t0 = time.time()
    ab = run_autobind_track()
    ls = run_unified_laravel_symfony_track()
    wp = run_wordpress_track()
    summary = {
        'host': 'Hetzner CPX42 (AMD EPYC-Genoa, Linux 6.8, 4 pinned PHP-FPM workers)',
        'php_version': '8.4.28',
        'checkpoint': 'CK28 (post-CK26/CK27/CK28 hardening)',
        'elapsed_sec': round(time.time() - t0, 1),
        'autobind_standalone': ab,
        'unified_laravel_symfony': ls,
        'unified_wordpress_mariadb': wp,
    }
    out_path = LAB / 'bench/ck28_post_hardening_bench.json'
    out_path.write_text(json.dumps(summary, indent=2))
    print(f'\nCK28 POST-HARDENING BENCHMARK COMPLETE in {summary["elapsed_sec"]}s -> {out_path}', flush=True)


if __name__ == '__main__':
    main()
