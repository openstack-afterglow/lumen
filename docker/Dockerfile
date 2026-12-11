ARG AFTERGLOW_CRYPTO_REF=""

# Compile on the builder architecture, targeting each image's own platform.
# The Go module and sums pin the provider source independently of Python wheels.
FROM --platform=$BUILDPLATFORM golang:1.27.3 AS lumen-bifrost-builder
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY runtime/bifrost/go.mod runtime/bifrost/go.sum ./
RUN go mod download
COPY runtime/bifrost/ ./
RUN case "$TARGETOS/$TARGETARCH" in linux/amd64|linux/arm64) ;; *) exit 1 ;; esac \
    && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
       go build -mod=readonly -trimpath -buildvcs=false -o /out/lumen-bifrost ./cmd/lumen-bifrost

FROM python:3.12-slim AS lumen-builder
ARG AFTERGLOW_CRYPTO_REF=""

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    && rm -rf /var/lib/apt/lists/*

# Pinned by tag and index digest and copied after the apt layer: a floating uv
# tag changes digest often and otherwise invalidates the build-essential layer
# (~106s under arm64 QEMU). Bump the tag and digest together by hand.
COPY --from=ghcr.io/astral-sh/uv:0.12.18@sha256:3adc3706091ce7c2fe595e669628caedd6d951551b92b258b7e7dbe06d9440bc /uv /uvx /bin/

# Workspace manifests first so the frozen dependency layer caches independently of sources.
COPY pyproject.toml uv.lock LICENSE ./
COPY packages/lumen-plugin-api/pyproject.toml ./packages/lumen-plugin-api/pyproject.toml
COPY plugins/database-mariadb/pyproject.toml ./plugins/database-mariadb/pyproject.toml
COPY plugins/memory-default/pyproject.toml ./plugins/memory-default/pyproject.toml
COPY plugins/tools-default/pyproject.toml ./plugins/tools-default/pyproject.toml
COPY plugins/skills-default/pyproject.toml ./plugins/skills-default/pyproject.toml
COPY plugins/mcp-default/pyproject.toml ./plugins/mcp-default/pyproject.toml
RUN uv sync --locked --extra service --no-dev --no-install-project --no-install-workspace

COPY lumen/ ./lumen/
COPY lumen_console/ ./lumen_console/
COPY packages/lumen-plugin-api/ ./packages/lumen-plugin-api/
COPY plugins/ ./plugins/
RUN uv sync --locked --extra service --no-dev
RUN if [ -n "$AFTERGLOW_CRYPTO_REF" ]; then \
    uv pip install --python /app/.venv/bin/python --reinstall-package afterglow-crypto --no-deps "afterglow-crypto @ git+https://github.com/openstack-afterglow/afterglow-crypto.git@$AFTERGLOW_CRYPTO_REF"; \
    fi

FROM lumen-builder AS lumen-test-builder
ARG AFTERGLOW_CRYPTO_REF=""

COPY tests/ ./tests/
RUN uv sync --locked --extra service --extra dev
RUN if [ -n "$AFTERGLOW_CRYPTO_REF" ]; then \
    uv pip install --python /app/.venv/bin/python --reinstall-package afterglow-crypto --no-deps "afterglow-crypto @ git+https://github.com/openstack-afterglow/afterglow-crypto.git@$AFTERGLOW_CRYPTO_REF"; \
    fi

FROM python:3.12-slim AS lumen-runtime

WORKDIR /app

# The user, directories and their ownership come before the source COPYs so
# this layer stays cached across code changes. COPY --chown replaces a
# recursive chown, which copied the whole venv into another layer.
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && adduser --disabled-password --gecos "" appuser \
    && adduser appuser root \
    && mkdir -p /data /seed /app/.venv /app/lumen /app/lumen_console /app/packages/lumen-plugin-api /app/plugins \
    && chown appuser:appuser /app /app/.venv /app/lumen /app/lumen_console /app/packages /app/packages/lumen-plugin-api /app/plugins /data /seed

COPY --from=lumen-builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --from=lumen-bifrost-builder /out/lumen-bifrost /usr/local/bin/lumen-bifrost
COPY --from=lumen-bifrost-builder /src/NOTICE /src/LICENSE /usr/share/doc/lumen-bifrost/
COPY --chown=appuser:appuser pyproject.toml uv.lock LICENSE ./
COPY --chown=appuser:appuser lumen/ ./lumen/
COPY --chown=appuser:appuser lumen_console/ ./lumen_console/
COPY --chown=appuser:appuser packages/lumen-plugin-api/ ./packages/lumen-plugin-api/
COPY --chown=appuser:appuser plugins/ ./plugins/

ENV PATH="/app/.venv/bin:$PATH"

USER appuser

# Compiled as appuser so __pycache__ keeps appuser ownership.
RUN python -m compileall -q lumen

# Import the actual migration entry point without opening a database connection.
# This catches missing workspace distributions or editable sources before deployment.
RUN python -m lumen.scripts.migrate --help
RUN lumen-bifrost --version

FROM lumen-runtime AS lumen-api
CMD ["uvicorn", "lumen.main:app", "--host", "0.0.0.0", "--port", "8012"]

FROM lumen-runtime AS lumen-worker
CMD ["python", "-m", "lumen.worker"]

FROM lumen-runtime AS lumen-controller
# The controller alone receives cloud application credentials; it shares the trusted
# runtime stage but never the sandbox stage below.
CMD ["python", "-m", "lumen.controller"]

FROM python:3.12-slim AS lumen-test

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl openssl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && adduser --disabled-password --gecos "" appuser \
    && adduser appuser root \
    && mkdir -p /data /seed /app/.venv /app/lumen /app/lumen_console /app/packages/lumen-plugin-api /app/plugins /app/tests \
    && chown appuser:appuser /app /app/.venv /app/lumen /app/lumen_console /app/packages /app/packages/lumen-plugin-api /app/plugins /app/tests /data /seed

COPY --from=lumen-test-builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --from=lumen-bifrost-builder /out/lumen-bifrost /usr/local/bin/lumen-bifrost
COPY --from=lumen-bifrost-builder /src/NOTICE /src/LICENSE /usr/share/doc/lumen-bifrost/
COPY --chown=appuser:appuser pyproject.toml uv.lock LICENSE ./
COPY --chown=appuser:appuser lumen/ ./lumen/
COPY --chown=appuser:appuser lumen_console/ ./lumen_console/
COPY --chown=appuser:appuser packages/lumen-plugin-api/ ./packages/lumen-plugin-api/
COPY --chown=appuser:appuser plugins/ ./plugins/
COPY --chown=appuser:appuser tests/ ./tests/
# SDK HTTP clients need only imports; avoid an extra unpinned build-backend fetch.
# OpenAI and Pillow already come from the frozen service dependency layer.
COPY --chown=appuser:appuser sdk/lumen_sdk/ ./sdk/lumen_sdk/

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/app/sdk"

USER appuser

RUN python -m compileall -q lumen tests
RUN lumen-bifrost --version

CMD ["pytest", "-m", "system", "tests/system"]

# ---------------------------------------------------------------------------
# Standalone sandbox image: only the lumen-sandbox wheel, never the service extra,
# credentials or the trusted runtime stage. Contract: packages/lumen-sandbox/IMAGE.md.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS lumen-sandbox-builder

WORKDIR /build
COPY --from=ghcr.io/astral-sh/uv:0.12.18@sha256:3adc3706091ce7c2fe595e669628caedd6d951551b92b258b7e7dbe06d9440bc /uv /uvx /bin/
COPY packages/lumen-sandbox/ ./packages/lumen-sandbox/
RUN uv build --wheel --out-dir /wheels ./packages/lumen-sandbox

FROM python:3.12-slim AS lumen-sandbox-python-tools

COPY packages/lumen-sandbox/tools/*-requirements.lock /tmp/lumen-tool-locks/
RUN set -eu; \
    for lock in /tmp/lumen-tool-locks/*-requirements.lock; do \
      profile="$(basename "$lock" -requirements.lock)"; \
      venv="/opt/lumen-tools/$profile"; \
      python3.12 -m venv "$venv"; \
      "$venv/bin/python" -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r "$lock"; \
    done; \
    chmod -R a+rX,go-w /opt/lumen-tools
COPY packages/lumen-sandbox/tools/markitdown_server.py /opt/lumen-tools/markitdown_server.py

FROM python:3.12-slim AS lumen-sandbox
ARG TARGETARCH
ARG NODE_VERSION=24.21.0
ARG NODE_SHA256_AMD64=fd8e59d5a511510f6a298afb548f18c7d2b1be404d8b4a27d94fbe49f56cb2d6
ARG NODE_SHA256_ARM64=6ad1325edbdb5649c379b75a237147a666c95d4f9ae8d340fef2d1575d289ad2
# Keep Chromium's sandbox enabled unless the operator explicitly qualifies an
# alternative image on the target runtime (see IMAGE.md).
ARG PLAYWRIGHT_CHROMIUM_SANDBOX=true

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends \
    bubblewrap \
    ca-certificates \
    curl \
    mount \
    nftables \
    xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Pinned Node LTS with a per-architecture checksum; an unsupported architecture fails loudly.
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) node_arch=x64; expected="$NODE_SHA256_AMD64" ;; \
      arm64) node_arch=arm64; expected="$NODE_SHA256_ARM64" ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    archive="node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
    curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/${archive}" -o "/tmp/${archive}"; \
    echo "${expected}  /tmp/${archive}" | sha256sum -c -; \
    mkdir -p /opt/node; \
    tar -xJf "/tmp/${archive}" -C /opt/node --strip-components=1; \
    rm -f "/tmp/${archive}"; \
    ln -s /opt/node/bin/node /usr/bin/node; \
    ln -sf /usr/local/bin/python3.12 /usr/bin/python3.12; \
    /usr/bin/node --version | grep -qx "v${NODE_VERSION}"; \
    /usr/bin/python3.12 --version

COPY packages/lumen-sandbox/tools/ /opt/lumen-tools/
COPY --from=lumen-sandbox-python-tools /opt/lumen-tools/ /opt/lumen-tools/
RUN set -eu; \
    case "$PLAYWRIGHT_CHROMIUM_SANDBOX" in true|false) ;; \
      *) echo "PLAYWRIGHT_CHROMIUM_SANDBOX must be true or false" >&2; exit 1 ;; \
    esac; \
    cd /opt/lumen-tools; \
    /opt/node/bin/npm ci --omit=dev --ignore-scripts --no-audit --no-fund; \
    /usr/bin/node node_modules/playwright/cli.js install --with-deps --no-shell chromium; \
    /usr/bin/node -e 'const fs = require("node:fs"); const { chromium } = require("playwright"); fs.symlinkSync(chromium.executablePath(), "/opt/ms-playwright/chromium");'; \
    PLAYWRIGHT_CHROMIUM_SANDBOX="$PLAYWRIGHT_CHROMIUM_SANDBOX" /usr/bin/node -e 'const fs = require("node:fs"); const p = "/opt/lumen-tools/playwright.config.json"; const c = JSON.parse(fs.readFileSync(p, "utf8")); c.browser.launchOptions.chromiumSandbox = process.env.PLAYWRIGHT_CHROMIUM_SANDBOX === "true"; fs.writeFileSync(p, JSON.stringify(c, null, 2) + "\n");'; \
    chmod -R a+rX,go-w /opt/lumen-tools /opt/ms-playwright; \
    rm -rf /root/.npm /var/lib/apt/lists/*

COPY --from=lumen-sandbox-builder /wheels /wheels
RUN python -m pip install --no-cache-dir /wheels/lumen_sandbox-*.whl \
    && rm -rf /wheels \
    && groupadd --system --gid 4300 sandbox-workload \
    && useradd --system --uid 4300 --gid 4300 --no-create-home --shell /usr/sbin/nologin sandbox-workload \
    && mkdir -p /var/lib/lumen-sandbox /run/lumen-sandbox/workspaces \
    && chmod 0700 /var/lib/lumen-sandbox \
    && chmod 0711 /run/lumen-sandbox /run/lumen-sandbox/workspaces

ENV SANDBOX_STATE_DIR=/var/lib/lumen-sandbox \
    SANDBOX_WORKSPACE_DIR=/run/lumen-sandbox/workspaces/current \
    SANDBOX_CGROUP_PARENT=/sys/fs/cgroup/lumen-sandbox \
    SANDBOX_WORKLOAD_UID=4300 \
    SANDBOX_WORKLOAD_GID=4300 \
    SANDBOX_NODE_MAJOR=24 \
    SANDBOX_NODE_VERSION=${NODE_VERSION} \
    SANDBOX_BOOTSTRAP_FILE=/var/lib/lumen-sandbox/bootstrap/token \
    SANDBOX_PORT=8013

# MCP relative artifact filenames must resolve inside the per-run mount.
WORKDIR /work

# The manager must run as root to create namespaces/cgroups; workloads never do.
USER root
CMD ["lumen-sandbox"]

