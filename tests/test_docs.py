"""Documentation stays in sync with the configuration and tooling."""

import re
from pathlib import Path

from app.core.config import Settings

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")


def test_every_setting_is_documented() -> None:
    names = {name.upper() for name in Settings.model_fields}
    assert names == set(re.findall(r"^([A-Z_]+)=", ENV_EXAMPLE, re.M))
    missing = [n for n in sorted(names) if f"`{n}`" not in README]
    assert missing == [], f"README does not document: {missing}"


def test_readme_covers_the_required_topics() -> None:
    for heading in (
        "## Five-minute demo", "## Technology stack", "## Architecture", "## Installation", "## Configuration",
        "## Database initialization and migrations", "## Starting the application", "### Creating a project",
        "### Uploading an OpenAPI specification", "### Generating tests", "### Executing tests",
        "## Sample specification and local mock API", "## Running the automated tests", "## Security",
        "## Supported API specifications", "## Known limitations",
    ):
        assert heading in README, heading
    assert "python scripts/mock_api.py" in README and "alembic upgrade head" in README


def test_every_migration_is_listed() -> None:
    for path in (ROOT / "migrations" / "versions").glob("*.py"):
        revision = re.search(r"^revision: str = '(\d+)'", path.read_text(encoding="utf-8"), re.M).group(1)
        assert f"`{revision}`" in README, revision


def test_mock_api_can_be_started_as_a_script() -> None:
    source = (ROOT / "scripts" / "mock_api.py").read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in source
