#!/usr/bin/env python3
r"""CK23: Build Unified Zero-Hardcode PHP 8.4.28 Stack:
  1. Auto-Bind v5 (100% generic, 0 hardcoded library/framework names)
  2. Engine-Level Pre-Booted Request Snapshot v2+ (multi-chunk up to 32 MiB,
     pinned chunk protection, post-MINIT table restore, SplObjectStorage/WeakMap/Reflection,
     EG(persistent_list) preservation)
  3. Safe Persistent PDO (`pdo_mysql.persistent_reset`, COM_RESET_CONNECTION + ~1 us poll(fd,0))
  4. Safe Persistent mysqli (`mysqli.persistent_reset`, COM_RESET_CONNECTION + ~1 us poll(fd,0))

Builds:
  - Release: `/opt/pab-lab/php84-v5-snap` (from fresh `/opt/pab-lab/build/src-v5-snap` + phpredis)
  - Debug+ASan+UBSan: updates `/opt/pab-lab/build/src-snap-asan` -> `/opt/pab-lab/php84-snap-asan`
Exports & Zero-Hardcode Audits:
  - `/opt/pab-lab/php84_ck23_mysqli_persistent_reset.patch` (standalone ext/mysqli/ patch)
  - `/opt/pab-lab/php84_ck23_unified_v5_stack.patch`        (full unified diff vs stock php-8.4-base)
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

LAB = Path('/opt/pab-lab')
SRC_BASE = LAB / 'src/php-8.4-base'
SRC_UNIFIED = LAB / 'build/src-v5-snap'
SRC_ASAN = LAB / 'build/src-snap-asan'
PREFIX_UNIFIED = LAB / 'php84-v5-snap'
PREFIX_ASAN = LAB / 'php84-snap-asan'


def patch_once(path: Path, old: str, new: str, marker: str):
    txt = path.read_text()
    if marker in txt:
        return False
    if old not in txt:
        raise RuntimeError(f'Anchor not found in {path}:\n{old[:240]}')
    if txt.count(old) != 1:
        raise RuntimeError(f'Anchor matched {txt.count(old)} times in {path}')
    path.write_text(txt.replace(old, new, 1))
    return True


MYSQLI_RESET_FUNC = r'''
#ifndef PHP_WIN32
#include <poll.h>
#endif

/* CK23: Send COM_RESET_CONNECTION (0x1f) to wipe @user_vars, TEMPORARY TABLEs, open txns/locks,
 * session vars, prepared statements, and LAST_INSERT_ID() for strict shared-nothing isolation. */
enum_func_status php_mysqli_send_reset_connection(MYSQLND_CONN_DATA *conn)
{
	if (!conn || !conn->payload_decoder_factory || conn->state.state != CONN_READY) {
		return FAIL;
	}
	enum_func_status ret = conn->payload_decoder_factory->m.send_command(
		conn->payload_decoder_factory, COM_RESET_CONNECTION, NULL, 0, TRUE,
		&conn->state, conn->error_info, conn->upsert_status, conn->stats,
		conn->m->send_close, conn);
	if (PASS == ret) {
		ret = conn->payload_decoder_factory->m.send_command_handle_response(
			conn->payload_decoder_factory, PROT_OK_PACKET, TRUE, COM_RESET_CONNECTION, TRUE,
			conn->error_info, conn->upsert_status, &conn->last_message);
	}
	if (PASS == ret && conn->upsert_status) {
		conn->upsert_status->affected_rows = 0;
		conn->upsert_status->last_insert_id = 0;
	}
	return ret;
}

/* {{{ php_mysqli_close */'''

OLD_MYSQLI_CLOSE_BODY = r'''				mysqlnd_end_psession(mysql->mysql);

				if (MyG(rollback_on_cached_plink) &&
					FAIL == mysqlnd_rollback(mysql->mysql, TRANS_COR_NO_OPT, NULL))
				{
					mysqli_close(mysql->mysql, close_type);
				} else {
					zend_ptr_stack_push(&plist->free_links, mysql->mysql);
					MyG(num_inactive_persistent)++;
				}'''

NEW_MYSQLI_CLOSE_BODY = r'''				if (MyG(persistent_reset)) {
					enum_func_status reset_ret = (mysql->mysql && mysql->mysql->data)
						? php_mysqli_send_reset_connection(mysql->mysql->data)
						: FAIL;
					mysqlnd_end_psession(mysql->mysql);
					if (FAIL == reset_ret) {
						plist->reset_ok = false;
						mysqli_close(mysql->mysql, close_type);
					} else {
						zend_ptr_stack_push(&plist->free_links, mysql->mysql);
						MyG(num_inactive_persistent)++;
						plist->reset_ok = true;
						plist->last_reset_time = time(NULL);
					}
				} else {
					mysqlnd_end_psession(mysql->mysql);

					if (MyG(rollback_on_cached_plink) &&
						FAIL == mysqlnd_rollback(mysql->mysql, TRANS_COR_NO_OPT, NULL))
					{
						mysqli_close(mysql->mysql, close_type);
					} else {
						zend_ptr_stack_push(&plist->free_links, mysql->mysql);
						MyG(num_inactive_persistent)++;
					}
				}'''

OLD_MYSQLI_REUSE = r'''#ifndef MYSQLI_NO_CHANGE_USER_ON_PCONNECT
							if (!mysqli_change_user_silent(mysql->mysql, username, passwd, dbname, passwd_len)) {
#else
							if (!mysql_ping(mysql->mysql)) {
#endif'''

NEW_MYSQLI_REUSE = r'''							bool reused_ok = false;
							if (MyG(persistent_reset) && mysql->mysql && mysql->mysql->data) {
								MYSQLND_CONN_DATA *conn = mysql->mysql->data;
#ifndef PHP_WIN32
								if (plist->reset_ok && (time(NULL) - plist->last_reset_time) <= 2 && conn->vio && conn->vio->data) {
									php_stream *netstream = conn->vio->data->m.get_stream(conn->vio);
									int fd = -1;
									if (netstream && php_stream_cast(netstream, PHP_STREAM_AS_FD_FOR_SELECT | PHP_STREAM_CAST_INTERNAL, (void *)&fd, 1) == SUCCESS && fd >= 0) {
										struct pollfd pfd;
										pfd.fd = fd;
										pfd.events = POLLIN | POLLERR | POLLHUP;
										pfd.revents = 0;
										if (poll(&pfd, 1, 0) == 0) {
											plist->reset_ok = false;
											reused_ok = true;
										}
									}
								}
#endif
								if (!reused_ok) {
									plist->reset_ok = false;
									reused_ok = (PASS == php_mysqli_send_reset_connection(conn));
								}
							} else {
#ifndef MYSQLI_NO_CHANGE_USER_ON_PCONNECT
								reused_ok = !mysqli_change_user_silent(mysql->mysql, username, passwd, dbname, passwd_len);
#else
								reused_ok = !mysql_ping(mysql->mysql);
#endif
							}
							if (reused_ok) {'''


def apply_mysqli_reset_patch(src: Path):
    # 1. ext/mysqli/php_mysqli_structs.h
    patch_once(
        src / 'ext/mysqli/php_mysqli_structs.h',
        'typedef struct {\n\tzend_ptr_stack free_links;\n} mysqli_plist_entry;',
        'typedef struct {\n\tzend_ptr_stack free_links;\n\tbool reset_ok;\n\ttime_t last_reset_time;\n} mysqli_plist_entry;\n\n'
        'enum_func_status php_mysqli_send_reset_connection(MYSQLND_CONN_DATA *conn);',
        'php_mysqli_send_reset_connection',
    )
    patch_once(
        src / 'ext/mysqli/php_mysqli_structs.h',
        '\tbool \t\t\t\trollback_on_cached_plink;\nZEND_END_MODULE_GLOBALS(mysqli)',
        '\tbool \t\t\t\trollback_on_cached_plink;\n\tbool \t\t\t\tpersistent_reset;\nZEND_END_MODULE_GLOBALS(mysqli)',
        'persistent_reset;',
    )

    # 2. ext/mysqli/mysqli.c
    patch_once(
        src / 'ext/mysqli/mysqli.c',
        '\tSTD_PHP_INI_BOOLEAN("mysqli.rollback_on_cached_plink",\t"0",PHP_INI_SYSTEM,\t\tOnUpdateBool,\t\trollback_on_cached_plink,\tzend_mysqli_globals,\t\tmysqli_globals)',
        '\tSTD_PHP_INI_BOOLEAN("mysqli.rollback_on_cached_plink",\t"0",PHP_INI_SYSTEM,\t\tOnUpdateBool,\t\trollback_on_cached_plink,\tzend_mysqli_globals,\t\tmysqli_globals)\n'
        '\tSTD_PHP_INI_BOOLEAN("mysqli.persistent_reset",\t"0",PHP_INI_SYSTEM,\t\tOnUpdateBool,\t\tpersistent_reset,\tzend_mysqli_globals,\t\tmysqli_globals)',
        'mysqli.persistent_reset',
    )

    # 3. ext/mysqli/mysqli_api.c
    patch_once(
        src / 'ext/mysqli/mysqli_api.c',
        '/* {{{ php_mysqli_close */',
        MYSQLI_RESET_FUNC.strip(),
        'php_mysqli_send_reset_connection',
    )
    patch_once(
        src / 'ext/mysqli/mysqli_api.c',
        OLD_MYSQLI_CLOSE_BODY,
        NEW_MYSQLI_CLOSE_BODY,
        'MyG(persistent_reset)',
    )

    # 4. ext/mysqli/mysqli_nonapi.c
    patch_once(
        src / 'ext/mysqli/mysqli_nonapi.c',
        '#include "php_mysqli_structs.h"',
        '#ifndef PHP_WIN32\n#include <poll.h>\n#endif\n#include "php_mysqli_structs.h"',
        '#include <poll.h>',
    )
    patch_once(
        src / 'ext/mysqli/mysqli_nonapi.c',
        OLD_MYSQLI_REUSE,
        NEW_MYSQLI_REUSE,
        'MyG(persistent_reset)',
    )


def tighten_pdo_reset_state(src: Path):
    p = src / 'ext/pdo_mysql/mysql_driver.c'
    txt = p.read_text()
    old = 'conn->state.state < CONN_READY || conn->state.state == CONN_QUIT_SENT'
    new = 'conn->state.state != CONN_READY'
    if old in txt:
        p.write_text(txt.replace(old, new, 1))


def export_diff(base: Path, mod: Path, rel_files, out_path: Path):
    chunks = []
    for rel in rel_files:
        a = base / rel
        b = mod / rel
        r = subprocess.run(
            ['diff', '-u', str(a) if a.exists() else '/dev/null', str(b)],
            capture_output=True, text=True
        )
        if r.stdout:
            chunks.append(r.stdout.replace(str(base) + '/', 'a/').replace(str(mod) + '/', 'b/'))
    out_path.write_text(''.join(chunks))
    print(f'Exported {out_path} ({out_path.stat().st_size} bytes)', flush=True)


def audit_zero_hardcode(patch_path: Path):
    forbidden = [
        'Composer', 'ClassLoader', 'prefixDirsPsr4', 'fallbackDirsPsr4',
        'prefixesPsr0', 'classMap', 'apcuPrefix', 'missingClasses',
        'AliasLoader', 'Illuminate', 'Symfony', 'WordPress',
    ]
    txt = patch_path.read_text()
    hits = [tok for tok in forbidden if re.search(re.escape(tok), txt, re.IGNORECASE)]
    print(f'Zero-hardcode audit {patch_path.name}: {len(hits)} hits -> {hits}', flush=True)
    if hits:
        raise RuntimeError(f'Forbidden symbols in {patch_path}: {hits}')


def build_phpredis(prefix: Path, build_name: str):
    rd_src = LAB / 'src/phpredis'
    rd_bld = LAB / f'build/{build_name}'
    if rd_bld.exists():
        shutil.rmtree(rd_bld)
    shutil.copytree(rd_src, rd_bld)
    subprocess.run([str(prefix / 'bin/phpize')], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(
        ['./configure', f'--with-php-config={prefix}/bin/php-config', '--enable-redis-igbinary=no'],
        cwd=rd_bld, stdout=subprocess.DEVNULL, check=True
    )
    subprocess.run(['make', '-j8'], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'install'], cwd=rd_bld, stdout=subprocess.DEVNULL, check=True)
    print(f'Installed phpredis for {prefix}', flush=True)


def main():
    import sys
    sys.path.insert(0, str(LAB))
    import build_php84_snap_v2
    import build_php84_ck21

    # 1. Fresh copy from clean php-8.4-base
    if SRC_UNIFIED.exists():
        print(f'Cleaning previous {SRC_UNIFIED} ...', flush=True)
        shutil.rmtree(SRC_UNIFIED)
    print(f'Copying {SRC_BASE} -> {SRC_UNIFIED} ...', flush=True)
    shutil.copytree(SRC_BASE, SRC_UNIFIED)

    # 2. Apply Auto-Bind v5 patch (0% Composer hardcode)
    print('Applying Auto-Bind v5 patch ...', flush=True)
    subprocess.run(
        ['patch', '-p1', '-i', str(LAB / 'php84_autobind_v5.patch')],
        cwd=SRC_UNIFIED, check=True
    )

    # 3. Apply Snapshot v2+ patches (0% framework hardcode)
    print('Applying Snapshot v2 patches ...', flush=True)
    build_php84_snap_v2.apply_snap_patches(SRC_UNIFIED)

    # 4. Apply CK21 patches (pdo_mysql.persistent_reset + SplObjectStorage/WeakMap/Reflection + persistent_list preserve)
    print('Applying CK21 patches ...', flush=True)
    build_php84_ck21.apply_ck21_patches(SRC_UNIFIED)
    tighten_pdo_reset_state(SRC_UNIFIED)

    # 5. Apply CK23 mysqli.persistent_reset patch
    print('Applying CK23 mysqli.persistent_reset patch ...', flush=True)
    apply_mysqli_reset_patch(SRC_UNIFIED)

    # 6. Configure, compile, install Release unified build
    print(f'Configuring & building Release -> {PREFIX_UNIFIED} ...', flush=True)
    subprocess.run(['./buildconf', '--force'], cwd=SRC_UNIFIED, stdout=subprocess.DEVNULL, check=True)
    env = os.environ.copy()
    env['CC'] = 'clang'
    env['CFLAGS'] = '-O2 -g -fno-omit-frame-pointer'
    cfg_cmd = [
        './configure',
        f'--prefix={PREFIX_UNIFIED}',
        '--enable-fpm', '--with-fpm-user=www', '--with-fpm-group=www',
        '--enable-cli', '--disable-cgi', '--disable-phpdbg',
        '--enable-opcache', '--enable-opcache-jit',
        '--enable-mbstring', '--enable-mbregex', '--enable-intl',
        '--enable-bcmath', '--enable-exif', '--enable-pcntl',
        '--enable-sockets', '--enable-fileinfo', '--enable-phar',
        '--enable-ctype', '--enable-filter', '--enable-tokenizer',
        '--enable-dom', '--enable-xml', '--enable-simplexml',
        '--enable-xmlreader', '--enable-xmlwriter', '--enable-session',
        '--with-pdo-mysql=mysqlnd', '--with-mysqli=mysqlnd', '--enable-pdo',
        '--with-pdo-sqlite', '--with-sqlite3',
        '--with-curl', '--with-openssl', '--with-zlib', '--with-zip', '--with-iconv',
    ]
    subprocess.run(cfg_cmd, cwd=SRC_UNIFIED, env=env, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', '-j8'], cwd=SRC_UNIFIED, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'install'], cwd=SRC_UNIFIED, stdout=subprocess.DEVNULL, check=True)
    print(f'Installed {PREFIX_UNIFIED} OK!', flush=True)

    # 7. Build phpredis for unified Release
    build_phpredis(PREFIX_UNIFIED, 'phpredis-v5-snap')

    # 8. Sync all modified files into existing ASan+UBSan+ZEND_DEBUG build tree and rebuild incrementally!
    sync_files = [
        'Zend/zend_alloc.h',
        'Zend/zend_alloc.c',
        'ext/spl/php_spl.h',
        'ext/spl/php_spl.c',
        'ext/opcache/ZendAccelerator.h',
        'ext/opcache/zend_accelerator_module.c',
        'ext/opcache/ZendAccelerator.c',
        'main/php_main.h',
        'main/main.c',
        'main/php_snapshot_impl.h',
        'sapi/fpm/fpm/fpm_main.c',
        'ext/pdo_mysql/php_pdo_mysql_int.h',
        'ext/pdo_mysql/pdo_mysql.c',
        'ext/pdo_mysql/mysql_driver.c',
        'ext/mysqli/php_mysqli_structs.h',
        'ext/mysqli/mysqli.c',
        'ext/mysqli/mysqli_api.c',
        'ext/mysqli/mysqli_nonapi.c',
    ]
    print(f'Syncing {len(sync_files)} unified files into {SRC_ASAN} and rebuilding ASan+UBSan+ZEND_DEBUG ...', flush=True)
    for rel in sync_files:
        shutil.copy2(SRC_UNIFIED / rel, SRC_ASAN / rel)
    subprocess.run(['make', '-j8'], cwd=SRC_ASAN, stdout=subprocess.DEVNULL, check=True)
    subprocess.run(['make', 'install'], cwd=SRC_ASAN, stdout=subprocess.DEVNULL, check=True)
    print(f'Installed updated ASan+UBSan+ZEND_DEBUG {PREFIX_ASAN} OK!', flush=True)

    # 9. Export clean diffs & run zero-hardcode audits
    mysqli_files = [
        'ext/mysqli/php_mysqli_structs.h',
        'ext/mysqli/mysqli.c',
        'ext/mysqli/mysqli_api.c',
        'ext/mysqli/mysqli_nonapi.c',
    ]
    pdo_files = [
        'ext/pdo_mysql/php_pdo_mysql_int.h',
        'ext/pdo_mysql/pdo_mysql.c',
        'ext/pdo_mysql/mysql_driver.c',
    ]
    p_mysqli = LAB / 'php84_ck23_mysqli_persistent_reset.patch'
    p_pdo = LAB / 'php84_ck21_pdo_persistent_reset.patch'
    p_unified = LAB / 'php84_ck23_unified_v5_stack.patch'
    export_diff(SRC_BASE, SRC_UNIFIED, mysqli_files, p_mysqli)
    export_diff(SRC_BASE, SRC_UNIFIED, pdo_files, p_pdo)
    export_diff(SRC_BASE, SRC_UNIFIED, sync_files, p_unified)
    audit_zero_hardcode(p_mysqli)
    audit_zero_hardcode(p_pdo)
    audit_zero_hardcode(p_unified)

    # Quick smoke check of INI directives
    out = subprocess.check_output([
        str(PREFIX_UNIFIED / 'bin/php'),
        '-d', 'opcache.enable_cli=1',
        '-d', 'opcache.autobind=1',
        '-d', 'pdo_mysql.persistent_reset=1',
        '-d', 'mysqli.persistent_reset=1',
        '-r', 'echo json_encode(["autobind"=>ini_get("opcache.autobind"),"snap"=>ini_get("opcache.snapshot_boot"),"pdo_reset"=>ini_get("pdo_mysql.persistent_reset"),"mysqli_reset"=>ini_get("mysqli.persistent_reset")]);'
    ], text=True)
    print('Release INI smoke:', out, flush=True)
    print('CK23 UNIFIED V5 STACK BUILD COMPLETE!', flush=True)


if __name__ == '__main__':
    main()
