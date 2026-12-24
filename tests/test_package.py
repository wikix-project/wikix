import tomllib
from pathlib import Path

import wikix

ROOT = Path(__file__).parents[1]


def test_package_exposes_project_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert wikix.__version__ == project["version"]


def test_platform_guides_show_the_current_package_version() -> None:
    for system in ("macos", "windows", "linux"):
        guide = (ROOT / "docs" / f"getting-started-{system}.md").read_text(encoding="utf-8")

        assert f"```text\nWikix {wikix.__version__}\n```" in guide
