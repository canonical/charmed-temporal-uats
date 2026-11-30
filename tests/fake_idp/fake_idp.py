#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Fake identity provider standing in for Google in the auth UATs.

Runs inside the temporal-k8s charm container, which shares the pod network
namespace with the workload. It serves:

* HTTPS on 127.0.0.1:443 : /oauth2/v3/tokeninfo. The workload resolves
  www.googleapis.com to 127.0.0.1 and trusts the test CA, so the server's
  claim mapper exercises its real token verification path without real
  Google credentials.
* HTTP on 0.0.0.0:8443, reachable from other pods via the unit address:
  - POST /token : the workers' token exchange (oidc-token-uri): any request
    that is not a code grant gets the fixed worker token; the request is not
    validated (the test workers send no credential grant);
  - an OIDC provider for temporal-ui-k8s login (auth-provider-url): the
    discovery document, /authorize (logs in the user named by login_hint and
    redirects back with a code), the authorization-code grant on POST /token
    and RS256-signed ID tokens verifiable through /jwks.

Uses only the standard library: the charm container has no third-party
packages, hence the small hand-written RS256 signer below. ui-server verifies
the ID token's signature against /jwks at login, so it must be real.
"""

import base64
import hashlib
import http.server
import json
import secrets
import ssl
import sys
import threading
import time
import typing
import urllib.parse

CLIENT_ID = "test-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "test-client-secret"  # nosec B105
EMAIL_SCOPE = "openid https://www.googleapis.com/auth/userinfo.email"
SIGNING_KEY_ID = "fake-idp-uat"


def _info(email, azp=CLIENT_ID, scope=EMAIL_SCOPE, verified="true", ttl=3600, exp=None):
    """Build a tokeninfo entry.

    Args:
        email: Token email.
        azp: Authorized party (OAuth client ID).
        scope: Granted scopes.
        verified: Whether the email is verified.
        ttl: Seconds until expiry; negative for an expired token.
        exp: Literal "exp" value; overrides ttl when set.

    Returns:
        The entry.
    """
    entry = {"email": email, "azp": azp, "scope": scope, "email_verified": verified, "ttl": ttl}
    if exp is not None:
        entry["exp"] = exp
    return entry


SA_EMAIL = "sa@proj.iam.gserviceaccount.com"
WORKER_EMAIL = "worker@proj.iam.gserviceaccount.com"

TOKENS = {
    "fake-admin": _info("admin@example.com"),
    # Same identity as fake-admin, only used once the endpoint is down, so the
    # server can never have it cached.
    "fake-admin-uncached": _info("admin@example.com"),
    "fake-ops": _info("ops@example.com"),
    "fake-writer": _info("writer@example.com"),
    "fake-reader": _info("reader@example.com"),
    "fake-multi": _info("multi@example.com"),
    "fake-nsadmin": _info("nsadmin@example.com"),
    "fake-nogroup": _info("nogroup@example.com"),
    "fake-expired": _info("writer@example.com", ttl=-60),
    "fake-unverified": _info("writer@example.com", verified="false"),
    "fake-wrong-client": _info(
        "writer@example.com", azp="other-client.apps.googleusercontent.com"
    ),
    "fake-no-scope": _info("writer@example.com", scope="openid"),
    "fake-bad-exp": _info("writer@example.com", exp="not-a-number"),
    # Service accounts are exempt from the client ID check only.
    "fake-service-account": _info(SA_EMAIL, azp="1234567890"),
    "fake-sa-unverified": _info(SA_EMAIL, azp="1234567890", verified="false"),
    "fake-sa-no-scope": _info(SA_EMAIL, azp="1234567890", scope="openid"),
}


def _b64url(data):
    """Base64url-encode without padding, as JWT/JWK require."""
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unsigned_jwt(payload):
    """Build a syntactically valid but unsigned JWT for the fake exchange.

    The server verifies bearer tokens through tokeninfo (TOKENS below), so the
    signature is never checked by anyone.
    """
    segment = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    return f"eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.{segment}.ZmFrZS1zaWduYXR1cmU"


# Fixed token issued by the fake exchange; workers present it as their bearer
# credential. exp in 2033 keeps it valid for the whole suite.
WORKER_ID_TOKEN = _unsigned_jwt({
    "sub": "1234567890",
    "email": WORKER_EMAIL,
    "aud": "temporal",
    "exp": 2000000000,
})
TOKENS[WORKER_ID_TOKEN] = _info(WORKER_EMAIL, azp="1234567890")


def _read_der(data, i):
    """Read the DER tag-length-value element at index i.

    Returns:
        (value bytes, index of the next element).
    """
    length, i = data[i + 1], i + 2
    if length & 0x80:  # long form: the low 7 bits count the length bytes that follow
        size = length & 0x7F
        length, i = int.from_bytes(data[i : i + size], "big"), i + size
    return data[i : i + length], i + length


def load_rsa_key(path):
    """Return (n, e, d) of a PKCS#1 PEM key ("BEGIN RSA PRIVATE KEY").

    RSAPrivateKey is SEQUENCE { version, n, e, d, ... } (RFC 8017 A.1.2):
    the first four INTEGERs inside the outer SEQUENCE.

    Args:
        path: PEM file path.

    Returns:
        The modulus, public and private exponents.
    """
    with open(path, encoding="ascii") as pem:
        der = base64.b64decode("".join(line for line in pem if "-----" not in line))
    sequence, _ = _read_der(der, 0)
    integers, i = [], 0
    for _ in range(4):
        value, i = _read_der(sequence, i)
        integers.append(int.from_bytes(value, "big"))
    _version, n, e, d = integers
    return n, e, d


# DER prefix of a SHA-256 DigestInfo (RFC 8017 §9.2).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _signed_jwt(claims, key):
    """Return an RS256 (RSASSA-PKCS1-v1_5 with SHA-256, RFC 8017 §8.2) JWT.

    The signature is the RSA private-key operation (m^d mod n) on the padded
    digest 00 01 FF..FF 00 || DigestInfo(SHA-256 of "header.payload").

    Args:
        claims: JWT payload.
        key: (n, e, d) from load_rsa_key.

    Returns:
        The compact JWT.
    """
    n, _, d = key
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT", "kid": SIGNING_KEY_ID}).encode())
    payload = _b64url(json.dumps(claims).encode())
    size = (n.bit_length() + 7) // 8
    digest = _SHA256_DIGEST_INFO + hashlib.sha256(f"{header}.{payload}".encode()).digest()
    padded = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    signature = pow(int.from_bytes(padded, "big"), d, n).to_bytes(size, "big")
    return f"{header}.{payload}.{_b64url(signature)}"


class Handler(http.server.BaseHTTPRequestHandler):
    """Serve the Google tokeninfo stand-in, the token exchange and the OIDC provider."""

    signing_key: typing.ClassVar = None
    # Authorization codes issued by /authorize: code -> grant details.
    # A new handler instance serves each request, so shared state is class-level.
    codes: typing.ClassVar[dict] = {}

    def _issuer(self):
        """The OIDC issuer: the address the caller reached this endpoint on."""
        return f"http://{self.headers['Host']}"

    def do_GET(self):
        """Route GET requests."""
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/oauth2/v3/tokeninfo":
            self._tokeninfo()
        elif url.path == "/.well-known/openid-configuration":
            issuer = self._issuer()
            self._reply(
                200,
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/token",
                    "jwks_uri": f"{issuer}/jwks",
                    "response_types_supported": ["code"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        elif url.path == "/jwks":
            n, e, _ = self.signing_key
            key = {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": SIGNING_KEY_ID,
                "n": _b64url(n.to_bytes((n.bit_length() + 7) // 8, "big")),
                "e": _b64url(e.to_bytes((e.bit_length() + 7) // 8, "big")),
            }
            self._reply(200, {"keys": [key]})
        elif url.path == "/authorize":
            self._authorize(query)
        else:
            self._reply(404, {"error": "not_found"})

    def _tokeninfo(self):
        """Look up the bearer token in the request."""
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        entry = TOKENS.get(token)
        if entry is None:
            self._reply(400, {"error": "invalid_token", "error_description": "Invalid Value"})
            return
        info = {k: v for k, v in entry.items() if k != "ttl"}
        info.setdefault("exp", str(int(time.time()) + entry["ttl"]))
        info["aud"] = info["azp"]
        self._reply(200, info)

    def _authorize(self, query):
        """Log in the login_hint user without a prompt and redirect back with a code."""
        token = query.get("login_hint", "fake-admin")
        if (
            query.get("client_id") != CLIENT_ID
            or query.get("response_type") != "code"
            or token not in TOKENS
            or not query.get("redirect_uri")
        ):
            self._reply(400, {"error": "invalid_request"})
            return
        code = secrets.token_urlsafe(16)
        self.codes[code] = {
            "token": token,
            "nonce": query.get("nonce"),
            "redirect_uri": query["redirect_uri"],
        }
        params = urllib.parse.urlencode({"code": code, "state": query.get("state", "")})
        self.send_response(302)
        self.send_header("Location", f"{query['redirect_uri']}?{params}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        """Handle /token: authorization-code grant (UI login) or the worker exchange."""
        if self.path != "/token":
            self._reply(400, {"error": "unsupported_grant_type"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
        if form.get("grant_type") == "authorization_code":
            self._exchange_code(form)
            return
        self._reply(
            200,
            {
                "id_token": WORKER_ID_TOKEN,
                "access_token": WORKER_ID_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    def _client_credentials(self, form):
        """Return (client_id, client_secret) from HTTP Basic auth or the form."""
        basic = self.headers.get("Authorization", "")
        if basic.startswith("Basic "):
            user, _, password = base64.b64decode(basic[6:]).decode().partition(":")
            return urllib.parse.unquote(user), urllib.parse.unquote(password)
        return form.get("client_id"), form.get("client_secret")

    def _exchange_code(self, form):
        """Redeem a single-use code for the user's access token and a signed ID token."""
        grant = self.codes.pop(form.get("code", ""), None)
        if (
            grant is None
            or grant["redirect_uri"] != form.get("redirect_uri")
            or self._client_credentials(form) != (CLIENT_ID, CLIENT_SECRET)
        ):
            self._reply(400, {"error": "invalid_grant"})
            return
        email = TOKENS[grant["token"]]["email"]
        now = int(time.time())
        claims = {
            "iss": self._issuer(),
            "sub": email,
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "email": email,
            "email_verified": True,
            "name": email.split("@")[0],
            "iat": now,
            "exp": now + 3600,
            "nonce": grant["nonce"],
        }
        self._reply(
            200,
            {
                # The access token is what the server's claim mapper verifies
                # through tokeninfo, exactly as with a real Google login.
                "access_token": grant["token"],
                "id_token": _signed_jwt(claims, self.signing_key),
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    def _reply(self, status, body):
        """Send a JSON response.

        Args:
            status: HTTP status code.
            body: JSON-serialisable body.
        """
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        """Log one line per request so tests can prove the endpoint was consulted.

        Args:
            format: Format string.
            args: Format arguments.
        """
        sys.stdout.write("fake-idp %s\n" % (format % args))
        sys.stdout.flush()


def main(cert, key, signing_key):
    """Serve the tokeninfo (HTTPS :443) and exchange/OIDC (HTTP :8443) endpoints.

    Args:
        cert: Path to the PEM server certificate.
        key: Path to the PEM server private key.
        signing_key: Path to the PEM RSA key ID tokens are signed with.
    """
    Handler.signing_key = load_rsa_key(signing_key)
    public = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)  # nosec B104
    threading.Thread(target=public.serve_forever, daemon=True).start()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
