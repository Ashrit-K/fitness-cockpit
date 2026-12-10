import base64
import json

import pytest

import crypto_store


def test_roundtrip_with_numeric_pin():
    payload = {"report": {"goal": {"high": 64.0}, "nested": [1, "a", True]}, "stats": {"trend": -0.42}}
    env = crypto_store.encrypt_json(payload, "482910", iterations=10_000)
    assert env["v"] == 1
    assert env["kdf"] == "PBKDF2-SHA256"
    assert env["iter"] == 10_000
    assert len(base64.b64decode(env["salt"])) == 16
    assert len(base64.b64decode(env["iv"])) == 12
    assert len(base64.b64decode(env["ct"])) > 16
    assert crypto_store.decrypt_json(env, "482910") == payload


def test_default_iterations_meet_floor():
    assert crypto_store.KDF_ITERATIONS >= 600_000
    env = crypto_store.encrypt_json({"ok": True}, "482910")
    assert env["iter"] == crypto_store.KDF_ITERATIONS
    assert crypto_store.decrypt_json(env, "482910") == {"ok": True}


def test_wrong_pin_fails():
    env = crypto_store.encrypt_json({"secret": 42}, "482910", iterations=5_000)
    with pytest.raises(ValueError):
        crypto_store.decrypt_json(env, "482911")


def test_tampered_ciphertext_and_iv_fail():
    env = crypto_store.encrypt_json({"secret": 42}, "482910", iterations=5_000)
    raw = bytearray(base64.b64decode(env["ct"]))
    raw[0] ^= 0xFF
    bad_ct = dict(env, ct=base64.b64encode(bytes(raw)).decode("ascii"))
    with pytest.raises(ValueError):
        crypto_store.decrypt_json(bad_ct, "482910")

    iv = bytearray(base64.b64decode(env["iv"]))
    iv[0] ^= 0x01
    bad_iv = dict(env, iv=base64.b64encode(bytes(iv)).decode("ascii"))
    with pytest.raises(ValueError):
        crypto_store.decrypt_json(bad_iv, "482910")


def test_empty_pin_rejected():
    with pytest.raises(ValueError):
        crypto_store.encrypt_json({"a": 1}, "")


def test_bundle_report_with_and_without_stats(tmp_path):
    rep = tmp_path / "report.json"
    st = tmp_path / "stats.json"
    out = tmp_path / "report.enc"
    rep.write_text(json.dumps({"meta": {"sessions": 10}}), encoding="utf-8")
    st.write_text(json.dumps({"trend_kg_per_week": -0.5}), encoding="utf-8")

    crypto_store.bundle_report(rep, st, out, secret="135790", iterations=5_000)
    env = json.loads(out.read_text(encoding="utf-8"))
    got = crypto_store.decrypt_json(env, "135790")
    assert got == {"report": {"meta": {"sessions": 10}}, "stats": {"trend_kg_per_week": -0.5}}

    # Without stats.json
    st.unlink()
    crypto_store.bundle_report(rep, st, out, secret="135790", iterations=5_000)
    got_no_stats = crypto_store.decrypt_json(json.loads(out.read_text(encoding="utf-8")), "135790")
    assert got_no_stats == {"report": {"meta": {"sessions": 10}}, "stats": None}
