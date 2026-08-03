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


def _free_port(preferred: int, host: str) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket() as sock:
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError("No available console port was found.")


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
    import uvicorn

    from app.main import create_app
    from settings import CONTROL_ROOT

    parser = argparse.ArgumentParser(description="Start the Gigahistoria operations console")
    parser.add_argument("--port", type=int, default=8765, help="Preferred listen port")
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

    if not 0.25 <= args.session_hours <= 24:
        parser.error("--session-hours must be between 0.25 and 24")

    bind_host = "0.0.0.0" if args.remote else "127.0.0.1"
    port = _free_port(args.port, bind_host)
    token = args.token or os.environ.get("GIGAHISTORIA_UI_TOKEN") or secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=args.session_hours)
    local_url = f"http://127.0.0.1:{port}/?token={token}"

    allowed_networks: list[str] | None = None
    audit_path: Path | None = None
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
        print(f"Remote console: http://{remote_address}:{port}/?token={token}")
        print("Remote clients are limited to the configured CIDR ranges.")

    print(f"Local console:  {local_url}")
    print(f"Session expires: {expires_at.astimezone().isoformat(timespec='seconds')}")
    print("Close this process to stop the console.")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(local_url)).start()

    app = create_app(
        token,
        session_expires_at=expires_at,
        allowed_client_networks=allowed_networks,
        audit_path=audit_path,
    )
    uvicorn.run(app, host=bind_host, port=port, log_level="warning", proxy_headers=False)


if __name__ == "__main__":
    main()
