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


# Each case: a command holding a fake secret, the secret, and text that must survive.
SECRET_FORMS = [
    ("curl -H 'X-Api-Key: fakeKey123' https://api.example.com/v1", "fakeKey123",
     ["X-Api-Key:", "api.example.com"]),
    ('curl --header "Cookie: sid=fakeSid456" https://api.example.com/', "fakeSid456",
     ["api.example.com"]),
    ("curl --header=X-Token:fakeTok789 https://api.example.com/", "fakeTok789",
     ["api.example.com"]),
    ("wget --header 'PRIVATE-TOKEN: fakePriv1' https://git.example.com/x", "fakePriv1",
     ["git.example.com"]),
    ('curl -d \'{"Authorization": "Basic ZmFrZTpwdw"}\' https://api.example.com/', "ZmFrZTpwdw",
     ["api.example.com"]),
    ("curl https://alice:fakePw42@api.example.com/x", "fakePw42",
     ["https://", "api.example.com/x"]),
    ("psql postgres://dbuser:fakeDbPw@db.example.com:5432/app", "fakeDbPw",
     ["postgres://", "db.example.com:5432/app"]),
    ("git clone https://x-access-token:fakeGitTok@git.example.com/a/b.git", "fakeGitTok",
     ["https://", "git.example.com/a/b.git"]),
    ("curl -u alice:fakeUserPw https://api.example.com/", "fakeUserPw", ["api.example.com"]),
    ("curl --user=alice:fakeUserPw2 https://api.example.com/", "fakeUserPw2",
     ["api.example.com"]),
    ("curl --user 'alice:fake User Pw' https://api.example.com/", "fake User Pw",
     ["api.example.com"]),
    ("curl -b 'session=fakeCookie9' https://api.example.com/", "fakeCookie9",
     ["api.example.com"]),
    ("curl --cookie session=fakeCookie10 https://api.example.com/", "fakeCookie10",
     ["api.example.com"]),
    ("git clone https://oauth2:glpat-FakeTokenValue1234@gitlab.example.com/a.git",
     "glpat-FakeTokenValue1234", ["gitlab.example.com/a.git"]),
    ("echo glpat-abcDEF1234567890xyz", "glpat-abcDEF1234567890xyz", ["echo"]),
    ("mysql -h db.example.com -u root -pfakeMyPw db", "fakeMyPw", ["db.example.com"]),
    ("mysqldump -pfakeDumpPw --all-databases", "fakeDumpPw", ["mysqldump"]),
    ("tool --password fakeSpacedPw --host db.example.com", "fakeSpacedPw", ["db.example.com"]),
    ("tool --password 'fake spaced pw' --host db.example.com", "fake spaced pw",
     ["db.example.com"]),
]


@pytest.mark.parametrize("cmd,secret,keep", SECRET_FORMS)
def test_secret_forms_are_masked_and_hosts_survive(cmd, secret, keep):
    out = redact(cmd)
    assert secret not in out, out
    assert "****" in out
    for text in keep:
        assert text in out, out


def test_a_header_value_is_masked_up_to_its_quote_only():
    out = redact("curl -H 'X-Key: fakeA' -H 'X-Other: fakeB' https://api.example.com/")
    assert "fakeA" not in out and "fakeB" not in out
    assert out.endswith("https://api.example.com/")


def test_quoted_assignment_values_are_masked():
    out = redact('export GITHUB_TOKEN="fakeQuoted1" API_KEY=\'fakeQuoted2\'')
    assert "fakeQuoted1" not in out and "fakeQuoted2" not in out
    assert "GITHUB_TOKEN=" in out and "API_KEY=" in out


def test_option_values_stop_at_the_next_flag_and_operators():
    assert redact("sort -u -r names.txt") == "sort -u -r names.txt"
    assert redact("curl -u alice:fakePw https://a.example.com && ls") == \
        "curl -u **** https://a.example.com && ls"
