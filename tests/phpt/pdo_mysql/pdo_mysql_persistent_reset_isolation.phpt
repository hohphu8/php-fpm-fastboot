--TEST--
pdo_mysql.persistent_reset=1 wipes user vars, temp tables, sql_mode, and uncommitted tx on persistent reuse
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
$defaultMode = (string)$pdo->query('SELECT @@SESSION.sql_mode')->fetchColumn();

$pdo->exec('CREATE TABLE IF NOT EXISTS phpt_pdo_tx (id INT PRIMARY KEY) ENGINE=InnoDB');
$pdo->exec('DELETE FROM phpt_pdo_tx');

$pdo->exec("SET @phpt_pdo_secret = 'LEAKED'");
$pdo->exec('CREATE TEMPORARY TABLE phpt_pdo_tmp (x INT)');
$pdo->exec('INSERT INTO phpt_pdo_tmp VALUES (77)');
$pdo->exec("SET SESSION sql_mode = 'ANSI_QUOTES'");
$pdo->beginTransaction();
$pdo->exec('INSERT INTO phpt_pdo_tx VALUES (1)');

// Drop local reference so persistent handle refcount returns to 1
unset($pdo);

// Reacquire persistent connection -> triggers COM_RESET_CONNECTION
$pdo2 = new PDO($dsn, $user, $pass, $opts);
$cid2 = (int)$pdo2->query('SELECT CONNECTION_ID()')->fetchColumn();
$var  = $pdo2->query('SELECT @phpt_pdo_secret')->fetchColumn();
$mode = (string)$pdo2->query('SELECT @@SESSION.sql_mode')->fetchColumn();
$cnt  = (int)$pdo2->query('SELECT COUNT(*) FROM phpt_pdo_tx')->fetchColumn();

$tmpGone = false;
try {
    $pdo2->query('SELECT x FROM phpt_pdo_tmp');
} catch (PDOException $e) {
    $tmpGone = true;
}

var_dump($cid1 === $cid2);
var_dump($var === null);
var_dump($tmpGone);
var_dump($mode === $defaultMode);
var_dump($cnt === 0);
var_dump($pdo2->inTransaction());

$pdo2->exec('DROP TABLE IF EXISTS phpt_pdo_tx');
?>
--EXPECT--
bool(true)
bool(true)
bool(true)
bool(true)
bool(true)
bool(false)
