"""FakeText: a scripted adapter for tests. It never calls a model.

Give it, per task, the answers to return in order. An answer is a string (returned as is), any other JSON
value (returned as JSON text), an AdapterResponse (returned as is, for a cut answer for example), or a function
that gets the AdapterRequest and returns one of those. Every request is kept in `requests` so tests can check
what the model would have seen.
"""

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from news_digest.textgen.base import AdapterRequest, AdapterResponse, OnEvent, Usage

Answer = str | dict | list | AdapterResponse | Callable[[AdapterRequest], Any]


class FakeText:
    def __init__(
        self,
        answers: Mapping[str, Sequence[Answer]],
        usage: Usage | None = None,
        answered_models: Mapping[str, str] | None = None,
    ):
        """`answered_models`: per task, the model id the answers name (None: no model, like claude_cli)."""
        self._answers = {task: list(items) for task, items in answers.items()}
        self.usage = usage or Usage(1000, 200, 0.001)
        self.answered_models = dict(answered_models or {})
        self.requests: list[AdapterRequest] = []

    def complete(self, request: AdapterRequest, on_event: OnEvent, cancel: threading.Event) -> AdapterResponse:
        self.requests.append(request)
        queue = self._answers.get(request.task)
        if not queue:
            raise AssertionError(f"FakeText has no answer left for task {request.task!r}")
        answer = queue.pop(0)
        if callable(answer):
            answer = answer(request)
        on_event({"type": "detail", "task": request.task, "detail": "fake model answered"})
        if isinstance(answer, AdapterResponse):
            return answer
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return AdapterResponse(text, self.usage, self.answered_models.get(request.task))

    def calls(self, task: str) -> list[AdapterRequest]:
        return [r for r in self.requests if r.task == task]
