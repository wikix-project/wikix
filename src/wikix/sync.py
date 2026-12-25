"""End-to-end snapshot ingestion and reconciliation."""

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from itertools import chain
from typing import Literal, Protocol

import portalocker
from pydantic import BaseModel

from wikix.api import BOOKMARK_PAGE_SIZE, ApiPage, IncompleteResponseError
from wikix.config import CollectionPaths, load_config
from wikix.reconcile import ReconcileResult, reconcile_collection
from wikix.records import BookmarkRecordV1, FolderRecord, normalize_pages, read_jsonl
from wikix.staging import SnapshotStager
from wikix.state import load_state

# X lists at most this many folders, and this many posts per folder, without pagination.
FOLDER_RESPONSE_LIMIT = 20

FolderMemberships = dict[str, list[dict[str, str]]]


class ApiTransport(Protocol):
    def fetch_bookmark_page(
        self,
        account_id: str,
        access_token: str,
        *,
        pagination_token: str | None = None,
        rich: bool = False,
        max_results: int = BOOKMARK_PAGE_SIZE,
    ) -> ApiPage: ...

    def fetch_folder_page(
        self,
        account_id: str,
        access_token: str,
        *,
        pagination_token: str | None = None,
    ) -> ApiPage: ...

    def fetch_folder_bookmark_page(
        self,
        account_id: str,
        folder_id: str,
        access_token: str,
        *,
        pagination_token: str | None = None,
    ) -> ApiPage: ...


class SyncResult(BaseModel):
    record_count: int
    profile: str
    folders: bool
    scanned_count: int = 0
    unavailable_count: int = 0
    unscanned_folder_posts: int = 0
    reconcile: ReconcileResult


class SyncEngine:
    def __init__(self, api: ApiTransport, *, now: Callable[[], datetime]) -> None:
        self._api = api
        self._now = now

    def run(
        self,
        paths: CollectionPaths,
        *,
        access_token: str,
        rich: bool = False,
        folders: bool = False,
        limit: int | None = None,
        prune: bool = False,
        confirm_prune: Callable[[int], bool] = lambda count: True,
    ) -> SyncResult:
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        if limit is not None and prune:
            raise ValueError("a limited scan cannot be pruned")
        config = load_config(paths.root)
        if config.account_id is None:
            raise ValueError("authenticate this collection with `wikix auth login` before syncing")
        profile: Literal["lean", "rich"] = "rich" if rich else "lean"
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "schema": 1,
                    "account_id": config.account_id,
                    "profile": profile,
                    "folders": folders,
                    "limit": limit,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()[:24]
        lock_path = paths.metadata / "sync.lock"
        with portalocker.Lock(
            lock_path,
            mode="a",
            timeout=0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        ):
            # Read local files first so a damaged one stops the sync before any paid request.
            known_ids = set(load_state(paths).hashes)
            saved_ids: set[str] = set()
            saved_folders: FolderMemberships = {}
            for record in read_jsonl(paths.jsonl):
                saved_ids.add(record.post_id)
                if record.folders:
                    saved_folders[record.post_id] = [
                        {"id": folder.id, "name": folder.name} for folder in record.folders
                    ]
            SnapshotStager.purge_incompatible(paths.metadata, fingerprint)
            bookmark_stager = SnapshotStager(paths.metadata, fingerprint)
            self._fetch_bookmarks(
                bookmark_stager,
                account_id=config.account_id,
                access_token=access_token,
                rich=rich,
                limit=limit,
            )
            scanned_ids: set[str] = set()
            unavailable = 0
            for page in bookmark_stager.iter_pages():
                scanned_ids.update(str(item["id"]) for item in page.get("data", []))
                unavailable += int(page.get("unavailable", 0))
            missing_count = len(saved_ids - scanned_ids)
            prune_count = len((saved_ids | known_ids) - scanned_ids)
            if prune and prune_count:
                if not scanned_ids:
                    raise ValueError("X returned no bookmarks, so nothing was pruned")
                prune = confirm_prune(prune_count)
            folder_stager: SnapshotStager | None = None
            memberships = saved_folders
            unscanned_folder_posts = 0
            if folders:
                folder_stager = SnapshotStager(
                    paths.metadata,
                    fingerprint,
                    namespace="folders",
                )
                current = self._fetch_folders(
                    folder_stager,
                    account_id=config.account_id,
                    access_token=access_token,
                )
                unscanned_folder_posts = len(set(current) - scanned_ids - saved_ids)
                memberships = self._merge_folders(folder_stager, saved_folders, current)

            synced_at = self._now()
            records = normalize_pages(
                bookmark_stager.iter_pages(),
                account_id=config.account_id,
                profile=profile,
                synced_at=synced_at,
                folder_memberships=memberships,
            )
            # Folders can list saved bookmarks that are no longer in the scan.
            relabelled = (
                record.model_copy(update={"folders": labels})
                for record in (read_jsonl(paths.jsonl) if folders and not prune else ())
                if record.post_id not in scanned_ids
                and (labels := _folder_records(memberships.get(record.post_id, [])))
                != record.folders
            )
            reconcile = reconcile_collection(
                paths,
                chain(_unique_records(records), relabelled),
                synced_at=synced_at,
                prune=prune,
                full_scan_count=len(scanned_ids) if limit is None else None,
            )
            if not prune:
                reconcile.retained = missing_count
            bookmark_stager.clear()
            if folder_stager is not None:
                folder_stager.clear()
            state = load_state(paths)
            return SyncResult(
                record_count=state.record_count,
                profile=profile,
                folders=folders,
                scanned_count=len(scanned_ids),
                unavailable_count=unavailable,
                unscanned_folder_posts=0 if limit is not None else unscanned_folder_posts,
                reconcile=reconcile,
            )

    def _fetch_bookmarks(
        self,
        stager: SnapshotStager,
        *,
        account_id: str,
        access_token: str,
        rich: bool,
        limit: int | None = None,
    ) -> None:
        stager.prepare()
        if stager.complete:
            return
        if stager.page_count > 0 and stager.next_token is None:
            stager.mark_complete()
            return
        staged_tokens = [
            str(page["next_token"])
            for page in stager.iter_pages()
            if page.get("next_token") is not None
        ]
        requested_tokens = set(staged_tokens[:-1])
        pagination_token = stager.next_token
        fetched = sum(len(page.get("data", [])) for page in stager.iter_pages())
        while True:
            if pagination_token is not None:
                if pagination_token in requested_tokens:
                    raise IncompleteResponseError("X returned a pagination token cycle")
                requested_tokens.add(pagination_token)
            page = self._api.fetch_bookmark_page(
                account_id,
                access_token,
                pagination_token=pagination_token,
                rich=rich,
                max_results=(
                    BOOKMARK_PAGE_SIZE
                    if limit is None
                    else max(1, min(BOOKMARK_PAGE_SIZE, limit - fetched))
                ),
            )
            if page.next_token is not None and page.next_token in requested_tokens:
                raise IncompleteResponseError("X returned a pagination token cycle")
            fetched += len(page.data)
            if limit is not None and fetched >= limit:
                page = page.model_copy(update={"next_token": None})
            stager.append_page(page.model_dump(exclude_none=True), next_token=page.next_token)
            if page.next_token is None:
                stager.mark_complete()
                return
            pagination_token = page.next_token

    def _fetch_folders(
        self,
        stager: SnapshotStager,
        *,
        account_id: str,
        access_token: str,
    ) -> FolderMemberships:
        stager.prepare()
        if not stager.complete:
            checkpoint = stager.checkpoint
            phase = str(checkpoint.get("phase", "folders"))
            if phase == "folders":
                self._fetch_folder_metadata(stager, account_id, access_token)
                checkpoint = {"phase": "memberships", "folder_index": 0}
                stager.set_checkpoint(checkpoint)

            folders = self._folder_metadata(stager)
            folder_index = int(stager.checkpoint.get("folder_index", 0))
            while folder_index < len(folders):
                folder = folders[folder_index]
                prior_pages = [
                    page
                    for page in stager.iter_pages()
                    if page.get("kind") == "membership"
                    and page.get("folder", {}).get("id") == folder["id"]
                ]
                if prior_pages and prior_pages[-1]["page"].get("next_token") is None:
                    folder_index += 1
                    stager.set_checkpoint({"phase": "memberships", "folder_index": folder_index})
                    continue
                prior_tokens = [
                    str(wrapper["page"]["next_token"])
                    for wrapper in prior_pages
                    if wrapper["page"].get("next_token") is not None
                ]
                requested_tokens = set(prior_tokens[:-1])
                token = stager.next_token if prior_pages else None
                if token is not None:
                    if token in requested_tokens:
                        raise IncompleteResponseError("X returned a folder pagination token cycle")
                    requested_tokens.add(token)
                page = self._api.fetch_folder_bookmark_page(
                    account_id,
                    folder["id"],
                    access_token,
                    pagination_token=token,
                )
                if page.next_token is not None and page.next_token in requested_tokens:
                    raise IncompleteResponseError("X returned a folder pagination token cycle")
                stager.append_page(
                    {
                        "kind": "membership",
                        "folder": folder,
                        "page": page.model_dump(exclude_none=True),
                    },
                    next_token=page.next_token,
                )
                if page.next_token is None:
                    folder_index += 1
                    stager.set_checkpoint({"phase": "memberships", "folder_index": folder_index})
            stager.mark_complete()
        return self._folder_memberships(stager)

    def _fetch_folder_metadata(
        self,
        stager: SnapshotStager,
        account_id: str,
        access_token: str,
    ) -> None:
        prior_pages = [page for page in stager.iter_pages() if page.get("kind") == "folders"]
        if prior_pages and prior_pages[-1]["page"].get("next_token") is None:
            return
        prior_tokens = [
            str(wrapper["page"]["next_token"])
            for wrapper in prior_pages
            if wrapper["page"].get("next_token") is not None
        ]
        requested_tokens = set(prior_tokens[:-1])
        token = stager.next_token if prior_pages else None
        while True:
            if token is not None:
                if token in requested_tokens:
                    raise IncompleteResponseError("X returned a folder pagination token cycle")
                requested_tokens.add(token)
            page = self._api.fetch_folder_page(
                account_id,
                access_token,
                pagination_token=token,
            )
            if page.next_token is not None and page.next_token in requested_tokens:
                raise IncompleteResponseError("X returned a folder pagination token cycle")
            stager.append_page(
                {"kind": "folders", "page": page.model_dump(exclude_none=True)},
                next_token=page.next_token,
            )
            if page.next_token is None:
                return
            token = page.next_token

    @staticmethod
    def _folder_metadata(stager: SnapshotStager) -> list[dict[str, str]]:
        folders: dict[str, dict[str, str]] = {}
        for wrapper in stager.iter_pages():
            if wrapper.get("kind") != "folders":
                continue
            for folder in wrapper["page"].get("data", []):
                folders[str(folder["id"])] = {
                    "id": str(folder["id"]),
                    "name": str(folder["name"]),
                }
        return sorted(folders.values(), key=lambda folder: (folder["name"], folder["id"]))

    @classmethod
    def _merge_folders(
        cls,
        stager: SnapshotStager,
        saved: FolderMemberships,
        current: FolderMemberships,
    ) -> FolderMemberships:
        """Keep saved memberships that a truncated X response cannot disprove."""
        listed = {folder["id"]: folder["name"] for folder in cls._folder_metadata(stager)}
        sizes: dict[str, int] = {}
        for wrapper in stager.iter_pages():
            if wrapper.get("kind") == "membership":
                folder_id = str(wrapper["folder"]["id"])
                sizes[folder_id] = sizes.get(folder_id, 0) + len(wrapper["page"].get("data", []))

        def may_still_apply(folder_id: str) -> bool:
            size = sizes.get(folder_id, 0) if folder_id in listed else len(listed)
            return size >= FOLDER_RESPONSE_LIMIT

        merged = {post_id: list(folders) for post_id, folders in current.items()}
        for post_id, folders in saved.items():
            confirmed = {folder["id"] for folder in current.get(post_id, [])}
            merged.setdefault(post_id, []).extend(
                {"id": folder["id"], "name": listed.get(folder["id"], folder["name"])}
                for folder in folders
                if folder["id"] not in confirmed and may_still_apply(folder["id"])
            )
        return merged

    @staticmethod
    def _folder_memberships(
        stager: SnapshotStager,
    ) -> dict[str, list[dict[str, str]]]:
        memberships: dict[str, dict[str, dict[str, str]]] = {}
        for wrapper in stager.iter_pages():
            if wrapper.get("kind") != "membership":
                continue
            folder = wrapper["folder"]
            for post in wrapper["page"].get("data", []):
                post_id = str(post["id"])
                memberships.setdefault(post_id, {})[str(folder["id"])] = {
                    "id": str(folder["id"]),
                    "name": str(folder["name"]),
                }
        return {
            post_id: sorted(
                folder_map.values(),
                key=lambda folder: (folder["name"], folder["id"]),
            )
            for post_id, folder_map in memberships.items()
        }


def _folder_records(folders: list[dict[str, str]]) -> list[FolderRecord]:
    return [
        FolderRecord.model_validate(folder)
        for folder in sorted(folders, key=lambda item: (item["name"], item["id"]))
    ]


def _unique_records(records: Iterable[BookmarkRecordV1]) -> Iterator[BookmarkRecordV1]:
    """X can repeat a post across pages when bookmarks change during a scan."""
    seen: set[str] = set()
    for record in records:
        if record.post_id not in seen:
            seen.add(record.post_id)
            yield record
