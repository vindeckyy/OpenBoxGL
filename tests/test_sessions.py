import os
import sys
import tempfile
import time
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))


def _wait_for_exit_code(*args, **kwargs):
    from pkg.parity.parity_tracking import wait_for_exit

    result = wait_for_exit(*args, **kwargs)
    return result.exit_code


def _until(predicate, timeout):
    """Poll until predicate is true or timeout seconds have passed.

    A fixed iteration count is a fixed sleep in disguise: 200 tries at 10ms
    is two seconds, and on a busy macOS Intel runner the stopped state was
    still 'S' when that budget ran out. The caller still asserts the real
    condition when this returns false.
    """
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        prev_data_dir = os.environ.get("OPENBOX_DATA_DIR")
        os.environ["OPENBOX_DATA_DIR"] = directory
        is_windows = os.name == "nt"
        is_macos = sys.platform == "darwin"
        hold_script = os.path.join(directory, "hold.py")
        with open(hold_script, "w", encoding="utf-8") as script_file:
            script_file.write("import time\ntime.sleep(30)\n")
        wait_command = [sys.executable, hold_script]
        try:
            from openbox import load_state, save_state
            from web_app import RUNNING, control_game_session
            from webapp_state import STATE_LOCK, finish_session, start_game

            wait_patch = mock.patch("webapp_state.wait_for_exit", side_effect=_wait_for_exit_code)
            wait_patch.start()

            save_state({"games":[{"name":"Session test", "path":hold_script, "launch": " ".join(wait_command)}], "profiles":{}, "history":[]})
            session = start_game(0)
            control_game_session(session["launch_id"], "pause")
            if is_windows:
                # Windows has no /proc state field; confirm the process still
                # exists and is registered as paused instead.
                from pkg.platform_compat import process_alive

                assert process_alive(session["pid"])
                assert RUNNING[session["launch_id"]]["paused"]
            elif is_macos:
                # macOS has no /proc either: ask ps for the process state.
                # The first letter is the run state (T is stopped). Extra
                # flags such as '<s' do not count.
                import subprocess

                state = ""

                def _macos_stopped():
                    nonlocal state
                    state = subprocess.run(
                        ["ps", "-o", "state=", "-p", str(session["pid"])],
                        capture_output=True, text=True, check=False,
                    ).stdout.strip()
                    return state.startswith("T")

                assert _until(_macos_stopped, 15), state
            else:
                proc_status = ""

                def _linux_stopped():
                    nonlocal proc_status
                    with open(f"/proc/{session['pid']}/status", encoding="utf-8") as status_file:
                        proc_status = status_file.read()
                    return "\nState:\tT" in proc_status

                assert _until(_linux_stopped, 15), proc_status
            control_game_session(session["launch_id"], "resume")
            control_game_session(session["launch_id"], "resume")
            with mock.patch("pkg.state.launch.suspend_process_tree", return_value=False):
                try:
                    control_game_session(session["launch_id"], "pause")
                    raise AssertionError("expected ValueError for failed signal")
                except ValueError:
                    pass
            # A windowless python.exe has no WM_CLOSE handler on Windows, and
            # graceful stop never escalates to /F (RC-20).
            control_game_session(session["launch_id"], "kill" if is_windows else "stop")
            assert _until(lambda: not RUNNING, 15)
            assert not RUNNING

            class FinishedProcess:
                pid = 0

                def wait(self):
                    return 0

                def poll(self):
                    return 0

            RUNNING["restart-test"] = {"restart": True}
            with mock.patch("webapp_state.start_game") as restart:
                lease = mock.Mock()
                finish_session("restart-test", 0, datetime.now(), FinishedProcess(), lease)
                restart.assert_called_once_with(0, stable_game_id=load_state()["games"][0]["game_id"])

            # Deleting a game ahead of a running title must not credit the wrong entry.
            short_script = os.path.join(directory, "short.py")
            with open(short_script, "w", encoding="utf-8") as script_file:
                script_file.write("import time\ntime.sleep(1)\n")
            short_command = [sys.executable, short_script]
            save_state({
                "games": [
                    {"name": "Keep me", "path": sys.executable, "playtime_seconds": 0},
                    {"name": "Running", "path": short_script, "launch": " ".join(short_command), "playtime_seconds": 0},
                ],
                "profiles": {},
                "history": [],
                "settings": {"track_session_history": True},
            })
            session = start_game(1)
            with STATE_LOCK:
                state = load_state()
                del state["games"][0]
                save_state(state)
            # The child sleeps for a second, then the watcher has to reap it
            # and write history. Same bounded poll as the pause check.
            assert _until(lambda: session["launch_id"] not in RUNNING, 15)
            state = load_state()
            assert len(state["games"]) == 1
            assert state["games"][0]["name"] == "Running"
            assert state["games"][0]["playtime_seconds"] >= 1
            assert state["history"] and state["history"][-1]["game"] == "Running"
        finally:
            wait_patch.stop()
            if prev_data_dir is None:
                os.environ.pop("OPENBOX_DATA_DIR", None)
            else:
                os.environ["OPENBOX_DATA_DIR"] = prev_data_dir
    print("session self-test: ok")


if __name__ == "__main__":
    main()
