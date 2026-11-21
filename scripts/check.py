"""Run from the project venv: python scripts/check.py."""

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def main():
    env = os.environ.copy()
    env["DJANGO_SETTINGS_MODULE"] = "config.settings_checks"
    commands = [
        [sys.executable, "-m", "ruff", "check", "--config", "pyproject.toml", "."],
        ["docker", "compose", "-f", "compose.checks.yaml", "up", "-d", "--wait",
         "--wait-timeout", "90"],
        [sys.executable, "manage.py", "check"],
        [sys.executable, "manage.py", "makemigrations", "--check", "--dry-run"],
        [sys.executable, "manage.py", "test", "--keepdb", "--noinput"],
    ]
    for command in commands:
        print("\n> " + " ".join(command), flush=True)
        try:
            result = subprocess.run(command, cwd=ROOT, env=env, check=False)
        except FileNotFoundError:
            print("Required executable is missing; see README.md.", file=sys.stderr)
            return 1
        if result.returncode:
            return result.returncode
    print("\nAll checks passed (isolated PostgreSQL).", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
