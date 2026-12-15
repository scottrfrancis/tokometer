from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Set

from collectors.omp import is_self_hosted

_DOC_V6 = ipaddress.ip_network("2001:db8::/32")
_SLD = {"co", "com", "net", "org", "ac", "gov", "edu"}


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def registered_domain(host: str) -> str:
    host = host.strip().strip(".").lower()
    if not host or _is_ip(host):
        return host
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    keep = 3 if labels[-2] in _SLD and len(labels[-1]) == 2 else 2
    return ".".join(labels[-keep:])


# collectors.omp counts *.ts.net as self-hosted, which is right for a model endpoint. As a
# destination it is not: a Tailscale Funnel name is reachable from the internet, so the
# watch treats tailnet names as off the LAN. Tailnet addresses (100.64.0.0/10) stay LAN.
# Owners add their own tailnet name to watch-allow.txt.
_NOT_LAN_SUFFIXES = (".ts.net",)


def is_lan_host(host: str) -> bool:
    """Whether a destination is on this machine or the LAN, for the upload and
    new-destination rules. Model endpoints use collectors.omp.is_self_hosted instead."""
    host = host.strip().lower()
    if not host or any(c in host for c in "/@ \t\r\n\\"):
        return False
    if host.startswith("["):
        end = host.find("]")
        if end < 0 or host[end + 1:] and not re.fullmatch(r":\d+", host[end + 1:]):
            return False
        host = host[1:end]
    elif host.count(":") == 1:
        host, port = host.split(":")
        if not port.isdigit():
            return False
    if "[" in host or "]" in host:
        return False
    if host.rstrip(".").endswith(_NOT_LAN_SUFFIXES):
        return False
    if ":" in host:
        if not _is_ip(host):
            return False
        if ipaddress.ip_address(host) in _DOC_V6:
            return False  # documentation range, not a LAN address
        host = "[%s]" % host
    try:
        return is_self_hosted("http://%s" % host)
    except ValueError:
        return False


def load_domain_list(path: Path) -> Set[str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return set()
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line:
            out.add(line)
    return out


def domain_matches(host: str, domains: Set[str]) -> bool:
    host = host.strip().strip(".").lower()
    return any(host == d or host.endswith("." + d) for d in domains)
