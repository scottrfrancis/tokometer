"""Find the hosts a shell command would contact.

Text-only mentions (commit messages, echo, heredoc bodies) do not count: a host
is reported only when the segment's tool is a network tool. Nothing is run.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import List, Set
from urllib.parse import urlsplit

NETWORK_TOOLS = frozenset(
    {"curl", "wget", "nc", "ncat", "socat", "ssh", "scp", "sftp", "rsync", "http", "https"}
)

_GIT_NET = frozenset({"clone", "fetch", "pull", "push", "ls-remote"})
_PY_MARKERS = ("urllib", "requests", "http.client", "socket")
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>`)]+")
_DEVTCP_RE = re.compile(r"/dev/(?:tcp|udp)/([^/\s'\"]+)/")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?(\.[A-Za-z0-9\-]+)*$")
_SCP_RE = re.compile(r"^(?:[^@/\s:]+@)?([^@/\s:\[\]]+):(?!//)")
# Options that consume the following token, per tool.
_ARG_OPTS = {
    "ssh": {"-p", "-i", "-l", "-o", "-F", "-J", "-L", "-R", "-D", "-b", "-c", "-E", "-e", "-S", "-w", "-W"},
    "scp": {"-P", "-i", "-o", "-F", "-J", "-c", "-l", "-S"},
    "sftp": {"-P", "-i", "-o", "-F", "-J", "-c", "-l", "-S", "-b"},
    "rsync": {"-e", "--rsh", "--port", "--include", "--exclude", "-f", "--filter"},
    "nc": {"-p", "-s", "-w", "-i", "-q", "-X", "-x", "-T"},
    "curl": {"-o", "-H", "-d", "-X", "-u", "-A", "-e", "-F", "-T", "-b", "-c", "-m", "-w", "-K",
             "--data", "--data-binary", "--data-raw", "--header", "--output", "--user",
             "--request", "--user-agent", "--upload-file", "--form", "--max-time", "--cookie"},
    "wget": {"-O", "-o", "-U", "-T", "-t", "-P", "-e", "--header", "--user-agent", "--output-document",
             "--post-data", "--post-file", "--timeout", "--tries"},
}
_ARG_OPTS["ncat"] = _ARG_OPTS["nc"]
_ARG_OPTS["http"] = _ARG_OPTS["https"] = _ARG_OPTS["curl"]


def _split_raw(command: str) -> List[str]:
    """Split on | ; && || newlines and subshell openers, outside quotes."""
    out: List[str] = []
    buf: List[str] = []
    quote = ""
    i, n = 0, len(command)

    def flush() -> None:
        out.append("".join(buf))
        buf.clear()

    while i < n:
        c = command[i]
        if quote == "'":
            buf.append(c)
            if c == "'":
                quote = ""
        elif c == "\\" and i + 1 < n:
            buf.append(c)
            buf.append(command[i + 1])
            i += 1
        elif quote == '"':
            buf.append(c)
            if c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
            buf.append(c)
        elif c in ";|\n(`)":
            flush()
        elif c == "&" and command[i + 1:i + 2] == "&":
            flush()
            i += 1
        else:
            buf.append(c)
        i += 1
    flush()
    return out


def _tokens(segment: str) -> List[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def segments(command: str) -> List[List[str]]:
    result = []
    for raw in _split_raw(command or ""):
        toks = _tokens(raw)
        if toks:
            result.append(toks)
    return result


def _is_assignment(tok: str) -> bool:
    return re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok) is not None


def _strip_prefixes(toks: List[str]) -> List[str]:
    """Drop sudo, env VAR=x, timeout N, nohup, time and leading assignments."""
    i = 0
    while i < len(toks):
        t = toks[i]
        name = os.path.basename(t)
        if _is_assignment(t) or name in ("nohup", "time", "command", "exec"):
            i += 1
        elif name in ("sudo", "env", "timeout"):
            i += 1
            while i < len(toks) and (toks[i].startswith("-") or _is_assignment(toks[i])):
                i += 1
            if name == "timeout" and i < len(toks) and re.match(r"^\d", toks[i]):
                i += 1
        else:
            break
    return toks[i:]


def _url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _url_hosts(text: str) -> Set[str]:
    return {h for h in (_url_host(u) for u in _URL_RE.findall(text)) if h}


def _positional(tool: str, args: List[str]) -> List[str]:
    skip = _ARG_OPTS.get(tool, set())
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            if a in skip:
                i += 1
        else:
            out.append(a)
        i += 1
    return out


def _bare_host(tok: str) -> str:
    tok = tok.split("/", 1)[0]
    if tok.startswith("["):
        return ""
    host = tok.rsplit("@", 1)[-1].split(":", 1)[0].lower()
    return host if host and _HOST_RE.match(host) else ""


def _segment_hosts(toks: List[str]) -> Set[str]:
    toks = _strip_prefixes(toks)
    if not toks:
        return set()
    tool = os.path.basename(toks[0])
    args = toks[1:]
    text = " ".join(args)
    hosts: Set[str] = set()

    if tool == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-C", "-c") else 1
        if i < len(args) and args[i] in _GIT_NET:
            hosts |= _url_hosts(text)
            for a in args[i + 1:]:
                m = _SCP_RE.match(a)
                if m and not a.startswith("-"):
                    hosts.add(m.group(1).lower())
        return hosts

    if tool.startswith("python"):
        if "-c" in args and any(m in text for m in _PY_MARKERS):
            hosts |= _url_hosts(text)
        return hosts

    if tool not in NETWORK_TOOLS:
        return hosts

    if tool not in ("ssh", "nc", "ncat"):  # args after the host are remote text
        hosts |= _url_hosts(text)
    pos = _positional(tool, args)
    if tool in ("ssh", "nc", "ncat"):
        if pos:
            h = _bare_host(pos[0])
            if h:
                hosts.add(h)
    elif tool == "socat":
        for a in pos:
            m = re.match(r"^(?:TCP4?|TCP6?|UDP4?|OPENSSL|SSL):([^:,]+):", a, re.I)
            if m:
                hosts.add(m.group(1).lower())
    elif tool in ("scp", "sftp", "rsync"):
        for a in pos:
            m = _SCP_RE.match(a)
            if m:
                hosts.add(m.group(1).lower())
        if tool == "sftp" and pos and "://" not in pos[0]:
            h = _bare_host(pos[0])
            if h:
                hosts.add(h)
    elif tool in ("curl", "wget", "http", "https"):
        for a in pos:
            if "://" in a:
                continue
            h = _bare_host(a)
            if h and ("." in h or h == "localhost"):
                hosts.add(h)
    return hosts


def contacted_hosts(command: str) -> Set[str]:
    command = command or ""
    hosts: Set[str] = set(m.lower() for m in _DEVTCP_RE.findall(command))
    for toks in segments(command):
        hosts |= _segment_hosts(toks)
    return hosts
