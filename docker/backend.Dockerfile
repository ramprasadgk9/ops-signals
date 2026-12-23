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

# Bake the operational-memory embedding model (config.yaml memory.embedding.model) into the image,
# so the first start needs no HuggingFace download.
ENV HF_HOME=/app/.cache/huggingface
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"

COPY backend ./backend
COPY intelligence ./intelligence
COPY experiments ./experiments
COPY config.yaml config.yaml
COPY config ./config
COPY sql ./sql
COPY docs ./docs
# Ask Ops Signals answers from README.md as well as docs/ (knowledge_bootstrap.py).
COPY README.md README.md

EXPOSE 8000

CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
