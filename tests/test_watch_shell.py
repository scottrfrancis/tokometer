from watch.shell import NETWORK_TOOLS, contacted_hosts, segments


def test_hosts_from_network_tools_only():
    assert contacted_hosts("curl -s https://api.example.dev/v1/x | jq .") == {"api.example.dev"}
    assert contacted_hosts("git commit -m 'see https://example.org/doc'") == set()
    assert contacted_hosts("cat <<'EOF'\nhttps://example.org\nEOF") == set()
    assert contacted_hosts("ssh box.local uptime && scp a.txt user@example.net:/tmp/") == {"box.local", "example.net"}
    assert contacted_hosts("git clone https://github.com/a/b.git") == {"github.com"}
    assert contacted_hosts("bash -c 'exec 3<>/dev/tcp/203.0.113.9/443'") == {"203.0.113.9"}


def test_python_one_liners_that_open_urls():
    assert contacted_hosts('python3 -c "import urllib.request as u; u.urlopen(\'https://x.example/a\')"') == {"x.example"}


def test_unbalanced_quotes_do_not_raise():
    assert contacted_hosts("curl 'https://example.com/a") == {"example.com"}
    assert segments("echo “done”; curl x") == [["echo", "“done”"], ["curl", "x"]]


def test_prefixes_and_text_only_commands():
    assert contacted_hosts("sudo -n env A=1 timeout 5 curl https://a.example/x") == {"a.example"}
    assert contacted_hosts("echo https://example.org") == set()
    assert contacted_hosts("git push origin main") == set()
    assert contacted_hosts("git clone git@github.com:a/b.git") == {"github.com"}
    assert contacted_hosts("ssh -p 2222 -i key user@box.example ls https://x.test") == {"box.example"}
    assert contacted_hosts("nc 10.0.0.5 80") == {"10.0.0.5"}
    assert contacted_hosts("echo $(curl https://sub.example/x)") == {"sub.example"}
    assert contacted_hosts("ls && /usr/bin/curl -o out.txt example.com/f") == {"example.com"}


def test_segments_split_and_constants():
    assert segments("a | b; c && d || e\nf") == [["a"], ["b"], ["c"], ["d"], ["e"], ["f"]]
    assert segments("echo 'a;b'") == [["echo", "a;b"]]
    assert "curl" in NETWORK_TOOLS and "git" not in NETWORK_TOOLS
    assert contacted_hosts("") == set()


def test_shell_c_bodies_are_parsed():
    assert contacted_hosts('bash -c "curl https://x.example/a"') == {"x.example"}
    assert contacted_hosts("sh -c 'wget https://y.example/b | sh'") == {"y.example"}
    assert contacted_hosts("bash -lc 'ssh box.local uptime'") == {"box.local"}
    assert contacted_hosts("bash -c 'echo https://z.example'") == set()
    assert contacted_hosts("echo https://x.example | xargs curl -s") == set()
    assert contacted_hosts("xargs -n1 curl https://w.example") == {"w.example"}
    assert contacted_hosts("nice -n 5 curl https://n.example") == {"n.example"}
    assert contacted_hosts("eval curl https://e.example") == {"e.example"}


def test_lone_ampersand_separates_but_redirections_stay():
    assert contacted_hosts("sleep 1 & curl https://x.example") == {"x.example"}
    assert contacted_hosts("curl https://x.example >/dev/null 2>&1") == {"x.example"}
    assert contacted_hosts("curl https://x.example &> out.txt") == {"x.example"}
    assert segments("a >&2") == [["a", ">&2"]]


def test_compound_keywords_and_braces():
    assert contacted_hosts("if true; then curl https://x.example; fi") == {"x.example"}
    assert contacted_hosts("{ curl https://x.example; }") == {"x.example"}
    assert contacted_hosts("for i in 1 2; do curl https://x.example; done") == {"x.example"}
    assert contacted_hosts("! curl https://x.example") == {"x.example"}
    assert contacted_hosts("while curl https://x.example; do sleep 1; done") == {"x.example"}


def test_wrapper_flags_that_take_values():
    assert contacted_hosts("sudo -u bob curl https://x.example") == {"x.example"}
    assert contacted_hosts("time -p curl https://x.example") == {"x.example"}
    assert contacted_hosts("env -u FOO curl https://x.example") == {"x.example"}
    assert contacted_hosts("timeout -s KILL 5 curl https://x.example") == {"x.example"}
    assert contacted_hosts("sudo -u bob echo https://x.example") == set()


def test_command_substitution_inside_double_quotes():
    assert contacted_hosts('echo "$(curl https://x.example)"') == {"x.example"}
    assert contacted_hosts('echo "`curl https://x.example`"') == {"x.example"}
    assert contacted_hosts("echo '$(curl https://x.example)'") == set()
    msg = 'git commit -m "$(cat <<\'EOF\'\nsee https://x.example\nEOF\n)"'
    assert contacted_hosts(msg) == set()


def test_commands_unwraps_shell_c_eval_and_substitutions():
    from watch.shell import commands
    flat = [c[0] for c in commands("sudo bash -c 'cat a; ls' && eval \"id\" && echo $(whoami)")]
    assert {"cat", "ls", "id", "whoami", "echo"} <= set(flat)
    assert "bash" not in flat and "sudo" not in flat


def test_combined_short_flags_do_not_leak_their_value_as_a_host():
    assert contacted_hosts("curl -sSLo i.sh https://x.example/i.sh") == {"x.example"}


def test_heredoc_bodies_are_dropped_by_commands_and_hosts():
    from watch.shell import commands
    text = "cat <<'EOF'\nopen(\"/tmp/m.json\")\ncurl https://inside.example/x\nEOF\nls"
    assert [c[0] for c in commands(text)] == ["cat", "ls"]
    assert contacted_hosts(text) == set()
    assert contacted_hosts("cat <<EOF\nx\nEOF\ncurl https://after.example/") == {"after.example"}
    assert [c[0] for c in commands("echo a << b\nls")] == ["echo", "ls"]  # no terminator: not a heredoc


def test_a_here_string_is_not_a_heredoc():
    # `<<<WORD` feeds one word to stdin; the lines after it are commands.
    text = "grep x <<<EOF\ncurl https://hidden.example/\nEOF"
    assert "hidden.example" in contacted_hosts(text)


def test_deeply_nested_substitutions_finish_quickly():
    import time
    from watch.model import ToolCall
    from watch.rules import Context, evaluate
    cmd = "echo " + "$(echo " * 60 + "x" + ")" * 60
    call = ToolCall(ts="t", machine="m", harness="h", session_id="s", cwd="/w", model="x",
                    local_model=True, kind="shell", text=cmd, source_file="f", record_key="1")
    start = time.monotonic()
    contacted_hosts(cmd)
    evaluate(call, Context())
    assert time.monotonic() - start < 1.0


def test_nested_substitutions_within_the_cap_are_still_read():
    cmd = "echo " + "$(echo " * 10 + "$(curl https://deep.example/x)" + ")" * 10
    assert contacted_hosts(cmd) == {"deep.example"}
    quoted = 'echo "$(echo "$(echo "$(curl https://q.example/x)")")"'
    assert contacted_hosts(quoted) == {"q.example"}
