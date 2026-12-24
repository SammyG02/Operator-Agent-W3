"""D95: a stopped real-model month carries on without paying twice for its answers."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import resume_month as rm  # noqa: E402
from opagent.model import ModelUnavailable  # noqa: E402

ASK = dict(agent="lead", system="s", tools=[], max_output_tokens=100)


def state(folder: Path, n: int) -> None:
    folder.mkdir(exist_ok=True)
    con = sqlite3.connect(folder / "state.sqlite")
    con.execute("CREATE TABLE IF NOT EXISTS answers(step TEXT)")
    con.execute("DELETE FROM answers")
    con.executemany("INSERT INTO answers VALUES (?)", [(str(i),) for i in range(n)])
    con.commit()
    con.close()


def test_unsaved_step_stays_unanswered_until_the_replay_has_caught_up(tmp_path):
    sent = []

    def send(url, key, body, timeout):
        sent.append(body)
        return {"choices": [{"message": {"content": "fine"}}], "model": "m:free",
                "usage": {"cost": 0, "prompt_tokens": 1, "completion_tokens": 1}}

    old, new = tmp_path / "old", tmp_path / "new"
    state(old, 3)
    state(new, 2)
    m = rm.Resumed(old, new, trial="t", key="k", state_dir=tmp_path / "var", send=send, quota=lambda: 500)
    with pytest.raises(ModelUnavailable):
        m.complete(prompt="one", **ASK)
    assert not sent and m.left_open == 1
    state(new, 3)                                   # caught up: from here the models are asked
    m.complete(prompt="one", **ASK)
    assert len(sent) == 1
    state(new, 1)                                   # a saved answer is used whatever the count says
    m.complete(prompt="one", **ASK)
    assert len(sent) == 1
