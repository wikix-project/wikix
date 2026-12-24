"""Offline setup checks for people and for AI agents acting on their behalf."""

import os
import re
import socket
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from wikix import __version__
from wikix.auth import (
    REQUIRED_SCOPES,
    CredentialCorruptError,
    CredentialUnavailableError,
    OAuthTokens,
)
from wikix.config import CollectionConfig, CollectionPaths, load_config
from wikix.records import read_jsonl
from wikix.state import load_state

CONSOLE_URL = "https://console.x.com"
AGENT_GUIDE_URL = "https://github.com/wikix-project/wikix/blob/HEAD/AGENTS.md"
DEFAULT_CALLBACK_PORT = 8765


class TokenLoader(Protocol):
    def load(self, collection_id: str) -> OAuthTokens | None: ...


class Check(BaseModel):
    """Something Wikix verified on this computer."""

    id: str
    status: Literal["pass", "todo", "fail"]
    message: str
    fix: str | None = None


class Confirmation(BaseModel):
    """Something only the user can confirm, because Wikix cannot see it."""

    id: str
    question: str
    expected: str | None = None


class DoctorReport(BaseModel):
    schema_version: int = 1
    wikix_version: str = __version__
    agent_guide: str = AGENT_GUIDE_URL
    ready_to_login: bool = False
    ready_to_sync: bool = False
    checks: list[Check] = Field(default_factory=list)
    confirm_with_user: list[Confirmation] = Field(default_factory=list)
    next_step: str = ""


def client_id_problem(value: str) -> str | None:
    """Explain why a value cannot be an OAuth 2.0 Client ID, or return None."""
    if not value or value == "YOUR_CLIENT_ID":
        return "Enter the OAuth 2.0 Client ID from your X app."
    if re.search(r"\s", value):
        return "A Client ID has no spaces. Copy only the Client ID value."
    if re.match(r"\d+-", value):
        return "That looks like an Access Token. Copy the OAuth 2.0 Client ID instead."
    if value.startswith("A" * 16):
        return "That looks like a Bearer Token. Copy the OAuth 2.0 Client ID instead."
    return None


def console_confirmations(callback_port: int) -> list[Confirmation]:
    return [
        Confirmation(
            id="app_owner",
            question="Is the X app owned by the same X account whose bookmarks you want?",
            expected="Yes. Otherwise X charges more than the owned-read price.",
        ),
        Confirmation(
            id="environment",
            question="If the app shows an API access setting, is it set to this?",
            expected="Pay Per Use, Production",
        ),
        Confirmation(
            id="app_type",
            question="Under Apps > your app > Keys & Tokens > User authentication settings, is "
            "this app type saved?",
            expected="Native App (a public client)",
        ),
        Confirmation(
            id="callback_url",
            question="Is this exact callback URL saved in the app?",
            expected=f"http://127.0.0.1:{callback_port}/callback",
        ),
        Confirmation(
            id="permissions",
            question="Do the app permissions there allow reading?",
            expected="Read. X asks the user to approve the exact scopes at login: "
            + " ".join(REQUIRED_SCOPES),
        ),
        Confirmation(
            id="spending_limit",
            question="Does Billing > Credits show API credits and a spending limit you chose?",
            expected="Yes, with auto-recharge off unless you want it",
        ),
    ]


def diagnose(
    paths: CollectionPaths | None,
    *,
    store: TokenLoader,
    browser_available: bool,
    default_port: int = DEFAULT_CALLBACK_PORT,
) -> DoctorReport:
    """Check everything that can be checked without the network or any cost."""
    report = DoctorReport()
    config: CollectionConfig | None = None
    collection_check = Check(
        id="collection",
        status="todo",
        message="No Wikix collection was found.",
        fix="Run `wikix init FOLDER --client-id CLIENT_ID`, or `wikix setup`.",
    )
    if paths is not None:
        config, collection_check = _check_collection(paths)

    tokens: OAuthTokens | None = None
    try:
        try:
            tokens = store.load(config.collection_id if config else "wikix-doctor")
        except CredentialCorruptError:
            tokens = None  # Signing in again replaces the damaged login.
        report.checks.append(
            Check(
                id="credential_store",
                status="pass",
                message="Secure credential storage works.",
            )
        )
        store_works = True
    except (CredentialUnavailableError, ValueError) as error:
        report.checks.append(
            Check(
                id="credential_store",
                status="fail",
                message=str(error),
                fix="Unlock or install the operating system's credential store, then try again.",
            )
        )
        store_works = False

    signed_in = tokens is not None and config is not None and config.account_id is not None
    port = config.callback_port if config else default_port
    if not signed_in:
        report.checks.extend([_check_browser(browser_available), _check_port(port)])
    report.checks.append(collection_check)
    if config is not None and paths is not None:
        report.checks.append(_check_export(paths))
        if store_works:
            report.checks.append(
                Check(id="login", status="pass", message="Signed in to X.")
                if signed_in
                else Check(
                    id="login",
                    status="todo",
                    message="Not signed in to X.",
                    fix="Run `wikix auth login`. The user must approve access in their browser.",
                )
            )

    blocked = any(check.status == "fail" for check in report.checks)
    report.ready_to_login = config is not None and not blocked
    report.ready_to_sync = report.ready_to_login and signed_in
    report.confirm_with_user = _confirmations(port, config=config, signed_in=signed_in)
    report.next_step = _next_step(report, paths)
    return report


def _check_collection(paths: CollectionPaths) -> tuple[CollectionConfig | None, Check]:
    if not paths.config.exists():
        return None, Check(
            id="collection",
            status="todo",
            message=f"No Wikix collection exists at {paths.root}.",
            fix=f'Run `wikix init "{paths.root}" --client-id CLIENT_ID`, or `wikix setup`.',
        )
    try:
        config = load_config(paths.root)
        load_state(paths)
    except (OSError, ValueError) as error:
        return None, Check(
            id="collection",
            status="fail",
            message=f"The settings in {paths.metadata} cannot be read ({type(error).__name__}).",
            fix="Restore that folder from a backup. Do not delete the bookmarks folder.",
        )
    problem = client_id_problem(config.client_id)
    if problem:
        return config, Check(
            id="collection",
            status="fail",
            message=problem,
            fix=f"Correct `client_id` in {paths.config}.",
        )
    if not os.access(paths.root, os.W_OK):
        return config, Check(
            id="collection",
            status="fail",
            message=f"{paths.root} is not writable.",
            fix="Allow writing to the folder, or choose another one.",
        )
    return config, Check(id="collection", status="pass", message=f"Using {paths.root}.")


def _check_browser(available: bool) -> Check:
    if available:
        return Check(id="browser", status="pass", message="A web browser is available.")
    return Check(
        id="browser",
        status="fail",
        message="No web browser is available on this computer.",
        fix="Run Wikix on the computer where the user can open X. Remote shells cannot sign in.",
    )


def _check_port(port: int) -> Check:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name == "posix":
            # Match http.server, which can reuse a port that was closed moments ago.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return Check(
                id="callback_port",
                status="fail",
                message=f"Port {port} is in use, so X cannot return to Wikix after login.",
                fix="Close the other program, or choose another port with `--callback-port` and "
                "save the matching callback URL in the X app.",
            )
    return Check(id="callback_port", status="pass", message=f"Port {port} is free.")


def _check_export(paths: CollectionPaths) -> Check:
    try:
        count = sum(1 for _ in read_jsonl(paths.jsonl))
    except (OSError, ValueError) as error:
        return Check(
            id="export",
            status="fail",
            message=str(error),
            fix=f"Restore {paths.jsonl} from a backup, or move it aside.",
        )
    return Check(id="export", status="pass", message=f"{count} saved bookmarks are readable.")


def _confirmations(
    port: int, *, config: CollectionConfig | None, signed_in: bool
) -> list[Confirmation]:
    items = console_confirmations(port)
    if signed_in:
        # A completed login already proved the remaining console settings.
        items = [item for item in items if item.id in {"app_owner", "spending_limit"}]
    if config is None:
        items += [
            Confirmation(
                id="client_id",
                question="What is the app's OAuth 2.0 Client ID?",
                expected="The Client ID only. Never the Client Secret, API Key, or any token.",
            ),
            Confirmation(
                id="folder",
                question="Which folder should hold the exported bookmarks?",
                expected="A new or empty folder",
            ),
        ]
    items.append(
        Confirmation(
            id="cost_approval",
            question="Do you approve a test sync of your 20 newest bookmarks?",
            expected="About $0.02. A full scan is about $0.80 at most and needs its own yes.",
        )
    )
    return items


def _next_step(report: DoctorReport, paths: CollectionPaths | None) -> str:
    if any(check.status == "fail" for check in report.checks):
        return "Fix every failed check, then run `wikix doctor` again."
    if not report.ready_to_login or paths is None:
        return "wikix init FOLDER --client-id CLIENT_ID"
    command = f'wikix --collection "{paths.root}"'
    return f"{command} sync --limit 20" if report.ready_to_sync else f"{command} auth login"
