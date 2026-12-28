"""Every file of a bundle has one path on the pages, and that path opens this file."""

from omega_hub.services.bundles import file_bytes, file_list


def _opened(entry, source):
    files = {"entry": entry, "source": source}
    paths = [row["path"] for row in file_list(files)]
    assert len(paths) == len(set(paths))
    return {path: file_bytes(files, path) for path in paths}


def test_a_source_folder_in_the_entry_keeps_its_name():
    assert _opened({"source/a.md": b"mine", "b.md": b"b"}, {}) == {
        "b.md": b"b",
        "source/a.md": b"mine",
    }
    assert _opened({"source/a.md": b"mine"}, {"c.md": b"c"}) == {
        "source/a.md": b"mine",
        "source/c.md": b"c",
    }


def test_two_files_with_one_path_open_separately():
    entry = {"source/a.md": b"mine", "entry/source/a.md": b"third"}
    assert _opened(entry, {"a.md": b"theirs"}) == {
        "entry/source/a.md": b"third",
        "entry/entry/source/a.md": b"mine",
        "source/a.md": b"theirs",
    }


def test_a_path_that_nobody_has_opens_nothing():
    assert file_bytes({"entry": {"a.md": b"a"}, "source": {}}, "entry/a.md") is None
