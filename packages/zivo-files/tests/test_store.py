"""The file store: paths, ids, overwrite semantics, listing, search, move, delete, usage."""

from __future__ import annotations

import io

import pytest
from zivo_files.store import Store


def test_save_read_roundtrip(store: Store) -> None:
    meta = store.save("/notes/plan.md", b"# plan", tags=["work"])
    assert meta.id.startswith("f_") and meta.path == "/notes/plan.md" and meta.name == "plan.md"
    assert meta.size == 6 and meta.mime == "text/markdown" and meta.tags == ["work"]
    with store.open(meta.id) as fh:
        assert fh.read() == b"# plan"
    assert store.get("/notes/plan.md").id == meta.id
    assert store.get(meta.id).path == "/notes/plan.md"


def test_save_from_file_object(store: Store) -> None:
    meta = store.save("/a.bin", io.BytesIO(b"\x00\x01"))
    assert meta.size == 2 and meta.mime == "application/octet-stream"


def test_overwrite_keeps_id(store: Store) -> None:
    first = store.save("/a.txt", b"one")
    second = store.save("/a.txt", b"two!")
    assert second.id == first.id and second.size == 4
    with store.open(first.id) as fh:
        assert fh.read() == b"two!"


def test_overwrite_false_refuses(store: Store) -> None:
    store.save("/a.txt", b"one")
    with pytest.raises(FileExistsError):
        store.save("/a.txt", b"two", overwrite=False)


@pytest.mark.parametrize("bad", ["../etc/passwd", "/a/../../b", "", "/", "/a//b", "/a/\x00b"])
def test_path_traversal_rejected(store: Store, bad: str) -> None:
    with pytest.raises(ValueError):
        store.save(bad, b"x")


def test_paths_are_normalised(store: Store) -> None:
    assert store.save("notes/x.txt", b"x").path == "/notes/x.txt"


def test_missing_raises_lookup_error(store: Store) -> None:
    with pytest.raises(LookupError):
        store.get("f_doesnotexist")
    with pytest.raises(LookupError):
        store.get("/nope.txt")


def test_list_folder_shows_subfolders_and_files(store: Store) -> None:
    store.save("/a/one.txt", b"1")
    store.save("/a/b/two.txt", b"2")
    store.save("/top.txt", b"t")
    folders, files = store.list("/a")
    assert folders == ["/a/b"] and [f.path for f in files] == ["/a/one.txt"]
    folders, files = store.list("/", recursive=True)
    assert sorted(f.path for f in files) == ["/a/b/two.txt", "/a/one.txt", "/top.txt"]


def test_search_by_name_and_tag_and_type(store: Store) -> None:
    store.save("/audio/hello.wav", b"RIFF", tags=["tts"])
    store.save("/docs/hello.txt", b"hi")
    assert {f.path for f in store.search("hello")} == {"/audio/hello.wav", "/docs/hello.txt"}
    assert [f.path for f in store.search("tts")] == ["/audio/hello.wav"]
    assert [f.path for f in store.search("hello", type="audio")] == ["/audio/hello.wav"]


def test_move_and_delete(store: Store) -> None:
    meta = store.save("/a.txt", b"x")
    moved = store.move(meta.id, "/b/a.txt")
    assert moved.id == meta.id and moved.path == "/b/a.txt"
    with pytest.raises(LookupError):
        store.get("/a.txt")
    store.delete(moved.id)
    with pytest.raises(LookupError):
        store.get(meta.id)
    assert not store.blob_path(meta.id).exists()


def test_move_onto_existing_refused(store: Store) -> None:
    a = store.save("/a.txt", b"a")
    store.save("/b.txt", b"b")
    with pytest.raises(FileExistsError):
        store.move(a.id, "/b.txt")


def test_usage(store: Store) -> None:
    store.save("/a/x.bin", b"x" * 100)
    store.save("/b/y.bin", b"y" * 10)
    usage = store.usage()
    assert usage["files"] == 2 and usage["bytes"] == 110
    assert usage["largest"][0].path == "/a/x.bin"
    assert usage["folders"]["/a"] == 100


def test_survives_reopen(tmp_path) -> None:  # type: ignore[no-untyped-def]
    meta = Store(tmp_path / "s").save("/keep.txt", b"k")
    assert Store(tmp_path / "s").get("/keep.txt").id == meta.id
