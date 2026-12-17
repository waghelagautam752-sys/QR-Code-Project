//! Synthetic parity fixture, not a production OTP service.
use envision_otp_core::{derive_code, matches_code};

// Deliberately public. Never use this key to issue a real challenge.
const KEY: &[u8] = b"public test fixture only, not a secret";

fn main() -> std::process::ExitCode {
    let args: Vec<_> = std::env::args().skip(1).collect();
    match args.as_slice() {
        [op, id] if op == "derive" => println!("{}", derive_code(KEY, id)),
        [op, id, code] if op == "verify" => println!("{}", matches_code(KEY, id, code)),
        _ => {
            eprintln!("expected derive ID or verify ID CODE");
            return std::process::ExitCode::from(2);
        }
    }
    std::process::ExitCode::SUCCESS
}
