"""FakeTTS: a provider for tests. No network; the "voice" is a sine wave.

It goes through the same SectionTts logic as the real adapters (cache, quota counter, spacing, no retry, dropped
text check), so radio job tests see the real rules. Each section becomes `s_per_char * len(text)` seconds of tone
with a little silence before and after.

- `cut_short={index: share}` keeps only that share of a section's tone, like a model that skips text.
- `fail={index: error}` raises that error when the section is sent (the attempt still counts).
- `fail_check={index: error}` raises that error when the section is checked (nothing is sent).
- `answered_model` is the model the answers name (None, the default, like an answer that names none).
- `sent` lists the texts sent, in order.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import audio
from .base import TtsRequest
from .engine import SectionTts, Sent

FAKE_S_PER_CHAR = 0.055
EDGE_SILENCE_S = 0.2


@dataclass(frozen=True)
class FakeBody:
    index: int
    text: str


class FakeTTS(SectionTts):
    provider = "fake"

    def __init__(
        self,
        *,
        model: str = "fake-tts",
        s_per_char: float = FAKE_S_PER_CHAR,
        cut_short: Mapping[int, float] | None = None,
        fail: Mapping[int, BaseException] | None = None,
        fail_check: Mapping[int, BaseException] | None = None,
        provider: str = "fake",
        answered_model: str | None = None,
        **kwargs: Any,
    ):
        super().__init__(model=model, **kwargs)
        self.answered_model = answered_model  # the model the answers name (None: they name none)
        self.provider = provider  # a fallback in tests needs another name (the counter is per provider and model)
        self.s_per_char = s_per_char
        self.cut_short = dict(cut_short or {})
        self.fail = dict(fail or {})
        self.fail_check = dict(fail_check or {})
        self.sent: list[str] = []
        self.checked: list[str] = []

    def _prepare(self, index: int, text: str, req: TtsRequest, model: str) -> FakeBody:
        return FakeBody(index, text)

    def _check(self, prepared: FakeBody, model: str) -> int:
        self.checked.append(prepared.text)
        if prepared.index in self.fail_check:
            raise self.fail_check[prepared.index]
        return len(prepared.text)

    def _send(self, prepared: FakeBody, model: str) -> Sent:
        self.sent.append(prepared.text)
        if prepared.index in self.fail:
            raise self.fail[prepared.index]
        seconds = len(prepared.text) * self.s_per_char * self.cut_short.get(prepared.index, 1.0)
        wav = audio.sine_wav(seconds, lead_s=EDGE_SILENCE_S, trail_s=EDGE_SILENCE_S)
        return Sent(
            wav=wav,
            request_id=f"fake-{len(self.sent)}",
            input_tokens=len(prepared.text),
            output_tokens=round(seconds * 25),
            answered_model=self.answered_model,
        )
