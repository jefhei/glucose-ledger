"""M2-T1 — the nightly dump, its verification, and the 14-directory rotation.

Pinned here, with no Docker daemon involved:

* the artifact is ``<root>/<YYYY-MM-DD>/nightscout.archive.gz`` plus a ``manifest.json``
  that records the entry and treatment counts taken *after* the dump — the numbers the
  M2-T2 restore drill reconciles;
* a zero-byte or non-gzip payload is a **failure**, and the failed artifact never sits
  where a restore would look for it (``.partial-`` names are removed, never renamed);
* a failed night does not rotate: the good dumps that are already there survive a broken
  run, because losing history to a bad night is the worst possible order of operations;
* rotation keeps the newest N dated directories, ignores anything that is not a real
  directory named ``YYYY-MM-DD``, and does not follow symlinks;
* a run with no mongo container is "no stack" (exit 2), not "backup broken" (exit 1);
* the payload is credential-free and identical for identical injected inputs.

The last test is live and skips visibly when no stack is deployed.
"""

import json
import re
import shutil
from pathlib import Path

import pytest

from glucoseledger import backup
from glucoseledger.backup import (
    ARCHIVE_NAME,
    MANIFEST_NAME,
    BackupError,
    BackupUnavailable,
    inspect_archive,
    main,
    render_result,
    rotate,
    run_backup,
)
from glucoseledger.config import ConfigError, SecretConfig, load_config
from glucoseledger.stackctl import Command, StackCheckError, context_for, count_documents

TOKEN = "5a" * 8
DUMMY_SECRET = "dummy-secret-for-backup-tests-not-real"
GZIP_PAYLOAD = b"\x1f\x8b\x08\x00fake-mongodump-archive-body"
COLLECTION_RE = re.compile(r"\.(\w+)\.countDocuments")


def config() -> SecretConfig:
    return SecretConfig(
        api_secret=DUMMY_SECRET,
        read_token=TOKEN,
        bind_ip="127.0.0.1",
        host="127.0.0.1",
        port=1337,
        units="mg/dl",
        source_path=Path("/nonexistent/secret.env"),
    )


def context():
    return context_for(config())


class FakeMongo:
    """Records argv and answers like compose+mongo, so the whole run is testable offline."""

    def __init__(
        self,
        *,
        payload: bytes = GZIP_PAYLOAD,
        dump_returncode: int = 0,
        dump_stderr: str = "",
        counts: dict[str, int] | None = None,
        state: str | None = "running",
        ps_returncode: int = 0,
        count_output: str | None = None,
    ):
        self.payload = payload
        self.dump_returncode = dump_returncode
        self.dump_stderr = dump_stderr
        self.counts = counts if counts is not None else {"entries": 288, "treatments": 4}
        self.state = state
        self.ps_returncode = ps_returncode
        self.count_output = count_output
        self.calls: list[list[str]] = []
        self.dumps: list[list[str]] = []

    # --- helpers -----------------------------------------------------------

    def subcommands(self) -> list[str]:
        return [call[call.index("-p") + 2] for call in self.calls if call[1] == "compose"]

    # --- the runners -------------------------------------------------------

    def __call__(self, argv, timeout):  # noqa: ANN001 - mirrors run_command
        call = list(argv)
        self.calls.append(call)
        subcommand = call[call.index("-p") + 2]

        if subcommand == "ps":
            rows = (
                []
                if self.state is None
                else [{"Name": "glucose-ledger-mongo-1", "Service": "mongo", "State": self.state}]
            )
            detail = "" if self.ps_returncode == 0 else "compose ps exploded"
            return Command(tuple(call), self.ps_returncode, json.dumps(rows), detail)

        if subcommand == "exec":
            if self.count_output is not None:
                return Command(tuple(call), 0, self.count_output, "")
            match = COLLECTION_RE.search(call[-1])
            assert match, f"no collection in {call[-1]!r}"
            return Command(tuple(call), 0, f"{self.counts[match.group(1)]}\n", "")

        raise AssertionError(f"unexpected compose subcommand {subcommand!r}")

    def stream(self, argv, timeout, out_path):  # noqa: ANN001 - mirrors run_to_file
        call = list(argv)
        self.dumps.append(call)
        out_path.write_bytes(self.payload)
        return Command(tuple(call), self.dump_returncode, "", self.dump_stderr)


def run(fake: FakeMongo, root: Path, **kwargs):
    defaults = {"backup_date": "2026-11-30", "created_utc": "2026-11-30T22:05:00Z"}
    defaults.update(kwargs)
    return run_backup(context(), backup_root=root, runner=fake, stream=fake.stream, **defaults)


def manifest_of(root: Path, day: str = "2026-11-30") -> dict:
    return json.loads((root / day / MANIFEST_NAME).read_text(encoding="utf-8"))


def seed(root: Path, *names: str) -> None:
    for name in names:
        (root / name).mkdir(parents=True, exist_ok=True)


# --- the happy path ---------------------------------------------------------


def test_a_run_writes_a_dated_archive_and_a_manifest_with_its_counts(tmp_path):
    root = tmp_path / "backups"
    result = run(FakeMongo(), root)

    assert result.ok, render_result(result)
    assert (root / "2026-11-30" / ARCHIVE_NAME).exists()
    manifest = manifest_of(root)
    assert manifest["entries"] == 288
    assert manifest["treatments"] == 4
    assert manifest["bytes"] == len(GZIP_PAYLOAD)
    assert manifest["backup_date"] == "2026-11-30"
    assert manifest["database"] == "nightscout"
    assert manifest["created_utc"] == "2026-11-30T22:05:00Z"
    assert re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"])
    assert "result: PASS" in render_result(result)
    assert "entries: 288" in render_result(result)


def test_the_dump_runs_inside_the_mongo_container_with_no_client_on_the_host(tmp_path):
    fake = FakeMongo()
    run(fake, tmp_path / "backups")

    assert len(fake.dumps) == 1
    dump = fake.dumps[0]
    assert dump[dump.index("-p") + 2] == "exec"
    assert "mongo" in dump
    assert "--gzip --archive" in dump[-1]
    assert "--db nightscout" in dump[-1]
    # never a host-side mongodump with a connection string and a credential
    assert dump[0] == "docker"


def test_the_artifact_is_private_to_the_owner(tmp_path):
    root = tmp_path / "backups"
    run(FakeMongo(), root)

    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "2026-11-30").stat().st_mode & 0o777 == 0o700
    assert (root / "2026-11-30" / ARCHIVE_NAME).stat().st_mode & 0o777 == 0o600
    assert (root / "2026-11-30" / MANIFEST_NAME).stat().st_mode & 0o777 == 0o600


def test_a_second_run_on_the_same_day_replaces_rather_than_multiplies(tmp_path):
    root = tmp_path / "backups"
    run(FakeMongo(), root)
    run(FakeMongo(counts={"entries": 300, "treatments": 5}), root)

    dated = sorted(path.name for path in root.iterdir() if backup.DATE_RE.match(path.name))
    assert dated == ["2026-11-30"]
    assert manifest_of(root)["entries"] == 300
    assert not list(root.rglob("*.partial*"))


# --- the failures that must not pass ---------------------------------------


def test_a_failed_mongodump_leaves_no_artifact_and_prunes_nothing(tmp_path):
    root = tmp_path / "backups"
    seed(root, "2026-11-01", "2026-11-02", "2026-11-03")
    fake = FakeMongo(dump_returncode=1, dump_stderr="Failed: error connecting to db server")

    result = run(fake, root, retention=1)

    assert not result.ok
    assert any("mongodump failed" in problem for problem in result.problems)
    assert not (root / "2026-11-30" / ARCHIVE_NAME).exists()
    assert not (root / "2026-11-30" / MANIFEST_NAME).exists()
    assert not list(root.rglob("*.partial*"))
    # a broken night must not consume the good dumps
    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
        assert (root / day).is_dir()
    assert "result: FAIL" in render_result(result)


def test_an_empty_dump_is_a_failure(tmp_path):
    root = tmp_path / "backups"
    result = run(FakeMongo(payload=b""), root)

    assert not result.ok
    assert any("empty archive" in problem for problem in result.problems)
    assert not (root / "2026-11-30" / ARCHIVE_NAME).exists()


def test_an_error_message_in_the_archive_is_not_an_archive(tmp_path):
    root = tmp_path / "backups"
    result = run(FakeMongo(payload=b"mongodump: command not found\n"), root)

    assert not result.ok
    assert any("not gzip" in problem for problem in result.problems)
    assert not (root / "2026-11-30" / ARCHIVE_NAME).exists()


def test_an_unreadable_count_leaves_an_unverified_archive_and_says_so(tmp_path):
    root = tmp_path / "backups"
    seed(root, "2026-11-01", "2026-11-02")
    result = run(FakeMongo(count_output="noise, not a count\n"), root, retention=1)

    assert not result.ok
    assert any("unverified" in problem for problem in result.problems)
    assert (root / "2026-11-30" / ARCHIVE_NAME).exists()
    assert manifest_of(root)["entries"] is None
    # unverified is not a reason to delete the previous nights
    assert (root / "2026-11-01").is_dir()


def test_inspect_archive_refuses_a_missing_file(tmp_path):
    with pytest.raises(BackupError, match="unreadable"):
        inspect_archive(tmp_path / "absent.gz")


# --- rotation ---------------------------------------------------------------


def test_rotation_keeps_the_newest_fourteen_including_today(tmp_path):
    root = tmp_path / "backups"
    old = [f"2026-11-{day:02d}" for day in range(1, 17)]
    seed(root, *old)

    result = run(FakeMongo(), root)

    assert result.ok, render_result(result)
    assert result.detail["kept"] == 14
    assert result.detail["pruned"] == ["2026-11-01", "2026-11-02", "2026-11-03"]
    for pruned in ("2026-11-01", "2026-11-02", "2026-11-03"):
        assert not (root / pruned).exists()
    assert (root / "2026-11-30").is_dir()
    assert (root / "2026-11-04").is_dir()
    assert "pruned 3" in render_result(result)


def test_rotation_never_touches_anything_that_is_not_a_dated_backup(tmp_path):
    root = tmp_path / "backups"
    seed(root, "manual-keep", "2026-11-30-notes", "2026-11-16")
    (root / "README").write_text("not a backup\n", encoding="utf-8")
    (root / "2020-01-01").write_text("a file named like a date is not a directory\n")
    (tmp_path / "target").mkdir()
    (root / "2019-01-01").symlink_to(tmp_path / "target")

    result = run(FakeMongo(), root, retention=1)

    assert result.ok, render_result(result)
    assert result.detail["pruned"] == ["2026-11-16"]
    assert (root / "manual-keep").is_dir()
    assert (root / "2026-11-30-notes").is_dir()
    assert (root / "README").is_file()
    assert (root / "2020-01-01").is_file()
    assert (root / "2019-01-01").is_symlink()
    assert (tmp_path / "target").is_dir()


def test_rotation_keeps_only_today_at_retention_one(tmp_path):
    root = tmp_path / "backups"
    seed(root, "2026-11-01", "2026-11-02")

    result = run(FakeMongo(), root, retention=1)

    assert result.detail["kept"] == 1
    assert sorted(path.name for path in root.iterdir()) == ["2026-11-30"]


def test_rotation_refuses_a_retention_below_one(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    with pytest.raises(BackupUnavailable, match="retention"):
        rotate(root, 0, keep="2026-11-30")


# --- refusals ---------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_a_backup_root_inside_the_repository_is_refused():
    with pytest.raises(BackupUnavailable, match="inside the repository"):
        run(FakeMongo(), REPO_ROOT / "backups")


def test_the_home_directory_is_refused_as_a_backup_root():
    with pytest.raises(BackupUnavailable, match="too broad"):
        run(FakeMongo(), Path.home())


def test_no_mongo_container_is_reported_as_no_stack(tmp_path):
    with pytest.raises(BackupUnavailable, match="nothing to dump"):
        run(FakeMongo(state=None), tmp_path / "backups")


def test_a_stopped_mongo_container_is_named_rather_than_dumped(tmp_path):
    with pytest.raises(BackupUnavailable, match="exited"):
        run(FakeMongo(state="exited"), tmp_path / "backups")


def test_a_compose_ps_failure_is_no_stack_not_a_broken_backup(tmp_path):
    with pytest.raises(BackupUnavailable, match="compose ps failed"):
        run(FakeMongo(ps_returncode=1), tmp_path / "backups")


def test_an_impossible_date_is_refused(tmp_path):
    with pytest.raises(BackupUnavailable, match="YYYY-MM-DD"):
        run(FakeMongo(), tmp_path / "backups", backup_date="2026-13-40")


# --- payload discipline -----------------------------------------------------


def test_the_manifest_is_sorted_key_json_and_reproducible(tmp_path):
    first = run(FakeMongo(), tmp_path / "a")
    second = run(FakeMongo(), tmp_path / "b")

    text_a = (tmp_path / "a" / "2026-11-30" / MANIFEST_NAME).read_text(encoding="utf-8")
    text_b = (tmp_path / "b" / "2026-11-30" / MANIFEST_NAME).read_text(encoding="utf-8")
    assert text_a == text_b
    keys = list(json.loads(text_a))
    assert keys == sorted(keys)
    assert first.detail["sha256"] == second.detail["sha256"]


def test_nothing_secret_or_clocky_reaches_the_output(tmp_path):
    result = run(FakeMongo(), tmp_path / "backups")
    payload = json.dumps(result.as_json(), sort_keys=True)
    text = render_result(result)

    assert TOKEN not in payload + text
    assert DUMMY_SECRET not in payload + text
    assert result.as_json()["detail"]["bytes"] == len(GZIP_PAYLOAD)
    assert sorted(result.as_json()) == ["backup_date", "backup_root", "detail", "ok", "problems"]


# --- generalised counting ---------------------------------------------------


def test_treatments_are_counted_in_their_own_collection():
    fake = FakeMongo()
    assert count_documents(context(), "treatments", runner=fake) == 4
    assert ".treatments.countDocuments({})" in fake.calls[0][-1]


def test_an_unknown_collection_is_refused_before_it_reaches_the_shell():
    with pytest.raises(ValueError, match="cannot count"):
        count_documents(context(), "entries; db.dropDatabase()", runner=FakeMongo())


# --- CLI exit codes ---------------------------------------------------------

SECRET_TEMPLATE = (
    "API_SECRET={secret}\n"
    "GLUCOSE_READ_TOKEN={token}\n"
    "GLUCOSE_BIND_IP=127.0.0.1\n"
    "GLUCOSE_HOST=127.0.0.1\n"
    "GLUCOSE_PORT=1337\n"
)


def write_secret(tmp_path: Path) -> Path:
    path = tmp_path / "secret.env"
    path.write_text(SECRET_TEMPLATE.format(secret=DUMMY_SECRET, token=TOKEN), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture
def fake_docker_on_path(monkeypatch):
    monkeypatch.setattr(backup.shutil, "which", lambda name: "/usr/local/bin/docker")


def test_cli_passes_and_prints_json(tmp_path, capsys, monkeypatch, fake_docker_on_path):
    monkeypatch.setattr(
        backup,
        "run_backup",
        lambda context, **kwargs: run(
            FakeMongo(), kwargs.get("backup_root") or tmp_path / "backups"
        ),
    )
    root = tmp_path / "backups"
    code = main(
        [
            "--secret-env",
            str(write_secret(tmp_path)),
            "--backup-root",
            str(root),
            "--date",
            "2026-11-30",
            "--json",
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert '"ok": true' in out
    assert TOKEN not in out


def test_cli_exits_1_on_a_failed_dump(tmp_path, capsys, monkeypatch, fake_docker_on_path):
    monkeypatch.setattr(
        backup,
        "run_backup",
        lambda context, **kwargs: run(
            FakeMongo(dump_returncode=1, dump_stderr="boom"),
            kwargs.get("backup_root") or tmp_path / "backups",
            retention=kwargs.get("retention", 14),
        ),
    )
    code = main(
        ["--secret-env", str(write_secret(tmp_path)), "--backup-root", str(tmp_path / "b")]
    )

    assert code == 1
    assert "FAIL" in capsys.readouterr().out


def test_cli_exits_2_without_a_secrets_file(tmp_path, fake_docker_on_path):
    assert main(["--secret-env", str(tmp_path / "absent.env")]) == 2


def test_cli_exits_2_without_docker(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backup.shutil, "which", lambda name: None)
    assert main(["--secret-env", str(write_secret(tmp_path))]) == 2
    assert "NO STACK" in capsys.readouterr().err


def test_cli_exits_2_when_no_stack_is_running(tmp_path, monkeypatch, capsys, fake_docker_on_path):
    monkeypatch.setattr(
        backup,
        "run_backup",
        lambda context, **kwargs: run(
            FakeMongo(state=None), kwargs.get("backup_root") or tmp_path / "backups"
        ),
    )
    code = main(
        ["--secret-env", str(write_secret(tmp_path)), "--backup-root", str(tmp_path / "b")]
    )

    assert code == 2
    assert "NO STACK" in capsys.readouterr().err


# --- the wrapper, the make target and the docs ------------------------------

REPO = Path(__file__).resolve().parents[1]


def test_the_shell_wrapper_is_a_thin_python_entrypoint():
    script = (REPO / "scripts" / "backup.sh").read_text(encoding="utf-8")

    assert "set -euo pipefail" in script
    assert "glucoseledger.backup" in script
    assert 'PYTHONPATH="$REPO_ROOT/src' in script
    assert 'exec "$PY" -m glucoseledger.backup "$@"' in script
    # the wrapper must not re-implement the checks it delegates
    assert "mongodump" not in script
    assert "rm -rf" not in script


def test_make_backup_passes_the_root_and_retention():
    makefile = (REPO / "Makefile").read_text(encoding="utf-8")

    assert "bash scripts/backup.sh $(BACKUP_ARGS)" in makefile
    assert "BACKUP_ROOT ?= $(HOME)/backups/glucose" in makefile
    assert "BACKUP_RETENTION ?= 14" in makefile


def test_the_deploy_readme_documents_the_backup_and_its_retention():
    readme = (REPO / "deploy" / "README.md").read_text(encoding="utf-8")

    assert "make backup" in readme
    assert "14" in readme
    assert "nightscout.archive.gz" in readme
    assert "manifest.json" in readme


# --- the live path ----------------------------------------------------------


def _live_config() -> SecretConfig:
    try:
        return load_config()
    except ConfigError as exc:
        pytest.skip(f"skipped: no deployed stack ({exc})")
        raise AssertionError("pytest.skip must raise") from exc  # pragma: no cover


def test_the_deployed_stack_can_be_dumped(tmp_path):
    """Live but non-disruptive: one dump into a scratch root, then the artifact is gone."""
    if shutil.which("docker") is None:
        pytest.skip("skipped: no docker binary on this host")

    live = context_for(_live_config())
    try:
        result = run_backup(live, backup_root=tmp_path / "live-backups")
    except BackupUnavailable as exc:
        pytest.skip(f"skipped: no stack reachable ({exc})")
    except StackCheckError as exc:  # pragma: no cover - defensive
        pytest.skip(f"skipped: {exc}")

    assert result.ok, render_result(result)
    assert (tmp_path / "live-backups" / result.backup_date / ARCHIVE_NAME).stat().st_size > 0
