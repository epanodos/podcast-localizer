"""Check tracked public files for secrets, private local paths, and unexpected binaries."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SENSITIVE_PATTERNS = [
    r"(?i)[A-Z]:[\\/]Users[\\/][^\s/\\]+",
    r"(?i)[A-Z]:[\\/]Desktop[\\/]",
    r"(?i)/Users/[A-Za-z0-9_.-]+/",
    r"gh[pousr]_[A-Za-z0-9]{25,}",
    r"sk-[A-Za-z0-9_-]{24,}",
    r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----",
    r"localizer-output\.local\.json",
    r"index_tts_runtime_03",
    r"dominic_source_170_185",
    r"tom_source_145_160",
]

ALLOWED_SUFFIXES = {".py", ".md", ".json", ".yml", ".yaml", ".toml", ".txt", ""}
FORBIDDEN_PREFIXES = ("work/", "episodes/", "checkpoints/", "deliveries/", "state/")


def check_tree(root: Path = ROOT) -> list[str]:
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
    ).decode("utf-8").split("\0")
    tracked = sorted({p for p in paths if p})
    if not tracked:
        raise SystemExit("No tracked files to check")
    errors: list[str] = []
    for name in tracked:
        path = root / name
        if not path.exists():
            continue
        if path.is_symlink() or path.suffix not in ALLOWED_SUFFIXES or path.stat().st_size > 200_000:
            errors.append(f"{name}:unexpected_file")
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeError:
            errors.append(f"{name}:not_utf8")
            continue
        if path.resolve() != Path(__file__).resolve():
            for pattern in SENSITIVE_PATTERNS:
                if re.search(pattern, content):
                    errors.append(f"{name}:sensitive_pattern:{pattern}")
                    break
        if ".local." in name or name.startswith(FORBIDDEN_PREFIXES):
            errors.append(f"{name}:private_output")
    return errors


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except OSError:
            pass
    errors = check_tree(ROOT)
    print({"root": str(ROOT), "errors": errors, "status": "passed" if not errors else "failed"})
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
