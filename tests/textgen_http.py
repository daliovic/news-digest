"""Helpers for the API adapter tests: recorded responses and a fake transport (no network)."""

import datetime as dt
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path

from news_digest.config import TextConfig, TextPrices
from news_digest.textgen.base import AdapterRequest
from news_digest.textgen.http_api import HttpResponse

RECORDED = Path(__file__).resolve().parent / "fixtures" / "textgen"
FAKE_KEY = "fake-key-DO-NOT-LEAK-7d1e0c9a42b6"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["for_you"],
    "properties": {"for_you": {"type": "array", "items": {"type": "string"}}},
}


def recorded(name: str, key: str = FAKE_KEY) -> HttpResponse:
    """A recorded response. `{{key}}` in a body stands for the key, as a provider that echoes it would send."""
    rec = json.loads((RECORDED / name).read_text(encoding="utf-8"))
    text = rec["body_text"] if "body_text" in rec else json.dumps(rec["body"])
    return HttpResponse(rec["status"], text.replace("{{key}}", key).encode("utf-8"), rec["headers"])


@dataclass
class Sent:
    method: str
    url: str
    headers: dict
    body: bytes | None
    timeout_s: float

    def json(self) -> dict:
        assert self.body is not None
        return json.loads(self.body)


@dataclass
class FakeTransport:
    responses: list = field(default_factory=list)  # HttpResponse, or an exception to raise
    sent: list[Sent] = field(default_factory=list)

    def request(self, method, url, headers, body, timeout_s, cancel: threading.Event, redact) -> HttpResponse:
        self.sent.append(Sent(method, url, dict(headers), body, timeout_s))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def prices_for(model: str, price_in: float, price_out: float) -> TextPrices:
    return TextPrices(dt.date(2026, 11, 28), price_in, price_out, model)


def text_cfg(method: str, **changes) -> TextConfig:
    base_url = "https://api.example.test/v1" if method == "openai_compat" else "https://anthropic.example.test"
    values = {
        "method": method,
        "model": "test-model",
        "models": ("test-model",),
        "base_url": base_url,
        "api_key_env": "TEST_API_KEY",
        "max_output_tokens": 8000,
        "timeout_s": 120,
    }
    values.update(changes)
    return TextConfig(**values)


def adapter_request(cfg: TextConfig, task: str = "shortlist", attempt: int = 1) -> AdapterRequest:
    return AdapterRequest(task, "system prompt", "user input", SCHEMA, cfg, attempt)
