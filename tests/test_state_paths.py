import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_sync import NOW, FakeApi, post, prepared_collection

from wikix.api import ApiPage
from wikix.reconcile import _managed_hash, reconcile_collection
from wikix.staging import SnapshotStager
from wikix.state import CollectionState, load_state
from wikix.sync import SyncEngine


def export_one(tmp_path: Path):
    paths = prepared_collection(tmp_path)
    SyncEngine(FakeApi({None: ApiPage(data=[post("101", "one")])}), now=lambda: NOW).run(
        paths, access_token="access"
    )
    return paths


def test_saved_state_cannot_reach_files_outside_the_collection(tmp_path: Path) -> None:
    paths = export_one(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text((paths.bookmarks / "101.md").read_text(encoding="utf-8"), encoding="utf-8")
    state = json.loads(paths.state.read_text(encoding="utf-8"))
    state["hashes"]["../../outside"] = _managed_hash(outside.read_text(encoding="utf-8"))
    paths.state.write_text(json.dumps(state), encoding="utf-8")

    with pytest.raises(ValidationError):
        reconcile_collection(paths, [], synced_at=NOW, prune=True)

    assert outside.exists()


@pytest.mark.parametrize("post_id", ["../1", "/tmp/1", "a", "", "1/2", "..\\1", "１", "1\n"])
@pytest.mark.parametrize("field", ["hashes", "record_hashes"])
def test_state_rejects_ids_that_are_not_digits(field: str, post_id: str) -> None:
    with pytest.raises(ValidationError):
        CollectionState.model_validate({field: {post_id: "hash"}})


def test_state_accepts_real_post_ids() -> None:
    state = CollectionState.model_validate({"hashes": {"1234567890123456789": "hash"}})

    assert list(state.hashes) == ["1234567890123456789"]


def remove_from_jsonl(paths) -> None:
    paths.jsonl.write_text("", encoding="utf-8")


def test_prune_asks_about_notes_known_only_to_saved_state(tmp_path: Path) -> None:
    paths = export_one(tmp_path)
    remove_from_jsonl(paths)
    asked: list[int] = []

    result = SyncEngine(FakeApi({None: ApiPage(data=[post("102", "two")])}), now=lambda: NOW).run(
        paths,
        access_token="access",
        prune=True,
        confirm_prune=lambda count: bool(asked.append(count)),
    )

    assert asked == [1]
    assert result.reconcile.removed == 0
    assert (paths.bookmarks / "101.md").exists()
    assert "101" in load_state(paths).hashes


def test_empty_scan_cannot_prune_notes_known_only_to_saved_state(tmp_path: Path) -> None:
    paths = export_one(tmp_path)
    remove_from_jsonl(paths)

    with pytest.raises(ValueError, match="returned no bookmarks"):
        SyncEngine(FakeApi({None: ApiPage()}), now=lambda: NOW).run(
            paths, access_token="access", prune=True
        )

    assert (paths.bookmarks / "101.md").exists()


def link_or_skip(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not allow creating links")


@pytest.mark.parametrize("linked", ["staging", "staging/bookmarks", "staging/other", "current"])
def test_clearing_temporary_files_never_follows_links(tmp_path: Path, linked: str) -> None:
    paths = prepared_collection(tmp_path)
    outside = tmp_path / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "keep.txt").write_text("keep", encoding="utf-8")
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    name = f"staging/bookmarks/{'a' * 24}" if linked == "current" else linked
    link_or_skip(paths.metadata / name, outside)

    SnapshotStager.purge_incompatible(paths.metadata, "a" * 24)
    result = SyncEngine(FakeApi({None: ApiPage(data=[post("101", "one")])}), now=lambda: NOW).run(
        paths, access_token="access"
    )

    assert result.record_count == 1
    kept = sorted(str(p.relative_to(outside)) for p in outside.rglob("*") if p.is_file())
    assert kept == [str(Path("folder/keep.txt")), "keep.txt"]
