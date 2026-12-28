"""
Base Orchestrator Module

Provides the abstract base class for all phase orchestrators.
"""

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from tqdm import tqdm

from .archiver import Archiver
from .api_runner import APIRunner
from .batch import BatchStrategy, CountBasedBatch, TokenBasedBatch
from .collector import ResultCollector
from .config import PhaseConfig, get_phase_config
from .paths import get_output_root
from .queue import QueueManager
from .resume import ResumeManager
from .runner import BudgetExceeded, CircuitBreaker, CircuitBreakerTripped, ClaudeRunner
from .watchdog import CostTracker


class PhaseAbortError(Exception):
    """Raised when a phase must abort (replaces sys.exit calls)."""
    pass
from .schemas import (
    Phase01aState,
    Phase01bPartial,
    Phase01ePartial,
    Phase02cPartial,
    Phase03Partial,
    Phase04Partial,
    AuditMapItem,
    Severity,
    validate_audit_map_item,
    validate_subgraph,
    validate_property,
    validate_reviewed_item,
)


# ---------------------------------------------------------------------------
# Helper: log Pydantic validation warnings
# ---------------------------------------------------------------------------

def _log_validation_warning(
    filepath: str,
    ve: ValidationError,
    *,
    prefix: str = "",
) -> None:
    """Print structured Pydantic validation warnings to stderr."""
    label = f"{prefix} " if prefix else ""
    print(
        f"⚠️  {label}Schema validation warning for {filepath}: "
        f"{ve.error_count()} error(s)",
        file=sys.stderr,
    )
    for err in ve.errors():
        print(f"    {err['loc']}: {err['msg']}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Helper: generate slug from text for meaningful IDs
# ---------------------------------------------------------------------------

_SLUG_ABBREVS = {
    "transaction": "txn", "p2p": "p2p", "engine api": "engapi",
    "consensus": "cons", "validator": "val", "attestation": "attest",
    "beacon": "beacon", "execution": "exec", "block": "blk",
    "state": "state", "sync": "sync", "gossip": "gossip",
    "networking": "net", "devp2p": "devp2p", "libp2p": "libp2p",
}


def generate_slug(text: str, max_len: int = 12) -> str:
    """Generate a short slug from descriptive text for use in IDs.

    Uses a known abbreviation map first, then falls back to
    alphanumeric slugification, and finally a hash if nothing remains.
    """
    lower = text.lower().strip()
    for phrase, abbrev in _SLUG_ABBREVS.items():
        if phrase in lower:
            return abbrev[:max_len]
    slug = re.sub(r'[^a-z0-9]+', '-', lower).strip('-')
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip('-')
    return slug or hashlib.sha256(text.encode()).hexdigest()[:8]


# ---------------------------------------------------------------------------
# Helper: path traversal guard for LLM-supplied file paths
# ---------------------------------------------------------------------------

def _is_safe_output_path(file_path: str) -> bool:
    """Check that *file_path* resolves to within the ``outputs/`` directory.

    LLM output JSON may contain ``file_path`` or ``subgraph_file`` fields
    that are subsequently opened.  This guard prevents path-traversal attacks
    (e.g. ``../../../../etc/passwd``) by ensuring the resolved path stays
    inside the ``outputs/`` directory relative to the current working
    directory.

    Returns ``True`` when the path is safe, ``False`` otherwise.
    """
    try:
        outputs_dir = get_output_root().resolve()
        resolved = Path(file_path).resolve()
        return resolved.is_relative_to(outputs_dir)
    except (ValueError, OSError):
        return False


class BaseOrchestrator(ABC):
    """
    Abstract base class for phase orchestrators.
    
    Provides common functionality for:
    - Queue management
    - Batch creation
    - Parallel Claude execution
    - Result collection
    - **Circuit breaker** for anomaly detection and cost control
    - **Cost tracking** with automatic budget enforcement
    
    Subclasses can override specific methods for phase-specific behavior.
    """
    
    def __init__(
        self,
        phase_id: str,
        num_workers: int = 4,
        max_concurrent: int = 8,
        archiver: Archiver | None = None,
    ):
        self.config = get_phase_config(phase_id).model_copy()
        self.num_workers = max(1, num_workers)
        self.max_concurrent = max(1, max_concurrent)
        self.semaphore: asyncio.Semaphore | None = None
        self.archiver = archiver

        # Shared circuit breaker for all workers in this phase
        self.circuit_breaker = CircuitBreaker(self.config)

        # Cost tracker — shared across all workers
        self.cost_tracker: CostTracker | None = None
        if self.config.max_budget_usd > 0:
            self.cost_tracker = CostTracker(
                max_budget_usd=self.config.max_budget_usd,
            )

        # Components (runner is created lazily in run() after event loop starts)
        self.queue_manager = QueueManager(self.config)
        self.batch_strategy = self._create_batch_strategy()
        self.runner: ClaudeRunner | APIRunner | None = None
        self.collector = ResultCollector(self.config, archiver=archiver)
        self.resume_manager = ResumeManager(self.config)
        
        # State
        self.results: list[dict[str, Any]] = []
        self.failed_batches: list[tuple[int, int]] = []
        self._batch_counter = 0
        self._circuit_breaker_tripped = False
        self._budget_exceeded = False

        # {item_id -> {field: value}} index of deterministic passthrough
        # fields (config.passthrough_fields) built from the loaded input
        # items. See _build_passthrough_lookup / _apply_passthrough.
        self._passthrough_lookup: dict[str, dict[str, Any]] = {}
    
    def _create_batch_strategy(self) -> BatchStrategy:
        """Create the appropriate batch strategy based on config."""
        if self.config.batch_strategy == "token":
            return TokenBasedBatch(
                max_tokens=self.config.max_context_tokens,
                base_tokens=self.config.base_prompt_tokens,
            )
        else:
            return CountBasedBatch(
                max_size=self.config.max_batch_size,
            )
    
    async def run(self) -> None:
        """
        Main execution method.
        
        1. Load items from queue
        2. Apply early exit logic
        3. Create batches
        4. Execute batches in parallel
        5. Collect and save results
        6. Report circuit breaker / validation statistics
        """
        # Lazily create asyncio primitives now that the event loop is running
        self.semaphore = asyncio.Semaphore(self.max_concurrent)

        # Select runner via the runtime registry — see scripts/orchestrator/
        # runtime_registry.py for the supported ids. ``claude`` (default)
        # routes through ClaudeRunner (stream-json + MCP); ``api`` / ``codex``
        # / ``gemini`` / ``ollama`` all share APIRunner / its subclasses
        # because every one of them speaks OpenAI chat-completions wire +
        # function-calling. ``copilot`` spawns the agentic ``@github/copilot``
        # CLI in JSONL mode (CopilotRunner) — it owns its own tool loop via
        # ``--allow-all-tools`` so we just stream events and parse the
        # final result file. ``claude_pty`` drives the interactive claude
        # REPL through a pseudo-terminal (ClaudePtyRunner) — insurance for
        # the day ``-p`` print mode gets paywalled (issue #80); never the
        # default, and concurrency is clamped to 1 because one interactive
        # REPL cannot serve parallel batches.
        from . import runtime_registry
        from .api_runner import (
            APIRunner,
            CodexAPIRunner,
            GeminiAPIRunner,
            OllamaAPIRunner,
        )
        from .copilot_runner import CopilotRunner

        runner_type = runtime_registry.resolve_active()
        runner_kwargs = dict(
            config=self.config,
            semaphore=self.semaphore,
            circuit_breaker=self.circuit_breaker,
            cost_tracker=self.cost_tracker,
        )

        if runner_type == "api":
            self.runner = APIRunner(**runner_kwargs)
            print(
                f"  Runner: APIRunner ({os.environ.get('API_RUNNER_MODEL', 'deepseek/deepseek-r1')})"
            )
        elif runner_type == "codex":
            self.runner = CodexAPIRunner(**runner_kwargs)
            print(f"  Runner: CodexAPIRunner (model={self.runner.model})")
        elif runner_type == "gemini":
            self.runner = GeminiAPIRunner(**runner_kwargs)
            print(f"  Runner: GeminiAPIRunner (model={self.runner.model})")
        elif runner_type == "ollama":
            self.runner = OllamaAPIRunner(**runner_kwargs)
            print(
                f"  Runner: OllamaAPIRunner (host={self.runner.base_url}, model={self.runner.model})"
            )
        elif runner_type == "codex_cli":
            from .cli_runners import CodexCliRunner

            self.runner = CodexCliRunner(**runner_kwargs)
            model_label = self.runner.model or "(CLI default)"
            print(f"  Runner: CodexCliRunner (model={model_label})")
        elif runner_type == "devin":
            from .cli_runners import DevinRunner

            self.runner = DevinRunner(**runner_kwargs)
            model_label = self.runner.model or "(CLI default)"
            print(
                f"  Runner: DevinRunner (model={model_label}, "
                f"permission-mode={self.runner.permission_mode})"
            )
        elif runner_type == "copilot":
            self.runner = CopilotRunner(**runner_kwargs)
            model_label = self.runner.model or "(CLI default)"
            print(f"  Runner: CopilotRunner (model={model_label})")
        elif runner_type == "hermes_moa":
            from .hermes_moa_runner import HermesMoARunner

            self.runner = HermesMoARunner(**runner_kwargs)
            print(
                f"  Runner: HermesMoARunner (MoA, models={self.runner.model}, "
                "recall-first union+cross-verify)"
            )
        elif runner_type == "claude_pty":
            from .claude_pty_runner import ClaudePtyRunner

            if self.max_concurrent > 1:
                print(
                    f"  claude_pty: clamping concurrency {self.max_concurrent} -> 1 "
                    "(one interactive REPL per batch; parallel interactive "
                    "sessions against one subscription are not supported)"
                )
            self.semaphore = asyncio.Semaphore(1)
            self.runner = ClaudePtyRunner(
                self.config,
                self.semaphore,
                circuit_breaker=self.circuit_breaker,
                cost_tracker=self.cost_tracker,
                archiver=self.archiver,
            )
            print(
                "  Runner: ClaudePtyRunner (interactive REPL via pty — "
                "issue #80 insurance path; no cost telemetry)"
            )
        else:
            self.runner = ClaudeRunner(
                self.config,
                self.semaphore,
                circuit_breaker=self.circuit_breaker,
                cost_tracker=self.cost_tracker,
                archiver=self.archiver,
            )

        print(f"\n{'='*60}")
        print(f"Phase {self.config.phase_id}: {self.config.name}")
        print(f"{'='*60}")

        start_time = time.time()
        
        # Step 1: Load items
        all_items = self.load_items()
        print(f"Loaded {len(all_items)} items")

        # Index deterministic passthrough fields (e.g. lean provenance,
        # speca#88) before any filtering so every produced result — batch,
        # early-exit or disk-recovered — can be re-hydrated by ID.
        self._build_passthrough_lookup(all_items)

        if not all_items:
            print("No items to process. Exiting.")
            return

        # Step 1.5: Resume — skip already-processed items
        force_execute = os.environ.get("FORCE_EXECUTE", "") == "1"
        if force_execute:
            print("FORCE_EXECUTE=1: skipping resume filter")
        else:
            all_items, skipped = self.resume_manager.filter_remaining(all_items)
            if skipped:
                print(f"Resume: skipped {skipped} already-processed items, {len(all_items)} remaining")
            if not all_items:
                print("All items already processed. Nothing to do.")
                return

        # Step 2: Apply early exit logic
        early_exit_results, items_to_process = self.apply_early_exit(all_items)
        print(f"Early exit: {len(early_exit_results)} items")
        print(f"To process: {len(items_to_process)} items")

        # Persist early-exit results so resume sees them. Skip/pass-through
        # records are rebuilt from scratch by the builders, so re-attach the
        # passthrough provenance fields before saving.
        if early_exit_results:
            self._apply_passthrough(early_exit_results)
            # Reserve a dedicated batch slot: the first worker batch is also
            # (worker 0, batch 0), and if it completes within the same
            # second its PARTIAL filename collides with this one and
            # silently overwrites the early-exit records.
            early_exit_batch = self._batch_counter
            self._batch_counter += 1
            self.collector.save_partial(early_exit_results, 0, early_exit_batch)

        # Step 3: Enrich items (phase-specific)
        enriched_items = self.enrich_items(items_to_process)
        
        # Step 4: Create batches
        batches = self.batch_strategy.create_batches(enriched_items)
        print(f"Created {len(batches)} batches")
        
        # Step 5: Execute batches in parallel
        if batches:
            await self.execute_batches(batches)
        
        duration = time.time() - start_time
        total_results = len(early_exit_results) + len(self.results)

        # Step 6: Print statistics
        await self._print_run_statistics(duration, total_results)
        
        # Step 7: Report failures
        if self._budget_exceeded:
            print(
                f"\n\U0001f6d1 Phase {self.config.phase_id} ABORTED — budget exceeded "
                f"after {duration:.1f}s",
                file=sys.stderr,
            )
            print(f"   Saved results so far: {total_results}")
            raise PhaseAbortError(
                f"Phase {self.config.phase_id} ABORTED — budget exceeded after {duration:.1f}s"
            )

        if self._circuit_breaker_tripped:
            print(
                f"\n🛑 Phase {self.config.phase_id} ABORTED by circuit breaker "
                f"after {duration:.1f}s",
                file=sys.stderr,
            )
            print(f"   Saved results so far: {total_results}")
            raise PhaseAbortError(
                f"Phase {self.config.phase_id} ABORTED by circuit breaker after {duration:.1f}s"
            )

        if self.failed_batches:
            print(f"\n⚠️  {len(self.failed_batches)} batch(es) failed (successful results saved as partials)", file=sys.stderr)
            for worker_id, batch_index in self.failed_batches:
                print(f"  - Worker {worker_id}, Batch {batch_index}", file=sys.stderr)
            print(f"   Saved results: {total_results}")
            raise PhaseAbortError(
                f"Phase {self.config.phase_id}: {len(self.failed_batches)} batch(es) failed"
            )
        
        print(f"\n✅ Phase {self.config.phase_id} completed in {duration:.1f}s")
        print(f"   Total results: {total_results}")

    async def _print_run_statistics(self, duration: float, total_results: int) -> None:
        """Print circuit breaker and validation statistics."""
        cb_stats = await self.circuit_breaker.get_stats()
        val_stats = self.collector.get_validation_summary()

        print(f"\n{'─'*40}")
        print(f"Run Statistics (Phase {self.config.phase_id})")
        print(f"{'─'*40}")
        print(f"  Duration:              {duration:.1f}s")
        print(f"  Total results:         {total_results}")
        print(f"  Batch successes:       {cb_stats['total_successes']}")
        print(f"  Batch failures:        {cb_stats['total_failures']}")
        print(f"  Total retries:         {cb_stats['total_retries']}")
        print(f"  Empty results:         {cb_stats['empty_results']}")
        print(f"  Validation warnings:   {val_stats['validation_warnings']}")
        print(f"  Validation errors:     {val_stats['validation_errors']}")

        # Cost statistics
        cost_stats = None
        if self.cost_tracker:
            cost_stats = self.cost_tracker.get_stats()
            print(f"  ---- Cost ----")
            print(f"  Input tokens:          {cost_stats['total_input_tokens']:,}")
            print(f"  Cache read tokens:     {cost_stats['total_cache_read_tokens']:,}")
            print(f"  Cache create tokens:   {cost_stats['total_cache_creation_tokens']:,}")
            print(f"  Output tokens:         {cost_stats['total_output_tokens']:,}")
            print(f"  Total turns:           {cost_stats['total_turns']:,}")
            print(f"  Estimated cost:        ${cost_stats['total_cost_usd']:.2f}")
            print(f"  Budget:                ${cost_stats['max_budget_usd']:.2f}")
            print(f"  Budget utilization:    {cost_stats['budget_utilization_pct']:.1f}%")
        _sep = '\u2500' * 40
        print(_sep)

        # Loud warning when the phase produced no successful batches but
        # still spent money. This usually means the worker prompt and the
        # result parser disagree on the output contract \u2014 see issue #24.
        spent = cost_stats["total_cost_usd"] if cost_stats else 0.0
        if cb_stats["total_successes"] == 0 and spent > 0:
            print(
                f"WARNING: Phase {self.config.phase_id} produced 0 batch successes despite ${spent:.2f} spent.\n"
                f"This usually means the worker prompt and the result parser disagree on the output contract.\n"
                f"See https://github.com/NyxFoundation/speca/issues/24 for context.",
                file=sys.stderr,
            )

        # Write to GitHub Step Summary if running in GitHub Actions
        self._write_github_step_summary(
            duration, total_results, cb_stats, val_stats, cost_stats,
        )

    def _write_github_step_summary(
        self,
        duration: float,
        total_results: int,
        cb_stats: dict[str, Any],
        val_stats: dict[str, Any],
        cost_stats: dict[str, Any] | None,
    ) -> None:
        """
        Write a Markdown summary to ``$GITHUB_STEP_SUMMARY``.

        This renders a rich table in the GitHub Actions "Summary" tab for
        each workflow run, making it easy to spot anomalies at a glance.
        If the environment variable is not set (i.e. running locally),
        this method is a no-op.
        """
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not summary_path:
            return

        # Determine status emoji
        if self._budget_exceeded:
            status = "\U0001f6d1 Budget Exceeded"
        elif self._circuit_breaker_tripped:
            status = "\U0001f6d1 Circuit Breaker Tripped"
        elif self.failed_batches:
            status = "\u26a0\ufe0f Partial Failure"
        else:
            status = "\u2705 Success"

        lines: list[str] = []
        lines.append(f"## Phase {self.config.phase_id}: {self.config.name}")
        lines.append("")
        lines.append(f"**Status:** {status}")
        lines.append("")

        # --- Execution summary table ---
        lines.append("### Execution Summary")
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("| :--- | ---: |")
        lines.append(f"| Duration | {duration:.1f}s |")
        lines.append(f"| Total results | {total_results} |")
        lines.append(f"| Batch successes | {cb_stats['total_successes']} |")
        lines.append(f"| Batch failures | {cb_stats['total_failures']} |")
        lines.append(f"| Total retries | {cb_stats['total_retries']} |")
        lines.append(f"| Empty results | {cb_stats['empty_results']} |")
        lines.append(f"| Validation warnings | {val_stats['validation_warnings']} |")
        lines.append(f"| Validation errors | {val_stats['validation_errors']} |")
        lines.append("")

        # --- Cost table (if available) ---
        if cost_stats:
            lines.append("### Cost Report")
            lines.append("")
            lines.append("| Metric | Value |")
            lines.append("| :--- | ---: |")
            lines.append(f"| Input tokens | {cost_stats.get('total_input_tokens', 0):,} |")
            lines.append(f"| Cache read tokens | {cost_stats.get('total_cache_read_tokens', 0):,} |")
            lines.append(f"| Cache creation tokens | {cost_stats.get('total_cache_creation_tokens', 0):,} |")
            lines.append(f"| Output tokens | {cost_stats.get('total_output_tokens', 0):,} |")
            lines.append(f"| Total turns | {cost_stats.get('total_turns', 0):,} |")
            lines.append(f"| Estimated cost | ${cost_stats.get('total_cost_usd', 0):.2f} |")
            lines.append(f"| Budget | ${cost_stats.get('max_budget_usd', 0):.2f} |")
            lines.append(f"| Budget utilization | {cost_stats.get('budget_utilization_pct', 0):.1f}% |")
            lines.append("")

            # Budget bar (visual indicator)
            pct = min(cost_stats['budget_utilization_pct'], 100.0)
            filled = int(pct / 5)  # 20 chars = 100%
            bar = '\u2588' * filled + '\u2591' * (20 - filled)
            if pct >= 80:
                lines.append(f"> \U0001f534 **Budget: [{bar}] {pct:.1f}%**")
            elif pct >= 50:
                lines.append(f"> \U0001f7e1 Budget: [{bar}] {pct:.1f}%")
            else:
                lines.append(f"> \U0001f7e2 Budget: [{bar}] {pct:.1f}%")
            lines.append("")

        # --- Failed batches detail ---
        if self.failed_batches:
            lines.append("### Failed Batches")
            lines.append("")
            lines.append("| Worker | Batch |")
            lines.append("| :---: | :---: |")
            for worker_id, batch_index in self.failed_batches:
                lines.append(f"| {worker_id} | {batch_index} |")
            lines.append("")

        md = "\n".join(lines)

        try:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(md)
                f.write("\n")
        except OSError as e:
            print(f"Warning: could not write to GITHUB_STEP_SUMMARY: {e}", file=sys.stderr)

    def load_items(self) -> list[dict[str, Any]]:
        """Load items from input sources. Override for custom loading logic."""
        return self.queue_manager.load_all_items()
    
    def apply_early_exit(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Apply early exit logic to items.
        
        Returns:
            Tuple of (early_exit_results, items_to_process)
        """
        if not self.config.early_exit_check:
            return [], items
        
        early_exit_results = []
        items_to_process = []
        
        for item in items:
            if self.config.early_exit_check(item):
                if self.config.early_exit_builder:
                    early_exit_results.append(self.config.early_exit_builder(item))
            else:
                items_to_process.append(item)
        
        return early_exit_results, items_to_process
    
    def enrich_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """
        Enrich items with additional context.
        Override in subclasses for phase-specific enrichment.
        """
        return items

    # ------------------------------------------------------------------
    # Additive passthrough fields (speca#88 / speca#92)
    # ------------------------------------------------------------------

    def _build_passthrough_lookup(self, items: list[dict[str, Any]]) -> None:
        """Index deterministic passthrough field values by input item ID.

        ``config.passthrough_fields`` names additive provenance fields
        (e.g. the lean provider's ``lean_status`` / ``lean_artifact`` /
        ``kurtosis_test``) that upstream phases attach to items but that
        workers never receive (``context_fields`` strips them) and
        therefore cannot echo. The orchestrator itself carries them across
        the phase: values indexed here are merged back into result records
        by :meth:`_apply_passthrough` before every save.
        """
        if not self.config.passthrough_fields:
            return
        id_field = self.config.item_id_field
        for item in items:
            if not isinstance(item, dict):
                continue
            key = item.get(id_field)
            if key is None or key == "":
                continue
            values = {
                field: item[field]
                for field in self.config.passthrough_fields
                if field in item
            }
            if values:
                self._passthrough_lookup[str(key)] = values

    def _apply_passthrough(
        self,
        results: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Attach indexed passthrough fields to result records by ID.

        Mutates *results* in place and returns it. Passthrough fields are
        trusted only when the upstream input item provided them: the
        deterministic upstream value always overwrites a same-named field
        in worker output, and a passthrough-named field with **no**
        upstream source is dropped — workers never receive these fields,
        so any value they emit under these names is fabricated.
        """
        if not self.config.passthrough_fields:
            return results
        result_id_field = self.config.effective_result_id_field
        for record in results:
            if not isinstance(record, dict):
                continue
            key = record.get(result_id_field)
            values: dict[str, Any] = {}
            if key is not None and key != "":
                values = self._passthrough_lookup.get(str(key), {})
            for field in self.config.passthrough_fields:
                if field in values:
                    record[field] = values[field]
                else:
                    record.pop(field, None)
        return results

    def _recover_partial_from_disk(
        self,
        worker_id: int,
        batch_index: int,
    ) -> list[dict[str, Any]]:
        """Recover a batch's partial result from on-disk artifacts.

        Called when the runner returns an empty list (typically because the
        worker wrote artifacts but failed to emit the expected JSON envelope
        on outer stdout). The default implementation returns an empty list;
        phase-specific subclasses override this hook to scan their working
        directory and reconstruct a result list compatible with
        ``ResultCollector.save_partial``.

        See https://github.com/NyxFoundation/speca/issues/24 for the
        Phase 01b motivating case.
        """
        return []
    
    async def execute_batches(self, batches: list[list[dict[str, Any]]]) -> None:
        """
        Execute all batches in parallel with progress tracking.

        Integrates circuit breaker: if ``CircuitBreakerTripped`` is raised by
        any worker, all remaining tasks are cancelled and partial results are
        preserved.
        """

        async def _run_with_meta(
            batch: list[dict[str, Any]],
            worker_id: int,
            batch_index: int,
        ) -> tuple[list[dict[str, Any]] | None, int, int, int]:
            """Wrap runner call to carry metadata through asyncio.as_completed."""
            try:
                result = await self.runner.run_batch(batch, worker_id, batch_index)
            except (CircuitBreakerTripped, BudgetExceeded):
                raise  # Propagate immediately with original traceback
            except Exception as e:
                raise RuntimeError(
                    f"W{worker_id}B{batch_index}: {e}"
                ) from e
            return result, worker_id, batch_index, len(batch)

        tasks: list[asyncio.Task] = []
        for batch in batches:
            worker_id = self._batch_counter % self.num_workers
            batch_index = self._batch_counter
            self._batch_counter += 1

            tasks.append(asyncio.create_task(
                _run_with_meta(batch, worker_id, batch_index)
            ))

        total_items = sum(len(b) for b in batches)

        with tqdm(total=total_items, desc=f"Processing {self.config.name}", unit="item") as pbar:
            for coro in asyncio.as_completed(tasks):
                batch_size = 0
                try:
                    result, worker_id, batch_index, batch_size = await coro
                    if result is None:
                        self.failed_batches.append((worker_id, batch_index))
                    else:
                        # Re-attach deterministic passthrough fields the
                        # worker never saw (speca#88 lean provenance).
                        self._apply_passthrough(result)
                        self.results.extend(result)
                        if result:
                            self.collector.save_partial(result, worker_id, batch_index)
                        else:
                            recovered = self._apply_passthrough(
                                self._recover_partial_from_disk(worker_id, batch_index)
                            )
                            if recovered:
                                print(
                                    f"[W{worker_id}] Batch {batch_index}: recovered {len(recovered)} item(s) from disk after empty stdout result",
                                    file=sys.stderr,
                                )
                                self.results.extend(recovered)
                                self.collector.save_partial(recovered, worker_id, batch_index)
                except CircuitBreakerTripped as cb:
                    self._circuit_breaker_tripped = True
                    print(
                        f"\n\U0001f6d1 Circuit breaker tripped: {cb.reason}",
                        file=sys.stderr,
                    )
                    print(
                        f"   Stats: {cb.stats}",
                        file=sys.stderr,
                    )
                    # Cancel all remaining tasks
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    break
                except BudgetExceeded as be:
                    self._budget_exceeded = True
                    print(
                        f"\n\U0001f4b8 Budget exceeded: {be}",
                        file=sys.stderr,
                    )
                    print(
                        f"   Stats: {be.stats}",
                        file=sys.stderr,
                    )
                    # Cancel all remaining tasks
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    break
                except Exception as e:
                    print(f"Task failed with error: {e}", file=sys.stderr)
                    # Extract worker/batch from RuntimeError message (W{id}B{idx}: ...)
                    _m = re.match(r"W(\d+)B(\d+):", str(e))
                    if _m:
                        self.failed_batches.append((int(_m.group(1)), int(_m.group(2))))
                    else:
                        self.failed_batches.append((0, 0))
                finally:
                    pbar.update(batch_size)

        # Wait for cancelled tasks to finish cleanup (subprocess kill etc.)
        # Without this, orphan Claude CLI processes keep running after exit.
        pending = [t for t in tasks if not t.done()]
        if pending:
            print(
                f"Waiting for {len(pending)} task(s) to shut down...",
                file=sys.stderr,
            )
            await asyncio.gather(*pending, return_exceptions=True)
    


class Phase01Orchestrator(BaseOrchestrator):
    """Orchestrator for Phase 01 (Specification Analysis) sub-phases."""

    def load_items(self) -> list[dict[str, Any]]:
        """
        Load items for Phase 01 with Pydantic validation at phase boundaries.

        - 01a: Returns a single seed item (no input file).
        - 01b: Loads discovered specs from 01a_STATE.json with validation.
        - 01e: Loads trust model outputs with validation.
        - Others: Standard queue loading.
        """
        if self.config.phase_id == "01a":
            return [{"id": "seed", "source": "manual"}]

        if self.config.phase_id == "01b":
            return self._load_01b_items()

        if self.config.phase_id == "01e":
            return self._load_01e_items()

        return super().load_items()

    # -- Phase 01b: load discovered specs from 01a output ----------------

    def _load_01b_items(self) -> list[dict[str, Any]]:
        """Load discovered specs from 01a_STATE.json with Pydantic validation."""
        import glob as glob_mod
        from .config import resolve_pattern

        items: list[dict[str, Any]] = []
        for pattern in self.config.input_patterns:
            for filepath in sorted(glob_mod.glob(resolve_pattern(pattern))):
                try:
                    with open(filepath, encoding="utf-8") as f:
                        data = json.load(f)

                    # Validate 01a output structure
                    try:
                        state = Phase01aState.model_validate(data)
                        print(
                            f"  ✓ {filepath}: {len(state.found_specs)} specs validated"
                        )
                    except ValidationError as ve:
                        _log_validation_warning(filepath, ve, prefix="01a→01b")
                        # Fall through to raw parsing

                    for spec in data.get("found_specs", []):
                        if isinstance(spec, dict) and spec.get("url"):
                            items.append(spec)
                except Exception as e:
                    print(
                        f"Warning: Failed to load {filepath}: {e}",
                        file=sys.stderr,
                    )
        return items

    # -- Phase 01e: load subgraph files for property generation -----------

    def _load_01e_items(self) -> list[dict[str, Any]]:
        """Load subgraph files for property generation with Pydantic validation."""
        import glob as glob_mod
        from .config import resolve_pattern

        items: list[dict[str, Any]] = []
        validation_warnings = 0

        for pattern in self.config.input_patterns:
            for filepath in sorted(glob_mod.glob(resolve_pattern(pattern))):
                try:
                    with open(filepath, encoding="utf-8") as f:
                        data = json.load(f)

                    # Validate 01b partial structure
                    try:
                        Phase01bPartial.model_validate(data)
                    except ValidationError as ve:
                        _log_validation_warning(filepath, ve, prefix="01b→01e")
                        validation_warnings += 1

                    items.append({"file_path": filepath})
                except Exception as e:
                    print(
                        f"Warning: Failed to load {filepath}: {e}",
                        file=sys.stderr,
                    )

        if validation_warnings:
            print(
                f"⚠️  {validation_warnings} file(s) had schema validation warnings (01b→01e)",
                file=sys.stderr,
            )
        return items

    async def run(self) -> None:
        """Route non-prompt property providers away from the Claude CLI batch loop."""
        if self.config.phase_id == "01e" and self.config.property_provider != "prompt":
            await self._run_01e_with_provider()
        else:
            await super().run()

    async def _run_01e_with_provider(self) -> None:
        """Execute Phase 01e using a pluggable PropertyProvider (not the Claude CLI runner)."""
        import glob as glob_mod
        import time as _time
        from .config import resolve_pattern
        from .providers import resolve_provider, run_refinement_pass

        provider_name = self.config.property_provider
        print(f"\n{'='*60}")
        print(f"Phase 01e ({provider_name} provider): {self.config.name}")
        print(f"{'='*60}")
        start_time = _time.time()

        provider = resolve_provider(provider_name)

        # Load subgraphs from 01b partials
        subgraphs: list[dict] = []
        for pattern in self.config.input_patterns:
            for filepath in sorted(glob_mod.glob(resolve_pattern(pattern))):
                try:
                    with open(filepath, encoding="utf-8") as f:
                        data = json.load(f)
                    subgraphs.extend(data.get("specs", []))
                except Exception as e:
                    print(f"Warning: failed to load {filepath}: {e}", file=sys.stderr)
        print(f"Loaded {len(subgraphs)} subgraphs from 01b partials")

        # Load bug bounty scope (required)
        scope_path = get_output_root() / "BUG_BOUNTY_SCOPE.json"
        if not scope_path.exists():
            raise PhaseAbortError(
                f"{scope_path} not found. "
                f"bug_bounty_scope is required for Phase 01e."
            )
        with open(scope_path, encoding="utf-8") as f:
            bug_bounty_scope = json.load(f)

        properties = provider.generate(
            subgraphs=subgraphs,
            bug_bounty_scope=bug_bounty_scope,
            source=self.config.dataset_source_url,
        )

        if self.config.refinement_pass_enabled:
            properties = run_refinement_pass(properties)

        self.results = list(properties)
        if self.results:
            # Providers emit deterministic, schema-shaped properties, and their
            # additive provenance fields (e.g. the lean provider's lean_* /
            # kurtosis_test fields, per speca#88's additive-only contract) must
            # survive into the PARTIAL. Bypass the prompt-path output_fields
            # compaction — this mutates only the orchestrator's own config
            # copy, which self.collector shares.
            self.config.output_fields = []
            self.collector.save_partial(self.results, 0, 0)

        duration = _time.time() - start_time
        print(f"\n✅ Phase 01e ({provider_name}) completed in {duration:.1f}s")
        print(f"   Total properties: {len(self.results)}")

    def enrich_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Enrich items with necessary context."""
        if self.config.phase_id == "01a":
            # For 01a, we need to ensure KEYWORDS and SPEC_URLS are available
            keywords = os.environ.get("KEYWORDS")
            spec_urls = os.environ.get("SPEC_URLS")
            if not keywords or not spec_urls:
                 print("Warning: KEYWORDS or SPEC_URLS not set, using defaults")
            return items

        if self.config.phase_id == "01e":
            items = self._assign_property_id_prefixes(items)
            items = self._inject_bug_bounty_scope(items)
            return self._enrich_with_subgraph_context(items)
        return items

    def _assign_property_id_prefixes(
        self,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Assign meaningful _id_prefix to each item for property ID generation.

        Derives a slug from 01b partial data (spec title or source_url),
        ensuring uniqueness via a disambiguation counter.
        """
        slug_counters: dict[str, int] = {}
        for item in items:
            file_path = item.get("file_path", "")
            slug = self._derive_slug_from_partial(file_path)
            count = slug_counters.get(slug, 0)
            slug_counters[slug] = count + 1
            unique_slug = slug if count == 0 else f"{slug}{count}"
            item["_id_prefix"] = f"PROP-{unique_slug}"
        return items

    def _derive_slug_from_partial(self, file_path: str) -> str:
        """Derive a slug from 01b partial data.

        Reads the 01b partial JSON and uses the spec title or source_url
        to generate a meaningful slug (e.g., "EIP-7594" -> "eip-7594").
        Falls back to a hash of the file name on failure.
        """
        if not file_path:
            return hashlib.sha256(b"unknown").hexdigest()[:8]

        # SEC-C02: Guard against path traversal in LLM-supplied file_path
        if not _is_safe_output_path(file_path):
            print(
                f"Warning: path traversal blocked in _derive_slug_from_partial: {file_path!r}",
                file=sys.stderr,
            )
            return hashlib.sha256(file_path.encode()).hexdigest()[:8]

        try:
            with open(file_path, encoding="utf-8") as f:
                data = json.load(f)

            # Try specs[].title or specs[].source_url
            specs = data.get("specs", [])
            if specs and isinstance(specs, list):
                first_spec = specs[0] if isinstance(specs[0], dict) else {}
                title = first_spec.get("title", "")
                if title:
                    return generate_slug(title)
                source_url = first_spec.get("source_url", "")
                if source_url:
                    # Extract meaningful part from URL (e.g. "eip-7594" from path)
                    url_stem = Path(source_url.rstrip("/")).stem
                    return generate_slug(url_stem)

            # Fallback: use the file name stem
            stem = Path(file_path).stem
            return generate_slug(stem)
        except Exception:
            # Hash fallback
            return hashlib.sha256(file_path.encode()).hexdigest()[:8]

    def _inject_bug_bounty_scope(
        self,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Inject bug_bounty_scope from BUG_BOUNTY_SCOPE.json into each item.

        The file is **required** — if missing or unparseable, the orchestrator
        aborts with a non-zero exit code.
        """
        scope_path = get_output_root() / "BUG_BOUNTY_SCOPE.json"
        if not scope_path.exists():
            raise PhaseAbortError(
                f"{scope_path} not found. "
                f"bug_bounty_scope is required for Phase 01e. "
                f"Create the file before running this phase."
            )

        try:
            with open(scope_path, encoding="utf-8") as f:
                scope_data = json.load(f)
            print(f"  Injected bug_bounty_scope from {scope_path}")
        except Exception as e:
            raise PhaseAbortError(
                f"Failed to parse {scope_path}: {e}"
            ) from e

        for item in items:
            item["bug_bounty_scope"] = scope_data
        return items
    
    def _enrich_with_subgraph_context(
        self,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Add subgraph data to items."""
        subgraph_cache: dict[str, dict] = {}

        enriched = []
        for item in items:
            enriched_item = item.copy()

            subgraph_file = item.get("subgraph_file")

            # Fallback for Phase 01e items: use file_path if subgraph_file is absent
            if not subgraph_file and item.get("file_path"):
                subgraph_file = item["file_path"]

            if subgraph_file:
                # SEC-C02: Guard against path traversal in LLM-supplied subgraph_file
                if not _is_safe_output_path(subgraph_file):
                    print(
                        f"Warning: path traversal blocked in _enrich_with_subgraph_context: {subgraph_file!r}",
                        file=sys.stderr,
                    )
                    subgraph_cache[subgraph_file] = {}
                elif subgraph_file not in subgraph_cache:
                    try:
                        with open(subgraph_file, encoding="utf-8") as f:
                            subgraph_cache[subgraph_file] = json.load(f)
                    except Exception:
                        subgraph_cache[subgraph_file] = {}

                subgraph_id = item.get("subgraph_id")
                if subgraph_id:
                    for sg in subgraph_cache[subgraph_file].get("sub_graphs", []):
                        if sg.get("id") == subgraph_id:
                            enriched_item["subgraph"] = sg
                            break
                elif subgraph_file in subgraph_cache:
                    # No subgraph_id — attach all subgraphs from the file as context
                    all_sgs = subgraph_cache[subgraph_file].get("sub_graphs", [])
                    if all_sgs:
                        enriched_item["subgraphs"] = all_sgs

            enriched.append(enriched_item)

        return enriched


class Phase01bOrchestrator(Phase01Orchestrator):
    """Orchestrator for Phase 01b (Subgraph Extraction).

    Inherits all loading/enrichment logic from ``Phase01Orchestrator`` and
    adds a directory-scanning fallback that reconstructs a Phase 01b partial
    payload from the on-disk ``.mmd`` artifacts when the worker emits no
    JSON envelope on outer stdout (issue #24).
    """

    # Match `INV-...: ...` lines inside `note right of <node> ... end note`
    # blocks. The captured group is the full invariant text (e.g. "INV-001: x").
    _INV_LINE_RE = re.compile(r"^\s*(INV-\w+:\s*.+?)\s*$")
    _NOTE_OPEN_RE = re.compile(r"^\s*note\s+right\s+of\b", re.IGNORECASE)
    _NOTE_CLOSE_RE = re.compile(r"^\s*end\s+note\b", re.IGNORECASE)

    def _recover_partial_from_disk(
        self,
        worker_id: int,
        batch_index: int,
    ) -> list[dict[str, Any]]:
        """Rebuild a Phase 01b partial from ``outputs/graphs/batch_w*b*_*/``.

        Falls back to scanning the on-disk artifacts that the worker (or its
        skill) wrote, even when the outer stdout JSON envelope was missing.
        Returns a list whose shape matches what
        ``ResultCollector.save_partial`` expects for Phase 01b: one dict per
        spec, conforming to ``SpecSubGraphs``.
        """
        import glob as glob_mod

        output_root = get_output_root()
        batch_dirs = sorted(glob_mod.glob(
            str(output_root / "graphs" / f"batch_w{worker_id}b{batch_index}_*")
        ))
        if not batch_dirs:
            return []

        # Build a lookup of item_id → source_url from the queue + context
        # files written for this batch by the runner.
        url_lookup = self._load_url_lookup_for_batch(worker_id, batch_index)

        recovered: list[dict[str, Any]] = []
        for batch_dir in batch_dirs:
            batch_path = Path(batch_dir)
            if not batch_path.is_dir():
                continue

            for spec_dir in sorted(batch_path.iterdir()):
                if not spec_dir.is_dir():
                    continue

                mmd_files = sorted(spec_dir.glob("*.mmd"))
                if not mmd_files:
                    continue

                sub_graphs: list[dict[str, Any]] = []
                for mmd in mmd_files:
                    sg_id, sg_name = self._parse_subgraph_id_name(mmd.stem)
                    invariants = self._extract_invariants(mmd)
                    sub_graphs.append({
                        "id": sg_id,
                        "name": sg_name,
                        "mermaid_file": f"{spec_dir.name}/{mmd.name}",
                        "invariants": invariants,
                    })

                if not sub_graphs:
                    continue

                source_url = url_lookup.get(spec_dir.name, "")
                recovered.append({
                    "source_url": source_url,
                    "title": spec_dir.name,
                    "sub_graphs": sub_graphs,
                })

        return recovered

    def _load_url_lookup_for_batch(
        self,
        worker_id: int,
        batch_index: int,
    ) -> dict[str, str]:
        """Build a {spec_dir_name -> source_url} map from queue+context files.

        The runner writes both an ``ASYNC_QUEUE`` and a ``CONTEXT`` file per
        batch, keyed by ``item_id_field``. For Phase 01b that field is
        ``url``, so the spec subdirectory the skill creates is derived from
        the URL by the skill itself. We try a few reasonable matches:
        exact stem, last path segment, and a sanitised slug.
        """
        import glob as glob_mod

        output_root = get_output_root()
        context_glob = str(
            output_root / f"01b_CONTEXT_W{worker_id}B{batch_index}_*.json"
        )
        queue_glob = str(
            output_root / f"01b_ASYNC_QUEUE_W{worker_id}B{batch_index}_*.json"
        )

        urls: list[str] = []

        # Prefer CONTEXT (full item data keyed by url) if present
        for path in sorted(glob_mod.glob(context_glob)):
            try:
                with open(path, encoding="utf-8") as f:
                    ctx = json.load(f)
                if isinstance(ctx, dict):
                    for key, value in ctx.items():
                        if isinstance(value, dict) and value.get("url"):
                            urls.append(str(value["url"]))
                        elif isinstance(key, str) and (key.startswith("http://") or key.startswith("https://")):
                            urls.append(key)
            except Exception as e:
                print(
                    f"Warning: failed to load 01b context for recovery {path}: {e}",
                    file=sys.stderr,
                )

        # Fall back to QUEUE (item_ids list — for 01b that's URLs)
        if not urls:
            for path in sorted(glob_mod.glob(queue_glob)):
                try:
                    with open(path, encoding="utf-8") as f:
                        q = json.load(f)
                    if isinstance(q, dict):
                        for ident in q.get("item_ids", []) or []:
                            if isinstance(ident, str) and ident:
                                urls.append(ident)
                except Exception as e:
                    print(
                        f"Warning: failed to load 01b queue for recovery {path}: {e}",
                        file=sys.stderr,
                    )

        # Build {candidate_dir_name -> url} mapping. The skill names the
        # spec subdir from the URL, so we register a few likely candidates
        # (last path segment, stem without suffix) for each URL.
        lookup: dict[str, str] = {}
        for url in urls:
            for candidate in self._candidate_dir_names(url):
                lookup.setdefault(candidate, url)
        return lookup

    @staticmethod
    def _candidate_dir_names(url: str) -> list[str]:
        """Return a few plausible spec-dir names derived from *url*."""
        candidates: list[str] = []
        try:
            stripped = url.rstrip("/")
            last = stripped.rsplit("/", 1)[-1]
            if last:
                candidates.append(last)
                # File stem (drop extension)
                stem = Path(last).stem
                if stem and stem != last:
                    candidates.append(stem)
        except Exception:
            pass
        return candidates

    @staticmethod
    def _parse_subgraph_id_name(stem: str) -> tuple[str, str]:
        """Parse ``SG-001_unit_name`` or ``SG-001`` into (id, name)."""
        if "_" in stem:
            sg_id, _, sg_name = stem.partition("_")
            return sg_id, sg_name
        return stem, ""

    @classmethod
    def _extract_invariants(cls, mmd_path: Path) -> list[str]:
        """Pull ``INV-XXX: ...`` lines from ``note right of`` blocks."""
        invariants: list[str] = []
        try:
            with open(mmd_path, encoding="utf-8") as f:
                in_note = False
                for line in f:
                    if cls._NOTE_OPEN_RE.match(line):
                        in_note = True
                        continue
                    if cls._NOTE_CLOSE_RE.match(line):
                        in_note = False
                        continue
                    if not in_note:
                        continue
                    m = cls._INV_LINE_RE.match(line)
                    if m:
                        invariants.append(m.group(1))
        except OSError as e:
            print(
                f"Warning: failed to read {mmd_path} during 01b recovery: {e}",
                file=sys.stderr,
            )
        return invariants


class Phase02cOrchestrator(BaseOrchestrator):
    """Orchestrator for Phase 02c (Code Location Pre-resolution).

    Loads properties directly from 01e partials, applies scope/severity
    filtering, and sends them for code location resolution.

    ``code_resolution == "graph"`` (speca#157) first resolves every property
    deterministically with the Tree-sitter graph resolver over
    ``SPECA_TARGET_WORKSPACE``; high/medium-confidence results are written with
    no LLM, and only the low-confidence tail runs through the LLM worker below
    — so system recall >= the pure-LLM baseline by construction, at a fraction
    of the cost.
    """

    # property_ids the graph pre-pass could not resolve; when set, load_items
    # restricts the LLM batch to just these (the fallback tail).
    _graph_tail_ids: set[str] | None = None

    async def run(self) -> None:
        mode = os.environ.get("SPECA_02C_RESOLUTION", "").strip() or self.config.code_resolution
        if mode == "graph":
            await self._run_02c_graph()
        else:
            await super().run()

    async def _run_02c_graph(self) -> None:
        """Deterministic graph resolution + LLM fallback on the low-confidence tail."""
        import os as _os

        workspace = _os.environ.get("SPECA_TARGET_WORKSPACE", "").strip()
        if not workspace or not Path(workspace).is_dir():
            print(
                "  02c(graph): SPECA_TARGET_WORKSPACE not set/found — "
                "falling back to the LLM path",
                file=sys.stderr,
            )
            await super().run()
            return

        # lazy import: tree-sitter deps are only needed for graph mode
        from .graph_02c.run import run_02c  # type: ignore

        properties = self.load_items()
        print(f"  02c(graph): resolving {len(properties)} properties over {workspace}")
        items, report = run_02c(workspace, properties)
        print(
            f"  02c(graph): resolved={report.resolved} ({report.resolved_rate}) "
            f"fallback={report.fallback} ({report.fallback_rate}) "
            f"by_conf={report.by_confidence}"
            + (f" skipped_langs={report.skipped_langs}" if report.skipped_langs else "")
        )

        accepted = [it for it in items if it.get("x_02c_confidence") in ("high", "medium")]
        tail_ids = {
            str(it.get("property_id"))
            for it in items
            if it.get("x_02c_confidence") not in ("high", "medium")
        }

        if accepted:
            self.collector.save_partial(accepted, 0, 0)
            print(f"  02c(graph): wrote {len(accepted)} deterministic resolutions")

        if tail_ids:
            print(
                f"  02c(graph): {len(tail_ids)} low-confidence -> LLM fallback tail"
            )
            self._graph_tail_ids = tail_ids
            await super().run()   # LLM worker runs on just the tail (see load_items)
        else:
            print("  02c(graph): no fallback needed — 02c complete without the LLM")

    def _build_subgraph_index(self) -> None:
        """Build and save 01b subgraph index for worker context."""
        import glob as glob_mod

        index = []
        for filepath in sorted(glob_mod.glob(str(get_output_root() / "01b_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)
                for spec in data.get("specs", []):
                    entry = {
                        "spec_title": spec.get("title", ""),
                        "source_url": spec.get("source_url", ""),
                        "subgraphs": [
                            {
                                "id": sg["id"],
                                "name": sg.get("name", ""),
                                "mermaid_file": sg.get("mermaid_file", ""),
                            }
                            for sg in spec.get("sub_graphs", [])
                            if sg.get("id")
                        ],
                    }
                    if entry["subgraphs"]:
                        index.append(entry)
            except Exception as e:
                print(f"Warning: Failed to read {filepath} for subgraph index: {e}", file=sys.stderr)

        out_path = get_output_root() / "01b_SUBGRAPH_INDEX.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2)

        total_sg = sum(len(e["subgraphs"]) for e in index)
        print(f"  Built subgraph index: {len(index)} specs, {total_sg} subgraphs → {out_path}")

    def load_items(self) -> list[dict[str, Any]]:
        """Load properties from 01e partials with Pydantic validation and deduplication."""
        import glob

        self._build_subgraph_index()  # Generate index for workers

        items = {}  # Deduplication map
        validation_warnings = 0

        for filepath in sorted(glob.glob(str(get_output_root() / "01e_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)

                # Validate 01e partial structure
                try:
                    partial = Phase01ePartial.model_validate(data)
                    print(
                        f"  ✓ {filepath}: {len(partial.properties)} properties validated"
                    )
                except ValidationError as ve:
                    _log_validation_warning(filepath, ve, prefix="01e→02c")
                    validation_warnings += 1

                # Derive a fallback prefix from the file name for ID generation
                file_stem = Path(filepath).stem  # e.g. "01e_PARTIAL_W0B1_1771748647"
                fallback_hash = hashlib.sha256(file_stem.encode()).hexdigest()[:8]
                auto_id_counter = 0

                for prop in data.get("properties", []):
                    if isinstance(prop, dict):
                        parsed, errs = validate_property(prop)
                        if errs:
                            prop_id_raw = prop.get("property_id", "<unknown>")
                            for err in errs:
                                print(
                                    f"    ⚠️  {filepath} property {prop_id_raw}: {err}",
                                    file=sys.stderr,
                                )

                        prop_id = prop.get("property_id")
                        if not prop_id:
                            # Auto-generate property_id when worker didn't include one
                            auto_id_counter += 1
                            prop_type = prop.get("type", "unk")
                            type_abbrev = {"invariant": "inv", "precondition": "pre",
                                           "postcondition": "post", "assumption": "asm"}.get(prop_type, "unk")
                            prop_id = f"PROP-{fallback_hash}-{type_abbrev}-{auto_id_counter:03d}"
                            prop["property_id"] = prop_id
                            print(
                                f"    ⚠️  {filepath}: auto-assigned {prop_id} (worker omitted property_id)",
                                file=sys.stderr,
                            )
                        if prop_id not in items:
                            # Flatten property fields as top-level item fields
                            item = dict(prop)
                            item["source_file"] = filepath
                            items[prop_id] = item
            except Exception as e:
                print(f"Warning: Failed to load {filepath}: {e}", file=sys.stderr)

        if validation_warnings:
            print(
                f"⚠️  {validation_warnings} file(s) had schema validation warnings (01e→02c)",
                file=sys.stderr,
            )

        result = list(items.values())
        # graph mode (#157): the second pass runs the LLM worker on only the
        # low-confidence tail the deterministic resolver could not handle.
        if self._graph_tail_ids is not None:
            result = [
                it for it in result
                if str(it.get("property_id")) in self._graph_tail_ids
            ]
        return result

    def apply_early_exit(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Apply early exit for properties without required fields.

        Filters applied (in order):
        1. Missing property ID → skip
        2. Bug-bounty out-of-scope → skip
        3. Severity below ``min_severity`` config threshold → skip
        """
        early_exit_results = []
        items_to_process = []

        min_sev = Severity.from_str(self.config.min_severity) if self.config.min_severity else None
        if min_sev is not None:
            print(f"  Severity gate: min_severity={min_sev.value} (dropping below)")

        severity_skipped = 0

        for item in items:
            prop_id = item.get("property_id")
            if not prop_id:
                early_exit_results.append(self._build_skip_result(item, "missing property id"))
                continue

            reachability = item.get("reachability", {})
            if isinstance(reachability, dict):
                bug_bounty_scope = reachability.get("bug_bounty_scope", "unknown")
            else:
                bug_bounty_scope = "unknown"

            if bug_bounty_scope == "out-of-scope":
                early_exit_results.append(self._build_skip_result(item, "out-of-scope"))
                continue

            if min_sev is not None:
                prop_severity = Severity.from_str(item.get("severity", ""))
                if prop_severity is None or prop_severity < min_sev:
                    label = item.get("severity", "(empty)")
                    early_exit_results.append(
                        self._build_skip_result(item, f"below min_severity ({label})")
                    )
                    severity_skipped += 1
                    continue

            items_to_process.append(item)

        if severity_skipped and min_sev is not None:
            print(f"  Severity gate: skipped {severity_skipped} properties below {min_sev.value}")

        return early_exit_results, items_to_process

    def _build_skip_result(self, item: dict[str, Any], reason: str) -> dict[str, Any]:
        """Build a skip result for early exit items."""
        prop_id = item.get("property_id", "unknown")
        return {
            "property_id": prop_id,
            "skipped": True,
            "skip_reason": reason,
            "code_scope": {"resolution_status": "out_of_scope"},
        }

    def enrich_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Assign _id_prefix from property_id."""
        for item in items:
            prop_id = item.get("property_id", "")
            item["_id_prefix"] = prop_id
        return items


class Phase03Orchestrator(BaseOrchestrator):
    """Orchestrator for Phase 03 (Audit Map Generation)."""

    def __init__(self, num_workers: int = 4, max_concurrent: int = 8, archiver: Archiver | None = None):
        super().__init__("03", num_workers, max_concurrent, archiver=archiver)

    def load_items(self) -> list[dict[str, Any]]:
        """Load properties with code from 02c partials with Pydantic validation."""
        import glob

        items = {}
        validation_warnings = 0

        for filepath in sorted(glob.glob(str(get_output_root() / "02c_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)

                try:
                    partial = Phase02cPartial.model_validate(data)
                    print(
                        f"  ✓ {filepath}: {len(partial.properties_with_code)} properties validated"
                    )
                except ValidationError as ve:
                    _log_validation_warning(filepath, ve, prefix="02c→03")
                    validation_warnings += 1

                entries_raw = data.get("properties_with_code", [])

                for entry in entries_raw:
                    if not isinstance(entry, dict):
                        continue

                    parsed, errs = validate_property(entry)
                    if errs:
                        prop_id_raw = entry.get("property_id", "<unknown>")
                        for err in errs:
                            print(
                                f"    ⚠️  {filepath} property {prop_id_raw}: {err}",
                                file=sys.stderr,
                            )

                    prop_id = entry.get("property_id")
                    if not prop_id:
                        continue

                    if prop_id in items:
                        continue

                    item = dict(entry)
                    item["property_id"] = prop_id
                    item["source_file"] = filepath
                    items[prop_id] = item

            except Exception as e:
                print(f"Warning: Failed to load {filepath}: {e}", file=sys.stderr)

        if validation_warnings:
            print(
                f"⚠️  {validation_warnings} file(s) had schema validation warnings (02c→03)",
                file=sys.stderr,
            )

        return list(items.values())

    def apply_early_exit(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Apply early exit for out-of-scope and skipped items."""
        early_exit_results = []
        items_to_process = []

        for item in items:
            code_scope = item.get("code_scope", {})

            if isinstance(code_scope, dict) and code_scope.get("resolution_status") == "out_of_scope":
                early_exit_results.append(self._build_early_exit_result(item, "out-of-scope"))
                continue

            if isinstance(code_scope, dict) and code_scope.get("resolution_status") == "skipped":
                early_exit_results.append(self._build_early_exit_result(item, "skipped"))
                continue

            items_to_process.append(item)

        return early_exit_results, items_to_process

    def _build_early_exit_result(self, item: dict[str, Any], reason: str) -> dict[str, Any]:
        """Build early exit result for out-of-scope or skipped items."""
        prop_id = item.get("property_id", "")
        code_scope = item.get("code_scope", {})

        return {
            "property_id": prop_id,
            "check_id": prop_id,  # Downstream compat
            "code_scope": code_scope,
            "classification": reason,
            "bug_bounty_eligible": False,
            "summary": f"Early exit: {reason}.",
            "audit_trail": {
                "phase1_abstract_interpretation": {
                    "summary": f"Early exit: {reason}.",
                    "state_anomalies_found": [],
                },
                "phase2_symbolic_execution": {
                    "summary": "Not performed due to early exit.",
                    "counterexample_found": False,
                    "counterexample": None,
                },
                "phase2_5_reachability_analysis": {
                    "summary": "Not performed due to early exit.",
                    "entry_points": [],
                    "data_flow_path": "",
                    "validation_layers": [],
                    "attacker_controlled": False,
                    "classification": "unreachable",
                    "notes": "",
                },
                "phase3_invariant_proving": {
                    "summary": "Not performed due to early exit.",
                    "proof_successful": False,
                    "guard_identified": None,
                },
                "phase3_5_scope_filtering": {
                    "bug_bounty_eligible": False,
                    "reason": f"Early exit: {reason}.",
                    "recommendation": "",
                    "notes": "",
                },
            },
        }


class Phase04Orchestrator(BaseOrchestrator):
    """Orchestrator for Phase 04 (Audit Review)."""

    @property
    def _required_files(self) -> list[str]:
        root = get_output_root()
        return [
            str(root / "BUG_BOUNTY_SCOPE.json"),
            str(root / "TARGET_INFO.json"),
            str(root / "01b_SUBGRAPH_INDEX.json"),
        ]

    def load_items(self) -> list[dict[str, Any]]:
        """Load audit results from 03 partials with Pydantic validation."""
        import glob

        # Verify required context files exist before processing
        for path in self._required_files:
            if not Path(path).exists():
                raise PhaseAbortError(
                    f"{path} not found. "
                    f"Phase 04 requires this file for severity calibration and spec cross-reference."
                )

        items_dict: dict[str, dict] = {}  # keyed by property_id for dedup
        validation_warnings = 0
        for filepath in sorted(glob.glob(str(get_output_root() / "03_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)

                try:
                    Phase03Partial.model_validate(data)
                except ValidationError as ve:
                    _log_validation_warning(filepath, ve, prefix="03→04")
                    validation_warnings += 1

                audit_items = data.get("audit_items", [])
                for item in audit_items:
                    if not isinstance(item, dict):
                        continue
                    prop_id = item.get("property_id") or item.get("check_id")
                    if not prop_id:
                        continue
                    parsed, errs = validate_audit_map_item(item)
                    if errs:
                        for err in errs:
                            print(
                                f"    ⚠️  {filepath} item {prop_id}: {err}",
                                file=sys.stderr,
                            )
                    wrapper = {
                        "property_id": prop_id,
                        "audit_result": item,
                        "source_file": filepath,
                    }
                    # Lift additive passthrough provenance (speca#88) from
                    # the Phase 03 audit item to the wrapper's top level so
                    # the generic passthrough lookup (keyed on top-level
                    # item fields) can carry it into Phase 04 results.
                    for field in self.config.passthrough_fields:
                        if field in item:
                            wrapper[field] = item[field]
                    items_dict[prop_id] = wrapper
            except Exception as e:
                print(f"Warning: Failed to load {filepath}: {e}", file=sys.stderr)

        if validation_warnings:
            print(
                f"⚠️  {validation_warnings} file(s) had schema validation warnings (03→04)",
                file=sys.stderr,
            )

        items = list(items_dict.values())
        return items

    # Only these classifications need LLM review.
    _NEEDS_REVIEW = {"vulnerability", "potential-vulnerability"}

    def apply_early_exit(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Skip non-findings. Only vulnerability/potential-vulnerability go to LLM."""
        early_exit_results = []
        items_to_process = []

        for item in items:
            audit_result = item.get("audit_result", {})
            classification = audit_result.get("classification", "")

            if classification in self._NEEDS_REVIEW:
                items_to_process.append(item)
            else:
                early_exit_results.append({
                    "property_id": item.get("property_id", ""),
                    "review_verdict": "PASS_THROUGH",
                    "original_classification": classification,
                    "adjusted_severity": audit_result.get("severity", "Informational"),
                    "reviewer_notes": f"Auto-passed: Phase 03 classified as {classification}",
                    "spec_reference": "",
                })

        return early_exit_results, items_to_process

    async def run(self) -> None:
        """Run Phase 04, then invoke the pluggable verification backend if configured."""
        await super().run()

        if self.config.verification_backend == "none":
            return

        from .providers import resolve_verification_backend

        backend = resolve_verification_backend(self.config.verification_backend)
        backend_name = self.config.verification_backend

        target_info_path = get_output_root() / "TARGET_INFO.json"
        if not target_info_path.exists():
            print(
                f"Warning: {target_info_path} not found, skipping {backend_name} verification",
                file=sys.stderr,
            )
            return
        with open(target_info_path, encoding="utf-8") as f:
            target_info = json.load(f)

        confirmed_findings = [
            r for r in self.results
            if r.get("review_verdict") in {"CONFIRMED_VULNERABILITY", "CONFIRMED_POTENTIAL"}
        ]
        print(f"\nRunning {backend_name} verification on {len(confirmed_findings)} findings...")
        verification_records = backend.verify(confirmed_findings, target_info)

        if verification_records:
            ver_path = get_output_root() / "04_VERIFICATION.json"
            with open(ver_path, "w", encoding="utf-8") as f:
                json.dump({"verification_records": verification_records}, f, indent=2)
            print(f"  Verification records saved to {ver_path}")

    def enrich_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Enrich items with original property data from 02c PARTIALs."""
        import glob as glob_mod

        # Build property lookup from 02c PARTIALs
        prop_lookup: dict[str, dict[str, Any]] = {}
        for filepath in sorted(glob_mod.glob(str(get_output_root() / "02c_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)
                for prop in data.get("properties_with_code", []):
                    pid = prop.get("property_id", "")
                    if pid:
                        prop_lookup[pid] = prop
            except Exception:
                pass

        # Merge relevant fields into each item
        MERGE_FIELDS = ["text", "assertion", "covers", "severity", "type"]
        for item in items:
            pid = item.get("property_id", "")
            upstream = prop_lookup.get(pid, {})
            for field in MERGE_FIELDS:
                if field not in item and field in upstream:
                    item[field] = upstream[field]

        return items


class Phase05Orchestrator(BaseOrchestrator):
    """Orchestrator for Phase 05 (Finding Critique — issue #53).

    Consumes Phase 04 reviewed items. Only findings Phase 04 confirmed
    (CONFIRMED_VULNERABILITY / CONFIRMED_POTENTIAL) are critiqued by the
    LLM; everything else early-exits as PASS_THROUGH so a full 05 run
    still produces one record per reviewed item.
    """

    # Only confirmed findings receive a second-opinion critique.
    _NEEDS_CRITIQUE = {"CONFIRMED_VULNERABILITY", "CONFIRMED_POTENTIAL"}

    @property
    def _required_files(self) -> list[str]:
        root = get_output_root()
        return [str(root / "TARGET_INFO.json")]

    def load_items(self) -> list[dict[str, Any]]:
        """Load reviewed items from 04 partials with Pydantic validation."""
        import glob

        for path in self._required_files:
            if not Path(path).exists():
                raise PhaseAbortError(
                    f"{path} not found. "
                    f"Phase 05 requires this file to re-verify cited code "
                    f"against the same target repository/commit."
                )

        items_dict: dict[str, dict] = {}  # keyed by property_id for dedup
        validation_warnings = 0
        for filepath in sorted(glob.glob(str(get_output_root() / "04_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)

                try:
                    Phase04Partial.model_validate(data)
                except ValidationError as ve:
                    _log_validation_warning(filepath, ve, prefix="04→05")
                    validation_warnings += 1

                reviewed_items = data.get("reviewed_items", [])
                for item in reviewed_items:
                    if not isinstance(item, dict):
                        continue
                    prop_id = item.get("property_id") or item.get("check_id")
                    if not prop_id:
                        continue
                    parsed, errs = validate_reviewed_item(item)
                    if errs:
                        for err in errs:
                            print(
                                f"    ⚠️  {filepath} item {prop_id}: {err}",
                                file=sys.stderr,
                            )
                    items_dict[prop_id] = {
                        "property_id": prop_id,
                        "review": item,
                        "source_file": filepath,
                    }
            except Exception as e:
                print(f"Warning: Failed to load {filepath}: {e}", file=sys.stderr)

        if validation_warnings:
            print(
                f"⚠️  {validation_warnings} file(s) had schema validation warnings (04→05)",
                file=sys.stderr,
            )

        return list(items_dict.values())

    def apply_early_exit(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Only Phase 04 CONFIRMED_* findings go to the LLM critique."""
        early_exit_results = []
        items_to_process = []

        for item in items:
            review = item.get("review", {})
            verdict = str(review.get("review_verdict", ""))

            if verdict in self._NEEDS_CRITIQUE:
                items_to_process.append(item)
            else:
                early_exit_results.append({
                    "property_id": item.get("property_id", ""),
                    "prior_verdict": verdict,
                    "critique_verdict": "PASS_THROUGH",
                    "glossary": [],
                    "search_trace": [],
                    "code_rechecks": [],
                    "related_cves": [],
                    "rationale": (
                        f"Auto-passed: Phase 04 verdict was "
                        f"{verdict or '<empty>'} — only confirmed findings "
                        f"are critiqued."
                    ),
                    "evidence_provenance": "internal-only",
                    "search_backend": "none",
                })

        return early_exit_results, items_to_process

    def enrich_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach the Phase 03 audit result and 02c property fields.

        The critique worker needs the original finding (summary, attack
        scenario, cited code locations) to re-read it, and the property
        text/assertion for context. Missing upstream files degrade to
        less context, never to a crash.
        """
        import glob as glob_mod

        # Original Phase 03 finding, keyed by property_id
        audit_lookup: dict[str, dict[str, Any]] = {}
        for filepath in sorted(glob_mod.glob(str(get_output_root() / "03_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)
                for audit_item in data.get("audit_items", []):
                    if not isinstance(audit_item, dict):
                        continue
                    pid = audit_item.get("property_id") or audit_item.get("check_id", "")
                    if pid:
                        audit_lookup[pid] = audit_item
            except Exception:
                pass

        # Property fields from 02c PARTIALs
        prop_lookup: dict[str, dict[str, Any]] = {}
        for filepath in sorted(glob_mod.glob(str(get_output_root() / "02c_PARTIAL_*.json"))):
            try:
                with open(filepath, encoding="utf-8") as f:
                    data = json.load(f)
                for prop in data.get("properties_with_code", []):
                    pid = prop.get("property_id", "")
                    if pid:
                        prop_lookup[pid] = prop
            except Exception:
                pass

        MERGE_FIELDS = ["text", "assertion", "covers", "severity", "type"]
        for item in items:
            pid = item.get("property_id", "")
            if "audit_result" not in item and pid in audit_lookup:
                item["audit_result"] = audit_lookup[pid]
            upstream = prop_lookup.get(pid, {})
            for field in MERGE_FIELDS:
                if field not in item and field in upstream:
                    item[field] = upstream[field]

        return items
