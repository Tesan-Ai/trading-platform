import hashlib
import re
import ssl

import pytest
import requests
from requests.adapters import HTTPAdapter

from monitoring import alerts

# SHA-256 fingerprints of the certifi roots that chain to the emSign G3 hierarchy
# whose intermediates were revoked for CA compromise, and of the C1/C3 roots
# eMudhra asked Mozilla to remove alongside them.
COMPROMISED_EMSIGN_ROOTS = {
    "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b": "emSign ECC Root CA - G3",
    "125609aa301da0a249b97a8239cb6a34216f44dcac9f3954b14292f2e8c8608f": "emSign Root CA - C1",
    "bc4d809b15189d78db3e1d8cf4f9726a795da1643ca5f1358e1ddb0edc0d7eb3": "emSign ECC Root CA - C3",
}

_PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


def _fingerprints_in_bundle(path: str) -> set[str]:
    with open(path, encoding="ascii") as handle:
        pem = handle.read()
    return {
        hashlib.sha256(ssl.PEM_cert_to_DER_cert(block)).hexdigest()
        for block in _PEM_CERT.findall(pem)
    }


def _fingerprints_in_context(ctx: ssl.SSLContext) -> set[str]:
    return {hashlib.sha256(der).hexdigest() for der in ctx.get_ca_certs(binary_form=True)}


def _trusted_compromised_roots(fingerprints: set[str]) -> list[str]:
    return sorted(name for fp, name in COMPROMISED_EMSIGN_ROOTS.items() if fp in fingerprints)


@pytest.fixture(autouse=True)
def _default_trust_store(monkeypatch):
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_alert_webhooks_do_not_trust_compromised_emsign_roots(monkeypatch):
    captured = {}
    original_cert_verify = HTTPAdapter.cert_verify

    def capture_trust_store(self, conn, url, verify, cert):
        original_cert_verify(self, conn, url, verify, cert)
        captured["cert_reqs"] = conn.cert_reqs
        captured["ca_certs"] = conn.ca_certs
        raise requests.ConnectionError("stop before any network I/O")

    monkeypatch.setattr(HTTPAdapter, "cert_verify", capture_trust_store)

    alerts._send_webhook("https://hooks.example.invalid/placeholder", "subject", "message")

    assert captured["cert_reqs"] == "CERT_REQUIRED"
    assert _trusted_compromised_roots(_fingerprints_in_bundle(captured["ca_certs"])) == []


def test_supabase_http_client_does_not_trust_compromised_emsign_roots():
    import httpx

    ctx = httpx.create_ssl_context()

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert _trusted_compromised_roots(_fingerprints_in_context(ctx)) == []


def test_sentry_transport_does_not_trust_compromised_emsign_roots(monkeypatch):
    import sentry_sdk
    from sentry_sdk.transport import HttpTransport

    from monitoring.sentry_setup import init_sentry

    monkeypatch.setenv("SENTRY_DSN", "https://placeholder@sentry.example.invalid/1")
    init_sentry()
    client = sentry_sdk.get_client()
    try:
        assert isinstance(client.transport, HttpTransport)
        pool_options = client.transport._get_pool_options()
    finally:
        client.close(timeout=0)
        sentry_sdk.get_global_scope().set_client(None)

    assert pool_options["cert_reqs"] == "CERT_REQUIRED"
    assert _trusted_compromised_roots(_fingerprints_in_bundle(pool_options["ca_certs"])) == []
