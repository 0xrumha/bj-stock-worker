from __future__ import annotations

import os
from pathlib import Path
import subprocess


KEEPER = Path(os.environ.get(
    "WA_KEEPER_UNDER_TEST",
    Path(__file__).resolve().parent.parent / "wa_session_keepalive.sh",
))

WA_TARGET_JSON = '[{"type":"page","url":"https://web.whatsapp.com/catalog/6289618165758"}]'
DRIFTED_TARGET_JSON = '[{"type":"page","url":"http://127.0.0.1:8080/#akses"}]'


def _fake_command(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


def _installed_keeper(tmp_path: Path) -> Path:
    """Materialize the keeper with its SESSION_DIR redirected into tmp_path."""
    source = KEEPER.read_text()
    source = source.replace(
        'SESSION_DIR="/home/bjserver/.hermes/vnc-sessions/wa-catalog-6289618165758-20260831"',
        f'SESSION_DIR="{tmp_path}"',
    )
    script = tmp_path / "keeper.sh"
    script.write_text(source)
    script.chmod(0o755)
    return script


def _keeper_env(tmp_path: Path, fake_bin: Path) -> dict:
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
    # Keep the run hermetic: never shell out to the real CDP bridge probe
    # unless the test opts in by writing its own stub at this path.
    env["WA_BRIDGE_PROBE"] = str(tmp_path / "bridge_probe.py")
    return env


def test_keeper_detaches_spawned_dependencies_from_cron_process_group():
    source = KEEPER.read_text()
    assert "while true" not in source
    assert "setsid Xvfb" in source
    assert "setsid env DISPLAY=" in source


def test_detached_children_do_not_inherit_readiness_lock():
    source = KEEPER.read_text()
    xvfb_launch = source[source.index("nohup setsid Xvfb"):source.index("for _ in $(seq 1 20)")]
    chromium_launch = source[source.index("nohup setsid env DISPLAY="):source.index("browser_pid=$!")]
    assert "9>&-" in xvfb_launch
    assert "9>&-" in chromium_launch


def test_readiness_asserts_a_whatsapp_target_not_just_cdp_liveness():
    # Regression (2026-10-07): the shared WA Chromium stayed UP on :9333 while
    # its only tab drifted to http://127.0.0.1:8080/#akses. Readiness only
    # probed /json/version, so the 15-min Optimus sync failed every tick with
    # "no WhatsApp page target on CDP 9333". The keeper must assert the page
    # target and self-heal it.
    source = KEEPER.read_text()
    assert "whatsapp_target_ready" in source
    assert "web.whatsapp.com" in source
    assert "ensure_whatsapp_target" in source
    # The target guard is invoked after the port is confirmed up (compare call
    # sites in the main flow, not the earlier function definition).
    assert source.rindex("ensure_chromium") < source.rindex("ensure_whatsapp_target")


def test_healthy_keeper_is_one_shot_and_silent(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _fake_command(fake_bin / "pgrep", "exit 0")
    _fake_command(fake_bin / "curl", f"echo '{WA_TARGET_JSON}'\nexit 0")

    script = _installed_keeper(tmp_path)

    result = subprocess.run(
        [str(script)], capture_output=True, text=True, timeout=5,
        env=_keeper_env(tmp_path, fake_bin),
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_drifted_tab_is_reused_without_killing_the_browser(tmp_path):
    # 2026-11-25: a drifted tab is REUSED (navigated back to the catalog URL),
    # not reopened. The old behaviour opened a fresh tab via /json/new on
    # every failed preflight and never closed the old ones: one leaked tab
    # per 15-min tick while logged out (14 tabs by 25 Nov 2026). The keeper
    # must not open a new tab here, and must never signal a browser process.
    # The python3 stub below fakes only the heredoc helpers (`python3 - ...`);
    # `python3 -c` (the readiness check) is delegated to the real python3,
    # so the readiness logic still runs against the fake curl responses.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _fake_command(fake_bin / "pgrep", "exit 0")

    count_file = tmp_path / "count"
    curl_log = tmp_path / "curl.log"
    _fake_command(fake_bin / "curl", f'''
echo "$@" >> "{curl_log}"
case "$*" in
  *"/json/list"*)
    n=$(cat "{count_file}" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "{count_file}"
    if [ "$n" -ge 2 ]; then
      echo '{WA_TARGET_JSON}'
    else
      echo '{DRIFTED_TARGET_JSON}'
    fi
    ;;
  *"/json/version"*)
    echo '{{"Browser":"Chrome/154"}}'
    ;;
esac
exit 0
''')

    py_log = tmp_path / "python3.log"
    py_stub = """if [ "$1" != "-" ]; then
  exec /usr/bin/python3 "$@"
fi
echo "ARGS: $*" >> "__PYLOG__"
cat >> "__PYLOG__"
echo "FAKETAB1"
exit 0
"""
    _fake_command(fake_bin / "python3", py_stub.replace("__PYLOG__", str(py_log)))

    script = _installed_keeper(tmp_path)

    result = subprocess.run(
        [str(script)], capture_output=True, text=True, timeout=10,
        env=_keeper_env(tmp_path, fake_bin),
    )

    assert result.returncode == 0
    calls = curl_log.read_text()
    # No fresh tab was requested...
    assert "/json/new" not in calls
    # ...instead the existing (drifted) tab was navigated back to the catalog.
    py_calls = py_log.read_text()
    assert "Page.navigate" in py_calls
    assert "web.whatsapp.com/catalog/6289618165758" in py_calls
    # ...and the drift-heal path itself never signals a browser process.
    source = KEEPER.read_text()
    drift_heal = source[source.index("ensure_whatsapp_target()"):source.index("# Serialize the RESTART section only")]
    assert "kill " not in drift_heal
    assert "pkill" not in drift_heal


def test_readiness_waits_for_the_bridge_not_just_the_url(tmp_path):
    # Regression (2026-10-07, second half): reopening the tab makes the URL
    # match immediately, but WhatsApp Web's catalog store is still booting, so
    # an immediate fetch raised CatalogUnknownError. The keeper must consult the
    # bridge probe and only return once it reports ready.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _fake_command(fake_bin / "pgrep", "exit 0")
    _fake_command(fake_bin / "curl", f"echo '{WA_TARGET_JSON}'\nexit 0")

    # Probe stub: not-ready on the first call, ready afterwards.
    probe_state = tmp_path / "probe_state"
    probe = tmp_path / "bridge_probe.py"
    probe.write_text(
        "import os, sys\n"
        f"p = '{probe_state}'\n"
        "n = int(open(p).read()) if os.path.exists(p) else 0\n"
        "open(p, 'w').write(str(n + 1))\n"
        "sys.exit(1 if n < 1 else 0)\n"
    )

    script = _installed_keeper(tmp_path)
    result = subprocess.run(
        [str(script)], capture_output=True, text=True, timeout=15,
        env=_keeper_env(tmp_path, fake_bin),
    )

    assert result.returncode == 0
    # The probe was consulted and the keeper waited for a ready answer rather
    # than returning on the URL alone.
    assert int(probe_state.read_text()) >= 2
