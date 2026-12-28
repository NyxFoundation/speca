"""Tests for the subscription-CLI runners (``codex_cli`` / ``devin``).

Both subclass ``CopilotRunner``; these tests cover the pieces they
override — binary resolution, command line construction, and stdout
event parsing — plus their runtime-registry wiring.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from orchestrator import runtime_registry as rr
from orchestrator.cli_runners import CodexCliRunner, DevinRunner
from orchestrator.config import get_phase_config


def _runner(cls, **kwargs):
    config = get_phase_config("03")
    return cls(config, asyncio.Semaphore(1), **kwargs)


def _fresh_state() -> dict:
    return {
        "assistant_text": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "error_message": None,
        "session_id": None,
        "tool_count": 0,
        "saw_complete": False,
    }


# ---------------------------------------------------------------------------
# CodexCliRunner
# ---------------------------------------------------------------------------


class TestCodexCliRunner:
    def test_model_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CODEX_CLI_MODEL", "gpt-5.2")
        assert _runner(CodexCliRunner).model == "gpt-5.2"

    def test_copilot_model_does_not_leak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CODEX_CLI_MODEL", raising=False)
        monkeypatch.setenv("COPILOT_MODEL", "should-not-apply")
        runner = _runner(CodexCliRunner)
        assert runner.model == ""
        cmd = runner._build_cmd("codex", "PROMPT")
        assert "--model" not in cmd

    def test_build_cmd_base_args(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CODEX_CLI_SANDBOX", raising=False)
        cmd = _runner(CodexCliRunner)._build_cmd("/usr/bin/codex", "PROMPT")
        assert cmd[:3] == ["/usr/bin/codex", "exec", "PROMPT"]
        assert "--json" in cmd
        assert "--skip-git-repo-check" in cmd
        i = cmd.index("--sandbox")
        assert cmd[i + 1] == "workspace-write"
        i = cmd.index("-C")
        assert cmd[i + 1]  # working dir is passed

    def test_sandbox_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CODEX_CLI_SANDBOX", "read-only")
        cmd = _runner(CodexCliRunner)._build_cmd("codex", "PROMPT")
        assert cmd[cmd.index("--sandbox") + 1] == "read-only"

    def test_model_flag(self) -> None:
        runner = _runner(CodexCliRunner, model="gpt-5.2")
        cmd = runner._build_cmd("codex", "PROMPT")
        assert cmd[cmd.index("--model") + 1] == "gpt-5.2"

    def test_event_thread_started(self) -> None:
        runner = _runner(CodexCliRunner)
        state = _fresh_state()
        runner._consume_event(
            json.dumps({"type": "thread.started", "thread_id": "t-1"}), state
        )
        assert state["session_id"] == "t-1"

    def test_event_agent_message_and_tools(self) -> None:
        runner = _runner(CodexCliRunner)
        state = _fresh_state()
        runner._consume_event(
            json.dumps(
                {"type": "item.started", "item": {"type": "command_execution"}}
            ),
            state,
        )
        runner._consume_event(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "verdict"},
                }
            ),
            state,
        )
        assert state["tool_count"] == 1
        assert "verdict" in state["assistant_text"]

    def test_event_turn_completed_usage(self) -> None:
        runner = _runner(CodexCliRunner)
        state = _fresh_state()
        runner._consume_event(
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                }
            ),
            state,
        )
        assert state["input_tokens"] == 10
        assert state["output_tokens"] == 4
        assert state["saw_complete"] is True

    def test_event_turn_failed(self) -> None:
        runner = _runner(CodexCliRunner)
        state = _fresh_state()
        runner._consume_event(
            json.dumps({"type": "turn.failed", "error": {"message": "boom"}}),
            state,
        )
        assert state["error_message"] == "boom"

    def test_ignores_non_json(self) -> None:
        runner = _runner(CodexCliRunner)
        state = _fresh_state()
        runner._consume_event("plain noise\n", state)
        assert state == _fresh_state()


# ---------------------------------------------------------------------------
# DevinRunner
# ---------------------------------------------------------------------------


class TestDevinRunner:
    def test_model_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPECA_DEVIN_MODEL", "swe-2")
        assert _runner(DevinRunner).model == "swe-2"

    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SPECA_DEVIN_PERMISSION_MODE", raising=False)
        monkeypatch.delenv("SPECA_DEVIN_VERBOSITY", raising=False)
        runner = _runner(DevinRunner)
        cmd = runner._build_cmd("/usr/bin/devin", "PROMPT")
        assert cmd[:3] == ["/usr/bin/devin", "-p", "PROMPT"]
        assert cmd[cmd.index("--permission-mode") + 1] == "dangerous"
        assert cmd[cmd.index("--respect-workspace-trust") + 1] == "false"
        assert cmd[cmd.index("--verbosity") + 1] == "1"
        assert "--model" not in cmd

    def test_permission_mode_env_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SPECA_DEVIN_PERMISSION_MODE", "smart")
        cmd = _runner(DevinRunner)._build_cmd("devin", "PROMPT")
        assert cmd[cmd.index("--permission-mode") + 1] == "smart"

    def test_stdout_accumulates(self) -> None:
        runner = _runner(DevinRunner)
        state = _fresh_state()
        runner._consume_event("line one\n", state)
        runner._consume_event("line two\n", state)
        assert state["assistant_text"] == "line one\nline two\n"


# ---------------------------------------------------------------------------
# Registry wiring
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_runtimes_registered(self) -> None:
        ids = rr.all_runtime_ids()
        assert "codex_cli" in ids
        assert "devin" in ids

    def test_descriptors_implemented(self) -> None:
        for rid in ("codex_cli", "devin"):
            descr = rr.get(rid)
            assert descr.implemented is True
            assert callable(descr.probe)

    def test_probes_return_shape(self) -> None:
        # Probes shell out to real CLIs; assert shape, not availability.
        for rid in ("codex_cli", "devin"):
            result = rr.probe(rid)
            assert result.runtime_id == rid
            assert isinstance(result.available, bool)
            assert isinstance(result.notes, tuple)
