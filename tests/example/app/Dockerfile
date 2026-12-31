ARG BUILD_FROM=alpine:3.23
# hadolint ignore=DL3006
FROM ${BUILD_FROM}

# hadolint ignore=DL3018
RUN apk add --no-cache py3-aiohttp
COPY app.py /

HEALTHCHECK --interval=2s --start-period=30s --start-interval=1s \
    CMD wget -q -O /dev/null http://127.0.0.1:8099/ || exit 1

CMD ["python3", "-u", "/app.py"]
