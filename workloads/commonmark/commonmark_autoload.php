<?php
// Standalone Composer PSR-4 autoloader for the 3rd independent Composer app (CommonMark + Monolog).
// Uses ZERO Laravel and ZERO Symfony classes.
$vendor = realpath(__DIR__ . '/../../workloads/laravel/vendor');
require_once $vendor . '/composer/ClassLoader.php';

$loader = new \Composer\Autoload\ClassLoader($vendor);
$loader->setPsr4('League\\CommonMark\\', [$vendor . '/league/commonmark/src']);
$loader->setPsr4('League\\Config\\', [$vendor . '/league/config/src']);
$loader->setPsr4('Dflydev\\DotAccessData\\', [$vendor . '/dflydev/dot-access-data/src']);
$loader->setPsr4('Nette\\', [$vendor . '/nette/schema/src', $vendor . '/nette/utils/src']);
$loader->setPsr4('Psr\\EventDispatcher\\', [$vendor . '/psr/event-dispatcher/src']);
$loader->setPsr4('Psr\\Log\\', [$vendor . '/psr/log/src']);
$loader->setPsr4('Monolog\\', [$vendor . '/monolog/monolog/src/Monolog']);
$loader->addClassMap([
    'Nette\\Schema\\Kind' => $vendor . '/nette/schema/src/Schema/enums.php',
    'Nette\\Schema\\MergeMode' => $vendor . '/nette/schema/src/Schema/enums.php',
    'Nette\\InvalidArgumentException' => $vendor . '/nette/utils/src/exceptions.php',
    'Nette\\InvalidStateException' => $vendor . '/nette/utils/src/exceptions.php',
    'Nette\\MemberAccessException' => $vendor . '/nette/utils/src/exceptions.php',
    'Nette\\NotSupportedException' => $vendor . '/nette/utils/src/exceptions.php',
    'Nette\\OutOfRangeException' => $vendor . '/nette/utils/src/exceptions.php',
    'Nette\\ShouldNotHappenException' => $vendor . '/nette/utils/src/exceptions.php',
]);
$loader->register(false);

return $loader;
