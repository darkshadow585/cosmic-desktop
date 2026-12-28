"""Resilient provider fallback wrapper with circuit-breaker cooldown.

When a primary provider (for example a remote Google Colab Pro GPU tunnel)
fails, disconnects, returns 502/503/530, or times out *before* emitting any
token, `FallbackProvider` trips a shared `CircuitBreaker` and seamlessly
switches to the configured secondary cloud provider.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Callable, Sequence

from .base import Frame, Message, Provider, ProviderError, StreamTiming, ToolSpec

__all__ = ["CircuitBreaker", "FallbackProvider", "ProviderFallbackSwitch"]


class ProviderFallbackSwitch(ProviderError):
    """Raised when primary fails before first token and secondary uses a
    different coordinate space (e.g. norm1000 vs pixels), so the brain loop
    can immediately rebuild the system prompt and parser with zero sleep."""


class CircuitBreaker:
    """Simple monotonic-clock cooldown shared across turns of a session."""

    def __init__(self, cooldown_s: float = 60.0) -> None:
        self.cooldown_s = max(1.0, float(cooldown_s))
        self._open_until = 0.0
        self.last_error = ""

    def is_open(self) -> bool:
        return time.monotonic() < self._open_until

    def trip(self, reason: str = "") -> None:
        self._open_until = time.monotonic() + self.cooldown_s
        self.last_error = reason[:300]

    def reset(self) -> None:
        self._open_until = 0.0
        self.last_error = ""

    def remaining_s(self) -> float:
        return max(0.0, self._open_until - time.monotonic())


class FallbackProvider:
    """Wraps a primary and secondary `Provider` with pre-first-token failover."""

    def __init__(
        self,
        primary: Provider,
        secondary: Provider,
        *,
        breaker: CircuitBreaker | None = None,
        first_token_timeout_s: float = 12.0,
        on_fallback: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.primary = primary
        self.secondary = secondary
        self.breaker = breaker or CircuitBreaker(cooldown_s=60.0)
        self.first_token_timeout_s = max(1.0, float(first_token_timeout_s))
        self.on_fallback = on_fallback

    @property
    def using_fallback(self) -> bool:
        return self.breaker.is_open()

    @property
    def active(self) -> Provider:
        return self.secondary if self.using_fallback else self.primary

    @property
    def name(self) -> str:
        return self.active.name

    @property
    def vendor(self) -> str:
        return getattr(self.active, "vendor", "fallback")

    @property
    def coordinate_space(self) -> str:
        return getattr(self.active, "coordinate_space", "pixels")

    @property
    def supports_images(self) -> bool:
        return bool(getattr(self.active, "supports_images", True))

    @property
    def timing(self) -> StreamTiming | None:
        return getattr(self.active, "timing", None)

    @timing.setter
    def timing(self, value: StreamTiming | None) -> None:
        try:
            setattr(self.active, "timing", value)
        except AttributeError:
            pass

    async def warm(self) -> None:
        warm_fn = getattr(self.primary, "warm", None)
        if callable(warm_fn):
            await warm_fn()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if self.breaker.is_open():
            async for chunk in self.secondary.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield chunk
            return

        gen = self.primary.stream(messages, images=images, tools=tools, max_tokens=max_tokens)
        ait = gen.__aiter__()
        yielded = False
        try:
            async with asyncio.timeout(self.first_token_timeout_s):
                first = await ait.__anext__()
        except StopAsyncIteration:
            return
        except asyncio.CancelledError:
            aclose = getattr(gen, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
            raise
        except Exception as exc:
            aclose = getattr(gen, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
            reason = f"{type(exc).__name__}: {exc}"[:240]
            self.breaker.trip(reason)
            if self.on_fallback is not None:
                try:
                    self.on_fallback(self.primary.name, self.secondary.name, reason)
                except Exception:
                    pass
            p_space = getattr(self.primary, "coordinate_space", "pixels")
            s_space = getattr(self.secondary, "coordinate_space", "pixels")
            if p_space != s_space:
                raise ProviderFallbackSwitch(
                    f"switched from {self.primary.name} to {self.secondary.name}: {reason}"
                ) from None
            async for chunk in self.secondary.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield chunk
            return

        yielded = True
        yield first
        try:
            async for chunk in ait:
                yield chunk
        finally:
            if not yielded:
                aclose = getattr(gen, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass
