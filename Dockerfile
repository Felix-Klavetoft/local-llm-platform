FROM docker.io/library/python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS runtime

FROM --platform=$BUILDPLATFORM ghcr.io/astral-sh/uv:0.13.17-python3.15-trixie-slim@sha256:509ad0cc33c9d3e3f4ffc89548b43e24df0a57e22b4e555e5acd26f1dc8c243c AS packages
ARG TARGETARCH
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN case "$TARGETARCH" in amd64) machine=x86_64 ;; arm64) machine=aarch64 ;; *) echo "no packages for $TARGETARCH" >&2; exit 1 ;; esac \
	&& uv sync --locked --no-dev --no-install-project --no-build --python-platform "$machine-manylinux_2_28"

FROM runtime
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH PYTHONPATH=/app PYTHONUNBUFFERED=1
COPY --from=packages /app/.venv .venv
COPY src/local_llm_platform/__init__.py local_llm_platform/
COPY src/local_llm_platform/controller local_llm_platform/controller
COPY src/local_llm_platform/gateway local_llm_platform/gateway
COPY src/local_llm_platform/keys local_llm_platform/keys
COPY src/local_llm_platform/quality local_llm_platform/quality
COPY src/local_llm_platform/releases local_llm_platform/releases
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "--factory", "local_llm_platform.gateway.app:create_app", "--host=0.0.0.0", "--port=8000", "--timeout-keep-alive=75", "--no-proxy-headers"]
