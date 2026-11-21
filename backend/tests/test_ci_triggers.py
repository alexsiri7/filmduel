"""Guard the CI trigger contract behind issue #739.

The daily build-drift check re-runs main CI with `gh workflow run ci.yml --ref main`,
so CI must accept manual dispatch; CI also runs on a weekly schedule to re-audit
dependencies (#987), build toolchain included (#988), and the built container image
(#989). A dispatched, scheduled or re-run CI must never deploy: every workflow
reacting to CI completion may only deploy pushes.
"""

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
PUSH_GUARD = "github.event.workflow_run.event == 'push'"
MANUAL_ONLY = "github.event_name == 'workflow_dispatch'"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare `on` key as the boolean True (YAML 1.1).
    return workflow.get("on", workflow.get(True)) or {}


def _split_top_level(expr: str, operator: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for i, char in enumerate(expr):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0 and expr.startswith(operator, i):
            parts.append(expr[start:i])
            start = i + len(operator)
    parts.append(expr[start:])
    return [_unwrap(part) for part in parts]


def _unwrap(expr: str) -> str:
    expr = " ".join(expr.split())
    while expr.startswith("(") and _closing_paren(expr) == len(expr) - 1:
        expr = expr[1:-1].strip()
    return expr


def _closing_paren(expr: str) -> int:
    depth = 0
    for i, char in enumerate(expr):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            return i
    return -1


def _admits_only_pushes(condition: str) -> bool:
    """Every branch of the condition a CI completion can satisfy requires a push."""
    for branch in _split_top_level(condition, "||"):
        conjuncts = _split_top_level(branch, "&&")
        if MANUAL_ONLY not in conjuncts and PUSH_GUARD not in conjuncts:
            return False
    return True


def _push_gated_jobs(jobs: dict) -> set[str]:
    """Jobs whose own `if:` admits only pushes, or that implicitly skip with a gated need."""
    gated: set[str] = set()
    while True:
        newly = {
            name
            for name, job in jobs.items()
            if name not in gated
            and (
                _admits_only_pushes(str(job["if"]))
                if "if" in job
                else any(need in gated for need in _needs(job))
            )
        }
        if not newly:
            return gated
        gated |= newly


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def test_ci_accepts_manual_dispatch():
    assert "workflow_dispatch" in _triggers(_load(WORKFLOWS / "ci.yml"))


def test_ci_audits_dependencies_on_a_schedule():
    ci = _load(WORKFLOWS / "ci.yml")
    assert _triggers(ci).get("schedule"), "CI must re-run the dependency audit between merges (#987)"
    security_scan = ci["jobs"]["security-scan"]
    assert "if" not in security_scan
    for step in security_scan["steps"]:
        assert "if" not in step, f"security-scan step {step.get('name', step)!r} could skip a scheduled run"


def _npm_audits() -> list[str]:
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["security-scan"]["steps"]
    audits = [step["run"] for step in steps if "npm audit" in step.get("run", "")]
    assert audits, "security-scan must run npm audit"
    return audits


def test_ci_npm_audit_covers_build_time_dependencies():
    for command in _npm_audits():
        assert "--omit" not in command and "--production" not in command, (
            f"{command!r} skips the build toolchain that produces the shipped bundle (#988)"
        )


def test_ci_npm_audit_fails_on_moderate_advisories():
    for command in _npm_audits():
        level = re.search(r"--audit-level[= ](\w+)", command)
        assert level and level.group(1) in {"low", "moderate"}, (
            f"{command!r} must fail on moderate or worse advisories (#988)"
        )


def test_ci_scans_the_built_container_image():
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["security-scan"]
    steps = job["steps"]
    builds = [
        tag.group(1)
        for step in steps
        if (tag := re.search(r"docker build -t (\S+) \.$", step.get("run", "").strip()))
    ]
    assert builds, "security-scan must build the shipped Dockerfile (#989)"
    scans = [step for step in steps if step.get("uses", "").startswith("anchore/scan-action@")]
    assert scans, "security-scan must scan the built image (#989)"
    assert "continue-on-error" not in job, "a scan failure must fail security-scan (#989)"
    for scan in scans:
        options = scan["with"]
        assert options["image"] in builds, f"scan targets {options['image']!r}, not the built image"
        assert "continue-on-error" not in scan, "a scan failure must fail security-scan (#989)"
        assert str(options.get("fail-build")).lower() == "true", "image scan must fail the build"
        assert options.get("severity-cutoff") in {"negligible", "low", "medium"}, (
            "image scan must fail on medium or worse findings (#989)"
        )


def test_image_scan_ignores_are_package_scoped():
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["security-scan"]["steps"]
    scans = [step for step in steps if step.get("uses", "").startswith("anchore/scan-action@")]
    assert scans, "security-scan must scan the built image (#989)"
    for scan in scans:
        policy = _load(WORKFLOWS.parents[1] / scan["with"]["config"])
        assert not policy.get("exclude"), (
            "image scan must not exclude paths from the vulnerability scan (#989)"
        )
        for rule in policy.get("ignore", []):
            assert rule.get("vulnerability") and (rule.get("package") or {}).get("name"), (
                f"{rule!r} must name one advisory and the package it is ignored in (#989)"
            )


def test_ci_completion_consumers_deploy_only_pushes():
    ci_name = _load(WORKFLOWS / "ci.yml")["name"]
    consumers = {
        path.name: workflow
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        if ci_name in (_triggers(workflow := _load(path)).get("workflow_run") or {}).get("workflows", [])
    }
    assert consumers, f"expected a workflow_run consumer of {ci_name!r} (staging pipeline)"
    for name, workflow in consumers.items():
        ungated = set(workflow["jobs"]) - _push_gated_jobs(workflow["jobs"])
        assert not ungated, f"{name} jobs {sorted(ungated)} can run on a non-push CI completion"


def test_push_guard_must_be_conjoined():
    assert _admits_only_pushes(f"({MANUAL_ONLY} && x) || (a == 'success' && {PUSH_GUARD})")
    assert not _admits_only_pushes(f"a == 'success' || {PUSH_GUARD}")
    assert not _admits_only_pushes(f"a == 'success' && (b || {PUSH_GUARD})")
    assert not _admits_only_pushes("always()")
