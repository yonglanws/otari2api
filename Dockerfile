FROM python:3.11-slim
WORKDIR /app
COPY otari_gateway_v2.py /app/gateway.py
ENV PYTHONUNBUFFERED=1 \
    GW_HOST=0.0.0.0 \
    GW_PORT=8077 \
    GW_ACCOUNTS=/data/accounts.jsonl \
    GW_STATE=/data/gateway_state.json \
    GW_CONFIG=/data/gateway.json
EXPOSE 8077
CMD ["python3", "/app/gateway.py"]
