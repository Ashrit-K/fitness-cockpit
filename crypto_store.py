"""PBKDF2-SHA256 + AES-256-GCM encryption for static dashboard bundles.

Uses the exact ciphertext layout expected by browser Web Crypto
(`crypto.subtle.decrypt({ name: "AES-GCM", iv }, key, ct)`): a 12-byte IV and
ciphertext with the 16-byte authentication tag appended at the end.
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENV_PIN = "DASHBOARD_PIN"
KDF_NAME = "PBKDF2-SHA256"
KDF_ITERATIONS = 600_000
SALT_BYTES = 16
IV_BYTES = 12
KEY_BYTES = 32


def _derive_key(secret: str, salt: bytes, iterations: int) -> bytes:
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret/PIN must be a non-empty string")
    if not isinstance(iterations, int) or iterations <= 0:
        raise ValueError("iterations must be a positive integer")
    return hashlib.pbkdf2_hmac(
        "sha256", secret.encode("utf-8"), salt, iterations, dklen=KEY_BYTES
    )


def encrypt_json(obj, secret: str, iterations: int = KDF_ITERATIONS) -> dict:
    """Encrypt a JSON-serializable object into a Web-Crypto-compatible envelope."""
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret/PIN must be a non-empty string")
    salt = secrets.token_bytes(SALT_BYTES)
    iv = secrets.token_bytes(IV_BYTES)
    key = _derive_key(secret, salt, iterations)
    plaintext = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ct = AESGCM(key).encrypt(iv, plaintext, None)
    return {
        "v": 1,
        "kdf": KDF_NAME,
        "iter": iterations,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def decrypt_json(envelope: dict, secret: str):
    """Decrypt an envelope produced by `encrypt_json`. Raises ValueError on failure."""
    if not isinstance(envelope, dict):
        raise ValueError("envelope must be a JSON object")
    if envelope.get("v") != 1:
        raise ValueError(f"unsupported envelope version: {envelope.get('v')!r}")
    if envelope.get("kdf") != KDF_NAME:
        raise ValueError(f"unsupported KDF: {envelope.get('kdf')!r}")
    iterations = envelope.get("iter")
    if not isinstance(iterations, int) or isinstance(iterations, bool) or iterations <= 0:
        raise ValueError("envelope iter must be a positive integer")
    try:
        salt = base64.b64decode(envelope["salt"], validate=True)
        iv = base64.b64decode(envelope["iv"], validate=True)
        ct = base64.b64decode(envelope["ct"], validate=True)
    except Exception as exc:
        raise ValueError("malformed base64 field in envelope") from exc
    if len(salt) != SALT_BYTES or len(iv) != IV_BYTES or len(ct) < 16:
        raise ValueError("invalid salt, iv, or ciphertext length")
    key = _derive_key(secret, salt, iterations)
    try:
        plaintext = AESGCM(key).decrypt(iv, ct, None)
    except InvalidTag as exc:
        raise ValueError("decryption failed (wrong PIN or tampered ciphertext)") from exc
    try:
        return json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("decrypted payload is not valid UTF-8 JSON") from exc


def _write_json_atomic(path: Path, payload, compact: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(payload, f, separators=(",", ":"), ensure_ascii=False)
        else:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


def encrypt_file(src, dst, secret: str, iterations: int = KDF_ITERATIONS) -> dict:
    src_path, dst_path = Path(src), Path(dst)
    with open(src_path, encoding="utf-8") as f:
        obj = json.load(f)
    env = encrypt_json(obj, secret, iterations=iterations)
    _write_json_atomic(dst_path, env, compact=True)
    return env


def decrypt_file(src, dst, secret: str):
    src_path, dst_path = Path(src), Path(dst)
    with open(src_path, encoding="utf-8") as f:
        env = json.load(f)
    obj = decrypt_json(env, secret)
    _write_json_atomic(dst_path, obj, compact=False)
    return obj


def bundle_report(
    report_path="report.json",
    stats_path="stats.json",
    out_path="report.enc",
    secret: str = "",
    iterations: int = KDF_ITERATIONS,
) -> dict:
    """Bundle report.json and optional stats.json into one encrypted report.enc."""
    with open(report_path, encoding="utf-8") as f:
        report_obj = json.load(f)
    stats_obj = None
    sp = Path(stats_path) if stats_path else None
    if sp and sp.exists():
        with open(sp, encoding="utf-8") as f:
            stats_obj = json.load(f)
    env = encrypt_json({"report": report_obj, "stats": stats_obj}, secret, iterations=iterations)
    _write_json_atomic(Path(out_path), env, compact=True)
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("encrypt-report", help="Encrypt report.json (+ stats.json) to report.enc")
    p_rep.add_argument("--report", default="report.json")
    p_rep.add_argument("--stats", default="stats.json")
    p_rep.add_argument("--out", default="report.enc")
    p_rep.add_argument("--optional", action="store_true")

    p_ef = sub.add_parser("encrypt-fitbit", help="Encrypt fitbit.json to fitbit.enc")
    p_ef.add_argument("--src", default="fitbit.json")
    p_ef.add_argument("--out", default="fitbit.enc")
    p_ef.add_argument("--optional", action="store_true")

    p_df = sub.add_parser("decrypt-fitbit", help="Decrypt fitbit.enc to fitbit.json")
    p_df.add_argument("--src", default="fitbit.enc")
    p_df.add_argument("--out", default="fitbit.json")
    p_df.add_argument("--optional", action="store_true")

    args = parser.parse_args(argv)
    pin = os.environ.get(ENV_PIN, "")

    if not pin:
        if args.optional:
            print(f"{ENV_PIN} not set; skipping {args.cmd}")
            return 0
        sys.exit(f"{ENV_PIN} not set")

    if args.cmd == "encrypt-report":
        if not Path(args.report).exists():
            if args.optional:
                print(f"{args.report} missing; skipping encrypt-report")
                return 0
            sys.exit(f"{args.report} not found")
        bundle_report(args.report, args.stats, args.out, secret=pin)
        print(f"encrypted {args.report} -> {args.out}")
        return 0

    if args.cmd == "encrypt-fitbit":
        if not Path(args.src).exists():
            if args.optional:
                print(f"{args.src} missing; skipping encrypt-fitbit")
                return 0
            sys.exit(f"{args.src} not found")
        encrypt_file(args.src, args.out, secret=pin)
        print(f"encrypted {args.src} -> {args.out}")
        return 0

    if args.cmd == "decrypt-fitbit":
        if not Path(args.src).exists():
            if args.optional:
                print(f"{args.src} missing; skipping decrypt-fitbit")
                return 0
            sys.exit(f"{args.src} not found")
        decrypt_file(args.src, args.out, secret=pin)
        print(f"decrypted {args.src} -> {args.out}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
