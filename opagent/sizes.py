"""How many people work at a company, in a rule of the owner (D130, D147)."""

from __future__ import annotations

import re

_PEOPLE = r"(?:employees|people|persons?|staff|engineers|seats|users|heads)"
_SIZES = (("least", re.compile(rf"\b(?:at least|a minimum of|minimum(?: of)?|from)\s+(\d[\d,]*)\+?\s*{_PEOPLE}|\b(\d[\d,]*)\s*(?:\+|or more)\s*{_PEOPLE}|\b(\d[\d,]*)\s+(?:{_PEOPLE} )?or more\b", re.I)),
          ("over", re.compile(rf"\b(?:over|more than|above|larger than|bigger than)\s+(\d[\d,]*)\s*{_PEOPLE}", re.I)),
          ("under", re.compile(rf"\b(?:under|fewer than|less than|below|smaller than)\s+(\d[\d,]*)\s*{_PEOPLE}", re.I)),
          ("most", re.compile(rf"\b(?:up to|at most|no more than|a maximum of|maximum(?: of)?)\s+(\d[\d,]*)\s*{_PEOPLE}|\b(\d[\d,]*)\s+(?:{_PEOPLE} )?or (?:fewer|less)\b", re.I)))


def sizes(text: str) -> list[tuple[str, int]]:
    return [(kind, int(next(g for g in m.groups() if g).replace(",", ""))) for kind, r in _SIZES for m in r.finditer(text)]


def without_sizes(text: str) -> str:
    for _, r in _SIZES:
        text = r.sub(" ", text)
    return text


def fits_size(rule: list[tuple[str, int]], size: int) -> bool:
    return all({"least": size >= n, "over": size > n, "under": size < n, "most": size <= n}[kind] for kind, n in rule)
