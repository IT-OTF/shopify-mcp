FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md requirements-railway.txt ./
COPY src/ src/
RUN pip install --no-cache-dir -c requirements-railway.txt '.[remote]' \
    && useradd --create-home --uid 10001 mcpuser
USER mcpuser
CMD ["python", "-m", "scalably_shopify_mcp.remote"]
