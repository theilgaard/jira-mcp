FROM python:3.12-slim

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Copy dependency manifests first for layer caching
COPY pyproject.toml ./

# Install dependencies into the system Python (no venv needed in container)
RUN uv pip install --system --no-cache "mcp[cli]>=1.2.0" "httpx>=0.27.0"

# Copy application source
COPY server.py ./

# stdio MCP — VS Code connects via stdin/stdout
CMD ["python", "server.py"]
