"""CLI for the outbound Gigahistoria execution agent."""

from __future__ import annotations

import argparse
import json
import time

from app.remote_agent import (
    AgentConfig,
    AgentError,
    ControlPlaneClient,
    run_once,
    resolve_uncertain,
    set_local_decision,
    sync_pending,
)


def emit(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Outbound-only Gigahistoria execution agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("pending", help="Synchronize and show cloud-approved jobs")
    approve = sub.add_parser("approve", help="Approve one write job on this machine")
    approve.add_argument("job_id")
    reject = sub.add_parser("reject", help="Reject one job from this machine")
    reject.add_argument("job_id")
    reject.add_argument("--reason", default="Rejected by local operator")
    resolve = sub.add_parser("resolve", help="Resolve a job left uncertain after a local process interruption")
    resolve.add_argument("job_id")
    resolve.add_argument("--outcome", choices=("succeeded", "failed"), required=True)
    resolve.add_argument("--result-json", default="{}")
    resolve.add_argument("--error", default="Resolved manually by local operator")
    sub.add_parser("once", help="Poll and execute at most one eligible job")
    run = sub.add_parser("run", help="Continuously poll and execute eligible jobs")
    run.add_argument("--interval", type=float, default=10.0)
    args = parser.parse_args()

    try:
        client = ControlPlaneClient(AgentConfig.from_env())
        if args.command == "pending":
            emit(sync_pending(client))
        elif args.command == "approve":
            emit(set_local_decision(args.job_id, "approved"))
        elif args.command == "reject":
            set_local_decision(args.job_id, "rejected")
            emit(client.reject(args.job_id, args.reason))
        elif args.command == "resolve":
            try:
                result = json.loads(args.result_json)
            except json.JSONDecodeError as exc:
                raise AgentError("--result-json must contain valid JSON") from exc
            if not isinstance(result, dict):
                raise AgentError("--result-json must contain a JSON object")
            emit(resolve_uncertain(args.job_id, args.outcome == "succeeded", result, args.error))
        elif args.command == "once":
            emit(run_once(client))
        elif args.command == "run":
            if args.interval < 2:
                raise AgentError("Polling interval must be at least 2 seconds")
            while True:
                emit(run_once(client))
                time.sleep(args.interval)
    except (AgentError, KeyboardInterrupt) as exc:
        if isinstance(exc, KeyboardInterrupt):
            return 130
        print(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
