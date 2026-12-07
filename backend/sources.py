"""Read a few lines of local source around a stack frame for the console."""

from __future__ import annotations

from pathlib import Path


def source_snippet(source_root: str, file_name: str, line: int, radius: int = 3) -> str:
    if not source_root or not file_name or line <= 0:
        return ""
    root = Path(source_root)
    if not root.is_dir():
        return ""
    name = Path(file_name).name  # never follow a path from the stack trace
    for path in [root / name, *root.rglob(name)]:
        if not path.is_file():
            continue
        rows = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, line - radius)
        end = min(len(rows), line + radius)
        return "\n".join(f"{index}: {rows[index - 1]}" for index in range(start, end + 1))
    return ""
