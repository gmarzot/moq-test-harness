#!/bin/sh
# Release build of the Quinn driver: target/release/quinn-driver
set -eu
cd "$(dirname "$0")"
CARGO=${CARGO:-$(command -v cargo || echo "$HOME/.cargo/bin/cargo")}
"$CARGO" build --release --locked
echo "$(pwd)/target/release/quinn-driver"
