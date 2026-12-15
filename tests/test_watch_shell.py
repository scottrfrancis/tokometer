from watch.shell import NETWORK_TOOLS, contacted_hosts, segments


def test_hosts_from_network_tools_only():
    assert contacted_hosts("curl -s https://api.example.dev/v1/x | jq .") == {"api.example.dev"}
    assert contacted_hosts("git commit -m 'see https://example.org/doc'") == set()
    assert contacted_hosts("cat <<'EOF'\nhttps://example.org\nEOF") == set()
    assert contacted_hosts("ssh dev.local uptime && scp a.txt user@example.net:/tmp/") == {"dev.local", "example.net"}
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
