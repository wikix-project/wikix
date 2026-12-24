from pathlib import Path

from wikix.auth import REQUIRED_SCOPES
from wikix.doctor import diagnose

ROOT = Path(__file__).parents[1]


class EmptyStore:
    def load(self, collection_id: str) -> None:
        return None


def test_agent_guide_covers_every_question_doctor_asks() -> None:
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    report = diagnose(None, store=EmptyStore(), browser_available=True)

    for item in report.confirm_with_user:
        assert f"`{item.id}`" in guide, item.id
    assert " ".join(REQUIRED_SCOPES) in guide
    assert "http://127.0.0.1:8765/callback" in guide


def test_agent_guide_checks_first_and_spends_last() -> None:
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    order = [guide.index(f"\n{step}") for step in ("### 1.", "### 2.", "### 3.", "### 4.")]
    assert order == sorted(order)
    assert guide.index("wikix doctor --json") < guide.index('"FOLDER" auth login')
    assert guide.index('"FOLDER" auth login') < guide.index("sync --limit 20 --yes")


def test_agent_guide_is_discoverable() -> None:
    for name in ("README.md", "docs/getting-started.md", "llms.txt", "CLAUDE.md"):
        assert "AGENTS.md" in (ROOT / name).read_text(encoding="utf-8"), name
