#!/usr/bin/env python3
"""Read-only compatibility check for an existing Gigahistoria database."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from instance_config import preferred_database_home


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home",
        default=os.environ.get("GIGAHISTORIA_HOME", "").strip() or preferred_database_home(),
        help="Existing Gigahistoria database root",
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args()
    if not args.home:
        parser.error("必须通过 --home 或系统维护中的下次启动配置指定数据库")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    os.environ["GIGAHISTORIA_HOME"] = str(Path(args.home).expanduser().resolve())

    from doctor_workflow import inspect_database, render_report

    report = inspect_database()
    print(
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.json
        else render_report(report)
    )
    return 0 if report["compatible"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
