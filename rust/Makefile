.PHONY: build test clean lint fmt

# Every target covers both the default build (what runtime containers run)
# and `--all-features` (the `connect` host agent, JEP-0021).

build:
	cargo build --workspace
	cargo build --workspace --all-features

test:
	cargo test --workspace
	cargo test --workspace --all-features

clean:
	cargo clean

lint:
	cargo clippy --workspace --all-targets -- -D warnings
	cargo clippy --workspace --all-targets --all-features -- -D warnings

fmt:
	cargo fmt --all -- --check
