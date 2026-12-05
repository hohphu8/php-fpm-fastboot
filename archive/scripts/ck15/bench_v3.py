"""CK15 Auto-Bind v3 Primary Benchmark (6 balanced time-matched groups × 7 arms):
Includes direct v3-vs-v2 ablation, stock-fileovr control, same-binary disabled & lookup controls,
3 independent Composer applications (Laravel, Symfony, CommonMark), 3-tenant mixed worker,
and 2 non-Composer controls (WordPress, Render)."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ck13/scripts'))
import harness as h

os.sched_setaffinity(0, {2})

CK15 = Path(__file__).resolve().parents[1]
CK14 = CK15.parent / 'ck14'
h.WORKLOADS = CK15 / 'workloads'
REFS = json.loads((CK15 / 'raw/vm-references.json').read_text())
V2_BIN = CK14 / 'build/php-fpm-autobind'
V3_BIN = CK15 / 'build/php-fpm-autobind-v3'

ARMS = ['stock-default', 'aa-stock', 'stock-fileovr', 'v2-autobind', 'v3-disabled', 'v3-lookup', 'v3-autobind']


def arm_spec(arm):
    if arm in ('stock-default', 'aa-stock'):
        return h.STOCK_FPM, [], {}
    if arm == 'stock-fileovr':
        return h.STOCK_FPM, ['opcache.enable_file_override=1'], {}
    if arm == 'v2-autobind':
        return V2_BIN, [], {'CK14_AUTOBIND': '1'}
    if arm == 'v3-disabled':
        return V3_BIN, [], {'CK15_AUTOBIND': '0'}
    if arm == 'v3-lookup':
        return V3_BIN, [], {'CK15_AUTOBIND': 'lookup'}
    if arm == 'v3-autobind':
        return V3_BIN, [], {'CK15_AUTOBIND': '1'}
    raise ValueError(arm)


def run_suite(workloads, out_jsonl, out_summary, blocks=6, seed_base=15100):
    rows = []
    with out_jsonl.open('w') as out:
        for wl, routes, W, S, width in workloads:
            N = W + S
            seq = h.make_sequence(routes, N)
            for b in range(blocks):
                rng = random.Random(seed_base + b * 31 + sum(ord(c) for c in wl))
                start_order = list(ARMS); rng.shuffle(start_order)
                slice_base = list(ARMS); rng.shuffle(slice_base)
                with ExitStack() as stack:
                    pools = {}
                    for arm in start_order:
                        binary, ini, env = arm_spec(arm)
                        pools[arm] = stack.enter_context(h.fpm_pool(binary=binary, ini_extra=ini, env=env, mode='tracing'))
                    snaps = {arm: {0: h.read_snapshot(pools[arm][1], pools[arm][2])} for arm in ARMS}

                    for j, lo in enumerate(range(0, N, width)):
                        hi = min(N, lo + width)
                        shift = j % len(slice_base)
                        for arm in slice_base[shift:] + slice_base[:shift]:
                            sock, pid, fds, _ = pools[arm]
                            for idx in range(lo, hi):
                                r = seq[idx]
                                data = h.fcgi_request(sock, r)
                                if hashlib.sha256(data).hexdigest() != REFS[r]:
                                    raise ValueError(f'Hash mismatch {wl}/{arm}/{r}')
                                if idx + 1 == W:
                                    snaps[arm][W] = h.read_snapshot(pid, fds)
                            if hi == N:
                                snaps[arm][N] = h.read_snapshot(pid, fds)

                    for arm in ARMS:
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

    contrasts = [
        ('aa-stock',      'stock-default', 'A/A stock control'),
        ('stock-fileovr', 'stock-default', 'Stock opcache.enable_file_override=1'),
        ('v3-disabled',   'stock-default', 'v3 disabled (CK15_AUTOBIND=0)'),
        ('v3-lookup',     'v3-disabled',   'v3 lookup-only overhead'),
        ('v3-autobind',   'stock-default', 'v3 AUTO-BIND vs stock-default'),
        ('v3-autobind',   'stock-fileovr', 'v3 AUTO-BIND vs stock file_override=1'),
        ('v3-autobind',   'v3-disabled',   'v3 AUTO-BIND vs same-binary disabled'),
        ('v3-autobind',   'v2-autobind',   'v3 vs v2 (direct C link gain)'),
    ]
    summary = {}
    for wl, routes, W, S, width in workloads:
        N = W + S
        by_b = {}
        for r in rows:
            if r['workload'] == wl:
                by_b.setdefault(r['block'], {})[r['arm']] = r
        summary[wl] = {'arms': {}, 'contrasts': {}}
        print(f'\n==================== CK15 v3: {wl} (W={W}, S={S}, {blocks} groups) ====================')
        for arm in ARMS:
            rs = [by_b[b][arm] for b in range(blocks)]
            st_ms = sum(r['steady_d']['cpu_s'] for r in rs) / blocks / S * 1000
            cm_ms = sum(r['cum']['cpu_s'] for r in rs) / blocks / N * 1000
            u_ms = sum(r['steady_d']['user_s'] for r in rs) / blocks / S * 1000
            sy_ms = sum(r['steady_d']['sys_s'] for r in rs) / blocks / S * 1000
            ins_m = sum(r['steady_d']['pmu']['ins']['scaled'] for r in rs) / blocks / S / 1e6
            cyc_m = sum(r['steady_d']['pmu']['cyc']['scaled'] for r in rs) / blocks / S / 1e6
            pss = sum(r['mem']['Pss'] for r in rs) / blocks / 1024
            jit_k = sum(r['jit']['buffer_size'] - r['jit']['buffer_free'] for r in rs) / blocks / 1024
            summary[wl]['arms'][arm] = {
                'steady_ms': round(st_ms, 4), 'cum_ms': round(cm_ms, 4),
                'user_ms': round(u_ms, 4), 'sys_ms': round(sy_ms, 4),
                'ins_m': round(ins_m, 3), 'cyc_m': round(cyc_m, 3), 'cpi': round(cyc_m / ins_m, 3),
                'pss_mib': round(pss, 2), 'jit_kib': round(jit_k, 1),
            }
            print(f'  {arm:14s}: st={st_ms:7.3f}ms (u={u_ms:6.3f},s={sy_ms:5.3f}) cum={cm_ms:7.3f}ms '
                  f'ins={ins_m:6.2f}M cyc={cyc_m:6.2f}M CPI={cyc_m/ins_m:.3f} PSS={pss:5.1f}MiB')
        for tr, ct, desc in contrasts:
            st_cpu = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['cpu_s'] / by_b[b][ct]['steady_d']['cpu_s'] for b in range(blocks)])
            cm_cpu = h.bootstrap_saving_ci([by_b[b][tr]['cum']['cpu_s'] / by_b[b][ct]['cum']['cpu_s'] for b in range(blocks)])
            st_ins = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['ins']['scaled'] / by_b[b][ct]['steady_d']['pmu']['ins']['scaled'] for b in range(blocks)])
            st_cyc = h.bootstrap_saving_ci([by_b[b][tr]['steady_d']['pmu']['cyc']['scaled'] / by_b[b][ct]['steady_d']['pmu']['cyc']['scaled'] for b in range(blocks)])
            wins = sum(1 for b in range(blocks) if by_b[b][tr]['steady_d']['cpu_s'] < by_b[b][ct]['steady_d']['cpu_s'])
            summary[wl]['contrasts'][f'{tr}_vs_{ct}'] = {
                'desc': desc,
                'steady_cpu': [round(x * 100, 2) for x in st_cpu],
                'cum_cpu': [round(x * 100, 2) for x in cm_cpu],
                'steady_ins': [round(x * 100, 2) for x in st_ins],
                'steady_cyc': [round(x * 100, 2) for x in st_cyc],
                'wins': f'{wins}/{blocks}',
            }
            print(f'  {desc:38s}: stCPU={st_cpu[0]*100:+6.2f}% [{st_cpu[1]*100:+6.2f},{st_cpu[2]*100:+6.2f}] ({wins}/{blocks}) | '
                  f'cumCPU={cm_cpu[0]*100:+6.2f}% | stINS={st_ins[0]*100:+6.2f}% | stCYC={st_cyc[0]*100:+6.2f}%')
    out_summary.write_text(json.dumps(summary, indent=2))


if __name__ == '__main__':
    workloads = [
        ('laravel-multi',    ['orders', 'orders-summary'],           80, 400, 40),
        ('symfony-multi',    ['symfony', 'symfony-alt'],             80, 400, 40),
        ('commonmark-multi', ['commonmark', 'commonmark-alt'],       80, 400, 40),
        ('laravel-alt',      ['orders-alt'],                         80, 320, 40),
        ('symfony-report',   ['symfony-report'],                     80, 320, 40),
        ('mixed-3tenant',    ['orders', 'symfony', 'commonmark'],    90, 360, 45),
        ('wp-multi',         ['wordpress', 'wordpress-search'],      24, 24,  6),
        ('render-multi',     ['render', 'render-alt'],               40, 80,  20),
    ]
    run_suite(workloads, CK15 / 'raw/autobind_v3.jsonl', CK15 / 'raw/autobind_v3_summary.json', blocks=6, seed_base=15100)
