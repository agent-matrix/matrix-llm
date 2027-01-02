"""Streaming eligibility and accounting with a single affordable adapter."""

import unittest
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

from matrixllm.core.policy_router import PolicyRouter
from matrixllm.core.task_route import Offering, Profile, Unavailable


class StreamBudgetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = Mock(spec=["chat"])
        self.hosted = Mock(spec=["bind_stream"])
        self.hosted.bind_stream.side_effect = self.bind
        self.router = PolicyRouter({"matrixnode": self.local, "openai": self.hosted})
        classes = frozenset({"internal"})
        self.inventory = (
            Offering("matrixnode", self.local, "m", True, classes, 1, "local"),
            Offering("openai", self.hosted, "m", False, classes, 3, "groq"),
        )

    @staticmethod
    def bind(attempt_id):
        async def stream(messages):
            yield {"model": "m"}

        return SimpleNamespace(
            binding=SimpleNamespace(
                attempt_id=attempt_id, request_id="task", model="m", streaming=True
            ),
            backends=[SimpleNamespace(provider="groq")],
            started=False,
            stream=stream,
            receipts=[{"reason": "completed"}],
        )

    def route(self, ceiling=3, local_only=False):
        profile = Profile(
            tenant="tenant",
            task_id="task",
            model="m",
            permitted=frozenset({"matrixnode", "openai"}),
            data_class="internal",
            local_only=local_only,
            deadline=monotonic() + 3,
            cost_ceiling=ceiling,
            max_attempts=1,
        )
        return self.router.for_task(profile, self.inventory, active=lambda: True)

    async def test_skip_non_streaming_provider_without_reserving_cost(self):
        task = self.route()
        chunks = [chunk async for chunk in task.stream(model="m", messages=[])]
        self.assertEqual(chunks, [{"model": "m"}])
        (attempt,) = task.attempts
        self.hosted.bind_stream.assert_called_once_with(attempt.attempt_id)
        self.assertEqual(attempt.provider, "openai")
        self.assertEqual(attempt.reserved, 3)
        self.assertEqual(attempt.status, "completed")
        self.local.chat.assert_not_called()

    async def test_skip_does_not_override_cost_locality_or_pin(self):
        for task, model in (
            (self.route(ceiling=2), "m"),
            (self.route(local_only=True), "m"),
            (self.route(), "matrixnode/m"),
        ):
            with self.assertRaises(Unavailable):
                await anext(task.stream(model=model, messages=[]))
            self.assertEqual(task.attempts, [])
        self.hosted.bind_stream.assert_not_called()
        self.local.chat.assert_not_called()
