<?php

declare(strict_types=1);

// The Unix build of SQLite from static-php-cli's v3 branch at commit
// 2f8eeec211e1527c4b00df5733c4292a44a5fafb, static-php-cli's code under the MIT
// license, Copyright (c) 2022-2023 Jerry Ma. It replaces the build of
// static-php-cli 3.0.0, whose configure arguments the autosetup script of
// SQLite 3.48 and later refuses.

namespace Fadogen\SpcRegistry;

use StaticPHP\Attribute\Package\BuildFor;
use StaticPHP\Attribute\Package\Library;
use StaticPHP\Package\LibraryPackage;
use StaticPHP\Runtime\Executor\UnixAutoconfExecutor;

#[Library('sqlite')]
class sqlite
{
    #[BuildFor('Darwin')]
    #[BuildFor('Linux')]
    public function buildUnix(LibraryPackage $lib): void
    {
        UnixAutoconfExecutor::create($lib)
            ->appendEnv([
                'CFLAGS' => '-DSQLITE_ENABLE_COLUMN_METADATA=1',
            ])
            // autosetup, SQLite's configure since 3.48, rejects these and builds PIC itself.
            ->removeConfigureArgs('--with-pic', '--enable-pic')
            // Let autosetup detect and record the libraries needed to link SQLite.
            ->configure('LIBS=')
            ->make();
        $lib->patchPkgconfPrefix(['sqlite3.pc']);
    }
}
