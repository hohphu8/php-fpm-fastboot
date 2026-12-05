--TEST--
OPcache Auto-Bind: PHP 8.4 property hooks, asymmetric visibility, and lazy objects
--EXTENSIONS--
opcache
--SKIPIF--
<?php
if (PHP_VERSION_ID < 80400) die('skip requires PHP 8.4+');
if (!function_exists('opcache_get_configuration')) die('skip opcache required');
$cfg = opcache_get_configuration();
if (!isset($cfg['directives']['opcache.autobind'])) die('skip opcache.autobind directive not available');
?>
--INI--
opcache.enable_cli=1
opcache.autobind=1
opcache.memory_consumption=64
--FILE--
<?php
$dir = __DIR__ . '/autobind_php84_tmp';
@mkdir($dir, 0777, true);

file_put_contents($dir . '/HookedEntity.php', <<<'PHP'
<?php
namespace Php84Ab;

class HookedEntity {
    public private(set) string $code;
    public string $label {
        get => strtoupper($this->label);
        set => trim($value);
    }
    public string $summary {
        get => $this->code . ':' . $this->label;
    }
    public function __construct(string $code, string $label) {
        $this->code = $code;
        $this->label = $label;
    }
}
PHP);

file_put_contents($dir . '/LazyBox.php', <<<'PHP'
<?php
namespace Php84Ab;

class LazyBox {
    public string $payload;
    public function __construct(string $payload) {
        $this->payload = $payload;
    }
}
PHP);

spl_autoload_register(static function (string $class) use ($dir): void {
    if (str_starts_with($class, 'Php84Ab\\')) {
        $file = $dir . '/' . substr($class, strlen('Php84Ab\\')) . '.php';
        if (is_file($file)) {
            require $file;
        }
    }
});

$e = new \Php84Ab\HookedEntity('fb84', '  fastboot  ');
echo $e->summary, "\n";

$rc = new ReflectionClass(\Php84Ab\LazyBox::class);
$ghost = $rc->newLazyGhost(function (\Php84Ab\LazyBox $obj): void {
    $obj->__construct('hydrated-ghost');
});
var_dump($rc->isUninitializedLazyObject($ghost));
echo $ghost->payload, "\n";
var_dump($rc->isUninitializedLazyObject($ghost));
?>
--CLEAN--
<?php
$dir = __DIR__ . '/autobind_php84_tmp';
@unlink($dir . '/HookedEntity.php');
@unlink($dir . '/LazyBox.php');
@rmdir($dir);
?>
--EXPECT--
fb84:FASTBOOT
bool(true)
hydrated-ghost
bool(false)
