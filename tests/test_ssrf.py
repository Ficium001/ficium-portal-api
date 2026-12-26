# =============================================================================
# ficium-portal-api — SSRF guard tests
#
# Locks in that webhook URL validation blocks the classic SSRF targets
# (cloud metadata, loopback, private ranges, link-local) while allowing
# legitimate public HTTPS endpoints.
# =============================================================================

import socket

import pytest

from app.core.ssrf import WebhookUrlError, public_target, validate_webhook_url


class TestBlockedTargets:
    @pytest.mark.parametrize("url", [
        "http://169.254.169.254/latest/meta-data/",   # AWS/GCP metadata
        "https://169.254.169.254/",                    # metadata over https
        "http://localhost:6379",                        # internal Redis
        "https://localhost/hook",
        "http://127.0.0.1/hook",                        # loopback
        "http://127.0.0.1:8000/internal",
        "http://10.0.0.5/hook",                         # private 10/8
        "https://192.168.1.10/hook",                    # private 192.168/16
        "http://172.16.5.5/hook",                       # private 172.16/12
        "http://[::1]/hook",                            # IPv6 loopback
        "https://metadata.google.internal/",            # GCP metadata hostname
        "http://0.0.0.0/hook",                          # unspecified
    ])
    def test_blocked(self, url):
        with pytest.raises(WebhookUrlError):
            validate_webhook_url(url)


class TestSchemeEnforcement:
    def test_http_rejected_when_https_required(self):
        with pytest.raises(WebhookUrlError):
            validate_webhook_url("http://example.com/hook", require_https=True)

    def test_non_http_scheme_rejected(self):
        for url in ("ftp://example.com", "file:///etc/passwd", "gopher://x"):
            with pytest.raises(WebhookUrlError):
                validate_webhook_url(url, require_https=False)

    def test_no_host_rejected(self):
        with pytest.raises(WebhookUrlError):
            validate_webhook_url("https:///nohost")


class TestAllowedTargets:
    @pytest.fixture(autouse=True)
    def _a_public_address(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *_: [(0, 0, 0, "", ("1.1.1.1", 0))])

    @pytest.mark.parametrize("url", [
        "https://example.com/webhooks/ficium",
        "https://example.org/callbacks",
        "https://example.net:8443/ingest",
    ])
    def test_public_https_allowed(self, url):
        validate_webhook_url(url)

    def test_public_http_allowed_when_https_not_required(self):
        validate_webhook_url("http://example.com/hook", require_https=False)


class TestSendTarget:
    """A send connects to the address that was checked, never to the name again."""

    @staticmethod
    def _dns(monkeypatch, *addresses):
        monkeypatch.setattr(socket, "getaddrinfo",
                            lambda *_: [(0, 0, 0, "", (a, 0)) for a in addresses])

    def test_the_name_becomes_the_checked_address(self, monkeypatch):
        self._dns(monkeypatch, "2606:4700::1111", "1.1.1.1")
        t = public_target("https://hooks.bank.test:8443/in?x=1")
        assert t.url == "https://1.1.1.1:8443/in?x=1"
        assert t.host == "hooks.bank.test:8443" and t.hostname == "hooks.bank.test"

    def test_ipv6_only(self, monkeypatch):
        self._dns(monkeypatch, "2606:4700::1111")
        assert public_target("https://hooks.bank.test/in").url == "https://[2606:4700::1111]/in"

    def test_one_private_address_among_public_ones_is_refused(self, monkeypatch):
        self._dns(monkeypatch, "1.1.1.1", "10.0.0.7")
        with pytest.raises(WebhookUrlError, match="not public"):
            public_target("https://hooks.bank.test/in")

    def test_no_credentials_in_the_address_and_no_plain_http(self):
        for url in ("https://user:pass@1.1.1.1/in", "http://1.1.1.1/in", "https://1.1.1.1:99999/"):
            with pytest.raises(WebhookUrlError):
                public_target(url)

    def test_a_name_that_does_not_exist_is_said_plainly(self, monkeypatch):
        def missing(*_):
            raise socket.gaierror(-2, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", missing)
        with pytest.raises(WebhookUrlError, match="does not resolve"):
            validate_webhook_url("https://nowhere.bank.test/in")
