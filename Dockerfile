# Alpine has far fewer packages than Debian, and so far fewer known vulnerabilities.
FROM python:3.15-alpine AS base
ENV PYTHONUNBUFFERED=1 PORT=8585 CONFIG_DIR=/config
# SQLite before 3.55 has known vulnerabilities, and this Alpine doesn't have a newer one yet.
RUN apk upgrade --no-cache && apk add --no-cache libmediainfo \
 && apk add --no-cache --repository=https://dl-cdn.alpinelinux.org/alpine/edge/main "sqlite-libs>=3.55.0"
WORKDIR /app
COPY requirements.txt .
# pymediainfo has no ready-made package for Alpine. It is only Python, and finds the libmediainfo from above.
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
    --only-binary=:all: --no-binary=pymediainfo -r requirements.txt
COPY dupdetect dupdetect
RUN python -m compileall -q dupdetect && python -c "from pymediainfo import MediaInfo; assert MediaInfo.can_parse()"

# Only for development: docker build --target test -t duplicatedectarr-test . && docker run --rm duplicatedectarr-test
FROM base AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check -r requirements-dev.txt && adduser -D dev
COPY tests tests
COPY tools tools
USER dev
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]

FROM base
# Nothing is installed after this, and pip has had vulnerabilities of its own.
RUN pip uninstall -y -q --root-user-action=ignore pip && rm -rf /usr/local/lib/python3.*/ensurepip
EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3 CMD ["python", "-m", "dupdetect.server.health"]
CMD ["python", "-m", "dupdetect.server"]
