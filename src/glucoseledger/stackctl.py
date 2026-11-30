"""Operate the deployed stack and prove a down/up cycle loses nothing.

BUILD_PLAN M1-T5, PRD milestone M1 exit criterion: *"restart survives
``docker compose down/up``"*. Two things have to hold after the cycle, and both are
measured rather than assumed:

1. **the data is still there** — the Mongo volume is not removed by ``down`` and the
   entry count after ``up`` is never lower than the count before it;
2. **the access contract is unchanged** — an anonymous read still answers 401 and the
   read token still answers 200 (the M1-T4 probe, re-run on both sides of the cycle).

The `up`/`down`/`status` subcommands are the make targets from the build plan. They
pass ``--env-file`` explicitly, because a bare ``docker compose up`` in ``deploy/``
would fail on the two required variables and a half-configured render is worse than a
loud failure.

``down`` never passes ``-v``. A named volume outlives the containers by design; the
whole point of this task is to notice the day someone adds that flag.

The command output carries no timestamp and no secret: it reports counts, a volume
name, and PASS/FAIL. The readiness poll below necessarily sleeps, but it produces no
metric and no rendered timestamp, so the determinism invariant over metrics/report
payloads is untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from glucoseledger.authprobe import (
    EXIT_FAIL,
    EXIT_NO_STACK,
    EXIT_PASS,
    AuthProbe,
    probe_auth,
)
from glucoseledger.config import ConfigError, SecretConfig, load_config

__all__ = [
    "DEFAULT_DATABASE",
    "DEFAULT_PROJECT",
    "Command",
    "StackCheckError",
    "StackContext",
    "StackResult",
    "compose_argv",
    "context_for",
    "count_documents",
    "entry_count",
    "main",
    "render_result",
    "run_cycle",
    "run_down",
    "run_status",
    "run_up",
    "service_states",
    "volume_exists",
    "volume_name",
]

DEFAULT_PROJECT = "glucose-ledger"
DEFAULT_MONGO_SERVICE = "mongo"
DEFAULT_DATABASE = "nightscout"

#: The compose volume key; compose names the real volume ``<project>_<key>``.
VOLUME_KEY = "mongo_data"

#: Repo-relative compose file, overridable with ``$GLUCOSE_COMPOSE_FILE``.
DEFAULT_COMPOSE_FILE = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
ENV_COMPOSE_FILE = "GLUCOSE_COMPOSE_FILE"

COUNT_EVAL = 'print(db.getSiblingDB("{database}").{collection}.countDocuments({{}}))'

#: The only collections this code may count. Interpolated into a JS one-liner, so the
#: set is closed on purpose — a collection name is never caller-supplied free text.
COUNTABLE_COLLECTIONS = ("entries", "treatments")

#: How long `up` waits for a token read before calling the stack not-ready.
DEFAULT_READY_TIMEOUT = 120.0
READY_POLL_INTERVAL = 2.0
READY_PROBE_TIMEOUT = 5.0


class StackCheckError(Exception):
    """A stack command ran but its output cannot be used as a measurement."""


@dataclass(frozen=True)
class Command:
    """One finished subprocess, reduced to what the checks need."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""


#: A runner takes the argv and a timeout, and returns a :class:`Command`. Tests
#: substitute a fake so the contract is exercised with no Docker daemon.
Runner = Callable[[Sequence[str], float], Command]
Probe = Callable[..., AuthProbe]


@dataclass(frozen=True)
class StackContext:
    """Which deployment this invocation talks to."""

    config: SecretConfig
    compose_file: Path
    project: str = DEFAULT_PROJECT
    mongo_service: str = DEFAULT_MONGO_SERVICE
    database: str = DEFAULT_DATABASE

    @property
    def volume(self) -> str:
        return f"{self.project}_{VOLUME_KEY}"

    @property
    def base_url(self) -> str:
        return self.config.base_url


@dataclass(frozen=True)
class StackResult:
    """The outcome of one subcommand. ``problems`` is empty exactly when ``ok``."""

    action: str
    project: str
    base_url: str
    ok: bool
    problems: tuple[str, ...] = field(default=())
    detail: dict[str, object] = field(default_factory=dict)

    def as_json(self) -> dict[str, object]:
        """Fixed-key, credential-free, timestamp-free payload."""
        return {
            "action": self.action,
            "base_url": self.base_url,
            "detail": dict(self.detail),
            "ok": self.ok,
            "problems": list(self.problems),
            "project": self.project,
        }


def context_for(
    config: SecretConfig,
    *,
    compose_file: str | Path | None = None,
    project: str = DEFAULT_PROJECT,
) -> StackContext:
    """Resolve the compose file (argument, then ``$GLUCOSE_COMPOSE_FILE``, then deploy/)."""
    chosen = compose_file or os.environ.get(ENV_COMPOSE_FILE) or DEFAULT_COMPOSE_FILE
    return StackContext(config=config, compose_file=Path(chosen).expanduser(), project=project)


def run_command(argv: Sequence[str], timeout: float) -> Command:
    """Run ``argv``, capturing output and raising nothing on a non-zero exit."""
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise StackCheckError(f"cannot run {argv[0]}: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), returncode=124, stderr=f"timed out after {timeout:.0f}s")
    return Command(tuple(argv), completed.returncode, completed.stdout, completed.stderr)


def compose_argv(context: StackContext, *args: str) -> list[str]:
    """The one way this project talks to compose: pinned file, env file and project."""
    return [
        "docker",
        "compose",
        "--env-file",
        str(context.config.source_path),
        "-f",
        str(context.compose_file),
        "-p",
        context.project,
        *args,
    ]


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def count_documents(
    context: StackContext,
    collection: str,
    *,
    runner: Runner = run_command,
    timeout: float = 60.0,
) -> int:
    """Count rows in one of :data:`COUNTABLE_COLLECTIONS`, read-only, from inside the network."""
    if collection not in COUNTABLE_COLLECTIONS:
        raise ValueError(
            f"cannot count {collection!r}; allowed: {', '.join(COUNTABLE_COLLECTIONS)}"
        )
    command = compose_argv(
        context,
        "exec",
        "-T",
        context.mongo_service,
        "mongo",
        "--quiet",
        "--eval",
        COUNT_EVAL.format(database=context.database, collection=collection),
    )
    result = runner(command, timeout)
    if result.returncode != 0:
        detail = _last_line(result.stderr) or _last_line(result.stdout) or "no output"
        raise StackCheckError(f"mongo count failed (exit {result.returncode}): {detail}")
    text = _last_line(result.stdout)
    if not text.isdigit():
        raise StackCheckError(f"mongo count returned {text!r}, which is not a row count")
    return int(text)


def entry_count(
    context: StackContext, *, runner: Runner = run_command, timeout: float = 60.0
) -> int:
    """Count rows in the ``entries`` collection — the number the survivability proof uses."""
    return count_documents(context, "entries", runner=runner, timeout=timeout)


def volume_name(context: StackContext) -> str:
    """Compose's fully qualified volume name; a bare ``mongo_data`` is not the volume."""
    return context.volume


def volume_exists(
    context: StackContext, *, runner: Runner = run_command, timeout: float = 30.0
) -> bool:
    """True when the named Mongo volume still exists after the containers are gone."""
    command = ["docker", "volume", "inspect", "--format", "{{.Name}}", volume_name(context)]
    return runner(command, timeout).returncode == 0


def service_states(
    context: StackContext,
    *,
    runner: Runner = run_command,
    timeout: float = 60.0,
    all_containers: bool = False,
) -> list[dict[str, str]]:
    """Container name/service/state rows from ``compose ps``, without timestamps.

    ``all_containers`` adds ``-a``: a stopped mongo is a different answer from no mongo at
    all, and the backup job has to tell those apart before it dumps.
    """
    ps_argv = compose_argv(context, "ps", *(["-a"] if all_containers else []), "--format", "json")
    result = runner(ps_argv, timeout)
    if result.returncode != 0:
        detail = _last_line(result.stderr) or _last_line(result.stdout) or "no output"
        raise StackCheckError(f"compose ps failed (exit {result.returncode}): {detail}")

    text = result.stdout.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Older compose emits one JSON object per line instead of an array.
        parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(parsed, dict):
        parsed = [parsed]

    states: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise StackCheckError("compose ps returned a row that is not an object")
        states.append(
            {
                "name": str(item.get("Name") or item.get("name") or ""),
                "service": str(item.get("Service") or item.get("service") or ""),
                "state": str(item.get("State") or item.get("state") or ""),
            }
        )
    return states


def _wait_until_ready(
    config: SecretConfig,
    *,
    timeout: float,
    interval: float = READY_POLL_INTERVAL,
    probe: Probe = probe_auth,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, AuthProbe]:
    """Poll the full access contract until it is green or the deadline passes."""
    deadline = clock() + timeout
    while True:
        result = probe(config, timeout=READY_PROBE_TIMEOUT)
        if result.ok:
            return True, result
        if clock() >= deadline:
            return False, result
        sleep(interval)


def _compose_failure(action: str, result: Command) -> str:
    detail = _last_line(result.stderr) or _last_line(result.stdout) or "no output"
    return f"`compose {action}` failed (exit {result.returncode}): {detail}"


def run_up(
    context: StackContext,
    *,
    runner: Runner = run_command,
    probe: Probe = probe_auth,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
) -> StackResult:
    """Bring the stack up, wait for the documented access contract, report."""
    started = runner(compose_argv(context, "up", "-d"), 300.0)
    if started.returncode != 0:
        return StackResult(
            "up", context.project, context.base_url, False, (_compose_failure("up", started),)
        )

    ready, auth = _wait_until_ready(context.config, timeout=ready_timeout, probe=probe)
    problems: list[str] = []
    if not ready:
        problems.append(
            f"stack did not answer the access contract within {ready_timeout:.0f}s of `compose up`"
        )
        problems.extend(auth.problems)

    return StackResult(
        "up",
        context.project,
        context.base_url,
        not problems,
        tuple(problems),
        {"containers": service_states(context, runner=runner), "auth_ok": auth.ok},
    )


def run_down(
    context: StackContext, *, runner: Runner = run_command
) -> StackResult:
    """Stop and remove the containers, then prove the data volume was not removed."""
    stopped = runner(compose_argv(context, "down"), 120.0)
    if stopped.returncode != 0:
        return StackResult(
            "down", context.project, context.base_url, False, (_compose_failure("down", stopped),)
        )

    survived = volume_exists(context, runner=runner)
    problems: list[str] = []
    if not survived:
        problems.append(
            f"volume {volume_name(context)} no longer exists after `compose down` — "
            "the data would be gone; nothing may pass `-v` to down"
        )
    return StackResult(
        "down",
        context.project,
        context.base_url,
        not problems,
        tuple(problems),
        {"volume": volume_name(context), "volume_survived_down": survived},
    )


def run_status(
    context: StackContext, *, runner: Runner = run_command, probe: Probe = probe_auth
) -> StackResult:
    """Show container state, the volume, and the current access contract.

    A stopped stack is a legitimate status, not a failure: exit is green unless the
    stack answers and its access contract is wrong. ``reachable`` says which it was.
    """
    containers = service_states(context, runner=runner)
    survived = volume_exists(context, runner=runner)
    auth = probe(context.config)

    problems: list[str] = []
    if auth.reachable and not auth.ok:
        problems.extend(auth.problems)
    if not survived:
        problems.append(f"volume {volume_name(context)} is missing — data is not on disk")

    return StackResult(
        "status",
        context.project,
        context.base_url,
        not problems,
        tuple(problems),
        {
            "containers": containers,
            "reachable": auth.reachable,
            "auth_ok": auth.ok,
            "volume": volume_name(context),
            "volume_present": survived,
        },
    )


def run_cycle(
    context: StackContext,
    *,
    runner: Runner = run_command,
    probe: Probe = probe_auth,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
) -> StackResult:
    """The M1-T5 proof: count, down, up, count again, and re-prove the auth contract.

    Starts from a running, populated stack. A baseline that is unreachable is reported
    as ``no stack`` rather than as a failed cycle — there is nothing to prove against.
    """
    before_probe = probe(context.config)
    if not before_probe.reachable:
        return StackResult(
            "cycle",
            context.project,
            context.base_url,
            False,
            (f"no stack reachable at {context.base_url}; start it with `make stack-up` first",),
            {"reachable": False},
        )

    problems: list[str] = []
    if not before_probe.ok:
        problems.append(
            "baseline access contract is not green, so survival cannot be shown: "
            + "; ".join(before_probe.problems)
        )

    try:
        before = entry_count(context, runner=runner)
    except StackCheckError as exc:
        return StackResult(
            "cycle", context.project, context.base_url, False,
            (*problems, str(exc)), {"reachable": True},
        )
    if before == 0:
        problems.append(
            "the store holds no entries; a down/up cycle would prove nothing about data"
        )

    down = runner(compose_argv(context, "down"), 120.0)
    if down.returncode != 0:
        problems.append(_compose_failure("down", down))

    survived = volume_exists(context, runner=runner)
    if not survived:
        problems.append(f"volume {volume_name(context)} was removed by `compose down`")

    up = runner(compose_argv(context, "up", "-d"), 300.0)
    ready = False
    after_probe: AuthProbe | None = None
    if up.returncode != 0:
        problems.append(_compose_failure("up", up))
    else:
        ready, after_probe = _wait_until_ready(
            context.config, timeout=ready_timeout, probe=probe
        )
        if not ready:
            problems.append(
                f"stack did not answer the access contract within {ready_timeout:.0f}s "
                "after the cycle"
            )
            problems.extend(after_probe.problems)

    after: int | None = None
    if ready:
        try:
            after = entry_count(context, runner=runner)
        except StackCheckError as exc:
            problems.append(str(exc))

    if after is not None and after < before:
        problems.append(
            f"entry count fell across the cycle: {before} before, {after} after — rows were lost"
        )

    return StackResult(
        "cycle",
        context.project,
        context.base_url,
        not problems,
        tuple(problems),
        {
            "auth_before_ok": before_probe.ok,
            "auth_after_ok": None if after_probe is None else after_probe.ok,
            "entries_before": before,
            "entries_after": after,
            "reachable": True,
            "ready_after_up": ready,
            "volume": volume_name(context),
            "volume_survived_down": survived,
        },
    )


def render_result(result: StackResult) -> str:
    """Deterministic text; no credential, no timestamp, no per-container startup times."""
    lines = [f"stack {result.action}: {result.base_url} (project {result.project})"]
    detail = result.detail

    if "containers" in detail:
        containers = detail["containers"]
        if isinstance(containers, list) and containers:
            for row in containers:
                lines.append(f"  {row.get('service') or row.get('name')}: {row.get('state')}")
        else:
            lines.append("  containers: none")
    if "volume" in detail:
        presence = detail.get("volume_survived_down", detail.get("volume_present"))
        state = "present" if presence else "MISSING"
        lines.append(f"  volume {detail['volume']}: {state}")
    if "reachable" in detail:
        lines.append(f"  reachable: {'yes' if detail['reachable'] else 'no'}")
    if "auth_ok" in detail:
        lines.append(f"  auth now: {'PASS' if detail['auth_ok'] else 'FAIL'}")
    if "auth_before_ok" in detail:
        lines.append(
            f"  auth before -> {'PASS' if detail['auth_before_ok'] else 'FAIL'}; "
            f"after -> {_after_auth(detail.get('auth_after_ok'))}"
        )
    if "entries_before" in detail:
        after = detail.get("entries_after")
        lines.append(
            f"  entries before -> {detail['entries_before']}; "
            f"after -> {'unknown' if after is None else after}"
        )

    lines.append(f"  result: {'PASS' if result.ok else 'FAIL'}")
    lines.extend(f"  FAIL: {problem}" for problem in result.problems)
    return "\n".join(lines)


def _after_auth(value: object) -> str:
    if value is None:
        return "not checked"
    return "PASS" if value else "FAIL"


def main(argv: list[str] | None = None) -> int:
    """``python -m glucoseledger.stackctl <action>``: 0 pass, 1 wrong, 2 no stack/config."""
    parser = argparse.ArgumentParser(
        prog="glucoseledger.stackctl",
        description=(
            "Bring the Nightscout stack up or down, show its status, or prove a "
            "down/up cycle keeps the data and the access contract. "
            "Exit 0 pass, 1 failure, 2 no stack or no config."
        ),
    )
    parser.add_argument("action", choices=("up", "down", "status", "cycle"))
    parser.add_argument(
        "--secret-env",
        type=Path,
        default=None,
        help="secrets file to load (default: $GLUCOSE_SECRET_ENV, then ~/glucose/secret.env)",
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=None,
        help="compose file to drive (default: $GLUCOSE_COMPOSE_FILE, then deploy/)",
    )
    parser.add_argument("--project", default=DEFAULT_PROJECT, help="compose project name")
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT,
        help="seconds to wait for the stack's access contract after `up`",
    )
    parser.add_argument("--json", action="store_true", help="print the JSON payload instead")
    args = parser.parse_args(argv)

    if shutil.which("docker") is None:
        print("stack: NO STACK — docker binary not found on this host", file=sys.stderr)
        return EXIT_NO_STACK

    try:
        config = load_config(args.secret_env)
    except ConfigError as exc:
        print(f"stack: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    context = context_for(config, compose_file=args.compose_file, project=args.project)

    try:
        if args.action == "up":
            result = run_up(context, ready_timeout=args.ready_timeout)
        elif args.action == "down":
            result = run_down(context)
        elif args.action == "status":
            result = run_status(context)
        else:
            result = run_cycle(context, ready_timeout=args.ready_timeout)
    except StackCheckError as exc:
        print(f"stack {args.action}: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    if args.json:
        print(json.dumps(result.as_json(), indent=2, sort_keys=True))
    else:
        print(render_result(result))

    if result.ok:
        return EXIT_PASS
    if result.detail.get("reachable") is False:
        return EXIT_NO_STACK
    return EXIT_FAIL


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    sys.exit(main())
