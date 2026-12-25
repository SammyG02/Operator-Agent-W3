"""From an owner's brief to registry entries for one Sim Hours run (D84).

The model reads the brief and proposes entries with `write_business`. Code then holds every price, claim, limit and rule
against the owner's own words: a quote must be in the brief, and a number must be in its quote. What fails is asked for
once more, then left out and the owner is told. So a price the owner never wrote cannot become a live price.
The agents, rules, skills and schemas are copied from our registries; only owner and products are new.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from . import kinds, registry as registry_mod
from .model import Model
from .policy import _MONEY, money_in
from .registry import DEFAULT_REGISTRY_DIR, Registry

SYSTEM = """You turn a business owner's brief into records that code will check. Call write_business once.
- Copy every quote, claim and limit word for word from the brief, as whole sentences. Never reword, join or shorten them.
- Leave out anything the brief does not state. Never guess a price, a number, a name or an address.
- Prices are amounts in USD. `price` is the normal price of one unit; `pilot_price` is the price of the whole pilot.
- The owner's colleagues go in `people`; companies to sell to do not.
- Any rule with no field of its own goes in `other_rules`, so none is lost."""

WORDS = {"no": 0, "zero": 0, "one": 1, "once": 1, "a": 1, "two": 2, "twice": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10}
# Wording that puts everything we write in front of the owner, whatever else the brief lists.
_EVERYTHING_WAITS = re.compile(r"\b(?:every|all|any|each)\b[^.\n]{0,40}\b(?:messages?|mails?|e-mails?|replies|reply|text|wording)\b(?!\s+templates?)", re.I)


def plain(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"').replace("\u2013", "-")
    return re.sub(r"[\s*_`#]+", " ", text).strip().lower()


def slug(name: str, fallback: str = "item") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:50].strip("-")
    return s if re.match(r"[a-z][a-z0-9-]", s) else f"{fallback}-{s}".strip("-")


def digits(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def numbers(text: str) -> set[float]:
    """Counts may be words; a price may not (`digits`): "a" is 1, and would prove a price of 1 with any sentence."""
    return digits(text) | {float(v) for w, v in WORDS.items() if re.search(rf"\b{w}\b", text, re.I)}


def check(b: dict[str, Any], source: str) -> tuple[dict[str, Any], list[str]]:
    """The proposal with everything unproven taken out, and what was wrong with it, in words the model can act on."""
    b, bad, said = copy.deepcopy(b), [], plain(source)

    def quoted(q: Any, what: str) -> bool:
        ok = isinstance(q, str) and plain(q).rstrip(".") in said
        if not ok:
            bad.append(f"{what}: not word for word in the brief: {str(q)[:120]!r}")
        return ok

    def number(rec: Any, key: str, what: str) -> bool:
        if not isinstance(rec, dict) or not quoted(rec.get("quote"), what):
            return False
        if key == "amount" and re.search(r"€|£|\b(?:EUR|GBP|ETB|birr|euros?|pounds)\b", rec["quote"], re.I):
            bad.append(f"{what}: only prices in USD can be offered: {rec['quote'][:120]!r}")
            return False
        if float(rec[key]) not in (numbers if key == "value" else digits)(rec["quote"]):
            bad.append(f"{what}: {rec[key]} is not in its quote {rec['quote'][:120]!r}")
            return False
        return True

    for p in b["products"]:
        name = p["name"]
        for k in ("price", "pilot_price"):
            if k in p and not number(p[k], "amount", f"{name} {k}"):
                del p[k]
        if "max_open_pilots" in p and not number(p["max_open_pilots"], "value", f"{name} max_open_pilots"):
            del p["max_open_pilots"]
        if "price" not in p and "pilot_price" not in p:
            bad.append(f"{name}: no price with a quote; give price or pilot_price if the brief has one")
        for k in ("pitch", "pilot_terms"):
            if k in p and not quoted(p[k], f"{name} {k}"):
                del p[k]
        p["claims"] = [c for c in p.get("claims", []) if quoted(c, f"{name} claim")]
        p["limits"] = [c for c in p.get("limits", []) if quoted(c, f"{name} limit")]
        p["approved_discounts"] = [d for d in p.get("approved_discounts", []) if 0 < d["percent"] <= 100
                                   and number(d, "percent", f"{name} discount")]
        if p.get("pilot_units") and float(p["pilot_units"]) not in numbers(source):
            bad.append(f"{name}: pilot_units {p['pilot_units']} is not in the brief")
            del p["pilot_units"]
    for k in ("followup_limit", "days_between_messages", "call_lead_days"):
        if k in b and not number(b[k], "value", k):
            del b[k]
    if "quiet_hours" in b and not quoted(b["quiet_hours"].get("quote"), "quiet_hours"):
        del b["quiet_hours"]
    b["needs_approval"] = [a for a in b.get("needs_approval", []) if quoted(a["quote"], f"needs_approval {a['action']}")]
    b["never_sell_to"] = [k for k in b.get("never_sell_to", []) if quoted(k["quote"], f"never_sell_to {k['kind']}")]
    b["other_rules"] = [r for r in b.get("other_rules", []) if quoted(r, "other_rules")]
    b["goals"] = [g for g in b.get("goals", []) if float(g["target"]) in numbers(source)]
    b["people"] = [p for p in b.get("people", []) if plain(p["name"]) in said]
    for p in b["people"]:
        if p.get("address") and plain(p["address"]) not in said:
            del p["address"]
    if plain(b.get("owner_name") or "") not in said:
        b.pop("owner_name")
    b["never_contact"] = [n for n in b.get("never_contact", []) if plain(n) in said]
    return b, bad


def read(model: Model, source: str, tools: dict[str, Any], *, before: dict[str, Any] | None = None, change: str = "") -> tuple[dict[str, Any], list[str]]:
    """Ask the model, check, ask once more with the errors shown. Raises ModelUnavailable when nobody answers."""
    from . import tools as toolbox
    prompt = f"The owner's brief:\n<<<\n{source}\n>>>"
    if change:
        prompt += (f"\n\nThe owner has now changed this:\n<<<\n{change}\n>>>\nThe records before the change: {json.dumps(before)}\n"
                   "Write all the records again as they stand after the change. A changed price takes its quote from the change.")

    def ask(text: str) -> tuple[dict[str, Any] | None, list[str]]:
        r = model.complete(agent="briefing", system=SYSTEM, prompt=text, tools=["write_business"], max_output_tokens=4000, profile="mid")
        if r.cost_usd is None:
            return None, ["the cost of the answer could not be read"]
        call = next((c for c in r.calls if c.tool == "write_business"), None)
        if call is None:
            return None, ["call write_business; an answer in words is not read"]
        if wrong := toolbox.problems(tools, "write_business", call.args):
            return None, wrong
        return check(call.args, source + "\n" + change)

    best, bad = ask(prompt)
    if bad:
        second, bad2 = ask(prompt + "\n\nYour last answer had these faults. Write all the records again, corrected:\n- " + "\n- ".join(bad[:12]))
        if second is not None and (best is None or len(bad2) <= len(bad)):
            best, bad = second, bad2
    if best is None:
        raise ValueError("the brief could not be read: " + "; ".join(bad)[:400])
    return best, bad


def replace_price(b: dict[str, Any], change: dict[str, Any], text: str) -> dict[str, Any] | None:
    """The owner's change applied by code when it is plain: an old price that is live now, and one new price. None: read it."""
    old = next((change[k] for k in ("old", "old_price", "from", "before", "previous") if isinstance(change.get(k), (int, float))), None)
    new = next((change[k] for k in ("new", "new_price", "to", "after") if isinstance(change.get(k), (int, float))), None)
    if partial(text):
        return None
    if old is None or new is None:
        m = re.search(r"from\s+(?:USD|US\$|\$)?\s?(\d[\d,]*(?:\.\d+)?)[^.\d]{0,30}?\bto\s+(?:USD|US\$|\$)?\s?(\d[\d,]*(?:\.\d+)?)(?!\s*(?:%|percent|days?|hours?))", text, re.I)
        if not m or not money_in(text):
            return None
        old, new = (float(x.replace(",", "")) for x in m.groups())
    hits = [(p, k) for p in b["products"] for k in ("price", "pilot_price") if k in p and float(p[k]["amount"]) == float(old)]
    if len(hits) != 1 or new <= 0:
        return None
    out = copy.deepcopy(b)
    p, k = hits[0]
    out["products"][b["products"].index(p)][k] = {"amount": float(new), "quote": f"changed by the owner from {old:g} to {new:g}"}
    return move_sentences(b, out)


# ---- the owner's figures in their own words (D130, D137) -------------------------------------------------------------
# A price is taken from a sentence only when code knows every word in it. "Raise it by $500", "we are considering $4,500" and "Product B is $500" each
# hold one amount and the word price, and none of them is our new price.
_PRICE_KNOWN = frozenset("""effective immediately now today from as of right away here on the a an our new full plan pilot pilots price priced pricing cost costs is are be will goes go going to up down raise raised raises
raising set sets change changed changes changing increase increased increases decrease decreased lower lowered reduce reduced for all every each everyone everybody customers customer clients companies teams please use this usd dollars
cents and at instead old was were longer no charge charged charges we i it its becomes become moves move moved rises rise drops drop standard product only same applies apply list listed updated update that's day week
note important hi hello thanks thank you""".split())
_PEOPLE = r"(?:employees|people|persons?|staff|engineers|seats|users|heads)"
_SIZES = (("least", re.compile(rf"\b(?:at least|a minimum of|minimum(?: of)?|from)\s+(\d[\d,]*)\+?\s*{_PEOPLE}|\b(\d[\d,]*)\s*(?:\+|or more)\s*{_PEOPLE}|\b(\d[\d,]*)\s+(?:{_PEOPLE} )?or more\b", re.I)),
          ("over", re.compile(rf"\b(?:over|more than|above|larger than|bigger than)\s+(\d[\d,]*)\s*{_PEOPLE}", re.I)),
          ("under", re.compile(rf"\b(?:under|fewer than|less than|below|smaller than)\s+(\d[\d,]*)\s*{_PEOPLE}", re.I)),
          ("most", re.compile(rf"\b(?:up to|at most|no more than|a maximum of|maximum(?: of)?)\s+(\d[\d,]*)\s*{_PEOPLE}|\b(\d[\d,]*)\s+(?:{_PEOPLE} )?or (?:fewer|less)\b", re.I)))
_GROUP = r"(?:compan(?:y|ies)|customers?|teams?|clients?|accounts?|buyers?|organi[sz]ations?|prospects?|firms?|startups?|enterprises?|agenc(?:y|ies))"
_FOR_SOME = re.compile(rf"\b(?:for|to|with) (?!(?:all|every|any|each|our|the|both)\b)(?:\w+ ){{0,3}}?{_GROUP}\b|\b(?:only|if|when|unless|provided|except|excluding|existing {_GROUP}|new {_GROUP}|first[- ]time|non-?profits?|per (?:seat|user|month|year))\b"
                       rf"|\bfor (?!(?:(?:the|a|an|our|your|all|every|any|each|both|new|this|one)\s+)*(?:standard\s+)?(?:all|everyone|everybody|anyone|pilots?|products?|now|today|good|orders?|{_GROUP}|\$?\d|USD)\b|(?:USD|US)?\$)\w+", re.I)
_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_FROM_THEN = re.compile(rf"\b(?:from|starting|as of|beginning|after|until|till|through|by|effective|on|in|starts?|starting in)\s+(?:the )?(?:(?:next|end|start|coming|new year)\b|day[ -]?\d|week[ -]?\d|month\b|\d{{1,2}}\b(?!\s*(?:employees|people))"
                        rf"|(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?\b|{_MONTHS}\b|tomorrow|\w+ (?:days|weeks|months)\b)|\btomorrow\b|\bnext (?:week|month|quarter|year|monday)\b", re.I)
# Money that is no price of ours: it changes nothing and puts nothing in doubt.
_OTHER_MONEY = re.compile(r"\b(?:competitors?'?s?|sav(?:e|es|ed|ing|ings)|budgets?|invoices?|refunds?|spend\w*|revenue|approval|approve[sd]?|orders? (?:already|that are) (?:placed|made)|(?:placed|existing|open) orders)\b|\b(?:over|above|under|below|up to|more than|less than)\s+(?:USD|US\$|\$)"
                          r"|\d\s?%|\bdiscounts?\b", re.I)


def _said(text: str) -> list[str]:
    """The owner's sentences, with phrases taken out that sound like a limit and are none, and "$4.5k" written in full."""
    text = re.sub(r"(\d+(?:\.\d+)?)\s?k\b", lambda m: f"{float(m.group(1)) * 1000:g}", text.replace("\u2019", "'"), flags=re.I)
    text = re.sub(r"\b(?:only )?from (?:now|here|today) on(?:wards?)?\b", "now", text, flags=re.I)
    text = re.sub(r"[,;]?\s*(?:and |with )?no discounts?(?: allowed| at all)?\b", "", text, flags=re.I)
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n", text) if s.strip()]


def sizes(text: str) -> list[tuple[str, int]]:
    return [(kind, int(next(g for g in m.groups() if g).replace(",", ""))) for kind, r in _SIZES for m in r.finditer(text)]


def fits_size(rule: list[tuple[str, int]], size: int) -> bool:
    return all({"least": size >= n, "over": size > n, "under": size < n, "most": size <= n}[kind] for kind, n in rule)


def only_size(text: str) -> bool:
    """The size of the company is the only thing that decides who gets this price."""
    rest = text
    for _, r in _SIZES:
        rest = r.sub(" ", rest)
    rest = re.sub(rf"\bonly\b|\b(?:for|to|with)?\s*{_GROUP}\b(?:\s+(?:with|of))?", " ", rest, flags=re.I)
    return not (_FOR_SOME.search(rest) or _FROM_THEN.search(rest))


def partial(text: str, later: bool = True) -> str | None:
    """The sentence of the owner that gives a price for some customers only, or (`later`) from some other day on. Such a price is never made the price for
    everybody."""
    return next((s for s in _said(text) if money_in(s) and not _OTHER_MONEY.search(s) and (_FOR_SOME.search(s) or sizes(s) or later and _FROM_THEN.search(s))), None)


def _other_product(s: str, names: list[str]) -> bool:
    ours = {re.sub(r"[\W_]+", " ", str(n)).lower().strip() for n in names if n}
    return any(re.sub(r"[\W_]+", " ", m.group(0)).lower().strip() not in ours for m in re.finditer(r"\bproduct[ -][A-Z0-9]\b", s, re.I))


def plain_price(text: str, names: list[str], live: dict[str, float]) -> tuple[str, float] | None:
    """("pilot_price", 4500.0) when one sentence says our new price in words code knows, and no other says another."""
    found = set()
    for s in _said(text):
        amounts = set(money_in(s))
        if len(amounts) > 1 and re.search(r"\b(?:now|instead|was|were|longer|from)\b", s, re.I):
            was = {k for k, v in live.items() if v in amounts}
            amounts -= set(live.values())        # "the $4,000 pilot is now $4,500"
        else:
            was = set()
        if len(amounts) != 1 or _OTHER_MONEY.search(s) or partial(s) or _other_product(s, names):
            continue
        rest = s
        for n in sorted(filter(None, map(str, names)), key=len, reverse=True):
            rest = re.sub(rf"(?<!\w){re.escape(n)}(?!\w)", " ", rest, flags=re.I)
        words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", rest.lower())
        key = "pilot_price" if "pilot" in s.lower() else "price" if re.search(r"\bplan\b", s, re.I) or len(live) < 2 else next(iter(was)) if len(was) == 1 else None      # which of two prices
        if key and all(w in _PRICE_KNOWN for w in words) and {"price", "priced", "pricing", "pilot", "pilots", "cost", "costs", "charge", "product"} & {*words, *(["product"] if rest != s else [])}:
            found.add((key, amounts.pop()))
    return found.pop() if len(found) == 1 else None


def doubt(text: str, names: list[str], applied: float | None = None) -> str | None:
    """The sentence with money in it that may be about our price and that code has not turned into one."""
    return next((s for s in _said(text) if (m := money_in(s)) and not (applied in m and not _FOR_SOME.search(s) and not sizes(s)) and not _OTHER_MONEY.search(s) and not _other_product(s, names)), None)


def new_figures(b: dict[str, Any], change: dict[str, Any], text: str) -> dict[str, Any] | None:
    """The owner's change as the Sim Hours market writes it (D114): `new_pilot_price_cents`, `min_free_company_size` and a product id, or one
    sentence with one price: "Product A pilot price is $4,500". None: it holds no figure of that kind, or it is not clear which one it changes."""
    out, did, product = copy.deepcopy(b), False, change.get("product_id")
    named = [p for p in out["products"] if product and p.get("their_id") == product or not product and any(
        re.search(rf"(?<!\w){re.escape(str(n)).replace('-', '[ -]')}(?!\w)", text, re.I) for n in (p["name"], p.get("their_id")) if n)]
    if not named and len(out["products"]) == 1 and not product:
        named = out["products"]
    if any(p.get("their_id") for p in b["products"]) and len(named) == 1:
        p, found = named[0], {}
        for k, v in change.items():
            if re.fullmatch(r"new_(?:\w+_)?price_cents", k) and isinstance(v, (int, float)) and v > 0:
                found["pilot_price" if "pilot" in k else "price"] = v / 100
        names = [n for q in out["products"] for n in (q["name"], q.get("their_id"), str(q.get("their_id") or "").replace("-", " ")) if n]
        if found and partial(text, later=not isinstance(change.get("effective_day"), (int, float))):       # a figure in the event's own field, but not for everybody or not yet
            found = {}
        elif not found and (plain := plain_price(text, names, {k: float(p[k]["amount"]) for k in ("price", "pilot_price") if k in p})):
            found = dict([plain])
        for k, amount in found.items():
            if k in p:
                p[k], did = {"amount": float(amount), "quote": text[:300]}, True
                out["changed"] = {"product": p.get("their_id")}
    if isinstance(size := change.get("min_free_company_size"), int) and size >= 0:
        out["min_free_company_size"], did = size, True
        out.setdefault("changed", {"product": product})
    return move_sentences(b, out) if did else None


def move_sentences(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """A changed price changes in the sentences that name it too (D108): an order said "USD 280. A pilot is two visits for USD 240"."""
    old = {p["name"]: p for p in before["products"]}
    for p in after["products"]:
        was = old.get(p["name"], {})
        for k in ("price", "pilot_price"):
            if k not in p or k not in was or float(p[k]["amount"]) == float(was[k]["amount"]):
                continue
            a, new = float(was[k]["amount"]), float(p[k]["amount"])
            shown = f"{new:,.0f}" if new == int(new) else f"{new:,.2f}"

            def swap(m: re.Match) -> str:
                number = (m.group(1) or m.group(2)).rstrip(",")     # "USD 240, paid up front"
                return m.group(0).replace(number, shown) if float(number.replace(",", "")) == a else m.group(0)
            for text in ("pitch", "pilot_terms"):
                if isinstance(p.get(text), str):
                    p[text] = _MONEY.sub(swap, p[text])
    return after


_ORDER_LINE = re.compile(r"    - They want the pilot: .*?(?=\n    - )", re.S)
ORDERS_AT_ONCE = """    - They order the pilot or plainly say yes to it: propose_pilot at once; no call has to come first. They must have named the
      week it starts (such as week-3). If they did not, ask which week and propose nothing yet. Say in send_reply that the owner
      confirms the order.
    - They are ready to book a call and name no time: book_call with the first free slot in the list, and confirm its date and time
      in send_reply.
    - They ask for something that a limit says we do not have: say plainly in send_reply that we do not have it, with no "soon" and no
      way around it, and use handoff_to_owner with what they asked for as the reason."""


def _lineage(version: int, at: str, why: str) -> list[dict[str, Any]]:
    return [{"version": version, "changed_by": "owner", "at": at, "why": why}]


def write(run: Path, b: dict[str, Any], *, owner_name: str, goal: dict[str, Any], defaults: dict[str, Any], at: datetime, version: int,
          why: str, addresses: dict[str, str], excluded: list[dict[str, Any]] = (), direct: bool = False, goes_alone: list[str] = ()) -> Registry:
    """Write this run's registries (a new folder, then swapped in whole) and load them. Raises ValueError if refused.
    `direct`: a customer may order in their first message, with the week it starts (D114). `goes_alone`: the setting of registries/simhours.yaml.
    `excluded`: the kinds of customers this owner never sells to (kinds.breakers); they hold for every product."""
    new = run / f"registries-v{version}"
    if new.exists():
        shutil.rmtree(new)
    shutil.copytree(DEFAULT_REGISTRY_DIR, new)
    for f in [*(new / "products").glob("*.yaml"), *(new / "owners").glob("*.yaml")]:
        f.unlink()
    first, iso = owner_name.split()[0] if owner_name.split() else "Owner", at.isoformat()
    ours = yaml.safe_load((DEFAULT_REGISTRY_DIR / "owners" / "samuel.yaml").read_text())
    for f in (new / "skills").glob("*.yaml"):
        f.write_text(f.read_text().replace("Samuel", first))
    # Words that fit only our own product are taken out of the prospect agent's guidance; its history stays as it is (D94).
    ap = new / "agents" / "prospect.yaml"
    guidance, mark, rest = ap.read_text().partition("\nlineage:")
    for old, fits in (("Samuel", first), ("what is waiting in their backlog", "what they need"), ("(backlog, ", "(what they need, "),
                      # "Which small changes would you like to start with?" went to somebody who buys invoice checks (D109)
                      ("propose_pilot, with `changes` listing the small changes\n      they named, in their own words.", "propose_pilot, with `changes` listing what\n      they asked for, in their own words."),
                      ("They agree to a pilot and have named no changes yet: ask which small changes they would start with.",
                       "They agree to a pilot: thank them and say in one sentence that the owner will confirm the next step.")):
        guidance = guidance.replace(old, fits)
    if direct:
        guidance = _ORDER_LINE.sub(ORDERS_AT_ONCE if "submit_order" not in goes_alone else ORDERS_AT_ONCE.replace(
            "Say in send_reply that the owner\n      confirms the order.", "Say in send_reply that you have their\n      order, for which week and at what price, and that you write to them if the start changes. Do not call it\n      placed or the week confirmed, and promise no other message about it."), guidance)
    ap.write_text(guidance + mark + rest)
    # People in a Sim Hours world are not at sandbox.test. Only this run's copy allows that: its mail can reach only the
    # world, and only people the world itself has shown us (world.Mail).
    sp = new / "schemas" / "owner.schema.json"
    sp.write_text(sp.read_text().replace("^[^@\\\\s]+@([a-z0-9-]+\\\\.)*sandbox\\\\.test$", "^\\\\S+@\\\\S+$"))

    asks = {a["action"] for a in b["needs_approval"]}
    waits_all = any(_EVERYTHING_WAITS.search(a["quote"]) for a in b["needs_approval"])
    # First messages always wait (new wording). Replies go alone only when the brief lists what waits and leaves them out.
    alone = ["send_reply"] if asks and "reply" not in asks and not waits_all else []
    alone += [t for t in ("send_first_message", "send_reply", "quote_price") if t in goes_alone and t not in alone]
    for t in alone:
        ap.write_text(ap.read_text().replace(f"  {t}: wait_for_approval", f"  {t}: act_and_tell"))
    goals = b["goals"] or [{"description": goal.get("measure") or goal.get("text") or "Calls booked", "target": 1}]
    statement = goal.get("text") or goals[0]["description"]
    owner = {"kind": "owner", "id": "samuel", "version": version, "status": "live", "name": owner_name,
             "contact": {"sandbox_address": "owner@world.sandbox.test", "timezone": "UTC"},
             "goal": {"statement": statement, "horizon_days": defaults["horizon_days"],
                      "measures": [{"id": slug(g["description"], "goal")[:40].strip("-"), **g} for g in goals]},
             "approves": ours["approves"], "sends_alone": alone,
             "people": [{"name": p["name"], "role": p.get("role") or "colleague", "sandbox_address": addresses[p["name"]],
                         "ask_about": p.get("ask_about") or ["how the business works"]} for p in b["people"] if p["name"] in addresses],
             "approved_templates": ours["approved_templates"],
             "template_wording": {t: [w.replace("Samuel", first) for w in ws if "backlog" not in w] for t, ws in ours["template_wording"].items()},
             "voice": f"Plain, short and friendly; one idea per paragraph; no hype words; says what the product has not shown it can "
                      f"do when that matters; signs as \"{first}\".",
             "lineage": _lineage(version, iso, why)}
    (new / "owners" / "samuel.yaml").write_text(yaml.safe_dump(owner, sort_keys=False, allow_unicode=True))

    seen: set[str] = set()
    for p in b["products"]:
        unit = p.get("unit") or "unit"
        price = p.get("price") or p.get("pilot_price")
        if price is None:
            continue  # no proven price: the product is not live, so nothing is offered
        if "price" not in p:
            unit = "pilot"
        pid = slug(p["name"], "product")
        while pid in seen:
            pid += "-2"
        seen.add(pid)
        offer: dict[str, Any] = {"unit": unit, "price": {"amount": price["amount"], "currency": "USD"}, "approved_discounts": [
            {"id": f"discount-{i}", "percent": d["percent"], "condition": d["condition"], "approved_at": iso}
            for i, d in enumerate(p["approved_discounts"], 1)]}
        if "pilot_price" in p:
            # A pilot whose size the pages do not give has none: "1 quarterly plans for USD 4,000" would be a false offer (D114).
            offer["pilot"] = {**({} if p.get("their_id") else {"units": p.get("pilot_units") or 1}), "price": {"amount": p["pilot_price"]["amount"], "currency": "USD"},
                              "terms": p.get("pilot_terms") or "Terms as the owner's brief states."}
        cap = p["max_open_pilots"]["value"] if "max_open_pilots" in p else defaults["max_open_pilots"]
        entry = {"kind": "product", "id": pid, "version": version, "status": "live", "owner": "samuel",
                 "name": f"{p['name']} ({p['called']})" if p.get("called") else p["name"],
                 "delivers": {"outcome": (p["claims"] or [p["name"]])[0], "for_whom": p["for_whom"] or "Teams that need it.",
                              "pitch": p.get("pitch") or f"{first} offers {p['name']}.",
                              "fit_signs": p.get("fit_signs") or [p["for_whom"] or "Needs it"],
                              "poor_fit_signs": [x for x in p.get("poor_fit_signs") or [] if not any(kinds.same(x, b["kind"]) for b in excluded)],
                              **({"dealbreakers": list(excluded)} if excluded else {})},
                 "offer": offer,
                 "evidence_sources": {"brief": {"url": "the owner's brief for this run", "local_default": str(run.resolve()), "env": "OPAGENT_RUN_BRIEF"}},
                 "claims": [{"id": b.get("evidence_ids", {}).get(c) or f"claim-{i}", "text": c, "evidence": [{"source": "brief", "path": "brief.md"}]} for i, c in enumerate(p["claims"], 1)],
                 "limits": [{"id": f"limit-{i}", "text": c, "source": "the owner's brief"} for i, c in enumerate(p["limits"], 1)],
                 "delivery_channel": {"kind": "factory_contract_v1", "contract": "factory/1.0.0", "tools": ["submit_order", "order_status"]},
                 "capacity": {"max_open": max(1, cap), "lead_time_days": 0}, "agents": ["lead", "research", "prospect", "pilot"],
                 "lineage": _lineage(version, iso, why)}
        (new / "products" / f"{pid}.yaml").write_text(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))

    def rule(file: str, params: dict[str, Any] | None, scope: dict[str, Any] | None = None) -> None:
        f = next((new / "rules").glob(f"{file}-*.yaml"))
        d = yaml.safe_load(f.read_text())
        if params is None:
            f.unlink()  # our own habit, not this owner's rule
            return
        d["check"]["params"] = {**d["check"].get("params", {}), **params}
        d["scope"] = scope or d["scope"]
        f.write_text(yaml.safe_dump(d, sort_keys=False, allow_unicode=True))

    rule("R08", {"max": b["followup_limit"]["value"] if "followup_limit" in b else defaults["followup_limit"]})
    rule("R09", {"days": b["days_between_messages"]["value"] if "days_between_messages" in b else defaults["days_between_messages"]})
    q = b.get("quiet_hours")
    rule("R10", {"start": q["start"], "end": q["end"], "weekends": bool(q.get("weekends"))} if q else None)
    # Where the owner's calendar lists what is open and customers order at once, a day of notice is our habit and not this owner's rule (D114).
    rule("R13", {"min_lead_days": b["call_lead_days"]["value"] if "call_lead_days" in b else 0 if direct else defaults["call_lead_days"]})
    rule("R14", {}, {"level": "business"})

    reg = registry_mod.load(new)
    if reg.errors or not reg.owners:
        raise ValueError("entries refused: " + "; ".join(reg.errors)[:600])
    return reg
