"""BoardChatBinding realizing `ChatBinding` for interactive Board Threads (#60, #61, #62).

Persists per-thread message history and resumable `claude` session_id atomically
on disk, enforces `--disallowed-tools Edit,Write,NotebookEdit` on every CLI
invocation, guards concurrent turns with a non-blocking per-thread busy lock
(`ThreadBusyError` -> HTTP 409), supports thread Reset, triggers an optional
post-turn Board refresh callback, streams live events via an injectable CLI
runner, and spends zero LLM tokens when idle.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Iterator

from server.core.chat_policy import (
    ALLOWED_CHAT_TOOLS,
    ChatPolicy,
    DISALLOWED_CHAT_TOOLS,
    ThreadBusyError,
)
from server.core.verbs import (
    BoardState,
    BoardThread,
    ChatMessage,
    ChatStreamEvent,
    ThreadContext,
)


CliStreamRunner = Callable[[list[str], Path | None], Iterator[str]]
BoardStateProvider = Callable[[], BoardState | None]
TurnCompleteHook = Callable[[str], Any]


def default_claude_stream_runner(cmd: list[str], cwd: Path | None) -> Iterator[str]:
    """Run `claude -p ... --output-format stream-json` and yield stdout lines as they arrive."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None
    try:
        for line in proc.stdout:
            yield line
        proc.wait()
        if proc.returncode != 0:
            err_text = proc.stderr.read().strip() or f"claude exited with code {proc.returncode}"
            raise RuntimeError(err_text)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc.stdout.close()
        proc.stderr.close()


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _thread_filename(valid_key: str) -> str:
    # `:` is replaced with `__` so filenames are portable across macOS/Linux/Windows
    return valid_key.replace(":", "__") + ".json"


def _parse_stream_line(raw_line: str) -> tuple[str | None, list[ChatStreamEvent]]:
    """Parse one stdout line from `claude --output-format stream-json`.

    Returns `(session_id_if_found, events_to_emit)`.
    """
    line = raw_line.strip()
    if not line:
        return None, []
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None, [ChatStreamEvent(event="delta", data={"text": line})]

    if not isinstance(obj, dict):
        return None, []

    session_id = str(obj.get("session_id") or "").strip() or None
    ev_type = str(obj.get("type") or "")

    # Direct delta shape (useful for fakes and normalized streams)
    if ev_type == "delta":
        text = str(obj.get("text") or "")
        if text:
            return session_id, [ChatStreamEvent(event="delta", data={"text": text})]
        return session_id, []

    # Anthropic / Claude CLI streaming delta
    if ev_type == "content_block_delta":
        delta = obj.get("delta") or {}
        if isinstance(delta, dict) and delta.get("type") == "text_delta":
            text = str(delta.get("text") or "")
            if text:
                return session_id, [ChatStreamEvent(event="delta", data={"text": text})]
        return session_id, []

    # Claude CLI assistant message block
    if ev_type == "assistant":
        msg = obj.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        events: list[ChatStreamEvent] = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = str(block.get("text") or "")
                    if text:
                        events.append(
                            ChatStreamEvent(
                                event="delta",
                                data={"text": text, "block_boundary": True},
                            )
                        )
                elif btype == "tool_use":
                    events.append(
                        ChatStreamEvent(
                            event="tool",
                            data={"name": str(block.get("name") or "tool")},
                        )
                    )
        return session_id, events

    # Final result object (may carry text if not already streamed via deltas)
    if ev_type == "result":
        if obj.get("is_error"):
            err_msg = str(obj.get("result") or obj.get("error") or "Unknown error")
            return session_id, [ChatStreamEvent(event="error", data={"error": err_msg})]
        result_text = str(obj.get("result") or "")
        if result_text:
            return session_id, [ChatStreamEvent(event="result_text", data={"text": result_text})]
        return session_id, []

    return session_id, []


class BoardChatBinding:
    """Concrete `ChatBinding` storing Board Threads atomically on disk and streaming `claude -p`."""

    def __init__(
        self,
        *,
        threads_dir: Path,
        workdir: Path | None = None,
        claude_bin: str = "claude",
        cli_runner: CliStreamRunner = default_claude_stream_runner,
        board_state_provider: BoardStateProvider | None = None,
        on_turn_complete: TurnCompleteHook | None = None,
    ) -> None:
        self.threads_dir = threads_dir.resolve()
        self.workdir = workdir.resolve() if workdir is not None else None
        self.claude_bin = claude_bin
        self._cli_runner = cli_runner
        self._board_state_provider = board_state_provider
        self._on_turn_complete = on_turn_complete
        self._locks_guard = threading.Lock()
        self._thread_locks: dict[str, threading.Lock] = {}

    def _get_lock(self, valid_key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._thread_locks.get(valid_key)
            if lock is None:
                lock = threading.Lock()
                self._thread_locks[valid_key] = lock
            return lock

    def _acquire_nonblocking(self, valid_key: str) -> threading.Lock:
        lock = self._get_lock(valid_key)
        if not lock.acquire(blocking=False):
            raise ThreadBusyError("Thread is currently busy")
        return lock

    def is_busy(self, key: str) -> bool:
        valid_key = ChatPolicy.validate_thread_key(key)
        with self._locks_guard:
            lock = self._thread_locks.get(valid_key)
            return bool(lock is not None and lock.locked())

    def _thread_path(self, valid_key: str) -> Path:
        path = (self.threads_dir / _thread_filename(valid_key)).resolve()
        if path.parent != self.threads_dir:
            raise ValueError(f"Thread storage path escapes threads_dir: {valid_key!r}")
        return path

    def _load_raw(self, valid_key: str) -> dict[str, Any]:
        path = self._thread_path(valid_key)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                pass
        return {"key": valid_key, "session_id": "", "updated_at": "", "messages": []}

    def _save_raw(self, valid_key: str, data: dict[str, Any]) -> None:
        self.threads_dir.mkdir(parents=True, exist_ok=True)
        path = self._thread_path(valid_key)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)

    def _get_board_state(self) -> BoardState | None:
        if self._board_state_provider is None:
            return None
        try:
            return self._board_state_provider()
        except Exception:
            return None

    def _build_cli_command(
        self,
        *,
        prompt: str,
        context: ThreadContext,
        session_id: str,
    ) -> list[str]:
        disallowed = ",".join(context.disallowed_tools or DISALLOWED_CHAT_TOOLS)
        cmd = [
            self.claude_bin,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--allowed-tools",
            ",".join(ALLOWED_CHAT_TOOLS),
            "--disallowed-tools",
            disallowed,
        ]
        if session_id:
            cmd.extend(["--resume", session_id])
        if context.system_context:
            cmd.extend(["--append-system-prompt", context.system_context])
        return cmd

    def _invoke_turn_complete(self, valid_key: str) -> None:
        if self._on_turn_complete is None:
            return
        try:
            self._on_turn_complete(valid_key)
        except Exception:
            # Post-turn Board refresh failures must degrade gracefully without crashing the turn
            return

    def get_thread(self, key: str) -> BoardThread:
        """Return persisted thread history and quick-action chips (zero LLM tokens)."""
        valid_key = ChatPolicy.validate_thread_key(key)
        raw = self._load_raw(valid_key)
        ctx = ChatPolicy.build_thread_context(valid_key, self._get_board_state())
        messages = tuple(
            ChatMessage(
                role=str(m.get("role") or "assistant"),
                text=str(m.get("text") or ""),
                timestamp=str(m.get("timestamp") or ""),
            )
            for m in (raw.get("messages") or [])
            if isinstance(m, dict)
        )
        return BoardThread(
            key=valid_key,
            title=ctx.title,
            session_id=str(raw.get("session_id") or ""),
            messages=messages,
            chips=ctx.chips,
            busy=self.is_busy(valid_key),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def send_message(self, key: str, text: str) -> Iterator[ChatStreamEvent]:
        """Validate inputs and acquire per-thread busy lock synchronously, then stream a turn."""
        valid_key = ChatPolicy.validate_thread_key(key)
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Message text must be non-empty")

        lock = self._acquire_nonblocking(valid_key)
        try:
            raw = self._load_raw(valid_key)
            prior_session_id = str(raw.get("session_id") or "")
            ctx = ChatPolicy.build_thread_context(valid_key, self._get_board_state())
            cmd = self._build_cli_command(
                prompt=cleaned,
                context=ctx,
                session_id=prior_session_id,
            )
        except Exception:
            lock.release()
            raise

        def _stream() -> Iterator[ChatStreamEvent]:
            user_ts = _utc_now_iso()
            session_id = prior_session_id
            reply_chunks: list[str] = []
            fallback_result_text = ""

            try:
                try:
                    for line in self._cli_runner(cmd, self.workdir):
                        found_sid, events = _parse_stream_line(line)
                        if found_sid:
                            session_id = found_sid
                        for ev in events:
                            if ev.event == "result_text":
                                fallback_result_text = str(ev.data.get("text") or "")
                                continue
                            if ev.event == "delta":
                                chunk = str(ev.data.get("text") or "")
                                if (
                                    ev.data.get("block_boundary")
                                    and reply_chunks
                                    and not reply_chunks[-1].endswith(("\n", " "))
                                    and not chunk.startswith(("\n", " "))
                                ):
                                    chunk = "\n\n" + chunk
                                    ev = ChatStreamEvent(event="delta", data={"text": chunk})
                                reply_chunks.append(chunk)
                            yield ev
                except Exception as exc:
                    yield ChatStreamEvent(event="error", data={"error": str(exc)})
                    return

                if not reply_chunks and fallback_result_text:
                    reply_chunks.append(fallback_result_text)
                    yield ChatStreamEvent(event="delta", data={"text": fallback_result_text})

                assistant_text = "".join(reply_chunks)
                assistant_ts = _utc_now_iso()

                existing_msgs = list(raw.get("messages") or [])
                existing_msgs.append({"role": "user", "text": cleaned, "timestamp": user_ts})
                existing_msgs.append({"role": "assistant", "text": assistant_text, "timestamp": assistant_ts})
                next_data = {
                    "key": valid_key,
                    "session_id": session_id,
                    "updated_at": assistant_ts,
                    "messages": existing_msgs,
                }
                self._save_raw(valid_key, next_data)
                self._invoke_turn_complete(valid_key)

                yield ChatStreamEvent(
                    event="done",
                    data={
                        "key": valid_key,
                        "session_id": session_id,
                        "refresh_board": True,
                        "message": {
                            "role": "assistant",
                            "text": assistant_text,
                            "timestamp": assistant_ts,
                        },
                    },
                )
            finally:
                lock.release()

        return _stream()

    def reset_thread(self, key: str) -> None:
        """Clear persisted history and session_id for the given Board Thread (refuses if busy)."""
        valid_key = ChatPolicy.validate_thread_key(key)
        lock = self._acquire_nonblocking(valid_key)
        try:
            self._save_raw(
                valid_key,
                {
                    "key": valid_key,
                    "session_id": "",
                    "updated_at": _utc_now_iso(),
                    "messages": [],
                },
            )
        finally:
            lock.release()
