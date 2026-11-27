# One image for every block. The role is chosen at run time with CP_ROLE.
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.12.1 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY contracts ./contracts
COPY scenarios ./scenarios
RUN uv sync --frozen --no-dev

# The blocks need no write access and no root rights.
RUN useradd --system --uid 10001 --no-create-home pulse
USER 10001

ENV PATH="/app/.venv/bin:${PATH}"
CMD ["contract-pulse", "run"]
