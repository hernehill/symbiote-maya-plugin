"""JSON over ``urllib``, verified like ``requests`` and the CLI.

Maya's Python has no ``requests``, and neither mayapy nor hython verifies HTTPS with the default
context (CERTIFICATE_VERIFY_FAILED), so sign-in uses ``urllib`` with a context built on a trust base
the DCC declares (``DccAdapter.trust_base``), never on what is importable: ``"certifi"``, the bundle
the DCC's Python ships (Houdini everywhere, Maya on macOS), or ``"rhel-store"``, the Rocky/RHEL
system store (Maya on Linux, whose Python has no certifi). The CA variables and the CLI's CA add to
the base, under ``ca_rules``. Verification is never turned off: a failure is ``Unreachable``.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from symbiote_dcc import ca_rules, host_ssl
from symbiote_dcc.adapter import TrustBase
from symbiote_dcc.settings import config_dir

if TYPE_CHECKING:
    import ssl
else:
    ssl = host_ssl.require_ssl()  # a host whose Python can't load ssl fails here, with the reason

logger = logging.getLogger(__name__)
# A DCC may set these to a path that is not there (Maya 2027's GUI does). The panel's HTTPS and the
# microagent's environment both drop a dead one (ca_rules.dead_ca_paths).
CA_PATH_VARIABLES = ca_rules.CA_PATH_VARIABLES
dead_ca_paths = ca_rules.dead_ca_paths
# The fewest CA certificates the RHEL store may hold and still be the base.
MIN_BASE_CAS = ca_rules.MIN_BASE_CAS
_warned_dead: set[tuple[str, str]] = set()  # each dead path is named once per process, not on every fetch
# The DCC this process runs in, as the artist reads it: a refused CA variable names its launcher. One DCC
# per process; the panel sets it (use_dcc_name). Message text only, never a trust decision.
_dcc_name = ["Maya"]


def use_dcc_name(display_name: str) -> None:
    """Name the DCC in the refusal of a CA variable its launcher may have set ("Your Houdini launcher ...")."""
    _dcc_name[0] = display_name


# The CLI's own CA: it replaces the profile's ca_cert (symbiote-cli's resolve_ca_cert).
ENV_CA_CERT = ca_rules.CLI_CA_VARIABLE
_CA_ENV_VARS = (*ca_rules.BUNDLE_VARIABLES, ENV_CA_CERT)
MAX_REPLY_BYTES = 1024 * 1024


class Unreachable(Exception):
    """A connection or TLS failure; ``reason`` is written for the artist."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# What a refused server certificate means, by OpenSSL verify code, for the fix the artist is given.
# 2, 19, 20: no trusted CA signs the chain, so the fix is a CA on this computer. 18: the server's
# certificate signs itself. 79-94: a certificate in the chain (often the studio's CA) fails a check on its
# extensions; Python 3.13's VERIFY_X509_STRICT adds most of these. Anything else (expired, wrong name, a
# chain the server sends incomplete) is the server's certificate to fix.
MISSING_CA, SELF_SIGNED, CHAIN, SERVER = "missing_ca", "self_signed", "chain", "server"
_MISSING_CA_CODES = frozenset({2, 19, 20})
_CHAIN_CODES = frozenset(range(79, 95))


def refusal_kind(code: int | None) -> str:
    if code in _MISSING_CA_CODES:
        return MISSING_CA
    if code == 18:
        return SELF_SIGNED
    if code in _CHAIN_CODES:
        return CHAIN
    return SERVER


def certificate_refusal(host: str, kind: str, detail: str, base: TrustBase) -> str:
    """The sentence for a refused server certificate: whose, why, and what to do. Never "can't reach"."""
    detail = detail.rstrip(".")
    if kind == MISSING_CA:
        where = (
            "install it with update-ca-trust or name it in this profile's ca_cert or in SYMBIOTE_CA_CERT"
            if base == "rhel-store"
            else "name it in this profile's ca_cert or in SYMBIOTE_CA_CERT"
        )
        return (
            f"This computer doesn't trust the certificate of {host} ({detail}). "
            f"Ask IT for your studio's CA certificate, and {where}. "
            # A server that leaves out its intermediate gives the same code (20) as a missing CA.
            "If it is already there, ask IT to check that the server sends its full certificate chain."
        )
    if kind == SELF_SIGNED:
        return (
            f"The certificate of {host} is self-signed ({detail}). "
            "Ask IT for a server certificate signed by your studio's CA."
        )
    if kind == CHAIN:
        return (
            f"A certificate in the chain of {host} fails a required check ({detail}). "
            "Ask IT to check your studio's CA certificate and the server's certificate."
        )
    return f"The certificate of {host} isn't valid ({detail}). Ask IT to fix the server's certificate."


class CertificateRefused(Unreachable):
    """The server answered, but its certificate failed verification. An ``Unreachable``, so every caller
    that handles one still does; ``reason`` is the full sentence for the artist."""

    def __init__(self, host: str, kind: str, detail: str, base: TrustBase) -> None:
        super().__init__(certificate_refusal(host, kind, detail, base))
        self.host, self.kind, self.detail = host, kind, detail


def _certificate_refused(host: str, error: ssl.SSLCertVerificationError, base: TrustBase) -> CertificateRefused:
    detail = getattr(error, "verify_message", None) or "certificate verify failed"
    return CertificateRefused(host, refusal_kind(getattr(error, "verify_code", None)), detail, base)


class BadReply(Exception):
    """The server answered, but not with a JSON object."""

    def __init__(self, status: int, content_type: str, too_large: bool = False) -> None:
        super().__init__(f"HTTP {status}, {content_type}")
        self.status = status
        self.content_type = content_type
        self.too_large = too_large


class Redirected(Exception):
    """The server answered a sign-in POST with a redirect, which is never followed.

    ``host`` is the Location's host only: the query can carry a one-time code.
    """

    def __init__(self, status: int, host: str) -> None:
        super().__init__(f"HTTP {status} redirect to {host}")
        self.status = status
        self.host = host


def _load_certifi() -> Any | None:
    try:
        import certifi
    except ImportError:
        return None
    return certifi


def _load_tomllib() -> Any | None:
    try:
        import tomllib
    except ImportError:  # Python 3.9 and 3.10
        return None
    return tomllib


def _profile_ca_cert(profile: str) -> str:
    """The profile's ``ca_cert`` from ``config.toml``, as ``symbiote-cli`` reads it
    (``[profile]`` section, key ``ca_cert``; client/config.py)."""
    path = config_dir() / "config.toml"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise Unreachable(f"Can't read {path}: {exc.strerror or type(exc).__name__}") from exc
    tomllib = _load_tomllib()
    if tomllib is None:
        if b"ca_cert" in raw:
            raise Unreachable("This Python can't read config.toml; set SYMBIOTE_CA_CERT")
        return ""
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise Unreachable(f"{path} is not valid TOML ({type(exc).__name__})") from exc
    section = data.get(profile, {})
    value = section.get("ca_cert", "") if isinstance(section, dict) else ""
    return value.strip() if isinstance(value, str) else ""


def _cli_ca_cert(profile: str) -> tuple[str, str]:
    """``(source, value)`` of the CLI's CA, by its precedence: ``SYMBIOTE_CA_CERT`` replaces
    the profile's ``ca_cert``, and when it is set ``config.toml`` is not read at all."""
    override = os.environ.get(ENV_CA_CERT, "").strip()
    if override:
        return ENV_CA_CERT, override
    return f"profile '{profile}'", _profile_ca_cert(profile)


def tls_context(profile: str, base: TrustBase) -> ssl.SSLContext:
    """A verifying context: the DCC's trust base, plus each CA bundle variable, plus the CLI's CA."""
    if base == "certifi":
        certifi = _load_certifi()
        if certifi is None:
            raise Unreachable("No CA bundle: this Python has no certifi")
        context = ssl.create_default_context(cafile=certifi.where())
    elif base == "rhel-store":
        # R2: never create_default_context(cadata=...), which loads the default CAs (SSL_CERT_FILE
        # included) when cadata is empty. load_verify_locations raises on an empty cadata.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # CERT_REQUIRED, check_hostname
        _load_rhel_base(context)  # certifi is never imported
    else:
        raise ValueError(f"unknown trust base {base!r}")
    _warn_dead(dead_ca_paths(os.environ))
    for source, cadata in _added_pems(profile):
        try:
            context.load_verify_locations(cadata=cadata)
        except ssl.SSLError as exc:
            raise Unreachable(f"CA certificate could not be loaded (from {source}): {type(exc).__name__}") from exc
    return context


def _rhel_base() -> str:
    """The RHEL store's certificates as ``cadata`` text, read once through ``ca_rules``'s checks."""
    try:
        return ca_rules.rhel_store_pem(ssl, host_ssl.RHEL_CA_STORE)
    except ca_rules.CaRefused as refused:
        raise Unreachable(refused.reason) from refused


def _load_rhel_base(context: ssl.SSLContext) -> None:
    """Load the store into ``context``, and refuse unless OpenSSL holds every certificate (R2)."""
    base = _rhel_base()
    try:
        context.load_verify_locations(cadata=base)
    except ssl.SSLError as exc:
        raise Unreachable(
            f"No CA store: OpenSSL could not load {host_ssl.RHEL_CA_STORE}: {type(exc).__name__}"
        ) from exc
    count = base.count("-----BEGIN CERTIFICATE-----")
    loaded = context.cert_store_stats()["x509"]
    if loaded != count:
        raise Unreachable(
            f"No CA store: OpenSSL loaded {loaded} of the {count} certificates in {host_ssl.RHEL_CA_STORE}."
        )


def _added_pems(profile: str) -> list[tuple[str, str]]:
    """``(source, cadata)`` of each CA added to the base: the bundle variables, then the CLI's CA.

    Every file is read and checked before any is loaded, so a refusal leaves no context half built.
    """
    try:
        pems = ca_rules.variable_pems(os.environ, ssl, _dcc_name[0])
        source, value = _cli_ca_cert(profile)
        if value.strip():
            launcher = _dcc_name[0] if source == ENV_CA_CERT else None  # else the profile's ca_cert
            pems.append((source, ca_rules.ca_file_pem(value, source, ssl, launcher=launcher)))
    except ca_rules.CaRefused as refused:
        raise Unreachable(refused.reason) from refused
    return pems


def _warn_dead(dead: Mapping[str, str]) -> None:
    for name, value in dead.items():
        if (name, value) not in _warned_dead:
            _warned_dead.add((name, value))
            logger.warning(
                "Symbiote: this application (%s) set %s to %s, which does not exist; HTTPS uses the other CAs",
                os.path.basename(sys.executable) or "the DCC",
                name,
                value,
            )


_UNREADABLE_LOCATION = "an unreadable location"


def _location_host(location: str) -> str:
    """The Location's host, never its query; the refusal must not depend on parsing it."""
    try:
        return urllib.parse.urlsplit(location).hostname or "(the same host)"
    except ValueError:
        return _UNREADABLE_LOCATION


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):  # noqa: ANN001
        host = _location_host(headers.get("Location", ""))
        fp.close()  # Python 3.9 leaves the 3xx response open when this raises
        raise Redirected(code, host)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _open(request: urllib.request.Request, timeout: float, context: ssl.SSLContext | None):
    handlers: list[Any] = [_NoRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _read_capped(response: Any, status: int, content_type: str) -> bytes:
    body: bytes = response.read(MAX_REPLY_BYTES + 1)  # an untyped urllib response
    if len(body) > MAX_REPLY_BYTES:
        raise BadReply(status, content_type, too_large=True)
    return body


def _parse(status: int, content_type: str, body: bytes) -> tuple[int, dict[str, Any]]:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BadReply(status, content_type) from exc
    if not isinstance(parsed, dict):
        raise BadReply(status, content_type)
    return status, parsed


def _exchange(request: urllib.request.Request, timeout: float, context: ssl.SSLContext | None):
    try:
        with _open(request, timeout, context) as response:
            content_type = response.headers.get("Content-Type", "")
            return response.status, content_type, _read_capped(response, response.status, content_type)
    except urllib.error.HTTPError as exc:
        content_type = exc.headers.get("Content-Type", "")
        try:
            if 300 <= exc.code < 400:
                raise Redirected(exc.code, _location_host(exc.headers.get("Location", ""))) from exc
            return exc.code, content_type, _read_capped(exc, exc.code, content_type)
        finally:
            exc.close()


def post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float,
    profile: str,
    base: TrustBase,
    context: ssl.SSLContext | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST ``payload`` as JSON. Returns ``(status, body)`` for every status.

    HTTPS is verified with ``context``, or ``tls_context(profile, base)`` when none is given
    (a sign-in builds one and reuses it). Redirects are never followed. ``headers`` are
    sent besides the JSON content type (a panel session names the DCC in ``User-Agent``).
    """
    return _request_json(
        url,
        lambda: urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={**(headers or {}), "Content-Type": "application/json"},
            method="POST",
        ),
        timeout,
        profile,
        base,
        context,
    )


def server_certificate(host: str, port: int, profile: str, base: TrustBase, timeout: float = 10.0) -> bytes:
    """The server's certificate (DER), from a handshake verified by ``tls_context(profile, base)``.

    The chat page's check of a certificate Chromium refused (chat_view): only a certificate this
    context verifies, for this host name, comes back. A refusal is ``CertificateRefused`` with the
    sign-in sentence; a CA problem or a connection failure is ``Unreachable``.

    It reaches the server as sign-in does: through the proxy ``urllib`` would use for this host
    (``HTTPS_PROXY``, ``NO_PROXY``), with a CONNECT tunnel from ``http.client``, as ``urllib`` makes
    it. Chromium uses that proxy too, so all three see the same server (measured 2026-12-07: a
    direct check failed behind a proxy while sign-in and the chat page went through it).
    """
    context = tls_context(profile, base)
    proxy = _https_proxy(host, port)
    try:
        if proxy is None:
            connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        else:
            hostport, headers = proxy
            connection = http.client.HTTPSConnection(hostport, timeout=timeout, context=context)
            connection.set_tunnel(host, port, headers)  # TLS is with ``host``, checked as ``host``
        try:
            connection.connect()
            tls = connection.sock
            if not isinstance(tls, ssl.SSLSocket):
                raise Unreachable(f"{host}:{port}: no TLS connection")
            der = tls.getpeercert(binary_form=True)
        finally:
            connection.close()
    except ssl.SSLCertVerificationError as exc:
        raise _certificate_refused(host, exc, base) from exc
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        via = f" (through the proxy {proxy[0]})" if proxy else ""
        raise Unreachable(f"{host}:{port}{via}: {getattr(exc, 'strerror', None) or exc}") from exc
    if not der:
        raise Unreachable(f"{host}:{port} sent no certificate")
    return der


def _https_proxy(host: str, port: int) -> tuple[str, dict[str, str]] | None:
    """The proxy ``urllib``'s ProxyHandler would use for ``https://host:port``, and its tunnel headers.

    The same sources and rules as sign-in's opener: ``getproxies()`` for the "https" scheme,
    ``proxy_bypass`` on the request's host (with its port when not 443), and Basic credentials from
    the proxy URL sent as ``Proxy-Authorization`` on the CONNECT.
    """
    url = urllib.request.getproxies().get("https")
    request_host = host if port == 443 else f"{host}:{port}"
    if not url or urllib.request.proxy_bypass(request_host):
        return None
    _scheme, user, password, hostport = urllib.request._parse_proxy(url)  # type: ignore[attr-defined]
    headers = {}
    if user and password:
        pair = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(password)}"
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
    return hostport, headers


def get_json(url: str, timeout: float, profile: str, base: TrustBase, bearer: str) -> tuple[int, dict[str, Any]]:
    """GET ``url`` with ``bearer`` as the Authorization token. Returns ``(status, body)`` for every status.

    HTTPS is verified with ``tls_context(profile, base)``, as a sign-in is. Redirects are never followed.
    """
    return _request_json(
        url,
        lambda: urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"}, method="GET"),
        timeout,
        profile,
        base,
        None,
    )


def _request_json(
    url: str,
    build: Callable[[], urllib.request.Request],
    timeout: float,
    profile: str,
    base: TrustBase,
    context: ssl.SSLContext | None,
) -> tuple[int, dict[str, Any]]:
    try:
        request = build()
        if context is None and url.lower().startswith("https:"):
            context = tls_context(profile, base)
        status, content_type, body = _exchange(request, timeout, context)
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise _certificate_refused(urllib.parse.urlsplit(url).hostname or url, reason, base) from exc
        raise Unreachable(reason if isinstance(reason, str) else type(reason).__name__) from exc
    except http.client.HTTPException as exc:
        raise Unreachable(f"{type(exc).__name__}: the connection broke mid-reply") from exc
    except ValueError as exc:
        raise Unreachable(f"The address {url.split('?')[0]!r} is not valid") from exc
    return _parse(status, content_type, body)
