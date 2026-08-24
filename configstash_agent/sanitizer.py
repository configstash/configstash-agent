"""Strip sensitive material from device configs before they leave the network.

Two independent passes:

1. Secrets — values of password/PSK/community-style keywords are replaced
   with **REDACTED**. RouterOS `/export` already omits sensitive fields, but
   EdgeOS `show configuration` prints pre-shared keys and passwords in clear
   text, so this pass is what keeps them out of cloud storage.

2. Public IPs — globally routable addresses are replaced with a stable
   pseudonym (EXT-IP-xxxxxx) derived from an HMAC keyed by a salt that never
   leaves this machine. Same address → same token (diffs stay clean); changed
   address → new token (diffs still fire). Private/reserved ranges are kept
   as-is — without them a backup is useless.
"""

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from configstash_agent.config import CONFIG_DIR, ensure_dirs

SALT_PATH = os.path.join(CONFIG_DIR, "ip_salt")

REDACTED = "**REDACTED**"

# Keyword-value lines (EdgeOS / EdgeSwitch style): `pre-shared-secret s3cr3t`.
# Longer keywords listed first so e.g. "pre-shared-secret" is consumed whole.
# Optional single digit between keyword and value covers Cisco-style
# encryption levels ("password 7 abcdef").
_KEYWORD_RE = re.compile(
    r"(?P<key>\b(?:pre-shared-secret|shared-secret|plaintext-password|"
    r"encrypted-password|enable\s+secret|enable\s+password|"
    r"password|passphrase|authentication-key|wpa-psk|"
    r"server\s+key|community|secret|"
    r"snmp-server\s+community|key-string|key-hash|"
    r"set\s+passwd|set\s+password|set\s+private-key|set\s+psksecret|"
    r"set\s+phash|set\s+md5-key|set\s+auth-password-l1|set\s+auth-password-l2)\b)"
    r"(?P<sep>[^\S\n]+(?:[0-7][^\S\n]+)?)"
    r"(?P<val>\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)

# RouterOS key=value style (`password="x"`). `/export` omits these unless
# show-sensitive is used — kept as defense in depth.
_KV_RE = re.compile(
    r"(?P<key>\b(?:password|secret|passphrase|private-key|psk)\b)"
    r"=(?P<val>\"[^\"]*\"|\S+)",
    re.IGNORECASE,
)

# BGP communities ("65000:100") share the `community` keyword with SNMP but
# are routing policy, not secrets — leave them intact.
_BGP_COMMUNITY_RE = re.compile(r"^[\"']?\d+:\d+")

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# Anything with 2+ colons made of hex/colon/dot chars is an IPv6 candidate;
# ipaddress.ip_address() is the actual validator (MACs and timestamps fail it).
_IPV6_RE = re.compile(r"(?<![\w:.])[0-9A-Fa-f:]*:[0-9A-Fa-f]{1,4}:[0-9A-Fa-f:.]*")

# Public resolvers everyone points DNS at — masking them adds noise, not privacy.
_WELL_KNOWN = {
    "8.8.8.8", "8.8.4.4",            # Google
    "1.1.1.1", "1.0.0.1",            # Cloudflare
    "9.9.9.9", "149.112.112.112",    # Quad9
    "208.67.222.222", "208.67.220.220",  # OpenDNS
}


@dataclass
class SanitizeResult:
    config: str
    secrets_masked: int = 0
    ips_masked: int = 0


def _load_salt() -> bytes:
    ensure_dirs()
    if os.path.exists(SALT_PATH):
        return bytes.fromhex(Path(SALT_PATH).read_text().strip())
    salt = secrets.token_hex(32)
    Path(SALT_PATH).write_text(salt)
    os.chmod(SALT_PATH, 0o600)
    return bytes.fromhex(salt)


def _mask_secrets(text: str) -> tuple[str, int]:
    count = 0

    def _kw_sub(m: re.Match) -> str:
        nonlocal count
        if m.group("key").lower() == "community" and _BGP_COMMUNITY_RE.match(m.group("val")):
            return m.group(0)
        count += 1
        return f"{m.group('key')} {REDACTED}"

    def _kv_sub(m: re.Match) -> str:
        nonlocal count
        count += 1
        return f"{m.group('key')}={REDACTED}"

    text = _KEYWORD_RE.sub(_kw_sub, text)
    text = _KV_RE.sub(_kv_sub, text)
    return text, count


def _should_mask_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if str(addr) in _WELL_KNOWN:
        return False
    return addr.is_global and not addr.is_multicast


def _mask_public_ips(text: str, salt: bytes) -> tuple[str, int]:
    masked: set[str] = set()

    def _sub(m: re.Match, prefix: str) -> str:
        raw = m.group(0)
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return raw
        if not _should_mask_ip(addr):
            return raw
        masked.add(raw)
        digest = hmac.new(salt, str(addr).encode(), hashlib.sha256).hexdigest()[:6]
        return f"{prefix}-{digest}"

    text = _IPV4_RE.sub(lambda m: _sub(m, "EXT-IP"), text)
    text = _IPV6_RE.sub(lambda m: _sub(m, "EXT-IP6"), text)
    return text, len(masked)


def sanitize_config(
    text: str,
    *,
    mask_secrets: bool = True,
    mask_public_ips: bool = True,
) -> SanitizeResult:
    secrets_masked = 0
    ips_masked = 0

    if mask_secrets:
        text, secrets_masked = _mask_secrets(text)
    if mask_public_ips:
        text, ips_masked = _mask_public_ips(text, _load_salt())

    return SanitizeResult(config=text, secrets_masked=secrets_masked, ips_masked=ips_masked)
