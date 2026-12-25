"""The paid model: keys that run dry, money caps and the way back to free models (D142). No network but our own machine, no key, no money."""

import http.server
import importlib.util
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from test_market import Market, until
from test_openrouter import ASK, OK, body
from test_review import ORDER, start  # noqa: F401  (start is a fixture)

from opagent.model import ModelLimit, ModelUnavailable, StoodAside
from opagent.openrouter import ROOT, Failed, KeyRefused, OpenRouter, key_trouble, read_keys
from opagent.registry import DEFAULT_REGISTRY_DIR

HAIKU = "anthropic/claude-haiku-5.5"
KEYS = [("OWN", "key-own"), ("OTHER", "key-other")]
WEEK2 = json.dumps({"error": {"message": "Key limit exceeded (weekly limit). Manage it using https://openrouter.ai/settings/keys", "code": 403}})      # what ended Week 2's try 6
PAID = body([("send_reply", {"why": "they asked", "text": "Hello"})], cost=0.002)


class Provider:
    """Plays OpenRouter: `answer(key, body, n)` returns an answer or raises. Time moves only when the client sleeps."""

    def __init__(self, answer):
        self.answer, self.seen, self.t, self.lock = answer, [], 1_000_000.0, threading.Lock()

    def send(self, url, key, b, timeout):
        with self.lock:
            self.seen.append((key, b["model"]))
            n = len(self.seen)
        out = self.answer(key, b, n)
        if isinstance(out, Exception):
            raise out
        return json.loads(json.dumps(out))

    def sleep(self, s):
        self.t += s


def client(tmp_path, answer, **kw):
    p = Provider(answer)
    return p, OpenRouter(**{"keys": KEYS, "state_dir": tmp_path, "send": p.send, "clock": lambda: p.t, "sleep": p.sleep, "quota": lambda: 900, **kw})


def dry(key, code=403, said=WEEK2):
    return lambda k, b, n: key_trouble(code, said) if k == key else PAID


def test_haiku_answers_with_our_own_key_and_the_price_is_capped_in_the_request(tmp_path):
    sent = []
    p, m = client(tmp_path, lambda k, b, n: sent.append(b) or PAID)
    r = m.complete(**ASK)
    assert p.seen == [("key-own", HAIKU)] and r.cost_usd == 0.002 and m.stopped is None
    assert sent[0]["provider"]["max_price"] == {"prompt": 0.1, "completion": 0.5} and "temperature" not in sent[0]
    assert m.purse.total() == pytest.approx(0.002)


# ---- a key that runs dry ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("code, said", [(403, WEEK2), (402, '{"error": {"message": "Insufficient credits", "code": 402}}'), (401, ""), (403, ""),
                                        (402, "This request requires more credits, or fewer max_tokens. You can only afford 12"), (429, "Key limit exceeded")])
def test_the_same_request_goes_out_with_the_other_key(tmp_path, code, said):
    p, m = client(tmp_path, dry("key-own", code, said))
    r = m.complete(**ASK)
    assert r.calls and r.meta["attempts"] == 1 and not r.meta["failed"]         # no try is lost, no waiting
    assert p.seen == [("key-own", HAIKU), ("key-other", HAIKU)] and p.t == 1_000_000.0
    assert m.purse.total() == pytest.approx(0.002)


@pytest.mark.parametrize("code", [401, 402, 403])
def test_a_refusal_told_inside_an_ordinary_answer_counts_too(tmp_path, code):
    p, m = client(tmp_path, lambda k, b, n: {"error": {"code": code, "message": "Key limit exceeded"}} if k == "key-own" else PAID)
    assert m.complete(**ASK).calls and [k for k, _ in p.seen] == ["key-own", "key-other"]


def test_every_process_knows_and_the_dry_key_is_looked_at_again_later(tmp_path):
    """In Week 2 one process switched and the others did not."""
    p, m = client(tmp_path, dry("key-own"))
    m.complete(**ASK)
    q, other = client(tmp_path, lambda *a: PAID)        # another process: only the file is shared
    other.complete(**ASK)
    assert q.seen == [("key-other", HAIKU)]
    q.t += 1000
    other.complete(**ASK)
    assert q.seen[-1] == ("key-own", HAIKU)             # topped up meanwhile


def test_a_no_that_is_not_about_money_does_not_rest_the_key(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: key_trouble(403, "Input was flagged by moderation") if n == 1 else PAID)
    m.complete(**ASK), m.complete(**ASK)
    assert [k for k, _ in p.seen] == ["key-own", "key-other", "key-own"]


def test_nothing_is_lost_when_the_key_runs_dry_under_load(tmp_path):
    """300 requests from three processes at once; the first key ends after 100. In Week 2 this lost 1,709 calls."""
    used, lock = {"key-own": 0}, threading.Lock()

    def answer(k, b, n):
        with lock:
            if k == "key-own":
                if used[k] >= 100:
                    return key_trouble(403, WEEK2)
                used[k] += 1
        time.sleep(0.001)
        return PAID
    three = [client(tmp_path, answer) for _ in range(3)]
    for _, m in three:
        m.purse.run_usd = m.purse.total_usd = 10
    with ThreadPoolExecutor(12) as pool:
        out = list(pool.map(lambda i: three[i % 3][1].complete(**{**ASK, "prompt": str(i)}), range(300)))
    assert len(out) == 300 and all(r.calls and r.meta["attempts"] == 1 for r in out)
    asked = [k for p, _ in three for k, _ in p.seen]
    assert asked.count("key-other") == 200 and 300 <= len(asked) <= 312        # at most one refused request for each that was on its way
    assert three[0][1].purse.total() == pytest.approx(0.6)


def test_with_both_keys_dry_a_free_model_answers(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: OK if b["model"].endswith(":free") else key_trouble(402, "no credit"))
    assert m.complete(**ASK).calls and p.t == 1_000_000.0
    assert [k for k, _ in p.seen[:2]] == ["key-own", "key-other"] and p.seen[2][1].endswith(":free")
    m.complete(**ASK)
    assert p.seen[3][1].endswith(":free")       # and the next request does not knock at the paid model first


def test_the_training_pays_first_and_free_models_use_the_account_that_has_free_requests(tmp_path):       # D148
    cfg = yaml.safe_load((DEFAULT_REGISTRY_DIR / "models.yaml").read_text())
    names = cfg["keys"]
    assert names == ["OPENROUTER_PAID_API_KEY", "OPENROUTER_API_KEY"] and cfg["free_keys"] == names[::-1]
    p, m = client(tmp_path, lambda k, b, n: OK if b["model"].endswith(":free") else key_trouble(402, "no credit"), keys=[(n, n) for n in names])
    assert m.complete(**ASK).calls
    assert [k for k, _ in p.seen[:2]] == names                       # the paid model: the training's key, then Samuel's, inside one request
    assert p.seen[2] == ("OPENROUTER_API_KEY", p.seen[2][1]) and p.seen[2][1].endswith(":free")


def test_one_key_is_enough_and_the_same_key_twice_is_one(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A_KEY=one\nB_KEY=one\nC_KEY=two\n")
    assert read_keys(["A_KEY", "B_KEY", "C_KEY", "D_KEY"], env) == [("A_KEY", "one"), ("C_KEY", "two")]
    with pytest.raises(SystemExit, match="none of D_KEY"):
        read_keys(["D_KEY"], env)


# ---- money ------------------------------------------------------------------------------------------------------------
def test_the_caps_hold_and_the_free_models_carry_on(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: OK if b["model"].endswith(":free") else PAID)
    m.purse.run_usd = 0.01
    for i in range(12):
        assert m.complete(**{**ASK, "prompt": str(i)}).calls
    paid = sum(x == HAIKU for _, x in p.seen)
    assert 2 <= paid <= 5 and m.purse.total(m.run) <= 0.01 and len(p.seen) == 12
    m.run = "another"           # a new run has its own cap, within the one for all runs
    m.complete(**ASK)
    assert p.seen[-1][1] == HAIKU
    m.purse.total_usd = m.purse.total()
    m.complete(**ASK)
    assert p.seen[-1][1].endswith(":free")


def test_the_caps_hold_with_many_requests_at_once(tmp_path):
    def answer(k, b, n):
        time.sleep(0.005)
        return OK if b["model"].endswith(":free") else body([("propose_pilot", {})], cost=0.002)      # under the highest price such a request can have
    p, m = client(tmp_path, answer)
    m.purse.run_usd, m.counter.per_minute = 0.02, 1000
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(lambda i: m.complete(**{**ASK, "prompt": str(i)}), range(60)))
    assert m.purse.total() <= 0.02


def test_a_request_without_an_answer_stays_counted_and_a_refused_one_is_free(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: Failed("TimeoutError", 60) if n == 1 else Failed("HTTP 503", 45, unpaid=True) if n == 2 else OK)
    m.complete(**ASK)
    assert 0 < m.purse.total() < 0.01


def test_an_odd_usage_report_is_counted_at_the_highest_price_and_stops_nothing(tmp_path):
    raw = body([("propose_pilot", {})])
    raw["usage"] = {"tokens": 5}
    p, m = client(tmp_path, lambda *a: raw)
    r = m.complete(**ASK)
    assert 0 < r.cost_usd < 0.01 and m.purse.total() == pytest.approx(r.cost_usd)


def test_an_answer_nobody_waited_for_is_still_paid_for(tmp_path):
    asked, free = threading.Event(), threading.Event()

    def slow(k, b, n):
        asked.set()
        free.wait(10)
        return PAID
    p, m = client(tmp_path, slow)
    m.give_way = asked.is_set
    with pytest.raises(StoodAside):
        m.complete(**ASK)
    free.set()
    assert until(lambda: m.purse.total() == pytest.approx(0.002), 5)


# ---- a model that does not answer -------------------------------------------------------------------------------------
def test_haiku_is_asked_again_in_a_moment_then_a_free_model(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: Failed("HTTP 529", 45, unpaid=True) if n == 1 else PAID)
    m.complete(**ASK)
    assert [x for _, x in p.seen] == [HAIKU, HAIKU] and p.t - 1_000_000 < 3
    p, m = client(tmp_path, lambda k, b, n: OK if b["model"].endswith(":free") else Failed("HTTP 529", 45, unpaid=True))
    assert m.complete(**ASK).calls and [x == HAIKU for _, x in p.seen] == [True, True, True, False] and p.t - 1_000_000 < 10


def test_when_nobody_answers_it_says_so_in_time(tmp_path):
    p, m = client(tmp_path, lambda k, b, n: Failed("HTTP 503", 45, unpaid=True))
    with pytest.raises(ModelUnavailable):
        m.complete(**ASK)
    assert p.t - 1_000_000 <= m.limits["deadline_s"] and len(p.seen) <= m.limits["attempts_per_call"]
    p, m = client(tmp_path / "b", lambda k, b, n: key_trouble(401, ""))
    with pytest.raises(ModelLimit):
        m.complete(**ASK)


# ---- through real sockets, and through the recorder of a practice run ---------------------------------------------------
@pytest.fixture
def real(monkeypatch):
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            key = self.headers["Authorization"].split()[-1]
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(key)
            out, code = (WEEK2, 403) if key == "key-own" else (json.dumps(PAID), 200)
            self.send_response(code)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


@pytest.mark.parametrize("recorded", [False, True])
def test_week_twos_own_answer_switches_the_key_also_while_a_run_is_recorded(tmp_path, monkeypatch, real, recorded):
    url, seen = real
    kw = {}
    if recorded:
        from opagent import mcpclient, openrouter, session
        for where, name in ((mcpclient.McpClient, "_post"), (mcpclient.McpClient, "tools"), (session.Session, "_log"), (openrouter.urllib.request, "urlopen")):
            monkeypatch.setattr(where, name, getattr(where, name))      # put back afterwards
        spec = importlib.util.spec_from_file_location("practice_run", ROOT / "tools" / "practice_run.py")
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        rec = tool.Recorder(tmp_path / "rec", 50)
        rec.install()
        kw["send"] = rec.model
    m = OpenRouter(keys=KEYS, state_dir=tmp_path, quota=lambda: 900, **kw)
    m.cfg["base_url"] = url
    assert m.complete(**ASK).calls and m.complete(**ASK).calls
    assert seen == ["key-own", "key-other", "key-other"]        # known as empty after the first
    if recorded:
        lines = (tmp_path / "rec" / "models.jsonl").read_text()
        assert "Key limit exceeded" in lines and "key-own" not in lines and "key-other" not in lines


# ---- in the market ------------------------------------------------------------------------------------------------------
def test_a_mail_that_no_model_answered_is_tried_again_without_a_new_event(start):
    """The market's clock moves only with its events: "in ten minutes" could mean never."""
    w = Market()
    r = start(w)
    r.session.cfg["timing"]["model_again_s"] = 1
    inner, tries = r.session.model.complete, []

    def down(**kw):
        tries.append(kw["agent"])
        if len(tries) <= 2:
            raise ModelUnavailable("all busy")
        return inner(**kw)
    r.session.model.complete = down
    r.sim.event("o", "mail.received", r.at(9), {"from_person": "p1_cto", "lead_id": "p1", "subject": "Hello", "body": ORDER}, wait=False)
    assert until(lambda: w.orders, 25) and len(w.sent) == 1 and len(w.orders) == 1


def test_the_refusal_is_known_by_what_it_says():
    assert key_trouble(500, "credit") is None and key_trouble(429, "slow down") is None
    assert isinstance(key_trouble(403, WEEK2), KeyRefused) and key_trouble(403, WEEK2).spent and not key_trouble(403, "flagged").spent
