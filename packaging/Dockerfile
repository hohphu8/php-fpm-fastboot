# Multi-stage Dockerfile for PHP 8.4.28 Unified v5 Stack (Auto-Bind v5 + Snapshot v2+ + Safe Persistent PDO/mysqli)
FROM ubuntu:24.04 AS builder

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    autoconf bison build-essential ca-certificates clang curl pkg-config re2c xz-utils \
    libcurl4-openssl-dev libfreetype6-dev libicu-dev libjpeg-turbo8-dev libonig-dev \
    libpng-dev libsodium-dev libsqlite3-dev libssl-dev libwebp-dev libxml2-dev libzip-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY patches/php84/unified_stack.patch /build/unified_stack.patch

RUN curl -fsSL https://www.php.net/distributions/php-8.4.28.tar.xz -o php.tar.xz \
    && tar -xf php.tar.xz \
    && mv php-8.4.28 php-src \
    && cd php-src \
    && patch -p1 < /build/unified_stack.patch \
    && CC=clang CFLAGS="-O2 -g -fno-omit-frame-pointer" ./configure \
        --prefix=/opt/php84-unified-v5 \
        --with-config-file-path=/etc/php84-unified-v5 \
        --with-config-file-scan-dir=/etc/php84-unified-v5/conf.d \
        --enable-fpm --with-fpm-user=www-data --with-fpm-group=www-data \
        --enable-cli --disable-cgi --disable-phpdbg \
        --enable-opcache --enable-opcache-jit \
        --enable-gd --with-freetype --with-jpeg --with-webp --with-sodium \
        --enable-soap --enable-ftp --with-gettext --enable-shmop --enable-sysvsem \
        --enable-mbstring --enable-mbregex --enable-intl --enable-bcmath --enable-exif \
        --enable-pcntl --enable-sockets --enable-fileinfo --enable-phar \
        --enable-ctype --enable-filter --enable-tokenizer --enable-dom --enable-xml \
        --enable-simplexml --enable-xmlreader --enable-xmlwriter --enable-session \
        --with-pdo-mysql=mysqlnd --with-mysqli=mysqlnd --enable-pdo \
        --with-pdo-sqlite --with-sqlite3 --with-curl --with-openssl --with-zlib --with-zip --with-iconv \
    && make -j"$(nproc)" \
    && make install

FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libcurl4t64 libfreetype6 libicu74 libjpeg-turbo8 libonig5 \
    libpng16-16t64 libsodium23 libsqlite3-0 libssl3t64 libwebp7 libxml2 libzip4t64 zlib1g \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/php84-unified-v5 /opt/php84-unified-v5
COPY packaging/templates /etc/php84-unified-v5/templates
COPY packaging/docker/php.ini /etc/php84-unified-v5/php.ini
COPY packaging/docker/php-fpm.conf /etc/php84-unified-v5/php-fpm.conf
RUN mkdir -p /etc/php84-unified-v5/conf.d /etc/php84-unified-v5/pools /etc/php84-unified-v5/apps /var/www/html \
    && ln -s /opt/php84-unified-v5/bin/php /usr/local/bin/php84-unified

WORKDIR /var/www/html
EXPOSE 9000
CMD ["/opt/php84-unified-v5/sbin/php-fpm", "--nodaemonize", "--fpm-config", "/etc/php84-unified-v5/php-fpm.conf", "-c", "/etc/php84-unified-v5/php.ini"]
