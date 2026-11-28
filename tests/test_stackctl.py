"""M1-T5 — the down/up survivability proof and the make targets that drive it.

What is pinned here, with no Docker daemon involved:

* ``down`` never passes ``-v`` and the volume is checked afterwards — the failure this
  task exists to catch is a cycle that takes the Mongo volume with it;
* the entry count after ``up`` may never be lower than before it;
* the access contract (M1-T4's 401/200 proof) is re-run on both sides of the cycle, and
  a cycle that comes back open is a failure even when the rows survived;
* an empty store proves nothing, so it is reported as a failure rather than a pass;
* every compose call carries ``--env-file`` and the pinned project name;
* the payload is timestamp-free and identical for identical inputs.

The last test is the live one: it reports the deployed stack's current state and skips
visibly when no stack is deployed. The full cycle is a measured operation
(``make stack-cycle``) because it stops the service; see `deploy/README.md`.
"""

import json
import shutil
import socket
from pathlib import Path

import pytest

from glucoseledger import stackctl
from glucoseledger.authprobe import AuthProbe
from glucoseledger.config import ConfigError, SecretConfig, load_config
from glucoseledger.stackctl import (
    Command,
    StackCheckError,
    context_for,
    entry_count,
    main,
    render_result,
    run_cycle,
    run_down,
    run_status,
    run_up,
    service_states,
)

TOKEN = "5a" * 8
DUMMY_SECRET = "dummy-secret-for-stackctl-tests-not-real"
BASE_URL = "http://127.0.0.1:1337"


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


def probe_ok() -> AuthProbe:
    return AuthProbe(
        base_url=BASE_URL,
        unauth_status=401,
        auth_status=200,
        auth_form="query-token",
        entries_seen=1,
        ok=True,
    )


def probe_open() -> AuthProbe:
    return AuthProbe(
        base_url=BASE_URL,
        unauth_status=200,
        auth_status=200,
        auth_form="query-token",
        entries_seen=3,
        ok=False,
        problems=("EXPOSED: unauthenticated GET returned 200",),
    )


def probe_dead() -> AuthProbe:
    return AuthProbe(
        base_url=BASE_URL,
        unauth_status=None,
        auth_status=None,
        auth_form=None,
        entries_seen=None,
        ok=False,
        problems=("unauthenticated GET did not connect",),
    )


class ProbeSequence:
    """A stand-in for ``probe_auth`` that answers from a scripted list."""

    def __init__(self, *results: AuthProbe):
        self.results = list(results)
        self.calls = 0

    def __call__(self, config, *, timeout=None):  # noqa: ANN001 - mirrors probe_auth
        index = min(self.calls, len(self.results) - 1)
        self.calls += 1
        return self.results[index]


class FakeDocker:
    """Records argv and answers like compose, so the checks are testable offline."""

    def __init__(
        self,
        counts: tuple[int, ...] = (7, 7),
        *,
        volume_present: bool = True,
        volume_kept_by_down: bool = True,
        up_returncode: int = 0,
        down_returncode: int = 0,
        ps_rows: tuple[dict[str, str], ...] = (),
        count_output: str | None = None,
    ):
        self.counts = list(counts)
        self.volume_present = volume_present
        self.volume_kept_by_down = volume_kept_by_down
        self.up_returncode = up_returncode
        self.down_returncode = down_returncode
        self.ps_rows = ps_rows
        self.count_output = count_output
        self.calls: list[list[str]] = []

    # --- helpers -----------------------------------------------------------

    def subcommands(self) -> list[str]:
        return [call[call.index("-p") + 2] for call in self.calls if call[1] == "compose"]

    def compose_calls(self, subcommand: str) -> list[list[str]]:
        return [
            call
            for call in self.calls
            if call[1] == "compose" and call[call.index("-p") + 2] == subcommand
        ]

    # --- the runner --------------------------------------------------------

    def __call__(self, argv, timeout):  # noqa: ANN001 - mirrors run_command
        call = list(argv)
        self.calls.append(call)

        if call[1] == "volume":
            output = call[-1] + "\n" if self.volume_present else ""
            return Command(tuple(call), 0 if self.volume_present else 1, output, "")

        subcommand = call[call.index("-p") + 2]
        if subcommand == "up":
            detail = "" if self.up_returncode == 0 else "compose up exploded"
            return Command(tuple(call), self.up_returncode, "", detail)
        if subcommand == "down":
            if not self.volume_kept_by_down:
                self.volume_present = False
            detail = "" if self.down_returncode == 0 else "compose down exploded"
            return Command(tuple(call), self.down_returncode, "", detail)
        if subcommand == "ps":
            return Command(tuple(call), 0, json.dumps(list(self.ps_rows)), "")
        if subcommand == "exec":
            if self.count_output is not None:
                return Command(tuple(call), 0, self.count_output, "")
            if not self.counts:
                raise AssertionError("more entry counts were requested than scripted")
            return Command(tuple(call), 0, f"{self.counts.pop(0)}\n", "")
        raise AssertionError(f"unexpected compose subcommand {subcommand!r}")


# --- the passing cycle ------------------------------------------------------


def test_cycle_counts_before_and_after_and_passes_when_rows_survive():
    docker = FakeDocker(counts=(7, 7))
    result = run_cycle(context(), runner=docker, probe=ProbeSequence(probe_ok(), probe_ok()))

    assert result.ok, render_result(result)
    assert result.detail["entries_before"] == 7
    assert result.detail["entries_after"] == 7
    assert result.detail["volume_survived_down"] is True
    # baseline count, down, up, count again — and no `up` before the baseline
    assert docker.subcommands() == ["exec", "down", "up", "exec"]


def test_down_never_passes_remove_volumes():
    docker = FakeDocker()
    run_cycle(context(), runner=docker, probe=ProbeSequence(probe_ok(), probe_ok()))

    down = docker.compose_calls("down")[0]
    assert "-v" not in down
    assert "--volumes" not in down


def test_every_compose_call_carries_the_env_file_and_project():
    docker = FakeDocker()
    run_cycle(context(), runner=docker, probe=ProbeSequence(probe_ok(), probe_ok()))

    for call in docker.calls:
        if call[1] != "compose":
            continue
        assert call[2] == "--env-file"
        assert call[4] == "-f"
        assert call[6] == "-p"
        assert call[7] == "glucose-ledger"


def test_cycle_reports_measured_counts_in_text_and_json():
    result = run_cycle(
        context(), runner=FakeDocker(counts=(288, 291)), probe=ProbeSequence(probe_ok(), probe_ok())
    )
    text = render_result(result)
    payload = result.as_json()

    assert "entries before -> 288" in text
    assert "after -> 291" in text
    assert payload["detail"]["entries_after"] == 291
    assert payload["action"] == "cycle"
    assert payload["ok"] is True


# --- the failures that must not pass ----------------------------------------


def test_a_cycle_that_loses_rows_fails():
    result = run_cycle(
        context(), runner=FakeDocker(counts=(288, 287)), probe=ProbeSequence(probe_ok(), probe_ok())
    )

    assert not result.ok
    assert any("fell across the cycle" in problem for problem in result.problems)
    assert "FAIL" in render_result(result)


def test_a_down_that_removes_the_volume_fails():
    docker = FakeDocker(volume_kept_by_down=False)
    result = run_cycle(context(), runner=docker, probe=ProbeSequence(probe_ok(), probe_ok()))

    assert not result.ok
    assert result.detail["volume_survived_down"] is False
    assert any("was removed" in problem for problem in result.problems)


def test_an_empty_store_is_not_a_survivability_proof():
    result = run_cycle(
        context(), runner=FakeDocker(counts=(0, 0)), probe=ProbeSequence(probe_ok(), probe_ok())
    )

    assert not result.ok
    assert any("no entries" in problem for problem in result.problems)


def test_a_stack_that_comes_back_open_fails_even_when_rows_survived():
    result = run_cycle(
        context(),
        runner=FakeDocker(counts=(7, 7)),
        probe=ProbeSequence(probe_ok(), probe_open()),
        ready_timeout=0.0,
    )

    assert not result.ok
    assert result.detail["auth_after_ok"] is False
    assert any("within" in problem for problem in result.problems)


def test_a_broken_baseline_contract_is_reported_not_hidden():
    result = run_cycle(
        context(), runner=FakeDocker(counts=(7, 7)), probe=ProbeSequence(probe_open(), probe_ok())
    )

    assert not result.ok
    assert any("baseline access contract" in problem for problem in result.problems)


def test_an_unreachable_stack_is_a_no_stack_result():
    result = run_cycle(context(), runner=FakeDocker(), probe=ProbeSequence(probe_dead()))

    assert not result.ok
    assert result.detail["reachable"] is False
    assert any("no stack reachable" in problem for problem in result.problems)


def test_a_failed_compose_up_after_the_cycle_is_reported():
    docker = FakeDocker(up_returncode=1)
    result = run_cycle(context(), runner=docker, probe=ProbeSequence(probe_ok(), probe_ok()))

    assert not result.ok
    assert any("compose up` failed" in problem for problem in result.problems)


def test_a_count_that_is_not_a_number_is_refused():
    docker = FakeDocker(count_output="DeprecationWarning: something\nnot a count\n")
    with pytest.raises(StackCheckError):
        entry_count(context(), runner=docker)


def test_the_count_is_an_explicit_count_documents_query():
    """``countDocuments()`` without a filter throws on mongo 4.4 — measured 2026-11-28."""
    docker = FakeDocker(counts=(7,))
    entry_count(context(), runner=docker)

    exec_call = docker.compose_calls("exec")[0]
    assert 'db.getSiblingDB("nightscout")' in exec_call[-1]
    assert "countDocuments({})" in exec_call[-1]


# --- up / down / status -----------------------------------------------------


def test_up_waits_for_the_access_contract_and_reports_container_state():
    docker = FakeDocker(
        ps_rows=(
            {"Name": "glucose-ledger-nightscout-1", "Service": "nightscout", "State": "running"},
        )
    )
    result = run_up(context(), runner=docker, probe=ProbeSequence(probe_ok()))

    assert result.ok, render_result(result)
    assert result.detail["auth_ok"] is True
    assert "nightscout: running" in render_result(result)
    assert docker.compose_calls("up")[0][-1] == "-d"


def test_up_fails_when_the_contract_never_comes_green():
    result = run_up(
        context(), runner=FakeDocker(), probe=ProbeSequence(probe_open()), ready_timeout=0.0
    )

    assert not result.ok
    assert any("within" in problem for problem in result.problems)


def test_down_proves_the_volume_outlived_the_containers():
    result = run_down(context(), runner=FakeDocker())

    assert result.ok, render_result(result)
    assert result.detail["volume_survived_down"] is True


def test_down_fails_loudly_when_the_volume_is_gone():
    result = run_down(context(), runner=FakeDocker(volume_kept_by_down=False))

    assert not result.ok
    assert any("no longer exists" in problem for problem in result.problems)


def test_status_of_a_stopped_stack_is_not_a_failure():
    result = run_status(context(), runner=FakeDocker(), probe=ProbeSequence(probe_dead()))

    assert result.ok
    assert result.detail["reachable"] is False
    assert "containers: none" in render_result(result)


def test_status_fails_when_the_running_store_is_open():
    result = run_status(context(), runner=FakeDocker(), probe=ProbeSequence(probe_open()))

    assert not result.ok
    assert any("EXPOSED" in problem for problem in result.problems)


def test_service_states_accepts_one_object_per_line():
    document = "\n".join(
        [
            json.dumps({"Name": "a", "Service": "mongo", "State": "running"}),
            json.dumps({"Name": "b", "Service": "nightscout", "State": "running"}),
        ]
    )
    docker = FakeDocker()

    def runner(argv, timeout):  # noqa: ANN001 - mirrors run_command
        return Command(tuple(argv), 0, document, "")

    rows = service_states(context(), runner=runner)
    assert [row["service"] for row in rows] == ["mongo", "nightscout"]
    assert len(docker.calls) == 0


# --- payload discipline -----------------------------------------------------


def test_payload_is_timestamp_and_credential_free_and_repeatable():
    first = run_cycle(
        context(), runner=FakeDocker(counts=(7, 7)), probe=ProbeSequence(probe_ok(), probe_ok())
    )
    second = run_cycle(
        context(), runner=FakeDocker(counts=(7, 7)), probe=ProbeSequence(probe_ok(), probe_ok())
    )

    first_json = json.dumps(first.as_json(), sort_keys=True)
    assert first_json == json.dumps(second.as_json(), sort_keys=True)
    assert render_result(first) == render_result(second)
    assert TOKEN not in first_json
    assert DUMMY_SECRET not in first_json
    assert sorted(first.as_json()) == ["action", "base_url", "detail", "ok", "problems", "project"]
    for key in first.as_json()["detail"]:
        assert "time" not in key
        assert "at" != key[-2:]


# --- CLI exit codes ---------------------------------------------------------

SECRET_TEMPLATE = (
    "API_SECRET={secret}\n"
    "GLUCOSE_READ_TOKEN={token}\n"
    "GLUCOSE_BIND_IP=127.0.0.1\n"
    "GLUCOSE_HOST=127.0.0.1\n"
    "GLUCOSE_PORT={port}\n"
)


def write_secret(tmp_path: Path, port: int = 1337) -> Path:
    path = tmp_path / "secret.env"
    path.write_text(
        SECRET_TEMPLATE.format(secret=DUMMY_SECRET, token=TOKEN, port=port), encoding="utf-8"
    )
    path.chmod(0o600)
    return path


@pytest.fixture
def fake_docker_on_path(monkeypatch):
    monkeypatch.setattr(stackctl.shutil, "which", lambda name: "/usr/local/bin/docker")


def test_cli_cycle_passes_and_prints_json(tmp_path, capsys, monkeypatch, fake_docker_on_path):
    monkeypatch.setattr(
        stackctl,
        "run_cycle",
        lambda context, **kwargs: run_cycle(
            context,
            runner=FakeDocker(counts=(7, 7)),
            probe=ProbeSequence(probe_ok(), probe_ok()),
        ),
    )

    assert main(["cycle", "--secret-env", str(write_secret(tmp_path)), "--json"]) == 0
    out = capsys.readouterr().out
    assert '"ok": true' in out
    assert TOKEN not in out


def test_cli_cycle_exits_1_on_a_failed_cycle(tmp_path, capsys, monkeypatch, fake_docker_on_path):
    monkeypatch.setattr(
        stackctl,
        "run_cycle",
        lambda context, **kwargs: run_cycle(
            context,
            runner=FakeDocker(counts=(7, 6)),
            probe=ProbeSequence(probe_ok(), probe_ok()),
        ),
    )

    assert main(["cycle", "--secret-env", str(write_secret(tmp_path))]) == 1
    assert "FAIL" in capsys.readouterr().out


def test_cli_cycle_exits_2_when_the_stack_is_not_running(
    tmp_path, monkeypatch, fake_docker_on_path
):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    monkeypatch.setattr(
        stackctl,
        "run_cycle",
        lambda context, **kwargs: run_cycle(
            context, runner=FakeDocker(), probe=ProbeSequence(probe_dead())
        ),
    )
    assert main(["cycle", "--secret-env", str(write_secret(tmp_path, port))]) == 2


def test_cli_exits_2_without_a_secrets_file(tmp_path, fake_docker_on_path):
    assert main(["status", "--secret-env", str(tmp_path / "absent.env")]) == 2


def test_cli_exits_2_without_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(stackctl.shutil, "which", lambda name: None)
    assert main(["status", "--secret-env", str(write_secret(tmp_path))]) == 2


# --- docs and the live stack ------------------------------------------------


def test_readme_documents_the_cycle_and_its_measured_result():
    readme = (Path(__file__).resolve().parents[1] / "deploy" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "make stack-up" in readme
    assert "make stack-down" in readme
    assert "make stack-status" in readme
    assert "make stack-cycle" in readme
    assert "restart survives" in readme
    assert "never `-v`" in readme or "never passes `-v`" in readme


def _live_config() -> SecretConfig:
    try:
        return load_config()
    except ConfigError as exc:
        pytest.skip(f"skipped: no deployed stack ({exc})")
        raise AssertionError("pytest.skip must raise") from exc  # pragma: no cover


def test_deployed_stack_status_and_volume():
    """Live but non-disruptive: the full down/up cycle is `make stack-cycle`."""
    if shutil.which("docker") is None:
        pytest.skip("skipped: no docker binary on this host")

    result = run_status(context_for(_live_config()))
    if not result.detail.get("reachable"):
        pytest.skip(f"skipped: no stack reachable at {result.base_url}")

    assert result.ok, render_result(result)
    assert result.detail["volume_present"] is True
