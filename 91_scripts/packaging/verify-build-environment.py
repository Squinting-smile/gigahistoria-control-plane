"""Fail a Windows release build when its Python environment is not locked."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import platform
import sys

from packaging.requirements import Requirement


def main() -> int:
    lock_path = Path(__file__).resolve().parent.parent / "requirements-windows.lock.txt"
    failures: list[str] = []
    if sys.version_info[:2] != (3, 14):
        failures.append(f"Python must be 3.14, found {platform.python_version()}")
    if platform.system() != "Windows" or platform.machine().lower() not in {
        "amd64",
        "x86_64",
    }:
        failures.append(
            f"Build host must be Windows x64, found {platform.system()} {platform.machine()}"
        )

    for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        requirement = Requirement(line)
        expected = str(requirement.specifier).removeprefix("==")
        try:
            actual = version(requirement.name)
        except PackageNotFoundError:
            failures.append(f"Missing dependency: {requirement.name}=={expected}")
            continue
        if actual != expected:
            failures.append(
                f"Dependency mismatch: {requirement.name} expected {expected}, found {actual}"
            )

    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 2
    print(f"Locked build environment verified: {platform.python_version()} Windows x64")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
