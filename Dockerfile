FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BRIDGE_DATA_DIR=/data
RUN useradd --system --no-create-home --user-group bridge \
    && install -d -m 0700 -o bridge -g bridge /data
WORKDIR /app
COPY bridge_mcp/ bridge_mcp/
VOLUME ["/data"]
USER bridge
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import http.client,os; c=http.client.HTTPConnection('localhost',int(os.getenv('LAN_API_PORT','8766')),timeout=3); c.request('GET','/healthz'); exit(c.getresponse().status != 200)"]
CMD ["python", "-m", "bridge_mcp"]
