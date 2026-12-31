import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _decode_single_quoted_js(literal):
    """Decode the body of a single-quoted JS string; fail on an unescaped quote or break."""
    out = []
    index = 0
    while index < len(literal):
        char = literal[index]
        if char == "\\":
            nxt = literal[index + 1]
            if nxt == "x":
                out.append(chr(int(literal[index + 2:index + 4], 16)))
                index += 4
                continue
            out.append(nxt)
            index += 2
            continue
        if char in ("'", "\n", "\r"):
            raise AssertionError(f"unescaped {char!r} in JS literal {literal!r}")
        out.append(char)
        index += 1
    return "".join(out)


WIN_HOST = Path(__file__).resolve().parent.parent / 'native' / 'native_host_win.c'


def _win_host_source():
    return WIN_HOST.read_text(encoding='utf-8')


def _win_function(source, signature):
    """One helper's definition, from its signature to its closing brace."""
    start = source.index(signature)
    return source[start:source.index('\n}\n', start) + 3]


def _c_literal(text):
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


@unittest.skipIf(
    sys.platform != "linux",
    "native_host.c is WebKitGTK/GTK3 and needs the GTK development files; "
    "Windows uses the WebView2 host and macOS the WKWebView host",
)
class TestNativeHost(unittest.TestCase):
    def _compile_argument_harness(self, directory):
        """Compile the native argument/dispatch helpers without opening GTK."""
        root_dir = Path(__file__).resolve().parent.parent
        harness = Path(directory) / "native_argument_harness.c"
        harness.write_text(
            r'''
#define main native_host_program_main
#include "@@NATIVE_SOURCE@@"
#undef main

static void emit_request(const char *name, int argc, char **argv) {
    NativeRequest request = {NATIVE_REQUEST_NONE, NULL};
    NativeArgsResult result = native_request_from_argv(argc, argv, &request);
    printf("%s_result=%d\n", name, result);
    if (result == NATIVE_ARGS_REQUEST) {
        char *url = native_authenticated_url(&request);
        char *ipc = native_request_to_uri(&request);
        printf("%s_url=%s\n", name, url ? url : "");
        printf("%s_ipc=%s\n", name, ipc ? ipc : "");
        g_free(url);
        g_free(ipc);
    }
    native_request_clear(&request);
}

int main(int argc, char **argv) {
    origin = g_strdup("http://127.0.0.1:4567");
    token = g_strdup("token-1234567890");
    if (argc > 1 && strcmp(argv[1], "api") == 0) {
        server_port = (guint16)strtoul(argv[2], NULL, 10);
        char *play[] = {"openbox", "--play", "game/id", NULL};
        NativeRequest request = {NATIVE_REQUEST_NONE, NULL};
        NativeArgsResult result = native_request_from_argv(3, play, &request);
        printf("api_ok=%d\n", result == NATIVE_ARGS_REQUEST &&
               dispatch_native_api_request(&request));
        native_request_clear(&request);
    } else {
        char *play[] = {"openbox", "--play", "game/id", NULL};
        char *search[] = {"openbox", "--uri", "openbox://search/a;echo pwned", NULL};
        char *bad[] = {"openbox", "--uri", "https://evil.example/launch/1", NULL};
        emit_request("play", 3, play);
        emit_request("search", 3, search);
        emit_request("bad", 3, bad);
    }
    g_free(origin);
    g_free(token);
    return 0;
}
'''.replace("@@NATIVE_SOURCE@@", str(root_dir / "native" / "native_host.c")),
            encoding="utf-8",
        )
        cflags = subprocess.check_output(
            ['pkg-config', '--cflags', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True,
        ).strip()
        libs = subprocess.check_output(
            ['pkg-config', '--libs', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True,
        ).strip()
        binary = Path(directory) / "native_argument_harness"
        result = subprocess.run(
            ['gcc', '-Wall', '-Wextra'] + cflags.split() +
            ['-o', str(binary), str(harness)] + libs.split(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"Harness compilation failed:\n{result.stderr}")
        return binary

    def _compile_icon_path_harness(self, directory):
        """Compile the bundled icon lookup without opening a GTK display."""
        root_dir = Path(__file__).resolve().parent.parent
        harness = Path(directory) / "native_icon_path_harness.c"
        harness.write_text(
            r'''
#define main native_host_program_main
#include "@@NATIVE_SOURCE@@"
#undef main

int main(int argc, char **argv) {
    if (argc != 2) {
        return 2;
    }
    web_app_path = argv[1];
    char *path = resolve_application_icon_path();
    if (!path) {
        return 1;
    }
    puts(path);
    g_free(path);
    return 0;
}
'''.replace("@@NATIVE_SOURCE@@", str(root_dir / "native" / "native_host.c")),
            encoding="utf-8",
        )
        cflags = subprocess.check_output(
            ['pkg-config', '--cflags', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True,
        ).strip()
        libs = subprocess.check_output(
            ['pkg-config', '--libs', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True,
        ).strip()
        binary = Path(directory) / "native_icon_path_harness"
        result = subprocess.run(
            ['gcc', '-Wall', '-Wextra'] + cflags.split() +
            ['-o', str(binary), str(harness)] + libs.split(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"Icon harness compilation failed:\n{result.stderr}")
        return binary

    def test_compiles(self):
        """native_host.c compiles without errors."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')
        
        cflags = subprocess.check_output(
            ['pkg-config', '--cflags', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True
        ).strip()
        libs = subprocess.check_output(
            ['pkg-config', '--libs', 'webkit2gtk-4.1', 'gtk+-3.0'],
            text=True
        ).strip()
        
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        # Compile
        compile_cmd = ['gcc', '-Wall', '-Wextra'] + cflags.split() + ['-o', '/tmp/test_native_host', 'native/native_host.c'] + libs.split()
        result = subprocess.run(
            compile_cmd,
            capture_output=True, text=True,
            cwd=root_dir,
            check=False
        )
        self.assertEqual(result.returncode, 0, f'Compilation failed:\n{result.stderr}')
    def test_boot_wait_uses_kernel_notification(self):
        """Boot wait should not add a fixed 100ms delay after every check."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root_dir, 'native', 'native_host.c'), encoding='utf-8') as handle:
            source = handle.read()
        parent_wait = source[source.index('wait_for_boot_files'):source.index('static gboolean\nboot_server')]
        self.assertIn('inotify_init1', parent_wait)
        self.assertIn('poll(&pfd', parent_wait)
        self.assertIn('waitpid(server_pid', parent_wait)
        self.assertNotIn('100 * 1000', parent_wait)

    def test_application_icon_uses_bundled_svg_for_source_and_installed_layouts(self):
        """Window and tray branding resolve the SVG beside the web app."""
        source = (Path(__file__).resolve().parent.parent / 'native' / 'native_host.c').read_text(
            encoding='utf-8'
        )
        self.assertIn('gtk_window_set_icon_from_file', source)
        self.assertIn('gtk_status_icon_new_from_file', source)
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = self._compile_icon_path_harness(root)
            layouts = [
                root / 'source-checkout',
                root / 'prefix' / 'share' / 'openbox',
            ]
            for share_dir in layouts:
                share_dir.mkdir(parents=True)
                (share_dir / 'web_app.py').write_text('# test\n', encoding='utf-8')
                (share_dir / 'openbox.svg').write_text('<svg/>\n', encoding='utf-8')
                resolved = subprocess.check_output(
                    [str(binary), str(share_dir / 'web_app.py')],
                    cwd=root,
                    text=True,
                ).strip()
                self.assertEqual(resolved, str(share_dir / 'openbox.svg'))

    def test_application_icon_falls_back_to_installed_icon_data(self):
        """Installed layouts without a share copy use the desktop icon asset."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = self._compile_icon_path_harness(root)
            share_dir = root / 'prefix' / 'share' / 'openbox'
            share_dir.mkdir(parents=True)
            (share_dir / 'web_app.py').write_text('# test\n', encoding='utf-8')
            data_dir = root / 'xdg-data'
            icon = data_dir / 'icons' / 'hicolor' / 'scalable' / 'apps' / 'io.openbox.GameLauncher.svg'
            icon.parent.mkdir(parents=True)
            icon.write_text('<svg/>\n', encoding='utf-8')
            env = os.environ.copy()
            env['XDG_DATA_HOME'] = str(root / 'xdg-user')
            env['XDG_DATA_DIRS'] = str(data_dir)
            resolved = subprocess.check_output(
                [str(binary), str(share_dir / 'web_app.py')],
                cwd=root,
                env=env,
                text=True,
            ).strip()
            self.assertEqual(resolved, str(icon))

    def test_single_instance_dispatches_forwarded_requests(self):
        """A running owner receives deeplinks, not only the legacy focus ping."""
        root_dir = Path(__file__).resolve().parent.parent
        source = (root_dir / 'native' / 'native_host.c').read_text(encoding='utf-8')
        self.assertIn('send_single_instance_request(sock_fd, request)', source)
        self.assertIn('g_str_has_prefix(message, "deeplink ")', source)
        self.assertIn('dispatch_native_request(&request)', source)
        self.assertNotIn('write(sock_fd, "focus\\n"', source)


    def test_socket_behavior(self):
        """Test the stale socket logic by simulating it."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')

        # Run the compiled binary briefly to test socket creation
        with tempfile.TemporaryDirectory() as d:
            env = os.environ.copy()
            env["OPENBOX_DATA_DIR"] = d
            fake_app = os.path.join(d, "fake_web_app.py")
            with open(fake_app, "w", encoding="utf-8") as handle:
                handle.write("import time\\ntime.sleep(10)\\n")
            env["OPENBOX_WEB_APP"] = fake_app
            
            sock_path = os.path.join(d, "openbox.sock")
            # Create a stale socket manually
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(sock_path)
            sock.close()
            
            # The instance should detect stale socket, unlink it, and bind its own.
            p1 = subprocess.Popen(['/tmp/test_native_host'], env=env, stderr=subprocess.PIPE)
            
            deadline = time.time() + 3
            connected = False
            while time.time() < deadline and not connected:
                test_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    test_sock.connect(sock_path)
                    test_sock.sendall(b"focus\n")
                    connected = True
                except Exception:
                    time.sleep(0.05)
                finally:
                    test_sock.close()
                if p1.poll() is not None:
                    break

            stderr = p1.stderr.read().decode(errors="replace") if p1.poll() is not None else ""
            self.assertTrue(connected, f"Failed to connect to the new socket: {stderr}")

            p1.terminate()
            p1.wait()
            if p1.stderr:
                p1.stderr.close()

    def test_native_args_build_authenticated_deeplink_and_safe_ipc(self):
        """Validated argv becomes the same authenticated UI/IPC request."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')

        with tempfile.TemporaryDirectory() as directory:
            binary = self._compile_argument_harness(directory)
            output = subprocess.check_output([str(binary)], text=True)

        values = dict(line.split('=', 1) for line in output.splitlines())
        self.assertEqual(values['play_result'], '1')
        self.assertEqual(
            values['play_url'],
            'http://127.0.0.1:4567/?token=token-1234567890&deeplink=showgame&id=game%2Fid',
        )
        self.assertEqual(values['play_ipc'], 'openbox://launch/game%2Fid')
        self.assertEqual(values['search_result'], '1')
        self.assertIn('deeplink=search&q=a%3Becho%20pwned', values['search_url'])
        self.assertEqual(values['search_ipc'], 'openbox://search/a%3Becho%20pwned')
        self.assertEqual(values['bad_result'], '2')

    def test_launch_request_posts_authenticated_api_payload(self):
        """The launch request posts to the host-channel launch path (ADR 0091)."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')

        captured = []

        class CaptureHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                length = int(self.headers['Content-Length'])
                captured.append((self.path, self.headers['X-OpenBox-Token'], self.rfile.read(length)))
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

        server = ThreadingHTTPServer(('127.0.0.1', 0), CaptureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                binary = self._compile_argument_harness(directory)
                result = subprocess.run(
                    [str(binary), 'api', str(server.server_address[1])],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                )
            self.assertIn('api_ok=1', result.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], '/api/host/launch')
        self.assertEqual(captured[0][1], 'token-1234567890')
        self.assertEqual(captured[0][2], b'{"game_id":"game/id"}')

    def test_dialog_result_json_keeps_utf8_and_passes_bridge_guard(self):
        """Picked paths with accents or ';' reach the page intact."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')
        root_dir = Path(__file__).resolve().parent.parent
        paths = [
            '/home/u/Téléchargements/roms',
            '/home/u/Games;Old/x*/y "q" \\ end',
        ]
        with tempfile.TemporaryDirectory() as directory:
            harness = Path(directory) / 'native_dialog_harness.c'
            harness.write_text(
                r'''
#define main native_host_program_main
#include "@@NATIVE_SOURCE@@"
#undef main

int main(int argc, char **argv) {
    for (int index = 1; index < argc; index++) {
        char *json = dialog_result_json(argv[index]);
        printf("%s\n", json);
        g_free(json);
    }
    return 0;
}
'''.replace("@@NATIVE_SOURCE@@", str(root_dir / "native" / "native_host.c")),
                encoding='utf-8',
            )
            flags = subprocess.check_output(
                ['pkg-config', '--cflags', '--libs', 'webkit2gtk-4.1', 'gtk+-3.0'],
                text=True,
            ).split()
            binary = Path(directory) / 'native_dialog_harness'
            compiled = subprocess.run(
                ['gcc', '-o', str(binary), str(harness)] + flags,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            output = subprocess.check_output([str(binary)] + paths, text=True)
        import json as _json
        lines = output.splitlines()
        self.assertEqual(len(lines), len(paths))
        for line, expected in zip(lines, paths, strict=True):
            # resolve_bridge drops payloads containing these; a legal
            # filename must never trigger that (the promise would hang).
            for marker in (';', '//', '*/'):
                self.assertNotIn(marker, line)
            self.assertEqual(
                _json.loads(line), {'path': expected, 'cancelled': False}
            )

    def test_bridge_id_escape_survives_quotes_backslashes_and_line_breaks(self):
        """A page id is spliced into a single-quoted JS literal; it must decode back to itself."""
        result = subprocess.run(
            ['pkg-config', '--exists', 'webkit2gtk-4.1'],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest('webkit2gtk-4.1 dev headers not available')
        root_dir = Path(__file__).resolve().parent.parent
        ids = ["plain-id", "it's", "back\\slash", "line\nbreak", "tab\tend", "'); alert(1); ('"]
        with tempfile.TemporaryDirectory() as directory:
            harness = Path(directory) / 'native_escape_harness.c'
            harness.write_text(
                r'''
#define main native_host_program_main
#include "@@NATIVE_SOURCE@@"
#undef main

int main(int argc, char **argv) {
    for (int index = 1; index < argc; index++) {
        char *escaped = js_single_quote_escape(argv[index]);
        printf("%s\n", escaped);
        g_free(escaped);
    }
    return 0;
}
'''.replace("@@NATIVE_SOURCE@@", str(root_dir / "native" / "native_host.c")),
                encoding='utf-8',
            )
            flags = subprocess.check_output(
                ['pkg-config', '--cflags', '--libs', 'webkit2gtk-4.1', 'gtk+-3.0'],
                text=True,
            ).split()
            binary = Path(directory) / 'native_escape_harness'
            compiled = subprocess.run(
                ['gcc', '-o', str(binary), str(harness)] + flags,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            output = subprocess.check_output([str(binary)] + ids, text=True)
        literals = output.splitlines()
        self.assertEqual(len(literals), len(ids))
        for literal, want in zip(literals, ids, strict=True):
            # The literal must be one token: every quote is escaped, no raw break.
            self.assertEqual(_decode_single_quoted_js(literal), want, literal)

    def test_signal_shutdown_covers_sigterm(self):
        """SIGTERM/SIGHUP must stop the server, which has its own pgid."""
        source = (Path(__file__).resolve().parent.parent / 'native' / 'native_host.c').read_text(
            encoding='utf-8'
        )
        self.assertIn('g_unix_signal_add(SIGTERM, on_signal, NULL)', source)
        self.assertIn('g_unix_signal_add(SIGHUP, on_signal, NULL)', source)
        self.assertNotIn('g_strescape(filename', source)

    def test_windows_host_dispatches_startup_request(self):
        """The first Windows instance must not drop its own --play/--uri."""
        source = (Path(__file__).resolve().parent.parent / 'native' / 'native_host_win.c').read_text(
            encoding='utf-8'
        )
        main_body = source[source.index('wWinMain('):]
        self.assertIn('native_request_copy(&g_pending_request, &startup_request)', main_body)
        self.assertLess(
            main_body.index('boot_server()'),
            main_body.index('native_request_copy(&g_pending_request, &startup_request)'),
        )
        dialog = source[source.index('handle_dialog(const char *id'):
                        source.index('apply_fullscreen(int enable)')]
        self.assertIn('\\\\u003b', dialog)

    def test_native_launcher_forwards_argv_verbatim(self):
        """The shell boundary preserves argv without evaluating its values."""
        root_dir = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            marker = directory / 'argv.txt'
            fake_host = directory / 'native-host'
            fake_host.write_text(
                '#!/bin/sh\n'
                ': > "$OPENBOX_ARGV_MARKER"\n'
                'for arg do printf \'%s\\n\' "$arg" >> "$OPENBOX_ARGV_MARKER"; done\n',
                encoding='utf-8',
            )
            fake_host.chmod(0o755)
            env = os.environ.copy()
            env['OPENBOX_NATIVE_HOST'] = str(fake_host)
            env['OPENBOX_ARGV_MARKER'] = str(marker)
            subprocess.run(
                [
                    str(root_dir / 'openbox-native.sh'),
                    '--play', 'game;$(touch should-not-exist)',
                    '--uri', 'openbox://search/a b',
                ],
                env=env,
                check=True,
                timeout=5,
            )
            self.assertEqual(
                marker.read_text(encoding='utf-8').splitlines(),
                ['--play', 'game;$(touch should-not-exist)', '--uri', 'openbox://search/a b'],
            )
            self.assertFalse((directory / 'should-not-exist').exists())


class TestNativeHostWindowsSecurity(unittest.TestCase):
    """The WebView2 host's tray ownership and file:// launch policy.

    The Windows host needs windows.h and the WebView2 SDK, so it cannot be
    compiled here: these tests read the shipped source and, for the URI policy,
    compile the extracted helpers against stand-in Win32 calls.
    """

    #: uri -> (allowed, PathCreateFromUrlW calls, GetFileAttributesW calls)
    URI_CASES = (
        ('file://attacker.example/share/x.exe', 0, 0, 0),
        ('file://attacker.example/share/readme.txt', 0, 0, 0),
        ('file://user@localhost/C:/tmp/note.txt', 0, 0, 0),
        (r'file://\\attacker.example\share\x.exe', 0, 0, 0),
        ('file://LOCALHOST/C:/tmp/cover.png', 1, 1, 1),
        ('file://localhost/C:/tmp/cover.png', 1, 1, 1),
        ('file:////attacker.example/share/x.exe', 0, 1, 0),
        (r'file:///\\attacker.example\share\x.txt', 0, 1, 0),
        ('file:///C:/tmp/cover.png', 1, 1, 1),
        ('file:///local/path', 0, 1, 0),
        ('file:///C:/tmp/payload.exe', 0, 1, 0),
        ('file:///C:/tmp/payload.EXE', 0, 1, 0),
        ('file:///C:/tmp/payload.exe.', 0, 1, 0),
        ('file:///C:/tmp/payload.exe ', 0, 1, 0),
        ('file:///C:/x.txt:payload', 0, 1, 0),
        ('https://example.com/x', 1, 0, 0),
        ('https://user:pass@example.com/x', 0, 0, 0),
        ('file:/C:/tmp/cover.png', 0, 0, 0),
    )

    def test_tray_recent_click_hands_the_engine_a_copy(self):
        """native_request_set_value() owns its value: never pass the global."""
        source = _win_host_source()
        self.assertIn('Takes ownership of value', source,
                      'the setter must document that it frees its argument')
        command = source[source.index('case WM_COMMAND:'):source.index('case WM_ENDSESSION:')]
        self.assertIn('dup_str(g_recent_ids[index])', command,
                      'the tray callback must hand the setter a duplicate of the recents id')
        self.assertLess(command.index('if (g_recent_ids[index])'),
                        command.index('dup_str(g_recent_ids[index])'))
        for call in re.finditer(r'native_request_set_value\(.*?\);', source, re.S):
            for reference in re.finditer(r'g_recent_ids\[[^\]]*\]', call.group(0)):
                prefix = call.group(0)[:reference.start()]
                self.assertTrue(prefix.endswith('dup_str('),
                                'an owning setter must receive a copy, never the recents global')

    def test_file_uri_authority_is_checked_before_any_win32_call(self):
        """A remote file:// authority must never reach URLMON or the shell."""
        source = _win_host_source()
        local = _win_function(source, 'local_file_uri_allowed(const char *uri)')
        guard = local.index('file_uri_authority_is_local(uri)')
        for call in ('utf8_to_wide(uri)', 'PathCreateFromUrlW(', 'GetFileAttributesW('):
            self.assertLess(guard, local.index(call), f'{call} must follow the authority guard')
        self.assertLess(local.index('path_is_local_target(path)'),
                        local.index('GetFileAttributesW('),
                        'a UNC/device path must be rejected before it is resolved')
        self.assertLess(local.index('path_has_launchable_extension(path)'),
                        local.index('GetFileAttributesW('),
                        'executables must be rejected before the file is resolved')
        authority = _win_function(source, 'file_uri_authority_is_local(const char *uri)')
        self.assertIn("strlen(\"localhost\")", authority)
        self.assertIn('memchr(authority, \'@\'', authority)
        self.assertIn("memchr(authority, '\\\\'", authority)
        path = _win_function(source, 'path_is_local_target(const wchar_t *path)')
        self.assertIn("!iswalpha(path[0]) || path[1] != L':'", path, 'UNC, device, and drive-relative paths must be rejected')
        extensions = _win_function(source, 'path_has_launchable_extension(const wchar_t *path)')
        for name in ('exe', 'com', 'bat', 'cmd', 'ps1', 'vbs', 'js', 'msi', 'scr', 'hta', 'lnk', 'pif'):
            self.assertIn(f'L"{name}"', extensions)
        self.assertIn('_wcsnicmp(extension, blocked[index], length)', extensions,
                      'the extension match must ignore case and trailing dots/spaces')
        external = _win_function(source, 'handle_open_external(const char *id, const char *target)')
        self.assertLess(external.index('uri_scheme_allowed(target)'),
                        external.index('ShellExecuteW('),
                        'the shell must only see an allowlisted URI')

    def _compile_policy_harness(self):
        """Build the real helpers against stand-in URLMON/Win32 calls."""
        import shutil
        import subprocess

        source = _win_host_source()
        start = source.index('file_uri_authority_is_local(const char *uri)')
        start = source.rfind('\n/*', 0, start) + 1
        policy = source[start:source.index('\nstatic void\nhandle_open_external(')]
        self.assertIn('local_file_uri_allowed(const char *uri)', policy)
        self.assertIn('uri_scheme_allowed(const char *uri)', policy)
        driver = ''.join(
            f'  check({index}, {_c_literal(uri)});\n'
            for index, (uri, *_rest) in enumerate(self.URI_CASES)
        )
        harness = f'''
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include <wctype.h>

typedef unsigned long DWORD;
#define INVALID_FILE_ATTRIBUTES ((DWORD)0xFFFFFFFF)
#define FILE_ATTRIBUTE_NORMAL 0x00000080
#define FILE_ATTRIBUTE_DIRECTORY 0x00000010
#define SUCCEEDED(hr) ((long)(hr) >= 0)
#define _strnicmp test_strncasecmp
#define _wcsnicmp test_wcsncasecmp

static int g_conversions;
static int g_attribute_calls;
static char g_attribute_path[512];

/* The CRT's _strnicmp/_wcsnicmp, in portable C so this compiles with MinGW. */
static int test_strncasecmp(const char *left, const char *right, size_t length)
{{
    for (size_t index = 0; index < length; index++) {{
        int a = tolower((unsigned char)left[index]);
        int b = tolower((unsigned char)right[index]);
        if (a != b || a == 0) {{
            return a - b;
        }}
    }}
    return 0;
}}

static int test_wcsncasecmp(const wchar_t *left, const wchar_t *right, size_t length)
{{
    for (size_t index = 0; index < length; index++) {{
        wchar_t a = left[index];
        wchar_t b = right[index];
        if (a >= L'A' && a <= L'Z') {{
            a = (wchar_t)(a - L'A' + L'a');
        }}
        if (b >= L'A' && b <= L'Z') {{
            b = (wchar_t)(b - L'A' + L'a');
        }}
        if (a != b || a == 0) {{
            return (int)a - (int)b;
        }}
    }}
    return 0;
}}

static int text_starts_with_ci(const char *text, const char *prefix)
{{
    return test_strncasecmp(text, prefix, strlen(prefix)) == 0;
}}

static wchar_t *utf8_to_wide(const char *text)
{{
    size_t size = strlen(text) + 1;
    wchar_t *wide = (wchar_t *)malloc(size * sizeof(wchar_t));
    if (!wide) {{
        return NULL;
    }}
    if (mbstowcs(wide, text, size) == (size_t)-1) {{
        free(wide);
        return NULL;
    }}
    return wide;
}}

/* Stand-in for URLMON: file:///C:/x -> C:\\x, file:////host/share/x -> \\\\host\\share\\x. */
static long PathCreateFromUrlW(const wchar_t *url, wchar_t *path, DWORD *length, DWORD flags)
{{
    (void)flags;
    g_conversions++;
    const wchar_t *rest = url + 5; /* past "file:" */
    size_t slashes = 0;
    while (rest[slashes] == L'/') {{
        slashes++;
    }}
    const wchar_t *target = rest + slashes;
    if (slashes == 2 && _wcsnicmp(target, L"localhost", 9) == 0 &&
        (target[9] == L'/' || target[9] == L'\\0')) {{
        target += 9; /* URLMON drops a local authority. */
        while (*target == L'/') {{
            target++;
        }}
    }}
    wcscpy(path, slashes >= 4 ? L"\\\\\\\\" : L"");
    if (slashes == 3 && !(iswalpha(target[0]) && target[1] == L':')) {{
        wcscat(path, L"\\\\"); /* file:///local/path is root-relative, not UNC. */
    }}
    wcscat(path, target);
    for (wchar_t *cursor = path; *cursor != L'\\0'; cursor++) {{
        if (*cursor == L'/') {{
            *cursor = L'\\\\';
        }}
    }}
    *length = (DWORD)wcslen(path);
    return 0;
}}

/* Stand-in for the filesystem: every path that survives the guards exists. */
static DWORD GetFileAttributesW(const wchar_t *path)
{{
    g_attribute_calls++;
    wcstombs(g_attribute_path, path, sizeof(g_attribute_path));
    return FILE_ATTRIBUTE_NORMAL;
}}

{policy}
static void check(int index, const char *uri)
{{
    g_conversions = 0;
    g_attribute_calls = 0;
    g_attribute_path[0] = '\\0';
    int allowed = uri_scheme_allowed(uri);
    printf("%d|%d|%d|%d|%s\\n", index, allowed, g_conversions, g_attribute_calls, g_attribute_path);
}}

int main(void)
{{
{driver}  return 0;
}}
'''
        if not shutil.which("gcc"):
            self.skipTest("gcc is not available")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as build:
            src = Path(build) / 'win_file_uri_harness.c'
            src.write_text(harness, encoding='utf-8')
            binary = Path(build) / 'win_file_uri_harness'
            compiled = subprocess.run(
                ['gcc', '-Wall', '-Wextra', '-Werror', '-o', str(binary), str(src)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            output = subprocess.check_output([str(binary)], text=True)
        return [line.split('|') for line in output.splitlines()]

    def test_file_uri_policy_rejects_remote_authorities_and_executables(self):
        """file://attacker.example/share/x.exe must die before the shell sees it."""
        rows = self._compile_policy_harness()
        self.assertEqual(len(rows), len(self.URI_CASES))
        for row, (uri, allowed, conversions, attributes) in zip(rows, self.URI_CASES, strict=True):
            with self.subTest(uri=uri):
                self.assertEqual(
                    (int(row[1]), int(row[2]), int(row[3])),
                    (allowed, conversions, attributes),
                    f'{uri} resolved as {row[4]!r}',
                )
                if not allowed:
                    self.assertFalse(row[4].startswith('\\\\'),
                                     f'{uri} still reached a UNC path {row[4]!r}')


class TestNativeHostWindowsLifecycle(unittest.TestCase):
    """Startup, shutdown and dispatch paths the WebView2 host must not regress.

    The Windows host needs windows.h and the WebView2 SDK, so it cannot be
    compiled here: the directory helper is extracted and compiled against a
    stand-in CreateDirectoryW (the same way the file:// policy is tested above),
    and the rest are source tripwires.
    """

    #: wchar_t path -> every directory CreateDirectoryW must be asked for, in
    #: order: each missing parent up to the separator, then the leaf.
    DIRECTORY_CASES = (
        ("C:\\Users\\alice\\AppData\\Local\\OpenBox\\webview2",
         ["C:", "C:\\Users", "C:\\Users\\alice", "C:\\Users\\alice\\AppData",
          "C:\\Users\\alice\\AppData\\Local", "C:\\Users\\alice\\AppData\\Local\\OpenBox",
          "C:\\Users\\alice\\AppData\\Local\\OpenBox\\webview2"]),
        ("\\\\server\\share\\OpenBox\\webview2",
         ["\\\\server\\share", "\\\\server\\share\\OpenBox",
          "\\\\server\\share\\OpenBox\\webview2"]),
        ("\\\\?\\C:\\Temp\\a\\b",
         ["\\\\?\\C:", "\\\\?\\C:\\Temp", "\\\\?\\C:\\Temp\\a", "\\\\?\\C:\\Temp\\a\\b"]),
        ("\\\\?\\UNC\\server\\share\\a\\b",
         ["\\\\?\\UNC\\server\\share", "\\\\?\\UNC\\server\\share\\a",
          "\\\\?\\UNC\\server\\share\\a\\b"]),
    )

    def _compile_directory_harness(self):
        """Compile the real ensure_directory against a recording CreateDirectoryW."""
        import shutil
        import subprocess

        if not shutil.which('gcc'):
            self.skipTest('gcc is not available')
        source = _win_host_source()
        # Both helpers keep their return types: the harness defines nothing.
        start = source.rindex('static size_t', 0, source.index('volume_prefix_length('))
        end = source.index('\nstatic wchar_t *\npath_join(', start)
        helpers = source[start:end]
        driver = ''.join(
            '  check(%d, L%s);\n' % (index, _c_literal(path))
            for index, (path, _expected) in enumerate(self.DIRECTORY_CASES)
        )
        harness = f'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

typedef int BOOL;
typedef unsigned long DWORD;
#define FALSE 0
#define TRUE 1
#define MAX_PATH 260
#define ERROR_ALREADY_EXISTS 183L
#define _wcsnicmp test_wcsncasecmp

static unsigned long g_last_error = 0;
/* Every path CreateDirectoryW is asked for, in call order, joined with "|". */
static char g_calls[4096];
static int g_call_count;

static BOOL CreateDirectoryW(const wchar_t *path, void *security)
{{
    (void)security;
    char narrow[1024];
    wcstombs(narrow, path, sizeof(narrow));
    if (g_call_count > 0) {{
        strncat(g_calls, "|", sizeof(g_calls) - strlen(g_calls) - 1);
    }}
    strncat(g_calls, narrow, sizeof(g_calls) - strlen(g_calls) - 1);
    g_call_count++;
    g_last_error = ERROR_ALREADY_EXISTS;
    return FALSE;
}}

static DWORD GetLastError(void) {{ return g_last_error; }}

static int test_wcsncasecmp(const wchar_t *left, const wchar_t *right, size_t length)
{{
    for (size_t index = 0; index < length; index++) {{
        wchar_t a = left[index];
        wchar_t b = right[index];
        if (a >= L'A' && a <= L'Z') {{ a = (wchar_t)(a - L'A' + L'a'); }}
        if (b >= L'A' && b <= L'Z') {{ b = (wchar_t)(b - L'A' + L'a'); }}
        if (a != b || a == 0) {{ return (int)a - (int)b; }}
    }}
    return 0;
}}

{helpers}
static void check(int index, const wchar_t *path)
{{
    g_calls[0] = '\\0';
    g_call_count = 0;
    int created = ensure_directory(path);
    printf("%d|%d|%d|%s\\n", index, created, g_call_count, g_calls);
}}

int main(void)
{{
{driver}  return 0;
}}
'''
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as build:
            src = Path(build) / 'win_directory_harness.c'
            src.write_text(harness, encoding='utf-8')
            binary = Path(build) / 'win_directory_harness'
            compiled = subprocess.run(
                ['gcc', '-Wall', '-Wextra', '-Werror', '-o', str(binary), str(src)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            output = subprocess.check_output([str(binary)], text=True)
        return [line.split('|') for line in output.splitlines()]

    def test_ensure_directory_creates_every_missing_parent(self):
        """C:\\... got no parents: buffer[1] is always ':' on a drive path."""
        rows = self._compile_directory_harness()
        self.assertEqual(len(rows), len(self.DIRECTORY_CASES))
        for row, (path, expected) in zip(rows, self.DIRECTORY_CASES, strict=True):
            with self.subTest(path=path):
                calls = row[3:]
                self.assertEqual(calls, expected, f'{path} created {calls!r}')
                self.assertEqual(row[1], '1', 'the leaf create must report success')

    def test_single_instance_forwards_launch_as_launch(self):
        """A deeplink to a running instance must launch, not just show the card."""
        source = _win_host_source()
        to_uri = _win_function(source, 'native_request_to_uri(const NativeRequest *request)')
        self.assertIn('NATIVE_REQUEST_LAUNCH', to_uri)
        self.assertIn('? "launch"', to_uri)
        self.assertIn('native_request_action(request->kind)', to_uri,
                      'every other action keeps the web-URL mapping')
        self.assertLess(to_uri.index('? "launch"'),
                        to_uri.index('sb_appendf(&buffer, "openbox://%s/%s"'),
                        'the override must happen before the URI is rendered')

    def test_async_webview2_failures_reach_the_launcher(self):
        """A dead WebView2 runtime must exit non-zero and tear the server down."""
        source = _win_host_source()
        handlers = ''.join((
            _win_function(source, 'environment_handler_invoke('),
            _win_function(source, 'controller_handler_invoke('),
            _win_function(source, 'create_controller('),
        ))
        self.assertNotIn('PostQuitMessage(', handlers,
                         'an async failure must run the whole quit path')
        self.assertIn('fail_host(1)', handlers)
        failure = _win_function(source, 'fail_host(int code)')
        self.assertIn('g_exit_code = code', failure)
        self.assertIn('quit_host()', failure,
                      'the failure path must stop the server and the pipe')
        main_body = source[source.index('wWinMain('):]
        self.assertIn('return g_exit_code;', main_body,
                      'wWinMain must return the recorded failure code')

    def test_pipe_teardown_wakes_the_listener_before_freeing_its_name(self):
        """Every exit waited 2s and then freed g_pipe_name under the listener."""
        source = _win_host_source()
        release = _win_function(source, 'release_single_instance(void)')
        self.assertIn('SetEvent(g_pipe_stop)', release)
        self.assertLess(release.index('SetEvent(g_pipe_stop)'),
                        release.index('free(g_pipe_name)'),
                        'the stop signal must precede freeing the name')
        self.assertIn('CreateFileW(g_pipe_name', release,
                      'a client connection is what unblocks ConnectNamedPipe')
        self.assertIn('did not stop', release,
                      'a listener that refuses to stop must not be freed under')
        waiter = release[release.index('WaitForSingleObject(g_pipe_thread, 2000)'):]
        self.assertIn('return;', waiter,
                      'the name must survive when the join times out')
        listener = _win_function(source, 'pipe_server_thread(LPVOID parameter)')
        self.assertLess(listener.index('WaitForSingleObject(g_pipe_stop, 0)'),
                        listener.index('pipe = CreateNamedPipeW('),
                        'the listener must check for shutdown before re-arming')
        self.assertIn('g_pipe_stop = CreateEventW(NULL, TRUE, FALSE, NULL)', source,
                      'the stop event must be created with the pipe')

    def test_save_dialog_uses_the_save_class(self):
        """CLSID_FileOpenDialog refuses a new filename, so a save could not save."""
        source = _win_host_source()
        dialog = _win_function(source, 'handle_dialog(const char *id')
        self.assertIn('saving ? &CLSID_FileSaveDialog : &CLSID_FileOpenDialog', dialog)
        self.assertLess(dialog.index('int saving = kind && strcmp(kind, "save") == 0'),
                        dialog.index('CoCreateInstance('),
                        'the dialog class must be chosen before it is created')
        self.assertIn('options &= ~(FOS_FILEMUSTEXIST | FOS_PICKFOLDERS)', dialog)
        self.assertIn('FOS_OVERWRITEPROMPT', dialog)
        self.assertIn('FOS_FORCEFILESYSTEM', dialog)

MAC_HOST = Path(__file__).resolve().parent.parent / 'native' / 'native_host_mac.m'


def _mac_host_source():
    return MAC_HOST.read_text(encoding='utf-8')


class TestNativeHostMacSecurity(unittest.TestCase):
    """The WKWebView host's origin, scheme, and navigation gates.

    The macOS host needs AppKit and WKWebView, so it cannot be compiled here:
    these are source tripwires for the checks that mirror native_host.c and
    native_host_win.c and must not be dropped again.
    """

    #: Anchored on the definitions, not the @interface declarations above them.
    ORIGIN_DEFINITION = '- (BOOL)uriMatchesExpectedOrigin:(NSString *)value\n{'
    SCHEME_DEFINITION = '- (BOOL)uriSchemeAllowed:(NSString *)value\n{'

    def _section(self, start_marker, end_marker):
        source = _mac_host_source()
        start = source.index(start_marker)
        return source[start:source.index(end_marker, start)]

    def test_bridge_message_requires_the_loopback_origin(self):
        """A privileged bridge call may only come from the booted app origin."""
        handler = self._section('- (void)userContentController:', '#pragma mark Navigation')
        self.assertIn('message.frameInfo.isMainFrame', handler)
        self.assertIn('[self bridgeMessageFromExpectedOrigin:message]', handler)
        self.assertLess(
            handler.index('[self bridgeMessageFromExpectedOrigin:message]'),
            handler.index('isEqualToString:@"dialog"'),
            'the origin gate must run before any privileged bridge action',
        )
        self.assertIn('[self resolveBridge:identifier result:@"{\\"ok\\":false}"]', handler)
        gate = self._section('- (BOOL)bridgeMessageFromExpectedOrigin:',
                             self.ORIGIN_DEFINITION)
        self.assertIn('message.frameInfo.request.URL.absoluteString', gate)
        self.assertIn('_web_view.URL.absoluteString', gate)

    def test_about_blank_is_not_an_accepted_origin(self):
        """Only http://127.0.0.1:<port> matches; about:blank never does."""
        origin = self._section(self.ORIGIN_DEFINITION,
                               'decidePolicyForNavigationAction:')
        self.assertNotIn('about:blank', origin)
        self.assertNotIn('isEqualToString:@"about"', origin)
        self.assertIn('isEqualToString:@"http"', origin)
        self.assertIn('uri_has_credentials(value)', origin)
        self.assertIn('url.port.unsignedIntegerValue == (NSUInteger)_server_port', origin)

    def test_credentials_are_read_from_the_authority(self):
        """user:password@host is refused without NSURL's deprecated accessors."""
        helper = self._section('static BOOL uri_has_credentials(NSString *value)',
                               'static BOOL token_is_valid(NSString *value)')
        self.assertIn('rangeOfString:@"://"', helper)
        self.assertIn("character == '@'", helper)
        source = _mac_host_source()
        self.assertNotIn('url.user', source)
        self.assertNotIn('url.password', source)

    def test_open_external_rejects_credentials_bundles_and_scripts(self):
        """openExternal takes web URLs and plain local files, nothing else."""
        scheme = self._section(self.SCHEME_DEFINITION, '- (void)handleOpenExternal:')
        self.assertIn('uri_has_credentials(value)', scheme)
        self.assertIn('isEqualToString:@"localhost"', scheme)
        self.assertIn('fileExistsAtPath:path isDirectory:&is_directory', scheme)
        self.assertIn('is_directory ||', scheme)
        for blocked in ('app', 'command', 'sh', 'tool'):
            self.assertIn(f'@"{blocked}"', scheme)

    def test_navigation_policy_never_opens_the_browser_from_a_subframe(self):
        """Only a clicked top-frame link hands a URL to NSWorkspace."""
        policy = self._section('- (void)webView:(WKWebView *)webView',
                               '#pragma mark Window delegate')
        frame_gate = policy.index('WKFrameInfo *target = navigationAction.targetFrame;')
        self.assertIn('!target.isMainFrame', policy[frame_gate:])
        link_gate = policy.index('navigationType != WKNavigationTypeLinkActivated')
        scheme_gate = policy.index('[self uriSchemeAllowed:value]')
        open_url = policy.index('[[NSWorkspace sharedWorkspace] openURL:url]')
        self.assertLess(frame_gate, open_url)
        self.assertLess(link_gate, open_url)
        self.assertLess(scheme_gate, open_url)

    def test_the_host_self_test_exercises_the_bridge_gates(self):
        """scripts/macos_bundle_smoke.py runs OpenBox --selftest on the bundle."""
        source = _mac_host_source()
        gates = self._section('static BOOL selftest_origin_gates(OpenBoxHost *host)',
                              'static int selftest_server(OpenBoxHost *host)')
        self.assertIn('[host uriMatchesExpectedOrigin:@"about:blank"]', gates)
        self.assertIn('[host uriMatchesExpectedOrigin:credentialed]', gates)
        self.assertIn('[host uriSchemeAllowed:@"https://user:pass@example.com/report"]', gates)
        self.assertIn('[host uriSchemeAllowed:@"file:///Applications/Terminal.app"]', gates)
        server = source[source.index('static int selftest_server(OpenBoxHost *host)'):]
        self.assertIn('selftest_origin_gates(host)', server)


class TestNativeHostMacDeeplinks(unittest.TestCase):
    """The WKWebView host's URI parser and command line must match the others.

    Source tripwires again: the macOS host needs AppKit and WKWebView. The
    behavioural proof lives in the host's own --selftest, which
    scripts/macos_bundle_smoke.py runs on the assembled bundle.
    """

    def _section(self, start_marker, end_marker):
        source = _mac_host_source()
        start = source.index(start_marker)
        return source[start:source.index(end_marker, start)]

    def test_the_scheme_is_matched_before_the_authority(self):
        """localhost://launch/1 was accepted and openbox://localhost/... rejected."""
        parser = self._section('- (BOOL)parseUri:(NSString *)uri\n{',
                               '- (NSString *)authenticatedUrl')
        self.assertIn('[NSCharacterSet whitespaceAndNewlineCharacterSet]', parser,
                      'a leading space must not defeat the scheme check')
        self.assertIn('caseInsensitiveCompare:scheme] != NSOrderedSame', parser,
                      'only openbox: may drive the host, and it is case-insensitive')
        self.assertNotIn('rangeOfString:@"://"', parser,
                         'splitting on :// tested the scheme as if it were an authority')
        self.assertIn('[body hasPrefix:@"//"]', parser)
        self.assertIn('caseInsensitiveCompare:@"localhost"', parser)
        self.assertIn('caseInsensitiveCompare:@"openbox"', parser)
        # A foreign authority is rejected; a bare first segment is the route.
        self.assertIn('[authority rangeOfString:@"."].location != NSNotFound', parser)
        self.assertIn('[authority rangeOfString:@":"].location != NSNotFound', parser)
        foreign = parser[parser.index('} else if ([authority rangeOfString:@"."]'):]
        self.assertIn('return NO;', foreign[:220],
                      'a foreign authority must be refused, never treated as the route')

    def test_percent_decoded_values_are_revalidated(self):
        """%0a and %00 passed the pre-decode gate and reached the bridge payload."""
        parser = self._section('- (BOOL)parseUri:(NSString *)uri\n{',
                               '- (NSString *)authenticatedUrl')
        decode = parser.index('[value stringByRemovingPercentEncoding]')
        self.assertLess(parser.index('character < 0x20'), decode,
                        'the raw-text gate is the pre-decode one')
        after = parser[decode:]
        self.assertIn('character == 0', after)
        self.assertIn('character < 0x20', after)
        self.assertIn('character == 0x7F', after)
        self.assertIn('if (value == nil)', after,
                      'a malformed escape must not fall back to the raw text')
        self.assertIn('lengthOfBytesUsingEncoding:NSUTF8StringEncoding', after,
                      'the byte cap must measure the decoded value')

    def test_id_actions_require_a_value(self):
        """openbox://launch/ used to succeed with an empty id."""
        parser = self._section('- (BOOL)parseUri:(NSString *)uri\n{',
                               '- (NSString *)authenticatedUrl')
        gate = parser.index('value.length == 0 &&')
        for action in ('showgame', 'launch', 'resume', 'moment', 'clip'):
            self.assertIn(f'isEqualToString:@"{action}"', parser[gate:])
        self.assertLess(gate, parser.index('_native_request_kind = NativeRequestLaunch'),
                        'the empty-value gate must run before the request is stored')

    def test_a_rejected_uri_leaves_no_pending_request(self):
        parser = self._section('- (BOOL)parseUri:(NSString *)uri\n{',
                               '- (NSString *)authenticatedUrl')
        self.assertIn('_native_request_kind = NativeRequestNone;', parser[:600])
        self.assertIn('_native_request_value = nil;', parser[:600])

    def test_game_zero_is_not_rewritten_to_game_one(self):
        """openbox://launch/0 launched game #1; Unicode digits broke the JSON."""
        source = _mac_host_source()
        self.assertNotIn('@"{\\"id\\":1}"', source,
                         'a zero id must not be rewritten to the first game')
        body = self._section('static NSString *native_launch_body(NSString *value)',
                             '- (void)dispatchRequest')
        self.assertIn("character < '0' || character > '9'", body,
                      'the legacy-index test must be ASCII digits')
        self.assertNotIn('[NSCharacterSet decimalDigitCharacterSet]', source,
                         'Unicode digits are not legacy indexes')
        self.assertIn('if (index < value.length)', body,
                      'an all-zero value is a stable id, not an index')
        dispatch = self._section('- (void)dispatchRequest\n{',
                                 '- (void)dispatchUri:')
        self.assertIn('native_launch_body(value)', dispatch)

    def test_the_host_self_test_covers_the_parser(self):
        source = _mac_host_source()
        self.assertIn('static BOOL selftest_uri_parser(OpenBoxHost *host)', source)
        self.assertIn('if (!selftest_uri_parser(host))', source,
                      'the selftest must fail the bundle smoke test')
        parser_selftest = self._section('static BOOL selftest_uri_parser(OpenBoxHost *host)',
                                        'static BOOL selftest_origin_gates(')
        self.assertIn('"localhost://launch/42"', parser_selftest)
        self.assertIn('"openbox://localhost/launch/42"', parser_selftest)
        self.assertIn('"openbox://launch/%0a"', parser_selftest)
        self.assertIn('native_launch_body(value)', parser_selftest)
        self.assertIn('"0", "{\\"game_id\\":\\"0\\"}"', parser_selftest)
        self.assertIn('- (NSString *)requestUri;', source,
                      'the selftest reads the parsed request through requestUri')

    def test_startup_loads_the_page_once(self):
        """loadUrl plus dispatchRequest issued two loads and cancelled the first."""
        launch = self._section('- (void)applicationDidFinishLaunching:',
                               '- (void)buildMenus')
        self.assertEqual(launch.count('[self loadUrl];'), 1, launch)
        self.assertEqual(launch.count('[self dispatchRequest];'), 1, launch)
        self.assertLess(launch.index('[self dispatchRequest];'),
                        launch.index('[self loadUrl];'),
                        'dispatchRequest must own the loaded URL, not run after it')
        self.assertIn('} else {', launch,
                      'loadUrl belongs to the no-request branch')

    def test_main_matches_the_linux_command_line(self):
        """A positional openbox: arg was ignored and a bad --uri exited 0."""
        source = _mac_host_source()
        main_func = source[source.index('int main(int argc, const char *argv[])'):]
        self.assertIn('--uri requires a value', main_func)
        self.assertIn('--play requires a value', main_func)
        self.assertGreaterEqual(main_func.count('return 2;'), 5,
                                'every usage error must exit 2 like the other hosts')
        self.assertIn('[argument rangeOfString:@"openbox:" options:NSCaseInsensitiveSearch]',
                      main_func)
        self.assertIn('![host parseUri:pending_uri]', main_func,
                      'an invalid --uri must fail instead of booting a window')
        self.assertLess(main_func.index('if (selftest)'),
                        main_func.index('![host parseUri:pending_uri]'),
                        '--selftest must not be gated behind URI parsing')

class TestNativeHostAuditRegressions(unittest.TestCase):
    """Tripwires for the IN-19..IN-24 and IN-30 host fixes.

    The Windows and macOS hosts need their platform SDKs, so these read the
    shipped sources; the Linux host is compiled by TestNativeHost above.
    """

    def setUp(self):
        self.linux = (Path(__file__).resolve().parent.parent / 'native' / 'native_host.c').read_text(
            encoding='utf-8'
        )
        self.windows = _win_host_source()
        self.mac = _mac_host_source()

    def _function(self, source, signature):
        return _win_function(source, signature)

    def test_geometry_records_restored_state_in_both_directions(self):
        """IN-19: a single maximize latched window-geometry to maximized forever."""
        linux = self._function(self.linux, 'save_geometry(void)')
        self.assertIn('window_maximized = maximized;', linux)
        self.assertNotIn('if (gtk_window_is_maximized(GTK_WINDOW(main_window))) {\n        window_maximized = TRUE;',
                         linux)
        # The screen size a maximized window reports must not be saved as the
        # size to restore to.
        self.assertIn('normal_width', linux)
        self.assertIn('on_window_configure', self.linux)

        windows = self._function(self.windows, 'save_geometry(void)')
        self.assertIn('GetWindowPlacement(g_window, &placement)', windows)
        self.assertIn('g_window_maximized = IsZoomed(g_window) ? 1 : 0;', windows)
        self.assertIn('placement.rcNormalPosition', windows)
        self.assertNotIn('if (IsZoomed(g_window)) {\n        g_window_maximized = 1;', windows)

    def test_the_tray_can_quit_the_host(self):
        """IN-20: with minimize_to_tray the tray was the only way back, and it could not quit."""
        menu = self._function(self.linux, 'rebuild_tray_menu(void)')
        self.assertIn('gtk_menu_item_new_with_label("Quit OpenBox")', menu)
        self.assertIn('on_tray_quit', menu)
        quit_callback = self._function(self.linux, 'on_tray_quit(GtkMenuItem *item, gpointer user_data)')
        self.assertIn('gtk_widget_destroy(main_window)', quit_callback,
                      'quitting must run the destroy handler that stops the server')

    def test_the_data_dir_is_created_before_it_is_used(self):
        """IN-21: on a fresh profile the log, the socket and inotify all failed."""
        main = self.linux[self.linux.index('main(int argc, char **argv)'):]
        mkdir_at = main.index('g_mkdir_with_parents(data_dir, 0700)')
        self.assertLess(mkdir_at, main.index('O_RDONLY | O_DIRECTORY'),
                        'the log file needs the data dir to exist first')
        self.assertLess(mkdir_at, main.index('acquire_single_instance(&startup_request)'),
                        'bind() needs the data dir to exist first')

    def test_a_too_long_socket_path_never_truncates(self):
        """IN-22: bind() used the truncated name while unlink() used the full one."""
        acquire = self._function(self.linux, 'acquire_single_instance(const NativeRequest *request)')
        self.assertIn('if (strlen(sock_path) >= sizeof(addr.sun_path))', acquire)
        self.assertIn('unlink(addr.sun_path);', acquire)
        self.assertIn('chmod(addr.sun_path, 0600);', acquire)
        release = self._function(self.linux, 'release_single_instance(void)')
        self.assertIn('unlink(server_sock_path);', release)

    def test_ipc_reads_cannot_freeze_the_ui(self):
        """IN-23: a stalled peer on openbox.sock blocked the main loop forever."""
        handler = self._function(self.linux, 'on_socket_connection(GIOChannel *source, GIOCondition cond, gpointer data)')
        self.assertIn('set_socket_timeout(client, SO_RCVTIMEO, IPC_SOCKET_TIMEOUT_MS)', handler)
        acquire = self._function(self.linux, 'acquire_single_instance(const NativeRequest *request)')
        self.assertIn('SO_SNDTIMEO', acquire)

        accept = self.mac[self.mac.index('- (void)acceptSingleInstanceConnections'):]
        self.assertIn('SO_RCVTIMEO', accept)
        self.assertIn('if (count < 0 && errno == EINTR)', accept,
                      'EINTR is not the end of the message')
        self.assertIn('releaseSingleInstance', self.mac)
        release = self.mac[self.mac.index('- (void)releaseSingleInstance'):]
        self.assertIn('unlink(socket_path.fileSystemRepresentation)', release)
        self.assertIn('[self releaseSingleInstance]', self.mac,
                      'the socket must be unlinked on the normal quit path')

    def test_a_server_that_dies_during_boot_is_not_signalled(self):
        """IN-24: bootServer reaped the child and then signalled the stale pid."""
        boot = self.mac[self.mac.index('- (BOOL)bootServer\n{'):]
        boot = boot[:boot.index('- (void)stopServer\n{')]
        reaped_at = boot.index('child_exited = YES;')
        self.assertIn('_server_pid = 0;', boot)
        self.assertLess(boot.index('_server_pid = 0;'), reaped_at,
                        'the pid must be cleared before the boot loop breaks')

    def test_dialogs_honour_the_page_options(self):
        """IN-30: Linux ignored title/filters, never asked before overwriting."""
        dialog = self._function(self.linux, 'handle_dialog(WebKitWebView *view, const char *id, JSCValue *args)')
        self.assertIn('jsc_string_property(args, "title")', dialog)
        self.assertIn('dialog_extension_filter(args)', dialog)
        self.assertIn('gtk_file_chooser_set_do_overwrite_confirmation(GTK_FILE_CHOOSER(dialog), TRUE)',
                      dialog)
        self.assertLess(dialog.index('GTK_FILE_CHOOSER_ACTION_SAVE)'),
                        dialog.index('gtk_file_chooser_set_do_overwrite_confirmation'))
        self.assertIn('g_object_unref(dialog);', dialog)

    def test_unknown_bridge_keys_do_not_sink_the_message(self):
        """IN-30: one extra string option rejected the whole payload on Windows."""
        parser = self._function(self.windows, 'json_parse_flat_object(const char *json, BridgeMessage *message)')
        self.assertIn('if (slot) {', parser)
        self.assertNotIn('if (!slot) {\n            goto invalid;\n        }', parser)
        script = self.windows[self.windows.index('BRIDGE_SCRIPT ='):]
        script = script[:script.index('true;\\n";')]
        self.assertIn('var allowed = {kind:1, title:1, target:1, path:1, start_path:1, action:1};',
                      script)
        self.assertIn('Object.prototype.hasOwnProperty.call(allowed, key)', script)

    def test_native_launchers_are_not_the_only_way_in(self):
        """Every launcher needs its own macOS PATH entry point."""
        root = Path(__file__).resolve().parent.parent
        for name in ('openbox.sh', 'openbox-native.sh'):
            text = (root / name).read_text(encoding='utf-8')
            self.assertLess(
                text.index('if [ "$(uname -s)" = "Darwin" ]; then'),
                text.index('# Resolve the share dir'),
                f'{name}: the Homebrew PATH prepend must run before any lookup',
            )

    def test_windows_load_geometry_frees_the_wide_path(self):
        """IN-31: every startup leaked the UTF-16 geometry path buffer."""
        geometry = self._function(self.windows, 'load_geometry(void)')
        self.assertIn('wchar_t *wide_path = utf8_to_wide(g_geometry_path);', geometry)
        self.assertIn('char *contents = read_secure_trimmed_file(wide_path);', geometry)
        self.assertIn('free(wide_path);', geometry)
        self.assertLess(geometry.index('read_secure_trimmed_file(wide_path)'),
                        geometry.index('free(wide_path);'),
                        'the borrowed path is freed after the read, never before')
        # The leak: utf8_to_wide() allocated inline as an argument, so the only
        # pointer to the buffer was the callee's parameter.
        self.assertNotIn('utf8_to_wide(g_geometry_path) : NULL', geometry)
        self.assertNotIn('read_secure_trimmed_file(g_geometry_path ?', geometry)

    def test_mac_reveal_allows_the_directories_and_its_fallback(self):
        """IN-32: exact $HOME/$DATA_DIR were rejected, missing paths reported ok."""
        reveal = self._function(
            self.mac, '- (void)handleReveal:(NSString *)identifier arguments:(NSDictionary *)arguments'
        )
        # "Open Data Folder" reveals the data dir itself, not a child of it.
        self.assertIn('[canonical isEqualToString:data]', reveal)
        self.assertIn('[canonical isEqualToString:home]', reveal)
        self.assertIn('[canonical hasPrefix:[data stringByAppendingString:@"/"]]', reveal)
        self.assertIn('[canonical hasPrefix:[home stringByAppendingString:@"/"]]', reveal)
        # A path that no longer exists may fall back to its parent, but only
        # when that parent exists: the page used to be told ok:true regardless.
        fallback = reveal[reveal.index(
            'NSString *parent = [canonical stringByDeletingLastPathComponent];'
        ):]
        self.assertIn('if (path_exists(parent)) {', fallback)
        self.assertLess(fallback.index('if (path_exists(parent)) {'),
                        fallback.index('ok = YES;'),
                        'ok may only be claimed once the fallback is known to exist')
        self.assertEqual(reveal.count('ok = YES;'), 2,
                         'one success per branch: the target, or its existing parent')


if __name__ == "__main__":
    unittest.main()
