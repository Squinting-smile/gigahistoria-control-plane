"""First-run database selection and compatibility checks."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

from instance_config import inspect_database_home, save_instance_config


class StartupError(RuntimeError):
    pass


def choose_database_home() -> str:
    """Open the native Windows folder picker without adding a GUI dependency."""
    if os.name != "nt":
        return ""
    script = r"""
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = '选择已有 Gigahistoria 数据库根目录'
$dialog.ShowNewFolderButton = $false
if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
  Write-Output $dialog.SelectedPath
}
"""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve_startup_home(
    configured_home: str,
    *,
    frozen: bool,
    chooser: Callable[[], str] = choose_database_home,
) -> tuple[Path | None, bool]:
    """Resolve the database root; frozen first runs may select it visually."""
    value = configured_home.strip()
    selected_on_first_run = False
    if not value and frozen:
        value = chooser().strip()
        selected_on_first_run = bool(value)
    if not value:
        return None, False
    path = Path(value).expanduser().resolve()
    inspection = inspect_database_home(str(path))
    if not inspection["valid"]:
        raise StartupError("；".join(inspection["errors"]))
    return path, selected_on_first_run


def verify_and_remember_first_run(home: Path) -> dict:
    """Run the full read-only Doctor before remembering an offline first run."""
    os.environ["GIGAHISTORIA_HOME"] = str(home)
    os.environ["GIGAHISTORIA_FEISHU_MODE"] = "disabled"
    os.environ.pop("GIGAHISTORIA_FEISHU_CONFIG", None)
    from doctor_workflow import inspect_database

    report = inspect_database(home)
    if not report["compatible"]:
        raise StartupError("；".join(report["errors"]) or "数据库兼容检查未通过")
    save_instance_config(str(home), "disabled", "")
    return report


def show_startup_error(message: str) -> None:
    if os.name == "nt" and getattr(sys, "frozen", False):
        escaped = message.replace("'", "''")
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-STA",
                "-Command",
                "Add-Type -AssemblyName System.Windows.Forms; "
                f"[System.Windows.Forms.MessageBox]::Show('{escaped}', 'Gigahistoria 启动失败', 'OK', 'Error') | Out-Null",
            ],
            check=False,
        )
