#!/usr/bin/env bash
# For maintainers, not for the Pi: rebuilds deploy/tinyasr/libtinyasr-*.so from the pinned TinyASR sources.
# TinyASR publishes no binaries, and a Rust toolchain on the Pi would take about a gigabyte. Needs Docker.
set -euo pipefail

TINYASR_COMMIT="c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
RUST_IMAGE="rust:1.95-slim-trixie" # the same Debian release as on the Pi, so that the library fits its glibc
TARGET="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tinyasr"

mkdir -p "$TARGET"
docker run --rm -e COMMIT="$TINYASR_COMMIT" -e OWNER="$(id -u):$(id -g)" -v "$TARGET:/out" "$RUST_IMAGE" bash -euc '
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates git \
        gcc-aarch64-linux-gnu libc6-dev-arm64-cross > /dev/null
    rustup --quiet target add aarch64-unknown-linux-gnu
    git init -q /src && cd /src
    git remote add origin https://github.com/dkaraush/tinyasr
    git config core.sparseCheckout true
    printf "/src/\n/Cargo.toml\n/LICENSE\n" > .git/info/sparse-checkout  # without the models
    git fetch -q --depth 1 --filter=blob:none origin "$COMMIT"
    git checkout -q FETCH_HEAD
    export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc
    pids=()
    for arch in aarch64 x86_64; do
        cargo rustc --quiet --release --lib --features c-api --crate-type cdylib --target-dir "/build/$arch" \
            --target "$arch-unknown-linux-gnu" -- -C strip=symbols &
        pids+=($!)
    done
    for pid in "${pids[@]}"; do wait "$pid"; done
    for arch in aarch64 x86_64; do
        install -m 644 "/build/$arch/$arch-unknown-linux-gnu/release/libtinyasr.so" "/out/libtinyasr-$arch.so"
    done
    install -m 644 LICENSE /out/LICENSE
    chown "$OWNER" /out/*'
ls -lh "$TARGET"
