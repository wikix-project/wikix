"""Wikix command-line interface."""

import sys
import tomllib
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Never

import httpx
import portalocker
import typer
from pydantic import ValidationError

from wikix import __version__
from wikix.api import XApiError, default_api_client
from wikix.auth import (
    CredentialCorruptError,
    CredentialStore,
    CredentialUnavailableError,
    OAuthCallbackError,
    OAuthCallbackServer,
    OAuthClient,
    OAuthTokenError,
    OAuthTokens,
    build_authorization_request,
    default_credential_store,
)
from wikix.config import (
    AccountMismatchError,
    CollectionConfig,
    CollectionNotFoundError,
    CollectionPaths,
    bind_account,
    collection_paths,
    discover_collection,
    init_collection,
    load_config,
)
from wikix.doctor import (
    AGENT_GUIDE_URL,
    CONSOLE_URL,
    DEFAULT_CALLBACK_PORT,
    client_id_problem,
    console_confirmations,
    diagnose,
)
from wikix.state import CollectionState, load_state
from wikix.sync import SyncEngine

app = typer.Typer(no_args_is_help=True)
auth_app = typer.Typer(no_args_is_help=True)
app.add_typer(auth_app, name="auth")

PRICING_REVIEWED_AT = "2026-07-29"
POLICY_REVIEWED_AT = "2026-07-28"
X_BOOKMARK_WINDOW = 800


@dataclass
class CliSettings:
    collection: Path | None


def version_callback(value: bool) -> None:
    if value:
        typer.echo(f"Wikix {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=version_callback,
            is_eager=True,
            help="Show the installed Wikix version and exit.",
        ),
    ] = False,
    collection: Annotated[
        Path | None,
        typer.Option(
            "--collection",
            help="Wikix collection path. Defaults to discovery from the current directory.",
        ),
    ] = None,
) -> None:
    ctx.obj = CliSettings(collection=collection)


def cost_summary(
    record_count: int,
    *,
    has_previous_sync: bool,
    rich: bool,
    folders: bool,
    limit: int | None = None,
) -> str:
    if limit is not None:
        base = f"Estimated bookmark reads: at most {limit:,} × $0.001 = ${limit * 0.001:,.2f}."
    elif has_previous_sync:
        base = (
            f"Estimated bookmark reads from the previous count: "
            f"{record_count:,} × $0.001 = ${record_count * 0.001:,.2f}."
        )
    else:
        base = (
            "First-sync bookmark read cost is unknown because no prior record count exists; X "
            f"returns about {X_BOOKMARK_WINDOW} bookmarks at most, or "
            f"${X_BOOKMARK_WINDOW * 0.001:.2f}."
        )
    additions = []
    if rich:
        additions.append("rich expansion costs are additional and not predictable")
    if folders:
        additions.append("folder costs are additional and not predictable")
    extra = f" {'; '.join(additions)}." if additions else ""
    return (
        f"{base}{extra} Rates last reviewed {PRICING_REVIEWED_AT}; "
        "verify current rates and set a spending limit in the X Developer Console."
    )


def run_with_token_refresh[T](
    operation: Callable[[str], T],
    tokens: OAuthTokens,
    *,
    oauth: OAuthClient,
    config: CollectionConfig,
    store: CredentialStore,
) -> T:
    source = tokens.source
    refreshed_once = False

    def refresh() -> OAuthTokens:
        nonlocal refreshed_once
        if refreshed_once or not tokens.refresh_token:
            raise XApiError(
                "X authorization expired; run `wikix auth login` again",
                status_code=401,
            )
        refreshed_once = True
        refreshed = oauth.refresh(config, tokens.refresh_token)
        refreshed = refreshed.model_copy(
            update={
                "refresh_token": refreshed.refresh_token or tokens.refresh_token,
                "scope": refreshed.scope or tokens.scope,
                "source": source,
            }
        )
        if source != "environment":
            store.save(config.collection_id, refreshed)
        return refreshed

    if tokens.expires_at is not None and tokens.expires_at <= datetime.now(UTC) + timedelta(
        seconds=60
    ):
        tokens = refresh()
    try:
        return operation(tokens.access_token)
    except XApiError as error:
        if error.status_code != 401:
            raise
        tokens = refresh()
        return operation(tokens.access_token)


@app.command("init")
def init_command(
    path: Path,
    client_id: str = typer.Option(..., "--client-id"),
    callback_port: int = typer.Option(8765, "--callback-port"),
) -> None:
    try:
        paths = init_collection(path, client_id=client_id, callback_port=callback_port)
    except ValidationError:
        _fail("invalid collection configuration")
    except Exception as error:
        _fail(str(error))
    typer.echo(f"Initialized Wikix collection at {paths.root}")


@app.command()
def doctor(
    ctx: typer.Context,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print a machine-readable report for AI agents.")
    ] = False,
) -> None:
    """Check setup for free, without contacting X. Exits 0 only when ready to sync."""
    settings = ctx.ensure_object(CliSettings)
    if settings.collection is not None:
        paths: CollectionPaths | None = collection_paths(settings.collection)
    else:
        try:
            paths = discover_collection(Path.cwd())
        except CollectionNotFoundError:
            paths = None
    report = diagnose(
        paths, store=default_credential_store(), browser_available=_browser_available()
    )
    if as_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        for check in report.checks:
            typer.echo(f"{check.status.upper():<5} {check.message}")
            if check.fix:
                typer.echo(f"      {check.fix}")
        typer.echo("\nOnly you can confirm these:")
        for item in report.confirm_with_user:
            typer.echo(f"  - {item.question}")
            if item.expected:
                typer.echo(f"    {item.expected}")
        typer.echo(f"\nNext: {report.next_step}")
    raise typer.Exit(0 if report.ready_to_sync else 1)


@app.command()
def setup(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(help="Folder for your bookmarks.")] = Path(
        "~/Documents/X-Bookmarks"
    ),
    callback_port: int = typer.Option(DEFAULT_CALLBACK_PORT, "--callback-port"),
) -> None:
    """Walk through X app settings, login, and a small test sync."""
    if not _is_interactive():
        _fail(
            "`wikix setup` asks a person questions. AI agents: run `wikix doctor --json` and "
            f"follow AGENTS.md at {AGENT_GUIDE_URL}"
        )
    paths = collection_paths(path)
    report = diagnose(
        paths,
        store=default_credential_store(),
        browser_available=_browser_available(),
        default_port=callback_port,
    )
    failures = [check for check in report.checks if check.status == "fail"]
    if failures:
        for check in failures:
            typer.echo(f"FAIL  {check.message}\n      {check.fix}", err=True)
        _fail("fix the problems above, then run this command again")
    typer.echo("This computer is ready.")

    if not paths.config.exists():
        typer.echo("\nIn the X Developer Console, create or open your app and check:")
        for item in console_confirmations(callback_port):
            typer.echo(f"  - {item.question}\n    {item.expected}")
        if typer.confirm("\nOpen the X Developer Console now?", default=True):
            webbrowser.open(CONSOLE_URL)
        if not typer.confirm("Is everything on that list done?"):
            _fail("finish the list, then run this command again")
        while True:
            client_id = typer.prompt("OAuth 2.0 Client ID (not the Client Secret)").strip()
            problem = client_id_problem(client_id)
            if problem is None:
                break
            typer.echo(problem)
        try:
            init_collection(paths.root, client_id=client_id, callback_port=callback_port)
        except OSError as error:
            _fail(str(error))

    ctx.obj = CliSettings(collection=paths.root)
    if not report.ready_to_sync:
        auth_login(ctx)
    typer.echo("\nLast step: a small test sync of your 20 newest bookmarks.")
    sync(ctx, rich=False, folders=False, limit=20, prune=False, yes=False)
    typer.echo(f'\nTo export the rest: wikix --collection "{paths.root}" sync')


@app.command()
def status(ctx: typer.Context) -> None:
    paths = _resolve_paths(ctx)
    config = _load_config_or_fail(paths)
    state = _load_state_or_fail(paths)
    pending = (paths.metadata / "staging").exists() or (
        paths.metadata / "reconcile-journal.json"
    ).exists()
    typer.echo(f"Collection: {paths.root}")
    typer.echo(f"Account: {config.account_id or 'not authenticated'}")
    typer.echo(f"Records: {state.record_count}")
    typer.echo(f"Last sync: {state.last_sync or 'never'}")
    typer.echo(f"Last profile: {state.last_profile or 'none'}")
    typer.echo(f"Pending recovery: {'yes' if pending else 'no'}")
    typer.echo(f"Conflicts: {len(state.conflicts)}")
    reviewed = min(
        date.fromisoformat(state.pricing_reviewed_at),
        date.fromisoformat(state.policy_reviewed_at),
    )
    if (date.today() - reviewed).days > 90:
        typer.echo("Warning: bundled X pricing or policy guidance is over 90 days old.")


@app.command()
def sync(
    ctx: typer.Context,
    rich: bool = typer.Option(False, "--rich"),
    folders: bool = typer.Option(False, "--folders"),
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Scan only this many of your newest bookmarks."),
    ] = None,
    prune: bool = typer.Option(
        False,
        "--prune",
        help="Offer to delete saved bookmarks that X did not return.",
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Skip the cost confirmation. Pruning still asks."
    ),
) -> None:
    if limit is not None and prune:
        _fail("--limit cannot be combined with --prune")
    paths = _resolve_paths(ctx)
    config = _load_config_or_fail(paths)
    state = _load_state_or_fail(paths)
    typer.echo(
        cost_summary(
            state.full_scan_count or 0,
            has_previous_sync=state.full_scan_count is not None,
            rich=rich,
            folders=folders,
            limit=limit,
        )
    )
    if not yes and not typer.confirm("Continue with this X API scan?"):
        raise typer.Exit(0)

    def confirm_prune(count: int) -> bool:
        typer.echo(
            f"X did not return {count} of your saved bookmarks. X returns only about "
            f"{X_BOOKMARK_WINDOW} recent bookmarks, so older ones can be missing even though "
            "they are still bookmarked."
        )
        return typer.confirm(f"Delete {count} saved bookmarks?", default=False)

    try:
        store = default_credential_store()
        tokens = store.load(config.collection_id)
    except (CredentialCorruptError, CredentialUnavailableError) as error:
        _fail(str(error))
    if tokens is None:
        _fail("No X credentials found. Run `wikix auth login` first.")

    try:
        with httpx.Client(timeout=30) as client:
            oauth = OAuthClient(client)
            engine = SyncEngine(default_api_client(client), now=lambda: datetime.now(UTC))
            result = run_with_token_refresh(
                lambda access_token: engine.run(
                    paths,
                    access_token=access_token,
                    rich=rich,
                    folders=folders,
                    limit=limit,
                    prune=prune,
                    confirm_prune=confirm_prune,
                ),
                tokens,
                oauth=oauth,
                config=config,
                store=store,
            )
    except (
        OAuthTokenError,
        XApiError,
        httpx.HTTPError,
        portalocker.LockException,
        ValueError,
    ) as error:
        _fail(str(error))

    typer.echo(
        f"Synced {result.record_count} bookmarks "
        f"({result.reconcile.added} added, {result.reconcile.updated} updated, "
        f"{result.reconcile.removed} removed, {result.reconcile.unchanged} unchanged)."
    )
    typer.echo(f"X returned {result.scanned_count} bookmarks in this scan.")
    if limit is None and result.reconcile.retained:
        typer.echo(f"Kept {result.reconcile.retained} saved bookmarks that X did not return.")
    if result.unavailable_count:
        typer.echo(
            f"{result.unavailable_count} linked items are unavailable, such as deleted or "
            "private posts."
        )
    if result.unscanned_folder_posts:
        typer.echo(
            f"{result.unscanned_folder_posts} bookmarks in your X folders were not returned by "
            "the main scan, so this export is missing older bookmarks."
        )
    if result.reconcile.conflicts:
        for conflict in result.reconcile.conflicts:
            typer.echo(f"Conflict {conflict.post_id}: {conflict.reason}", err=True)
        raise typer.Exit(2)


@auth_app.command("login")
def auth_login(ctx: typer.Context) -> None:
    paths = _resolve_paths(ctx)
    config = _load_config_or_fail(paths)
    request = build_authorization_request(config)
    try:
        with OAuthCallbackServer(
            config.callback_port,
            expected_state=request.state,
        ) as callback:
            typer.echo("Opening X authorization in your browser.")
            typer.echo(request.url)
            webbrowser.open(request.url)
            code = callback.wait_for_code()
        with httpx.Client(timeout=30) as client:
            oauth = OAuthClient(client)
            tokens = oauth.exchange_code(
                config,
                code=code,
                code_verifier=request.code_verifier,
            )
            account_id = default_api_client(client).get_me(tokens.access_token)
        if config.account_id is not None and config.account_id != account_id:
            raise AccountMismatchError(
                f"collection belongs to X account {config.account_id}, not {account_id}"
            )
        store = default_credential_store()
        store.save(config.collection_id, tokens)
        if config.account_id is None:
            try:
                bind_account(paths.root, account_id)
            except Exception:
                try:
                    store.delete(config.collection_id)
                except CredentialUnavailableError as rollback_error:
                    raise CredentialUnavailableError(
                        "account binding failed and saved credentials could not be removed"
                    ) from rollback_error
                raise
    except (
        AccountMismatchError,
        OSError,
        OAuthCallbackError,
        OAuthTokenError,
        CredentialUnavailableError,
        XApiError,
        httpx.HTTPError,
    ) as error:
        _fail(str(error))
    typer.echo(f"Authenticated X account {account_id}.")


@auth_app.command("logout")
def auth_logout(ctx: typer.Context) -> None:
    paths = _resolve_paths(ctx)
    config = _load_config_or_fail(paths)
    try:
        default_credential_store().delete(config.collection_id)
    except (CredentialCorruptError, CredentialUnavailableError) as error:
        _fail(str(error))
    typer.echo("Removed Wikix credentials from secure storage.")


def _resolve_paths(ctx: typer.Context) -> CollectionPaths:
    settings = ctx.ensure_object(CliSettings)
    if settings.collection is not None:
        paths = collection_paths(settings.collection)
        if not paths.config.exists():
            _fail(f"no Wikix collection found at {paths.root}")
        return paths
    try:
        return discover_collection(Path.cwd())
    except CollectionNotFoundError as error:
        _fail(str(error))


def _is_interactive() -> bool:
    return sys.stdin.isatty()


def _browser_available() -> bool:
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    return True


def _load_config_or_fail(paths: CollectionPaths) -> CollectionConfig:
    try:
        return load_config(paths.root)
    except OSError as error:
        _fail(f"could not read collection configuration at {paths.config}: {error}")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValidationError):
        _fail(f"invalid collection configuration at {paths.config}")


def _load_state_or_fail(paths: CollectionPaths) -> CollectionState:
    try:
        return load_state(paths)
    except OSError as error:
        _fail(f"could not read collection state at {paths.state}: {error}")
    except (UnicodeDecodeError, ValidationError):
        _fail(f"invalid collection state at {paths.state}")


def _fail(message: str) -> Never:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)
