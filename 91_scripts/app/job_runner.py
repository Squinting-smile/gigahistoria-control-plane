"""Single-worker background runner with persistent status and logs."""

from __future__ import annotations

import contextlib
import io
import shutil
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from app.control_store import ControlStore, current_audit_actor
from audit_workflow import capture_snapshot
from settings import ALL_TABLES, CONTROL_ROOT, VAULT_ROOT
from vault_io import atomic_write_json, workflow_lock

JobFunction = Callable[[], dict[str, Any]]


class JobRunner:
    def __init__(self, store: ControlStore) -> None:
        self.store = store
        self.audit_snapshots = store.path.resolve().parent == CONTROL_ROOT.resolve()
        self.transactional = self.audit_snapshots
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gigahistoria")

    @staticmethod
    def _supports_file_transaction(operation: str) -> bool:
        return (
            operation.startswith("generation.")
            or operation.startswith("element.")
            or operation.startswith("evidence.")
            or operation in {
                "review.plan",
                "review.archive",
                "revision.revise",
                "revision.resubmit",
                "maintenance.publish",
                "maintenance.rollback",
                "maintenance.stage-waive",
            }
        )

    def _mutable_files(self) -> set[Path]:
        roots = {
            VAULT_ROOT / spec.directory for spec in ALL_TABLES.values()
        }
        excluded_control = {
            "audit_snapshots",
            "cache",
            "locks",
            "task_transactions",
            "transactions",
        }
        if CONTROL_ROOT.exists():
            roots.update(
                path
                for path in CONTROL_ROOT.iterdir()
                if path.is_dir() and path.name not in excluded_control
            )
        files = {
            path.resolve()
            for root in roots
            if root.exists()
            for path in root.rglob("*")
            if path.is_file()
        }
        return {
            path
            for path in files
            if path.name not in {"control.db", "control.db-wal", "control.db-shm"}
        }

    def _begin_transaction(self, job_id: str) -> tuple[Path, set[Path]]:
        transaction_root = CONTROL_ROOT / "task_transactions" / job_id
        backup_root = transaction_root / "files"
        before = self._mutable_files()
        rows = []
        for path in sorted(before):
            relative = path.relative_to(VAULT_ROOT.resolve())
            backup = backup_root / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
            rows.append(relative.as_posix())
        atomic_write_json(
            transaction_root / "manifest.json",
            {"schema": "gigahistoria.task_transaction", "files": rows},
        )
        return transaction_root, before

    def _rollback_transaction(
        self,
        transaction_root: Path,
        before: set[Path],
    ) -> int:
        current = self._mutable_files()
        restored = 0
        for path in sorted(current - before):
            path.relative_to(VAULT_ROOT.resolve())
            path.unlink(missing_ok=True)
            restored += 1
        backup_root = transaction_root / "files"
        for path in sorted(before):
            relative = path.relative_to(VAULT_ROOT.resolve())
            backup = backup_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, path)
            restored += 1
        return restored

    @staticmethod
    def _discard_transaction(transaction_root: Path | None) -> None:
        if transaction_root and transaction_root.exists():
            shutil.rmtree(transaction_root)

    def submit(
        self,
        operation: str,
        payload: dict[str, Any],
        function: JobFunction,
        expected_input_hash: str = "",
        input_hash_provider: Callable[[], str] | None = None,
    ) -> str:
        actor = current_audit_actor()
        job_id = self.store.create_job(operation, payload, actor)
        self.executor.submit(
            self._run,
            job_id,
            operation,
            payload,
            function,
            expected_input_hash,
            input_hash_provider,
            actor,
        )
        return job_id

    def _run(
        self,
        job_id: str,
        operation: str,
        payload: dict[str, Any],
        function: JobFunction,
        expected_input_hash: str = "",
        input_hash_provider: Callable[[], str] | None = None,
        actor: dict[str, str] | None = None,
    ) -> None:
        self.store.update_job(job_id, "running")
        self.store.add_event(job_id, "info", f"开始执行 {operation}")
        output = io.StringIO()
        try:
            run_id = f"UI_FORMAL_{datetime.now():%Y%m%d}"
            step_token = f"{datetime.now():%Y%m%d_%H%M%S_%f}_{job_id[-6:]}"
            if self.audit_snapshots:
                before = capture_snapshot(
                    run_id, f"{step_token}_pre", operation, operation, False,
                    "可视化操作执行前自动快照",
                )
                self.store.add_event(job_id, "info", f"执行前快照：{before['snapshot']}")
            with (
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(output),
                workflow_lock(CONTROL_ROOT / "locks" / "workflow.lock"),
            ):
                if (
                    expected_input_hash
                    and input_hash_provider
                    and input_hash_provider() != expected_input_hash
                ):
                    raise RuntimeError(
                        "PREVIEW_STALE：任务开始执行前输入内容已变化，请重新预演"
                    )
                transaction_root: Path | None = None
                before_files: set[Path] = set()
                if self.transactional and self._supports_file_transaction(operation):
                    transaction_root, before_files = self._begin_transaction(job_id)
                    self.store.add_event(job_id, "info", "已建立任务级文件事务")
                try:
                    result = function()
                except Exception:
                    if transaction_root:
                        restored = self._rollback_transaction(
                            transaction_root,
                            before_files,
                        )
                        self.store.add_event(
                            job_id,
                            "warning",
                            f"任务失败，已恢复 {restored} 个文件状态",
                        )
                    raise
                finally:
                    self._discard_transaction(transaction_root)
            if self.audit_snapshots:
                try:
                    after = capture_snapshot(
                        run_id, f"{step_token}_post", operation, operation, False,
                        "可视化操作完成后自动快照",
                    )
                    result["audit_snapshot"] = after["snapshot"]
                    self.store.add_event(job_id, "info", f"执行后快照：{after['snapshot']}")
                except Exception as audit_exc:
                    result["audit_warning"] = str(audit_exc)
                    self.store.add_event(job_id, "warning", f"执行后快照失败：{audit_exc}")
            for line in output.getvalue().splitlines():
                self.store.add_event(job_id, "info", line)
            self.store.add_event(job_id, "success", "任务执行完成")
            self.store.audit(operation, payload, "completed", actor)
            self.store.update_job(job_id, "completed", result=result)
        except Exception as exc:
            for line in output.getvalue().splitlines():
                self.store.add_event(job_id, "info", line)
            self.store.add_event(job_id, "error", str(exc))
            self.store.add_event(job_id, "debug", traceback.format_exc())
            try:
                self.store.audit(operation, payload, "failed", actor)
            finally:
                self.store.update_job(job_id, "failed", error=str(exc))
