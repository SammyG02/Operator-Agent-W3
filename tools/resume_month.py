"""Carry on a real-model month that stopped, without asking again for what is already answered (D95).

    .venv/bin/python tools/resume_month.py --from var/free-seed3-d94 --out var/free-seed3-d94b --seed 3 --label seed3-after-D94

The month is played again from its saved answers (var/model-cache). A step that no model answered the first time has no
saved answer. Asking for it now would change every later prompt, so the saved answers would no longer fit and the work
would be paid for twice. Until the replay has as many answers as the stopped run had, such a step is left unanswered,
as it was. From there on the models are asked as usual, with the usual limits.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from opagent.model import ModelUnavailable  # noqa: E402
from opagent.openrouter import OpenRouter  # noqa: E402
from opagent.salesweek import SalesWeek  # noqa: E402


def answered(folder: Path) -> int:
    path = folder / "state.sqlite"
    if not path.exists():
        return 0
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute("SELECT count(*) FROM answers").fetchone()[0]
    finally:
        con.close()


class Resumed(OpenRouter):
    def __init__(self, old: Path, new: Path, **kw: Any):
        super().__init__(free=True, cache=True, stop_at_limit=True, **kw)     # these months were started on free models (D142)
        self.goal, self.new, self.left_open = answered(old), new, 0

    def _complete(self, **kw: Any):
        chain = self.cfg["backup"]
        saved = self._cache_path(chain, self.request(kw["system"], kw["prompt"], kw["tools"], kw["max_output_tokens"], chain[0]))
        if not saved.exists() and answered(self.new) < self.goal:
            self.left_open += 1
            raise ModelUnavailable("no model answered this step in the stopped run")
        return super()._complete(**kw)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="old", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--label", required=True)
    a = ap.parse_args()
    if a.out.resolve() == a.old.resolve():
        raise SystemExit("--out must be a new folder: the stopped run is kept as it is")
    if not answered(a.old):
        raise SystemExit(f"no answers in {a.old}: nothing to carry on")
    m = Resumed(a.old, a.out, trial=f"seed{a.seed}")
    print(f"{m.goal} answers saved; {m.quota()} free requests left today, {m.backup_limits['keep_for_later']} are kept", flush=True)
    try:
        s = SalesWeek(a.out, label=a.label, model=m, seed=a.seed).run()
        print(json.dumps({k: s[k] for k in ("goal", "end_state_matches", "messages", "opt_outs", "repeats")}, indent=1))
    finally:
        print(f"{m.sent} requests sent; {m.left_open} steps left unanswered as in the stopped run; {answered(a.out)} answers now")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
