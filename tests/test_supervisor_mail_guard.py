"""Supervisor/revive must never leave a log-mode server on the live port.

2026-12-28: a log-mode test server held :8000 while OTP mail silently went
to a log. The supervisor's port-PID lookup used `ss -tlnp`, which under
systemd cannot see PIDs of non-dumpable processes started outside systemd,
so it declared uvicorn dead every minute, spawned API duplicates that
could not bind, and never killed the log-mode listener. The watcher only
checked ok:true, which log mode also returns.
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SUP = (ROOT / "deploy" / "supervisor.sh").read_text()
REVIVE = (ROOT / "deploy" / "revive-now.sh").read_text()


def test_port_pid_has_argv_fallback_not_only_ss():
    assert "argv_pids" in SUP
    assert 'argv_pids "uvicorn" "app.main:app" "--port" "8000"' in SUP
    assert "port8000_listening" in SUP


def test_dead_means_not_listening_not_pid_invisible():
    assert "if ! port8000_listening; then" in SUP
    assert 'if [ -z "$(port8000_pid)" ]' not in SUP


def test_no_duplicate_spawn_into_occupied_port():
    assert "not spawning a duplicate" in SUP


def test_wrong_mail_mode_triggers_restart():
    assert "health_mail_state" in SUP
    assert '"mail":"api"' in SUP


def test_no_pkill_pattern_matching_for_uvicorn_or_forwarder():
    assert 'pkill -f "uvicorn' not in SUP
    assert 'pkill -f "edge-forwarder' not in SUP


def test_revive_corrects_wrong_env_and_requires_mail_api():
    assert "supervisor.sh" in REVIVE
    assert '\'"mail":"api"\'' in REVIVE
