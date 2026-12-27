# Streamable-HTTP deployment: run next to MCPHub and register it by URL.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Project provenance: labels inherited from the base image describe uv/base,
# not this project. Identify this repo and the built revision explicitly.
# CI passes --build-arg OCI_VCS_REF=<commit-sha> on the publish builds.
ARG OCI_VCS_REF="unknown"
ARG OCI_VCS_REPO="https://github.com/clsferguson/hermes-kanban-mcp"
LABEL org.opencontainers.image.title="hermes-kanban-mcp" \
      org.opencontainers.image.description="MCP server exposing a curated subset of the Hermes Agent Kanban API (list, show, create-to-triage, comment, unblock)." \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="${OCI_VCS_REPO}" \
      org.opencontainers.image.url="${OCI_VCS_REPO}" \
      org.opencontainers.image.revision="${OCI_VCS_REF}"

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --extra events
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --extra events

ENV MCP_TRANSPORT=streamable-http MCP_HOST=0.0.0.0 MCP_PORT=8000
EXPOSE 8000
USER nobody
CMD ["/app/.venv/bin/hermes-kanban-mcp"]
