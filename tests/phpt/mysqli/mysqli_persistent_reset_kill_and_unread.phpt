--TEST--
mysqli.persistent_reset=1 discards dirty unread sockets and transparently reconnects after server-side KILL
--EXTENSIONS--
mysqli
--SKIPIF--
<?php
if (ini_get('mysqli.persistent_reset') === false) die('skip mysqli.persistent_reset directive not available');
if (!getenv('FASTBOOT_DB_HOST')) die('skip set FASTBOOT_DB_HOST/PORT/USER/PASS/NAME to run');
?>
--INI--
mysqli.allow_persistent=1
mysqli.persistent_reset=1
--FILE--
<?php
mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT);
$host = getenv('FASTBOOT_DB_HOST');
$port = (int)(getenv('FASTBOOT_DB_PORT') ?: 3306);
$user = getenv('FASTBOOT_DB_USER') ?: 'root';
$pass = getenv('FASTBOOT_DB_PASS') ?: '';
$db   = getenv('FASTBOOT_DB_NAME') ?: 'fastboot_test';

// Part 1: leave unbuffered unread result set active on close -> dirty socket discarded cleanly
$m1 = new mysqli('p:' . $host, $user, $pass, $db, $port);
$cid1 = $m1->thread_id;
$m1->real_query('SELECT 1 UNION SELECT 2 UNION SELECT 3');
$res = $m1->use_result();
$row = $res->fetch_row();
$m1->close(); // conn state is not CONN_READY -> php_mysqli_close discards socket instead of pooling
unset($res);

$m2 = new mysqli('p:' . $host, $user, $pass, $db, $port);
$cid2 = $m2->thread_id;
$v2 = (int)$m2->query('SELECT 99')->fetch_row()[0];
var_dump($cid2 > 0 && $cid2 !== $cid1);
var_dump($v2 === 99);

// Part 2: return clean link (reset_ok=true), then KILL from server side within 2s -> poll(fd,0) detects dead peer
$m2->close();
$adm = new mysqli($host, $user, $pass, $db, $port);
$adm->query("KILL $cid2");
$adm->close();
usleep(50000);

$m3 = new mysqli('p:' . $host, $user, $pass, $db, $port);
$cid3 = $m3->thread_id;
$v3 = (int)$m3->query('SELECT 77')->fetch_row()[0];
var_dump($cid3 > 0 && $cid3 !== $cid2);
var_dump($v3 === 77);
$m3->close();
?>
--EXPECT--
bool(true)
bool(true)
bool(true)
bool(true)
