"""Process-level lease preventing duplicate consoles for one database."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import IO


class InstanceAlreadyRunning(RuntimeError):
    pass


class InstanceLease:
    def __init__(self, path: Path, port: int) -> None:
        self.path = path
        self.metadata_path = path.with_suffix(".instance.json")
        self.port = port
        self.handle: IO[bytes] | None = None

    def __enter__(self) -> "InstanceLease":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            detail = ""
            try:
                current = json.loads(self.metadata_path.read_text(encoding="utf-8"))
                if current.get("port"):
                    detail = f"（端口 {current['port']}，进程 {current.get('pid', '未知')}）"
            except (OSError, json.JSONDecodeError):
                pass
            raise InstanceAlreadyRunning(
                f"该数据库已有一个操作台实例正在运行{detail}，请使用原窗口或先停止旧服务"
            ) from exc
        self.handle = handle
        metadata = {
            "pid": os.getpid(),
            "port": self.port,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        temp = self.metadata_path.with_suffix(self.metadata_path.suffix + ".tmp")
        temp.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temp, self.metadata_path)
        lock_metadata = json.dumps(
            {
                "pid": os.getpid(),
                "port": self.port,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        handle.seek(1)
        handle.truncate()
        handle.write(lock_metadata)
        handle.flush()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if not self.handle:
            return
        self.handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()
        self.handle = None
        self.metadata_path.unlink(missing_ok=True)
