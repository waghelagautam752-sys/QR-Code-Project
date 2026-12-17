# Rust OTP core parity fixture

`rust/otp-core/` ports the deterministic OTP derivation and comparison. The live Cloud API sender, FastAPI service, and PostgreSQL queue remain in Python. The binary is a test fixture with a public dummy key, not a production service.

With Rust, npm and the project's Python environment active, run from the repository root:

```sh
cargo test --locked --manifest-path rust/otp-core/Cargo.toml
cargo build --locked --manifest-path rust/otp-core/Cargo.toml
npm exec --yes --package=rust-anything@6.1.0 -- rust-anything app record . \
  --name envision-otp-core --inputs rust/otp-core/cases.jsonl --no-traps \
  -- python3 rust/otp-core/python_reference.py
npm exec --yes --package=rust-anything@6.1.0 -- rust-anything app replay . \
  --build rust/otp-core/target/debug/envision-otp-core
```

Generated reports are local in `rust/app-cases/`. Never record real OTPs, keys, or recipient data. For deployment, use the [Cloud API runbook](WHATSAPP_OTP.md).
