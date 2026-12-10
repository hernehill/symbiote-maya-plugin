"""Which certificates a verifying context may trust: the rules, never the context.

The panel (``net.py``) and the CLI (a byte-for-byte copy, ``client/ca_rules.py``) build their
contexts from what this module returns, so both accept and refuse the same files. Stdlib only,
with no ``symbiote_dcc`` import. The caller passes its ``ssl`` module in (``ssl_module``), so this
module never imports ``ssl``. It builds no client: its one context is a local probe that counts
what OpenSSL loaded, and the probe never leaves the function that made it.

- ``rhel_store_pem``: the base on Rocky Linux and RHEL, the system store ``update-ca-trust``
  writes. Its chain is checked as the variables' are. It may hold non-CA certificates (the
  admin's choice), but OpenSSL must load every one, and at least ``MIN_BASE_CAS`` must be CAs.
- ``variable_pems``: the CA bundle variables, added on top of the base. A dead ``SSL_CERT_FILE``
  is skipped. Each file's chain must be yours or root's, and each certificate a CA.
- ``ca_file_pem``: one more file under the variables' rules (the CLI's ``ca_cert``).

Line length 100 and Python 3.9 syntax: the CLI's lint is stricter than the core's
(``dcc-plugin-core/ca_rules.ruff.toml``).
"""

from __future__ import annotations

import base64
import binascii
import errno
import os
import re
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType

# Where Rocky Linux and RHEL keep the system CA store (update-ca-trust writes it).
RHEL_CA_STORE = "/etc/pki/tls/certs/ca-bundle.crt"
# The fewest CA certificates a store may hold and still be the base.
MIN_BASE_CAS = 1
# requests honoured REQUESTS_CA_BUNDLE and CURL_CA_BUNDLE; each adds to the base.
BUNDLE_VARIABLES = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
# The CLI's own CA variable; it replaces the profile's ca_cert.
CLI_CA_VARIABLE = "SYMBIOTE_CA_CERT"
# A DCC may set these to a path that is not there (Maya 2027's GUI does). Each maps to whether
# its value names the kind of path the variable needs.
CA_PATH_VARIABLES: Mapping[str, Callable[[str], bool]] = {
    "SSL_CERT_FILE": os.path.isfile,
    "SSL_CERT_DIR": os.path.isdir,
}
# The most symbolic links one path may pass through (Linux's own limit).
MAX_LINK_HOPS = 40
STORE_SOURCE = "the system CA store"

_NO_STORE = "No CA store: "
_BLOCK = re.compile(rb"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]*?-----END CERTIFICATE-----")
_BEGIN = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----")
_BEGIN_CERTIFICATE = "-----BEGIN CERTIFICATE-----"


class CaRefused(Exception):
    """A CA source this module won't trust; ``reason`` is written for the artist."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def dead_ca_paths(environment: Mapping[str, str]) -> dict[str, str]:
    """The CA path variables in ``environment`` whose value names nothing.

    An empty value is unset, not dead.
    """
    dead = {}
    for name, exists in CA_PATH_VARIABLES.items():
        value = environment.get(name, "")
        if value and not exists(value):
            dead[name] = value
    return dead


def rhel_store_pem(ssl_module: ModuleType, store: str = RHEL_CA_STORE) -> str:
    """The store's unique ``CERTIFICATE`` blocks, as ASCII text for ``cadata``.

    Read once, from the bytes whose chain was checked. Never the file's
    whole text: a non-ASCII comment would make ``cadata`` raise, and bytes would mean DER.
    """
    try:
        path, blocks = read_ca_file(store, STORE_SOURCE, system=True)
    except CaRefused as refused:
        raise CaRefused(_NO_STORE + refused.reason) from refused
    if not blocks:
        raise CaRefused(f"{_NO_STORE}{store} holds no CA certificate.")
    cadata = _cadata(unique_blocks(blocks, path, STORE_SOURCE))
    loaded, cas = _probe(ssl_module, cadata, f"{_NO_STORE}{store} could not be loaded")
    count = cadata.count(_BEGIN_CERTIFICATE)
    if loaded != count:
        raise CaRefused(
            f"{_NO_STORE}OpenSSL loaded {loaded} of the {count} certificates in {store}."
        )
    if cas < MIN_BASE_CAS:
        raise CaRefused(f"{_NO_STORE}{store} holds no CA certificate.")
    return cadata


def variable_pems(
    environ: Mapping[str, str], ssl_module: ModuleType, launcher: str = "Maya"
) -> list[tuple[str, str]]:
    """``(variable, cadata)`` for each CA bundle variable that is set, in order.

    A dead ``SSL_CERT_FILE`` is skipped (the caller warns); any other problem is refused.
    ``launcher``: the DCC whose launcher may have set the variable, named in a refusal.
    """
    dead = dead_ca_paths(environ)
    pems = []
    for name in BUNDLE_VARIABLES:
        value = environ.get(name, "")
        if name not in dead and value.strip():
            pems.append((name, ca_file_pem(value, name, ssl_module, launcher=launcher)))
    return pems


def ca_file_pem(value: str, source: str, ssl_module: ModuleType, *, launcher: str | None) -> str:
    """One added CA file's unique blocks as ``cadata``, after the file and is-a-CA checks.

    ``launcher``: set when the path came from an environment variable named ``source``, so a
    refusal of its chain names the variable, the DCC whose launcher may have set it, and the fix
    (owner decision 11). None for a path from a file (the profile's ``ca_cert``).
    """
    path, blocks = read_ca_file(value, source, launcher=launcher)
    if not blocks:
        raise CaRefused(f"{path} contains no certificate (from {source})")
    unique = unique_blocks(blocks, path, source)
    cadata = _cadata(unique)
    failed = f"CA certificate could not be loaded: {path} (from {source})"
    loaded, cas = _probe(ssl_module, cadata, failed)
    if loaded != len(unique):
        raise CaRefused(
            f"Only {loaded} of {len(unique)} certificates in {path} (from {source}) could be loaded"
        )
    if cas != loaded:
        raise CaRefused(
            f"{path} (from {source}) holds a certificate that is not a CA. "
            f"Use the issuing CA, not the server's own certificate."
        )
    return cadata


def read_ca_file(
    value: str, source: str, *, launcher: str | None = None, system: bool = False
) -> tuple[Path, list[str]]:
    """``(path, blocks)``: the ``CERTIFICATE`` blocks of one CA file, after its checks.

    On POSIX, ``check_chain`` first. Then the file must be a regular file, and the bytes read are
    those of the file checked. ``system``: the path is the system store, so a missing one names
    the supported Linux. An empty list: the file holds no ``CERTIFICATE`` block.
    """
    raw = Path(value.strip()).expanduser()
    checked = check_chain(str(raw), source, launcher=launcher, system=system)
    if checked is None:
        path = _resolved(raw, source)
        st = _stat(path, raw, source)
    else:
        path, st = checked  # the file as the walk saw it, not a later stat
    if not stat.S_ISREG(st.st_mode):
        raise CaRefused(f"CA certificate is not a regular file: {path} (from {source})")
    pem = _read_checked(path, st, source)
    return path, certificate_blocks(pem, path, source)


def check_chain(
    value: str, source: str, *, launcher: str | None = None, system: bool = False
) -> tuple[Path, os.stat_result] | None:
    """Check ``value`` and each link it passes through, hop by hop: the real file, and its lstat.

    Each hop (the path given, then each link's target, read with ``os.readlink``) is checked by
    ``lstat``, and so are its directories up to your home or the root, as symbiote-cli's tls.py
    ``_check_not_writable_by_others`` checks: each must be yours or root's and not writable by
    others. A sticky directory (/tmp) may be: it only lets you replace your own entries. Then the
    real path, when a directory on the way is itself a link. The ``lstat`` returned lets the caller
    read the file the walk checked. None off POSIX: the CLI makes no ACL check on Windows either.
    """
    if os.name != "posix":
        return None
    start = Path(value)
    try:
        # Only a relative path needs the working directory, which the DCC may have deleted.
        start = start if start.is_absolute() else Path(os.getcwd(), value)
        return _walk(start, source, launcher, system)
    except (OSError, RuntimeError, ValueError) as exc:  # a link changed mid-walk, a bad path
        raise CaRefused(
            f"cannot inspect {start} while validating the CA (from {source}): "
            f"{errno.errorcode.get(getattr(exc, 'errno', 0) or 0, type(exc).__name__)}"
        ) from exc


def _walk(
    start: Path, source: str, launcher: str | None, system: bool
) -> tuple[Path, os.stat_result]:
    home = _home()
    hop = start
    for _ in range(MAX_LINK_HOPS + 1):
        st = _lstat(hop, start, source, system)
        _check_entry(hop, st, start, source, launcher)
        _check_directories(hop, start, source, launcher, home)
        if not stat.S_ISLNK(st.st_mode):
            break
        hop = hop.parent / os.readlink(hop)  # an absolute target replaces the parent
    else:
        raise CaRefused(f"CA certificate path {start} loops through symlinks (from {source})")
    real = Path(os.path.realpath(hop))
    if real != hop:  # a directory on the way is a link: check where it really leads
        st = _lstat(real, start, source, system)
        _check_entry(real, st, start, source, launcher)
        _check_directories(real, start, source, launcher, home)
    return real, st


def _home() -> Path | None:
    """Your home directory, or None when it can't be told: then the walk goes to the root."""
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def _check_directories(
    entry: Path, start: Path, source: str, launcher: str | None, home: Path | None
) -> None:
    """Every directory above ``entry``, up to the home directory or the root."""
    for directory in entry.parents:
        try:
            st = os.stat(directory)
        except OSError as exc:
            raise CaRefused(
                f"Cannot inspect {directory} while checking the CA file {start} "
                f"(from {source}): {exc}"
            ) from exc
        _check_entry(directory, st, start, source, launcher)
        if directory == home or directory == directory.parent:
            break


def certificate_blocks(pem: bytes, path: Path, source: str) -> list[str]:
    """Every ``CERTIFICATE`` block in the file, as ASCII text; refuse anything else.

    Text outside the blocks (comments, UTF-8 labels as in p11-kit bundles) is ignored. Any other
    block type (TRUSTED CERTIFICATE, a key) is refused, because loading through ``cadata`` would
    silently drop it.
    """
    if b"PRIVATE KEY" in pem:
        raise CaRefused(
            f"{path} contains a PRIVATE KEY (from {source}). "
            "This looks like a server keypair, not a CA bundle."
        )
    begins = _BEGIN.findall(pem)
    for kind in begins:
        if kind != b"CERTIFICATE":
            raise CaRefused(
                f"{path} (from {source}) contains a {kind.decode('ascii')} block; "
                "only CERTIFICATE blocks are supported"
            )
    blocks = [block.decode("ascii") for block in _BLOCK.findall(pem)]
    if len(blocks) != len(begins):
        raise CaRefused(f"{path} (from {source}) has a malformed CERTIFICATE block")
    return blocks


def unique_blocks(blocks: list[str], path: Path, source: str) -> list[str]:
    """One block per certificate: duplicates match on their DER bytes, not their wrapping."""
    by_der: dict[bytes, str] = {}
    for block in blocks:
        by_der.setdefault(_der(block, path, source), block)
    return list(by_der.values())


def _der(block: str, path: Path, source: str) -> bytes:
    body = "".join(block.split("-----")[2].split())
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaRefused(f"{path} (from {source}) has a malformed CERTIFICATE block") from exc


def _cadata(blocks: list[str]) -> str:
    return "".join(block + "\n" for block in blocks)


def _probe(ssl_module: ModuleType, cadata: str, failed: str) -> tuple[int, int]:
    """``(x509, x509_ca)``: what OpenSSL loads of ``cadata`` into an empty context.

    Counted apart from the caller's context, so a block OpenSSL drops is noticed even when that
    context already holds a duplicate of it.
    """
    try:
        probe = ssl_module.SSLContext(ssl_module.PROTOCOL_TLS_CLIENT)
        probe.load_verify_locations(cadata=cadata)
        stats = probe.cert_store_stats()
    except ssl_module.SSLError as exc:
        raise CaRefused(f"{failed}: {type(exc).__name__}") from exc
    return int(stats["x509"]), int(stats["x509_ca"])


def _resolved(raw: Path, source: str) -> Path:
    """The real path off POSIX, where no chain is walked."""
    try:
        return raw.resolve()
    except RuntimeError as exc:  # a symlink loop, before Python 3.13
        raise CaRefused(
            f"CA certificate path {raw} loops through symlinks (from {source})"
        ) from exc
    except OSError as exc:
        raise _cannot_inspect(raw, source, exc) from exc


def _read_checked(path: Path, checked: os.stat_result, source: str) -> bytes:
    """The file's bytes, refused if the file read is not the one whose chain was checked."""
    try:
        with open(path, "rb") as handle:
            opened = os.fstat(handle.fileno())
            pem = handle.read()
    except OSError as exc:
        raise CaRefused(
            f"CA certificate unreadable: {path} (from {source}): {exc.strerror}"
        ) from exc
    if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
        raise CaRefused(f"{path} (from {source}) changed while it was being checked")
    return pem


def _stat(path: Path, raw: Path, source: str) -> os.stat_result:
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _not_found(raw, source, False) from exc
    except OSError as exc:
        raise _cannot_inspect(raw, source, exc) from exc


def _lstat(entry: Path, start: Path, source: str, system: bool) -> os.stat_result:
    try:
        return os.lstat(entry)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _not_found(start, source, system) from exc
    except OSError as exc:
        raise _cannot_inspect(start, source, exc) from exc


def _check_entry(
    entry: Path, st: os.stat_result, start: Path, source: str, launcher: str | None
) -> None:
    """Refuse ``entry`` when someone else could change what ``start`` names through it."""
    if st.st_uid not in (os.getuid(), 0):
        _refuse(entry, st, f"is owned by uid {st.st_uid}, not you", start, source, launcher)
    sticky_dir = stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX
    # A link's own mode means nothing on Linux (always 0777); its owner and directory decide.
    link = stat.S_ISLNK(st.st_mode)
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not sticky_dir and not link:
        _refuse(entry, st, "is writable by other users", start, source, launcher, fix=True)


def _refuse(
    entry: Path,
    st: os.stat_result,
    problem: str,
    start: Path,
    source: str,
    launcher: str | None,
    fix: bool = False,
) -> None:
    if launcher is not None:
        why = problem if entry == start else f"goes through {entry}, a {_kind(st)} that {problem}"
        # Writable by others: the owner is you or root (ownership is checked first), so chmod
        # fixes it. A copy under home wouldn't: EL's umask 002 makes its folder group-writable.
        todo = (
            f"Fix with: chmod go-w {entry} (or, if it isn't yours, ask IT to make it "
            "writable by its owner only)."
            if fix
            else f"Copy the bundle under your home folder and point {source} there, or ask "
            "IT to make it writable by its owner only."
        )
        raise CaRefused(
            f"{source} is set to {start}, which {why}. Your {launcher} launcher or "
            f"environment set it. {todo}"
        )
    remedy = f". Fix with: chmod go-w {entry}" if fix else ""
    raise CaRefused(f"{entry} {problem}: refusing to trust {start} (from {source}){remedy}")


def _kind(st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        return "link"
    return "directory" if stat.S_ISDIR(st.st_mode) else "file"


def _not_found(raw: Path, source: str, system: bool) -> CaRefused:
    if system:
        return CaRefused(
            f"{raw} does not exist. On Linux, Symbiote supports Rocky Linux and RHEL 8 and 9, "
            "which keep their CA store there."
        )
    return CaRefused(f"CA certificate not found: {raw} (from {source})")


def _cannot_inspect(raw: Path, source: str, exc: OSError) -> CaRefused:
    name = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
    return CaRefused(f"cannot inspect {raw} while validating the CA (from {source}): {name}")
