import pytest
from watch.redact import redact, snippet

FAKES = [
    "sk-ant-api03-" + "A" * 40, "ghp_" + "b" * 36, "gho_" + "c" * 36,
    "xoxb-1234-5678-" + "d" * 24, "AKIA" + "E" * 16, "f" * 40, "Zm9v" * 10,
]


@pytest.mark.parametrize("key", FAKES)
def test_known_key_shapes_are_masked(key):
    assert key not in redact(f"curl -d {key} https://x.example")


def test_header_and_assignment_values_are_masked():
    out = redact('curl -H "Authorization: Bearer abc.def" https://x.example?token=s3cr3t&password=hunter2')
    for secret in ("abc.def", "s3cr3t", "hunter2"):
        assert secret not in out
    assert "https://x.example" in out


def test_redact_before_cut_leaves_no_fragment():
    key = "ghp_" + "z" * 36
    out = snippet("x" * 290 + " " + key)
    assert len(out) <= 301 and "ghp_" not in out and "zzzz" not in out


def test_key_straddling_the_cut_is_fully_masked():
    key = "ghp_" + "z" * 36
    out = snippet("echo hi " * 38 + key + " tail", limit=300)
    assert "ghp_" not in out and "zzzz" not in out
    assert out.endswith("…")


def test_short_text_is_unchanged_and_not_marked_cut():
    assert snippet("ls -la") == "ls -la"


@pytest.mark.parametrize("url", ["https://disk-server.local/a", "http://ask-host.example.com/a"])
def test_sk_inside_a_word_is_not_a_key(url):
    assert redact(url) == url
