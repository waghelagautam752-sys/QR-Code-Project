# Rust OTP core and Freefall rehearsal

This branch ports the deterministic OTP code derivation and comparison to Rust. It does **not** replace the FastAPI service or the PostgreSQL queue. Student opt-in, expiry, one-time verification, guess limits, and pacing still belong to that existing service. The Rust command-line executable is a **test fixture**: it always uses a public dummy key. Do not wire it into production or give it real challenge data.

## Replay against the existing backend

[Rust Anything](https://github.com/erkamyaman/rust-anything) checks parity; it is not a web framework or an automatic rewrite. Its whole-app analysis identified FastAPI/Uvicorn as a rewrite boundary, so this change tests the OTP algorithm separately before switching any production callers.

From the repo root with Rust, Node/npm and the project's Python environment active:

```sh
cargo test --locked --manifest-path rust/otp-core/Cargo.toml
cargo build --locked --manifest-path rust/otp-core/Cargo.toml
npm exec --yes --package=rust-anything@6.1.0 -- rust-anything app record . \
  --name envision-otp-core --inputs rust/otp-core/cases.jsonl --no-traps \
  -- python3 rust/otp-core/python_reference.py
npm exec --yes --package=rust-anything@6.1.0 -- rust-anything app replay . \
  --build rust/otp-core/target/debug/envision-otp-core
```

The 12 synthetic cases cover exact bytes, leading zeros, non-ASCII input, valid and invalid codes, and bad commands. Generated reports are local in `rust/app-cases/`. Never record real OTPs, keys, or recipient data.

## Linux Freefall rehearsal

This is an end-to-end **local simulation**, not WhatsApp Web automation. Freefall opens a new chat in a GTK fixture, enters a reserved fictional number, saves the mock contact, and simulates one delivery. The fixture calls the Rust binary to check the synthetic OTP. It has no network or messaging code. The script verifies persisted fixture state rather than relying on the agent's completion message.

Requirements: [Freefall Linux AppImage v0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) (verify against the release `SHA256SUMS`), Xvfb, XFWM4, D-Bus, AT-SPI, and system Python with GTK 3 (`python3-gi` and `gir1.2-gtk-3.0` on Debian). The AppImage needs the system `libpipewire-0.3.so.0`, even with X11. If FUSE isn't available, extract the AppImage with `--appimage-extract` and set `FREEFALL` to the absolute path of `squashfs-root/AppRun` instead.

Install the Python brain into a dedicated environment, then run from the repo root:

```sh
python3 -m venv /tmp/envision-freefall-venv
/tmp/envision-freefall-venv/bin/pip install \
  'git+https://github.com/walidboulanouar/freefall@8fc22dd0255aebf05d1aa777dd2920ebdcdd472a'
FREEFALL=/absolute/path/to/Freefall-linux-x86_64.AppImage \
FREEFALL_PYTHON=/tmp/envision-freefall-venv/bin/python \
  bash tools/otp-rehearsal/run.sh
```

The script uses a fresh Xvfb display, a private D-Bus session, a loopback brain, a scripted planner with no hosted model, and Freefall's Private/Background mode scoped to the fixture process. The numbered accessibility controls target only this fixture. Live WhatsApp navigation, contact creation, delivery and throughput have not been tested. This isn't a benchmark for 2,000 OTPs.

For a live pilot, use a consenting test recipient and the approved authentication template in [the Cloud API runbook](WHATSAPP_OTP.md). A production Rust migration should replay the HTTP and PostgreSQL state transitions before replacing any existing service or worker. More desktops would not raise the account's messaging allowance; the three machines should continue sharing one backend and queue.
