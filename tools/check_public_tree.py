"""Check tracked public text for obvious secrets and private local paths; not a security certification."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    paths = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
    errors = []
    if not any(paths):
        raise SystemExit('No tracked files to check')
    patterns = [r'(?i)[A-Z]:[\\/]Users[\\/][^\s/\\]+',
                r'(?i)[A-Z]:[\\/]Desktop[\\/]',
                r'gh[pousr]_[A-Za-z0-9]{25,}', r'sk-[A-Za-z0-9_-]{24,}',
                r'-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----']
    allowed = {'.py', '.md', '.json', '.yml', '.yaml', '.toml', ''}
    for name in filter(None, paths):
        path = ROOT / name
        if path.is_symlink() or path.suffix not in allowed or path.stat().st_size > 200000:
            errors.append(name + ':unexpected_file')
            continue
        try:
            content = path.read_text(encoding='utf-8')
        except UnicodeError:
            errors.append(name + ':not_utf8'); continue
        if any(re.search(pattern, content) for pattern in patterns):
            errors.append(name + ':sensitive_pattern')
        if '.local.' in name or name.startswith(('work/', 'episodes/', 'checkpoints/')):
            errors.append(name + ':private_output')
    print({'tracked_files': len(list(filter(None, paths))), 'errors': errors})
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
