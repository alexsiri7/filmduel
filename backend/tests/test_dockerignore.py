"""Guard the .dockerignore depth semantics behind issue #985.

Bare .dockerignore patterns match only at the build-context root, so an exclusion
written without **/ lets a nested frontend/node_modules/ or local *.db into the image
while the build, the app and every smoke test stay green.
"""

from pathlib import Path

DOCKERIGNORE = Path(__file__).resolve().parents[2] / ".dockerignore"

ANY_DEPTH = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "__pycache__/",
    "*.pyc",
    "*.pyo",
    ".venv/",
    "node_modules/",
    ".vite/",
    "*.db",
    "*.sqlite",
    "tests/",
    ".dolt/",
    ".beads/",
    ".beads-credential-key",
]


def _patterns() -> set[str]:
    lines = (line.strip() for line in DOCKERIGNORE.read_text().splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def test_build_artifacts_and_secrets_excluded_at_any_depth():
    patterns = _patterns()
    missing = [p for p in ANY_DEPTH if f"**/{p}" not in patterns]
    root_only = [p for p in ANY_DEPTH if p in patterns]
    assert not missing, f"expected **/ form in .dockerignore for {missing}"
    assert not root_only, f"root-only form in .dockerignore for {root_only}"


def test_backend_scripts_still_ship():
    # backend/scripts/ is runtime tooling (python -m backend.scripts.reencrypt_tokens).
    patterns = _patterns()
    assert "scripts/" in patterns
    assert not {"**/scripts/", "**/scripts", "backend/scripts/"} & patterns
