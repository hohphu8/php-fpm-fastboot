#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
JOBS="${CK15_JOBS:-$(nproc)}"
CC_BIN="${CC:-}"
if [[ -z "$CC_BIN" ]]; then
  if command -v clang >/dev/null 2>&1; then CC_BIN=clang
  elif command -v gcc >/dev/null 2>&1; then CC_BIN=gcc
  else echo "ERROR: Neither clang nor gcc found. Install build-essential / clang." >&2; exit 1
  fi
fi

check_prereqs() {
  local missing=()
  for cmd in autoconf bison re2c make pkg-config python3 patch; do
    command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
  done
  if (( ${#missing[@]} > 0 )); then
    echo "ERROR: Missing build tools: ${missing[*]}" >&2
    echo "Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y build-essential clang autoconf bison re2c pkg-config libssl-dev zlib1g-dev libsqlite3-dev libonig-dev python3 patch" >&2
    echo "RHEL/Rocky/Fedora: sudo dnf install -y gcc clang autoconf bison re2c pkgconfig openssl-devel zlib-devel sqlite-devel oniguruma-devel python3 patch" >&2
    exit 1
  fi
  if pkg-config --exists oniguruma 2>/dev/null; then
    MBREGEX_FLAG="--enable-mbregex"
  else
    echo "ERROR: libonig (oniguruma) development package not found (required by Laravel orders.php mb_split)." >&2
    echo "Ubuntu/Debian: sudo apt-get install -y libonig-dev" >&2
    echo "RHEL/Rocky/Fedora: sudo dnf install -y oniguruma-devel" >&2
    exit 1
  fi
}

MBREGEX_FLAG=""
mkdir -p "$ROOT/build"

build_one() {
  local name="$1"
  local apply_patch="$2"
  local src="$ROOT/build/src-$name"
  local fpm="$src/sapi/fpm/php-fpm"
  local cli="$src/sapi/cli/php"

  if [[ -x "$fpm" && -x "$cli" && "${CK15_REBUILD:-0}" != "1" ]]; then
    echo "[build] Reusing existing $name binaries ($fpm)"
    return 0
  fi

  check_prereqs

  echo "[build] Extracting pinned php-src for $name..."
  rm -rf "$src"
  mkdir -p "$src"
  tar -xzf "$ROOT/php-src-pinned.tar.gz" -C "$src"

  if [[ "$apply_patch" == "yes" ]]; then
    echo "[build] Applying ck15_autobind_v3.patch..."
    patch -d "$src" -p1 < "$ROOT/ck15_autobind_v3.patch"
  fi

  echo "[build] Configuring $name with CC=$CC_BIN (-O2 -g -fno-omit-frame-pointer)..."
  (
    cd "$src"
    ./buildconf --force >/dev/null
    CC="$CC_BIN" CFLAGS="-O2 -g -fno-omit-frame-pointer" ./configure \
      --disable-all \
      --enable-cli \
      --enable-fpm \
      --disable-cgi \
      --disable-phpdbg \
      --enable-opcache-jit \
      --enable-phar \
      --with-zlib \
      --enable-filter \
      --enable-tokenizer \
      --enable-ctype \
      --with-iconv \
      --enable-mbstring \
      $MBREGEX_FLAG \
      --enable-pdo \
      --with-pdo-sqlite \
      --with-openssl \
      >"$ROOT/build/configure-$name.log" 2>&1
    echo "[build] Compiling $name with -j$JOBS..."
    make -j"$JOBS" >"$ROOT/build/make-$name.log" 2>&1
  )
  echo "[build] Built $name: $fpm"
}

build_one stock no
build_one v3 yes

echo "[build] Both stock and v3 binaries ready."
"$ROOT/build/src-stock/sapi/cli/php" -v | head -n 1
sha256sum "$ROOT/build/src-stock/sapi/fpm/php-fpm" "$ROOT/build/src-v3/sapi/fpm/php-fpm"
