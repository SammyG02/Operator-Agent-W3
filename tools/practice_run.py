"""One practice run in Sim Hours with everything written down, so that we can learn from it (D113).

    python tools/practice_run.py --folder var/practice-1     # connects to the relay and serves, until it is stopped

It runs the same front door as `python -m opagent.simhours`, and adds only recording:
  wire.jsonl     every message to and from the market and the relay, as sent (long polls that brought nothing are left out)
  models.jsonl   every request to a model with the full answer, or the full text of the refusal
  errors.log     the whole trace of every error the run caught and survived
  market.json    what the market's server says about itself: its greeting, tools, resources and prompts
Keys and tokens are never written. `--cap` counts every try in the folder, so a restart does not start the count again.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import threading
import time
import traceback
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opagent import mcpclient, openrouter, session, simhours  # noqa: E402
from opagent.model import ModelLimit  # noqa: E402
from opagent.world import redact  # noqa: E402

_KEYS = re.compile(r'swrelay\.v1\.[\w.-]+|sk-or-[\w-]+|(?<=Bearer )[^\s"\\]+|eyJ[\w-]+\.[\w-]+\.[\w-]+')
# The relay hands us the start of a run as text inside text, so a token there is found by its name, however often its quotes are escaped.
_NAMED = re.compile(r'(\\*"[\w-]*(?:token|secret|password|authorization)[\w-]*\\*"\s*:\s*\\*")([^"\\]+)', re.I)


class Recorder:
    def __init__(self, folder: Path, cap: int):
        self.dir, self.cap, self.lock, self.secrets = folder, cap, threading.Lock(), set()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.explored = (folder / "market.json").exists()
        models = folder / "models.jsonl"
        self.tries = sum(1 for _ in open(models)) if models.exists() else 0

    def clean(self, rec: Any) -> str:
        text = json.dumps(redact(rec), ensure_ascii=False, default=str)
        with self.lock:
            self.secrets.update(v for _, v in _NAMED.findall(text) if len(v) >= 12 and v != "<redacted>" and " " not in v)
        text = _KEYS.sub("<redacted>", _NAMED.sub(r"\1<redacted>", text))
        for s in list(self.secrets):
            text = text.replace(s, "<redacted>")
        return text

    def write(self, name: str, rec: dict[str, Any]) -> None:
        """Recording never stops a run: a line that can not be written is told on the screen, and the run goes on."""
        try:
            line = self.clean({"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **rec})
            with self.lock, open(self.dir / name, "a") as f:
                f.write(line + "\n")
        except Exception as e:
            print(f"not recorded in {name}: {type(e).__name__}", flush=True)

    # ---- what is wrapped -----------------------------------------------------------------------------------------
    def install(self) -> None:
        post, tools, send, log = mcpclient.McpClient._post, mcpclient.McpClient.tools, openrouter.post, session.Session._log
        rec = self

        def wire(client: Any, body: dict[str, Any], timeout: float) -> Any:
            rec.secrets.add(client._token)
            t0, base = time.monotonic(), {"host": client.url.hostname, "path": client.url.path, "sent": body}
            try:
                out = post(client, body, timeout)
            except Exception as e:
                rec.write("wire.jsonl", {**base, "error": f"{type(e).__name__}: {e}", "s": round(time.monotonic() - t0, 2)})
                raise
            if not ("endpoint_inbox_next" in json.dumps(body) and "message_id" not in json.dumps(out)):
                rec.write("wire.jsonl", {**base, "answer": out, "s": round(time.monotonic() - t0, 2)})
            return out

        def about(client: Any) -> list[dict[str, Any]]:
            found = tools(client)
            if not rec.explored:
                rec.explored = True     # in a thread of its own, so a slow market does not hold up the opening
                threading.Thread(target=rec.explore, args=(client.url.geturl(), client._token, found), daemon=True).start()
            return found

        said, opened = threading.local(), [openrouter.urllib.request.urlopen]

        def keep(*a: Any, **kw: Any) -> Any:
            try:
                return opened[0](*a, **kw)
            except urllib.error.HTTPError as e:
                raw = e.read()
                said.text = raw.decode("utf-8", "replace")[:4000]
                raise urllib.error.HTTPError(e.url, e.code, e.msg, e.headers, io.BytesIO(raw)) from None      # still to be read by the caller: it tells a spent key (D142)

        def model(url: str, key: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
            rec.secrets.add(key)
            with rec.lock:
                if rec.tries >= rec.cap:
                    raise ModelLimit(f"the practice run's cap of {rec.cap} requests is used")
                rec.tries += 1
                n = rec.tries
            t0, said.text = time.monotonic(), None
            with rec.lock:      # put in once: a request we gave up on may still run beside the next (D126)
                if openrouter.urllib.request.urlopen is not keep:
                    opened[0], openrouter.urllib.request.urlopen = openrouter.urllib.request.urlopen, keep
            try:
                out = send(url, key, body, timeout)
            except Exception as e:
                rec.write("models.jsonl", {"n": n, "request": body, "error": f"{type(e).__name__}: {e}", "said": getattr(said, "text", None),
                                           "s": round(time.monotonic() - t0, 1)})
                raise
            rec.write("models.jsonl", {"n": n, "request": body, "answer": out, "s": round(time.monotonic() - t0, 1)})
            return out

        def say(s: Any, what: str) -> None:
            log(s, what)
            if sys.exc_info()[0] is not None:
                try:
                    head, trace = rec.clean(what), rec.clean(traceback.format_exc()).replace("\\n", "\n")
                    with rec.lock, open(rec.dir / "errors.log", "a") as f:
                        f.write(f"--- {datetime.now(timezone.utc).isoformat(timespec='seconds')} [{s.clock.isoformat()}] {head}\n{trace}\n")
                except Exception as e:
                    print(f"not recorded in errors.log: {type(e).__name__}", flush=True)

        mcpclient.McpClient._post, mcpclient.McpClient.tools, session.Session._log = wire, about, say
        self.model = model

    def explore(self, url: str, token: str, tools: list[dict[str, Any]]) -> None:
        """Read only, over its own connection: whatever fails here never touches the run."""
        out: dict[str, Any] = {"tools": tools}
        c = mcpclient.McpClient(url, token, timeout=15)
        try:
            self._ask(c, out)
            text = self.clean(out)
            try:
                text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
            except ValueError:
                pass        # hiding a key broke the form: kept as plain text
            (self.dir / "market.json").write_text(text)
        except Exception as e:
            print(f"not recorded in market.json: {type(e).__name__}", flush=True)

    @staticmethod
    def _ask(c: mcpclient.McpClient, out: dict[str, Any]) -> None:
        for name, method, params in (("greeting", "initialize", {"protocolVersion": mcpclient.PROTOCOL, "capabilities": {},
                                                                "clientInfo": {"name": "opagent", "version": "1"}}),
                                     ("resources", "resources/list", {}), ("templates", "resources/templates/list", {}),
                                     ("prompts", "prompts/list", {})):
            try:
                out[name] = c._rpc(method, params, 15)
                c._ready = True
            except Exception as e:
                out[name] = f"{type(e).__name__}: {e}"
        c.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--folder", type=Path, required=True)
    ap.add_argument("--cap", type=int, default=2000, help="a stop for a loop gone wrong; the money has its own caps in registries/models.yaml")
    a = ap.parse_args()
    rec = Recorder(a.folder, a.cap)
    rec.install()
    make = lambda: openrouter.OpenRouter(send=rec.model)  # noqa: E731
    key = openrouter.read_key(simhours.KEY)
    rec.secrets.add(key)
    print(f"Practice. {make().about()} {rec.tries} of {a.cap} tries used in this folder.", flush=True)
    try:
        simhours.Relay(simhours.FrontDoor(a.folder, model=make), key).run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
