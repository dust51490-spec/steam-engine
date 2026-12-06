"""Taking the PC side away again (steam-engine remove, uninstall.sh)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from steamengine import context, discovery, mqtt, setup_pc


@pytest.fixture
def removal(ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """remove() with this test's context, files in the test folder and a broker that only notes."""
    cleared: list[tuple[str, str, bool]] = []
    files = {"unit": tmp_path / "unit.service", "plugins": tmp_path / "plugins.ini", "login": tmp_path / "mqtt_credentials"}
    files["login"].write_text("username=user\nsecret\n")
    monkeypatch.setattr(context.Context, "load", classmethod(lambda cls: ctx))
    monkeypatch.setattr(setup_pc, "unit_file", lambda: files["unit"])
    monkeypatch.setattr(setup_pc, "plugins_file", lambda: files["plugins"])
    monkeypatch.setattr(setup_pc, "credentials_file", lambda: files["login"])
    monkeypatch.setattr(mqtt, "publish_many", lambda host, port, creds, client_id, messages, **kwargs: cleared.extend(messages))
    return {"cleared": cleared, **files}


def test_remove_clears_every_entity_and_state(removal: dict[str, Any], ctx: context.Context) -> None:
    removal["plugins"].write_text("[command:Backup]\nrun = /bin/true\n\n[busy:Render]\nprocesses = blender\n")
    ctx.file("announced_plugins.txt").write_text(discovery.plugin_topic(ctx.names, "command", "old_one") + "\nnot a topic\n")
    assert setup_pc.remove() == 0
    topics = [topic for topic, _payload, _retain in removal["cleared"]]
    assert all(payload == "" and retain for _topic, payload, retain in removal["cleared"])
    assert len(topics) == len(set(topics))
    expected = [topic for topic, _config in discovery.entities(ctx.names)]
    expected += [discovery.stream_topic(ctx.names)]
    # The plugins of the file, also when the agent never announced them, and one taken out since
    expected += [discovery.plugin_topic(ctx.names, "command", "Backup"), discovery.plugin_topic(ctx.names, "busy", "Render")]
    expected += [discovery.plugin_topic(ctx.names, "command", "old_one")]
    # With the two topics Home Assistant writes (as Uninstall-SteamEngine.ps1)
    expected += ["steam/agent/state", "steam/agent/status", "steam/agent/info", "steam/agent/config", "steam/job", "steam/library", "steam/depots", "steam/history", "steam/move", "steam/launch_pending"]
    assert set(topics) == set(expected)
    # The login goes, and the job lock is free again
    assert not removal["login"].exists()
    lock = ctx.job_lock()
    assert lock.acquire(0)
    lock.release()


def test_remove_keeps_the_login_when_the_broker_is_away(removal: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def away(*args: Any, **kwargs: Any) -> None:
        raise mqtt.MqttError("no broker")

    monkeypatch.setattr(mqtt, "publish_many", away)
    assert setup_pc.remove() == 1
    assert removal["login"].exists()  # for another try


def test_remove_waits_for_a_job_and_for_a_move_cut_off(removal: dict[str, Any], ctx: context.Context, capsys: pytest.CaptureFixture[str]) -> None:
    """A job would send its states after they were cleared; a journal would be left with nothing to
    deal with it (PROTOCOL.md "Journal")."""
    removal["unit"].write_text("[Unit]\n")
    lock = ctx.job_lock()
    assert lock.acquire(0)
    assert setup_pc.remove() == setup_pc.EXIT_BUSY
    lock.release()
    assert "still runs" in capsys.readouterr().out
    journal = ctx.file("move_pending_440_20260101000000.json")
    journal.write_text("{}")
    assert setup_pc.remove() == setup_pc.EXIT_BUSY
    assert "steam-engine move --recover" in capsys.readouterr().out
    # Nothing was touched either time: no service stopped, nothing cleared, the login still there
    assert removal["unit"].exists() and removal["cleared"] == [] and removal["login"].exists()
    journal.unlink()
    removal["unit"].unlink()
    assert setup_pc.remove() == 0


def test_the_service_runs_from_the_agents_folder() -> None:
    """Not from the home folder: Python looks for modules in the folder it is started in first."""
    text = setup_pc.unit_text("graphical-session.target")
    parent = str(Path(setup_pc.__file__).resolve().parent.parent)
    assert f"WorkingDirectory={parent}\n" in text and f"Environment=PYTHONPATH={parent}\n" in text
    assert text.index("WorkingDirectory=") < text.index("ExecStart=")
