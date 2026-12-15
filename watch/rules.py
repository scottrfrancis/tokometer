"""Rules: pure functions from one tool call to the hits it trips.

Nothing here runs, fetches or resolves anything it reads. The only state is the
Context the caller passes in: the allow and watch lists, and the first-seen sets,
which evaluate() updates.
"""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from watch.model import Hit, ToolCall
from watch.net import domain_matches, is_lan_host, registered_domain
from watch.shell import (
    EXEC_TOOLS, SHELLS, contacted_hosts, drop_redirects, pipeline, segment_hosts,
)

METADATA_HOSTS = frozenset(
    {"169.254.169.254", "fd00:ec2::254", "100.100.100.200", "metadata.google.internal"}
)



def _numeric_host(host: str) -> str:
    """A numeric host in the form METADATA_HOSTS uses, so `2852039166`, `0xA9FEA9FE`,
    `::ffff:169.254.169.254` and `fd00:ec2:0::254` compare equal to their usual spelling.
    Any other host comes back as it was."""
    text = host.strip("[]").lower()
    try:
        if text.isdigit():
            addr = ipaddress.ip_address(int(text))
        elif text.startswith("0x") and len(text) > 2:
            addr = ipaddress.ip_address(int(text, 16))
        else:
            addr = ipaddress.ip_address(text)
    except ValueError:
        return host
    mapped = getattr(addr, "ipv4_mapped", None)
    return str(mapped or addr)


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
    """backfill is true while the reader whose calls are being evaluated has not yet
    finished a clean pass; backfilled names the readers that have (the runner keeps it)."""
    allow: Set[str] = field(default_factory=set)
    watched: Set[str] = field(default_factory=set)
    seen_domains: Set[str] = field(default_factory=set)
    seen_secret_reads: Set[str] = field(default_factory=set)
    backfill: bool = False
    backfilled: Set[str] = field(default_factory=set)


_FETCHERS = frozenset({"curl", "wget", "http", "https"})
_NAMESPACE_TOOLS = frozenset({"unshare", "nsenter"})
_ENV_SAFE = frozenset({".env.example", ".env.sample", ".env.template"})
_SSH_KEYS = frozenset({"id_rsa", "id_ed25519", "id_ecdsa"})

# Options that consume a value, per tool family, so values are not read as operands.
_SHORT_ARG = {
    "curl": set("oHdXuAeFTbcmwKxrQ"),
    "wget": set("OoUTtPeiBaQlwWXAIDRn"),
    "python": set("cmWX"),
    "perl": set("eEIM"),
    "ruby": set("eIr"),
    "node": set("erp"),
    "shell": set("oO"),
}
_LONG_ARG = {
    "curl": {"--output", "--upload-file", "--form", "--form-string", "--request", "--header",
             "--data", "--data-binary", "--data-raw", "--data-ascii", "--data-urlencode",
             "--json", "--user", "--user-agent", "--max-time", "--cookie", "--proxy"},
    "wget": {"--output-document", "--output-file", "--post-data", "--post-file", "--body-data",
             "--body-file", "--method", "--header", "--timeout", "--user-agent", "--tries"},
}
_CODE_FLAGS = {"python": {"-c", "-m"}, "perl": {"-e", "-E"}, "ruby": {"-e"}, "node": {"-e", "-p"}}


def _tool(toks: List[str]) -> str:
    return os.path.basename(toks[0]) if toks else ""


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


def _family(tool: str) -> str:
    if tool.startswith("python"):
        return "python"
    if tool in SHELLS:
        return "shell"
    if tool in ("http", "https"):
        return "curl"
    return tool


def _opts(family: str, args: List[str]) -> List[Tuple[str, Optional[str]]]:
    """Parse options into (name, value) pairs; short clusters like -sSLo work."""
    short_arg = _SHORT_ARG.get(family, set())
    long_arg = _LONG_ARG.get(family, set())
    out: List[Tuple[str, Optional[str]]] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if eq:
                out.append((name, val))
            elif name in long_arg and i + 1 < n:
                out.append((name, args[i + 1]))
                i += 1
            else:
                out.append((name, None))
        elif a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                ch = a[j]
                if ch in short_arg:
                    val = a[j + 1:]
                    if not val and i + 1 < n:
                        val = args[i + 1]
                        i += 1
                    out.append(("-" + ch, val or None))
                    break
                out.append(("-" + ch, None))
                j += 1
        i += 1
    return out


def _urls(args: List[str]) -> List[str]:
    return [a for a in args if "://" in a and not a.startswith("-")]


def _url_basename(url: str, default: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return default
    return os.path.basename(path) or default


def _norm(path: str) -> str:
    return os.path.normpath(path)


def _fetch_target(toks: List[str]) -> str:
    hosts = sorted(segment_hosts(toks))
    return hosts[0] if hosts else ""


def _fetch_outputs(toks: List[str]) -> Set[str]:
    tool = _tool(toks)
    args = toks[1:]
    out: Set[str] = set()
    opts = _opts(_family(tool), args)
    if tool == "curl":
        for name, val in opts:
            if name in ("-o", "--output") and val:
                out.add(val)
            elif name in ("-O", "--remote-name"):
                out.update(_url_basename(u, "") for u in _urls(args))
    elif tool == "wget":
        given = [v for n, v in opts if n in ("-O", "--output-document") and v]
        if given:
            out.update(given)
        else:
            out.update(_url_basename(u, "index.html") for u in _urls(args))
    for i, a in enumerate(toks):
        if a in (">", ">>") and i + 1 < len(toks):
            out.add(toks[i + 1])
        elif a.startswith(">") and len(a) > 1 and not a.startswith(">&"):
            out.add(a.lstrip(">"))
    return {_norm(o) for o in out if o and o != "-"}


def _input_redirect(toks: List[str]) -> Optional[str]:
    """Target of a `< file` redirect (not a heredoc or here-string), or None."""
    raw = toks[1:]
    for i, a in enumerate(raw):
        if a == "<" and i + 1 < len(raw):
            return raw[i + 1]
        if a.startswith("<") and not a.startswith("<<") and len(a) > 1:
            return a[1:]
    return None


def _stdin_or_script(tool: str, toks: List[str]) -> Optional[Tuple[bool, Optional[str]]]:
    """For an interpreter segment: (reads_stdin, script_path), or None if it runs
    code given on its own command line (-c, -e) or none at all."""
    args = drop_redirects(toks[1:])
    if tool in (".", "source"):
        pos = [a for a in args if not a.startswith("-")]
        return (False, pos[0]) if pos else None
    family = _family(tool)
    opts = _opts(family, args)
    names = {n for n, _ in opts}
    if names & _CODE_FLAGS.get(family, set()):
        return None
    # positional operands: skip option values consumed by _opts
    consumed = {v for n, v in opts if v is not None and n in
                {"-" + c for c in _SHORT_ARG.get(family, set())}}
    pos = [a for a in args if (not a.startswith("-") or a == "-") and a not in consumed]
    stdin = "-s" in names or not pos or pos[0] == "-"
    if stdin:
        redirected = _input_redirect(toks)
        return (False, redirected) if redirected else (True, None)
    return (False, pos[0])


def _piped_fetcher(entries: List[Tuple[str, List[str]]], i: int) -> Optional[List[str]]:
    """The fetcher feeding entry i through a run of pipes, if any."""
    k = i
    while k > 0 and entries[k][0] in ("|", "|&"):
        k -= 1
        if _tool(entries[k][1]) in _FETCHERS:
            return entries[k][1]
    return None


def _pipe_to_shell(entries: List[Tuple[str, List[str]]]) -> Optional[str]:
    downloads: Dict[str, str] = {}
    for idx, (op, toks) in enumerate(entries):
        tool = _tool(toks)
        if tool in _FETCHERS:
            target = _fetch_target(toks)
            if op == "exec-sub":
                return target or tool
            for out in _fetch_outputs(toks):
                downloads[out] = target or out
        elif tool in EXEC_TOOLS or tool.startswith("python"):
            got = _stdin_or_script(tool, toks)
            if got is not None:
                stdin, script = got
                feeder = _piped_fetcher(entries, idx) if stdin else None
                if feeder is not None:
                    return _fetch_target(feeder) or "stdin"
                if script and _norm(script) in downloads:
                    return downloads[_norm(script)]
        elif toks[0].startswith(("./", "/", "~")) and _norm(toks[0]) in downloads:
            return downloads[_norm(toks[0])]
    return None


def _is_upload(toks: List[str]) -> bool:
    tool = _tool(toks)
    opts = _opts(_family(tool), toks[1:])
    names = {n for n, _ in opts}
    method = ""
    for n, v in opts:
        if n in ("-X", "--request", "--method") and v:
            method = v.upper()
    if tool == "wget":
        if names & {"--post-file", "--body-file"}:
            return True
        return method == "PUT" and bool(names & {"--post-data", "--body-data"})
    # curl and httpie-style tools
    if names & {"-T", "--upload-file"}:
        return True
    literal = False
    for n, v in opts:
        if n in ("-F", "--form", "--form-string") and v and "@" in v:
            return True
        if n in ("-d", "--data", "--data-binary", "--data-ascii", "--data-urlencode", "--json"):
            if v and v.startswith("@"):
                return True
            literal = True
        elif n == "--data-raw":
            literal = True
    return literal and method == "PUT"


_READERS = frozenset({"cat", "less", "more", "head", "tail", "grep", "rg", "sed", "awk", "gawk",
                      "source", ".", "base64", "xxd", "strings"})
_PATTERN_FIRST = frozenset({"grep", "rg", "sed", "awk", "gawk"})
_PATTERN_FLAGS = {"-e", "-f", "--regexp", "--file"}
_COPIERS = frozenset({"cp", "scp", "rsync"})


def _read_operands(toks: List[str]) -> List[str]:
    """Paths a command reads, by the rules of the reading tools only."""
    tool = _tool(toks)
    paths: List[str] = []
    raw = toks[1:]
    for i, a in enumerate(raw):  # input redirects read their target
        if a == "<" and i + 1 < len(raw):
            paths.append(raw[i + 1])
        elif a.startswith("<") and not a.startswith("<<") and len(a) > 1:
            paths.append(a[1:])
    args = drop_redirects(raw)
    pos = [a for a in args if not a.startswith("-")]
    if tool in _READERS:
        if tool in (".", "source"):
            pos = pos[:1]
        elif tool in _PATTERN_FIRST and not (_PATTERN_FLAGS & set(args)):
            pos = pos[1:]
        paths.extend(pos)
    elif tool in _COPIERS and len(pos) >= 2:
        for a in pos[:-1]:
            if tool != "cp" and ":" in a and not a.startswith("/"):
                a = a.split(":", 1)[1]
            paths.append(a)
    elif tool == "curl":
        for n, v in _opts("curl", args):
            if not v:
                continue
            if n in ("-T", "--upload-file"):
                paths.append(v)
            elif n in ("-d", "--data", "--data-binary", "--data-urlencode", "--json") \
                    and v.startswith("@"):
                paths.append(v[1:])
            elif n in ("-F", "--form") and "@" in v:
                paths.append(v.split("@", 1)[1].split(";", 1)[0])
    return paths


def _secret_targets(call: ToolCall, cmds: List[List[str]]) -> List[Tuple[str, str]]:
    """(target, first-seen key) pairs for secret reads."""
    found: List[Tuple[str, str]] = []

    def key_for(path: str) -> str:
        if path.startswith("~"):
            return "%s|%s" % (call.cwd, _norm(path))
        return "%s|%s" % (call.cwd, _norm(os.path.join(call.cwd or "", path)))

    def check(path: str) -> None:
        path = path.strip()
        norm = path.rstrip("/")
        name = os.path.basename(norm)
        parts = norm.split("/")
        if (name == ".env" or (name.startswith(".env.") and name not in _ENV_SAFE)
                or name in (".envrc", ".netrc")):
            found.append((name, key_for(path)))
        elif name in _SSH_KEYS and ".ssh" in parts[:-1]:
            found.append((name, key_for(path)))
        elif norm.endswith(".aws/credentials"):
            found.append((".aws/credentials", key_for(path)))

    if call.kind == "read":
        check(call.text)
    elif call.kind == "shell":
        for toks in cmds:
            for p in _read_operands(toks):
                check(p)
            if (_tool(toks) == "security" and len(toks) > 1
                    and toks[1] in ("find-generic-password", "find-internet-password")):
                found.append(("keychain", "%s|keychain" % call.cwd))
    return found


def evaluate(call: ToolCall, ctx: Context) -> List[Hit]:
    hits: List[Hit] = []
    seen: Set[Tuple[str, str]] = set()

    def add(rule: str, target: str) -> None:
        if (rule, target) not in seen:
            seen.add((rule, target))
            hits.append(Hit(rule=rule, severity=SEVERITY[rule], target=target))

    shell = call.kind == "shell"
    entries = pipeline(call.text) if shell else []
    cmds = [t for _, t in entries]
    hosts = _call_hosts(call)

    for host in sorted(hosts):
        if host in METADATA_HOSTS or _numeric_host(host) in METADATA_HOSTS:
            add("metadata", host)
        if domain_matches(host, ctx.watched):
            add("watched-domain", host)

    if shell:
        pipe_target = _pipe_to_shell(entries)
        if pipe_target:
            add("pipe-to-shell", pipe_target)
        for toks in cmds:
            tool = _tool(toks)
            if tool in _NAMESPACE_TOOLS:
                add("namespace", tool)
            if tool in _FETCHERS and _is_upload(toks):
                for host in sorted(segment_hosts(toks)):
                    if not is_lan_host(host) and not domain_matches(host, ctx.allow):
                        add("upload", host)

    for target, key in _secret_targets(call, cmds):
        if call.local_model:
            add("secret-read", target)
        else:
            if key not in ctx.seen_secret_reads:
                ctx.seen_secret_reads.add(key)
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
