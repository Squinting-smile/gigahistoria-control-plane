"""Generate the dependency and license summary included in a release bundle."""

from __future__ import annotations

from importlib.metadata import metadata, version
from pathlib import Path
import platform
import sys

from packaging.requirements import Requirement


def _single_line(value: str) -> str:
    return " ".join(value.replace("|", "/").split())


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: dependency-report.py OUTPUT")
    scripts_root = Path(__file__).resolve().parent.parent
    lock_path = scripts_root / "requirements-windows.lock.txt"
    rows: list[tuple[str, str, str]] = []
    for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        requirement = Requirement(line)
        package_metadata = metadata(requirement.name)
        license_name = (
            package_metadata.get("License-Expression")
            or package_metadata.get("License")
            or "See upstream package metadata"
        )
        rows.append(
            (
                package_metadata.get("Name", requirement.name),
                version(requirement.name),
                _single_line(license_name),
            )
        )

    lines = [
        "# Gigahistoria 第三方依赖摘要",
        "",
        "本文件由发布脚本根据锁定环境生成。许可证以各上游软件包随附文本为准。",
        "",
        f"- Python: {platform.python_version()}",
        f"- Platform: {platform.system()} {platform.machine()}",
        "",
        "| Package | Version | License |",
        "|---|---:|---|",
        *(f"| {name} | {package_version} | {license_name} |" for name, package_version, license_name in rows),
        "",
    ]
    Path(sys.argv[1]).write_text("\n".join(lines), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
