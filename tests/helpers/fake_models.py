"""Scripted chat-model doubles for the headless M3 integration tests.

The orchestrator and the subagent graphs are driven by a **routing fake
model**: one ``BaseChatModel`` that inspects the system message of every
request and consumes the scripted ``AIMessage`` sequence of the matching
agent. This keeps interleaved orchestrator/subagent execution deterministic
without any network or API key (headless F3 acceptance).
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class ScriptedChatModel(BaseChatModel):
    """Consumes per-agent AIMessage scripts keyed by a system-prompt marker.

    Args:
        scripts: mapping ``marker → iterable of AIMessage``; the model scans
            the system message of each request for the markers and takes the
            next scripted answer of that agent. A marker matched by a longer
            key wins (so ``crawler`` does not shadow ``crawler_slow``).

    Raises:
        StopIteration: when an agent's script is exhausted (a hard test
            failure — the script must cover every call).
    """

    # ``Any`` on purpose: the scripts hold per-agent AIMessage iterables, and
    # a pydantic-resolvable annotation keeps ``ScriptedChatModel`` fully
    # defined without importing typing machinery at runtime (tests/**: ANN401
    # ignored).
    scripts: dict[str, Any]
    fallback_reply: str = "done"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._iters: dict[str, Any] = {}  # marker -> iterator of AIMessage
        self._system_prompts: list[str] = []  # every request's system text (context probes)
        self._requests: list[list[BaseMessage]] = []  # every request's full message list

    @property
    def system_prompts(self) -> list[str]:
        """The system message text of every request, in arrival order."""
        return list(self._system_prompts)

    @property
    def requests(self) -> list[list[BaseMessage]]:
        """The full message list of every request, in arrival order.

        A prompt probe: what the agent's model was actually shown on each
        call (injected nudges, queued notifications, tool results included).
        """
        return [list(messages) for messages in self._requests]

    def requests_for(self, marker: str) -> list[list[BaseMessage]]:
        """The requests whose system prompt matched ``marker`` (script order).

        Args:
            marker: a key of ``scripts``; a request matches when the marker
                is the longest key present in its system message (the same
                rule the script consumption follows).
        """
        return [
            list(messages) for messages in self._requests if self._marker_for(messages) == marker
        ]

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        """Ignore the tool schema: the scripts already carry the tool calls."""
        return self

    def _marker_for(self, messages: list[BaseMessage]) -> str | None:
        """The longest script marker present in the request's system message."""
        system_text = "\n".join(
            str(message.content) for message in messages if message.type == "system"
        )
        matches = [marker for marker in self.scripts if marker in system_text]
        return max(matches, key=len) if matches else None

    def _generate(self, messages: list[BaseMessage], stop: Any = None, **kwargs: Any) -> ChatResult:
        system_text = "\n".join(
            str(message.content) for message in messages if message.type == "system"
        )
        self._system_prompts.append(system_text)
        self._requests.append(list(messages))
        marker = self._marker_for(messages)
        if marker is None:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(self.fallback_reply))])
        iterators = self._iters
        if marker not in iterators:
            iterators[marker] = iter(list(self.scripts[marker]))
        try:
            answer = next(iterators[marker])
        except StopIteration as exc:
            # StopIteration inside a coroutine silently terminates async
            # tasks — turn script exhaustion into a loud, named failure.
            msg = f"script exhausted for marker {marker!r}"
            raise AssertionError(msg) from exc
        return ChatResult(generations=[ChatGeneration(message=answer)])

    async def _agenerate(
        self, messages: list[BaseMessage], stop: Any = None, **kwargs: Any
    ) -> ChatResult:
        return self._generate(messages, stop=stop, **kwargs)


def one_shot_model(reply: str = "done") -> ScriptedChatModel:
    """A model whose every (unmatched) call answers ``reply`` — compile smoke."""
    return ScriptedChatModel(scripts={}, fallback_reply=reply)


class SlowScriptedChatModel(ScriptedChatModel):
    """A scripted model whose calls for the marked agents take ``delay_s``.

    The thread-read acceptance criterion (arch §10.2) needs a delegation that
    is still running while the reader polls: the delay is applied **before**
    the scripted answer is produced, so the subagent's checkpoints (its tool
    call, the tool result) land while its final reply is still pending.
    """

    slow_markers: tuple[str, ...] = ()
    delay_s: float = 0.5

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._slow_calls_started = 0

    @property
    def slow_calls_started(self) -> int:
        """How many slow calls have begun their delay (and not yet answered).

        Counted the moment the call starts sleeping, i.e. after the agent's
        ``before_model`` hook ran for that call and before its answer lands:
        the deterministic boundary the nudge scenarios time the operator
        against (``>= n`` means the n-th model call is in flight).
        """
        return self._slow_calls_started

    async def _agenerate(
        self, messages: list[BaseMessage], stop: Any = None, **kwargs: Any
    ) -> ChatResult:
        marker = self._marker_for(messages)
        if marker in self.slow_markers:
            self._slow_calls_started += 1
            await asyncio.sleep(self.delay_s)
        return self._generate(messages, stop=stop, **kwargs)


def task_call(description: str, subagent_type: str, call_id: str) -> AIMessage:
    """An ``AIMessage`` issuing one L0 ``task()`` tool call."""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "task",
                "args": {"description": description, "subagent_type": subagent_type},
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


def tool_reply(name: str, call_id: str, content: str = "ok") -> AIMessage:
    """An ``AIMessage`` invoking one tool by name (single call)."""
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": {}, "id": call_id, "type": "tool_call"}],
    )


def final_reply(text: str) -> AIMessage:
    """A plain final answer (no tool calls)."""
    return AIMessage(content=text)
