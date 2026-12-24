import json
import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner

from wikix.auth import CredentialCorruptError, CredentialUnavailableError, OAuthTokens
from wikix.cli import app
from wikix.config import bind_account, collection_paths, init_collection, load_config
from wikix.doctor import client_id_problem, diagnose

runner = CliRunner()
CLIENT_ID = "b3BhcXVlLWNsaWVudC1pZGVudGlmaWVy"


class Store:
    def __init__(self, tokens: OAuthTokens | None = None, *, broken: bool = False) -> None:
        self.tokens = tokens
        self.broken = broken

    def load(self, collection_id: str) -> OAuthTokens | None:
        if self.broken:
            raise CredentialUnavailableError("no usable secure credential backend is available")
        return self.tokens


SIGNED_IN = OAuthTokens(access_token="secret-access", refresh_token="secret-refresh")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def ready_collection(tmp_path: Path):
    paths = init_collection(tmp_path / "Wikix", client_id=CLIENT_ID, callback_port=free_port())
    bind_account(paths.root, "42")
    return paths


def statuses(report) -> dict[str, str]:
    return {check.id: check.status for check in report.checks}


def test_new_user_is_told_everything_before_a_collection_exists() -> None:
    report = diagnose(None, store=Store(), browser_available=True, default_port=free_port())

    assert statuses(report) == {
        "credential_store": "pass",
        "browser": "pass",
        "callback_port": "pass",
        "collection": "todo",
    }
    assert (report.ready_to_login, report.ready_to_sync) == (False, False)
    assert [item.id for item in report.confirm_with_user] == [
        "app_owner",
        "environment",
        "app_type",
        "callback_url",
        "permissions",
        "spending_limit",
        "client_id",
        "folder",
        "cost_approval",
    ]
    assert "wikix init" in report.next_step


def test_signed_in_collection_is_ready_and_needs_no_console_questions(tmp_path: Path) -> None:
    paths = ready_collection(tmp_path)

    report = diagnose(paths, store=Store(SIGNED_IN), browser_available=True)

    assert report.ready_to_sync
    assert set(statuses(report).values()) == {"pass"}
    assert [item.id for item in report.confirm_with_user] == [
        "app_owner",
        "spending_limit",
        "cost_approval",
    ]
    assert report.next_step.endswith("sync --limit 20")


def test_signed_out_collection_points_to_login(tmp_path: Path) -> None:
    report = diagnose(ready_collection(tmp_path), store=Store(), browser_available=True)

    assert statuses(report)["login"] == "todo"
    assert (report.ready_to_login, report.ready_to_sync) == (True, False)
    assert report.next_step.endswith("auth login")


def test_blockers_are_all_reported_at_once(tmp_path: Path) -> None:
    paths = ready_collection(tmp_path)
    paths.jsonl.write_text("damaged\n", encoding="utf-8")

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", load_config(paths.root).callback_port))
        busy.listen()
        report = diagnose(paths, store=Store(broken=True), browser_available=False)

    found = statuses(report)
    assert found["credential_store"] == found["callback_port"] == found["export"] == "fail"
    assert found["browser"] == "fail"
    assert not report.ready_to_login
    assert all(check.fix for check in report.checks if check.status != "pass")


def test_browser_and_port_do_not_matter_after_login(tmp_path: Path) -> None:
    report = diagnose(ready_collection(tmp_path), store=Store(SIGNED_IN), browser_available=False)

    assert report.ready_to_sync
    assert "browser" not in statuses(report)


def test_unreadable_settings_are_reported_not_raised(tmp_path: Path) -> None:
    paths = ready_collection(tmp_path)
    paths.config.write_text("not toml [", encoding="utf-8")

    report = diagnose(paths, store=Store(SIGNED_IN), browser_available=True)

    assert statuses(report)["collection"] == "fail"
    assert not report.ready_to_sync


@pytest.mark.parametrize(
    "value",
    ["", "YOUR_CLIENT_ID", "two words", "1234567890-AbCdEfGhIjKlMnOp", "A" * 22 + "bearer"],
)
def test_wrong_credentials_are_not_accepted_as_a_client_id(value: str) -> None:
    assert client_id_problem(value)


def test_plausible_client_id_is_accepted() -> None:
    assert client_id_problem(CLIENT_ID) is None


def test_doctor_json_is_machine_readable_and_contains_no_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    paths = ready_collection(tmp_path)
    monkeypatch.setattr("wikix.cli.default_credential_store", lambda: Store(SIGNED_IN))

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("doctor must not use the network")

    monkeypatch.setattr("wikix.cli.httpx.Client", no_network)

    result = runner.invoke(app, ["--collection", str(paths.root), "doctor", "--json"])

    report = json.loads(result.stdout)
    assert result.exit_code == 0
    assert report["schema_version"] == 1
    assert report["ready_to_sync"] is True
    assert "secret-" not in result.output


def test_doctor_text_lists_fixes_and_exits_nonzero_until_ready(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("wikix.cli.default_credential_store", lambda: Store())

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "TODO" in result.output
    assert "http://127.0.0.1:8765/callback" in result.output
    assert "Next:" in result.output


def test_doctor_reports_a_missing_explicit_collection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("wikix.cli.default_credential_store", lambda: Store())

    result = runner.invoke(app, ["--collection", str(tmp_path / "none"), "doctor", "--json"])

    assert result.exit_code == 1
    assert json.loads(result.stdout)["ready_to_login"] is False


def prepare_setup(monkeypatch, *, store: Store, calls: list[str]) -> None:
    monkeypatch.setattr("wikix.cli._is_interactive", lambda: True)
    monkeypatch.setattr("wikix.cli._browser_available", lambda: True)
    monkeypatch.setattr("wikix.cli.default_credential_store", lambda: store)
    monkeypatch.setattr("wikix.cli.webbrowser.open", lambda url: calls.append(url))

    def login(ctx) -> None:
        calls.append("login")
        bind_account(ctx.obj.collection, "42")
        store.tokens = SIGNED_IN

    def sync(ctx, **options: object) -> None:
        calls.append(f"sync limit={options['limit']} yes={options['yes']}")

    monkeypatch.setattr("wikix.cli.auth_login", login)
    monkeypatch.setattr("wikix.cli.sync", sync)


def test_setup_guides_a_new_user_to_a_test_sync(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    prepare_setup(monkeypatch, store=Store(), calls=calls)
    root = tmp_path / "Wikix"

    result = runner.invoke(
        app,
        ["setup", str(root), "--callback-port", str(free_port())],
        input=f"y\ny\nYOUR_CLIENT_ID\n{CLIENT_ID}\n",
    )

    assert result.exit_code == 0, result.output
    assert calls == ["https://console.x.com", "login", "sync limit=20 yes=False"]
    assert load_config(root).client_id == CLIENT_ID
    assert "bookmark.read tweet.read users.read offline.access" in result.output


def test_setup_resumes_without_repeating_finished_steps(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    prepare_setup(monkeypatch, store=Store(SIGNED_IN), calls=calls)
    paths = ready_collection(tmp_path)

    result = runner.invoke(app, ["setup", str(paths.root)])

    assert result.exit_code == 0, result.output
    assert calls == ["sync limit=20 yes=False"]


def test_setup_stops_on_blockers_before_sending_the_user_to_x(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    prepare_setup(monkeypatch, store=Store(broken=True), calls=calls)

    result = runner.invoke(app, ["setup", str(tmp_path / "Wikix")])

    assert result.exit_code == 1
    assert calls == []
    assert not collection_paths(tmp_path / "Wikix").config.exists()


def test_setup_stops_when_the_console_is_not_ready(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    prepare_setup(monkeypatch, store=Store(), calls=calls)

    result = runner.invoke(
        app,
        ["setup", str(tmp_path / "Wikix"), "--callback-port", str(free_port())],
        input="n\nn\n",
    )

    assert result.exit_code == 1
    assert calls == []
    assert "run this command again" in result.output


def test_setup_sends_agents_to_the_agent_guide(tmp_path: Path) -> None:
    result = runner.invoke(app, ["setup", str(tmp_path / "Wikix")])

    assert result.exit_code == 1
    assert "wikix doctor --json" in result.output
    assert "AGENTS.md" in result.output


def test_corrupt_saved_login_asks_for_a_new_login(tmp_path: Path) -> None:
    class CorruptStore:
        def load(self, collection_id: str) -> OAuthTokens | None:
            raise CredentialCorruptError("stored X credentials are invalid")

    report = diagnose(ready_collection(tmp_path), store=CorruptStore(), browser_available=True)

    assert statuses(report)["credential_store"] == "pass"
    assert statuses(report)["login"] == "todo"
    assert report.next_step.endswith("auth login")
