"""Client-side tokens-per-minute limiter.

Free tiers limit tokens per minute as well as requests (Groq's free tier allows
about 8,000 TPM for some models). Requests that would go over the limit wait until
enough of the last minute's usage has expired, instead of being rejected with 429.
Token counts are estimated before the call (prompt characters / 4 plus an output
allowance), which is close enough to keep under the provider's window.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable

from langchain_core.messages import BaseMessage
from langchain_core.prompt_values import PromptValue

WINDOW_SECONDS = 60.0


class TokenRateLimiter:
    def __init__(
        self,
        tokens_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        if tokens_per_minute <= 0:
            raise ValueError("tokens_per_minute must be positive")
        self.capacity = tokens_per_minute
        self.clock = clock
        self.sleep = sleep
        self._spent: deque[tuple[float, int]] = deque()
        self._lock = asyncio.Lock()

    def _used(self, now: float) -> int:
        while self._spent and now - self._spent[0][0] >= WINDOW_SECONDS:
            self._spent.popleft()
        return sum(tokens for _, tokens in self._spent)

    async def acquire(self, tokens: int) -> float:
        """Wait until ``tokens`` fit in the window, then record them. Returns the
        seconds waited. A single request larger than the limit is capped to it."""
        tokens = min(max(tokens, 1), self.capacity)
        waited = 0.0
        async with self._lock:
            while True:
                now = self.clock()
                if self._used(now) + tokens <= self.capacity:
                    self._spent.append((now, tokens))
                    return waited
                delay = WINDOW_SECONDS - (now - self._spent[0][0]) + 0.05
                waited += delay
                await self.sleep(delay)  # type: ignore[misc]


def estimate_tokens(prompt: object, output_allowance: int = 600) -> int:
    """Characters / 4 of what the provider is sent, plus an output allowance. For
    messages that is their content and tool calls; their Python repr would also count
    metadata (usage, reasoning, ids) that is never sent, and over-throttle."""
    if isinstance(prompt, PromptValue):
        prompt = prompt.to_messages()
    if isinstance(prompt, list | tuple) and all(isinstance(m, BaseMessage) for m in prompt):
        chars = sum(len(str(m.content)) + len(str(getattr(m, "tool_calls", None) or "")) for m in prompt)
    else:
        chars = len(str(prompt))
    return chars // 4 + output_allowance
