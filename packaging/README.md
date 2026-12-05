# Production Packaging (`php84-unified-v5`)

Deploy **PHP 8.4.28 Unified v5 Stack** (`Auto-Bind v5` + `Snapshot v2+` + `pdo_mysql.persistent_reset` + `mysqli.persistent_reset`, **0% hardcoded library/framework names**) side-by-side under `/opt/php84-unified-v5` without touching your system/aaPanel PHP installation.

## What's Included
- **Full Extension Parity (50 modules)**: `opcache` (+ Tracing JIT + Auto-Bind v5 + Snapshot v2+), `pdo_mysql` (+ `COM_RESET_CONNECTION`), `mysqli` (+ `COM_RESET_CONNECTION`), `gd` (JPEG/FreeType/WebP), `sodium`, `soap`, `intl`, `bcmath`, `mbstring`, `curl`, `openssl`, `zip`, `zlib`, `exif`, `fileinfo`, `sqlite3`, `pdo_sqlite`, `redis`, `igbinary`, `zstd`, `pcntl`, `sockets`, `ftp`, `gettext`, `shmop`, `sysvsem`.
- **Zero-touch Side-by-Side Layout**:
  - Runtime: `/opt/php84-unified-v5`
  - Configs & app templates: `/etc/php84-unified-v5`
  - Systemd template: `/lib/systemd/system/php84-unified-fpm@.service`
  - Helper CLI: `php84-unified-ctl {version|modules|config}`

---

## Option 1: Build & Install `.deb` Package (Ubuntu 24.04 / Debian 12+)

```bash
# Build side-by-side runtime + .deb package from PHP 8.4.28 source + patches/php84/unified_stack.patch
python3 packaging/build_deb.py

# Install on target server (zero conflict with system or aaPanel PHP)
sudo dpkg -i php84-unified-v5_8.4.28-1_amd64.deb
php84-unified-ctl config
```

## Option 2: Docker Image (Out-of-the-Box FPM on Port 9000)

The Docker image bundles `/etc/php84-unified-v5/php.ini` and `/etc/php84-unified-v5/php-fpm.conf` listening on `0.0.0.0:9000` with `opcache.autobind=1`, `pdo_mysql.persistent_reset=1`, and `mysqli.persistent_reset=1` enabled by default.

```bash
# 1. Build image locally
docker build -f packaging/Dockerfile -t php-fpm-fastboot:8.4.28 .

# 2. Verify runtime version, FPM config, and fastboot directives
docker run --rm php-fpm-fastboot:8.4.28 \
  /opt/php84-unified-v5/sbin/php-fpm -t \
  --fpm-config /etc/php84-unified-v5/php-fpm.conf \
  -c /etc/php84-unified-v5/php.ini

docker run --rm php-fpm-fastboot:8.4.28 \
  php84-unified -c /etc/php84-unified-v5/php.ini -d opcache.enable_cli=1 -r '
    var_dump(
      opcache_get_configuration()["directives"]["opcache.autobind"],
      ini_get("pdo_mysql.persistent_reset"),
      ini_get("mysqli.persistent_reset")
    );
  '

# 3. Run PHP-FPM on port 9000 (Mode A: Auto-Bind + Persistent DB Reset, zero app edits)
docker run -d --name fastboot-fpm -p 9000:9000 \
  -v /path/to/app:/var/www/html \
  php-fpm-fastboot:8.4.28

# 4. Optional Mode B (+ Snapshot): mount boot.php and enable opcache.snapshot_boot
docker run -d --name fastboot-snap -p 9000:9000 \
  -v /path/to/app:/var/www/html \
  -v /path/to/boot.php:/etc/php84-unified-v5/apps/boot.php:ro \
  php-fpm-fastboot:8.4.28 \
  /opt/php84-unified-v5/sbin/php-fpm --nodaemonize \
  --fpm-config /etc/php84-unified-v5/php-fpm.conf \
  -c /etc/php84-unified-v5/php.ini \
  -d opcache.snapshot_boot=/etc/php84-unified-v5/apps/boot.php
```

---

## Attaching a Real App (Zero App Code Edits, 1-Second Rollback)

### Mode A: Auto-Bind v5 + Safe Persistent DB Only (Zero Snapshot Config)
Point your Nginx or Apache vhost's PHP-FPM socket to the new pool (0 changes to app code or `.htaccess`):

```apache
# Apache (.htaccess preserved 100%)
<FilesMatch \.php$>
    SetHandler "proxy:unix:/run/php84-unified-v5/myapp.sock|fcgi://localhost"
</FilesMatch>
```

### Mode B: Full Stack (+ Engine-Level Pre-Booted Request Snapshot v2+)
1. Copy external boot & entry templates (keeps your app repo 100% clean):
   ```bash
   sudo mkdir -p /etc/php84-unified-v5/apps/myapp
   sudo cp /etc/php84-unified-v5/templates/laravel_boot.php  /etc/php84-unified-v5/apps/myapp/boot.php
   sudo cp /etc/php84-unified-v5/templates/laravel_entry.php /etc/php84-unified-v5/apps/myapp/entry.php
   sudo sed -i 's|__APP_ROOT__|/var/www/myapp|g' /etc/php84-unified-v5/apps/myapp/*.php
   sudo chown -R www-data:www-data /etc/php84-unified-v5/apps/myapp
   ```
2. Create dedicated FPM pool `/etc/php84-unified-v5/pools/myapp.conf`:
   ```ini
   [global]
   pid = /run/php84-unified-v5/myapp.pid
   error_log = /var/log/php84-unified-myapp.log
   daemonize = no

   [myapp]
   user = www-data
   group = www-data
   listen = /run/php84-unified-v5/myapp.sock
   listen.owner = www-data
   listen.group = www-data
   listen.mode = 0660
   pm = static
   pm.max_children = 4
   clear_env = no
   php_admin_value[opcache.autobind] = 1
   php_admin_value[opcache.snapshot_boot] = /etc/php84-unified-v5/apps/myapp/boot.php
   ```
3. Enable and start the isolated pool:
   ```bash
   sudo systemctl enable --now php84-unified-fpm@myapp
   ```
4. Route PHP requests to `/run/php84-unified-v5/myapp.sock` with `SCRIPT_FILENAME=/etc/php84-unified-v5/apps/myapp/entry.php` (Nginx `fastcgi_param SCRIPT_FILENAME` or Apache `ProxyPassMatch` / `SetHandler`).
5. **Instant Rollback**: revert the single socket line in Nginx/Apache and reload; your original PHP-FPM pool was never modified.
