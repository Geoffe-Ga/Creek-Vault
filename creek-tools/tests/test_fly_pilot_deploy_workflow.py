"""The dispatch-only managed-vault pilot deploy workflow and its script.

``deploy/fly-pilot/deploy-pilot.sh`` reproduces the operator's manual upgrade:
roll every vault Machine to a new image digest, repin the controller's
``CREEK_PILOT_VAULT_IMAGE`` to the same digest, then prove nothing else moved.
The pure subcommands are exercised here against synthetic snapshots, and the
mutating ones against a fake ``flyctl`` that records its argv, so no test
touches a provider.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from tests.shell_command_support import (
    REPO_ROOT,
    WORKFLOWS_DIR,
    load_yaml,
    non_comment_lines,
)

if TYPE_CHECKING:
    from pathlib import Path

_SCRIPT = REPO_ROOT / "deploy" / "fly-pilot" / "deploy-pilot.sh"
_WORKFLOW = WORKFLOWS_DIR / "deploy-managed-vault-pilot.yml"
_REPO = "registry.fly.io/adepthood-creek-images-1946695"
_OLD = f"{_REPO}@sha256:{'a' * 64}"
_NEW = f"{_REPO}@sha256:{'b' * 64}"
_CTL_OLD = f"{_REPO}@sha256:{'c' * 64}"
_CTL_NEW = f"{_REPO}@sha256:{'d' * 64}"
_CTL_APP = "adepthood-creek-pilot-1946695"
_CTL_ID = "0123456789abcd"
_VAULT_APP = "creek-vault-436b7ee82374f97bf77896a4"
_VAULT_ID = "fedcba98765432"


def _machine(machine_id: str, image: str, env: dict[str, str]) -> dict[str, Any]:
    return {
        "id": machine_id,
        "state": "stopped",
        "config": {
            "image": image,
            "env": dict(env),
            "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 1024},
            "files": [{"guest_path": "/run/secrets/x", "raw_value_sha256": "1" * 64}],
        },
    }


def _snapshot(
    *, vault_image: str = _OLD, pin: str = _OLD, control_image: str = _CTL_OLD
) -> dict[str, Any]:
    controller = _machine(
        _CTL_ID,
        control_image,
        {"CREEK_PILOT_VAULT_IMAGE": pin, "CREEK_PILOT_CONTROL_IMAGE": control_image},
    )
    vault = _machine(_VAULT_ID, vault_image, {"CREEK_VAULT_MODE": "fly"})
    return {
        "org": "adepthood-managed-vault-pilot",
        "controller": {
            "app": _CTL_APP,
            "machines": [controller],
            "volumes": [{"id": "vol_abc123", "attached_machine_id": _CTL_ID}],
        },
        "vaults": [{"app": _VAULT_APP, "machines": [vault]}],
    }


def _write(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _run(
    *args: str, env: dict[str, str] | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, "GITHUB_STEP_SUMMARY": "/dev/null", **(env or {})}
    return subprocess.run(
        ["bash", str(_SCRIPT), *args],
        cwd=REPO_ROOT,
        env=merged,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _fake_flyctl(tmp_path: Path, responses: dict[str, str], *, fail: str = "") -> Path:
    """Write a flyctl stand-in that logs argv and answers listing calls.

    Args:
        tmp_path: Directory to hold the stand-in and its argv log.
        responses: Maps a ``"<cmd> <sub>"`` prefix to a canned JSON reply.
        fail: Text the stand-in prints before exiting 1 on any update.

    Returns:
        The executable's path; its argv log is ``tmp_path / "argv.log"``.
    """
    cases = "\n".join(
        f"  '{key}'*) printf '%s\\n' '{value}' ;;" for key, value in responses.items()
    )
    failure = f"printf '%s\\n' '{fail}'; exit 1" if fail else "true"
    script = tmp_path / "flyctl"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >>"{tmp_path / "argv.log"}"\n'
        'case "$*" in\n'
        f"{cases}\n"
        f"  'machine update'*) {failure} ;;\n"
        "  *) true ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


# --- check-diff -----------------------------------------------------------


def test_a_vault_roll_may_change_only_vault_images_and_the_pin(tmp_path: Path) -> None:
    """The exact manual upgrade passes; the same diff without consent fails."""
    before = _write(tmp_path / "before.json", _snapshot())
    after = _write(tmp_path / "after.json", _snapshot(vault_image=_NEW, pin=_NEW))

    assert _run("check-diff", str(before), str(after), "true", "false").returncode == 0
    refused = _run("check-diff", str(before), str(after), "false", "false")
    assert refused.returncode == 1
    assert f"vault {_VAULT_APP} {_VAULT_ID}: image changed" in refused.stderr
    assert "env.CREEK_PILOT_VAULT_IMAGE changed" in refused.stderr


@pytest.mark.parametrize(
    ("role", "path", "value", "reported"),
    [
        ("vault", ("env", "CREEK_VAULT_MODE"), "local", "env.CREEK_VAULT_MODE"),
        ("vault", ("guest", "memory_mb"), 2048, "guest.memory_mb"),
        (
            "vault",
            ("files", 0, "raw_value_sha256"),
            "2" * 64,
            "files.0.raw_value_sha256",
        ),
        ("controller", ("image",), _CTL_NEW, "image"),
        (
            "controller",
            ("env", "CREEK_PILOT_CONTROL_IMAGE"),
            _CTL_NEW,
            "env.CREEK_PILOT_CONTROL_IMAGE",
        ),
    ],
)
def test_any_other_config_drift_fails_loudly(
    tmp_path: Path, role: str, path: tuple[str | int, ...], value: object, reported: str
) -> None:
    """A vault roll that also moved anything else is reported by path."""
    after_doc = _snapshot(vault_image=_NEW, pin=_NEW)
    machine = (
        after_doc["vaults"][0]["machines"][0]
        if role == "vault"
        else after_doc["controller"]["machines"][0]
    )
    target: Any = machine["config"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    before = _write(tmp_path / "before.json", _snapshot())
    after = _write(tmp_path / "after.json", after_doc)

    result = _run("check-diff", str(before), str(after), "true", "false")

    assert result.returncode == 1
    assert f"{reported} changed" in result.stderr


def test_the_opt_in_controller_roll_admits_its_two_fields(tmp_path: Path) -> None:
    """With control=true the controller image and its env echo may move."""
    before = _write(tmp_path / "before.json", _snapshot())
    after = _write(tmp_path / "after.json", _snapshot(control_image=_CTL_NEW))

    assert _run("check-diff", str(before), str(after), "false", "true").returncode == 0


def test_a_machine_that_appears_or_disappears_fails(tmp_path: Path) -> None:
    """The Machine set itself must not change during a deploy."""
    before = _write(tmp_path / "before.json", _snapshot())
    after_doc = _snapshot(vault_image=_NEW, pin=_NEW)
    after_doc["vaults"][0]["machines"][0]["id"] = "aaaaaaaaaaaaaa"
    after = _write(tmp_path / "after.json", after_doc)

    result = _run("check-diff", str(before), str(after), "true", "false")

    assert result.returncode == 1
    assert "Machine disappeared" in result.stderr
    assert "Machine appeared" in result.stderr


# --- verify-pins ----------------------------------------------------------


def test_every_vault_image_must_equal_the_controller_pin(tmp_path: Path) -> None:
    """A vault on another image than the pin is the policy-503 state."""
    good = _write(tmp_path / "good.json", _snapshot(vault_image=_NEW, pin=_NEW))
    skewed = _write(tmp_path / "skewed.json", _snapshot(vault_image=_NEW, pin=_OLD))

    assert _run("verify-pins", str(good), _NEW).returncode == 0
    assert _run("verify-pins", str(good), _OLD).returncode == 1
    result = _run("verify-pins", str(skewed))
    assert result.returncode == 1
    assert f"runs {_NEW} but the controller pins {_OLD}" in result.stderr


# --- redact ---------------------------------------------------------------


def test_redact_hashes_every_raw_value_so_no_secret_reaches_disk() -> None:
    """A secret file value is replaced by its hash; distinct secrets differ."""
    document = {
        "files": [{"raw_value": "c2VjcmV0LW9uZQ=="}, {"raw_value": "c2VjcmV0LXR3bw=="}]
    }

    result = _run("redact", stdin=json.dumps(document))

    assert result.returncode == 0, result.stderr
    assert "c2VjcmV0" not in result.stdout
    files = json.loads(result.stdout)["files"]
    assert [set(item) for item in files] == [{"raw_value_sha256"}, {"raw_value_sha256"}]
    assert files[0]["raw_value_sha256"] != files[1]["raw_value_sha256"]


# --- mutations, against a fake flyctl --------------------------------------


def test_a_vault_roll_issues_exactly_the_manual_commands(tmp_path: Path) -> None:
    """Machine updates only: vaults stay stopped, the controller is repinned."""
    snapshot = _write(tmp_path / "before.json", _snapshot())
    env = {"FLYCTL": str(_fake_flyctl(tmp_path, {})), "DRY_RUN": "false"}

    assert _run("update-vaults", str(snapshot), _NEW, env=env).returncode == 0
    assert _run("repin-controller", str(snapshot), _NEW, env=env).returncode == 0

    assert (tmp_path / "argv.log").read_text(encoding="utf-8").splitlines() == [
        f"machine update {_VAULT_ID} -a {_VAULT_APP} --image {_NEW} --skip-start --yes",
        f"machine update {_CTL_ID} -a {_CTL_APP} "
        f"--env CREEK_PILOT_VAULT_IMAGE={_NEW} --yes",
    ]


def test_the_controller_roll_snapshots_its_volume_first(tmp_path: Path) -> None:
    """The opt-in path snapshots /data, then sets image and its env echo."""
    snapshot = _write(tmp_path / "before.json", _snapshot())
    env = {"FLYCTL": str(_fake_flyctl(tmp_path, {})), "DRY_RUN": "false"}

    assert _run("snapshot-controller-volume", str(snapshot), env=env).returncode == 0
    assert (
        _run("update-controller-image", str(snapshot), _CTL_NEW, env=env).returncode
        == 0
    )

    assert (tmp_path / "argv.log").read_text(encoding="utf-8").splitlines() == [
        f"volumes snapshots create vol_abc123 -a {_CTL_APP}",
        f"machine update {_CTL_ID} -a {_CTL_APP} --image {_CTL_NEW} "
        f"--env CREEK_PILOT_CONTROL_IMAGE={_CTL_NEW} --yes",
    ]


def test_a_dry_run_prints_the_plan_and_calls_nothing(tmp_path: Path) -> None:
    """``DRY_RUN=true`` is the plan: every command printed, none executed."""
    snapshot = _write(tmp_path / "before.json", _snapshot())
    env = {"FLYCTL": str(_fake_flyctl(tmp_path, {})), "DRY_RUN": "true"}

    result = _run("update-vaults", str(snapshot), _NEW, env=env)

    assert result.returncode == 0
    assert "--skip-start --yes" in result.stderr
    assert not (tmp_path / "argv.log").exists()


def test_a_tag_is_never_deployed(tmp_path: Path) -> None:
    """Only an ``@sha256:`` digest is accepted as an image."""
    snapshot = _write(tmp_path / "before.json", _snapshot())
    env = {"FLYCTL": str(_fake_flyctl(tmp_path, {})), "DRY_RUN": "false"}

    result = _run("update-vaults", str(snapshot), f"{_REPO}:vault-abcdef12", env=env)

    assert result.returncode == 1
    assert not (tmp_path / "argv.log").exists()


def test_a_failed_update_never_echoes_a_secret(tmp_path: Path) -> None:
    """flyctl prints a config diff on failure; inline secrets are masked."""
    snapshot = _write(tmp_path / "before.json", _snapshot())
    flyctl = _fake_flyctl(tmp_path, {}, fail='"raw_value": "c2VjcmV0"')

    result = _run(
        "update-vaults",
        str(snapshot),
        _NEW,
        env={"FLYCTL": str(flyctl), "DRY_RUN": "false"},
    )

    assert result.returncode == 1
    assert "c2VjcmV0" not in result.stderr
    assert "<redacted>" in result.stderr


def test_snapshot_discovers_vault_apps_by_prefix_and_redacts(tmp_path: Path) -> None:
    """Discovery reads the org's apps and writes no raw secret value."""
    apps = [{"Name": _CTL_APP}, {"Name": _VAULT_APP}, {"Name": "unrelated-app"}]
    controller = _machine(_CTL_ID, _CTL_OLD, {"CREEK_PILOT_VAULT_IMAGE": _OLD})
    vault = _machine(_VAULT_ID, _OLD, {})
    vault["config"]["files"] = [
        {"guest_path": "/run/secrets/x", "raw_value": "c2VjcmV0"}
    ]
    flyctl = _fake_flyctl(
        tmp_path,
        {
            "apps list": json.dumps(apps),
            f"machine list -a {_CTL_APP}": json.dumps([controller]),
            f"machine list -a {_VAULT_APP}": json.dumps([vault]),
            "volumes list": json.dumps(
                [{"id": "vol_abc123", "attached_machine_id": _CTL_ID}]
            ),
        },
    )
    out = tmp_path / "snapshot.json"

    result = _run("snapshot", str(out), env={"FLYCTL": str(flyctl)})

    assert result.returncode == 0, result.stderr
    assert "c2VjcmV0" not in out.read_text(encoding="utf-8")
    document = json.loads(out.read_text(encoding="utf-8"))
    assert [vault_app["app"] for vault_app in document["vaults"]] == [_VAULT_APP]
    assert document["controller"]["machines"][0]["id"] == _CTL_ID


# --- rollback -------------------------------------------------------------


def test_rollback_commands_restore_the_before_digests(tmp_path: Path) -> None:
    """The summary's rollback is the same two updates with the old digests."""
    before = _write(tmp_path / "before.json", _snapshot())

    result = _run("rollback-commands", str(before), "true")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"fly machine update {_VAULT_ID} -a {_VAULT_APP} "
        f"--image {_OLD} --skip-start --yes",
        f"fly machine update {_CTL_ID} -a {_CTL_APP} "
        f"--env CREEK_PILOT_VAULT_IMAGE={_OLD} --yes",
        f"fly machine update {_CTL_ID} -a {_CTL_APP} --image {_CTL_OLD} "
        f"--env CREEK_PILOT_CONTROL_IMAGE={_CTL_OLD} --yes",
    ]


# --- the workflow itself --------------------------------------------------


def test_the_workflow_is_dispatch_only_and_gated_by_its_environment() -> None:
    """No push or schedule trigger; secrets only behind the approval gate."""
    document = load_yaml(_WORKFLOW)
    # PyYAML reads the bare key `on` as boolean True.
    keyed: dict[Any, Any] = dict(document)
    triggers: dict[str, Any] = keyed.get("on") or keyed[True]
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"ref", "deploy_vault", "deploy_controller_image", "dry_run"}
    assert inputs["deploy_controller_image"]["default"] is False
    assert document["permissions"] == {"contents": "read", "actions": "read"}
    assert document["concurrency"]["cancel-in-progress"] is False
    job = document["jobs"]["deploy"]
    assert job["environment"] == "managed-vault-pilot"


def test_no_input_is_interpolated_into_a_shell() -> None:
    """Inputs reach ``run:`` only through ``env:`` (script injection)."""
    jobs = load_yaml(_WORKFLOW)["jobs"].values()
    runs = [step["run"] for job in jobs for step in job["steps"] if "run" in step]
    assert runs, "no run steps parsed; this check would be vacuous"
    assert not [run for run in runs if "${{" in run]


def test_the_controller_is_never_fly_deployed() -> None:
    """``fly deploy`` replaces the controller from a stale release config."""
    jobs = load_yaml(_WORKFLOW)["jobs"].values()
    lines = [
        line
        for job in jobs
        for step in job["steps"]
        for line in str(step.get("run", "")).splitlines()
    ]
    lines += non_comment_lines(_SCRIPT)
    deploy = re.compile(r"""(\bfly|\bflyctl|"\$FLYCTL")\s+deploy\b""")
    assert len(lines) > 50
    assert not [line for line in lines if deploy.search(line)]


def test_the_deploy_job_runs_only_after_a_dispatch_from_main() -> None:
    """A dispatch from another branch fails before approval is requested."""
    jobs = load_yaml(_WORKFLOW)["jobs"]
    guard = jobs["main-only"]
    assert "environment" not in guard, "the guard must fail before approval"
    (step,) = guard["steps"]
    assert step["env"] == {"DISPATCH_REF": "${{ github.ref }}"}
    assert '"$DISPATCH_REF" != "refs/heads/main"' in step["run"]
    assert "exit 1" in step["run"]
    deploy = jobs["deploy"]
    assert deploy["needs"] == "main-only"
    assert deploy["if"] == "github.ref == 'refs/heads/main'"
    steps = deploy["steps"]
    (checkout,) = [s for s in steps if "actions/checkout" in s.get("uses", "")]
    assert checkout["with"]["fetch-depth"] == 0
    source = next(s for s in deploy["steps"] if s.get("id") == "source")
    lines = source["run"].splitlines()
    on_main = next(i for i, line in enumerate(lines) if "verify-on-main" in line)
    verify_ci = next(i for i, line in enumerate(lines) if "verify-ci" in line)
    assert on_main < verify_ci


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    ).stdout.strip()


def _commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "-c", "commit.gpgsign=false", "commit", "-q", "-m", name)
    return _git(cwd, "rev-parse", "HEAD")


def _verify_on_main(clone: Path, sha: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_SCRIPT), "verify-on-main", sha],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_only_a_commit_on_main_may_deploy(tmp_path: Path) -> None:
    """Main's tip and an older main commit pass; a branch-only commit is refused."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    older = _commit(origin, "one")
    tip = _commit(origin, "two")
    _git(origin, "checkout", "-q", "-b", "feature")
    branch_only = _commit(origin, "three")
    _git(origin, "checkout", "-q", "main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--branch", "feature", str(origin), str(clone))

    for sha in (tip, older):
        accepted = _verify_on_main(clone, sha)
        assert accepted.returncode == 0, accepted.stderr
        assert f"{sha} is on main" in accepted.stderr
    refused = _verify_on_main(clone, branch_only)
    assert refused.returncode == 1
    assert f"{branch_only} is not on main" in refused.stderr
    assert _verify_on_main(clone, "main").returncode == 1
