"""Context-engineering harness: keep every model request inside the context window.

Three layers, cheapest first:

0. Tool-call guard (``ContextHarnessPlugin.before_tool_callback``): a tool
   call that repeats the previous one too often, or comes past the
   invocation's tool-call or wall-time limit, is not run; the model gets an
   observation saying why instead (never an exception). The PreToolUse hooks
   of ``DAK_HOOKS`` (``hooks.py``) run after the guard; PostToolUse hooks run
   in ``after_tool_callback`` before the budget, on calls whose tool ran.
1. Tool-output budget (``ContextHarnessPlugin.after_tool_callback``): an
   oversized tool result is replaced by a head/tail preview and the full text
   is offloaded to an artifact the agent can page through with
   ``read_tool_output`` (the "evict large tool results" pattern of Deep Agents).
2. ADK token-threshold compaction (``EventsCompactionConfig``): before each
   model call ADK summarizes older session events once the last observed prompt
   crossed ``token_threshold`` - this works *within* a single long invocation.
   The summary is produced by ``BudgetedEventSummarizer``, which sizes its own
   request to the window (ADK's summarizer renders every thought verbatim, so
   with a reasoning model its prompt can be 2-3x the prompt it is compacting)
   and never raises: a failed compaction is skipped or replaced by an excerpt,
   so it can no longer wedge a session.
3. Request guard (``ContextHarnessPlugin.before_model_callback``): keeps a
   user turn in the request after compaction (chat templates require one),
   clears old tool results without a summary (``prune_old_tool_results``: the
   results before the last few user turns, beyond a token budget, become a
   pointer to an artifact ``read_tool_output`` can read) and, as a last resort, elides the oldest tool payloads when the assembled request
   would still overflow (e.g. the summarizer failed).
4. Overflow recovery (``ContextHarnessPlugin.on_model_error_callback``): when
   the model still rejects a request for size (the estimate was off, or the
   system instruction alone is huge), the request is retried a bounded number
   of times on a halved budget; if it never fits, the turn ends with an
   explanation (``CONTEXT_OVERFLOW_FAILURE_TEXT``) instead of an exception, so
   the session takes the next user turn as usual.

All limits derive from the model's context window (``MODEL_CONTEXT_WINDOW`` or
LiteLLM's model map), so a llama.cpp server launched with 8K gets tight budgets
while a 1M-token Gemini model is left mostly alone.

Whether to enable ADK's ContextCacheConfig is decided in
docs/design/prompt_cache_evaluation.md.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
import zlib
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Dict, MutableMapping, Optional, Tuple

import httpx
from google.adk.apps.app import EventsCompactionConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions, EventCompaction
from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.genai import types
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

from . import builtin_tools, hooks, permission, profiles
from .config import get_litellm_model_name
from .mode_manager import ModeManager

logger = logging.getLogger(__name__)

READ_TOOL_OUTPUT_NAME = "read_tool_output"

# How many times the session's history has been compacted, and whether that is
# more than `compaction_warning_count` (a new session would answer better).
STATE_COMPACTION_COUNT = "dak_compaction_count"
STATE_RECOMMEND_NEW_SESSION = "dak_recommend_new_session"
STATE_LAST_REQUEST_SHAPE = "dak_harness_last_request_shape"  # digests of the last request sent
# Anthropic message threads (beta): {"invocation_id", "model", "message_id", "sent_count"} of the
# thread the current invocation's tool loop runs on. Never used across turns (it expires).
STATE_THREAD = "dak_harness_thread"
THREAD_BETA_HEADER = "message-threads-2026-08-12"

# Fraction of the context window a single tool result may occupy. Several
# results usually accumulate before compaction can run, so keep it small.
_TOOL_OUTPUT_WINDOW_FRACTION = 0.15
_MIN_TOOL_OUTPUT_CHARS = 2_000
_MAX_TOOL_OUTPUT_CHARS = 40_000
# Fraction of the window the session's plan may occupy in the instruction
# (it is sent with every request).
_PLAN_WINDOW_FRACTION = 0.05
_MIN_PLAN_CHARS = 1_000
_MAX_PLAN_CHARS = 8_000
# Fraction of the window the newest tool results before the protected user
# turns may keep occupying before older ones are pruned.
_PRUNE_PROTECT_WINDOW_FRACTION = 0.2

_PRUNED_TEMPLATE = "[cleared; read_tool_output('{artifact}') で再取得可]"

_ELIDED_TEMPLATE = (
    "[elided {chars} chars to fit the context window; call the tool again "
    "(or read_tool_output) if you still need this data]"
)

COMPACTION_PROMPT_TEMPLATE = (
    "You are compacting the working memory of an AI agent that is in the middle "
    "of a task. The raw history below will be replaced by your summary, so keep "
    "everything the agent needs to continue without redoing work.\n"
    "Write the summary with these sections:\n"
    "1. User request: restate the user's original request verbatim, plus any "
    "later corrections.\n"
    "2. Progress: what has been done, which files/tools/sources were already "
    "examined, and the key facts or findings obtained (keep exact paths, names, "
    "numbers and identifiers).\n"
    "3. Decisions: choices made and why.\n"
    "4. Remaining work: open questions and the next concrete steps.\n"
    "Be concise; drop raw tool output once its findings are captured. Keep the "
    "whole summary to a few hundred words. Output only the summary itself, with "
    "no preamble.\n\n"
    "{conversation_history}"
)

# One rendered history entry (a thought, a tool call or a tool response) in the
# compaction prompt. Dense entries (user turns, model answers, the previous
# summary) get several times this.
_ENTRY_WINDOW_FRACTION = 0.05
_MIN_ENTRY_CHARS = 400
_MAX_ENTRY_CHARS = 2_000
_SHRUNK_ENTRY_CHARS = 200
_DENSE_ENTRY_MULTIPLIER = 4
_COMPACTION_ATTEMPTS = 3
_DENSE_KINDS = frozenset({"user", "text"})

# The turn's answer when a request still overflows after every retry. The
# leading marker lets clients tell it from an ordinary answer.
CONTEXT_OVERFLOW_FAILURE_TEXT = (
    "[CONTEXT_OVERFLOW]\nThis request could not be processed even after compaction and "
    "budget tightening. Start a new session, or narrow the request.\n"
)


def estimate_tokens(text: str) -> int:
    """Conservative token estimate.

    ~4 ASCII chars per token for code/English, but CJK text is closer to one
    token per character; a plain ``len // 4`` underestimates Japanese prompts
    by 3-4x, which is exactly how an 8K local model overflows.
    """
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return ascii_chars // 4 + (len(text) - ascii_chars)


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
        if not low < value <= high:
            raise ValueError
        return value
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %s.", name, raw, default)
        return default


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < minimum:
            raise ValueError
        return value
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %s.", name, raw, default)
        return default


@dataclass(frozen=True)
class HarnessSettings:
    """Context budgets, all derived from the model's context window."""

    context_window: int
    compaction_threshold_ratio: float = 0.6
    compaction_retain_events: int = 4
    compaction_interval: int = 20
    request_budget_ratio: float = 0.85
    tool_output_max_chars: Optional[int] = None
    compaction_input_ratio: float = 0.5
    model_error_retry_attempts: int = 2
    max_repeated_tool_calls: int = 3
    max_invocation_tool_calls: int = 40
    max_wall_seconds: float = 300.0
    prune_protect_tokens: Optional[int] = None
    prune_protect_user_turns: int = 2
    prune_minimum_tokens: int = 512
    tail_reserve_ratio: float = 0.2
    compaction_warning_count: int = 3
    output_reserve_tokens: int = 4096
    # Resolved from the harness profile only; nothing applies them to the
    # agent's tools yet.
    tool_allowlist: Optional[Tuple[str, ...]] = None
    max_tools: Optional[int] = None
    # Only resolved from the profile. Replaces the startup base instruction.
    instruction: Optional[str] = None
    # Run an Anthropic model's tool loop on a message thread (beta, outside ZDR). Env only.
    message_threads: bool = False

    @classmethod
    def from_env(cls, model_name: str) -> "HarnessSettings":
        """Each value: its environment variable if set, else the harness
        profile's (``profiles.py``), else the field default."""
        profile = profiles.resolve_profile(
            model_name,
            os.getenv("DAK_HARNESS_PROFILE"),
            profiles.load_profile_files([os.path.join(os.path.dirname(__file__), "..", "profiles")]),
        )
        p = profile.get
        allowlist = p("tool_allowlist")
        return cls(
            context_window=ModeManager.resolve_context_window(model_name),
            compaction_threshold_ratio=_env_float("DAK_COMPACTION_THRESHOLD_RATIO", p("compaction_threshold_ratio", 0.6), 0.0, 1.0),
            compaction_retain_events=_env_int("DAK_COMPACTION_RETAIN_EVENTS", p("compaction_retain_events", 4), 0),
            compaction_interval=_env_int("DAK_COMPACTION_INTERVAL", p("compaction_interval", 20), 1),
            request_budget_ratio=_env_float("DAK_REQUEST_BUDGET_RATIO", p("request_budget_ratio", 0.85), 0.0, 1.0),
            tool_output_max_chars=_env_int("DAK_TOOL_OUTPUT_MAX_CHARS", p("tool_output_max_chars") or 0, 0) or None,
            compaction_input_ratio=_env_float("DAK_COMPACTION_INPUT_RATIO", p("compaction_input_ratio", 0.5), 0.0, 1.0),
            model_error_retry_attempts=_env_int("DAK_MODEL_ERROR_RETRY_ATTEMPTS", p("model_error_retry_attempts", 2), 0),
            max_repeated_tool_calls=_env_int("DAK_MAX_REPEATED_TOOL_CALLS", p("max_repeated_tool_calls", 3), 1),
            max_invocation_tool_calls=_env_int("DAK_MAX_TOOL_CALLS", p("max_invocation_tool_calls", 40), 1),
            max_wall_seconds=_env_float("DAK_MAX_WALL_SECONDS", p("max_wall_seconds", 300.0), 0.0, float("inf")),
            prune_protect_tokens=_env_int("DAK_PRUNE_PROTECT_TOKENS", p("prune_protect_tokens") or 0, 0) or None,
            prune_protect_user_turns=_env_int("DAK_PRUNE_PROTECT_USER_TURNS", p("prune_protect_user_turns", 2), 0),
            prune_minimum_tokens=_env_int("DAK_PRUNE_MINIMUM_TOKENS", p("prune_minimum_tokens", 512), 0),
            tail_reserve_ratio=_env_float("DAK_TAIL_RESERVE_RATIO", p("tail_reserve_ratio", 0.2), 0.0, 1.0),
            compaction_warning_count=_env_int("DAK_COMPACTION_WARNING_COUNT", p("compaction_warning_count", 3), 1),
            output_reserve_tokens=_env_int("DAK_OUTPUT_RESERVE_TOKENS", p("output_reserve_tokens", 4096), 0),
            tool_allowlist=tuple(allowlist) if allowlist is not None else None,
            max_tools=p("max_tools"),
            instruction=p("instruction"),
            message_threads=message_threads_enabled(),
        )

    @property
    def compaction_token_threshold(self) -> int:
        return max(1, int(self.context_window * self.compaction_threshold_ratio))

    @property
    def compaction_input_tokens(self) -> int:
        """Budget for the history rendered into one compaction request; the rest
        of the window is left for the summary itself."""
        return max(256, int(self.context_window * self.compaction_input_ratio))

    @property
    def compaction_entry_chars(self) -> int:
        budget = int(self.context_window * _ENTRY_WINDOW_FRACTION)
        return max(_MIN_ENTRY_CHARS, min(_MAX_ENTRY_CHARS, budget))

    @property
    def request_token_budget(self) -> int:
        return max(1, int(self.context_window * self.request_budget_ratio))

    @property
    def usable_context_tokens(self) -> int:
        """The window minus the room kept for the model's answer."""
        return max(1, self.context_window - self.output_reserve_tokens)

    @property
    def tool_output_chars(self) -> int:
        if self.tool_output_max_chars:
            return self.tool_output_max_chars
        # Budget in tokens -> chars, pessimistically at ~1 char/token so that
        # CJK output also fits.
        budget = int(self.context_window * _TOOL_OUTPUT_WINDOW_FRACTION)
        return max(_MIN_TOOL_OUTPUT_CHARS, min(_MAX_TOOL_OUTPUT_CHARS, budget))

    @property
    def prune_protect_token_budget(self) -> int:
        if self.prune_protect_tokens:
            return self.prune_protect_tokens
        return max(1, int(self.context_window * _PRUNE_PROTECT_WINDOW_FRACTION))

    @property
    def tail_reserve_tokens(self) -> int:
        """The newest part of a request the budget guard leaves verbatim."""
        return max(256, int(self.context_window * self.tail_reserve_ratio))

    @property
    def plan_chars(self) -> int:
        """Budget for the plan injected into the instruction (`# Current Plan`),
        in chars at the same pessimistic ~1 char/token as tool output."""
        budget = int(self.context_window * _PLAN_WINDOW_FRACTION)
        return max(_MIN_PLAN_CHARS, min(_MAX_PLAN_CHARS, budget))


def message_threads_enabled() -> bool:
    """The setting, and the context harness that runs the thread (its callbacks) is on."""
    return os.getenv("DAK_ANTHROPIC_MESSAGE_THREADS", "false").lower() == "true" and harness_enabled()


def harness_enabled() -> bool:
    return os.getenv("DAK_CONTEXT_HARNESS", "true").lower() != "false"


def is_context_overflow_error(exc: BaseException) -> bool:
    """True if a model error means "the request does not fit the window"."""
    if "ContextWindowExceeded" in type(exc).__name__:
        return True
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "exceeds the available context size",  # llama.cpp
            "context_length_exceeded",  # OpenAI
            "maximum context length",
            "context window exceeded",
            "prompt is too long",  # Anthropic
            "input token count exceeds",  # Gemini
        )
    )


@dataclass
class _HistoryEntry:
    kind: str  # user | text | thought | call | response
    text: str
    event_index: int = 0


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"


class BudgetedEventSummarizer(LlmEventSummarizer):
    """``LlmEventSummarizer`` that fits its own request to the window and never raises.

    Why this exists: ADK's summarizer renders every thought of every event
    verbatim and calls the model outside the agent's callback chain, so the
    request guard never sees it. With a reasoning model (Qwen3 thinking) the
    compaction prompt grew to 50K tokens on a 32K window while the prompt it was
    meant to shrink was 20K. The resulting ``ContextWindowExceededError`` was
    re-raised on every following turn (the trigger condition never changes),
    which wedged the session permanently.

    Behaviour:

    * Each history entry is capped; bulky kinds (thoughts, tool calls, tool
      responses) get ``compaction_entry_chars``, dense kinds (user turns, model
      answers, the previous rolling summary) several times that.
    * The rendered history is fitted to ``compaction_input_tokens`` by shrinking
      bulky entries first, then dense ones, then dropping the oldest bulky
      entries, then the oldest dense ones. The first dense entry (original
      request or rolling summary) is never dropped.
    * If the model still rejects the request for size, the budget is halved and
      retried; after ``_COMPACTION_ATTEMPTS`` the fitted excerpt itself becomes
      the summary so the session keeps moving.
    * Any other model failure is logged and compaction is skipped for this call
      (returns ``None``): the request guard keeps the next model call inside the
      window, and the failure surfaces there if it is persistent.

    Prompt cache: the summary request is a one-off prompt whose content changes
    every time and shares no prefix with later requests, so it asks for no cache
    write (``cache_config`` stays ``None`` even when the app enables one, so no
    cache marks are sent; pinned by ``tests/test_context_cache_interaction.py``).
    Caching a provider does on its own, without marks, is not suppressed here;
    per-provider controls belong to the prompt-cache evaluation (docs/design/prompt_cache_evaluation.md).
    """

    def __init__(self, llm: Any, settings: HarnessSettings, prompt_template: Optional[str] = None):
        super().__init__(llm=llm, prompt_template=prompt_template or COMPACTION_PROMPT_TEMPLATE)
        self.settings = settings

    # -- rendering -----------------------------------------------------------

    def _history_entries(self, events: list[Event]) -> list[_HistoryEntry]:
        entries: list[_HistoryEntry] = []
        for index, event in enumerate(events):
            if not (event.content and event.content.parts):
                continue
            is_compaction = bool(event.actions and event.actions.compaction)
            for part in event.content.parts:
                if part.thought and part.text:
                    if not is_compaction:
                        self._append_text(entries, index, "thought", f"{event.author} (thought): ", part.text)
                elif part.text:
                    kind = "user" if event.author == "user" else "text"
                    self._append_text(entries, index, kind, f"{event.author}: ", part.text)
                if part.function_call:
                    call = part.function_call
                    entries.append(_HistoryEntry(
                        "call", f"{event.author} called tool: {call.name}({call.args})", index))
                if part.function_response:
                    response = part.function_response
                    entries.append(_HistoryEntry(
                        "response", f"Tool response from {response.name}: {response.response}", index))
        return entries

    @staticmethod
    def _append_text(entries: list[_HistoryEntry], index: int, kind: str, prefix: str, text: str) -> None:
        """Add a text part, merging it into the previous entry when that came from
        the same event and kind. Streaming stores a model's reasoning as hundreds
        of tiny thought parts per event; rendering each on its own prefixed line
        (as ADK does) turned 23K chars of thought into 176K chars of prompt in
        the wedged session. Separate events stay separate entries.
        """
        last = entries[-1] if entries else None
        if last is not None and last.event_index == index and last.kind == kind:
            last.text += text
        else:
            entries.append(_HistoryEntry(kind, prefix + text, index))

    def _fit_history(self, entries: list[_HistoryEntry], budget_tokens: int) -> list[str]:
        """Render `entries` under `budget_tokens` (estimated), losing bulk before facts."""
        entry_cap = self.settings.compaction_entry_chars
        dense_cap = entry_cap * _DENSE_ENTRY_MULTIPLIER
        kept = list(entries)

        def render() -> list[str]:
            return [_cap(e.text, dense_cap if e.kind in _DENSE_KINDS else entry_cap) for e in kept]

        def size(rendered: list[str]) -> int:
            return sum(estimate_tokens(r) + 1 for r in rendered)

        rendered = render()
        while size(rendered) > budget_tokens:
            if entry_cap > _SHRUNK_ENTRY_CHARS:
                entry_cap = max(_SHRUNK_ENTRY_CHARS, entry_cap // 2)
            elif dense_cap > entry_cap:
                dense_cap = max(entry_cap, dense_cap // 2)
            else:
                # Drop the oldest bulky entry; if none is left, the oldest dense
                # entry after the first one (the request / rolling summary).
                bulky = [i for i, e in enumerate(kept) if e.kind not in _DENSE_KINDS]
                if bulky and len(kept) > 1:
                    del kept[bulky[0]]
                elif len(kept) > 2:
                    del kept[1]
                else:
                    break  # a single entry, or the first dense entry + the newest one
            rendered = render()
        dropped = len(entries) - len(kept)
        if dropped:
            logger.warning(
                "Context harness: compaction dropped %d oldest history entries to fit %d tokens", dropped, budget_tokens)
        return rendered

    # -- model call ----------------------------------------------------------

    async def _summarize(self, history: str):
        prompt = self._prompt_template.format(conversation_history=history)
        llm_request = LlmRequest(
            model=self._llm.model,
            contents=[types.Content(role="user", parts=[types.Part(text=prompt)])],
        )
        async for llm_response in self._llm.generate_content_async(llm_request, stream=False):
            if llm_response.content:
                return llm_response.content, llm_response.usage_metadata
        return None, None

    @staticmethod
    def _compaction_event(events: list[Event], content: types.Content, usage_metadata: Any) -> Event:
        # Keep only the summary text: a reasoning model also returns its thoughts,
        # and ADK seeds the next compaction with this content as a plain model
        # event, so stored thoughts would leak into every later summary.
        content = types.Content(role="model", parts=[p for p in content.parts or [] if not p.thought])
        return Event(
            author="user",
            actions=EventActions(compaction=EventCompaction(
                start_timestamp=events[0].timestamp,
                end_timestamp=events[-1].timestamp,
                compacted_content=content,
            )),
            invocation_id=Event.new_id(),
            usage_metadata=usage_metadata,
        )

    async def maybe_summarize_events(self, *, events: list[Event]) -> Optional[Event]:
        if not events:
            return None
        entries = self._history_entries(events)
        if not entries:
            return None

        budget = self.settings.compaction_input_tokens - estimate_tokens(self._prompt_template)
        rendered: list[str] = []
        previous: Optional[list[str]] = None
        for attempt in range(1, _COMPACTION_ATTEMPTS + 1):
            rendered = self._fit_history(entries, max(64, budget))
            if rendered == previous:
                break  # nothing left to shrink; re-sending the same request would fail the same way
            previous = rendered
            try:
                content, usage = await self._summarize("\n".join(rendered))
            except Exception as e:
                if not is_context_overflow_error(e):
                    logger.warning(
                        "Context harness: compaction skipped, summarizer failed (%s: %s)", type(e).__name__, e)
                    return None
                logger.warning(
                    "Context harness: compaction request rejected for size (attempt %d/%d, budget %d tokens): %s",
                    attempt, _COMPACTION_ATTEMPTS, budget, e)
                budget //= 2
                continue
            if content is None:
                return None
            if not any(p.text and not p.thought for p in content.parts or []):
                # A reasoning model that ran out of output tokens while thinking
                # returns thoughts only; storing that would hide the whole range
                # behind an empty summary.
                logger.warning("Context harness: summarizer returned no summary text (thoughts only)")
                break
            logger.info("Context harness: compacted %d events (%d history entries)", len(events), len(rendered))
            return self._compaction_event(events, content, usage)

        # The model could not produce a summary: keep the task alive with the
        # excerpt itself rather than failing every turn from here on.
        logger.error(
            "Context harness: summarizer failed after %d attempt(s); compacting %d events into a verbatim excerpt",
            attempt, len(events))
        excerpt = (
            "[Automatic excerpt: the summarizer could not process the earlier history, "
            "so these are its capped raw entries. Continue the task from them.]\n" + "\n".join(rendered)
        )
        return self._compaction_event(
            events, types.Content(role="model", parts=[types.Part(text=excerpt)]), None)


def build_reset_compaction(events: list[Event], handoff_text: str, original_request_text: str) -> EventCompaction:
    """A compaction covering all of `events` that keeps only the original
    request and the handoff: append it in an event's `actions.compaction` and
    later requests resume from those two instead of the raw history."""
    return EventCompaction(
        start_timestamp=events[0].timestamp if events else 0.0,
        end_timestamp=events[-1].timestamp if events else 0.0,
        compacted_content=types.Content(role="model", parts=[types.Part(
            text=f"User request: {original_request_text}\n\n{handoff_text}")]),
    )


def make_compaction_config(settings: HarnessSettings, llm: Any = None) -> EventsCompactionConfig:
    """ADK events compaction: token-threshold (in-invocation) + sliding window.

    ``llm`` is the summarizer model; without it ADK falls back to the root
    agent's model with its generic (unbudgeted) summarizer.
    """
    summarizer = BudgetedEventSummarizer(llm=llm, settings=settings) if llm is not None else None
    return EventsCompactionConfig(
        summarizer=summarizer,
        token_threshold=settings.compaction_token_threshold,
        event_retention_size=settings.compaction_retain_events,
        compaction_interval=settings.compaction_interval,
        overlap_size=1,
    )


# --- Tool-output budget ---


def _result_text(result: Any) -> Optional[str]:
    """Flatten a tool result to the text the model would see.

    Returns None for results we must not rewrite (e.g. MCP media content).
    """
    if result is None:
        return None
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            if not all(isinstance(item, dict) and item.get("type") == "text" for item in content):
                return None
            return "\n".join(item.get("text", "") for item in content)
        if set(result) == {"result"} and isinstance(result["result"], str):
            return result["result"]
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)


def _drop_duplicate_structured_content(result: Any, text: str) -> Optional[dict]:
    """FastMCP mirrors a str return value into ``structuredContent.result``, so
    the model would read every MCP result twice. Drop the mirror (None if the
    result is not such a duplicate)."""
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    if not isinstance(structured, dict) or list(structured.values()) != [text]:
        return None
    return {k: v for k, v in result.items() if k != "structuredContent"}


def _preview(text: str, max_chars: int, artifact: Optional[str]) -> str:
    """Head and tail of an oversized tool output under a header that says how
    much there was, what was kept, and where the full output went."""
    head = int(max_chars * 0.7)
    tail = max_chars - head
    omitted_chars = len(text) - head - tail
    total_lines = text.count("\n") + (0 if not text or text.endswith("\n") else 1)
    # Only lines with no character shown: the line the head cuts through ends
    # in the middle but is partly kept, and so is the line the tail starts in.
    middle = text[head:len(text) - tail]
    cut_line = 1 if head and text[head - 1] != "\n" and "\n" in middle else 0
    omitted_lines = middle.count("\n") - cut_line
    header = (f"[truncated: original {len(text)} chars / {total_lines} lines; "
              f"kept head {head} chars + tail {tail} chars"
              + (f"; artifact={artifact}" if artifact else "") + "]\n")
    return (f"{header}{text[:head]}\n\n... [{omitted_chars} chars / {omitted_lines} lines omitted] ...\n\n"
            f"{text[-tail:]}")


def _artifact_name(tool_name: str, call_id: Optional[str]) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{tool_name}_{call_id or 'call'}")
    return f"tool_output_{safe}.txt"


def _pruned_artifact_name(tool_name: str, call_id: str) -> str:
    """Artifact for a pruned result. Keyed by a hash of (tool, call id): pruning
    re-runs on every request and reuses an existing artifact by name, so two
    results must never map to the same one (`_artifact_name` maps `a/b` and
    `a?b`, or tool `t_a` + id `b` and tool `t` + id `a_b`, together)."""
    digest = hashlib.sha256(json.dumps([tool_name, call_id]).encode()).hexdigest()[:32]
    return f"tool_output_{re.sub(r'[^A-Za-z0-9_.-]', '_', tool_name)}_{digest}.txt"


def make_read_tool_output_tool(max_chars: int) -> FunctionTool:
    """Paging tool for results offloaded by the tool-output budget."""

    async def read_tool_output(
        artifact_name: str,
        offset: int = 0,
        limit: int = 0,
        pattern: str = "",
        tool_context=None,
    ) -> dict:
        """
        Read part of a tool result that was too large to return in full.

        Args:
            artifact_name: The `full_output_artifact` value from a truncated tool result.
            offset: Character offset to start reading from.
            limit: Maximum characters to return (0 = the largest allowed page).
            pattern: Optional regular expression; if set, return only matching lines
                     (with line numbers) instead of a character range.
        """
        part = await tool_context.load_artifact(artifact_name)
        if part is None:
            return {"error": f"Artifact '{artifact_name}' not found."}
        text = part.text
        if text is None and part.inline_data and part.inline_data.data:
            text = part.inline_data.data.decode("utf-8", errors="replace")
        text = text or ""

        page = max_chars if limit <= 0 else min(limit, max_chars)
        if pattern:
            try:
                regex = re.compile(pattern)
            except re.error as e:
                return {"error": f"Invalid pattern: {e}"}
            matches = [f"{i}: {line}" for i, line in enumerate(text.splitlines(), 1) if regex.search(line)]
            joined = "\n".join(matches)
            return {
                "matches": joined[:page],
                "match_count": len(matches),
                "truncated": len(joined) > page,
            }

        offset = max(0, offset)
        chunk = text[offset : offset + page]
        next_offset = offset + len(chunk)
        return {
            "content": chunk,
            "offset": offset,
            "next_offset": next_offset,
            "total_chars": len(text),
            "done": next_offset >= len(text),
        }

    return FunctionTool(read_tool_output, require_confirmation=False)


def call_settings(settings: HarnessSettings, default_model_name: str, cache: Dict[str, HarnessSettings],
                  context) -> HarnessSettings:
    """Settings for the model this call runs on (`dak:model`, else the
    startup model). Only the context window differs per model; the ADK
    compaction trigger stays at the startup model's (it is fixed when the App
    is built). `cache` maps a model name to its settings."""
    from . import call_config  # one-way: call_config never imports harness

    requested = call_config.resolve_dak_settings(context).get(call_config.STATE_CALL_MODEL)
    model_name = get_litellm_model_name(requested) if isinstance(requested, str) else default_model_name
    found = cache.get(model_name)
    if found is None:
        # Not `from_env`: MODEL_CONTEXT_WINDOW states the startup model's
        # window (e.g. a llama-server alias) and must not cap other models.
        # A model litellm does not know (another local alias) has no known
        # window; keep the startup one rather than assume 128K and overflow
        # a small server.
        window = ModeManager.known_context_window(model_name) or settings.context_window
        found = replace(settings, context_window=window)
        cache[model_name] = found
    return found


def _history_tokens(events: list) -> int:
    """Estimated tokens of the history the next request is built from. Like
    ADK's history assembly, raw events inside a compacted range count as their
    summary, and a compaction inside a larger one (or an older one over the
    same range) is dropped."""
    compactions = []
    for i, event in enumerate(events):
        c = getattr(getattr(event, "actions", None), "compaction", None)
        if c is not None and None not in (c.start_timestamp, c.end_timestamp, c.compacted_content):
            compactions.append((i, c))
    kept = [(i, c) for i, c in compactions if not any(
        j != i and o.start_timestamp <= c.start_timestamp and o.end_timestamp >= c.end_timestamp
        and (o.start_timestamp < c.start_timestamp or o.end_timestamp > c.end_timestamp or j > i)
        for j, o in compactions)]
    total = sum(_content_tokens(c.compacted_content) for _, c in kept)
    for event in events:
        if getattr(getattr(event, "actions", None), "compaction", None) is not None or event.content is None:
            continue
        if any(c.start_timestamp <= event.timestamp <= c.end_timestamp for _, c in kept):
            continue
        total += _content_tokens(event.content)
    return total


def make_get_context_remaining_tool(settings: HarnessSettings, default_model_name: str) -> FunctionTool:
    """Lets the model see its own context usage and decide when to hand off.
    The window and the limits are those of the model this call runs on, as in
    ContextHarnessPlugin; the auto-compaction threshold stays the startup
    model's (ADK's compaction trigger is fixed when the App is built)."""
    cache: Dict[str, HarnessSettings] = {default_model_name: settings}

    def get_context_remaining(tool_context=None) -> dict:
        """
        Report how much of the context window this session uses and how much is left.

        `auto_compact_threshold` is where older history starts being summarized
        automatically; `hard_limit` is where old tool results are trimmed from a
        request. `remaining_tokens` already leaves room for your answer. When it
        is low or `recommend_new_session` is true, record a handoff
        (write_handoff) at the next milestone, then call new_context.
        """
        current = call_settings(settings, default_model_name, cache, tool_context)
        session = getattr(tool_context, "session", None)
        estimated = _history_tokens(list(getattr(session, "events", None) or []))
        state = tool_context.state
        return {
            "estimated_tokens": estimated,
            "context_window": current.context_window,
            "usable_context_tokens": current.usable_context_tokens,
            "remaining_tokens": max(0, current.usable_context_tokens - estimated),
            "auto_compact_threshold": settings.compaction_token_threshold,
            "hard_limit": current.request_token_budget,
            "compaction_count": state.get(STATE_COMPACTION_COUNT, 0),
            "recommend_new_session": bool(state.get(STATE_RECOMMEND_NEW_SESSION, False)),
        }

    return FunctionTool(get_context_remaining, require_confirmation=False)


def make_new_context_tool() -> FunctionTool:
    """Lets the model reset its context at a milestone: the history so far is
    replaced by the original request and the handoff, through the same ADK
    compaction event as automatic compaction (see build_reset_compaction)."""

    def new_context(tool_context=None) -> str:
        """
        Start over from a fresh context: everything in this conversation so far
        is replaced by the original request and your handoff. Call write_handoff
        first so the handoff says what is done and what to do next.
        """
        handoff = tool_context.state.get(builtin_tools.STATE_HANDOFF)
        if not handoff:
            return "No handoff recorded. Call write_handoff first, then new_context."
        session = getattr(tool_context, "session", None)
        tool_context.actions.compaction = build_reset_compaction(
            list(getattr(session, "events", None) or []),
            builtin_tools.format_handoff(handoff),
            tool_context.state.get(builtin_tools.STATE_ORIGINAL_REQUEST, ""),
        )
        return "Context reset. Continuing from handoff and the original request."

    return FunctionTool(new_context, require_confirmation=False)


# --- Request budget guard ---


def _part_tokens(part: types.Part) -> int:
    total = 0
    if part.text:
        # Thoughts count too: LiteLLM sends stored reasoning back as
        # `reasoning_content` and e.g. the Qwen3 chat template renders it as
        # <think> blocks for every assistant turn (verified with /apply-template).
        total += estimate_tokens(part.text)
    if part.function_call:
        total += estimate_tokens(json.dumps(part.function_call.args or {}, ensure_ascii=False, default=str))
    if part.function_response:
        total += estimate_tokens(json.dumps(part.function_response.response or {}, ensure_ascii=False, default=str))
    return total


def _content_tokens(content: types.Content) -> int:
    return sum(_part_tokens(p) for p in content.parts or [])


def _fixed_request_tokens(llm_request) -> int:
    """System instruction + tool declarations: present in every request, not trimmable."""
    config = llm_request.config
    if config is None:
        return 0
    total = 0
    si = config.system_instruction
    if isinstance(si, str):
        total += estimate_tokens(si)
    elif si is not None:
        try:
            total += estimate_tokens(si.model_dump_json(exclude_none=True))
        except Exception:
            total += estimate_tokens(str(si))
    for tool in config.tools or []:
        try:
            declarations = tool.function_declarations
        except AttributeError:
            declarations = None
        if declarations:
            total += sum(_declaration_request_tokens(d) for d in declarations)
            continue
        try:
            total += estimate_tokens(tool.model_dump_json(exclude_none=True))
        except Exception:
            total += estimate_tokens(str(tool))
    return total


def _schema_json(schema):
    """A genai `Schema` (or JSON-schema dict) as the camelCase JSON the provider sees."""
    if isinstance(schema, types.Schema):
        return schema.model_dump(mode="json", by_alias=True, exclude_none=True)
    return schema


def _declaration_request_tokens(declaration) -> int:
    """Tokens of one tool declaration in the OpenAI `tools` form LiteLLM sends.

    The genai JSON (`model_dump_json`) is shaped differently (extra keys,
    snake_case), so counting it drifts from what the provider is charged for.
    The OpenAI form has no field for the result schema, so LiteLLM renders it
    into the description (up to 1024 characters); that text is counted too.
    Falls back to the genai JSON when the OpenAI shape cannot be built.
    """
    try:
        if declaration.parameters_json_schema is not None:
            parameters = declaration.parameters_json_schema
        elif declaration.parameters is not None:
            parameters = _schema_json(declaration.parameters)
        else:
            parameters = {"type": "object", "properties": {}}
        description = declaration.description or ""
        response = _schema_json(declaration.response_json_schema or declaration.response)
        if response and set(response) - {"type"}:
            rendered = f"{description}\nReturns a value conforming to this schema: " + json.dumps(
                response, sort_keys=True, separators=(",", ":"), default=str)
            if len(rendered) <= 1024:
                description = rendered
        function = {"name": declaration.name, "description": description, "parameters": parameters}
        return estimate_tokens(json.dumps({"type": "function", "function": function},
                                          ensure_ascii=False, default=str))
    except Exception:
        try:
            return estimate_tokens(declaration.model_dump_json(exclude_none=True))
        except Exception:
            return estimate_tokens(str(declaration))


_DROP_PART = types.Part()  # marker: remove the part entirely


def _elide_part(part: types.Part, kind: str) -> Optional[types.Part]:
    """Return a slimmed copy of `part` for `kind`, or None if nothing to remove."""
    if kind == "thought":
        # Old reasoning is the least useful payload in a request and, without a
        # signature, no provider needs it back (Anthropic/Gemini signed thoughts
        # are opaque state and must stay).
        if part.thought and part.text and not part.thought_signature:
            return _DROP_PART
        return None
    if kind == "function_response" and part.function_response:
        response = part.function_response.response or {}
        size = len(json.dumps(response, ensure_ascii=False, default=str))
        if size <= 200:
            return None
        return types.Part(
            function_response=types.FunctionResponse(
                id=part.function_response.id,
                name=part.function_response.name,
                response={"result": _ELIDED_TEMPLATE.format(chars=size)},
            )
        )
    if kind == "text" and part.text and not part.thought and len(part.text) > 1_000:
        return types.Part(text=part.text[:500] + "\n" + _ELIDED_TEMPLATE.format(chars=len(part.text) - 500))
    return None


def _tail_keep_count(contents: list, budget_tokens: int, limit_tokens: int) -> int:
    """How many of the newest contents the budget guard leaves verbatim: those
    within `budget_tokens`, widened back to the start of the user turn the cut
    falls in, so a turn is not cut in the middle. The widening stops at
    `limit_tokens` (what the request holds besides its fixed part): a turn
    bigger than that (a long tool loop) is cut where the budget ends, so the
    guard can still shrink its older part. At least 1 unless empty."""
    total = len(contents)
    if not total:
        return 0
    start, used = total, 0
    while start > 0:
        tokens = _content_tokens(contents[start - 1])
        if start < total and used + tokens > budget_tokens:
            break
        used += tokens
        start -= 1
    boundary = start
    while boundary > 0 and not _is_user_turn(contents[boundary]):
        boundary -= 1
        used += _content_tokens(contents[boundary])
        if used > limit_tokens:
            return total - start
    return total - boundary if _is_user_turn(contents[boundary]) else total - start


def _digest(value: Any) -> str:
    # Not sort_keys: the provider sees the key order, and a session stored in
    # PostgreSQL (jsonb) comes back reordered, which changes the request.
    return hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest()


def request_shape(llm_request) -> dict:
    """What a provider that keys on the request's earlier parts sees: digests
    of the system instruction and the tool declarations, the number of turns,
    and one digest of all of them (a list per turn would grow with the session
    state)."""
    config = getattr(llm_request, "config", None)
    tools = [t.model_dump(mode="json", exclude_none=True) for t in (getattr(config, "tools", None) or [])]
    contents = [c.model_dump(mode="json", exclude_none=True) for c in llm_request.contents or []]
    return {
        "system": _digest(str(getattr(config, "system_instruction", None))),
        "tools": _digest(tools),
        "turns": len(contents),
        "contents": _digest(contents),
    }


def prefix_changed(prev: Optional[dict], llm_request) -> bool:
    """True when `llm_request` is not the `prev` request plus newer turns: the
    system instruction or the tools differ, or one of the turns `prev` had was
    changed (compaction, elision, pruning). No `prev` (the first call of the
    session) is not a change."""
    if not isinstance(prev, dict):
        return False
    cur = request_shape(llm_request)
    if prev.get("system") != cur["system"] or prev.get("tools") != cur["tools"]:
        return True
    turns = prev.get("turns")
    if not isinstance(turns, int) or turns > cur["turns"]:
        return True
    earlier = [c.model_dump(mode="json", exclude_none=True) for c in (llm_request.contents or [])[:turns]]
    return _digest(earlier) != prev.get("contents")


def drop_signed_thoughts(llm_request) -> int:
    """Drop the thoughts that carry a signature from the request's turns
    (replaced, not mutated: the Content objects are the session's own).
    Returns how many parts were dropped."""
    contents = llm_request.contents or []
    dropped = 0
    for index, content in enumerate(contents):
        parts = content.parts or []
        kept = [p for p in parts if not (p.thought and p.thought_signature)]
        if len(kept) == len(parts):
            continue
        dropped += len(parts) - len(kept)
        contents[index] = types.Content(role=content.role, parts=kept or [types.Part(text="[thoughts elided]")])
    return dropped


def _is_anthropic_model(model: Any) -> bool:
    return isinstance(model, str) and (model.startswith("anthropic/") or "claude" in model.lower())


# The call's own box: before_model_callback sets it, the response hook writes the
# reply's id into it, after_model_callback reads it. LiteLlm is shared by every
# session, so the id is never kept on the client or the hook (see
# docs/design/anthropic-message-threads.md). The box is mutated, not re-set,
# so a copied context (create_task) still reaches the reader.
_THREAD_CALL: ContextVar[Optional[dict]] = ContextVar("dak_thread_call", default=None)


def _message_start_id(head: bytes) -> Tuple[bool, Optional[str]]:
    """(done, id) from the first event of a stream: ``message_start`` carries
    the reply's ``message.id``. Done once the first event with data is complete
    (comment-only blocks such as a keep-alive are skipped)."""
    text = head.replace(b"\r\n", b"\n").replace(b"\r", b"\n")  # SSE ends lines with CRLF, LF or CR
    while True:
        end = text.find(b"\n\n")
        if end < 0:
            return False, None
        data = b"".join(line[5:].strip() for line in text[:end].split(b"\n") if line.startswith(b"data:"))
        if data:
            break
        text = text[end + 2:]
    try:
        event = json.loads(data)
    except ValueError:
        return True, None
    message = event.get("message") if isinstance(event, dict) and event.get("type") == "message_start" else None
    message_id = message.get("id") if isinstance(message, dict) else None
    return True, message_id if isinstance(message_id, str) and message_id.startswith("msg_") else None



class _MessageIdSniffer(httpx.AsyncByteStream):
    """Passes a streamed (SSE) reply on as it comes and keeps the id of its
    first event (``message_start``), from at most the first 64 KiB. The bytes
    here are the transport's: a gzip body is inflated for the search only; any
    other encoding gives no id (the next request then creates)."""

    _HEAD_LIMIT = 64 * 1024

    def __init__(self, inner, box: dict, encoding: str = "") -> None:
        self._inner, self._box, self._head = inner, box, b""
        encoding = encoding.strip().lower()
        self._inflate = (zlib.decompressobj(zlib.MAX_WBITS | 16) if encoding == "gzip"
                         else None if encoding in ("", "identity") else False)
        self._done = self._inflate is False

    def _plain(self, chunk: bytes, room: int) -> bytes:
        if self._inflate is None:
            return chunk[:room]
        try:
            plain = self._inflate.decompress(chunk, room)  # never more than the head can still hold
        except zlib.error:
            self._done = True
            return b""
        if self._inflate.eof:
            self._done = True  # bytes after the gzip member are not searched (nor kept)
        return plain

    async def __aiter__(self):
        async for chunk in self._inner:
            if not self._done:
                self._head += self._plain(chunk, self._HEAD_LIMIT - len(self._head))
                stopped = self._done
                self._done, message_id = _message_start_id(self._head)
                self._done = self._done or stopped
                if message_id:
                    self._box["id"] = message_id
                if self._done or len(self._head) >= self._HEAD_LIMIT:
                    self._done, self._head, self._inflate = True, b"", None  # let go
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _capture_message_id(response) -> None:
    """httpx response hook: LiteLLM and ADK drop Anthropic's ``msg_...`` id."""
    box = _THREAD_CALL.get()
    if box is None or response.status_code != 200:
        return
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        # not read here: that would hold it back
        response.stream = _MessageIdSniffer(response.stream, box, response.headers.get("content-encoding", ""))
        return
    if "json" not in content_type:
        return
    try:
        await response.aread()
        message_id = response.json().get("id")
        box["id"] = message_id if isinstance(message_id, str) and message_id.startswith("msg_") else None
    except Exception:
        logger.debug("Context harness: no message id in the response", exc_info=True)


class ThreadingLiteLLMClient(LiteLLMClient):
    """LiteLLM client for a thread-enabled Anthropic model. ADK has no way to
    pass a per-request ``thread=`` to completion (``extra_body`` does not reach
    Anthropic's request body), so the callback puts it in ``extra_body`` and it
    is moved to the top-level argument here; the reply's id is read from the
    HTTP response."""

    def __init__(self) -> None:
        super().__init__()
        self._http = AsyncHTTPHandler(event_hooks={"response": [_capture_message_id]})

    async def acompletion(self, model, messages, tools, **kwargs):
        extra_body = kwargs.get("extra_body")
        if isinstance(extra_body, dict) and "thread" in extra_body:
            rest = {k: v for k, v in extra_body.items() if k != "thread"}
            kwargs["thread"] = extra_body["thread"]
            kwargs.pop("extra_body")
            if rest:
                kwargs["extra_body"] = rest
            kwargs["client"] = self._http
        return await super().acompletion(model=model, messages=messages, tools=tools, **kwargs)


def _uses_message_threads(model: Any) -> bool:
    """Message threads are a feature of Anthropic's own API: only a model LiteLLM
    calls there (``anthropic/…``), not Claude on Bedrock or Vertex
    (``_is_anthropic_model`` is wider: it is about Claude's thinking rules)."""
    return isinstance(model, str) and model.startswith("anthropic/")


def lite_llm_for(litellm_model: str) -> LiteLlm:
    """The LiteLlm for a model: the startup one and every per-call `dak:model`
    alike. With the setting on, an Anthropic API model gets the thread client
    and the beta header; any other model, or the setting off, is built as before."""
    if message_threads_enabled() and _uses_message_threads(litellm_model):
        return LiteLlm(model=litellm_model, llm_client=ThreadingLiteLLMClient(),
                       extra_headers={"anthropic-beta": THREAD_BETA_HEADER})
    return LiteLlm(model=litellm_model)


def _set_thread_options(llm_request, thread: dict) -> None:
    config = llm_request.config
    options = config.http_options or types.HttpOptions()
    options.extra_body = {**(options.extra_body or {}), "thread": thread}
    config.http_options = options


def _clear_thread_options(llm_request) -> None:
    options = llm_request.config.http_options
    if options is not None and options.extra_body:
        rest = {k: v for k, v in options.extra_body.items() if k != "thread"}
        options.extra_body = rest or None


def _thread_type(llm_request) -> Optional[str]:
    options = getattr(getattr(llm_request, "config", None), "http_options", None)
    thread = (getattr(options, "extra_body", None) or {}).get("thread")
    return thread.get("type") if isinstance(thread, dict) else None


def _is_thread_not_found(error: BaseException) -> bool:
    """A continue whose thread is gone (expired, 5 minutes) is answered 404 not_found_error."""
    return getattr(error, "status_code", None) == 404 or type(error).__name__ == "NotFoundError"


_ANTHROPIC_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def _tool_names_kept(llm_request) -> bool:
    """Whether LiteLLM sends every tool under its own name. A name it must
    rewrite for Anthropic (a dot, say) is mapped back from the request's own
    tools, which a continue does not send; such a request is sent whole."""
    for tool in getattr(llm_request.config, "tools", None) or []:
        for declaration in getattr(tool, "function_declarations", None) or []:
            if not _ANTHROPIC_TOOL_NAME.fullmatch(declaration.name or ""):
                return False
    return True


def apply_message_thread(callback_context, llm_request, settings, changed: bool) -> str:
    """Put an Anthropic model's request on its invocation's message thread:
    "create" (the whole request), "continue" (only what is new since the last
    reply, no system or tools) or "off". `changed` is `prefix_changed` of the
    whole request: the thread cannot carry on after the earlier parts changed.
    Not for other providers, nor without the setting."""
    if not settings.message_threads or not _uses_message_threads(getattr(llm_request, "model", None)):
        _THREAD_CALL.set(None)  # no box of an earlier call for after_model_callback to read
        return "off"
    state = callback_context.state
    prev = state.get(STATE_THREAD)
    contents = llm_request.contents or []
    box: dict = {"id": None}
    delta = None
    if (isinstance(prev, dict) and prev.get("invocation_id") == callback_context.invocation_id
            and prev.get("model") == llm_request.model and prev.get("message_id") and not changed
            and _tool_names_kept(llm_request)):
        delta = contents[prev.get("sent_count", len(contents)):]
        if delta and delta[0].role == "model":
            delta = delta[1:]  # the reply the thread already holds
    state[STATE_THREAD] = {"invocation_id": callback_context.invocation_id, "model": llm_request.model,
                           "message_id": None, "sent_count": len(contents)}
    if not delta:
        _set_thread_options(llm_request, {"type": "create"})
        _THREAD_CALL.set(box)
        return "create"
    box["full"] = (list(contents), llm_request.config.system_instruction, llm_request.config.tools)
    llm_request.contents = delta
    llm_request.config.system_instruction = None
    llm_request.config.tools = None
    _set_thread_options(llm_request, {"type": "continue", "previous_message_id": prev["message_id"]})
    _THREAD_CALL.set(box)
    return "continue"


def _is_call_turn(content) -> bool:
    """A model turn that calls tools: at least one function_call and no
    function_response. Text and thought parts beside the calls do not exclude
    it (Claude and others say something and call a tool in the same turn); the
    fourth pass folds them away together with the pair."""
    parts = content.parts or []
    return (content.role == "model" and any(p.function_call for p in parts)
            and not any(p.function_response for p in parts))


def _is_response_turn(content) -> bool:
    parts = content.parts or []
    return bool(parts) and all(p.function_response for p in parts)


def _answers(call_turn, response_turn) -> bool:
    """Every function_call of `call_turn` has its function_response in `response_turn` (by id, else name)."""
    def key(fc):
        return fc.id or fc.name
    calls = sorted(key(p.function_call) for p in call_turn.parts if p.function_call)
    answers = sorted(key(p.function_response) for p in response_turn.parts)
    return calls == answers


_FOLD_MARKER_TEMPLATE = "[{n} earlier tool calls omitted]"
_FOLD_MARKER_RE = re.compile(r"^\[(\d+) earlier tool calls omitted\]$")


def _fold_marker_count(part) -> Optional[int]:
    """The count a fold marker part carries, or None for any other part."""
    if not part.text or part.thought:
        return None
    match = _FOLD_MARKER_RE.match(part.text)
    return int(match.group(1)) if match else None


def _fold_tool_pairs(contents: list, protected_from: int, total: int, budget_tokens: int):
    """Fourth pass of `fit_request_to_budget`: remove the oldest tool-call turn
    plus its response turn as a pair (so no call is left without its response)
    until the request fits, and note how many calls went in one text part
    appended to the first user turn (a separate turn would put two user turns
    in a row, which Gemini / Anthropic reject or merge). A request folded
    before (the size retry runs this pass again on the same request) keeps a
    single marker: the earlier marker, the last part of that same turn, is
    replaced by one that carries the sum. Returns (total, folded); `folded` counts this call's
    folds only."""
    marker_tokens = estimate_tokens(_FOLD_MARKER_TEMPLATE.format(n=999))
    kept, folded, index = [], 0, 0
    while index < len(contents):
        if (index + 1 < protected_from and total + marker_tokens > budget_tokens
                and _is_call_turn(contents[index]) and _is_response_turn(contents[index + 1])
                and _answers(contents[index], contents[index + 1])):
            total -= _content_tokens(contents[index]) + _content_tokens(contents[index + 1])
            folded += sum(1 for p in contents[index].parts if p.function_call)
            index += 2
            continue
        kept.append(contents[index])
        index += 1
    if not folded:
        return total, 0
    unprotected = len(kept) - (len(contents) - protected_from)  # never touch the newest turns
    first_user = next((i for i, c in enumerate(kept[:unprotected])
                       if c.role == "user" and any(p.text for p in c.parts or [])), None)
    if first_user is None and kept and kept[0].role == "user" and unprotected > 0:
        first_user = 0  # no text turn: still join the leading user turn rather than add a second one
    if first_user is None:
        kept.insert(0, types.Content(role="user", parts=[types.Part(text=_FOLD_MARKER_TEMPLATE.format(n=folded))]))
        marker = kept[0].parts[0]
    else:
        # An earlier fold of this request left its marker here, as the last part: the same
        # turn is chosen again. Only that part is read as a marker; a text that merely looks
        # like one anywhere else is the user's and stays as it is.
        parts = list(kept[first_user].parts or [])
        earlier = _fold_marker_count(parts[-1]) if parts else None
        if earlier is not None:
            total -= _part_tokens(parts.pop())
        marker = types.Part(text=_FOLD_MARKER_TEMPLATE.format(n=folded + (earlier or 0)))
        kept[first_user] = types.Content(role="user", parts=[*parts, marker])
    contents[:] = kept
    return total + _part_tokens(marker), folded


def fit_request_to_budget(llm_request, budget_tokens: int, keep_last: int = 2) -> int:
    """Elide the oldest tool payloads / long texts until the request fits.

    Contents are replaced, never mutated in place: ADK builds the request from
    the session's own Content objects, so in-place edits would corrupt history.
    The newest `keep_last` contents (the turn being answered) are untouched.
    Returns the number of parts elided (a folded tool call counts once).
    """
    contents = llm_request.contents or []
    fixed = _fixed_request_tokens(llm_request)
    total = fixed + sum(_content_tokens(c) for c in contents)
    if total <= budget_tokens:
        return 0

    elided = 0
    # Three passes: old thoughts (worthless to the model), then tool responses
    # (bulky, re-fetchable), then long texts.
    for kind in ("thought", "function_response", "text"):
        for index in range(max(0, len(contents) - keep_last)):
            if total <= budget_tokens:
                break
            content = contents[index]
            if kind == "text" and content.role == "model":
                # Model turns carry the compaction summary that `ensure_user_query`
                # just told the model to continue from; gutting it loses the task.
                continue
            new_parts = []
            changed = False
            for part in content.parts or []:
                slim = _elide_part(part, kind)
                if slim is None:
                    new_parts.append(part)
                    continue
                total -= _part_tokens(part) - _part_tokens(slim)
                changed = True
                elided += 1
                if slim is not _DROP_PART:
                    new_parts.append(slim)
            if changed and not new_parts:
                new_parts = [types.Part(text="[thoughts elided]")]  # never leave an empty turn
            if changed:
                contents[index] = types.Content(role=content.role, parts=new_parts)

    if total > budget_tokens:
        # Fourth pass: the tool loop itself (calls + responses) is too long; fold the oldest pairs.
        total, folded = _fold_tool_pairs(contents, max(0, len(contents) - keep_last), total, budget_tokens)
        elided += folded

    if total > budget_tokens:
        logger.warning(
            "Context harness: request still ~%d tokens after eliding %d part(s) (budget %d, fixed %d). "
            "Consider fewer enabled tools or a larger MODEL_CONTEXT_WINDOW.",
            total, elided, budget_tokens, fixed,
        )
    return elided


def _record_compactions(callback_context, warning_count: int) -> None:
    """Count the session's compaction events into state (recounted every time
    rather than incremented, so nothing is missed or counted twice), and flag
    a new session once there are more than `warning_count`."""
    session = getattr(callback_context, "session", None)
    if session is None:
        return
    count = sum(1 for e in session.events if e.actions and e.actions.compaction)
    state = callback_context.state
    if state.get(STATE_COMPACTION_COUNT) != count:
        state[STATE_COMPACTION_COUNT] = count
    if count > warning_count and not state.get(STATE_RECOMMEND_NEW_SESSION):
        state[STATE_RECOMMEND_NEW_SESSION] = True
        logger.warning("Context harness: the session has been compacted %d times; a new session is recommended "
                       "(answers get less accurate with each compaction).", count)


# --- Pruning old tool results ---


def _is_user_turn(content: types.Content) -> bool:
    return content.role == "user" and any(p.text for p in content.parts or [])


def _protected_start(contents: list, protect_user_turns: int) -> int:
    """Index of the oldest of the last `protect_user_turns` user turns (a user
    text, not a tool result); it and everything after it are protected. 0 if
    the request has no more user turns than that."""
    if protect_user_turns <= 0:
        return len(contents)
    seen = 0
    for index in range(len(contents) - 1, -1, -1):
        if _is_user_turn(contents[index]):
            seen += 1
            if seen == protect_user_turns:
                return index
    return 0


async def prune_old_tool_results(llm_request, callback_context, protect_tokens: int, protect_user_turns: int,
                                 minimum_tokens: int) -> int:
    """Clear old tool results without summarizing them.

    Before the last `protect_user_turns` user turns, the newest tool results up
    to `protect_tokens` stay; every older one is replaced by a pointer to an
    artifact holding it (the one the tool-output budget already saved, else a
    new one with the whole response), which ``read_tool_output`` reads back. Nothing happens
    unless the cleared results add up to `minimum_tokens`. Like
    `fit_request_to_budget`, contents are replaced, never mutated, and only
    function_response parts change (their id and name stay, so every call
    keeps its response). Returns the number of results cleared.
    """
    contents = llm_request.contents or []
    seen = 0
    candidates = []  # (content index, part index), newest first
    candidate_tokens = 0
    for index in range(_protected_start(contents, protect_user_turns) - 1, -1, -1):
        for part_index in range(len(contents[index].parts or []) - 1, -1, -1):
            part = contents[index].parts[part_index]
            if not part.function_response:
                continue
            tokens = _part_tokens(part)
            seen += tokens
            # A result no bigger than its pointer (template + artifact name) is not worth clearing.
            if seen > protect_tokens and tokens > estimate_tokens(_PRUNED_TEMPLATE) * 2:
                candidates.append((index, part_index))
                candidate_tokens += tokens
    if not candidates or candidate_tokens < minimum_tokens:
        return 0

    existing: Optional[set] = None
    pruned = 0
    for index, part_index in candidates:
        response = contents[index].parts[part_index].function_response
        data = response.response or {}
        artifact = data.get("full_output_artifact")
        if not isinstance(artifact, str):
            if not response.id:
                continue  # nothing tells two id-less results of the tool apart
            if set(data) == {"result"} and isinstance(data["result"], str):
                text = data["result"]
            else:
                text = json.dumps(data, ensure_ascii=False, default=str)  # every field, not just the text
            artifact = _pruned_artifact_name(response.name or "tool", response.id)
            try:
                if existing is None:
                    existing = set(await callback_context.list_artifacts())
                if artifact not in existing:
                    await callback_context.save_artifact(artifact, types.Part.from_text(text=text))
                    existing.add(artifact)
            except Exception as e:  # no artifact service configured
                logger.info("Context harness: could not offload %s output for pruning: %s", response.name, e)
                continue
        content = contents[index]
        parts = list(content.parts)
        parts[part_index] = types.Part(function_response=types.FunctionResponse(
            id=response.id, name=response.name, response={"result": _PRUNED_TEMPLATE.format(artifact=artifact)}))
        contents[index] = types.Content(role=content.role, parts=parts)
        pruned += 1
    if pruned:
        logger.info("Context harness: pruned %d old tool result(s)", pruned)
    return pruned


# --- Tool-call guard ---

# `temp:` state lives only for the current invocation and is never persisted,
# so the per-invocation counters do not pile up in the session.
_GUARD_STATE_KEY = "temp:dak_tool_guard"

# What ADK's FunctionTool answers from inside run_async for a tool with
# require_confirmation: the tool itself did not run.
_CONFIRMATION_ANSWERS = (
    {"error": "This tool call requires confirmation, please approve or reject."},
    {"error": "This tool call is rejected."},
)


def _is_confirmation_answer(tool_context, result: Any) -> bool:
    """ADK's confirmation answered the call (pending or rejected), not the tool."""
    if result not in _CONFIRMATION_ANSWERS:
        return False
    confirmation = tool_context.tool_confirmation
    if confirmation is not None and not confirmation.confirmed:
        return True
    return tool_context.function_call_id in tool_context.actions.requested_tool_confirmations


def _call_signature(tool_name: str, tool_args: dict) -> str:
    canonical = json.dumps(tool_args, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256((tool_name + canonical).encode()).hexdigest()


def _guard_state(state: MutableMapping, invocation_id: str) -> dict:
    return state.setdefault(_GUARD_STATE_KEY, {}).setdefault(invocation_id, {
        "step_count": 0,
        "start_ts": time.time(),
        "last_signature": None,
        "streak": 0,
        "violation_streak": 0,
        "checked_calls": [],
        "blocked_calls": [],
        "rewritten_calls": {},
        "failed_calls": [],
    })


def _count_call(guard: dict, tool_name: str, tool_args: Optional[dict]) -> None:
    guard["step_count"] += 1
    signature = _call_signature(tool_name, tool_args or {})
    guard["streak"] = guard["streak"] + 1 if signature == guard["last_signature"] else 1
    guard["last_signature"] = signature


# JSON Schema type -> Python type of an argument as it arrives from the model.
_SCHEMA_TYPE_PYTHON = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
                       "array": list, "object": dict}


def _parameters_schema(tool) -> Optional[dict]:
    """The tool's declared parameters as a JSON Schema dict. ADK puts them in
    ``parameters_json_schema`` (JSON_SCHEMA_FOR_FUNC_DECL, on by default) or,
    with that off, in ``parameters`` (a ``types.Schema``)."""
    decl = tool._get_declaration()
    schema = getattr(decl, "parameters_json_schema", None)
    if isinstance(schema, dict):
        return schema
    parameters = getattr(decl, "parameters", None)
    if isinstance(parameters, types.Schema):
        return parameters.model_dump(mode="json", by_alias=True, exclude_none=True)
    return None


def _declared_types(prop: dict) -> Optional[set[str]]:
    """The JSON types an argument may take, or None when the schema does not say plainly."""
    names = set()
    for branch in prop.get("anyOf") or prop.get("oneOf") or [prop]:
        declared = branch.get("type") if isinstance(branch, dict) else None
        if declared is None:
            return None
        names.update(t.lower() for t in (declared if isinstance(declared, list) else [declared]))
    return names


def _type_matches(value: Any, name: str) -> bool:
    if name == "null":
        return value is None
    if name not in _SCHEMA_TYPE_PYTHON:
        return True
    if isinstance(value, bool) and name in ("integer", "number"):
        return False
    return isinstance(value, _SCHEMA_TYPE_PYTHON[name])


def validate_tool_args(tool, tool_args: dict) -> list[str]:
    """Missing required arguments and top-level type mismatches against the
    tool's declared schema (nested objects and arrays are not checked)."""
    schema = _parameters_schema(tool)
    if schema is None:
        return []
    errors = [f"missing required argument '{name}'" for name in schema.get("required") or []
              if name not in tool_args]
    properties = schema.get("properties") or {}
    for key, value in tool_args.items():
        prop = properties.get(key)
        if value is None or not isinstance(prop, dict):
            continue
        allowed = _declared_types(prop)
        if allowed and not any(_type_matches(value, name) for name in allowed):
            errors.append(f"argument '{key}' expected type {'|'.join(sorted(allowed))} "
                          f"but got {type(value).__name__}")
    return errors


COMPACTED_USER_QUERY = (
    "[The earlier conversation, including my original request, was compacted "
    "into the summary that follows. Continue the task from it.]"
)


def ensure_user_query(llm_request) -> bool:
    """Guarantee the request carries a user text turn.

    ADK materializes a compaction summary as a *model* message, so once the
    user's request has been compacted a mid-task request can consist only of
    model turns and tool results. Many chat templates reject that (llama.cpp's
    Qwen template: "No user query found in messages"; Anthropic requires a
    leading user turn). Prepend a short user turn pointing at the summary.
    Returns True if a turn was inserted.
    """
    contents = llm_request.contents
    if contents is None:
        return False
    if any(c.role == "user" and any(p.text for p in c.parts or []) for c in contents):
        return False
    contents.insert(0, types.Content(role="user", parts=[types.Part(text=COMPACTED_USER_QUERY)]))
    return True


# What ADK's McpTool.run_async answers, instead of raising, when a call ended in an exception.
_MCP_FAILURE_PREFIXES = ("MCP tool execution failed: ", "Unexpected error during MCP tool execution: ")
# The one failure known to come before the request was sent.
_MCP_NOT_SENT = "Failed to create MCP session"


def _lost_mcp_response(tool, result, default_mcp_url: str) -> Optional[dict]:
    """The observation for an MCP call that got no response, so the tool may have run; None for any
    other result. Only the default server's annotations say a retry is safe."""
    if not isinstance(tool, McpTool) or not isinstance(result, dict) or set(result) != {"error"}:
        return None
    error = result["error"]
    if not isinstance(error, str):
        return None
    prefix = next((p for p in _MCP_FAILURE_PREFIXES if error.startswith(p)), None)
    if prefix is None or error[len(prefix):].startswith(_MCP_NOT_SENT):
        return None
    lost = {
        "observation": "tool_outcome_unknown",
        "tool": tool.name,
        "error": error,
        "hint": "No result came back. The tool may have already run, or may still be running; "
                "check its effect before calling it again.",
    }
    annotations = tool.raw_mcp_tool.annotations
    if (permission.tool_source(tool, default_mcp_url) == "default" and annotations is not None
            and (annotations.read_only_hint or annotations.idempotent_hint)):
        lost["retry_safe"] = True
        lost["hint"] = ("No result came back. The server declares this tool read-only, or safe to repeat, "
                        "so you may retry it with the same arguments.")
    return lost


class ContextHarnessPlugin(BasePlugin):
    """App-wide plugin implementing the tool-call guard, the tool-output budget
    and the request guard."""

    def __init__(self, settings: HarnessSettings, default_model_name: str, name: str = "dak_context_harness",
                 peers_available: bool = False, default_mcp_url: str = ""):
        super().__init__(name=name)
        self.settings = settings
        self._default_mcp_url = default_mcp_url
        self.peers_available = peers_available  # A2A peers to hand a broad read to
        self._default_model_name = default_model_name
        self._settings_cache: Dict[str, HarnessSettings] = {default_model_name: settings}
        self._hooks = hooks.load_hooks()

    def _settings_for(self, callback_context) -> HarnessSettings:
        return call_settings(self.settings, self._default_model_name, self._settings_cache, callback_context)

    async def before_tool_callback(self, *, tool, tool_args, tool_context) -> Optional[dict]:
        """Answer arguments that break the tool's schema (see ``_check_arguments``),
        stop a runaway tool loop (see ``_guard_tool_call``), then run the
        PreToolUse hooks of DAK_HOOKS. Whatever stops the call is returned as
        the observation the model sees instead of the tool's result."""
        guard = _guard_state(tool_context.state, tool_context.invocation_id)
        tool_name = getattr(tool, "name", "tool")
        _count_call(guard, tool_name, tool_args)
        guard["checked_calls"].append(tool_context.function_call_id)
        blocked = self._check_arguments(tool, tool_name, tool_args, tool_context)
        if blocked is None:
            blocked = self._guard_tool_call(guard, tool_name)
        if blocked is None:
            blocked = await self._run_pre_tool_hooks(guard, tool_name, tool_args, tool_context)
        if blocked is not None:
            guard["blocked_calls"].append(tool_context.function_call_id)
        return blocked

    def _check_arguments(self, tool, tool_name: str, tool_args, tool_context) -> Optional[dict]:
        """Arguments missing a required field or of the wrong type are not run:
        the model gets the errors to rewrite the call. The violations in a row
        count toward ``max_repeated_tool_calls`` (``note_argument_violation``)."""
        errors = validate_tool_args(tool, tool_args)
        if not errors:
            return None
        blocked = self.note_argument_violation(tool_context, tool_context.invocation_id)
        logger.info("Tool guard: %s called with invalid arguments: %s", tool_name, errors)
        hint = "Rewrite the call so every argument matches the tool's schema."
        if blocked:
            hint += (" This tool has been blocked after repeated invalid attempts; "
                     "try a different approach or ask the user.")
        return {"observation": "invalid_arguments", "tool": tool_name, "errors": errors, "hint": hint}

    def _guard_tool_call(self, guard: dict, tool_name: str) -> Optional[dict]:
        """Past the invocation's wall-time or tool-call limit, or when the same
        call (tool + args) repeats more than ``max_repeated_tool_calls`` times
        in a row, the tool is not run."""
        settings = self.settings

        elapsed = time.time() - guard["start_ts"]
        if elapsed > settings.max_wall_seconds:
            logger.warning("Tool guard: %s blocked, invocation ran %.0fs (limit %.0fs)",
                           tool_name, elapsed, settings.max_wall_seconds)
            return {
                "observation": "wall_time_exceeded",
                "elapsed_seconds": round(elapsed, 1),
                "limit_seconds": settings.max_wall_seconds,
                "hint": "This invocation has run too long; summarize progress and finish with attempt_answer.",
            }
        if guard["step_count"] > settings.max_invocation_tool_calls:
            logger.warning("Tool guard: %s blocked, tool-call limit %d reached",
                           tool_name, settings.max_invocation_tool_calls)
            return {
                "observation": "step_limit_exceeded",
                "limit": settings.max_invocation_tool_calls,
                "hint": "No more tool calls are allowed in this invocation; answer with what you have "
                        "(attempt_answer) or ask the user to continue.",
            }
        if guard["streak"] > settings.max_repeated_tool_calls:
            logger.warning("Tool guard: %s blocked, same call repeated %d times", tool_name, guard["streak"])
            return {
                "observation": "repeated_call",
                "tool": tool_name,
                "count": guard["streak"],
                "hint": "Try a different approach instead of repeating the same call.",
            }
        return None

    async def _run_hooks(self, event: str, tool_name: str, tool_args, tool_context, result: Any = None):
        """Outcomes of the matching hooks, run one at a time off the event loop."""
        matched = hooks.hooks_for(self._hooks, event, tool_name)
        if not matched:
            return
        session_id = getattr(getattr(tool_context, "session", None), "id", "") or ""
        payload = hooks.build_payload(event, tool_name, tool_args, session_id=session_id,
                                      tool_use_id=tool_context.function_call_id or "", result=result)
        for hook in matched:
            outcome = await asyncio.to_thread(hooks.run_hook, hook, payload)
            if outcome["decision"] == "error":
                logger.warning("%s hook for %s failed: %s", event, tool_name, outcome["reason"])
                continue
            yield outcome

    async def _run_pre_tool_hooks(self, guard: dict, tool_name: str, tool_args, tool_context) -> Optional[dict]:
        """A deny stops the call. Rewritten arguments replace ``tool_args`` in
        place: ADK runs the tool with this same dict, so the call keeps its usual
        error handling. ``after_tool_callback`` tells the model about the rewrite.
        The PermissionPlugin ran before this on the original arguments; a hook is
        the operator's own configuration and is trusted like its rules."""
        async for outcome in self._run_hooks("PreToolUse", tool_name, tool_args, tool_context):
            if outcome["decision"] == "deny":
                return {"observation": "blocked_by_hook", "reason": outcome["reason"], "hook_event": "PreToolUse"}
            if outcome["updated_input"] is not None:
                guard["rewritten_calls"][tool_context.function_call_id] = dict(tool_args)
                tool_args.clear()
                tool_args.update(outcome["updated_input"])
                break
        return None

    def note_argument_violation(self, tool_context, invocation_id: str) -> bool:
        """Count a failed call that is not a repeat (e.g. arguments that break
        the tool's schema). True once more than ``max_repeated_tool_calls``
        such failures came in a row: the caller should answer with a blocking
        observation instead of another correction hint."""
        guard = _guard_state(tool_context.state, invocation_id)
        guard["violation_streak"] += 1
        return guard["violation_streak"] > self.settings.max_repeated_tool_calls

    def note_call_success(self, tool_context, invocation_id: str) -> None:
        """A tool call ran normally: the run of consecutive violations is over."""
        _guard_state(tool_context.state, invocation_id)["violation_streak"] = 0

    def _can_delegate(self, tool_context) -> bool:
        """A2A peers were loaded and this call offers transfer_to_agent: a
        `dak:tools` list that leaves it out drops the peers for the call
        (AdaptiveAgent)."""
        if not self.peers_available:
            return False
        from . import call_config  # one-way: call_config never imports harness

        return call_config.call_offers_transfer(call_config.resolve_dak_settings(tool_context))

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result) -> Optional[dict]:
        tool_name = getattr(tool, "name", "tool")
        # A call answered by an earlier plugin (the PermissionPlugin denying it or
        # asking for approval) never reached before_tool_callback, but ADK runs
        # every after_tool_callback: count it here so it still breaks a streak
        # and counts toward the limit.
        guard = _guard_state(tool_context.state, tool_context.invocation_id)
        call_id = tool_context.function_call_id
        ran = call_id in guard["checked_calls"]
        if ran:
            guard["checked_calls"].remove(call_id)
        else:
            _count_call(guard, tool_name, tool_args)
        for skipped in ("blocked_calls", "failed_calls"):
            if call_id in guard[skipped]:
                guard[skipped].remove(call_id)
                ran = False
        original_args = guard["rewritten_calls"].pop(call_id, None)
        if _is_confirmation_answer(tool_context, result):
            # Left to the agent's own after_tool_callback (_restore_reject_reason runs
            # only when no plugin answers); the call comes back after the user's answer.
            return None
        if ran:  # its arguments passed the schema check
            self.note_call_success(tool_context, tool_context.invocation_id)
        rewrite = {} if original_args is None else {"original_args": original_args, "updated_args": dict(tool_args)}
        if tool_name == READ_TOOL_OUTPUT_NAME:  # already paged to the budget; not a call to audit
            return {"observation": "hook_rewrote_input", **rewrite, "result": result} if rewrite else None
        if isinstance(result, dict) and (result.get("isError") is True or result.get("is_error") is True):
            ran = False  # an MCP tool reports failure without raising
        lost = _lost_mcp_response(tool, result, self._default_mcp_url)
        if lost is not None:
            ran = False
        output_rewritten = False
        if ran:  # PostToolUse audits a tool that ran and succeeded, not a call something else answered
            async for outcome in self._run_hooks("PostToolUse", tool_name, tool_args, tool_context, result=result):
                if outcome["decision"] == "deny":
                    return {"observation": "blocked_by_hook", "reason": outcome["reason"], "hook_event": "PostToolUse",
                            **rewrite}
                if outcome["updated_output"] is not None:
                    result = outcome["updated_output"]
                    output_rewritten = True
                    break
        budgeted = await self._apply_budget(tool_name, tool_context, result)
        if lost is not None:  # outside the budget, so a long error cannot cut the observation away
            if budgeted is not None:  # its hint asks for a narrower call; the observation's own hint stands
                lost["error"] = {k: v for k, v in budgeted.items() if k != "hint"}
            budgeted = lost
        if not output_rewritten and not rewrite:
            return budgeted
        # The budget sees the tool's own result (MCP shape, media, isError); the wrappers go outside it.
        result = result if budgeted is None else budgeted
        if output_rewritten:  # the original is left out: a rewrite is often a redaction
            result = {"observation": "hook_rewrote_output", "result": result}
        if rewrite:
            result = {"observation": "hook_rewrote_input", **rewrite, "result": result}
        return result

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error) -> None:
        """A tool that raised gets no PostToolUse (the agent's own error handling
        still answers the call)."""
        _guard_state(tool_context.state, tool_context.invocation_id)["failed_calls"].append(
            tool_context.function_call_id)
        return None

    async def _apply_budget(self, tool_name: str, tool_context, result) -> Optional[dict]:
        """The tool-output budget: the result to send instead, or None to send it as it is."""
        max_chars = self.settings.tool_output_chars
        text = _result_text(result)
        if text is None:
            return None
        if len(text) <= max_chars:
            return _drop_duplicate_structured_content(result, text)

        artifact = _artifact_name(tool_name, getattr(tool_context, "function_call_id", None))
        try:
            await tool_context.save_artifact(artifact, types.Part.from_text(text=text))
        except Exception as e:  # no artifact service configured
            logger.info("Context harness: could not offload %s output: %s", tool_name, e)
            artifact = None

        preview = _preview(text, max_chars, artifact)
        logger.info("Context harness: truncated %s output %d -> %d chars", tool_name, len(text), len(preview))
        replacement = {
            "result": preview,
            "truncated": True,
            "original_chars": len(text),
        }
        if isinstance(result, dict) and (result.get("isError") or result.get("is_error")):
            replacement["isError"] = True
        if artifact:
            replacement["full_output_artifact"] = artifact
            replacement["hint"] = (
                f"Output was too large for the context window. Use {READ_TOOL_OUTPUT_NAME}"
                f"(artifact_name='{artifact}', offset=..., pattern=...) to read the rest, "
                "or narrow the tool call."
            )
            if self._can_delegate(tool_context):
                replacement["hint"] += (
                    " If a broad read is the job, consider handing it to an A2A peer agent with"
                    " transfer_to_agent instead of paging through everything yourself; the peer cannot"
                    " see this output or its artifact, so pass on the question, not the data.")
        else:
            replacement["hint"] = "Output was too large for the context window; narrow the tool call."
        return replacement

    async def after_run_callback(self, *, invocation_context) -> None:
        """Stop hooks: audit and notify only. ADK's after_run_callback returns
        None and cannot keep the agent going, so a deny is logged, not obeyed."""
        matched = [h for h in self._hooks if h.event == "Stop"]  # no tool, so `if` does not apply
        if not matched:
            return None
        session_id = getattr(getattr(invocation_context, "session", None), "id", "") or ""
        payload = hooks.build_payload("Stop", "*", {}, session_id=session_id, tool_use_id="")
        for hook in matched:
            outcome = await asyncio.to_thread(hooks.run_hook, hook, payload)
            if outcome["decision"] in ("deny", "error"):
                logger.warning("Stop hook %s: %s", outcome["decision"], outcome["reason"])
        return None

    async def before_model_callback(self, *, callback_context, llm_request) -> None:
        settings = self._settings_for(callback_context)
        _record_compactions(callback_context, settings.compaction_warning_count)
        ensure_user_query(llm_request)
        await prune_old_tool_results(llm_request, callback_context, settings.prune_protect_token_budget,
                                     settings.prune_protect_user_turns, settings.prune_minimum_tokens)
        budget = settings.request_token_budget
        keep_last = _tail_keep_count(llm_request.contents or [], settings.tail_reserve_tokens,
                                     budget - _fixed_request_tokens(llm_request))
        elided = fit_request_to_budget(llm_request, budget, keep_last=keep_last)
        changed = self._drop_signed_thoughts_after_change(callback_context, llm_request)
        # An elision may have rewritten the reply the thread holds (the request's newest model
        # turn, which prefix_changed does not see): send the whole request then.
        apply_message_thread(callback_context, llm_request, settings, changed or bool(elided))  # last: it cuts the request
        return None

    async def after_model_callback(self, *, callback_context, llm_response) -> None:
        """Keep the reply's id (read from the HTTP response by the thread client)
        as the thread the next request continues."""
        box = _THREAD_CALL.get()
        thread = callback_context.state.get(STATE_THREAD)
        if box is not None and box.get("id") and isinstance(thread, dict):
            callback_context.state[STATE_THREAD] = {**thread, "message_id": box["id"]}
        return None

    @staticmethod
    def _drop_signed_thoughts_after_change(callback_context, llm_request) -> bool:
        """Claude 5.5 answers 400 to a signed thinking block sent back in a
        request whose system, tools or earlier turns changed since the last
        one. A mode switch, a compaction, an elision or a prune changes
        them, so drop the signed thoughts then. Other providers (Gemini) keep
        theirs: their signature is state the next call needs. Returns whether
        the earlier parts changed (the whole request's shape is what is saved,
        before a message thread cuts it down)."""
        if not _is_anthropic_model(getattr(llm_request, "model", None)):
            return False
        state = callback_context.state
        prev = state.get(STATE_LAST_REQUEST_SHAPE)
        changed = prefix_changed(prev, llm_request)
        if changed:
            dropped = drop_signed_thoughts(llm_request)
            if dropped:
                logger.info("Context harness: the request's earlier parts changed; dropped %d signed thought(s)",
                            dropped)
                # After one change every later request drops the same thoughts again (history still
                # holds them); what is sent then matches the last one, so a thread can go on.
                changed = prefix_changed(prev, llm_request)
        state[STATE_LAST_REQUEST_SHAPE] = request_shape(llm_request)
        return changed

    @staticmethod
    def _restore_whole_request(callback_context, llm_request) -> bool:
        """Undo a continue's cut: the whole request (what `box["full"]` kept) as
        a new thread. False when the request was not cut."""
        box = _THREAD_CALL.get()
        if not box or "full" not in box:
            return False
        contents, system, tools = box.pop("full")
        llm_request.contents, llm_request.config.system_instruction, llm_request.config.tools = list(contents), system, tools
        _set_thread_options(llm_request, {"type": "create"})
        callback_context.state[STATE_THREAD] = {"invocation_id": callback_context.invocation_id,
                                                "model": llm_request.model, "message_id": None,
                                                "sent_count": len(contents)}
        box["id"] = None
        return True

    async def _recreate_thread(self, callback_context, llm_request, error) -> Optional[LlmResponse]:
        """Send the whole request again, once, as a new thread. Not an error path
        of its own: a failure now is raised as it is."""
        if not self._restore_whole_request(callback_context, llm_request):
            return None
        from . import call_config  # one-way: call_config never imports harness
        logger.info("Context harness: the message thread expired; sending the whole request as a new one: %s", error)
        reached = call_config.turn_limit_reached(callback_context)  # a new call is a call of the turn
        if reached is not None:
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=json.dumps(reached))]),
                               turn_complete=True)
        call_config.count_llm_call(callback_context, llm_request)
        invocation = callback_context._invocation_context
        invocation.increment_llm_call_count()
        try:
            async for llm_response in invocation.agent.canonical_model.generate_content_async(llm_request, stream=False):
                if llm_response.content:
                    return llm_response
        except Exception as e:
            if not is_context_overflow_error(e):
                raise
            # the whole request is too big: the size retry, as for any request
            return await self.on_model_error_callback(callback_context=callback_context, llm_request=llm_request,
                                                      error=e)
        return None

    async def on_model_error_callback(self, *, callback_context, llm_request, error) -> Optional[LlmResponse]:
        """Retry a request the model rejected for size on a halved budget, a
        bounded number of times within this one call (no state carries over to
        the next turn); then answer with an explanation instead of raising.
        Other errors return None, so ADK re-raises them unchanged; a
        different error during a retry is raised (ADK's plugin manager wraps
        it in a RuntimeError, with this error as the cause). A continue on an
        expired thread (404) is sent again once, whole, as a new thread."""
        if _thread_type(llm_request) == "continue" and _is_thread_not_found(error):
            return await self._recreate_thread(callback_context, llm_request, error)
        if not is_context_overflow_error(error):
            return None
        if _thread_type(llm_request) is not None:
            # The thread holds the earlier context, so cutting the delta cannot fit it: retry on
            # the whole request, which elision can shrink, outside any thread. A thread made of
            # the elided request would not match the next request's earlier parts, so the next
            # request creates a new one.
            self._restore_whole_request(callback_context, llm_request)
            _clear_thread_options(llm_request)
            callback_context.state[STATE_THREAD] = None
        from . import call_config  # one-way: call_config never imports harness
        settings = self._settings_for(callback_context)
        invocation = callback_context._invocation_context
        model = invocation.agent.canonical_model
        budget = settings.request_token_budget
        for attempt in range(1, settings.model_error_retry_attempts + 1):
            budget = max(1, budget // 2)
            elided = fit_request_to_budget(llm_request, budget)
            if elided and _is_anthropic_model(getattr(llm_request, "model", None)):
                drop_signed_thoughts(llm_request)  # the elision changed earlier turns
            logger.warning(
                "Context harness: model rejected the request for size; retry %d/%d on %d tokens "
                "(%d part(s) elided): %s", attempt, settings.model_error_retry_attempts, budget, elided, error)
            reached = call_config.turn_limit_reached(callback_context)  # a retry is a call of the turn
            if reached is not None:
                logger.info("Context harness: not retrying, the turn is at a limit: %s", reached)
                return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=json.dumps(reached))]),
                                   turn_complete=True)
            call_config.count_llm_call(callback_context, llm_request)
            invocation.increment_llm_call_count()  # a retry is a model call: honour max_llm_calls
            try:
                async for llm_response in model.generate_content_async(llm_request, stream=False):
                    if llm_response.content:
                        return llm_response
            except Exception as e:
                if not is_context_overflow_error(e):
                    raise  # not a size problem: report it as it is
                error = e
                continue
            logger.warning("Context harness: retry %d returned no content", attempt)
        logger.error("Context harness: request still rejected after %d retry(ies); ending the turn with an "
                     "explanation. Last error: %s", settings.model_error_retry_attempts, error)
        return LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=CONTEXT_OVERFLOW_FAILURE_TEXT)]),
            turn_complete=True,
        )
