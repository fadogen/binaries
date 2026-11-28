<?php
/**
 * Let SPC extract PECL imap into PHP releases that removed it from core.
 *
 * PHP 8.4 and 8.5 tarballs still ship ext/imap/tests/oom_imap_mime_header_decode.phpt.
 * SPC 2.8.5 treats an existing php-src/ext/imap directory as PHP < 8.4's bundled
 * extension and skips the ext-imap source, so the build later misses config.m4.
 * A directory without config.m4 is never a buildable extension, so it is removed
 * before SPC extracts extension sources. PHP 8.3 keeps its bundled imap untouched.
 */

if (patch_point() !== 'before-exts-extract') {
    return;
}

$imap = SOURCE_PATH . '/php-src/ext/imap';
if (is_dir($imap) && !file_exists($imap . '/config.m4')) {
    logger()->info('Removing orphaned php-src/ext/imap so SPC extracts PECL imap');
    \SPC\store\FileSystem::removeDir($imap);
}
