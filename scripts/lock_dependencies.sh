#!/usr/bin/env bash
# Writes requirements.lock: the exact version and checksum of every library the backend image
# and CI install, for Linux on x86_64 and arm64 with Python 3.12 (the images' Python).
#
# requirements.txt stays the list of what Ops Signals needs (with >=). The lock is what gets
# installed, so every build gets the same libraries until someone refreshes it on purpose.
#
# Refresh: run this script, run the tests (pytest -q, then CI), and commit requirements.lock.
# Keep a version: pass a constraints file, for example the current lock's versions:
#   scripts/lock_dependencies.sh constraints.txt
# Needs uv (https://docs.astral.sh/uv/).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONSTRAINTS="${1:-}"

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is not installed. Install it from https://docs.astral.sh/uv/ and run this again." >&2
  exit 1
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

python3 - "$ROOT/requirements.txt" "$WORK/pyproject.toml" "$CONSTRAINTS" <<'EOF'
import sys

requirements, target, constraints = sys.argv[1], sys.argv[2], sys.argv[3]
deps = [line.strip() for line in open(requirements) if line.strip() and not line.startswith("#")]
# torch comes from PyTorch's CPU-only index: PyPI's default Linux wheel pulls in several GB of
# CUDA libraries the backend never uses.
deps.append("torch")
pins = []
if constraints:
    pins = [line.strip() for line in open(constraints) if line.strip() and not line.startswith("#")]

def toml_list(items):
    return "[\n" + "".join(f'  "{item}",\n' for item in items) + "]"

open(target, "w").write(f"""[project]
name = "ops-signals-lock"
version = "0"
requires-python = "==3.12.*"
dependencies = {toml_list(deps)}

[tool.uv]
environments = [
  "sys_platform == 'linux' and platform_machine == 'x86_64'",
  "sys_platform == 'linux' and platform_machine == 'aarch64'",
]
constraint-dependencies = {toml_list(pins)}

[tool.uv.sources]
torch = {{ index = "pytorch-cpu" }}

[[tool.uv.index]]
name = "pytorch-cpu"
url = "https://download.pytorch.org/whl/cpu"
explicit = true
""")
EOF

(cd "$WORK" && uv lock --quiet && uv export --quiet --no-emit-project --no-dev \
  --format requirements-txt --no-header -o requirements.lock)

{
  echo "# Exact versions and checksums of every library the backend image and CI install."
  echo "# Linux (x86_64, arm64), Python 3.12. Made from requirements.txt by"
  echo "# scripts/lock_dependencies.sh: don't edit by hand, run the script and the tests."
  echo "# Install: pip install --require-hashes --no-deps -r requirements.lock"
  echo "--extra-index-url https://download.pytorch.org/whl/cpu"
  echo
  cat "$WORK/requirements.lock"
} > "$ROOT/requirements.lock"

echo "Wrote $ROOT/requirements.lock ($(grep -cE '^[A-Za-z0-9]' "$ROOT/requirements.lock") libraries)."
