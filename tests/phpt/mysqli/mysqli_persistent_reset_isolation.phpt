--TEST--
mysqli.persistent_reset=1 wipes user vars, temp tables, sql_mode, and uncommitted tx on persistent reuse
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

$m1 = new mysqli('p:' . $host, $user, $pass, $db, $port);
$cid1 = $m1->thread_id;
$defaultMode = $m1->query('SELECT @@SESSION.sql_mode')->fetch_row()[0];

$m1->query('CREATE TABLE IF NOT EXISTS phpt_mysqli_tx (id INT PRIMARY KEY) ENGINE=InnoDB');
$m1->query('DELETE FROM phpt_mysqli_tx');

$m1->query("SET @phpt_m_secret = 'LEAKED'");
$m1->query('CREATE TEMPORARY TABLE phpt_m_tmp (x INT)');
$m1->query('INSERT INTO phpt_m_tmp VALUES (88)');
$m1->query("SET SESSION sql_mode = 'ANSI_QUOTES'");
$m1->begin_transaction();
$m1->query('INSERT INTO phpt_mysqli_tx VALUES (1)');

// Return link to persistent pool -> sends COM_RESET_CONNECTION
$m1->close();

$m2 = new mysqli('p:' . $host, $user, $pass, $db, $port);
$cid2 = $m2->thread_id;
$var  = $m2->query('SELECT @phpt_m_secret')->fetch_row()[0];
$mode = $m2->query('SELECT @@SESSION.sql_mode')->fetch_row()[0];
$cnt  = (int)$m2->query('SELECT COUNT(*) FROM phpt_mysqli_tx')->fetch_row()[0];

$tmpGone = false;
try {
    $m2->query('SELECT x FROM phpt_m_tmp');
} catch (mysqli_sql_exception $e) {
    $tmpGone = true;
}

var_dump($cid1 === $cid2);
var_dump($var === null);
var_dump($tmpGone);
var_dump($mode === $defaultMode);
var_dump($cnt === 0);

$m2->query('DROP TABLE IF EXISTS phpt_mysqli_tx');
$m2->close();
?>
--EXPECT--
bool(true)
bool(true)
bool(true)
bool(true)
bool(true)
