"""Find the hosts a shell command would contact.

Text-only mentions (commit messages, echo, heredoc bodies) do not count: a host
is reported only when the segment's tool is a network tool. Nothing is run.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import List, Optional, Set, Tuple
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


# `<<WORD` opens a heredoc; `<<<WORD` is a here-string, whose following lines are commands.
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def strip_heredocs(command: str) -> str:
    """Remove heredoc bodies (after `<<WORD`, `<<'WORD'`, `<<-WORD`, up to the line that
    is WORD) so their text is never parsed as commands. The opening line stays. A `<<`
    with no terminating line is left alone."""
    lines = (command or "").split("\n")
    out: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        words = [m.group(2) for m in _HEREDOC_RE.finditer(line)]
        for word in words:
            end = next((k for k in range(i, len(lines)) if lines[k].strip() == word), None)
            if end is None:
                break
            i = end + 1
    return "\n".join(out)


def _split_ops(command: str) -> List[Tuple[str, str]]:
    """Split on | ; && || newlines and subshell openers, outside quotes.

    Each piece is paired with the operator that precedes it ("" for the first)."""
    out: List[Tuple[str, str]] = []
    buf: List[str] = []
    quote = ""
    op = ""
    i, n = 0, len(command)

    def flush() -> None:
        out.append((op, "".join(buf)))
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
        elif c == "|" and command[i + 1:i + 2] == "|":
            flush()
            op = "||"
            i += 1
        elif c == "|" and command[i + 1:i + 2] == "&":
            flush()
            op = "|&"
            i += 1
        elif c in ";|\n(`)":
            flush()
            op = c
        elif c == "&" and command[i + 1:i + 2] == "&":
            flush()
            op = "&&"
            i += 1
        elif c == "&" and command[i + 1:i + 2] != ">" and command[i - 1:i] not in (">", "<") and i > 0:
            flush()  # lone & backgrounds the previous command
            op = "&"
        else:
            buf.append(c)
        i += 1
    flush()
    return out


def _split_raw(command: str) -> List[str]:
    return [text for _, text in _split_ops(command)]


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


_KEYWORDS = frozenset({"then", "do", "else", "elif", "{", "!", "while", "until", "if"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
SHELLS = _SHELLS
# Wrapper commands: options that take a value (the flags themselves are skipped).
_WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"},
    "env": {"-u", "-C", "-S"},
    "timeout": {"-s", "-k"},
    "time": set(),
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
    "setsid": set(),
    "stdbuf": set(),
    "nohup": set(),
    "command": set(),
    "exec": {"-a"},
    "xargs": {"-I", "-n", "-P", "-d", "-L", "-s", "-E", "-a", "-i"},
}


def _strip_prefixes(toks: List[str]) -> List[str]:
    """Drop compound keywords, assignments and wrappers (sudo, env, timeout...)."""
    i = 0
    while i < len(toks):
        t = toks[i]
        name = os.path.basename(t)
        if _is_assignment(t) or t in _KEYWORDS:
            i += 1
        elif name in _WRAPPERS:
            takes = _WRAPPERS[name]
            i += 1
            while i < len(toks) and (toks[i].startswith("-") or _is_assignment(toks[i])):
                i += 2 if toks[i] in takes else 1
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
            elif not a.startswith("--"):
                for j, ch in enumerate(a[1:], 1):  # cluster such as -sSLo FILE
                    if "-" + ch in skip:
                        if j == len(a) - 1:
                            i += 1
                        break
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


_REDIR_RE = re.compile(r"^(?:\d*|&)(?:>>?|<)&?(.*)$")


def _drop_redirects(toks: List[str]) -> List[str]:
    out, i = [], 0
    while i < len(toks):
        m = _REDIR_RE.match(toks[i])
        if m:
            if not m.group(1):  # operator alone: the target is the next token
                i += 1
        else:
            out.append(toks[i])
        i += 1
    return out


def _segment_hosts(toks: List[str]) -> Set[str]:
    toks = _drop_redirects(_strip_prefixes(toks))
    if not toks:
        return set()
    tool = os.path.basename(toks[0])
    args = toks[1:]
    text = " ".join(args)
    hosts: Set[str] = set()

    if tool in _SHELLS or tool == "eval":
        return hosts  # commands() has already unwrapped their bodies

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


def _substitutions(command: str) -> List[str]:
    """Bodies of the outermost $(...) and `...` outside single quotes, double-quoted ones
    included. Substitutions nested inside a body are found when _walk reads that body, so
    each level of nesting is scanned once."""
    found: List[str] = []
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\":
            i += 1
        elif c == "'" and quote == "":
            quote = "'"
        elif c == '"':
            quote = "" if quote == '"' else '"'
        elif c == "$" and command[i + 1:i + 2] == "(":
            depth, j = 1, i + 2
            while j < n and depth:
                depth += {"(": 1, ")": -1}.get(command[j], 0)
                j += 1
            found.append(command[i + 2:j - 1 if depth == 0 else j])
            i = j - 1
        elif c == "`":
            j = command.find("`", i + 1)
            j = n if j < 0 else j
            found.append(command[i + 1:j])
            i = j
        i += 1
    return found


EXEC_TOOLS = _SHELLS | {"perl", "ruby", "node", "source", "."}


def _shell_body(toks: List[str]) -> Optional[str]:
    """The command text a shell -c or eval segment runs, or None."""
    tool = os.path.basename(toks[0])
    args = toks[1:]
    if tool == "eval":
        return " ".join(args)
    if tool in _SHELLS:
        for j, a in enumerate(args):
            if a.startswith("-") and not a.startswith("--") and "c" in a and j + 1 < len(args):
                return args[j + 1]
    return None


def _is_one_substitution(body: str) -> bool:
    """True when the whole text is a single $(...) or `...`, so its output is what runs."""
    b = body.strip()
    if len(b) > 1 and b[0] == b[-1] == '"':
        b = b[1:-1]
    one = (b.startswith("$(") and b.endswith(")")) or (b.startswith("`") and b.endswith("`") and b.count("`") == 2)
    return one and len(_substitutions(b)) == 1


# How deep _walk follows `bash -c`, eval and $(...) nesting. Each level is read once, so a
# deeper command costs time in proportion to its length; past the cap the text is not read.
_MAX_DEPTH = 20


def _walk(command: str, depth: int = 0, exec_subs: bool = False) -> List[Tuple[str, List[str]]]:
    """(operator, tokens) for every command, `bash -c`, eval, $(...), backticks and
    <(...) bodies unwrapped. The operator is what precedes the command: "|", "&&", ";",
    and "exec-sub" for a command whose output a shell or eval runs."""
    out: List[Tuple[str, List[str]]] = []
    if depth > _MAX_DEPTH:
        return out
    command = strip_heredocs(command or "")
    prev: List[str] = []
    for op, raw in _split_ops(command):
        toks = _strip_prefixes(_tokens(raw))
        if not toks:
            continue
        if op == "(" and prev and prev[-1] == "<" and os.path.basename(prev[0]) in EXEC_TOOLS:
            op = "exec-sub"  # bash <(curl ...)
        body = _shell_body(toks)
        if body is not None:
            inner = _walk(body, depth + 1, _is_one_substitution(body))
            if inner:
                inner[0] = (op, inner[0][1])
            out.extend(inner)
        else:
            out.append((op, toks))
        prev = toks
    for inner_cmd in _substitutions(command):
        for op, toks in _walk(inner_cmd, depth + 1):
            out.append(("exec-sub" if exec_subs else op, toks))
    return out


def commands(command: str) -> List[List[str]]:
    """Every command in the text as a token list: wrappers (sudo, env...) stripped,
    `bash -c` and eval bodies, $(...) and `...` substitutions and <(...) unwrapped."""
    return [toks for _, toks in _walk(command)]


def pipeline(command: str) -> List[Tuple[str, List[str]]]:
    """Like commands(), with the operator that precedes each command."""
    return _walk(command)


def segment_hosts(toks: List[str]) -> Set[str]:
    """Hosts one command (a token list from commands()) would contact."""
    return _segment_hosts(toks)


def drop_redirects(toks: List[str]) -> List[str]:
    return _drop_redirects(toks)


def contacted_hosts(command: str) -> Set[str]:
    command = strip_heredocs(command or "")
    hosts: Set[str] = set(m.lower() for m in _DEVTCP_RE.findall(command))
    for toks in commands(command):
        hosts |= _segment_hosts(toks)
    return hosts
