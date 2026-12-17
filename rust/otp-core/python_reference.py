"""Expose the production derivation to Rust Anything using public test data only."""

import hmac
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.app.otp import OTPConfig, OTPQueue

KEY = "public test fixture only, not a secret"


def main(args):
    queue = OTPQueue(SimpleNamespace(is_postgres=False), OTPConfig(key=KEY))
    if len(args) == 2 and args[0] == "derive":
        print(queue.code(args[1]))
    elif len(args) == 3 and args[0] == "verify":
        expected = queue.code(args[1])
        print(str(hmac.compare_digest(expected.encode(), args[2].encode())).lower())
    else:
        print("expected derive ID or verify ID CODE", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
