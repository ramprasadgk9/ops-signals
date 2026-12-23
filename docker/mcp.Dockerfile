FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements.lock pyproject.toml ./
# requirements.lock pins the exact version and checksum of every library (scripts/lock_dependencies.sh),
# so every build installs the same set. It takes torch from PyTorch's CPU-only index: PyPI's default
# linux/amd64 wheel bundles several GB of CUDA libraries the backend never uses.
RUN pip install --require-hashes --no-deps -r requirements.lock

COPY backend ./backend
COPY intelligence ./intelligence
COPY experiments ./experiments
COPY config.yaml config.yaml
COPY config ./config
COPY docs ./docs
# Ask Ops Signals answers from README.md as well as docs/ (knowledge_bootstrap.py).
COPY README.md README.md

CMD ["python", "-m", "backend.app.mcp_server"]
