"""The recorder of a practice run writes everything down, keeps no key, and its cap survives a restart (D113)."""

import json
import sys
import urllib.error
from io import BytesIO
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import practice_run  # noqa: E402
from opagent import mcpclient, openrouter, session  # noqa: E402
from opagent.model import ModelLimit  # noqa: E402
from fake_simhours import World  # noqa: E402
from test_simhours import Run, until  # noqa: E402


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    for owner, name in ((mcpclient.McpClient, "_post"), (mcpclient.McpClient, "tools"), (session.Session, "_log")):
        monkeypatch.setattr(owner, name, getattr(owner, name))      # put back after the test
    rec = practice_run.Recorder(tmp_path / "practice", 2)
    yield rec


@pytest.mark.parametrize("words", ["", 'Send "Authorization: Bearer <token>"', "Authorization: Bearer abc.def"])
def test_a_run_behaves_the_same_and_is_written_down(recorder, tmp_path, words):
    recorder.install()
    world = World()
    world.tools[0]["description"] = words      # such an ending once broke the recorder, and with it the opening of the run
    run = Run(tmp_path / "practice", world).opened()
    try:
        assert run.world.mail
        assert until(lambda: (recorder.dir / "market.json").exists())
    finally:
        run.close()
    wire = (recorder.dir / "wire.jsonl").read_text()
    assert "tools/call" in wire and "deliver" in wire
    about = json.loads((recorder.dir / "market.json").read_text())
    assert about["tools"] and "greeting" in about and "resources" in about
    kept = "".join(p.read_text() for p in recorder.dir.glob("*.json*"))
    assert not [s for s in recorder.secrets if s in kept]


def test_model_answers_and_refusals_are_kept_and_the_cap_holds_after_a_restart(recorder, monkeypatch):
    recorder.install()
    monkeypatch.setattr(openrouter.urllib.request, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(
        urllib.error.HTTPError("u", 429, "busy", {}, BytesIO(b'{"error":"free tier is busy"}'))))
    for _ in range(2):
        with pytest.raises(openrouter.Failed):
            recorder.model("https://x.test", "sk-or-v1-secret", {"model": "m:free"}, 5)
    lines = (recorder.dir / "models.jsonl").read_text()
    assert "free tier is busy" in lines and "secret" not in lines
    again = practice_run.Recorder(recorder.dir, 2)
    again.install()
    with pytest.raises(ModelLimit):
        again.model("https://x.test", "k", {"model": "m:free"}, 5)


def test_a_recorder_that_can_not_write_never_stops_the_run(recorder, tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "clean", lambda rec: 1 / 0)
    recorder.install()
    run = Run(tmp_path / "practice").opened()
    try:
        assert run.world.mail
    finally:
        run.close()
