# syntax=docker/dockerfile:1

FROM rust:1.86.0-bookworm AS native-builder
WORKDIR /src
COPY pyproject.toml uv.lock README.md /src/
COPY src /src/src
COPY adapters /src/adapters

RUN cargo build --locked --release \
      --manifest-path adapters/pumpkin-region/native/Cargo.toml \
      --target-dir /out/region \
 && cargo build --locked --release \
      --manifest-path adapters/pumpkin-worldgen/native/Cargo.toml \
      --target-dir /out/worldgen

FROM ghcr.io/astral-sh/uv:0.6.14 AS uv-bin

FROM eclipse-temurin:21.0.7_6-jdk-noble
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    HOME=/tmp \
    UV_CACHE_DIR=/tmp/uv-cache

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

COPY --from=uv-bin /uv /uvx /usr/local/bin/

WORKDIR /app
COPY --from=native-builder /src /app
COPY --from=native-builder /out/region/release/libmcbench_pumpkin_zlib.so /opt/featherforge-native/libmcbench_pumpkin_zlib.so
COPY --from=native-builder /out/worldgen/release/libmcbench_pumpkin_worldgen.so /opt/featherforge-native/libmcbench_pumpkin_worldgen.so

RUN uv sync --locked --no-dev \
 && uv run python -c "from pathlib import Path; from mcbench.server import build_observer; build_observer(Path(\"/opt/java/openjdk\"), Path(\"/opt/featherforge-native/observer\"))"

COPY --from=stack entrypoint.sh /usr/local/bin/featherforge-entrypoint
RUN chmod 755 /usr/local/bin/featherforge-entrypoint \
 && chown -R 1000:1000 /app /opt/featherforge-native

EXPOSE 25565/tcp
ENTRYPOINT ["/usr/local/bin/featherforge-entrypoint"]
