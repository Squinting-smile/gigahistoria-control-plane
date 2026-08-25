#!/usr/bin/env python3
"""Start the Gigahistoria operations console locally or over Tailscale."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser


TAILSCALE_IPV4_NETWORK = "100.64.0.0/10"
TAILSCALE_IPV6_NETWORK = "fd7a:115c:a1e0::/48"
LOOPBACK_NETWORKS = ("127.0.0.0/8", "::1/128")


def _ensure_runtime() -> None:
    if importlib.util.find_spec("fastapi") and importlib.util.find_spec("uvicorn"):
        return
    bundled = (
        Path.home()
        / ".cache"
        / "codex-runtimes"
        / "codex-primary-runtime"
        / "dependencies"
        / "python"
        / "python.exe"
    )
    if bundled.exists() and Path(sys.executable).resolve() != bundled.resolve():
        os.execv(str(bundled), [str(bundled), str(Path(__file__).resolve()), *sys.argv[1:]])
    raise SystemExit("FastAPI/Uvicorn is not installed. Install requirements-ui.txt first.")


def _select_port(preferred: int, host: str, auto_port: bool = False) -> int:
    ports = range(preferred, preferred + 20) if auto_port else (preferred,)
    for port in ports:
        with socket.socket() as sock:
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    if auto_port:
        raise RuntimeError("No available console port was found.")
    raise RuntimeError(
        f"Console port {preferred} is already in use. Stop the existing instance, "
        "choose --port explicitly, or use --auto-port."
    )


def _tailscale_ipv4() -> str:
    executable = shutil.which("tailscale")
    if not executable:
        candidates = (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Tailscale"
            / "tailscale.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Tailscale" / "tailscale.exe",
        )
        executable = next((str(path) for path in candidates if path.is_file()), "")
    if not executable:
        return ""
    try:
        result = subprocess.run(
            [executable, "ip", "-4"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ""
    return next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")


def main() -> None:
    _ensure_runtime()

    from instance_config import (
        preferred_database_home,
        preferred_feishu_config_path,
        preferred_feishu_mode,
    )
    from startup_workflow import (
        StartupError,
        resolve_startup_home,
        show_startup_error,
        verify_and_remember_first_run,
    )

    default_home = os.environ.get("GIGAHISTORIA_HOME", "").strip() or preferred_database_home()
    default_feishu_config = (
        os.environ.get("GIGAHISTORIA_FEISHU_CONFIG", "").strip()
        or preferred_feishu_config_path()
    )
    default_feishu_mode = (
        os.environ.get("GIGAHISTORIA_FEISHU_MODE", "").strip()
        or preferred_feishu_mode()
    )

    parser = argparse.ArgumentParser(description="Start the Gigahistoria operations console")
    parser.add_argument(
        "--home",
        default=default_home,
        help="Existing Gigahistoria database root (or set GIGAHISTORIA_HOME)",
    )
    parser.add_argument(
        "--feishu-mode",
        choices=("disabled", "lark_cli"),
        default=default_feishu_mode,
        help="Disable Feishu for offline trials or use the local lark-cli adapter",
    )
    parser.add_argument(
        "--feishu-config",
        default=default_feishu_config,
        help="Feishu table mapping JSON used by lark-cli mode",
    )
    parser.add_argument("--port", type=int, default=8765, help="Preferred listen port")
    parser.add_argument(
        "--auto-port",
        action="store_true",
        help="Try the next 19 ports when the selected port is occupied",
    )
    parser.add_argument("--token", default="", help=argparse.SUPPRESS)
    parser.add_argument("--no-browser", action="store_true", help="Do not open a local browser")
    parser.add_argument(
        "--remote",
        action="store_true",
        help="Allow access through Tailscale; ordinary LAN clients remain blocked by default",
    )
    parser.add_argument(
        "--remote-address",
        default="",
        help="Remote address to print; defaults to the local Tailscale IPv4 address",
    )
    parser.add_argument(
        "--allowed-network",
        action="append",
        default=[],
        help="Additional client CIDR allowed in remote mode, for example 192.168.1.0/24",
    )
    parser.add_argument(
        "--session-hours",
        type=float,
        default=8.0,
        help="Session lifetime in hours (0.25 to 24, default: 8)",
    )
    args = parser.parse_args()

    try:
        home, selected_on_first_run = resolve_startup_home(
            args.home, frozen=getattr(sys, "frozen", False)
        )
        if home:
            os.environ["GIGAHISTORIA_HOME"] = str(home)
        if selected_on_first_run:
            verify_and_remember_first_run(home)
            args.feishu_mode = "disabled"
            args.feishu_config = ""
    except StartupError as exc:
        show_startup_error(str(exc))
        parser.error(str(exc))
    if not home and getattr(sys, "frozen", False):
        parser.error("未选择数据库，操作台没有启动")
    os.environ["GIGAHISTORIA_FEISHU_MODE"] = args.feishu_mode
    if args.feishu_config:
        feishu_config = Path(args.feishu_config).expanduser().resolve()
        os.environ["GIGAHISTORIA_FEISHU_CONFIG"] = str(feishu_config)

    import uvicorn

    from app.instance_runtime import InstanceAlreadyRunning, InstanceLease
    from app.main import create_app
    from settings import CONTROL_ROOT, VAULT_ROOT

    if not 0.25 <= args.session_hours <= 24:
        parser.error("--session-hours must be between 0.25 and 24")

    bind_host = "0.0.0.0" if args.remote else "127.0.0.1"
    try:
        port = _select_port(args.port, bind_host, args.auto_port)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    token = args.token or os.environ.get("GIGAHISTORIA_UI_TOKEN") or secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=args.session_hours)
    local_url = f"http://127.0.0.1:{port}/?token={token}"

    allowed_networks: list[str] | None = None
    audit_path: Path | None = None
    remote_url = ""
    if args.remote:
        remote_address = args.remote_address or _tailscale_ipv4()
        if not remote_address:
            raise SystemExit(
                "Remote mode requires Tailscale or an explicit --remote-address. "
                "Do not expose this port directly to the public Internet."
            )
        allowed_networks = [
            *LOOPBACK_NETWORKS,
            TAILSCALE_IPV4_NETWORK,
            TAILSCALE_IPV6_NETWORK,
            *args.allowed_network,
        ]
        audit_path = CONTROL_ROOT / "remote_access_audit.jsonl"
        remote_url = f"http://{remote_address}:{port}/?token={token}"

    try:
        with InstanceLease(CONTROL_ROOT / "console.lock", port):
            if remote_url:
                print(f"Remote console: {remote_url}")
                print("Remote clients are limited to the configured CIDR ranges.")
            print(f"Local console:  {local_url}")
            print(f"Database:       {VAULT_ROOT}")
            print(
                f"Session expires: {expires_at.astimezone().isoformat(timespec='seconds')}"
            )
            print("Close this process to stop the console.")
            if not args.no_browser:
                threading.Timer(1.0, lambda: webbrowser.open(local_url)).start()
            app = create_app(
                token,
                session_expires_at=expires_at,
                allowed_client_networks=allowed_networks,
                audit_path=audit_path,
            )
            uvicorn.run(
                app, host=bind_host, port=port, log_level="warning", proxy_headers=False
            )
    except InstanceAlreadyRunning as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
