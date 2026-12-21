FROM python:3.12-slim

RUN pip install --no-cache-dir uv==0.12.8

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    TED_DATA_DIR=/data

WORKDIR /app

COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY awards ./awards
RUN uv sync --locked --no-dev \
    && mkdir -p /data

# Keep one private worker alive for Dokploy Application Jobs.
CMD ["sleep", "infinity"]
