import asyncio
import json
import os
from dataclasses import asdict, replace
from time import monotonic
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from matrixllm.core.policy_router import PolicyRouter
from matrixllm.core.task_route import Interrupted, Offering, Profile, Unavailable

MODEL = "fixture:1"
SECRET = "private-prompt-sentinel"
MESSAGES = [{"role": "user", "content": SECRET}]


def profile(**changes):
    return replace(
        Profile(
            "tenant",
            "request",
            MODEL,
            frozenset({"matrixnode", "openai"}),
            "internal",
            True,
            monotonic() + 3,
            4,
            2,
        ),
        **changes
    )


@pytest.fixture
def pair():
    local = Mock(chat=AsyncMock(return_value="local"), list_models=AsyncMock())
    hosted = Mock(chat=AsyncMock(return_value="hosted"), list_models=AsyncMock())
    router = PolicyRouter({"matrixnode": local, "openai": hosted})
    inventory = (
        Offering("matrixnode", local, MODEL, True, frozenset({"internal"}), 1, "local"),
        Offering("openai", hosted, MODEL, False, frozenset({"internal"}), 3, "groq"),
    )
    return router, inventory, local, hosted


def route(pair, approved=None, active=lambda: True):
    router, inventory, _, _ = pair
    return router.for_task(approved or profile(), inventory, active=active)


def chat(task, model=MODEL):
    return asyncio.run(task.chat(model=model, messages=MESSAGES))


def test_legacy_and_task_shapes(pair):
    router, _, local, _ = pair
    old = asyncio.run(router.decide("matrixnode/" + MODEL))
    assert old.provider is local and old.model == "matrixnode/" + MODEL
    task = route(pair)
    assert chat(task, "ollama/" + MODEL) == "local"
    local.chat.assert_awaited_once_with(
        model=old.model, messages=MESSAGES, temperature=None
    )
    with pytest.raises(Unavailable):
        chat(task)


def test_local_outage_never_probes_hosted(pair, caplog):
    _, _, local, hosted = pair
    local.chat.side_effect = httpx.ConnectError(SECRET)
    task = route(pair)
    with pytest.raises(Unavailable) as error:
        chat(task)
    assert hosted.mock_calls == []
    hosted.chat.assert_not_awaited()
    hosted.list_models.assert_not_awaited()
    assert [a.status for a in task.attempts] == ["connect_failed"]
    assert SECRET not in caplog.text + str(error.value) + str(task.attempts)


@pytest.mark.parametrize(
    "model", ["unknown/fixture:1", "openai/fixture:1", "fixture:2", ""]
)
def test_unknown_or_forbidden_alias(pair, model):
    with pytest.raises(Unavailable):
        chat(route(pair), model)
    for provider in pair[2:]:
        provider.chat.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"deadline": 0},
        {"cost_ceiling": 0},
        {"data_class": "restricted"},
        {"permitted": frozenset()},
        {"model": "other"},
    ],
)
def test_never_attempts(pair, changes):
    task = route(pair, profile(**changes))
    with pytest.raises(Unavailable):
        chat(task)
    assert task.attempts == []


def test_instance_must_match(pair):
    pair[0].providers["matrixnode"] = pair[3]
    with pytest.raises(Unavailable):
        chat(route(pair))
    pair[3].chat.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"max_attempts": 4},
        {"max_attempts": True},
        {"deadline": float("inf")},
        {"cost_ceiling": -1},
        {"local_only": "false"},
    ],
)
def test_unbounded_input(changes):
    with pytest.raises(ValueError):
        profile(**changes)


@pytest.mark.parametrize(
    "changes,model",
    [
        ({"cost_ceiling": 3}, MODEL),
        ({"max_attempts": 1}, MODEL),
        ({}, "matrixnode/" + MODEL),
    ],
)
def test_retry_limit_or_pin(pair, changes, model):
    pair[2].chat.side_effect = httpx.ConnectTimeout(SECRET)
    task = route(pair, profile(local_only=False, **changes))
    with pytest.raises(Unavailable):
        chat(task, model)
    assert len(task.attempts) == 1
    pair[3].chat.assert_not_awaited()


def test_connection_error_only(pair):
    pair[2].chat.side_effect = httpx.ConnectError(SECRET)
    task = route(pair, profile(local_only=False))
    assert chat(task) == "hosted"
    assert len({r.attempt_id for r in task.attempts}) == 2
    assert sum(a.reserved for a in task.attempts) == 4
    assert task.attempts[1].reason == "approved_hosted"


def test_recheck_before_retry(pair):
    allowed = [True]

    async def down(**kwargs):
        allowed[0] = False
        raise httpx.ConnectError(SECRET)

    pair[2].chat.side_effect = down
    with pytest.raises(Unavailable):
        chat(route(pair, profile(local_only=False), lambda: allowed[0]))
    pair[3].chat.assert_not_awaited()


def test_unknown_outcome_no_retry(pair):
    pair[2].chat.side_effect = httpx.ReadTimeout(SECRET)
    task = route(pair, profile(local_only=False))
    with pytest.raises(Unavailable) as error:
        chat(task)
    assert SECRET not in str(error.value)
    pair[3].chat.assert_not_awaited()


@pytest.mark.parametrize("mode", ["cancel", "deadline"])
def test_bounded_wait(pair, mode):
    async def run():
        closed = asyncio.Event()

        async def block(**kw):
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        pair[2].chat.side_effect = block
        task = route(pair, profile(local_only=False, deadline=monotonic() + 0.1))
        job = asyncio.create_task(task.chat(model=MODEL, messages=MESSAGES))
        if mode == "cancel":
            await asyncio.sleep(0.01)
            job.cancel()
        with pytest.raises(asyncio.CancelledError if mode == "cancel" else Unavailable):
            await job
        assert closed.is_set() and len(task.attempts) == 1
        pair[3].chat.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.skipif(
    os.getenv("MATRIX_BOUND_CHAT") != "1", reason="requires LM-045 checkout"
)
@pytest.mark.parametrize("mode", ["drop", "complete", "close", "cancel"])
def test_bound_chat(pair, mode, caplog):
    from ollabridge.policies.bound import Binding, BoundChat

    sessions = []
    hosts = []
    closed = asyncio.Event()
    started = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"model":"fixture:1","choices":[{"delta":{"content":"hi"}}],'
                b'"usage":{"completion_tokens":1}}\n\n'
            )
            if mode == "complete":
                yield b'data: {"model":"fixture:1","choices":[{"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"
            if mode == "cancel":
                started.set()
                await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    def handle(request):
        hosts.append(request.url.host)
        assert request.headers["x-attempt-id"] == sessions[0].binding.attempt_id
        return httpx.Response(200, stream=Body())

    def factory(attempt_id):
        grant = Binding(
            profile="fast",
            request_id="request",
            attempt_id=attempt_id,
            model=MODEL,
            permitted_providers=("local",),
            remaining_tokens=4,
            timeout_ms=2000,
            streaming=True,
            inventory=(
                {
                    "provider": "local",
                    "models": [MODEL],
                    "device_tags": ["gpu"],
                    "features": ["streaming"],
                    "url": "http://127.0.0.1:11434/v1/chat/completions",
                },
            ),
        )
        sessions.append(BoundChat(grant, transport=httpx.MockTransport(handle)))
        return sessions[-1]

    pair[2].bind_stream = factory
    task = route(pair, profile(local_only=False))

    async def run():
        stream = task.stream(model=MODEL, messages=MESSAGES)
        assert (await anext(stream))["choices"][0]["delta"]["content"] == "hi"
        if mode == "drop":
            with pytest.raises(Interrupted):
                await anext(stream)
        elif mode == "complete":
            assert len([item async for item in stream]) == 1
        elif mode == "close":
            await stream.aclose()
        else:
            reading = asyncio.create_task(anext(stream))
            await asyncio.wait_for(started.wait(), 1)
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading

    asyncio.run(run())
    assert hosts == ["127.0.0.1"] and closed.is_set()
    (attempt,) = task.attempts
    assert attempt.status == {"drop": "interrupted", "complete": "completed"}.get(
        mode, "cancelled"
    )
    assert attempt.completion_tokens == 1
    assert len(sessions[0].receipts) == 1 and pair[3].mock_calls == []
    assert SECRET not in caplog.text + json.dumps(asdict(attempt)) + str(
        sessions[0].receipts
    )
