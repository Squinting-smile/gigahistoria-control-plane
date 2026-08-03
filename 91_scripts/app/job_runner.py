"""Single-worker background runner with persistent status and logs."""

from __future__ import annotations

import contextlib
import io
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from app.control_store import ControlStore
from settings import CONTROL_ROOT
from vault_io import workflow_lock


JobFunction = Callable[[], dict[str, Any]]


class JobRunner:
    def __init__(self, store: ControlStore) -> None:
        self.store = store
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gigahistoria")

    def submit(
        self,
        operation: str,
        payload: dict[str, Any],
        function: JobFunction,
    ) -> str:
        job_id = self.store.create_job(operation, payload)
        self.executor.submit(self._run, job_id, operation, payload, function)
        return job_id

    def _run(
        self,
        job_id: str,
        operation: str,
        payload: dict[str, Any],
        function: JobFunction,
    ) -> None:
        self.store.update_job(job_id, "running")
        self.store.add_event(job_id, "info", f"开始执行 {operation}")
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                with workflow_lock(CONTROL_ROOT / "locks" / "workflow.lock"):
                    result = function()
            for line in output.getvalue().splitlines():
                self.store.add_event(job_id, "info", line)
            self.store.update_job(job_id, "completed", result=result)
            self.store.add_event(job_id, "success", "任务执行完成")
            self.store.audit(operation, payload, "completed")
        except Exception as exc:
            for line in output.getvalue().splitlines():
                self.store.add_event(job_id, "info", line)
            self.store.add_event(job_id, "error", str(exc))
            self.store.add_event(job_id, "debug", traceback.format_exc())
            self.store.update_job(job_id, "failed", error=str(exc))
            self.store.audit(operation, payload, "failed")
