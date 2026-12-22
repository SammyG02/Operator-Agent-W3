"""The model interface. The executor calls a Model; which provider sits behind it is configuration.

A real provider is added once the owner chooses a key and a spending cap. Until then ScriptedModel stands in: it
answers from a script, so the whole loop can be tested at no cost and with the same answer every time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass
class ToolCall:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelReply:
    calls: list[ToolCall]
    reason: str                 # the model's own short account of why: goes into the trace
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float | None      # None: the provider's usage report could not be read (the executor fails closed)


class Model(Protocol):
    def complete(self, *, agent: str, system: str, prompt: str, tools: list[str], max_output_tokens: int) -> ModelReply: ...


class ScriptedModel:
    """Answers from a function of (agent, prompt). Counts calls; costs nothing."""

    def __init__(self, script: Callable[[str, str], ModelReply | dict[str, Any]], name: str = "scripted"):
        self.script = script
        self.name = name
        self.calls = 0

    def complete(self, *, agent: str, system: str, prompt: str, tools: list[str], max_output_tokens: int) -> ModelReply:
        self.calls += 1
        out = self.script(agent, prompt)
        if isinstance(out, ModelReply):
            return out
        calls = [ToolCall(c["tool"], c.get("args", {})) for c in out.get("calls", [])]
        return ModelReply(calls, out.get("reason", ""), self.name, len(prompt) // 4,
                          len(json.dumps(out)) // 4, 0.0)
