FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
WORKDIR /app
COPY pyproject.toml uv.lock scraper.py ./
RUN uv sync --frozen
VOLUME /app/output
ENTRYPOINT ["uv", "run", "scraper.py", "--output-dir", "/app/output"]
