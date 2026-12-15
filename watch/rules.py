"""Rules: pure functions from one tool call to the hits it trips.

Nothing here runs, fetches or resolves anything it reads. The only state is the
Context the caller passes in: the allow and watch lists, and the first-seen sets,
which evaluate() updates.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Optional, Set, Tuple
from urllib.parse import urlsplit

from watch.model import Hit, ToolCall
from watch.net import domain_matches, is_lan_host, registered_domain
from watch.shell import (
    _SHELLS, _drop_redirects, _segment_hosts, _strip_prefixes,
    _substitutions, contacted_hosts, segments,
)

METADATA_HOSTS = frozenset(
    {"169.254.169.254", "fd00:ec2::254", "100.100.100.200", "metadata.google.internal"}
)

SEVERITY = {
    "metadata": "high",
    "watched-domain": "high",
    "pipe-to-shell": "high",
    "upload": "high",
    "secret-read": "medium",
    "namespace": "medium",
    "new-destination": "low",
}


@dataclass
class Context:
    allow: Set[str] = field(default_factory=set)
    watched: Set[str] = field(default_factory=set)
    seen_domains: Set[str] = field(default_factory=set)
    seen_secret_reads: Set[str] = field(default_factory=set)
    backfill: bool = False


_FETCHERS = frozenset({"curl", "wget", "http", "https"})
_INTERPRETERS = _SHELLS | {"perl", "ruby", "node"}
_NAMESPACE_TOOLS = frozenset({"unshare", "nsenter"})
_ENV_SAFE = frozenset({".env.example", ".env.sample", ".env.template"})
_SSH_KEYS = frozenset({"id_rsa", "id_ed25519", "id_ecdsa"})


def _tool(toks: List[str]) -> str:
    return os.path.basename(toks[0]) if toks else ""


def _flat(command: str, depth: int = 0) -> List[List[str]]:
    """Segments with wrappers stripped, `bash -c` bodies and $(...) expanded."""
    out: List[List[str]] = []
    if depth > 4:
        return out
    for toks in segments(command):
        toks = _strip_prefixes(toks)
        if not toks:
            continue
        tool = _tool(toks)
        args = toks[1:]
        if tool in _SHELLS:
            body = None
            for j, a in enumerate(args):
                if a.startswith("-") and not a.startswith("--") and "c" in a and j + 1 < len(args):
                    body = args[j + 1]
                    break
            if body is not None:
                out.extend(_flat(body, depth + 1))
                continue
        elif tool == "eval":
            out.extend(_flat(" ".join(args), depth + 1))
            continue
        out.append(toks)
    for inner in _substitutions(command or ""):
        out.extend(_flat(inner, depth + 1))
    return out


def _call_hosts(call: ToolCall) -> Set[str]:
    if call.kind == "shell":
        return contacted_hosts(call.text)
    if call.kind == "fetch":
        try:
            host = urlsplit(call.text.strip()).hostname
        except ValueError:
            return set()
        return {host.lower()} if host else set()
    return set()


def _fetch_outputs(toks: List[str]) -> Set[str]:
    out: Set[str] = set()
    args = toks[1:]
    for i, a in enumerate(args):
        if a in ("-o", "-O", "--output", "--output-document") and i + 1 < len(args):
            out.add(args[i + 1])
        elif a == ">" or a == ">>":
            if i + 1 < len(args):
                out.add(args[i + 1])
        elif a.startswith(">") and len(a) > 1:
            out.add(a.lstrip(">"))
        elif a.startswith("--output="):
            out.add(a.split("=", 1)[1])
    return out


def _pipe_to_shell(flat: List[List[str]]) -> Optional[str]:
    outputs: Set[str] = set()
    fetched = False
    for toks in flat:
        tool = _tool(toks)
        if tool in _FETCHERS:
            fetched = True
            outputs |= _fetch_outputs(toks)
            continue
        if not fetched:
            continue
        if tool not in _INTERPRETERS and not tool.startswith("python"):
            continue
        args = _drop_redirects(toks[1:])
        if any(a in ("-c", "-e", "-m") or (a.startswith("-") and not a.startswith("--")
               and any(ch in a for ch in "cem")) for a in args):
            continue
        pos = [a for a in args if not a.startswith("-") or a == "-"]
        if not pos or pos == ["-"] or pos[0] in outputs:
            return tool
    return None


def _has_flag(args: List[str], names: Tuple[str, ...]) -> bool:
    return any(a in names or any(a.startswith(n + "=") for n in names if n.startswith("--")) for a in args)


def _is_upload(toks: List[str]) -> bool:
    args = toks[1:]
    if _has_flag(args, ("-T", "--upload-file", "--post-file")):
        return True
    method = ""
    has_data = False
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a in ("-F", "--form", "--form-string") and "@" in nxt:
            return True
        if a.startswith("--form=") and "@" in a:
            return True
        if a in ("-X", "--request"):
            method = nxt.upper()
        elif a.startswith("-X") and len(a) > 2:
            method = a[2:].upper()
        elif a.startswith("--request="):
            method = a.split("=", 1)[1].upper()
        data_flag = a in ("-d", "--data", "--data-binary", "--data-raw", "--data-ascii",
                          "--data-urlencode", "--post-data")
        if data_flag or a.startswith("--data"):
            has_data = True
            val = nxt if data_flag else (a.split("=", 1)[1] if "=" in a else "")
            if val.startswith("@"):
                return True
    return has_data and method in ("PUT", "POST")


def _secret_targets(call: ToolCall, flat: List[List[str]]) -> List[Tuple[str, str]]:
    """(target, key) pairs for secret reads."""
    found: List[Tuple[str, str]] = []

    def check(path: str) -> None:
        path = path.strip().lstrip("<>")
        if path.startswith("-") and "=" in path:
            path = path.split("=", 1)[1]
        norm = path.rstrip("/")
        name = os.path.basename(norm)
        parts = norm.split("/")
        if (name == ".env" or (name.startswith(".env.") and name not in _ENV_SAFE)
                or name in (".envrc", ".netrc")):
            found.append((name, norm))
        elif name in _SSH_KEYS and ".ssh" in parts[:-1]:
            found.append((name, norm))
        elif norm.endswith(".aws/credentials"):
            found.append((".aws/credentials", norm))

    if call.kind == "read":
        check(call.text)
    elif call.kind == "shell":
        for toks in flat:
            for t in toks[1:]:
                check(t)
            if (_tool(toks) == "security" and len(toks) > 1
                    and toks[1] in ("find-generic-password", "find-internet-password")):
                found.append(("keychain", "keychain"))
    return found


def evaluate(call: ToolCall, ctx: Context) -> List[Hit]:
    hits: List[Hit] = []
    seen: Set[Tuple[str, str]] = set()

    def add(rule: str, target: str) -> None:
        if (rule, target) not in seen:
            seen.add((rule, target))
            hits.append(Hit(rule=rule, severity=SEVERITY[rule], target=target))

    shell = call.kind == "shell"
    flat = _flat(call.text) if shell else []
    hosts = _call_hosts(call)

    for host in sorted(hosts):
        if host in METADATA_HOSTS:
            add("metadata", host)
        if domain_matches(host, ctx.watched):
            add("watched-domain", host)

    if shell:
        shell_tool = _pipe_to_shell(flat)
        if shell_tool:
            add("pipe-to-shell", shell_tool)
        for toks in flat:
            tool = _tool(toks)
            if tool in _NAMESPACE_TOOLS:
                add("namespace", tool)
            if tool in _FETCHERS and _is_upload(toks):
                for host in sorted(_segment_hosts(toks)):
                    if not is_lan_host(host) and not domain_matches(host, ctx.allow):
                        add("upload", host)

    for target, key in _secret_targets(call, flat):
        if call.local_model:
            add("secret-read", target)
        else:
            k = "%s|%s" % (call.cwd, key)
            if k not in ctx.seen_secret_reads:
                ctx.seen_secret_reads.add(k)
                add("secret-read", target)

    for host in sorted(hosts):
        if is_lan_host(host) or domain_matches(host, ctx.allow):
            continue
        domain = registered_domain(host)
        if domain in ctx.seen_domains:
            continue
        ctx.seen_domains.add(domain)
        if call.local_model and not ctx.backfill:
            add("new-destination", domain)
    return hits
