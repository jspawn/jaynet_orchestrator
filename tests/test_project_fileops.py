"""Project/scratch file ops backing the modal file manager: mkdir + move_path."""
from web import projects as PJ


def _root(tmp_path):
    r = tmp_path / "proj"
    (r / "a").mkdir(parents=True)
    (r / "a" / "f.txt").write_text("x")
    return r


def test_mkdir_nested_and_guards(tmp_path):
    r = _root(tmp_path)
    assert PJ.mkdir(r, "new folder/sub")["type"] == "dir"
    assert (r / "new folder" / "sub").is_dir()
    assert PJ.mkdir(r, "") is None            # empty
    assert PJ.mkdir(r, "../escape") is None   # traversal


def test_rename_file_preserves_spaces(tmp_path):
    r = _root(tmp_path)
    out = PJ.move_path(r, "a/f.txt", "a/renamed file.txt")
    assert out["to"] == "a/renamed file.txt"
    assert (r / "a" / "renamed file.txt").exists() and not (r / "a" / "f.txt").exists()


def test_rename_folder(tmp_path):
    r = _root(tmp_path)
    assert PJ.move_path(r, "a", "b")
    assert (r / "b").is_dir() and not (r / "a").exists()


def test_move_guards(tmp_path):
    r = _root(tmp_path)
    (r / "x.txt").write_text("1"); (r / "y.txt").write_text("2")
    assert PJ.move_path(r, "x.txt", "y.txt") is None      # dest exists (no overwrite)
    assert PJ.move_path(r, "x.txt", "../out.txt") is None  # escape root
    assert PJ.move_path(r, "a", "a/inner") is None         # into own subtree
    assert PJ.move_path(r, "nope", "z") is None            # missing source
    assert PJ.move_path(r, "x.txt", "") is None            # empty dest


def test_write_file_refuses_directories(tmp_path):
    """An empty rel resolves to the root itself; write_bytes on a dir used to
    raise (unhandled 500 at the endpoint). Now a clean refusal (None -> 4xx)."""
    r = _root(tmp_path)
    assert PJ.write_file(r, "", b"x") is None     # empty rel -> the root dir
    assert PJ.write_file(r, ".", b"x") is None    # same dir, spelled out
    assert PJ.write_file(r, "a", b"x") is None    # an existing subdirectory
    assert PJ.write_file(r, "new.txt", b"x") == {"path": "new.txt", "size": 1}
    assert (r / "new.txt").read_bytes() == b"x"


def test_delete_path_never_deletes_workspace_root(tmp_path):
    keep = tmp_path / "keep.txt"
    keep.write_text("x")
    for rel in ("", ".", "/"):
        assert PJ.delete_path(tmp_path, rel) is False
        assert keep.read_text() == "x"
