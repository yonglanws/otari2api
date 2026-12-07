FROM python:3.11-slim

WORKDIR /app

COPY otari_gateway /app/otari_gateway

ENV PYTHONUNBUFFERED=1 \
    GW_HOST=0.0.0.0 \
    GW_PORT=8077 \
    GW_ACCOUNTS=/data/accounts.jsonl \
    GW_STATE=/data/gateway_state.json \
    GW_CONFIG=/data/gateway.json

EXPOSE 8077

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8077/healthz', timeout=3).status == 200 else 1)"

CMD ["python3", "-m", "otari_gateway"]
