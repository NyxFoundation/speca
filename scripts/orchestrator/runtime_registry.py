"""Runtime registry for the orchestrator CLI.

Resolves "runtime id" → "runner class" + an availability probe. Today
two runners are wired:

* ``claude`` (default) — ClaudeRunner. Production audit path; assumes
  stream-json + tool_use shape from the Anthropic claude CLI so the
  circuit breaker, cost tracker, and resume scanner all line up.
* ``api`` — APIRunner. Bare OpenRouter-style API client used for
  non-Claude models that speak the OpenAI chat-completions wire.

Additional wired runtimes:

* ``codex``   — OpenAI Chat API (APIRunner subclass, ``OPENAI_API_KEY``).
* ``codex_cli`` — OpenAI codex CLI (``codex exec --json``), ChatGPT-
  subscription auth; no API key needed (CodexCliRunner).
* ``devin``   — Devin CLI (``devin -p``), Devin-subscription auth
  (DevinRunner).
* ``gemini``  — Google Gemini via its OpenAI-compatible endpoint
  (APIRunner subclass, ``GEMINI_API_KEY``).
* ``ollama``  — Ollama HTTP (``/v1/chat/completions``, cloud or
  self-hosted; APIRunner subclass).
* ``copilot`` — GitHub Copilot agentic CLI (``copilot`` from
  ``@github/copilot``; CopilotRunner).
* ``claude_pty`` — the same Anthropic claude CLI, but driven through its
  *interactive* REPL under a pseudo-terminal instead of ``-p`` print mode
  (ClaudePtyRunner). Insurance against ``-p`` being paywalled out of
  subscription tiers (issue #80); never selected by default.
* ``hermes_moa`` — 3-model Mixture-of-Agents over the Hermes proxy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Literal


RuntimeId = Literal["claude", "api", "codex", "codex_cli", "devin", "gemini", "ollama", "copilot", "claude_pty", "hermes_moa"]


@dataclass(frozen=True)
class RuntimeAvailability:
    """Result of a runtime's availability probe."""

    runtime_id: str
    available: bool
    """``True`` when the runtime CAN be used right now (CLI on PATH +
    auth resolved, or HTTP endpoint reachable). ``False`` does NOT mean
    the runtime is broken — it means the user has to do something
    (install a CLI, log in, set an env var)."""
    implemented: bool
    """``True`` when the orchestrator can drive this runtime today.
    ``False`` for the four "registered but stubbed" runtimes — selecting
    them aborts with a helpful message instead of silently producing
    bogus PARTIALs."""
    notes: tuple[str, ...] = field(default_factory=tuple)
    """Operator-readable hints: what's missing, what to run to fix."""


@dataclass(frozen=True)
class RuntimeDescriptor:
    """One row in the registry."""

    runtime_id: RuntimeId
    summary: str
    """One-line description suitable for ``--list-runtimes`` output."""
    probe: Callable[[], RuntimeAvailability]
    """Closure that returns the current availability snapshot."""
    implemented: bool
    """Whether the orchestrator can actually drive this runtime now."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _which(name: str) -> str | None:
    """Cross-platform ``shutil.which`` that also checks ``.cmd``/``.exe`` on Windows."""

    found = shutil.which(name)
    if found is None and sys.platform == "win32":
        found = shutil.which(f"{name}.cmd") or shutil.which(f"{name}.exe")
    return found


_WIN_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

OLLAMA_DEFAULT_HOST = "https://ollama.com"


def is_ollama_cloud_host(host: str) -> bool:
    """True when ``host`` points at ollama cloud (ollama.com / subdomain).

    A plain substring test misfires on hosts like
    ``myollama.company.com`` (contains ``ollama.com`` as a substring) or
    ``https://example.com/?x=ollama.com``, so parse the hostname and
    compare label-wise. Kept in sync with ``isOllamaCloudHost`` in
    ``cli/src/lib/providers/registry.ts`` — an unparseable host counts as
    self-hosted on both sides (the runner will surface the real error).
    """

    from urllib.parse import urlparse

    raw = host.strip()
    if not raw:
        raw = OLLAMA_DEFAULT_HOST
    if raw.startswith("//"):
        # Scheme-relative ("//ollama.com"): prefix the scheme only.
        # Blindly prepending "http://" would yield "http:////..." which
        # urlparse reads as an empty netloc (while WHATWG URL collapses
        # the slashes) — the exact Node/Python divergence this guards.
        raw = f"http:{raw}"
    elif "://" not in raw:
        raw = f"http://{raw}"
    try:
        hostname = (urlparse(raw).hostname or "").lower()
    except ValueError:
        return False
    return hostname == "ollama.com" or hostname.endswith(".ollama.com")


def _run(cmd: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
    """Run a short probe command with timeout; return None on failure.

    Forces UTF-8 with replacement so a Windows host whose stdout encoding
    is cp932 doesn't blow up the probe when ``gh auth status`` (or any
    other CLI we shell out to) emits a stray byte the JP locale cannot
    decode.
    """

    try:
        return subprocess.run(  # noqa: S603 — argv resolved via shutil.which
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            creationflags=_WIN_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


def _probe_claude() -> RuntimeAvailability:
    claude = _which("claude")
    if claude is None:
        return RuntimeAvailability(
            runtime_id="claude",
            available=False,
            implemented=True,
            notes=(
                "claude CLI not found on PATH.",
                "Install via `npm install -g @anthropic-ai/claude-code`.",
            ),
        )
    # ``claude auth status --json`` returns even when logged out, so we
    # treat a 0-exit + non-empty stdout as "wire is healthy" and let
    # ClaudeRunner surface auth errors at run time.
    proc = _run([claude, "auth", "status", "--json"])
    if proc is None or proc.returncode != 0:
        return RuntimeAvailability(
            runtime_id="claude",
            available=True,  # CLI is there; auth may or may not be
            implemented=True,
            notes=("claude CLI present; run `claude auth login` if needed.",),
        )
    return RuntimeAvailability(
        runtime_id="claude",
        available=True,
        implemented=True,
        notes=("claude CLI ready.",),
    )


def _probe_api() -> RuntimeAvailability:
    has_key = bool(os.environ.get("API_RUNNER_API_KEY"))
    notes = (
        "API_RUNNER_BASE_URL: "
        f"{os.environ.get('API_RUNNER_BASE_URL', 'https://openrouter.ai/api/v1')}",
        f"API_RUNNER_MODEL: {os.environ.get('API_RUNNER_MODEL', 'deepseek/deepseek-r1')}",
        "Set API_RUNNER_API_KEY to authenticate." if not has_key else "Key present.",
    )
    return RuntimeAvailability(
        runtime_id="api",
        available=has_key,
        implemented=True,
        notes=notes,
    )


def _probe_codex() -> RuntimeAvailability:
    """Orchestrator codex path goes through CodexAPIRunner → OpenAI Chat API.

    We do NOT require the ``codex`` CLI to be installed; the orchestrator
    only needs ``OPENAI_API_KEY`` to authenticate against
    ``api.openai.com/v1``. The CLI is still useful for chat-side flows
    (see web/server/services/chat_runtime_codex.py) but is optional here.
    """

    has_key = bool(os.environ.get("OPENAI_API_KEY"))
    codex_cli = _which("codex")
    notes_list = [
        "Routes through CodexAPIRunner -> https://api.openai.com/v1 (OpenAI Chat API).",
        f"OPENAI_MODEL: {os.environ.get('OPENAI_MODEL', 'gpt-4o')}",
        "OPENAI_API_KEY is set." if has_key else "Set OPENAI_API_KEY to authenticate.",
    ]
    if codex_cli is not None:
        proc = _run([codex_cli, "login", "status"])
        logged_in = bool(
            proc
            and "logged in" in (proc.stdout or "").lower()
            and "not logged" not in (proc.stdout or "").lower()
        )
        notes_list.append(
            f"codex CLI on PATH ({'logged in' if logged_in else 'logged out'}) — only used by Web chat side."
        )
    return RuntimeAvailability(
        runtime_id="codex",
        available=has_key,
        implemented=True,
        notes=tuple(notes_list),
    )


def _probe_codex_cli() -> RuntimeAvailability:
    """Probe the subscription-based ``codex`` CLI (``codex exec --json``).

    Unlike the ``codex`` runtime (OpenAI Chat API + ``OPENAI_API_KEY``),
    this path authenticates through the user's ChatGPT subscription via
    ``codex login``. The orchestrator drives it through
    ``CodexCliRunner`` (cli_runners.py).
    """

    codex = _which("codex")
    if codex is None:
        return RuntimeAvailability(
            runtime_id="codex_cli",
            available=False,
            implemented=True,
            notes=(
                "codex CLI not found on PATH.",
                "Install from https://github.com/openai/codex, then run `codex login`.",
            ),
        )
    proc = _run([codex, "login", "status"])
    out = ((proc.stdout or "") + (proc.stderr or "")).lower() if proc else ""
    logged_in = "logged in" in out and "not logged" not in out
    return RuntimeAvailability(
        runtime_id="codex_cli",
        available=logged_in,
        implemented=True,
        notes=(
            "codex CLI on PATH.",
            "ChatGPT subscription auth via `codex login` (no OPENAI_API_KEY needed).",
            (
                "codex is logged in."
                if logged_in
                else "codex is NOT logged in — run `codex login` to use your ChatGPT plan."
            ),
            "Routes through CodexCliRunner (`codex exec --json`, sandbox=workspace-write). "
            "Set CODEX_CLI_MODEL / CODEX_CLI_SANDBOX to override.",
        ),
    )


def _probe_devin() -> RuntimeAvailability:
    """Probe the subscription-based ``devin`` CLI (``devin -p``).

    Auth lives in the Devin CLI credential file (``devin auth login``);
    the orchestrator drives ``devin -p <prompt> --permission-mode
    dangerous`` via ``DevinRunner`` (cli_runners.py).
    """

    devin = _which("devin")
    if devin is None:
        return RuntimeAvailability(
            runtime_id="devin",
            available=False,
            implemented=True,
            notes=(
                "devin CLI not found on PATH.",
                "Install the Devin CLI, then run `devin auth login`.",
            ),
        )
    proc = _run([devin, "auth", "status"], timeout=10.0)
    out = ((proc.stdout or "") + (proc.stderr or "")).lower() if proc else ""
    logged_in = "logged in" in out and "not logged" not in out
    return RuntimeAvailability(
        runtime_id="devin",
        available=logged_in,
        implemented=True,
        notes=(
            "devin CLI on PATH.",
            "Devin subscription auth via `devin auth login`.",
            (
                "devin is logged in."
                if logged_in
                else "devin is NOT logged in — run `devin auth login`."
            ),
            "Routes through DevinRunner (`devin -p`, permission-mode=dangerous "
            "by default — auto-approves all tools). Set SPECA_DEVIN_MODEL / "
            "SPECA_DEVIN_PERMISSION_MODE / SPECA_DEVIN_VERBOSITY to override.",
        ),
    )


def _probe_gemini() -> RuntimeAvailability:
    """Orchestrator gemini path uses Google's OpenAI compatibility layer.

    The optional ``gemini`` CLI is only used by Web chat; the orchestrator
    speaks directly to ``generativelanguage.googleapis.com``.
    """

    has_key = bool(os.environ.get("GEMINI_API_KEY"))
    gemini_cli = _which("gemini")
    notes_list = [
        "Routes through GeminiAPIRunner -> Google's OpenAI compatibility endpoint.",
        f"GEMINI_MODEL: {os.environ.get('GEMINI_MODEL', 'gemini-2.0-flash')}",
        "GEMINI_API_KEY is set." if has_key else "Set GEMINI_API_KEY to authenticate.",
    ]
    if gemini_cli is not None:
        notes_list.append("gemini CLI on PATH — only used by Web chat side.")
    return RuntimeAvailability(
        runtime_id="gemini",
        available=has_key,
        implemented=True,
        notes=tuple(notes_list),
    )


def _probe_ollama() -> RuntimeAvailability:
    """Orchestrator ollama path uses Ollama's OpenAI-compatible endpoint.

    Self-hosted (``http://localhost:11434``) does not need a key; cloud
    (``https://ollama.com``) does.
    """

    host = (os.environ.get("OLLAMA_HOST") or "").strip() or OLLAMA_DEFAULT_HOST
    cloud = is_ollama_cloud_host(host)
    has_key = bool(os.environ.get("OLLAMA_API_KEY"))
    return RuntimeAvailability(
        runtime_id="ollama",
        available=(not cloud) or has_key,
        implemented=True,
        notes=(
            "Routes through OllamaAPIRunner -> <OLLAMA_HOST>/v1/chat/completions.",
            f"OLLAMA_HOST: {host}",
            f"OLLAMA_MODEL: {os.environ.get('OLLAMA_MODEL', 'llama3.2')}",
            (
                "OLLAMA_API_KEY is set."
                if has_key
                else "Cloud host requires OLLAMA_API_KEY; self-hosted (localhost) does not."
            ),
        ),
    )


def _probe_copilot() -> RuntimeAvailability:
    """Probe the agentic ``copilot`` CLI (``@github/copilot``).

    Both Web chat and the orchestrator drive this CLI directly. The
    chat side spawns ``copilot -p --output-format json`` per turn
    (chat_runtime_copilot.py); the orchestrator side does the same
    via ``CopilotRunner`` (scripts/orchestrator/copilot_runner.py),
    which lets the CLI own its tool loop under ``--allow-all-tools``.
    """

    bin_ = _which("copilot")
    if bin_ is None:
        return RuntimeAvailability(
            runtime_id="copilot",
            available=False,
            implemented=True,
            notes=(
                "copilot CLI not found on PATH.",
                "Install via `npm install -g @github/copilot`, then run "
                "`copilot` once interactively to OAuth into GitHub.",
            ),
        )
    return RuntimeAvailability(
        runtime_id="copilot",
        available=True,
        implemented=True,
        notes=(
            "copilot CLI on PATH.",
            "Copilot subscription required.",
            "Routes through CopilotRunner (subprocess + JSONL events). "
            "Set COPILOT_MODEL to override the CLI's default model.",
        ),
    )


def _probe_claude_pty() -> RuntimeAvailability:
    """Probe the interactive-REPL-under-pty transport (issue #80).

    Availability = the claude CLI is on PATH AND the platform can provide
    a real pty (POSIX stdlib; Windows only with the optional pywinpty
    package — we never fake a pty with pipes).
    """

    from .claude_pty_runner import pty_supported

    base_notes = (
        "Insurance transport: drives the interactive claude REPL through a "
        "pty instead of `-p` print mode (issue #80).",
        "OFF by default — select with ORCHESTRATOR_RUNNER=claude_pty or "
        "--runtime claude_pty. Concurrency is clamped to 1 (one REPL, one "
        "batch at a time).",
        "No token-usage/cost telemetry in interactive mode; budget guard "
        "cannot fire from this runner.",
    )
    claude = _which("claude")
    if claude is None:
        return RuntimeAvailability(
            runtime_id="claude_pty",
            available=False,
            implemented=True,
            notes=base_notes
            + (
                "claude CLI not found on PATH.",
                "Install via `npm install -g @anthropic-ai/claude-code`.",
            ),
        )
    supported, reason = pty_supported()
    return RuntimeAvailability(
        runtime_id="claude_pty",
        available=supported,
        implemented=True,
        notes=base_notes + (reason,),
    )



def _probe_hermes_moa() -> RuntimeAvailability:
    """Mixture-of-Agents over the Hermes agent's OpenAI-compatible proxy.

    Available when the ``hermes`` CLI is on PATH (it owns the provider
    credential pool + proxy). The 3 ollama-cloud members are reached via the
    proxy url; auth lives in Hermes, not speca.
    """
    import os as _os
    hermes = _which("hermes")
    from .hermes_moa_runner import resolve_models, DEFAULT_PROXY_URL
    return RuntimeAvailability(
        runtime_id="hermes_moa",
        available=bool(hermes),
        implemented=True,
        notes=(
            "MoA (union+cross-verify) over 3 models via `hermes proxy` -> ollama-cloud.",
            f"models: {', '.join(resolve_models())}",
            f"proxy: {_os.environ.get('SPECA_HERMES_PROXY_URL', DEFAULT_PROXY_URL)}",
            ("hermes CLI found." if hermes else "hermes CLI not on PATH — run `hermes proxy` first."),
        ),
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


REGISTRY: dict[str, RuntimeDescriptor] = {
    "claude": RuntimeDescriptor(
        runtime_id="claude",
        summary="Anthropic claude CLI (stream-json). Production audit path.",
        probe=_probe_claude,
        implemented=True,
    ),
    "api": RuntimeDescriptor(
        runtime_id="api",
        summary="OpenRouter-style HTTP (OPENAI_API_KEY-compatible). Non-Claude models.",
        probe=_probe_api,
        implemented=True,
    ),
    "codex": RuntimeDescriptor(
        runtime_id="codex",
        summary="OpenAI Chat API (codex CLI authenticates against this). Tool-calling enabled.",
        probe=_probe_codex,
        implemented=True,
    ),
    "codex_cli": RuntimeDescriptor(
        runtime_id="codex_cli",
        summary="OpenAI codex CLI (`codex exec --json`). ChatGPT-subscription auth — no API key needed.",
        probe=_probe_codex_cli,
        implemented=True,
    ),
    "devin": RuntimeDescriptor(
        runtime_id="devin",
        summary="Devin CLI (`devin -p`). Devin-subscription auth; auto-approves tools via --permission-mode.",
        probe=_probe_devin,
        implemented=True,
    ),
    "gemini": RuntimeDescriptor(
        runtime_id="gemini",
        summary="Google Gemini via its OpenAI compatibility endpoint. Tool-calling enabled.",
        probe=_probe_gemini,
        implemented=True,
    ),
    "ollama": RuntimeDescriptor(
        runtime_id="ollama",
        summary="Ollama via /v1/chat/completions (cloud or self-hosted). Tool-calling enabled.",
        probe=_probe_ollama,
        implemented=True,
    ),
    "copilot": RuntimeDescriptor(
        runtime_id="copilot",
        summary="GitHub Copilot agentic CLI (`copilot -p --output-format json --allow-all-tools`). Tool-calling owned by the CLI.",
        probe=_probe_copilot,
        implemented=True,
    ),
    "hermes_moa": RuntimeDescriptor(
        runtime_id="hermes_moa",
        summary="Mixture-of-Agents: 3 ollama-cloud models via Hermes proxy, recall-first union+cross-verify (speca#88 a/b/c-3).",
        probe=_probe_hermes_moa,
        implemented=True,
    ),
    "claude_pty": RuntimeDescriptor(
        runtime_id="claude_pty",
        summary="Anthropic claude CLI, interactive REPL under a pty. Insurance path for `-p` paywall (issue #80); OFF by default.",
        probe=_probe_claude_pty,
        implemented=True,
    ),
}


def all_runtime_ids() -> tuple[str, ...]:
    return tuple(REGISTRY.keys())


def get(runtime_id: str) -> RuntimeDescriptor:
    """Return the descriptor for ``runtime_id`` or raise ``ValueError``."""

    descr = REGISTRY.get(runtime_id)
    if descr is None:
        raise ValueError(
            f"unknown runtime id: {runtime_id!r}. "
            f"Known: {', '.join(all_runtime_ids())}."
        )
    return descr


def probe(runtime_id: str) -> RuntimeAvailability:
    """Return availability for ``runtime_id`` (CLI present, auth, …)."""

    return get(runtime_id).probe()


def list_runtimes() -> list[dict[str, Any]]:
    """Return a JSON-friendly snapshot of every registered runtime."""

    out: list[dict[str, Any]] = []
    for runtime_id, descr in REGISTRY.items():
        avail = descr.probe()
        out.append(
            {
                "runtime_id": runtime_id,
                "summary": descr.summary,
                "implemented": descr.implemented,
                "available": avail.available,
                "notes": list(avail.notes),
            }
        )
    return out


def resolve_active() -> str:
    """Return the currently-selected runtime id from the environment.

    The orchestrator's :mod:`base` reads ``ORCHESTRATOR_RUNNER`` directly;
    this helper centralises the default + validation so we never
    silently fall back to ``claude`` on a typo'd env var.
    """

    raw = os.environ.get("ORCHESTRATOR_RUNNER", "claude").strip()
    if raw == "":
        return "claude"
    if raw not in REGISTRY:
        # Don't raise — keep the boot path tolerant; just warn loudly so
        # the user notices.
        import warnings

        warnings.warn(
            f"ORCHESTRATOR_RUNNER={raw!r} is not a known runtime "
            f"(known: {', '.join(all_runtime_ids())}). Falling back to 'claude'.",
            stacklevel=2,
        )
        return "claude"
    return raw
