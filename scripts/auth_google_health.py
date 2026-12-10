#!/usr/bin/env python3
"""One-time local OAuth 2.0 + PKCE bootstrap for the Google Health API v4.

Run this once on your machine after creating an OAuth 2.0 Client ID (Desktop or
Web app with http://127.0.0.1:8765/callback as an authorized redirect URI) in
Google Cloud Console with the Google Health API enabled.

Examples:
    python scripts/auth_google_health.py --client-secrets ~/Downloads/client_secret.json
    python scripts/auth_google_health.py --client-id ... --client-secret ...
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKENS_PATH = ROOT / ".google_health_tokens.json"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"

SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
]


def load_client_credentials(args):
    if args.client_secrets:
        with open(args.client_secrets, encoding="utf-8") as f:
            raw = json.load(f)
        block = raw.get("installed") or raw.get("web") or raw
        cid = block.get("client_id")
        csec = block.get("client_secret")
        if not cid or not csec:
            sys.exit(f"Could not find client_id/client_secret in {args.client_secrets}")
        return cid, csec

    cid = args.client_id or os.environ.get("GOOGLE_HEALTH_CLIENT_ID")
    csec = args.client_secret or os.environ.get("GOOGLE_HEALTH_CLIENT_SECRET")
    if not cid or not csec:
        sys.exit(
            "Provide --client-secrets <file.json> or --client-id/--client-secret "
            "(or set GOOGLE_HEALTH_CLIENT_ID and GOOGLE_HEALTH_CLIENT_SECRET)."
        )
    return cid, csec


def make_pkce():
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def exchange_code(client_id, client_secret, code, redirect_uri, code_verifier):
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"Token exchange failed ({exc.code}): {detail}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-secrets", help="Path to Google Cloud OAuth client JSON")
    parser.add_argument("--client-id", help="Google OAuth client ID")
    parser.add_argument("--client-secret", help="Google OAuth client secret")
    parser.add_argument("--port", type=int, default=8765, help="Local callback port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Print URL instead of opening browser")
    args = parser.parse_args(argv)

    client_id, client_secret = load_client_credentials(args)
    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(24)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    result = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            result["error"] = qs.get("error", [None])[0]
            result["code"] = qs.get("code", [None])[0]
            result["state"] = qs.get("state", [None])[0]

            ok = bool(result["code"]) and result["state"] == state and not result["error"]
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = (
                "Authorization received. You can close this tab and return to the terminal."
                if ok
                else f"Authorization failed: {result['error'] or 'state mismatch'}."
            )
            self.wfile.write(f"<!doctype html><meta charset=utf-8><p>{msg}</p>".encode("utf-8"))

        def log_message(self, format, *a):
            return

    server = HTTPServer(("127.0.0.1", args.port), CallbackHandler)
    print(f"Listening on {redirect_uri}")
    if args.no_browser:
        print(f"\nOpen this URL in your browser:\n{url}\n")
    else:
        print("Opening browser for Google Health OAuth consent...")
        webbrowser.open(url)
        print(f"If the browser did not open, visit:\n{url}\n")

    while not result:
        server.handle_request()
    server.server_close()

    if result.get("error"):
        sys.exit(f"OAuth error: {result['error']}")
    if result.get("state") != state:
        sys.exit("OAuth state mismatch; aborting.")

    token_data = exchange_code(client_id, client_secret, result["code"], redirect_uri, verifier)
    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        sys.exit(
            "Google did not return a refresh_token. Revoke previous access for this app at "
            "https://myaccount.google.com/permissions and re-run."
        )

    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "scopes": SCOPES,
        "obtained_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = TOKENS_PATH.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.chmod(tmp, 0o600)
    tmp.replace(TOKENS_PATH)

    print(f"\nSaved local credentials to {TOKENS_PATH} (mode 0600, gitignored).")
    print("\nAdd these three secrets in GitHub -> Settings -> Secrets and variables -> Actions:")
    print(f"  GOOGLE_HEALTH_CLIENT_ID     = {client_id}")
    print(f"  GOOGLE_HEALTH_CLIENT_SECRET = {client_secret}")
    print(f"  GOOGLE_HEALTH_REFRESH_TOKEN = {refresh_token}")
    print(
        "\nReminder: In Google Cloud Console -> OAuth consent screen -> Audience, switch the app "
        "to 'In Production' (personal unverified) before authorizing if you have not already; "
        "apps left in 'Testing' expire refresh tokens after 7 days."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
