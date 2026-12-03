"""M2-T2 — the restore drill: isolation, three-way reconciliation, and cleanup.

Pinned here, with no Docker daemon involved:

* the newest backup is the one drilled, and a newest directory with no archive is a
  **failure that names the night** — not a reason to quietly drill an older dump;
* the archive must be the file the manifest describes: a swapped, truncated or corrupted
  file fails before any container starts;
* the scratch container is isolated *structurally* — ``--network none``, an in-RAM
  ``--tmpfs`` data directory, no published port, no bind mount, and the image the live
  Mongo runs;
* the verdict is a comparison of three numbers (manifest, restored, live). Every failure
  names both numbers: a short archive, a foreign archive, a live store that lost rows, and
  a restore that produced nothing are four different problems;
* the manifest is written *after* the dump, so a shortfall inside the documented tolerance
  is reported as a delta rather than as corruption;
* the scratch container is removed on every path, including a restore failure, and a
  container that survives cleanup turns the drill red.

The last test is live and skips visibly when no stack is deployed.
"""

import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from glucoseledger import drill
from glucoseledger.backup import ARCHIVE_NAME, MANIFEST_NAME
from glucoseledger.config import ConfigError, SecretConfig, load_config
from glucoseledger.drill import (
    CONTAINER_PREFIX,
    DrillUnavailable,
    container_name,
    main,
    reconcile,
    render_result,
    run_drill,
)
from glucoseledger.stackctl import Command, context_for

TOKEN = "6b" * 8
DUMMY_SECRET = "dummy-secret-for-drill-tests-not-real"
GZIP_PAYLOAD = b"\x1f\x8b\x08\x00fake-mongodump-archive-body-for-the-drill"
DAY = "2026-11-30"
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


def write_backup(
    root: Path,
    day: str = DAY,
    *,
    payload: bytes = GZIP_PAYLOAD,
    entries: int | None = 288,
    treatments: int | None = 4,
    sha256: str | None = None,
    bytes_recorded: int | None = None,
    archive: bool = True,
    manifest: bool = True,
) -> Path:
    """A backup directory shaped exactly like M2-T1 leaves it."""
    target = root / day
    target.mkdir(parents=True, exist_ok=True)
    digest = sha256 or hashlib.sha256(payload).hexdigest()
    if archive:
        (target / ARCHIVE_NAME).write_bytes(payload)
    if manifest:
        (target / MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "archive": ARCHIVE_NAME,
                    "backup_date": day,
                    "bytes": len(payload) if bytes_recorded is None else bytes_recorded,
                    "created_utc": "2026-11-30T22:05:00Z",
                    "database": "nightscout",
                    "entries": entries,
                    "sha256": digest,
                    "treatments": treatments,
                    "tool": "glucoseledger.backup",
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return target


class FakeDocker:
    """Answers compose and direct-docker argv like a host with one running stack."""

    def __init__(
        self,
        *,
        live: dict[str, int] | None = None,
        restored: dict[str, int] | None = None,
        image: str = "mongo:4.4",
        restore_returncode: int = 0,
        restore_stderr: str = "",
        run_returncode: int = 0,
        ready: bool = True,
        cleanup_returncode: int = 0,
        state: str | None = "running",
        count_outputs: dict[str, str] | None = None,
    ):
        self.live = live if live is not None else {"entries": 288, "treatments": 4}
        self.restored = restored if restored is not None else {"entries": 288, "treatments": 4}
        self.image = image
        self.restore_returncode = restore_returncode
        self.restore_stderr = restore_stderr
        self.run_returncode = run_returncode
        self.ready = ready
        self.cleanup_returncode = cleanup_returncode
        self.state = state
        self.count_outputs = count_outputs or {}
        self.calls: list[list[str]] = []
        self.streams: list[list[str]] = []

    # --- inspection used by the assertions ---------------------------------

    def direct(self, verb: str) -> list[list[str]]:
        """Every direct ``docker <verb> ...`` call (compose calls are excluded)."""
        return [
            call
            for call in self.calls
            if call[1] != "compose" and len(call) > 1 and call[1] == verb
        ]

    # --- the runner --------------------------------------------------------

    def __call__(self, argv, timeout):  # noqa: ANN001 - mirrors run_command
        call = list(argv)
        self.calls.append(call)

        if call[1] == "compose":
            subcommand = call[call.index("-p") + 2]
            if subcommand == "ps":
                rows = (
                    []
                    if self.state is None
                    else [
                        {
                            "Name": "glucose-ledger-mongo-1",
                            "Service": "mongo",
                            "State": self.state,
                        }
                    ]
                )
                return Command(tuple(call), 0, json.dumps(rows), "")
            if subcommand == "exec":
                match = COLLECTION_RE.search(call[-1])
                assert match, f"no collection in {call[-1]!r}"
                return Command(tuple(call), 0, f"{self.live[match.group(1)]}\n", "")
            raise AssertionError(f"unexpected compose subcommand {subcommand!r}")

        if call[1] == "inspect":
            return Command(tuple(call), 0, f"{self.image}\n", "")

        if call[1] == "run":
            detail = "" if self.run_returncode == 0 else "Error: name already in use"
            return Command(tuple(call), self.run_returncode, "abc123def456\n", detail)

        if call[1] == "exec":
            name = call[2]
            assert name.startswith(CONTAINER_PREFIX), f"drilled a container we do not own: {name}"
            if call[-2] == "--eval" and "ping" in call[-1]:
                return Command(tuple(call), 0, ("1\n" if self.ready else "0\n"), "")
            match = COLLECTION_RE.search(call[-1])
            assert match, f"no collection in {call[-1]!r}"
            collection = match.group(1)
            if collection in self.count_outputs:
                return Command(tuple(call), 0, self.count_outputs[collection], "")
            return Command(tuple(call), 0, f"{self.restored[collection]}\n", "")

        if call[1] == "rm":
            return Command(tuple(call), self.cleanup_returncode, "", "no such container")

        raise AssertionError(f"unexpected docker invocation {call!r}")

    def stream(self, argv, timeout, in_path):  # noqa: ANN001 - mirrors run_with_file_input
        call = list(argv)
        self.streams.append(call)
        assert in_path.is_file()
        return Command(tuple(call), self.restore_returncode, "", self.restore_stderr)


class Clock:
    """Monotonic clock that advances one second per read, so ``elapsed_s`` is pinnable."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


def run(fake: FakeDocker, root: Path, **kwargs):
    defaults = {"backup_date": DAY, "runner": fake, "stream_in": fake.stream, "clock": Clock()}
    defaults.update(kwargs)
    return run_drill(context(), backup_root=root, **defaults)


# --- the happy path ---------------------------------------------------------


def test_a_good_night_restores_and_reconciles_against_the_manifest_and_the_live_store(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)

    result = run(FakeDocker(), root)

    assert result.ok, render_result(result)
    assert result.detail["counts"]["entries"] == {
        "manifest": 288,
        "restored": 288,
        "live": 288,
        "since_dump": 0,
    }
    text = render_result(result)
    assert "entries: manifest 288, restored 288, live 288" in text
    assert "result: PASS" in text
    assert result.backup_date == DAY


def test_the_drill_uses_the_newest_night_and_names_it(tmp_path):
    root = tmp_path / "backups"
    write_backup(root, "2026-11-28")
    write_backup(root, "2026-11-29")
    write_backup(root, "2026-11-30")

    result = run(FakeDocker(), root, backup_date=None)

    assert result.ok, render_result(result)
    assert result.backup_date == "2026-11-30"


def test_rows_added_since_the_dump_are_reported_not_failed(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(
        live={"entries": 291, "treatments": 4}, restored={"entries": 288, "treatments": 4}
    )

    result = run(fake, root)

    assert result.ok, render_result(result)
    assert result.detail["counts"]["entries"]["since_dump"] == 3
    assert "3 new since the dump" in render_result(result)


def test_a_shortfall_inside_the_tolerance_is_a_delta_not_a_failure(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(restored={"entries": 287, "treatments": 4})

    result = run(fake, root)

    assert result.ok, render_result(result)
    assert result.detail["counts"]["entries"]["restored"] == 287


# --- isolation --------------------------------------------------------------


def test_the_scratch_container_has_no_network_no_port_and_no_bind_mount(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker()
    run(fake, root)

    started = fake.direct("run")
    assert len(started) == 1
    argv = started[0]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--tmpfs") + 1].startswith("/data/db:")
    assert "--rm" in argv, "a scratch container must not outlive its own run"
    for forbidden in ("-p", "--publish", "-v", "--volume", "--mount", "--network=host"):
        assert forbidden not in argv, f"scratch container must not pass {forbidden}"
    # the restore uses the image the live store runs, not a guessed tag
    assert argv[argv.index("--tmpfs") + 2] == "mongo:4.4"
    assert argv[-6:] == [
        "mongod",
        "--bind_ip",
        "127.0.0.1",
        "--port",
        "27017",
        "--quiet",
    ]


def test_the_restore_streams_the_archive_over_stdin_and_never_mounts_it(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker()
    run(fake, root)

    assert len(fake.streams) == 1
    restore = fake.streams[0]
    assert restore[:3] == ["docker", "exec", "-i"]
    assert "mongorestore" in restore
    assert "--gzip" in restore and "--archive" in restore
    assert "-v" not in restore and "--volume" not in restore
    # nothing from the backup root appears on any command line
    assert not any(str(root) in " ".join(call) for call in fake.calls)


def test_only_read_only_compose_commands_touch_the_production_stack(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker()
    run(fake, root)

    for call in fake.calls:
        if call[1] == "compose":
            assert call[call.index("-p") + 2] in {"ps", "exec"}, call


def test_the_scratch_container_only_ever_counts_a_closed_collection_set(tmp_path):
    with pytest.raises(ValueError, match="cannot count"):
        drill.count_argv("glucose-ledger-drill-20261130", "entries; db.dropDatabase()")


# --- the reconciliation that must fail --------------------------------------


def test_a_truncated_archive_fails_and_names_both_counts(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(restored={"entries": 12, "treatments": 4})

    result = run(fake, root)

    assert not result.ok
    problem = next(p for p in result.problems if p.startswith("entries:"))
    assert "restored 12" in problem and "288" in problem
    assert "result: FAIL" in render_result(result)


def test_an_archive_holding_more_than_the_manifest_recorded_is_foreign(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(restored={"entries": 400, "treatments": 4})

    result = run(fake, root)

    assert not result.ok
    assert any("did not take" in problem for problem in result.problems)


def test_a_live_store_that_lost_rows_fails_even_when_the_restore_is_complete(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(live={"entries": 250, "treatments": 4})

    result = run(fake, root)

    assert not result.ok
    assert any("lost rows" in problem for problem in result.problems)


def test_a_restore_of_nothing_is_a_failure_however_green_it_looks(tmp_path):
    root = tmp_path / "backups"
    write_backup(root, entries=0, treatments=0)
    fake = FakeDocker(
        live={"entries": 0, "treatments": 0}, restored={"entries": 0, "treatments": 0}
    )

    result = run(fake, root)

    assert not result.ok
    assert any("a restore of nothing proves nothing" in problem for problem in result.problems)


def test_a_manifest_without_an_entry_count_cannot_be_reconciled(tmp_path):
    root = tmp_path / "backups"
    write_backup(root, entries=None)
    fake = FakeDocker()

    result = run(fake, root)

    assert not result.ok
    assert any("no count" in problem for problem in result.problems)


# --- proving the artifact before anything starts ----------------------------


def test_a_swapped_archive_fails_before_a_container_is_started(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    (root / DAY / ARCHIVE_NAME).write_bytes(b"\x1f\x8b" + b"a different night" * 10)
    fake = FakeDocker()

    result = run(fake, root)

    assert not result.ok
    assert any("sha256" in problem for problem in result.problems)
    assert fake.direct("run") == []
    assert fake.streams == []


def test_an_archive_that_is_not_gzip_is_refused(tmp_path):
    root = tmp_path / "backups"
    target = write_backup(root)
    (target / ARCHIVE_NAME).write_bytes(b"mongodump: command not found\n")
    manifest = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["sha256"] = hashlib.sha256(b"mongodump: command not found\n").hexdigest()
    manifest["bytes"] = len(b"mongodump: command not found\n")
    (target / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    fake = FakeDocker()

    result = run(fake, root)

    assert not result.ok
    assert any("not gzip" in problem for problem in result.problems)
    assert fake.direct("run") == []


def test_a_newest_night_without_an_archive_fails_instead_of_drilling_an_older_dump(tmp_path):
    root = tmp_path / "backups"
    write_backup(root, "2026-11-29")
    (root / DAY).mkdir()

    result = run(FakeDocker(), root, backup_date=None)

    assert not result.ok
    assert any(DAY in problem and "not restorable" in problem for problem in result.problems)


def test_a_directory_holding_another_nights_manifest_is_refused(tmp_path):
    root = tmp_path / "backups"
    target = write_backup(root, "2026-11-29")
    manifest = json.loads((target / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["backup_date"] = "2026-11-28"
    (target / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")

    result = run(FakeDocker(), root, backup_date="2026-11-29")

    assert not result.ok
    assert any("disagree" in problem for problem in result.problems)


# --- cleanup ----------------------------------------------------------------


def test_the_scratch_container_is_removed_after_a_successful_restore(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker()

    result = run(fake, root)

    removals = fake.direct("rm")
    assert removals, "the drill never removed its scratch container"
    assert removals[-1] == ["docker", "rm", "-f", container_name(DAY)]
    assert result.detail["cleaned_up"] is True
    assert "removed" in render_result(result)


def test_the_scratch_container_is_removed_even_when_the_restore_fails(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(restore_returncode=1, restore_stderr="Failed: no archive")

    result = run(fake, root)

    assert not result.ok
    assert fake.direct("rm")[-1] == ["docker", "rm", "-f", container_name(DAY)]
    assert any("mongorestore failed" in problem for problem in result.problems)


def test_a_container_that_survives_cleanup_turns_the_drill_red(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(cleanup_returncode=1)

    result = run(fake, root)

    assert not result.ok
    assert result.detail["cleaned_up"] is False
    assert any("still on this host" in problem for problem in result.problems)
    assert "STILL PRESENT" in render_result(result)


def test_a_scratch_mongod_that_never_answers_ping_is_not_restored_into(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    fake = FakeDocker(ready=False)

    result = run(fake, root, clock=Clock(), sleep=lambda seconds: None, ready_timeout=3.0)

    assert not result.ok
    assert any("did not answer ping" in problem for problem in result.problems)
    assert fake.streams == []
    assert fake.direct("rm"), "a failed start must still be cleaned up"


# --- refusals ---------------------------------------------------------------


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_a_backup_root_inside_the_repository_is_refused():
    with pytest.raises(DrillUnavailable, match="inside the repository"):
        run(FakeDocker(), REPO_ROOT / "backups")


def test_an_absent_backup_root_is_no_drill_rather_than_a_failure(tmp_path):
    with pytest.raises(DrillUnavailable, match="no backup root"):
        run(FakeDocker(), tmp_path / "absent")


def test_an_empty_backup_root_has_nothing_to_restore(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    (root / "manual-keep").mkdir()
    with pytest.raises(DrillUnavailable, match="nothing to restore"):
        run(FakeDocker(), root, backup_date=None)


def test_no_live_mongo_is_no_stack_not_a_failed_drill(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    with pytest.raises(DrillUnavailable, match="no live store"):
        run(FakeDocker(state=None), root)


def test_a_stopped_live_mongo_is_named(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    with pytest.raises(DrillUnavailable, match="exited"):
        run(FakeDocker(state="exited"), root)


# --- payload discipline -----------------------------------------------------


def test_the_payload_is_sorted_json_and_reproducible_for_identical_inputs(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)

    a = run(FakeDocker(), root)
    b = run(FakeDocker(), root)

    text_a = json.dumps(a.as_json(), indent=2, sort_keys=True)
    text_b = json.dumps(b.as_json(), indent=2, sort_keys=True)
    assert text_a == text_b
    assert list(a.as_json()) == ["backup_date", "backup_root", "detail", "ok", "problems"]
    assert a.detail["sha256"] == hashlib.sha256(GZIP_PAYLOAD).hexdigest()


def test_nothing_secret_or_wall_clock_reaches_the_output(tmp_path):
    root = tmp_path / "backups"
    write_backup(root)
    result = run(FakeDocker(), root)
    payload = json.dumps(result.as_json(), sort_keys=True)
    text = render_result(result)

    assert TOKEN not in payload + text
    assert DUMMY_SECRET not in payload + text
    assert "2026-11-30T" not in text
    assert isinstance(result.detail["elapsed_s"], float)
    assert result.detail["elapsed_s"] > 0


def test_reconcile_returns_the_table_it_reasoned_about():
    problems, table = reconcile(
        {"entries": 10, "treatments": 1},
        {"entries": 10, "treatments": 1},
        {"entries": 12, "treatments": 1},
    )

    assert problems == []
    assert table["entries"] == {
        "manifest": 10,
        "restored": 10,
        "live": 12,
        "since_dump": 2,
    }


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
    monkeypatch.setattr(drill.shutil, "which", lambda name: "/usr/local/bin/docker")


def test_cli_passes_and_prints_json(tmp_path, capsys, monkeypatch, fake_docker_on_path):
    root = tmp_path / "backups"
    write_backup(root)
    monkeypatch.setattr(
        drill,
        "run_drill",
        lambda context, **kwargs: run(FakeDocker(), root, backup_date=kwargs.get("backup_date")),
    )

    code = main(
        ["--secret-env", str(write_secret(tmp_path)), "--backup-root", str(root), "--json"]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert '"ok": true' in out
    assert TOKEN not in out


def test_cli_exits_1_when_the_counts_do_not_reconcile(
    tmp_path, capsys, monkeypatch, fake_docker_on_path
):
    root = tmp_path / "backups"
    write_backup(root)
    monkeypatch.setattr(
        drill,
        "run_drill",
        lambda context, **kwargs: run(
            FakeDocker(restored={"entries": 3, "treatments": 1}), root
        ),
    )

    code = main(["--secret-env", str(write_secret(tmp_path)), "--backup-root", str(root)])

    assert code == 1
    assert "FAIL" in capsys.readouterr().out


def test_cli_exits_2_without_a_secrets_file(tmp_path, fake_docker_on_path):
    assert main(["--secret-env", str(tmp_path / "absent.env")]) == 2


def test_cli_exits_2_without_docker(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(drill.shutil, "which", lambda name: None)
    assert main(["--secret-env", str(write_secret(tmp_path))]) == 2
    assert "NO STACK" in capsys.readouterr().err


def test_cli_exits_2_when_there_is_no_stack(tmp_path, monkeypatch, capsys, fake_docker_on_path):
    root = tmp_path / "backups"
    write_backup(root)

    def no_stack(*args, **kwargs):
        raise drill.StackCheckError("compose ps failed: no such project")

    monkeypatch.setattr(drill, "service_states", no_stack)
    code = main(["--secret-env", str(write_secret(tmp_path)), "--backup-root", str(root)])

    assert code == 2
    assert "NO STACK" in capsys.readouterr().err


# --- the wrapper, the make target and the docs ------------------------------


REPO = Path(__file__).resolve().parents[1]


def test_the_shell_wrapper_is_a_thin_python_entrypoint():
    script = (REPO / "scripts" / "restore_drill.sh").read_text(encoding="utf-8")

    assert "set -euo pipefail" in script
    assert "glucoseledger.drill" in script
    assert 'exec "$PY" -m glucoseledger.drill "$@"' in script
    # the wrapper must not re-implement the checks it delegates
    assert "mongorestore" not in script
    assert "docker run" not in script
    assert "docker rm" not in script


def test_make_drill_passes_the_backup_root():
    makefile = (REPO / "Makefile").read_text(encoding="utf-8")

    assert "bash scripts/restore_drill.sh --backup-root $(BACKUP_ROOT)" in makefile


def test_the_deploy_readme_documents_the_drill_and_its_isolation():
    readme = (REPO / "deploy" / "README.md").read_text(encoding="utf-8")

    assert "make drill" in readme
    assert "--network none" in readme
    assert "scratch container" in readme
    assert "reconcil" in readme


def test_the_readme_records_a_measured_drill_runtime_within_the_budget():
    """M2-T4: the documented figure is a real run's, and it fits the drill's own budget."""
    readme = (REPO / "deploy" / "README.md").read_text(encoding="utf-8")
    _, sep, tail = readme.partition("## Drill runtime (M2-T4)")
    assert sep, "deploy/README.md must record the measured drill runtime (M2-T4)"
    body = tail.split("\n## ", 1)[0]

    elapsed = [
        float(value) for value in re.findall(r"elapsed:\s*([0-9]+(?:\.[0-9]+)?)\s*s", body)
    ]
    assert elapsed, "the M2-T4 section must quote the `elapsed:` line of a real drill"
    assert all(0 < value < drill.RESTORE_TIMEOUT for value in elapsed), (
        f"recorded drill time(s) {elapsed} must fit the restore budget "
        f"({drill.RESTORE_TIMEOUT:.0f} s), not merely be claimed to"
    )
    # Provenance: a figure with no host and no day is a placeholder with a decimal point.
    assert "debian2" in body
    assert re.search(r"\b20\d\d-\d\d-\d\d\b", body), (
        "the figure must record the day it was measured"
    )
    # And what it was measured on, so a 3 s number is not read as a 3-year archive.
    assert re.search(r"\b[\d,]{4,} entries\b", body), (
        "the figure must name the row count restored"
    )


# --- the live path ----------------------------------------------------------


def _live_config() -> SecretConfig:
    try:
        return load_config()
    except ConfigError as exc:
        pytest.skip(f"skipped: no deployed stack ({exc})")
        raise AssertionError("pytest.skip must raise") from exc  # pragma: no cover


def test_the_deployed_backup_can_be_restored_into_a_scratch_container(tmp_path):
    """Live: drills the real newest backup, which is a read-only operation on production."""
    if shutil.which("docker") is None:
        pytest.skip("skipped: no docker binary on this host")

    root = Path.home() / "backups" / "glucose"
    if not root.is_dir() or not any(root.glob(f"*/{ARCHIVE_NAME}")):
        pytest.skip(f"skipped: no backup to drill under {root} (run `make backup` first)")

    try:
        result = run_drill(context_for(_live_config()))
    except DrillUnavailable as exc:
        pytest.skip(f"skipped: no stack reachable ({exc})")

    assert result.ok, render_result(result)
    assert result.detail["counts"]["entries"]["restored"] > 0
