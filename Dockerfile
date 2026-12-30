FROM docker.io/library/python:3.13-slim AS build
WORKDIR /app
RUN pip install --no-cache-dir uv==0.12.19
COPY pyproject.toml uv.lock LICENSE ./
COPY sdk/python/ sdk/python/
COPY src/ src/
RUN uv sync --frozen --no-dev --no-editable --python /usr/local/bin/python && \
    .venv/bin/python -c 'from aftercheck_server import api' && \
    grep -Fqx 'Copyright (c) 2026 techytcm' LICENSE

FROM docker.io/library/python:3.13-slim
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /app/.venv .venv
COPY LICENSE ./
COPY examples/ examples/
COPY scripts/demo.py scripts/demo.py
RUN mkdir -p /app/mounts && touch /app/mounts/database /app/mounts/signing
USER 10001:10001
CMD ["aftercheck","api"]
