--TEST--
pdo_mysql.persistent_reset=1 transparently reconnects after server-side KILL
--EXTENSIONS--
pdo
pdo_mysql
--SKIPIF--
<?php
if (ini_get('pdo_mysql.persistent_reset') === false) die('skip pdo_mysql.persistent_reset directive not available');
if (!getenv('FASTBOOT_DB_HOST')) die('skip set FASTBOOT_DB_HOST/PORT/USER/PASS/NAME to run');
?>
--INI--
pdo_mysql.persistent_reset=1
--FILE--
<?php
$host = getenv('FASTBOOT_DB_HOST');
$port = getenv('FASTBOOT_DB_PORT') ?: '3306';
$user = getenv('FASTBOOT_DB_USER') ?: 'root';
$pass = getenv('FASTBOOT_DB_PASS') ?: '';
$db   = getenv('FASTBOOT_DB_NAME') ?: 'fastboot_test';
$dsn  = "mysql:host=$host;port=$port;dbname=$db;charset=utf8mb4";
$opts = [
    PDO::ATTR_PERSISTENT => true,
    PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
];

$pdo = new PDO($dsn, $user, $pass, $opts);
$cid1 = (int)$pdo->query('SELECT CONNECTION_ID()')->fetchColumn();
unset($pdo);

// Kill persistent connection from a separate non-persistent connection
$adm = new PDO($dsn, $user, $pass, [PDO::ATTR_PERSISTENT => false, PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
$adm->exec("KILL $cid1");
unset($adm);
usleep(50000);

// Reacquire persistent connection -> must detect dead peer and reconnect cleanly
$pdo2 = new PDO($dsn, $user, $pass, $opts);
$cid2 = (int)$pdo2->query('SELECT CONNECTION_ID()')->fetchColumn();
$val  = (int)$pdo2->query('SELECT 42')->fetchColumn();

var_dump($cid2 > 0 && $cid2 !== $cid1);
var_dump($val === 42);
?>
--EXPECT--
bool(true)
bool(true)
