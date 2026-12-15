from __future__ import annotations

from watch.readers._jsonl import changed_files, iter_records


def test_iter_records_skips_blank_bad_nondict_keeps_unterminated_last(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text('{"a":1}\n\nnot json\n[1]\n{"b":2}\n{"c":3}')
    assert list(iter_records(str(p))) == [{"a": 1}, {"b": 2}, {"c": 3}]


def test_iter_records_skips_truncated_tail(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text('{"a":1}\n{"b":')
    assert list(iter_records(str(p))) == [{"a": 1}]


def test_changed_files_skips_unchanged_and_ignores_missing(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text("{}\n")
    state = {}
    paths = [str(p), str(tmp_path / "gone.jsonl")]
    assert list(changed_files(paths, state)) == [str(p)]
    assert list(changed_files(paths, state)) == []
    p.write_text("{}\n{}\n")
    assert list(changed_files(paths, state)) == [str(p)]


def test_iter_records_never_reads_the_whole_file(tmp_path, monkeypatch):
    from watch.readers import _jsonl
    p = tmp_path / "big.jsonl"
    p.write_text("".join('{"n":%d}\n' % i for i in range(5000)) + '{"n":5000}')
    real_open = open

    class Spy:
        def __init__(self, fh):
            self.fh = fh

        def read(self, *a):
            raise AssertionError("whole-file read")

        def readlines(self, *a):
            raise AssertionError("whole-file read")

        def __iter__(self):
            return iter(self.fh)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

    monkeypatch.setattr(_jsonl, "open", lambda *a, **k: Spy(real_open(*a, **k)), raising=False)
    out = list(_jsonl.iter_records(str(p), (b'"n":4999', b'"n":5000')))
    assert out == [{"n": 4999}, {"n": 5000}]
