#!/usr/bin/env python3
"""Run the complete OpenBox verification gate.

Stages:
  1. ruff lint (gate rule set from pyproject.toml)
  2. runtime_modules drift, the public API contract, version sync, frontend
     lint, i18n keys,
     CSP framing, and the ADR 0060 feature-regression ratchets (HTTP routes,
     settings schema, emulator defs, frontend module graph, reliability
     catalog, clock-coupled tests)
  3. py_compile over all runtime modules, test files, and scripts
  4. full test suite under coverage, run serially (gamescope/X tests collide
     in parallel workers)
  5. coverage floor checks (85.0 total + 62.0 web_app.py + 95 changed-line +
     88 new-module) and design-token hygiene

Exits non-zero when any stage fails. Used by `make check` and CI.

Dev-only dependencies are expected in .venv-dev (see docs/CONTRIBUTING.md).
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv-dev"


def _venv_bin(name: str) -> Path:
    """Return the dev-venv executable, POSIX or Windows layout."""
    scripts = VENV / ("Scripts" if os.name == "nt" else "bin")
    for candidate in (scripts / f"{name}.exe", scripts / name):
        if candidate.is_file():
            return candidate
    return scripts / name


RUFF = _venv_bin("ruff")
COVERAGE = _venv_bin("coverage")

# Coverage floors. Ratcheted for 2.0: 85% total, 62% web_app.py, 88% new modules.
# Raise the floors as phases land; never lower them silently.
COVERAGE_FLOOR = 85.0
WEB_APP_FLOOR = 62.0
CHANGED_LINE_FLOOR = 95.0
NEW_MODULE_FLOOR = 88.0

# Longest a single suite may run before the gate names it and moves on. The
# slowest honest suite (coverage-instrumented, on a loaded shared runner) lands
# well under this; scripts/run_windows_tests.py uses 120s for the same reason.
SUITE_TIMEOUT_SECONDS = 300


def run(command):
    print(f"$ {' '.join(str(part) for part in command)}")
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)


def _git_diff_base() -> str:
    upstream = run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if upstream.returncode == 0 and upstream.stdout.strip():
        merge = run(["git", "merge-base", "HEAD", upstream.stdout.strip()])
        if merge.returncode == 0 and merge.stdout.strip():
            return merge.stdout.strip()
    head = run(["git", "rev-parse", "HEAD"])
    return head.stdout.strip() if head.returncode == 0 else "HEAD"


def _runtime_modules_at(ref: str) -> set[str]:
    show = run(["git", "show", f"{ref}:runtime_modules.txt"])
    if show.returncode != 0:
        return set()
    return {
        line.strip()
        for line in show.stdout.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _root_untracked_entries() -> set[str]:
    """Names of untracked, non-ignored entries at the repo root.

    A test that writes into the working directory leaves an entry here; the
    gate compares the set before and after the suite so only new leaks count.
    """
    listing = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--directory"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    # --directory collapses a wholly untracked directory to "name/"; a path
    # with a separator in its middle lives below the root and is not a leak here.
    return {line for line in listing.stdout.splitlines() if line.strip() and "/" not in line.rstrip("/")}


def _check_new_module_coverage(coverage_bin: Path, failures: list[str]) -> None:
    base = _git_diff_base()
    current = {
        line.strip()
        for line in (ROOT / "runtime_modules.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    previous = _runtime_modules_at(base)
    new_modules = sorted(module for module in current - previous if module.endswith(".py"))
    # The plugin runners are separate processes: the suite drives them as subprocesses,
    # so coverage never sees their lines. plugin_runner.py has always been measured this
    # way, and the v2 runner is held to the same rule.
    runner_modules = [module for module in new_modules if Path(module).name.startswith("plugin_runner")]
    new_modules = [module for module in new_modules if module not in runner_modules]
    if runner_modules:
        print(f"new runtime modules excluded from the coverage floor (separate processes): {', '.join(runner_modules)}")
    if not new_modules:
        print("new runtime modules: none since diff base")
        return
    include = ",".join(new_modules)
    result = run([str(coverage_bin), "report", f"--include={include}", f"--fail-under={int(NEW_MODULE_FLOOR)}"])
    if result.stdout.strip():
        print(result.stdout.strip())
    if result.stderr.strip():
        print(result.stderr.strip())
    if result.returncode != 0:
        failures.append(f"new runtime module coverage floor {NEW_MODULE_FLOOR:.0f}%")
    else:
        print(f"new runtime modules ({len(new_modules)}): >= {NEW_MODULE_FLOOR:.0f}% coverage")


def _check_changed_line_floor(coverage_bin: Path, failures: list[str]) -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "app"))
    from scripts.check_changed_coverage import measure_changed_lines

    hit, total, changed_files = measure_changed_lines()
    if not changed_files:
        print(f"changed-line coverage: no Python changes since diff base; pass (floor {CHANGED_LINE_FLOOR:.0f}%)")
        return
    if total == 0:
        print(f"changed-line coverage: no executable changed lines; pass (floor {CHANGED_LINE_FLOOR:.0f}%)")
        return
    pct = 100.0 * hit / total
    print(f"changed-line coverage: {hit}/{total} = {pct:.1f}% (floor {CHANGED_LINE_FLOOR:.0f}%)")
    if pct < CHANGED_LINE_FLOOR:
        failures.append(f"changed-line coverage floor {CHANGED_LINE_FLOOR:.0f}%")


def main() -> int:
    if shutil.which("xvfb-run") and not os.environ.get("OPENBOX_HEADLESS_GATE"):
        env = os.environ.copy()
        env["OPENBOX_HEADLESS_GATE"] = "1"
        res = subprocess.run(["xvfb-run", "-a", sys.executable, *sys.argv], env=env, check=False)
        return res.returncode

    failures = []

    # Stage 1: lint.
    if not RUFF.is_file():
        print(f"Missing {RUFF}. Run: make dev-venv")
        failures.append("ruff missing")
    else:
        result = run([str(RUFF), "check", "."])
        if result.stdout.strip():
            print(result.stdout.strip())
        if result.returncode != 0:
            failures.append("ruff")

    # Stage 2.3: runtime_modules.txt must match the repository layout.
    runtime_modules = run([sys.executable, "-B", str(ROOT / "scripts" / "check_runtime_modules.py")])
    if runtime_modules.stdout.strip():
        print(runtime_modules.stdout.strip())
    if runtime_modules.stderr.strip():
        print(runtime_modules.stderr.strip())
    if runtime_modules.returncode != 0:
        failures.append("runtime_modules")

    # Stage 2.3b: runtime code must be stdlib-only (plus a reviewed allowlist).
    # A guarded third-party import made the state store serialize differently
    # depending on the host, and the tests covering it all skipped themselves in
    # CI, so nothing caught it. This is a boolean invariant, not a ratchet.
    dependencies = run([sys.executable, "-B", str(ROOT / "scripts" / "check_dependencies.py")])
    if dependencies.stdout.strip():
        print(dependencies.stdout.strip())
    if dependencies.stderr.strip():
        print(dependencies.stderr.strip())
    if dependencies.returncode != 0:
        failures.append("dependencies")

    # Stage 2.4: the public API surface must match api_contracts.json
    # (/api/v2 + /api/host); drift fails the gate.
    api_contract = run([sys.executable, "-B", str(ROOT / "scripts" / "check_api_contract.py")])
    if api_contract.returncode != 0:
        if api_contract.stdout.strip():
            print(api_contract.stdout.strip())
        if api_contract.stderr.strip():
            print(api_contract.stderr.strip())
        failures.append("api_contract")

    # Stage 2.5: version strings must stay in sync across published spots.
    version_sync = run([sys.executable, "-B", str(ROOT / "scripts" / "check_version_sync.py")])
    if version_sync.returncode != 0:
        if version_sync.stdout.strip():
            print(version_sync.stdout.strip())
        if version_sync.stderr.strip():
            print(version_sync.stderr.strip())
        failures.append("version_sync")

    # Stage 2.6: frontend lint (eslint). Uses scripts/check_frontend.py which
    # degrades to a warning when npm/eslint are absent locally but must pass
    # in CI where npm is installed. On CI npm is always present.
    frontend = run([sys.executable, "-B", str(ROOT / "scripts" / "check_frontend.py")])
    if frontend.stdout.strip():
        print(frontend.stdout.strip())
    if frontend.stderr.strip():
        print(frontend.stderr.strip())
    if frontend.returncode != 0:
        failures.append("frontend")

    # Stage 2.7: i18n key coverage (1.7.2). All locale files must have
    # 100% key coverage and all data-i18n keys must exist in en.json.
    i18n_check = run([sys.executable, "-B", str(ROOT / "scripts" / "check_i18n.py")])
    if i18n_check.stdout.strip():
        print(i18n_check.stdout.strip())
    if i18n_check.stderr.strip():
        print(i18n_check.stderr.strip())
    if i18n_check.returncode != 0:
        failures.append("i18n")

    # Stage 2.8: CSP framing contract (1.12.0). Only the document endpoints
    # may relax frame-ancestors; the 1.11 reader regression must not return.
    csp_check = run([sys.executable, "-B", str(ROOT / "scripts" / "check_csp.py")])
    if csp_check.stdout.strip():
        print(csp_check.stdout.strip())
    if csp_check.stderr.strip():
        print(csp_check.stderr.strip())
    if csp_check.returncode != 0:
        failures.append("csp")

    # Stage 2.85: docs/api-v2.md is generated from the route registry; a stale copy fails here
    # instead of drifting until someone notices a route the reference does not list.
    api_docs = run([sys.executable, "-B", str(ROOT / "scripts" / "gen_api_docs.py"), "--check"])
    if api_docs.stdout.strip():
        print(api_docs.stdout.strip())
    if api_docs.stderr.strip():
        print(api_docs.stderr.strip())
    if api_docs.returncode != 0:
        failures.append("api_docs")

    # Stage 2.9-2.15: the feature-regression ratchets (ADR 0060). Each one
    # pins a surface that can shrink without any test noticing: the HTTP route
    # table, the destructive settings allowlist, the emulator definitions, the
    # frontend module graph, the reliability catalog, calendar-coupled
    # tests, and the exec bit on shebang files. A feature may be added freely;
    # removing one fails here.
    ratchet_gates = (
        ("routes_contract", "check_routes_contract.py"),
        ("settings_contract", "check_settings_contract.py"),
        ("emulator_defs", "check_emulator_defs.py"),
        ("frontend_modules", "check_frontend_modules.py"),
        ("reliability_catalog", "check_reliability_catalog.py"),
        ("clock_coupling", "check_clock_coupling.py"),
        ("exec_modes", "check_exec_modes.py"),
        ("state_schema", "check_state_schema.py"),
        ("api_contract", "check_api_contract.py"),
        ("backup_format", "check_backup_format.py"),
        ("openapi", "gen_openapi.py"),
        ("openapi_contract", "check_openapi.py"),
        ("deprecations", "check_deprecations.py"),
        ("api_paths", "check_api_paths.py"),
        ("plugin_catalog", "check_plugin_catalog.py"),
        ("native_paths", "check_native_paths.py"),
        ("flat_imports", "check_flat_imports.py"),
        ("macos_release", "check_macos_release.py"),
    )
    for label, script in ratchet_gates:
        result = run([sys.executable, "-B", str(ROOT / "scripts" / script)])
        if result.stdout.strip():
            print(result.stdout.strip())
        if result.stderr.strip():
            print(result.stderr.strip())
        if result.returncode != 0:
            failures.append(label)

    modules = [line.strip() for line in (ROOT / "runtime_modules.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    compile_failed = 0
    for module in modules:
        path = ROOT / module
        if not path.is_file():
            print(f"runtime module missing: {module}")
            failures.append(f"runtime module missing: {module}")
            compile_failed += 1
            continue
        if path.suffix != ".py":
            continue
        try:
            compile(path.read_bytes(), str(path), "exec")
        except SyntaxError as error:
            print(f"compile failed: {module}: {error}")
            compile_failed += 1
    for test_file in sorted([*ROOT.glob("test_*.py"), *ROOT.glob("tests/test_*.py")]):
        try:
            compile(test_file.read_bytes(), str(test_file), "exec")
        except SyntaxError as error:
            print(f"compile failed: {test_file.name}: {error}")
            compile_failed += 1
    for script_file in sorted((ROOT / "scripts").glob("*.py")):
        try:
            compile(script_file.read_bytes(), str(script_file), "exec")
        except SyntaxError as error:
            print(f"compile failed: scripts/{script_file.name}: {error}")
            compile_failed += 1
    if compile_failed:
        failures.append("py_compile")
    # Stage 3+4: tests under coverage in parallel, then the floor checks.
    if not COVERAGE.is_file():
        print(f"Missing {COVERAGE}. Run: make dev-venv")
        failures.append("coverage missing")
    else:
        run([str(COVERAGE), "erase"])
        for data_file in ROOT.glob(".coverage*"):
            data_file.unlink()

        test_files = sorted([*ROOT.glob("test_*.py"), *ROOT.glob("tests/test_*.py")])
        stray_before = _root_untracked_entries()

        # Serial on purpose: the gamescope/deck tests spawn real nested X
        # sessions and collide when run in parallel workers.
        failed_tests = []
        # Ensure root is on PYTHONPATH so tests in tests/ can import flat modules
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "app") + os.pathsep + str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["COVERAGE_RUN"] = "1"
        # A gate run must never open a browser window or a file manager.
        env["OPENBOX_DISABLE_EXTERNAL_OPEN"] = "1"
        # Isolate state: openbox.py binds DATA at import time per test
        # process. Without a suite-wide temp dir, any test importing state
        # modules before setting its own writes fixtures into the real
        # developer library. Explicitly-set dirs are honored.
        if not env.get("OPENBOX_DATA_DIR"):
            import tempfile as _tempfile

            env["OPENBOX_DATA_DIR"] = _tempfile.mkdtemp(prefix="openbox-gate-data.")
        for test_file in test_files:
            command = [str(COVERAGE), "run", "-p", str(test_file)]
            last_output = ""
            code = 1
            first_failure_output = ""
            attempts_used = 0
            for _attempt in range(3):
                attempts_used = _attempt + 1
                try:
                    result = subprocess.run(
                        command,
                        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        check=False, env=env, timeout=SUITE_TIMEOUT_SECONDS,
                    )
                except subprocess.TimeoutExpired:
                    # A suite that wedges names itself and the run continues.
                    # Without this bound one hanging suite silently ate the
                    # whole job budget: the gate has no output to lose, and a
                    # job timeout says nothing about which suite caused it.
                    # Retrying cannot help a hang, so it does not.
                    code = 124
                    last_output = f"TIMEOUT after {SUITE_TIMEOUT_SECONDS}s"
                    first_failure_output = first_failure_output or last_output
                    break
                code = result.returncode
                last_output = (result.stdout or "") + (result.stderr or "")
                if code != 0 and not first_failure_output:
                    first_failure_output = last_output
                if code == 0:
                    break
            if code:
                failed_tests.append(test_file.name)
                print(f"FAIL {test_file.name}")
                if last_output.strip():
                    tail = last_output.strip().splitlines()[-40:]
                    print("\n".join(tail))
            elif attempts_used > 1:
                print(f"RETRIED {test_file.name} (passed on attempt {attempts_used}/3; first failure below)")
                if first_failure_output.strip():
                    print("first-attempt failure output:")
                    print("\n".join(first_failure_output.strip().splitlines()[-40:]))
            else:
                print(f"PASS {test_file.name}")
        passed_tests = len(test_files) - len(failed_tests)
        print(f"{passed_tests} test files passed, {len(failed_tests)} failed")
        if failed_tests:
            failures.append("tests")
        stray = sorted(_root_untracked_entries() - stray_before)
        if stray:
            # A test that writes into the repo root is a leak; name it so it is fixed, not ignored.
            print(f"tests left untracked entries in the repo root: {', '.join(stray)}")
            failures.append("stray files")
        gate_data_dir = env.get("OPENBOX_DATA_DIR", "")
        if gate_data_dir and "openbox-gate-data." in gate_data_dir:
            shutil.rmtree(gate_data_dir, ignore_errors=True)


        combined = run([str(COVERAGE), "combine", "--quiet"])
        if combined.returncode != 0:
            print("coverage combine failed")
            failures.append("coverage combine")
        else:
            total_result = run([str(COVERAGE), "report", "--format=total"])
            total_line = total_result.stdout.strip().splitlines()[-1] if total_result.stdout.strip() else "0"
            try:
                total = float(total_line)
            except ValueError:
                total = 0.0
            print(f"coverage: {total:.1f}% (floor {COVERAGE_FLOOR:.1f}%)")
            if total < COVERAGE_FLOOR:
                failures.append("coverage floor")

            web_result = run([str(COVERAGE), "report", "--include=web_app.py", "--format=total"])
            web_line = web_result.stdout.strip().splitlines()[-1] if web_result.stdout.strip() else "0"
            try:
                web_total = float(web_line)
            except ValueError:
                web_total = 0.0
            print(f"web_app.py coverage: {web_total:.1f}% (floor {WEB_APP_FLOOR:.1f}%)")
            if web_total < WEB_APP_FLOOR:
                failures.append("web_app coverage floor")

            _check_changed_line_floor(COVERAGE, failures)
            _check_new_module_coverage(COVERAGE, failures)

            # Token hygiene: raw hex outside :root must not rise
            token = run([sys.executable, "scripts/check_tokens.py"])
            if token.stdout.strip():
                print(token.stdout.strip())
            if token.stderr.strip():
                print(token.stderr.strip())
            if token.returncode != 0:
                failures.append("tokens")

    if failures:
        print(f"\nGATE FAILED: {', '.join(failures)}")
        return 1
    print("\nGATE PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
