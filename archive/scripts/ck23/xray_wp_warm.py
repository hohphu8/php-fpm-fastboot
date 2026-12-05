#!/usr/bin/env python3
"""Warm FPM OPcache X-Ray breakdown of WordPress 7.1.5 on real MariaDB 11.4.4."""
import json
import os
import socket
import struct
import subprocess
import time

FPM = '/opt/pab-lab/php84-stock/sbin/php-fpm'
SOCK = '/tmp/ck23-xray.sock'
CONF = '/tmp/ck23-xray.conf'
INI = '/tmp/ck23-xray.ini'
SCRIPT = '/tmp/ck23_xray_ep.php'

open(INI, 'w').write('''zend_extension=opcache
opcache.enable=1
opcache.memory_consumption=256
opcache.interned_strings_buffer=32
opcache.max_accelerated_files=20000
opcache.validate_timestamps=1
opcache.revalidate_freq=2
opcache.jit=tracing
opcache.jit_buffer_size=64M
memory_limit=256M
display_errors=1
''')
open(CONF, 'w').write(f'''[global]
pid = /tmp/ck23-xray.pid
error_log = /tmp/ck23-xray.log
daemonize = no
[www]
user = www
group = www
listen = {SOCK}
listen.owner = www
listen.group = www
listen.mode = 0666
pm = static
pm.max_children = 1
''')
open(SCRIPT, 'w').write(r'''<?php
define('SAVEQUERIES', true);
define('WP_USE_THEMES', true);
$uri = $_GET['u'] ?? '/';
$_SERVER['HTTP_HOST'] = '127.0.0.1:18080';
$_SERVER['SERVER_NAME'] = '127.0.0.1';
$_SERVER['SERVER_PORT'] = '18080';
$_SERVER['REQUEST_URI'] = $uri;
$_SERVER['REQUEST_METHOD'] = 'GET';
$_SERVER['REMOTE_ADDR'] = '127.0.0.1';
$_SERVER['PHP_SELF'] = '/index.php';

$t0 = hrtime(true);
require '/opt/pab-lab/apps/wordpress-mysql/wp-load.php';
$t1 = hrtime(true);
global $wpdb;
$q_boot = count($wpdb->queries);

if (str_starts_with($uri, '/wp-json/')) {
    $t_r0 = hrtime(true);
    $srv = rest_get_server();
    $routes = $srv->get_routes();
    $t_r1 = hrtime(true);
    $req = new WP_REST_Request('GET', '/wp/v2/posts');
    $req->set_param('per_page', 10);
    $resp = $srv->dispatch($req);
    $body = wp_json_encode($resp->get_data());
    $t3 = hrtime(true);
    echo json_encode([
        'uri'=>$uri, 'total_ms'=>round(($t3-$t0)/1e6,2),
        'boot_ms'=>round(($t1-$t0)/1e6,2), 'boot_pct'=>round(100*($t1-$t0)/($t3-$t0),1),
        'rest_routes_ms'=>round(($t_r1-$t_r0)/1e6,2),
        'rest_dispatch_ms'=>round(($t3-$t_r1)/1e6,2),
        'queries'=>count($wpdb->queries), 'sql_ms'=>round(array_sum(array_column($wpdb->queries,1))*1000,2),
        'bytes'=>strlen($body), 'routes_cnt'=>count($routes),
        'mem_kib'=>round(memory_get_usage(false)/1024),
    ]);
    exit;
}

wp();
$t2 = hrtime(true);
$q_wp = count($wpdb->queries) - $q_boot;

$t_tj0 = hrtime(true);
$css = wp_get_global_stylesheet();
$t_tj1 = hrtime(true);

ob_start();
require_once ABSPATH . WPINC . '/template-loader.php';
$body = ob_get_clean();
$t3 = hrtime(true);
echo json_encode([
    'uri'=>$uri, 'total_ms'=>round(($t3-$t0)/1e6,2),
    'boot_ms'=>round(($t1-$t0)/1e6,2), 'boot_pct'=>round(100*($t1-$t0)/($t3-$t0),1),
    'wp_ms'=>round(($t2-$t1)/1e6,2),
    'theme_json_css_ms'=>round(($t_tj1-$t_tj0)/1e6,2),
    'tpl_rest_ms'=>round(($t3-$t_tj1)/1e6,2),
    'queries'=>count($wpdb->queries), 'q_boot'=>$q_boot, 'q_wp'=>$q_wp, 'q_tpl'=>count($wpdb->queries)-$q_boot-$q_wp,
    'sql_ms'=>round(array_sum(array_column($wpdb->queries,1))*1000,2),
    'bytes'=>strlen($body), 'css_bytes'=>strlen($css), 'mem_kib'=>round(memory_get_usage(false)/1024),
]);
''')

def fcgi(uri):
    params = {
        'SCRIPT_FILENAME': SCRIPT, 'REQUEST_METHOD': 'GET',
        'QUERY_STRING': f'u={uri}', 'REQUEST_URI': f'/?u={uri}',
        'SERVER_PROTOCOL': 'HTTP/1.1', 'REMOTE_ADDR': '127.0.0.1',
        'SERVER_NAME': '127.0.0.1', 'SERVER_PORT': '18080',
    }
    def rec(t, c):
        pad = (-len(c)) & 7
        return struct.pack('!BBHHBx', 1, t, 1, len(c), pad) + c + b'\x00'*pad
    def enc_p(k, v):
        kb, vb = k.encode(), v.encode()
        def el(n): return bytes([n]) if n < 128 else struct.pack('!I', n | 0x80000000)
        return el(len(kb)) + el(len(vb)) + kb + vb
    pb = b''.join(enc_p(k, v) for k, v in params.items())
    req = rec(1, struct.pack('!HB5x', 1, 0)) + rec(4, pb) + rec(4, b'') + rec(5, b'')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK)
    s.sendall(req)
    out = b''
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
        if rt == 6: out += body[:cl]
        elif rt == 3: break
    s.close()
    return out.decode('utf-8', 'replace')

p = subprocess.Popen([FPM, '-c', INI, '-y', CONF, '-F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
for _ in range(50):
    if os.path.exists(SOCK): break
    time.sleep(0.1)
try:
    for u in ['/', '/article-042/', '/category/php-internals/', '/wp-json/wp/v2/posts?per_page=10']:
        for _ in range(5): fcgi(u)
        samples = []
        for _ in range(7):
            raw = fcgi(u)
            body = raw.split('\r\n\r\n', 1)[-1]
            if not body.strip().startswith('{'):
                print('RAW NON-JSON for', u, ':', raw[:400])
                break
            samples.append(json.loads(body))
        if samples:
            med = sorted(samples, key=lambda x: x['total_ms'])[len(samples)//2]
            print(json.dumps(med), flush=True)
finally:
    p.terminate()
    p.wait()
    for f in [SOCK, CONF, INI, SCRIPT, '/tmp/ck23-xray.pid', '/tmp/ck23-xray.log']:
        if os.path.exists(f): os.unlink(f)
