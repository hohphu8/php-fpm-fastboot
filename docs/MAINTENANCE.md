# Upstream Maintenance, Versioning, Rollback & Production Telemetry

This runtime tracks upstream PHP 8.4.x point releases via self-contained patches in `patches/php84/`.

## Versioning Scheme

- Format: `<php-version>+fastboot-<rev>` (for example, `8.4.28+fastboot-1`).
- Every commit is checked by `.github/workflows/ci.yml`:
  1. Patch hygiene audit (zero hardcoded framework names, zero internal checkpoint markers, zero banner comments).
  2. Clean `patch --dry-run` on pristine upstream PHP 8.4.x source.
  3. NTS build, official PHPT (`ext/opcache`, `ext/spl`, `ext/standard/tests/dir`), soundness/lifecycle gates (`verification/verify_gates.py`), and differential Snapshot PHPT (`verification/verify_diff_phpt_snapshot.py`).
  4. ZTS build (`--enable-zts`) verifying clean compile-time exclusion of Auto-Bind and Snapshot with zero warnings.

## Rebasing onto a New PHP 8.4.x Security Release

1. Dry-run all PHP 8.4 patches and run NTS + ZTS test builds:
   ```bash
   python3 packaging/rebase_upstream_php.py --version 8.4.29 --build-check
   ```
2. Rebuild the side-by-side `.deb` package:
   ```bash
   python3 packaging/build_deb.py --php-version 8.4.29
   ```
3. Canary rollout (restart one pool first, check HTTP status and FPM error log, then roll out remaining pools):
   ```bash
   sudo dpkg -i php84-unified-v5_8.4.29*.deb
   sudo systemctl restart php84-unified-fpm@<canary_pool>
   for u in $(systemctl list-units --type=service --state=running 'php84-unified-fpm@*' --no-legend | awk '{print $1}'); do
     sudo systemctl restart "$u"
   done
   ```

## Rollback Procedures

Because `/opt/php84-unified-v5` installs side-by-side without replacing system PHP packages:

1. **Disable Snapshot on a single pool (keep Auto-Bind and Persistent DB)**:
   Comment out `php_admin_value[opcache.snapshot_boot]` in `/etc/php84-unified-v5/pools/<pool>.conf` and run `systemctl restart php84-unified-fpm@<pool>`. The external `entry.php` falls back automatically to the standard framework front controller.
2. **Revert a single site to stock PHP-FPM**:
   Change `fastcgi_pass` in the Nginx vhost back to the stock PHP-FPM socket and run `nginx -t && systemctl reload nginx`.
3. **Downgrade the runtime package globally**:
   Install the previous `.deb` file (`dpkg -i php84-unified-v5_<prev>.deb`) and restart the `php84-unified-fpm@*` services.

## Passive Production Telemetry

The scripts in `packaging/telemetry/` run every 5 minutes via systemd timer to track worker PID churn, `RssAnon`/`PSS`, FD counts, FPM error-log events, and incremental Nginx HTTP 5xx rates across all running pools:

```bash
sudo cp packaging/telemetry/collect_telemetry.py packaging/telemetry/report_telemetry.py /opt/php84-unified-v5/bin/
sudo cp packaging/telemetry/php84-unified-telemetry.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now php84-unified-telemetry.timer

# Export an anonymized public-safe summary at Day 7 / 14 / 30:
sudo python3 /opt/php84-unified-v5/bin/report_telemetry.py --anonymize --days 7
```
