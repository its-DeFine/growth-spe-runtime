FROM ghcr.io/astral-sh/uv:0.10.7@sha256:edd1fd89f3e5b005814cc8f777610445d7b7e3ed05361f9ddfae67bebfe8456a AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS dependencies
WORKDIR /opt/spe
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
ENV UV_PYTHON_DOWNLOADS=never
RUN uv sync --frozen --no-dev --no-install-project --no-build --no-cache --python /usr/local/bin/python3

# The existing subscription adapter invokes the release CLI directly.
RUN python -c "import urllib.request; urllib.request.urlretrieve('https://github.com/openai/codex/releases/download/rust-v0.173.0/codex-x86_64-unknown-linux-musl.tar.gz', '/tmp/codex.tgz')" \
    && echo '9f2e6e3cc1979d74c262aab702db9c1140d3c7480594e7bc02955544ccd24619  /tmp/codex.tgz' | sha256sum -c - \
    && tar -xOzf /tmp/codex.tgz codex-x86_64-unknown-linux-musl > /usr/local/bin/codex \
    && chmod 0755 /usr/local/bin/codex \
    && rm /tmp/codex.tgz

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG SPE_REVISION
LABEL org.opencontainers.image.revision=$SPE_REVISION
WORKDIR /opt/spe
ENV PATH="/opt/spe/.venv/bin:$PATH" PYTHONPATH=/opt/spe/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=dependencies /opt/spe/.venv /opt/spe/.venv
COPY --from=dependencies /usr/local/bin/codex /usr/local/bin/codex
COPY LICENSE NOTICE ./
COPY src/spe_runtime ./src/spe_runtime
RUN groupadd --gid 10001 spe && useradd --uid 10001 --gid 10001 --home-dir /tmp --no-create-home spe
USER 10001:10001
RUN test "$(codex --version)" = "codex-cli 0.173.0" \
    && codex exec --json --skip-git-repo-check --sandbox read-only --ephemeral --ignore-user-config --ignore-rules \
       --disable shell_tool --disable unified_exec --disable apps --disable plugins -c 'web_search="disabled"' \
       -m sample --help > /dev/null \
    && python -m spe_runtime.v2.guest_cadence --help > /dev/null \
    && python -m spe_runtime.v2.guest_review serve --help > /dev/null
ENTRYPOINT ["/bin/sh", "-c", "umask 077; exec \"$@\"", "spe"]
