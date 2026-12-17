//! Compatible with the Python OTP queue's derivation and code comparison.
use hmac::{Hmac, Mac};
use sha2::Sha256;
use subtle::ConstantTimeEq;

pub fn derive_code(key: &[u8], job_id: &str) -> String {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key length");
    mac.update(b"code:");
    mac.update(job_id.as_bytes());
    // Reduce the full big-endian digest without a 256-bit integer.
    let value = mac
        .finalize()
        .into_bytes()
        .into_iter()
        .fold(0_u32, |acc, byte| (acc * 256 + u32::from(byte)) % 1_000_000);
    format!("{value:06}")
}

pub fn matches_code(key: &[u8], job_id: &str, submitted: &str) -> bool {
    if submitted.len() != 6 || !submitted.bytes().all(|byte| byte.is_ascii_digit()) {
        return false;
    }
    bool::from(
        derive_code(key, job_id)
            .as_bytes()
            .ct_eq(submitted.as_bytes()),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn valid_and_invalid_submissions() {
        let key = b"public test fixture only, not a secret";
        let job = "00112233445566778899aabbccddeeff";
        let code = derive_code(key, job);
        assert_eq!(code.len(), 6);
        assert!(matches_code(key, job, &code));
        assert!(!matches_code(key, job, &format!("{code}0")));
        assert!(!matches_code(key, job, "１２３４５６"));
        let wrong = if code == "000000" { "111111" } else { "000000" };
        assert!(!matches_code(key, job, wrong));
    }
}
