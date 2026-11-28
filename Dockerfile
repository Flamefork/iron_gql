# The Linux environment every recipe that runs the project's Python runs in:
# CI runs on Linux, and a failure only Linux shows used to surface first under
# a release tag. The justfile builds this image before each run and mounts the
# working tree at /work, so only `pyproject.toml` and `uv.lock` are baked in:
# a change to them rebuilds the dependency layer, a change to code does not.
ARG python
FROM python:${python}-slim

# git for the recipe tests' scratch repositories, just for the recipes the
# suite runs.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git just \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

# The environment lives outside /work, so the host's `.venv` under the mount is
# neither read nor touched. The container runs as the host user, who cannot
# write to it, hence the bytecode compiled here rather than at first import.
ENV UV_PROJECT_ENVIRONMENT=/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
WORKDIR /work
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-install-project
# The project itself as `uv sync` would install it, editable: a `.pth` pointing
# at the mounted source. Unlike `PYTHONPATH`, it holds in the subprocesses the
# tests start with a `PYTHONPATH` of their own.
RUN echo /work/src > "$(/venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/iron_gql.pth"
ENV PATH=/venv/bin:$PATH
