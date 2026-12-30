# Host orchestrator, Plaid sync, UDS tool helper, and Discord bot image.
# Runs on the host side (outside the agent sandbox) and holds host-only credentials
# via environment variables or Docker secrets — never baked into this image.
FROM python:3.12-slim
USER root

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FINANCE_METHOD_DIR=/app/method

# Install docker-cli so DockerSandboxRuntime can spawn ephemeral runsc/runc
# sandbox containers via the host Docker socket.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
    && chmod a+r /etc/apt/keyrings/docker.asc \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
       > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY method/ ./method/

RUN pip install --no-cache-dir .

ENTRYPOINT ["finance-bot"]
CMD ["bot", "run"]
