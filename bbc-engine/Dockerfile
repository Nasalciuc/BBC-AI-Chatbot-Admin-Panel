# bbc-engine: the events engine (/e → ClickHouse), built from this workspace. Not the ClickHouse server: that is
# clickhouse/, its own Railway service. One static binary on an empty image: nothing else runs in the container.
#
#   docker build -t bbc-engine bbc-engine
#   docker run -p 8080:8080 -e CLICKHOUSE_URL -e CLICKHOUSE_PASSWORD bbc-engine
FROM rust:1.97-slim AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends musl-tools \
 && rm -rf /var/lib/apt/lists/* \
 && rustup target add x86_64-unknown-linux-musl
WORKDIR /src
COPY Cargo.toml Cargo.lock rustfmt.toml ./
COPY crates ./crates
RUN cargo build --release --locked -p bbc-engine --target x86_64-unknown-linux-musl

FROM scratch
COPY --from=build /src/target/x86_64-unknown-linux-musl/release/bbc-engine /bbc-engine
# No root: the engine needs nothing but its port.
USER 65532:65532
ENV PORT=8080
EXPOSE 8080
ENTRYPOINT ["/bbc-engine"]
