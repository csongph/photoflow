from __future__ import annotations

import subprocess
import sys


tracked = subprocess.run(
    ["git", "ls-files", "-z"], check=True, capture_output=True
).stdout.decode("utf-8", errors="strict").split("\0")
allowed_env_examples = {".env.example", ".env.render.example"}
forbidden = []
for path in filter(None, tracked):
    name = path.rsplit("/", 1)[-1].lower()
    if name in allowed_env_examples:
        continue
    if name == ".env" or name.startswith(".env.") or name.endswith(".db") or ".sqlite" in name:
        forbidden.append(path)

if forbidden:
    print("Tracked secret or database files are forbidden:", file=sys.stderr)
    print("\n".join(f"  {path}" for path in forbidden), file=sys.stderr)
    raise SystemExit(1)

print("No tracked .env, database, or SQLite files found.")
