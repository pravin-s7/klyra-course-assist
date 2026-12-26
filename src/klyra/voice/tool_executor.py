"""Bridge between Gemini Live / Chat function calls and the single-source tool registry."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import io
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Coroutine

from klyra.voice.tool_registry import (
    _ACTIVE_TOOL_USER,
    get_registered_tools,
    rewrite_markdown_asset_urls,
)

logger = logging.getLogger(__name__)

_ACTIVE_LOG_STREAMER: contextvars.ContextVar["LogStreamer | None"] = contextvars.ContextVar(
    "_klyra_active_tool_streamer", default=None
)
_REDIRECT_LOCK = threading.Lock()
_ACTIVE_REDIRECT_COUNT = 0
_SAVED_STDOUT = None
_SAVED_STDERR = None


class _ContextRoutedStream:
    """Thread-safe stream proxy that mirrors writes to the current context's `LogStreamer`."""

    def __init__(self, fallback_stream):
        self._fallback = fallback_stream

    def write(self, s: str) -> int:
        streamer = _ACTIVE_LOG_STREAMER.get()
        if streamer is not None:
            return streamer.write(s)
        if self._fallback is not None:
            return self._fallback.write(s)
        return len(s)

    def flush(self) -> None:
        streamer = _ACTIVE_LOG_STREAMER.get()
        if streamer is not None:
            streamer.flush()
            return
        if self._fallback is not None:
            self._fallback.flush()

    def __getattr__(self, item: str):
        return getattr(self._fallback, item)


class _ContextToolLogHandler(logging.Handler):
    """Single root logging handler routed by `ContextVar` to avoid cross-session leaks."""

    def emit(self, record: logging.LogRecord) -> None:
        streamer = _ACTIVE_LOG_STREAMER.get()
        if streamer is None:
            return
        try:
            streamer.write(self.format(record) + "\n")
        except Exception:
            pass


_tool_root_handler = _ContextToolLogHandler(level=logging.INFO)
_tool_root_handler.setFormatter(logging.Formatter("%(message)s"))
_root_logger = logging.getLogger()
if not any(isinstance(h, _ContextToolLogHandler) for h in _root_logger.handlers):
    _root_logger.addHandler(_tool_root_handler)


@contextlib.contextmanager
def _scoped_log_streamer(streamer: "LogStreamer"):
    global _ACTIVE_REDIRECT_COUNT, _SAVED_STDOUT, _SAVED_STDERR
    with _REDIRECT_LOCK:
        if _ACTIVE_REDIRECT_COUNT == 0:
            _SAVED_STDOUT = sys.stdout
            _SAVED_STDERR = sys.stderr
            sys.stdout = _ContextRoutedStream(_SAVED_STDOUT)
            sys.stderr = _ContextRoutedStream(_SAVED_STDERR)
        _ACTIVE_REDIRECT_COUNT += 1
    token = _ACTIVE_LOG_STREAMER.set(streamer)
    hb_raw = os.environ.get("KLYRA_TOOL_HEARTBEAT_SECONDS", "15").strip()
    try:
        hb_interval = float(hb_raw)
    except ValueError:
        hb_interval = 15.0
    stop_hb = threading.Event()
    hb_thread: threading.Thread | None = None
    if hb_interval > 0:
        started_at = time.monotonic()

        def _heartbeat_worker() -> None:
            poll = min(1.0, max(0.02, hb_interval / 2.0))
            while not stop_hb.wait(poll):
                now = time.monotonic()
                if now - streamer.last_activity_ts >= hb_interval:
                    elapsed = max(1, int(round(now - started_at)))
                    try:
                        streamer.write(f"⏳ Still working ({elapsed}s elapsed)...\n")
                    except Exception:
                        pass

        hb_thread = threading.Thread(
            target=_heartbeat_worker,
            name=f"klyra-hb-{streamer.tool_name}",
            daemon=True,
        )
        hb_thread.start()
    try:
        yield
    finally:
        stop_hb.set()
        if hb_thread is not None:
            hb_thread.join(timeout=0.2)
        _ACTIVE_LOG_STREAMER.reset(token)
        with _REDIRECT_LOCK:
            _ACTIVE_REDIRECT_COUNT = max(0, _ACTIVE_REDIRECT_COUNT - 1)
            if _ACTIVE_REDIRECT_COUNT == 0:
                if _SAVED_STDOUT is not None:
                    sys.stdout = _SAVED_STDOUT
                if _SAVED_STDERR is not None:
                    sys.stderr = _SAVED_STDERR
                _SAVED_STDOUT = None
                _SAVED_STDERR = None


class LogStreamer(io.StringIO):
    """Intercepts context-scoped stdout/logs, prints to terminal, and sends via async callback."""

    def __init__(self, loop: asyncio.AbstractEventLoop, executor: "ToolExecutor", tool_name: str):
        super().__init__()
        self.loop = loop
        self.executor = executor
        self.tool_name = tool_name
        self._buffer = ""
        self._lock = threading.Lock()
        self.last_activity_ts = time.monotonic()

    def write(self, string: str) -> int:
        if not string:
            return 0
        self.last_activity_ts = time.monotonic()
        if sys.__stdout__ is not None:
            try:
                sys.__stdout__.write(string)
                sys.__stdout__.flush()
            except Exception:
                pass
        to_emit: list[str] = []
        with self._lock:
            self._buffer += string
            if "\n" in self._buffer:
                lines = self._buffer.split("\n")
                self._buffer = lines.pop()
                to_emit = [line + "\n" for line in lines]
        if to_emit and self.executor.on_log_callback and self.loop:
            for text in to_emit:
                try:
                    asyncio.run_coroutine_threadsafe(
                        self.executor.on_log_callback(self.tool_name, text),
                        self.loop,
                    )
                except Exception:
                    pass
        return len(string)

    def flush(self) -> None:
        if sys.__stdout__ is not None:
            try:
                sys.__stdout__.flush()
            except Exception:
                pass
        remainder = ""
        with self._lock:
            if self._buffer:
                remainder = self._buffer
                self._buffer = ""
        if remainder and self.executor.on_log_callback and self.loop:
            try:
                asyncio.run_coroutine_threadsafe(
                    self.executor.on_log_callback(self.tool_name, remainder),
                    self.loop,
                )
            except Exception:
                pass


class ToolExecutor:
    """Stateless dispatcher backed by the single-source `tool_registry`."""

    _DISPATCH = {name: defn.handler for name, defn in get_registered_tools().items()}
    _rewrite_markdown_asset_urls = staticmethod(rewrite_markdown_asset_urls)

    def __init__(
        self,
        on_log_callback: Callable[[str, str], Coroutine[Any, Any, None]] | None = None,
        allowed_subjects: set[str] | None = None,
        user: Any | None = None,
    ):
        self._confirmation_tokens: dict[str, str] = {}
        self.on_log_callback = on_log_callback
        self.allowed_subjects = allowed_subjects
        self.user = user

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Dispatch *name* with *args* to the registered tool handler in a worker thread."""
        tools = get_registered_tools()
        tool_def = tools.get(name)
        if tool_def is None:
            return {"status": "error", "message": f"Unknown tool: {name}"}

        call_args = dict(args) if args else {}
        if "subject" in call_args and isinstance(call_args["subject"], str):
            call_args["subject"] = call_args["subject"].lower()

        if self.allowed_subjects is not None:
            subj_arg = call_args.get("subject")
            if not self.allowed_subjects and "subject" in call_args:
                return {
                    "status": "error",
                    "message": (
                        "Access denied: you have no assigned subjects. "
                        "Ask your admin to assign a course."
                    ),
                    "tool": name,
                }
            if (
                isinstance(subj_arg, str)
                and subj_arg
                and subj_arg not in self.allowed_subjects
            ):
                return {
                    "status": "error",
                    "message": (
                        f"Access denied: you are not assigned to the course "
                        f"'{subj_arg}'. Ask your admin to assign it."
                    ),
                    "tool": name,
                }

        confirmed_flag = call_args.pop("user_has_confirmed", None)
        if tool_def.requires_confirmation and confirmed_flag is False:
            return {
                "status": "error",
                "message": (
                    "Confirmation required: explicitly ask the user for permission "
                    "to run this tool first, and once they confirm, call again with "
                    "user_has_confirmed=true."
                ),
                "tool": name,
            }

        handler = tool_def.handler
        logger.info("Executing tool %s with args %s", name, call_args)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def _run_with_redirect(h, a, l):
            user_token = _ACTIVE_TOOL_USER.set(self.user)
            try:
                if self.on_log_callback and l:
                    streamer = LogStreamer(l, self, name)
                    with _scoped_log_streamer(streamer):
                        logger.info(f"--- Starting tool: {name} ---")
                        if "subject" in a:
                            logger.info(f"Subject: {a['subject']}")
                        logger.info("Initializing task...\n")
                        res = h(a)
                        streamer.flush()
                        return res
                return h(a)
            finally:
                _ACTIVE_TOOL_USER.reset(user_token)

        ctx = contextvars.copy_context()
        try:
            result = await asyncio.to_thread(ctx.run, _run_with_redirect, handler, call_args, loop)
            logger.info("Tool %s completed successfully", name)
            subj = str(call_args.get("subject", "")).strip().lower()
            if subj and isinstance(result, dict):
                for k in ("message", "markdown"):
                    if isinstance(result.get(k), str):
                        result[k] = self._rewrite_markdown_asset_urls(result[k], subj)
            if isinstance(result, dict):
                out_status = result.get("status", "success")
                return {"status": out_status, **{k: v for k, v in result.items() if k != "status"}}
            return {"status": "success", "message": str(result)}
        except Exception as exc:
            logger.error("Tool %s failed: %s", name, exc, exc_info=True)
            return {
                "status": "error",
                "message": str(exc),
                "tool": name,
            }
