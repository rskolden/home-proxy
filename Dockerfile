FROM python:3.13-alpine

# tzdata: local times in TZ. The program itself needs only the standard library.
RUN apk add --no-cache tzdata \
 && adduser -D -H -u 10001 parking \
 && mkdir -p /data /app \
 && chown parking:parking /data

COPY --chown=root:root --chmod=644 parking_proxy.py /app/parking_proxy.py

ENV PUBLIC_BIND=0.0.0.0:8099 \
    PUSH_BIND=0.0.0.0:8098 \
    STATE_FILE=/data/state.json \
    LANGUAGE=en \
    TZ=UTC \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001
VOLUME ["/data"]
EXPOSE 8099 8098

# Healthy when the page port accepts connections.
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8099), 3)"

CMD ["python", "-I", "/app/parking_proxy.py"]
