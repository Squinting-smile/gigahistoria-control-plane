"""The complete command allowlist exposed to remote operators."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


ROLE_ORDER = {"contributor": 0, "viewer": 1, "reviewer": 2, "operator": 3, "admin": 4}


@dataclass(frozen=True)
class CommandSpec:
    operation: str
    label: str
    minimum_role: str
    risk: str
    writes_local: bool
    requires_local_approval: bool
    requires_distinct_approver: bool = False


COMMANDS = {
    spec.operation: spec
    for spec in (
        CommandSpec("dashboard.snapshot", "读取本地状态快照", "viewer", "low", False, False),
        CommandSpec("validate.local", "执行本地一致性校验", "operator", "low", False, False),
        CommandSpec("generation.preview", "预演数据生成", "operator", "low", False, False),
        CommandSpec("generation.execute", "执行数据生成", "operator", "medium", True, True),
        CommandSpec("review.plan.preview", "预演审核计划", "operator", "low", False, False),
        CommandSpec("review.plan.execute", "创建审核计划", "operator", "medium", True, True),
        CommandSpec("review.action.preview", "预演审核动作", "reviewer", "low", False, False),
        CommandSpec("review.action.execute", "执行审核推送或回写", "operator", "high", True, True),
        CommandSpec("evidence.preview", "预演 Evidence 操作", "operator", "low", False, False),
        CommandSpec("evidence.execute", "执行 Evidence 操作", "operator", "high", True, True),
        CommandSpec("maintenance.preview", "预演维护操作", "admin", "medium", False, False),
        CommandSpec(
            "maintenance.execute", "执行发布、回滚或清理", "admin", "critical", True, True, True
        ),
    )
}


def command_catalog() -> list[dict[str, Any]]:
    return [asdict(spec) for spec in COMMANDS.values()]


def require_command(operation: str) -> CommandSpec:
    try:
        return COMMANDS[operation]
    except KeyError as exc:
        raise ValueError(f"Operation is not allowlisted: {operation}") from exc


def role_allows(role: str, minimum_role: str) -> bool:
    if role == "contributor":
        return minimum_role == "contributor"
    return ROLE_ORDER.get(role, -1) >= ROLE_ORDER[minimum_role]
