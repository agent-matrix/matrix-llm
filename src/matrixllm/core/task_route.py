"""Explicit task policy. No discovery, availability checks or unrestricted fallback."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx

CHAIN = ("matrixnode", "openai", "anthropic", "google", "ibm")
ALIASES = {
    "ollama": "matrixnode",
    "node": "matrixnode",
    "compat": "openai",
    "gemini": "google",
    "watsonx": "ibm",
}


class Unavailable(RuntimeError):
    """No eligible provider or no complete response. Never carries provider details."""


class Interrupted(Unavailable):
    """The consumer has already received data and must show an interruption."""


@dataclass(frozen=True)
class Profile:
    """Trusted grant with a process-local absolute monotonic deadline."""

    tenant: str
    task_id: str
    model: str
    permitted: frozenset[str]
    data_class: str
    local_only: bool
    deadline: float
    cost_ceiling: int
    max_attempts: int = 1

    def __post_init__(self):
        if not all(
            isinstance(s, str) and s.strip() == s and s
            for s in (self.tenant, self.task_id, self.model, self.data_class)
        ):
            raise ValueError("invalid scope")
        if (
            type(self.local_only) is not bool
            or not isinstance(self.permitted, frozenset)
            or not self.permitted.issubset(CHAIN)
            or type(self.cost_ceiling) is not int
            or self.cost_ceiling < 0
            or type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= 3
            or not math.isfinite(self.deadline)
        ):
            raise ValueError("invalid limits")


@dataclass(frozen=True)
class Offering:
    """Trusted upper bound per request for one exact, fixed provider instance."""

    key: str
    provider: Any
    model: str
    local: bool
    classes: frozenset[str]
    max_cost: int
    stream_backend: str | None = None


@dataclass
class Attempt:
    attempt_id: str
    provider: str
    model: str
    reason: str
    reserved: int
    status: str = "started"
    completion_tokens: int | None = None


class TaskRoute:
    def __init__(
        self,
        providers,
        profile: Profile,
        inventory: tuple[Offering, ...],
        active: Callable[[], bool],
    ):
        self.profile = profile
        self.active = active
        self.attempts: list[Attempt] = []
        self._used = False
        if len({item.key for item in inventory}) != len(inventory):
            raise ValueError("ambiguous inventory")
        # Never inspect a provider to learn locality. Match a trusted instance by identity.
        self._eligible = {
            i.key: i
            for i in inventory
            if (
                i.key in profile.permitted
                and i.provider is not None
                and providers.get(i.key) is i.provider
                and i.model == profile.model
                and isinstance(i.classes, frozenset)
                and profile.data_class in i.classes
                and type(i.local) is bool
                and (i.local or not profile.local_only)
                and type(i.max_cost) is int
                and 0 <= i.max_cost <= profile.cost_ceiling
            )
        }

    def _remaining(self) -> float:
        try:
            valid = self.active() is True
        except Exception:  # noqa: BLE001 - never expose host credentials
            valid = False
        seconds = self.profile.deadline - monotonic()
        if not valid or seconds <= 0:
            raise Unavailable("expired or withdrawn")
        return seconds

    def _choices(self, model, *, streaming=False):
        if self._used:
            raise Unavailable("route already consumed")
        self._used = True
        pin = None
        if model != self.profile.model:
            prefix, sep, raw = model.partition("/")
            pin = ALIASES.get(prefix, prefix)
            if not sep or pin not in CHAIN or raw != self.profile.model:
                raise Unavailable("unknown model or alias")
        remaining = self.profile.cost_ceiling
        for key in CHAIN:
            if len(self.attempts) >= self.profile.max_attempts:
                break
            item = self._eligible.get(key)
            if not item or (pin and pin != key) or item.max_cost > remaining:
                continue
            self._remaining()
            factory = getattr(item.provider, "bind_stream", None) if streaming else None
            if streaming and not callable(factory):
                continue
            remaining -= item.max_cost
            attempt = Attempt(
                uuid4().hex,
                key,
                item.model,
                "approved_local" if item.local else "approved_hosted",
                item.max_cost,
            )
            yield item, attempt, factory
        raise Unavailable("no eligible route")

    async def chat(
        self, *, model: str, messages: list[dict], temperature: float | None = None
    ) -> str:
        for item, attempt, _ in self._choices(model):
            timeout = self._remaining()
            self.attempts.append(attempt)
            try:
                result = await asyncio.wait_for(
                    item.provider.chat(
                        model=f"{item.key}/{item.model}",
                        messages=messages,
                        temperature=temperature,
                    ),
                    timeout,
                )
                self._remaining()
                if not isinstance(result, str) or not result:
                    raise Unavailable("invalid response")
            except (httpx.ConnectError, httpx.ConnectTimeout):
                attempt.status = "connect_failed"
                continue
            except asyncio.CancelledError:
                attempt.status = "cancelled"
                raise
            except Exception:  # noqa: BLE001 - discard upstream text and credentials
                attempt.status = "unavailable"
                raise Unavailable("generation unavailable") from None
            attempt.status = "completed"
            return result
        raise Unavailable("no eligible route")

    async def stream(self, *, model: str, messages: list[dict]):
        """An offering may bind one LM-045 stream. It cannot run its own fallback."""
        for item, attempt, factory in self._choices(model, streaming=True):
            emitted = False
            try:
                session = factory(attempt.attempt_id)
                binding = session.binding
                if (
                    len(session.backends) != 1
                    or session.backends[0].provider != item.stream_backend
                    or binding.model != item.model
                    or binding.attempt_id != attempt.attempt_id
                    or not binding.streaming
                    or session.started
                    or (session.backends[0].provider == "local") != item.local
                    or binding.request_id != self.profile.task_id
                ):
                    raise Unavailable("invalid stream binding")
                self._remaining()
                self.attempts.append(attempt)
                async with aclosing(session.stream(messages)) as source:
                    while True:
                        timeout = self._remaining()
                        try:
                            chunk = await asyncio.wait_for(anext(source), timeout)
                        except StopAsyncIteration:
                            break
                        self._remaining()
                        if chunk.get("model") != item.model or "error" in chunk:
                            raise Unavailable("invalid response")
                        count = (chunk.get("usage") or {}).get("completion_tokens")
                        if count is not None:
                            if type(count) is not int or count < 0:
                                raise Unavailable("invalid usage")
                            attempt.completion_tokens = count
                        emitted = True
                        yield chunk
                if (
                    not emitted
                    or len(session.receipts) != 1
                    or session.receipts[0]["reason"] != "completed"
                ):
                    raise Unavailable("missing completion")
                attempt.status = "completed"
                return
            except (asyncio.CancelledError, GeneratorExit):
                attempt.status = "cancelled"
                raise
            except Exception:  # noqa: BLE001 - do not leak upstream bodies
                if emitted:
                    attempt.status = "interrupted"
                    raise Interrupted("generation interrupted") from None
                attempt.status = "unavailable"
                raise Unavailable("generation unavailable") from None
