"""Guard the .dockerignore depth semantics behind issue #985.

Bare .dockerignore patterns match only at the build-context root, so an exclusion
written without **/ lets a nested frontend/node_modules/ or local *.db into the image
while the build, the app and every smoke test stay green.
"""

from pathlib import Path

DOCKERIGNORE = Path(__file__).resolve().parents[2] / ".dockerignore"

# Root-level concepts with no nested copies, plus scripts/ (see below).
ROOT_ONLY = {
    ".git",
    ".gitignore",
    "frontend/dist/",
    "scripts/",
    ".github/",
    "docs/",
    "README.md",
}

# Exclusions that keep secrets, credentials, dev artifacts and local databases out of
# the image. The depth check cannot see a deleted line, so presence is asserted too.
REQUIRED = {
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/__pycache__/",
    "**/*.pyc",
    "**/*.pyo",
    "**/.venv/",
    "**/node_modules/",
    "**/.vite/",
    "**/*.db",
    "**/*.sqlite",
    "**/tests/",
    "**/.dolt/",
    "**/.beads/",
    "**/.beads-credential-key",
}


def _patterns() -> set[str]:
    lines = (line.strip() for line in DOCKERIGNORE.read_text().splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def test_exclusions_match_at_any_depth():
    targets = (p.removeprefix("!") for p in _patterns())
    root_only = [t for t in targets if not t.startswith("**/") and t not in ROOT_ONLY]
    assert not root_only, (
        f"root-only form in .dockerignore for {root_only}; prefix with **/"
    )


def test_required_exclusions_present():
    missing = sorted(REQUIRED - _patterns())
    assert not missing, f".dockerignore no longer excludes {missing}"


def test_backend_scripts_still_ship():
    # backend/scripts/ is runtime tooling (python -m backend.scripts.reencrypt_tokens).
    patterns = _patterns()
    assert "scripts/" in patterns
    assert not {"**/scripts/", "**/scripts", "backend/scripts/"} & patterns
