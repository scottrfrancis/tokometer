from watch.net import registered_domain, is_lan_host, domain_matches, load_domain_list


def test_registered_domain_collapses_subdomains():
    assert registered_domain("oss-cn-beijing.aliyuncs.com") == "aliyuncs.com"
    assert registered_domain("api.github.com") == "github.com"
    assert registered_domain("news.bbc.co.uk") == "bbc.co.uk"
    assert registered_domain("59.110.190.88") == "59.110.190.88"


def test_lan_hosts():
    for h in ("localhost", "127.0.0.1", "::1", "studio.local", "dev", "192.168.4.7", "10.0.0.2", "100.101.102.103"):
        assert is_lan_host(h), h
    for h in ("github.com", "8.8.8.8", "stats.vllm.ai"):
        assert not is_lan_host(h), h


def test_domain_matches_suffix_only():
    assert domain_matches("oss-cn-beijing.aliyuncs.com", {"aliyuncs.com"})
    assert not domain_matches("notaliyuncs.com", {"aliyuncs.com"})


def test_load_domain_list_skips_comments(tmp_path):
    p = tmp_path / "d.txt"
    p.write_text("# watch\naliyuncs.com\n\n Example.ORG \n")
    assert load_domain_list(p) == {"aliyuncs.com", "example.org"}
    assert load_domain_list(tmp_path / "missing.txt") == set()


def test_malformed_hosts_never_raise_and_are_not_lan():
    for h in ("a]b", "a:b:c", "[bad", "a/b", "a b", "user@host", "", "2001:db8::1"):
        assert is_lan_host(h) is False, h


def test_port_suffix_is_stripped():
    assert is_lan_host("studio.local:8080")
    assert is_lan_host("dev:8080")
    assert not is_lan_host("github.com:8080")


def test_loopback_v6_bare_and_bracketed():
    assert is_lan_host("::1")
    assert is_lan_host("[::1]")
    assert is_lan_host("[::1]:8080")


def test_tailnet_names_are_not_lan_but_tailnet_addresses_are():
    assert not is_lan_host("box.tail1234.ts.net")
    assert not is_lan_host("box.tail1234.ts.net:443")
    assert is_lan_host("100.101.102.103")
    assert is_lan_host("100.64.0.1")
