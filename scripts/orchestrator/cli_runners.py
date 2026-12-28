"""Subscription-CLI runners: Codex CLI and Devin CLI.

Both CLIs own their tool loop the same way the Copilot CLI does, so the
runners subclass :class:`CopilotRunner` and only replace the three
CLI-specific pieces: binary resolution, command line construction, and
stdout event parsing.

* ``codex_cli`` — ``codex exec <prompt> --json`` authenticated through the
  user's ChatGPT subscription (``codex login``). Distinct from the
  ``codex`` runtime, which speaks to the OpenAI Chat API with
  ``OPENAI_API_KEY`` and needs no subscription. Events arrive as JSONL;
  we read ``item.completed`` agent messages and ``turn.completed`` usage.
* ``devin`` — ``devin -p <prompt>`` authenticated through the user's
  Devin subscription (``devin auth``). Devin has no JSON event stream, so
  stdout is captured verbatim into the batch log and the audit result is
  recovered from the result file (or a ```json block in the final text),
  exactly like the Copilot fallback path.

Both CLIs must auto-approve tool calls inside a batch — an unattended
worker cannot answer prompts. Codex uses ``--sandbox workspace-write``
(shell commands may run, writes stay inside the working tree) and Devin
uses ``--permission-mode dangerous`` (its only mode that auto-approves
every tool non-interactively; ``autonomous`` still rejects the write
tool without a tty). Override via ``CODEX_CLI_SANDBOX`` /
``SPECA_DEVIN_PERMISSION_MODE`` if a deployment wants tighter control.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .copilot_runner import CopilotRunner

# Subscription CLIs throttle per-minute; retries must outlive the reset
# window (the CLIs report multi-minute resets). base ** attempt gives
# 8s/64s/512s with the default base of 8.
_CLI_RETRY_BACKOFF_BASE = float(os.environ.get("SPECA_CLI_RETRY_BACKOFF_BASE", "8"))
_CLI_MAX_RETRIES = int(os.environ.get("SPECA_CLI_MAX_RETRIES", "4"))


def _which(name: str) -> str | None:
    """Cross-platform ``shutil.which`` (also probes ``.cmd`` on Windows)."""

    found = shutil.which(name)
    if found is None and sys.platform == "win32":
        found = shutil.which(f"{name}.cmd")
    return found


class CodexCliRunner(CopilotRunner):
    """Drives ``codex exec --json`` as an audit batch worker.

    Auth lives in the codex CLI (ChatGPT sign-in via ``codex login``);
    ``OPENAI_API_KEY`` is not consulted — that env belongs to the
    API-key-based ``codex`` runtime.
    """

    RUNTIME_LABEL = "codex_cli"

    def __init__(self, *args: Any, model: str | None = None, **kwargs: Any):
        # Empty string blocks CopilotRunner's COPILOT_MODEL fallback — model
        # selection for this runtime is CODEX_CLI_MODEL only.
        super().__init__(
            *args,
            model=model or os.environ.get("CODEX_CLI_MODEL") or "",
            max_retries=_CLI_MAX_RETRIES,
            retry_backoff_base=_CLI_RETRY_BACKOFF_BASE,
            **kwargs,
        )

    def _resolve_bin(self) -> str | None:
        return _which("codex")

    def _build_cmd(self, bin_: str, prompt_content: str) -> list[str]:
        sandbox = os.environ.get("CODEX_CLI_SANDBOX", "workspace-write")
        cmd: list[str] = [
            bin_,
            "exec",
            prompt_content,
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            sandbox,
            "-C",
            self.config.workdir or str(Path.cwd()),
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        return cmd

    def _consume_event(self, raw: str, state: dict[str, Any]) -> None:
        """Update accumulator state from one ``codex exec --json`` line.

        Event taxonomy (codex-rs exec JsonEvent): ``thread.started``,
        ``turn.started``, ``item.{started,updated,completed}`` with
        ``item.type`` in ``{agent_message, command_execution,
        file_change, mcp_tool_call, reasoning, todo_list, web_search,
        error}``, ``turn.completed`` (carries ``usage``), ``turn.failed``
        and ``error``.
        """

        line = raw.strip()
        if not line:
            return
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            # Non-JSON noise (warnings, progress) still belongs in the log.
            return
        if not isinstance(payload, dict):
            return

        event_type = payload.get("type") or ""

        if event_type == "thread.started":
            sid = payload.get("thread_id")
            if isinstance(sid, str) and sid:
                state["session_id"] = sid
            return

        if event_type in ("item.started", "item.updated", "item.completed"):
            item = payload.get("item")
            if not isinstance(item, dict):
                return
            item_type = item.get("type") or ""
            if event_type == "item.completed" and item_type == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text:
                    state["assistant_text"] += text + "\n"
            elif item_type in (
                "command_execution",
                "file_change",
                "mcp_tool_call",
                "web_search",
            ):
                if event_type == "item.started":
                    state["tool_count"] += 1
            elif item_type == "error" and event_type == "item.completed":
                msg = item.get("message") or item.get("text") or "codex item error"
                state["error_message"] = str(msg)
            return

        if event_type in ("turn.failed", "error"):
            err = payload.get("error") or payload.get("message") or payload
            if isinstance(err, dict):
                err = err.get("message") or json.dumps(err)
            state["error_message"] = str(err)
            return

        if event_type == "turn.completed":
            usage = payload.get("usage") or {}
            if isinstance(usage, dict):
                state["input_tokens"] = int(
                    usage.get("input_tokens")
                    or usage.get("prompt_tokens")
                    or state["input_tokens"]
                )
                state["output_tokens"] = int(
                    usage.get("output_tokens")
                    or usage.get("completion_tokens")
                    or state["output_tokens"]
                )
            state["saw_complete"] = True
            return


class DevinRunner(CopilotRunner):
    """Drives ``devin -p`` as an audit batch worker.

    Devin's print mode emits plain text (no JSONL event stream), so the
    whole stdout is appended to ``assistant_text`` and the per-batch
    result is recovered from the result file the worker writes, with the
    ```json-block extraction of the Copilot runner as fallback.
    """

    RUNTIME_LABEL = "devin"

    def __init__(self, *args: Any, model: str | None = None, **kwargs: Any):
        super().__init__(
            *args,
            model=model or os.environ.get("SPECA_DEVIN_MODEL") or "",
            max_retries=_CLI_MAX_RETRIES,
            retry_backoff_base=_CLI_RETRY_BACKOFF_BASE,
            **kwargs,
        )
        self.permission_mode = os.environ.get(
            "SPECA_DEVIN_PERMISSION_MODE", "dangerous"
        )
        self.verbosity = os.environ.get("SPECA_DEVIN_VERBOSITY", "1")

    def _resolve_bin(self) -> str | None:
        return _which("devin")

    def _build_cmd(self, bin_: str, prompt_content: str) -> list[str]:
        cmd: list[str] = [
            bin_,
            "-p",
            prompt_content,
            "--verbosity",
            self.verbosity,
            "--respect-workspace-trust",
            "false",
            "--permission-mode",
            self.permission_mode,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        return cmd

    def _consume_event(self, raw: str, state: dict[str, Any]) -> None:
        """Accumulate stdout text; devin has no structured event stream."""

        state["assistant_text"] += raw
