#!/usr/bin/env python3
"""CK29 Production Validation Report Generator (with optional --anonymize for public publishing)."""
import argparse
import json
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--in', dest='inp', type=Path, default=Path('/var/log/php84-unified-telemetry/telemetry.jsonl'))
    ap.add_argument('--days', type=float, default=0.0, help='Restrict to last N days (0 = all samples)')
    ap.add_argument('--anonymize', action='store_true', help='Replace real pool names with pool_01..pool_NN')
    ap.add_argument('--json-out', type=Path, default=None)
    args = ap.parse_args()

    samples = [json.loads(ln) for ln in args.inp.read_text().splitlines() if ln.strip()]
    if not samples:
        raise SystemExit('No telemetry samples found.')
    if args.days > 0:
        cutoff = samples[-1]['ts'] - int(args.days * 86400)
        samples = [s for s in samples if s['ts'] >= cutoff]

    all_pools = sorted({p for s in samples for p in s.get('pools', {})})
    name_map = {p: (f'pool_{i+1:02d}' if args.anonymize else p) for i, p in enumerate(all_pools)}

    span_hours = round((samples[-1]['ts'] - samples[0]['ts']) / 3600.0, 2)
    per_pool = {}
    totals = {
        'requests': 0, 'http_5xx': 0, 'unexpected_worker_churn': 0,
        'master_restarts': 0, 'declines': 0, 'fatal_snap': 0, 'signal_exits': 0, 'oom_or_segv': 0,
    }
    for p in all_pools:
        label = name_map[p]
        series = [s['pools'][p] for s in samples if p in s.get('pools', {})]
        rss_vals = [x['avg_rss_anon_kib'] for x in series if x['worker_count'] > 0]
        pss_vals = [x['sum_pss_kib'] for x in series if x['worker_count'] > 0]
        fd_vals = [x['max_fds'] for x in series if x['worker_count'] > 0]
        reqs = sum(x.get('http', {}).get('total', 0) for x in series)
        h5 = sum(x.get('http', {}).get('5xx', 0) for x in series)
        churn = sum(x.get('unexpected_worker_churn', 0) for x in series)
        mres = sum(1 for x in series if x.get('master_restarted'))
        dec = sum(x.get('fpm_events', {}).get('declines', 0) for x in series)
        fat = sum(x.get('fpm_events', {}).get('fatal_snap', 0) for x in series)
        sig = sum(x.get('fpm_events', {}).get('signal_exits', 0) for x in series)
        seg = sum(x.get('fpm_events', {}).get('oom_or_segv', 0) for x in series)

        totals['requests'] += reqs
        totals['http_5xx'] += h5
        totals['unexpected_worker_churn'] += churn
        totals['master_restarts'] += mres
        totals['declines'] += dec
        totals['fatal_snap'] += fat
        totals['signal_exits'] += sig
        totals['oom_or_segv'] += seg

        per_pool[label] = {
            'samples': len(series),
            'workers': series[-1]['worker_count'] if series else 0,
            'requests': reqs,
            'http_5xx': h5,
            'unexpected_worker_churn': churn,
            'master_restarts': mres,
            'declines': dec,
            'fatal_snap': fat,
            'signal_exits': sig,
            'rss_anon_start_kib': rss_vals[0] if rss_vals else 0,
            'rss_anon_end_kib': rss_vals[-1] if rss_vals else 0,
            'rss_anon_max_kib': max(rss_vals) if rss_vals else 0,
            'pss_end_mib': round((pss_vals[-1] if pss_vals else 0) / 1024.0, 1),
            'fd_start': fd_vals[0] if fd_vals else 0,
            'fd_end': fd_vals[-1] if fd_vals else 0,
            'fd_max': max(fd_vals) if fd_vals else 0,
        }

    report = {
        'window_start': samples[0]['iso'],
        'window_end': samples[-1]['iso'],
        'samples': len(samples),
        'span_hours': span_hours,
        'pool_count': len(all_pools),
        'anonymized': args.anonymize,
        'totals': totals,
        'http_5xx_rate_pct': round((totals['http_5xx'] / totals['requests']) * 100.0, 4) if totals['requests'] else 0.0,
        'pools': per_pool,
    }
    print(f"CK29 Production Telemetry Report ({report['window_start']} -> {report['window_end']}, {span_hours}h, {len(samples)} samples, {len(all_pools)} pools)")
    print(f"  Requests={totals['requests']} | HTTP 5xx={totals['http_5xx']} ({report['http_5xx_rate_pct']}%) | Unexpected worker churn={totals['unexpected_worker_churn']} | Signal exits={totals['signal_exits']} | Fatal snap={totals['fatal_snap']} | Declines={totals['declines']}")
    for lbl, st in per_pool.items():
        print(f"  {lbl:16s} w={st['workers']} reqs={st['requests']:7d} 5xx={st['http_5xx']:3d} churn={st['unexpected_worker_churn']} sig={st['signal_exits']} dec={st['declines']} rss={st['rss_anon_start_kib']:.0f}->{st['rss_anon_end_kib']:.0f}KiB fd={st['fd_start']}->{st['fd_end']} (max {st['fd_max']})")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
