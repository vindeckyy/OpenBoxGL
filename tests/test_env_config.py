import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from env_config import bootstrap_env, load_dotenv  # noqa: E402


class EnvConfigTests(unittest.TestCase):
    def test_load_dotenv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text('RETROACHIEVEMENTS_USERNAME="player"\nRETROACHIEVEMENTS_API_KEY=secret\n', encoding="utf-8")
            path.chmod(0o600)
            values = load_dotenv(path)
            self.assertEqual(values["RETROACHIEVEMENTS_USERNAME"], "player")
            self.assertEqual(os.environ["RETROACHIEVEMENTS_API_KEY"], "secret")

    def test_load_dotenv_requires_owner_only_regular_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / ".env"
            path.write_text("TOKEN=secret\n", encoding="utf-8")
            path.chmod(0o644)
            self.assertEqual(load_dotenv(path), {})
            target = root / "target.env"
            target.write_text("TOKEN=secret\n", encoding="utf-8")
            target.chmod(0o600)
            link = root / "linked.env"
            link.symlink_to(target)
            self.assertEqual(load_dotenv(link), {})

    def test_load_dotenv_skips_unreadable_and_binary_files(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("permission bits are bypassed when running as root")
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / ".env"
            binary.write_bytes(b"TOKEN=\xff\xfe\x00broken")
            self.assertEqual(load_dotenv(binary), {})
            unreadable = Path(folder) / "locked.env"
            unreadable.write_text("TOKEN=secret\n", encoding="utf-8")
            unreadable.chmod(0)
            try:
                self.assertEqual(load_dotenv(unreadable), {})
            finally:
                unreadable.chmod(0o600)
            # bootstrap_env with a binary .env in scope must not raise.
            with mock.patch("env_config.discover_env_files", return_value=[binary]):
                bootstrap_env(None)
            self.assertNotIn("TOKEN", os.environ)

    def test_load_dotenv_strips_inline_comments(self):
        from env_config import _parse_env_line
        self.assertEqual(_parse_env_line("TOKEN=abc # note"), ("TOKEN", "abc"))
        self.assertEqual(_parse_env_line("PASSWORD=p#ss"), ("PASSWORD", "p#ss"))
        self.assertEqual(_parse_env_line('KEY="a b" # note'), ("KEY", "a b"))
        self.assertEqual(_parse_env_line('KEY="a # b"'), ("KEY", "a # b"))

    def test_parse_env_line_keeps_quote_characters_inside_values(self):
        from env_config import _parse_env_line
        # A quote character that belongs to the secret must survive parsing.
        self.assertEqual(_parse_env_line('PASSWORD="abc\'"'), ("PASSWORD", "abc'"))
        self.assertEqual(_parse_env_line("PASSWORD='say \"hi\"'"), ("PASSWORD", 'say "hi"'))
        self.assertEqual(_parse_env_line("PASSWORD=abc'"), ("PASSWORD", "abc'"))
        self.assertEqual(_parse_env_line("PASSWORD=it's #note"), ("PASSWORD", "it's"))
        self.assertEqual(_parse_env_line("KEY=''"), ("KEY", ""))

    def test_parse_env_line_honours_escaped_quotes_in_double_quoted_values(self):
        from env_config import _parse_env_line
        # The escaped quote must not terminate the value (it used to yield "foo\").
        self.assertEqual(_parse_env_line('PASSWORD="foo\\"bar"'), ("PASSWORD", 'foo"bar'))
        self.assertEqual(_parse_env_line('KEY="a\\"b" # note'), ("KEY", 'a"b'))
        self.assertEqual(_parse_env_line('KEY="say \\"hi\\" twice"'), ("KEY", 'say "hi" twice'))
        # A Windows path keeps its single backslashes, and ``\\`` collapses to one.
        self.assertEqual(_parse_env_line('KEY="C:\\Users\\me"'), ("KEY", "C:\\Users\\me"))
        self.assertEqual(_parse_env_line('KEY="C:\\\\temp"'), ("KEY", "C:\\temp"))
        # Single-quoted values stay literal.
        self.assertEqual(_parse_env_line("KEY='a\\\"b'"), ("KEY", 'a\\"b'))
        # An unterminated quoted value falls back to the unquoted rules.
        self.assertEqual(_parse_env_line('KEY="unterminated'), ("KEY", "unterminated"))

    def test_parse_env_line_accepts_export_prefix(self):
        from env_config import _parse_env_line
        self.assertEqual(_parse_env_line("export GITHUB_TOKEN=abc"), ("GITHUB_TOKEN", "abc"))
        self.assertEqual(_parse_env_line('export  RA_API_KEY="k e y"'), ("RA_API_KEY", "k e y"))
        self.assertEqual(_parse_env_line("exported_KEY=x"), ("exported_KEY", "x"))

    def test_load_dotenv_rejects_unknown_environment_keys(self):
        previous = os.environ.pop("LD_PRELOAD", None)
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / ".env"
                path.write_text("LD_PRELOAD=/tmp/evil.so\nUNKNOWN_SETTING=bad\n", encoding="utf-8")
                path.chmod(0o600)
                self.assertEqual(load_dotenv(path), {})
                self.assertNotIn("LD_PRELOAD", os.environ)
                self.assertNotIn("UNKNOWN_SETTING", os.environ)
        finally:
            if previous is not None:
                os.environ["LD_PRELOAD"] = previous

    def test_github_token_from_env(self):
        os.environ["GITHUB_TOKEN"] = "fake-github-token-for-test"
        try:
            from env_config import github_token_from_env
            self.assertEqual(github_token_from_env(), "fake-github-token-for-test")
        finally:
            os.environ.pop("GITHUB_TOKEN", None)

    def test_bootstrap_env_finds_home_env(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            env = home / ".env"
            env.write_text("RA_USERNAME=boot\nRA_API_KEY=strap\n", encoding="utf-8")
            env.chmod(0o600)
            with mock.patch("env_config.Path.home", return_value=home):
                bootstrap_env(None)
            try:
                self.assertEqual(os.environ.get("RA_USERNAME"), "boot")
            finally:
                os.environ.pop("RA_USERNAME", None)
                os.environ.pop("RA_API_KEY", None)

    def test_discovery_ignores_current_working_directory(self):
        from env_config import discover_env_files

        with tempfile.TemporaryDirectory() as folder:
            current = Path(folder)
            env = current / ".env"
            env.write_text("TOKEN=unsafe\n", encoding="utf-8")
            env.chmod(0o600)
            with mock.patch("env_config.Path.cwd", return_value=current):
                self.assertNotIn(env, discover_env_files())

    def test_ensure_env_loaded_still_reads_data_dir_after_a_bare_bootstrap(self):
        import env_config

        with tempfile.TemporaryDirectory() as folder:
            data_dir = Path(folder) / "data"
            data_dir.mkdir()
            env = data_dir / ".env"
            env.write_text("SCREENSCRAPER_DEV_ID=data-dir-dev\n", encoding="utf-8")
            env.chmod(0o600)
            previous = os.environ.pop("SCREENSCRAPER_DEV_ID", None)
            try:
                # A credential lookup that runs before the data directory is
                # known must not latch the bootstrap and hide ``<data_dir>/.env``.
                env_config._env_bootstrapped = False
                env_config._env_loaded_files.discard(str(env))
                env_config.ensure_env_loaded()
                self.assertTrue(env_config._env_bootstrapped)
                self.assertNotIn(str(env), env_config._env_loaded_files)
                env_config.ensure_env_loaded(data_dir)
                self.assertIn(str(env), env_config._env_loaded_files)
                self.assertEqual(os.environ.get("SCREENSCRAPER_DEV_ID"), "data-dir-dev")
            finally:
                os.environ.pop("SCREENSCRAPER_DEV_ID", None)
                if previous is not None:
                    os.environ["SCREENSCRAPER_DEV_ID"] = previous
                env_config._env_loaded_files.discard(str(env))

    def test_bootstrap_env_reads_each_file_once(self):
        import env_config

        with tempfile.TemporaryDirectory() as folder:
            env = Path(folder) / ".env"
            env.write_text("STRIPE_SECRET_KEY=once\n", encoding="utf-8")
            env.chmod(0o600)
            env_config._env_loaded_files.discard(str(env))
            with mock.patch("env_config.discover_env_files", return_value=[env]):
                env_config.bootstrap_env(None)
                with mock.patch("env_config.load_dotenv") as loader:
                    env_config.bootstrap_env(None)
                    loader.assert_not_called()

    def test_load_dotenv_loads_screenscraper_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            env = Path(folder) / ".env"
            env.write_text("SCREENSCRAPER_USER=u\nSCREENSCRAPER_PASSWORD=p\n", encoding="utf-8")
            env.chmod(0o600)
            load_dotenv(env)
            try:
                self.assertEqual(os.environ.get("SCREENSCRAPER_USER"), "u")
                self.assertEqual(os.environ.get("SCREENSCRAPER_PASSWORD"), "p")
            finally:
                os.environ.pop("SCREENSCRAPER_USER", None)
                os.environ.pop("SCREENSCRAPER_PASSWORD", None)


if __name__ == "__main__":
    unittest.main()
