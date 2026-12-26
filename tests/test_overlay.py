"""M7-T3 — overlay access for off-LAN uploads: one host route, one ACL destination, no funnel.

BUILD_PLAN M7-T3, PRD F13 ("Tailscale (or WireGuard) so the phone can upload from outside
the LAN without opening a port. LAN-only ships first."). What is pinned here, each as an
independent reading of the rule:

* **The plan adds no exposure** — the bind address is the LAN IPv4 the stack already
  publishes (never ``0.0.0.0``), the advertised route is ``<bind_ip>/32`` and never a LAN
  prefix, and the join command explicitly disables SSH, tailnet DNS and exit-node
  advertisement.
* **The ACL is an allow-list of one destination** — ``tag:glucose-phone`` to
  ``<bind_ip>:<port>``. Wildcards, CIDRs, other ports, other hosts, untagged sources,
  non-``accept`` actions, non-admin tag owners, SSH rules, Funnel attributes and
  unvalidated sections (``grants``, ``nodeAttrs``) are each refused by the self-check.
* **The phone URL does not change** — the same ``http://<read-token>@<bind_ip>:<port>/api/v1``
  xDrip+ already uses on the LAN; the ACL fragment carries no secret (name and port only).
* **The probe passes only on a complete contract** — ``BackendState=Running``, a tailnet
  address, the route advertised *and* approved, no exit-node route, no Funnel, and a
  readable funnel status. Missing fields fail rather than pass.
* **The probe is unavailable, not failed, when there is no overlay** — no ``tailscale``
  binary, a failed status command, or ``NeedsLogin`` / ``Stopped`` exit ``2``. The live
  test skips visibly when the binary is absent: a probe that passes with no overlay would
  be a false green.
* **Deterministic and read-only** — byte-identical JSON twice, no clock key, no secret in
  the payload or in an error message, and no system package is installed by anything here.
* **The runbook and the Makefile are pinned by content** — ``deploy/tailscale.md`` names
  the rules (no port forward, no funnel, ``/32``, the operator hand-off), and both make
  targets exist.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from glucoseledger import overlay, store
from glucoseledger.overlay import (
    CLIENT_TAG,
    EXIT_FAIL,
    EXIT_NOT_JOINED,
    EXIT_PASS,
    HOST_TAG,
    STATE_FAIL,
    STATE_PASS,
    STATE_UNAVAILABLE,
    Command,
    OverlayError,
    build_plan,
    check_plan,
    policy_problems,
    probe_overlay,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = REPO_ROOT / "deploy"
TAILSCALE_DOC = DEPLOY / "tailscale.md"
README = DEPLOY / "README.md"
EXAMPLE_POLICY = DEPLOY / "tailscale-policy.example.json"
MAKEFILE = REPO_ROOT / "Makefile"

BIND = "192.0.2.10"
PORT = 1337
ROUTE = f"{BIND}/32"
ENDPOINT = f"{BIND}:{PORT}"

#: Composed, not a literal, so no token-shaped string sits in a tracked file (M1-T6).
TOKEN = "5a" * 8
#: 32+ characters, deliberately not hex: never mistakable for a real secret by a grep.
DUMMY_SECRET = "dummy-secret-for-overlay-tests-not-real"


# --- harness ------------------------------------------------------------------------


class FakeTailscale:
    """A scripted ``tailscale`` binary: records the argv, answers status and serve."""

    def __init__(
        self,
        *,
        status_stdout: str | None = None,
        status_returncode: int = 0,
        serve_stdout: str | None = None,
        serve_returncode: int = 0,
    ) -> None:
        self.status_stdout = status_stdout
        self.status_returncode = status_returncode
        self.serve_stdout = "{}" if serve_stdout is None else serve_stdout
        self.serve_returncode = serve_returncode
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, timeout: float) -> Command:
        argv = tuple(argv)
        self.calls.append(argv)
        if argv == ("tailscale", "status", "--json"):
            return Command(argv, self.status_returncode, self.status_stdout or "", "")
        if argv == ("tailscale", "serve", "status", "--json"):
            return Command(argv, self.serve_returncode, self.serve_stdout, "")
        raise AssertionError(f"unexpected command: {argv}")


def present(_name: str) -> str:
    return "/usr/bin/tailscale"


def absent(_name: str) -> None:
    return None


def running_payload(**self_overrides) -> dict:
    self_obj = {
        "HostName": "hermes",
        "TailscaleIPs": ["100.100.1.2"],
        "PrimaryRoutes": [ROUTE],
        "AllowedIPs": ["100.100.1.2", ROUTE],
    }
    self_obj.update(self_overrides)
    return {
        "BackendState": "Running",
        "Self": self_obj,
        "Health": [],
        "Peer": {},
    }


def status_json(payload: dict) -> str:
    return json.dumps(payload)


def probe(payload: dict | str | None, *, serve: str = "{}", which=present, **kwargs):
    runner = FakeTailscale(
        status_stdout=payload if isinstance(payload, str) else status_json(payload)
        if payload is not None
        else None,
        serve_stdout=serve,
        **kwargs,
    )
    return probe_overlay(BIND, PORT, which=which, runner=runner)


def write_secrets(tmp_path: Path, *, bind_ip: str = BIND, port: str | None = None) -> Path:
    path = tmp_path / "secret.env"
    lines = [
        f"API_SECRET={DUMMY_SECRET}",
        f"GLUCOSE_READ_TOKEN={TOKEN}",
        f"GLUCOSE_BIND_IP={bind_ip}",
    ]
    if port is not None:
        lines.append(f"GLUCOSE_PORT={port}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


# --- the plan: one host route, no new exposure ---------------------------------------


def test_plan_advertises_exactly_one_host_route_and_never_a_lan_prefix():
    plan = build_plan(BIND, PORT)

    assert plan.routes == (ROUTE,)
    assert plan.host_route == ROUTE
    assert plan.endpoint == ENDPOINT
    # a prefix wider than /32 would route the whole LAN through the phone's tunnel
    assert plan.host_route.endswith("/32")
    assert "192.0.2.0/24" not in plan.routes


def test_plan_keeps_the_lan_url_for_the_phone():
    plan = build_plan(BIND, PORT)

    assert plan.phone_api_url == f"http://<read-token>@{BIND}:{PORT}/api/v1"
    assert plan.phone_api_url.endswith("/api/v1")
    assert TOKEN not in json.dumps(plan.as_json())


def test_join_command_disables_ssh_dns_and_exit_node_and_advertises_only_the_host():
    plan = build_plan(BIND, PORT)
    argv = plan.up_argv

    assert argv[:3] == ("sudo", "tailscale", "up")
    assert f"--advertise-routes={ROUTE}" in argv
    assert "--ssh=false" in argv
    assert "--accept-dns=false" in argv
    assert "--advertise-exit-node=false" in argv
    # nothing in the command turns a control back on
    assert "--ssh" not in argv
    assert "--advertise-exit-node" not in argv
    assert all("=true" not in flag for flag in argv)
    assert all("funnel" not in flag for flag in argv)


@pytest.mark.parametrize("bad_ip", ["0.0.0.0", "127.0.0.1", "::1", "192.168.0.0/24", "", "host"])
def test_plan_refuses_an_address_that_is_not_a_lan_ipv4(bad_ip):
    with pytest.raises(OverlayError):
        build_plan(bad_ip, PORT)


@pytest.mark.parametrize("bad_port", [0, -1, 70000, "1337", True])
def test_plan_refuses_a_port_outside_one_to_65535(bad_port):
    with pytest.raises(OverlayError):
        build_plan(BIND, bad_port)


def test_generated_plan_has_no_self_check_problems():
    plan = build_plan(BIND, PORT)

    assert check_plan(plan) == ()
    assert plan.as_json()["policy_problems"] == []


# --- the ACL fragment: one destination, nothing else ----------------------------------


def test_policy_allows_only_the_phone_tag_to_the_one_endpoint():
    policy = build_plan(BIND, PORT).policy

    assert policy["acls"] == [
        {"action": "accept", "src": [CLIENT_TAG], "dst": [ENDPOINT]}
    ]
    assert policy["tagOwners"] == {
        CLIENT_TAG: ["autogroup:admin"],
        HOST_TAG: ["autogroup:admin"],
    }
    assert policy_problems(policy, endpoint=ENDPOINT) == ()


@pytest.mark.parametrize(
    "destination",
    [
        "*",
        f"{BIND}:*",
        "192.0.2.0/24:*",
        f"192.0.2.0/24:{PORT}",
        f"0.0.0.0/0:{PORT}",
        "0.0.0.0/0:*",
        "autogroup:internet:*",
        f"{BIND}:80",
        f"192.0.2.11:{PORT}",
        f"{HOST_TAG}:{PORT}",
        f"{BIND}/32:{PORT}",
    ],
)
def test_policy_refuses_any_destination_broader_than_the_one_endpoint(destination):
    policy = {
        "tagOwners": {CLIENT_TAG: ["autogroup:admin"], HOST_TAG: ["autogroup:admin"]},
        "acls": [{"action": "accept", "src": [CLIENT_TAG], "dst": [destination]}],
    }

    problems = policy_problems(policy, endpoint=ENDPOINT)

    assert any(problem.startswith("acl_destination_not_exact") for problem in problems)
    assert not any(
        problem.startswith("acl_destination_not_exact")
        for problem in policy_problems(
            build_plan(BIND, PORT).policy, endpoint=ENDPOINT
        )
    )


def test_policy_refuses_a_destination_list_that_adds_a_second_target():
    policy = build_plan(BIND, PORT).policy
    widened = json.loads(json.dumps(policy))
    widened["acls"][0]["dst"].append("192.0.2.0/24:*")

    problems = policy_problems(widened, endpoint=ENDPOINT)

    assert any("192.0.2.0/24:*" in problem for problem in problems)


@pytest.mark.parametrize("source", ["*", "autogroup:member", "autogroup:internet", HOST_TAG])
def test_policy_refuses_a_source_that_is_not_the_phone_tag(source):
    policy = build_plan(BIND, PORT).policy
    policy["acls"][0]["src"] = [source]

    problems = policy_problems(policy, endpoint=ENDPOINT)

    assert "acl_source_not_client_tag:0" in problems


def test_policy_refuses_a_non_accept_action_and_an_empty_acl_list():
    policy = build_plan(BIND, PORT).policy
    policy["acls"][0]["action"] = "deny"

    assert "acl_action_not_accept:0" in policy_problems(policy, endpoint=ENDPOINT)

    empty = build_plan(BIND, PORT).policy
    empty["acls"] = []
    assert "no_acl_entries" in policy_problems(empty, endpoint=ENDPOINT)


@pytest.mark.parametrize("section", ["grants", "ssh", "nodeAttrs", "postures", "tests"])
def test_policy_refuses_a_section_the_validator_does_not_read(section):
    policy = build_plan(BIND, PORT).policy
    policy[section] = [] if section != "nodeAttrs" else [{"target": ["*"], "attr": ["funnel"]}]

    problems = policy_problems(policy, endpoint=ENDPOINT)

    assert f"unexpected_section:{section}" in problems


def test_policy_refuses_missing_or_wildcard_tag_owners():
    policy = build_plan(BIND, PORT).policy
    policy["tagOwners"][CLIENT_TAG] = ["*"]

    assert f"tag_owner_not_admin:{CLIENT_TAG}" in policy_problems(policy, endpoint=ENDPOINT)

    del policy["tagOwners"][HOST_TAG]
    assert f"tag_owner_not_admin:{HOST_TAG}" in policy_problems(policy, endpoint=ENDPOINT)

    del policy["tagOwners"]
    assert "tag_owners_missing" in policy_problems(policy, endpoint=ENDPOINT)


def test_policy_check_is_not_vacuous_on_non_objects_and_unexpected_keys():
    assert policy_problems([], endpoint=ENDPOINT) == ("policy_not_object",)

    policy = build_plan(BIND, PORT).policy
    policy["acls"][0]["log"] = "all"
    assert "acl_unexpected_key:0:log" in policy_problems(policy, endpoint=ENDPOINT)


def test_policy_refuses_an_unknown_tag_owner_key():
    policy = build_plan(BIND, PORT).policy
    policy["tagOwners"] = {**policy["tagOwners"], "funnel": ["autogroup:admin"]}

    problems = policy_problems(policy, endpoint=ENDPOINT)

    assert "tag_owner_unexpected:funnel" in problems
    assert "tag_owner_not_admin:" not in " ".join(problems)


def test_plan_check_refuses_a_policy_that_mentions_funnel():
    plan = build_plan(BIND, PORT)
    leaky = json.loads(json.dumps(plan.policy))
    # a funnel attribute smuggled in under a key the validator reads is named twice: the
    # policy check flags the unexpected tag owner, and the plan check flags the word itself
    leaky["tagOwners"]["funnel"] = ["autogroup:admin"]

    bad_plan = replace(plan, policy=leaky)
    problems = check_plan(bad_plan)

    assert "policy_mentions_funnel" in problems
    assert "tag_owner_unexpected:funnel" in problems


# --- the example policy file and the docs ---------------------------------------------


def test_example_policy_file_is_the_generator_output_for_the_documented_address():
    on_disk = json.loads(EXAMPLE_POLICY.read_text(encoding="utf-8"))

    assert on_disk == build_plan("192.0.2.10", 1337).policy
    assert policy_problems(on_disk, endpoint="192.0.2.10:1337") == ()


def test_example_policy_holds_no_secret_or_token_shape():
    text = EXAMPLE_POLICY.read_text(encoding="utf-8")

    assert "@" not in text
    assert "token" not in text.lower()
    assert "secret" not in text.lower()


def test_tailscale_runbook_pins_the_rules():
    text = TAILSCALE_DOC.read_text(encoding="utf-8")

    for needle in (
        "M7-T3",
        "no port forward",
        "<GLUCOSE_BIND_IP>/32",
        "0.0.0.0",
        "401",
        "make overlay-policy",
        "make overlay-status",
        "sudo tailscale up",
        "--advertise-exit-node=false",
        "operator hand-off",
        "Funnel",
        "not installed on debian2",
    ):
        assert needle in text, f"deploy/tailscale.md must keep: {needle!r}"
    assert "funnel" in text.lower()
    assert "tailscale-not-installed" not in text.lower()


def test_runbook_states_the_exit_codes_the_probe_returns():
    text = TAILSCALE_DOC.read_text(encoding="utf-8")

    assert "`0` pass, `1` the contract" in text
    assert "`2` the overlay is not present" in text
    assert "advertised_routes_unknown" in text


def test_readme_points_at_the_overlay_runbook_without_dropping_the_exposure_rule():
    text = README.read_text(encoding="utf-8")

    assert "deploy/tailscale.md" in text
    assert "no port forward" in text.lower()
    assert "make overlay-policy" in text and "make overlay-status" in text
    assert "M7-T3" in text


def test_makefile_exposes_the_overlay_targets():
    text = MAKEFILE.read_text(encoding="utf-8")

    assert "overlay-policy:" in text and "overlay-status:" in text
    assert "glucoseledger.overlay policy" in text
    assert "glucoseledger.overlay status" in text
    phony = text.split(".PHONY:", 1)[1].split("\n", 1)[0]
    assert "overlay-policy" in phony and "overlay-status" in phony


# --- the probe: pass only when the whole contract holds -------------------------------


def test_probe_passes_on_running_node_with_route_advertised_and_approved():
    runner = FakeTailscale(status_stdout=status_json(running_payload()))

    status = probe_overlay(BIND, PORT, which=present, runner=runner)

    assert status.state == STATE_PASS and status.ok
    assert status.problems == ()
    assert status.required_route == ROUTE
    assert status.advertised_routes == (ROUTE,)
    assert status.approved_routes == ("100.100.1.2", ROUTE)
    assert status.funnel is False
    assert [call[0] for call in runner.calls] == ["tailscale", "tailscale"]
    # read-only: status and serve status only, never `up`, `down` or `funnel`
    assert all(call[2] != "up" for call in runner.calls)
    assert all("funnel" not in " ".join(call) for call in runner.calls)


def test_probe_fails_when_the_route_is_not_advertised():
    payload = running_payload(PrimaryRoutes=[], AllowedIPs=["100.100.1.2"])

    status = probe(payload)

    assert status.state == STATE_FAIL
    assert "route_not_advertised" in status.problems
    assert "route_not_approved" in status.problems


def test_probe_fails_when_the_route_is_advertised_but_not_approved():
    payload = running_payload(AllowedIPs=["100.100.1.2"])

    status = probe(payload)

    assert status.state == STATE_FAIL
    assert status.problems == ("route_not_approved",)


def test_probe_fails_when_the_advertised_field_is_missing():
    payload = running_payload()
    del payload["Self"]["PrimaryRoutes"]

    status = probe(payload)

    assert status.state == STATE_FAIL
    assert "advertised_routes_unknown" in status.problems
    assert "route_not_advertised" not in status.problems


def test_probe_fails_when_a_lan_prefix_is_advertised_instead_of_the_host_route():
    payload = running_payload(
        PrimaryRoutes=["192.0.2.0/24"], AllowedIPs=["100.100.1.2", "192.0.2.0/24"]
    )

    status = probe(payload)

    assert status.state == STATE_FAIL
    assert status.problems == ("route_not_advertised", "route_not_approved")


@pytest.mark.parametrize("exit_route", ["0.0.0.0/0", "::/0"])
def test_probe_fails_when_an_exit_node_route_is_advertised(exit_route):
    payload = running_payload(
        PrimaryRoutes=[ROUTE, exit_route], AllowedIPs=["100.100.1.2", ROUTE]
    )

    status = probe(payload)

    assert status.state == STATE_FAIL
    assert status.problems == ("exit_node_advertised",)


def test_probe_fails_when_the_route_is_the_only_address_and_none_is_a_tailnet_ip():
    status = probe(running_payload(TailscaleIPs=[]))

    assert status.state == STATE_FAIL
    assert "no_tailnet_address" in status.problems


def test_probe_fails_when_funnel_is_enabled():
    serve = json.dumps({"AllowFunnel": {"hermes.tail1234.ts.net:443": True}})

    status = probe(running_payload(), serve=serve)

    assert status.state == STATE_FAIL
    assert status.funnel is True
    assert status.problems == ("funnel_enabled",)


def test_probe_fails_when_the_funnel_state_cannot_be_read():
    for serve_stdout, serve_rc in (
        ("not json", 0),
        ("", 1),
        (json.dumps({"AllowFunnel": "yes"}), 0),
        (json.dumps([1, 2]), 0),
    ):
        runner = FakeTailscale(
            status_stdout=status_json(running_payload()),
            serve_stdout=serve_stdout,
            serve_returncode=serve_rc,
        )
        status = probe_overlay(BIND, PORT, which=present, runner=runner)
        assert status.state == STATE_FAIL, serve_stdout
        assert "funnel_status_unavailable" in status.problems
        assert status.funnel is None


def test_probe_treats_no_serve_status_output_as_no_funnel():
    status = probe(running_payload(), serve="")

    assert status.state == STATE_PASS
    assert status.funnel is False


def test_probe_reports_health_warnings_without_failing_on_them():
    payload = running_payload()
    payload["Health"] = ["Some warning from the daemon"]

    status = probe(payload)

    assert status.state == STATE_PASS
    assert status.health == ("Some warning from the daemon",)


# --- the probe: unavailable is not a failure ------------------------------------------


def test_probe_is_unavailable_when_tailscale_is_not_installed():
    status = probe_overlay(BIND, PORT, which=absent, runner=FakeTailscale())

    assert status.installed is False
    assert status.state == STATE_UNAVAILABLE
    assert status.problems == ("tailscale_not_installed",)
    assert status.funnel is None
    assert status.ok is False


@pytest.mark.parametrize("backend", ["NeedsLogin", "Stopped", "NoState", "Starting"])
def test_probe_is_unavailable_when_the_backend_is_not_running(backend):
    payload = running_payload()
    payload["BackendState"] = backend

    status = probe(payload)

    assert status.installed is True
    assert status.state == STATE_UNAVAILABLE
    assert status.problems == (f"backend_not_running:{backend}",)


def test_probe_is_unavailable_when_the_status_command_fails_or_prints_non_json():
    for stdout, rc, problem in (
        ("", 1, "status_command_failed"),
        ("failed to connect to local tailscaled", 1, "status_command_failed"),
        ("<html>", 0, "status_not_json"),
        ("[1, 2]", 0, "status_not_object"),
    ):
        runner = FakeTailscale(status_stdout=stdout, status_returncode=rc)
        status = probe_overlay(BIND, PORT, which=present, runner=runner)
        assert status.state == STATE_UNAVAILABLE, stdout
        assert status.problems == (problem,)


# --- CLI and rendering ----------------------------------------------------------------


def test_cli_policy_renders_from_explicit_bind_and_port_without_a_secrets_file(capsys):
    code = overlay.main(["policy", "--bind-ip", BIND, "--port", str(PORT)])

    assert code == EXIT_PASS
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "overlay_policy"
    assert payload["protocol"] == "tailscale"
    assert payload["bind_ip"] == BIND and payload["port"] == PORT
    assert payload["host_route"] == ROUTE
    assert payload["routes"] == [ROUTE]
    assert payload["endpoint"] == ENDPOINT
    assert payload["policy_problems"] == []
    assert payload["tailscale_up"] == list(build_plan(BIND, PORT).up_argv)
    assert payload["phone_api_url"] == f"http://<read-token>@{BIND}:{PORT}/api/v1"
    assert payload["code_version"] == store.CODE_VERSION


def test_cli_policy_reads_bind_and_port_from_the_secrets_file_and_never_echoes_a_secret(
    tmp_path, capsys
):
    secrets = write_secrets(tmp_path, port="1400")

    code = overlay.main(["policy", "--secret-env", str(secrets)])

    assert code == EXIT_PASS
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["bind_ip"] == BIND and payload["port"] == 1400
    assert payload["endpoint"] == f"{BIND}:1400"
    assert TOKEN not in out
    assert DUMMY_SECRET not in out


def test_cli_policy_text_is_readable_and_names_the_route_the_command_and_the_acl(capsys):
    assert overlay.main(["policy", "--bind-ip", BIND, "--port", str(PORT), "--format", "text"]) == 0

    text = capsys.readouterr().out
    assert f"advertise: {ROUTE}" in text
    assert "sudo tailscale up --advertise-routes=192.0.2.10/32 --ssh=false" in text
    assert "no port forward, no funnel" in text
    assert '"dst"' in text and ENDPOINT in text
    assert "policy self-check: PASS" in text
    assert "policy self-check: FAIL" not in text


def test_cli_policy_refuses_a_bad_bind_ip_with_a_message_and_no_traceback(capsys):
    code = overlay.main(["policy", "--bind-ip", "0.0.0.0", "--port", str(PORT)])

    captured = capsys.readouterr()
    assert code == EXIT_NOT_JOINED
    assert captured.out == ""
    assert "never 0.0.0.0" in captured.err
    assert "Traceback" not in captured.err


def test_cli_policy_names_a_missing_secrets_file_and_writes_no_json(tmp_path, capsys):
    missing = tmp_path / "absent.env"

    code = overlay.main(["policy", "--secret-env", str(missing)])

    captured = capsys.readouterr()
    assert code == EXIT_NOT_JOINED
    assert captured.out == ""
    assert "no secrets file" in captured.err
    assert str(missing) in captured.err


def test_cli_policy_json_is_byte_identical_twice_and_carries_no_clock(capsys):
    args = ["policy", "--bind-ip", BIND, "--port", str(PORT)]

    assert overlay.main(args) == 0
    first = capsys.readouterr().out
    assert overlay.main(args) == 0
    second = capsys.readouterr().out

    assert first == second
    payload = json.loads(first)
    assert not {"now", "generated_at", "reported_at", "timestamp", "run_at"} & set(payload)


def _cli_with_status(monkeypatch, status: overlay.OverlayStatus) -> None:
    monkeypatch.setattr(overlay, "probe_overlay", lambda bind_ip, port: status)


def test_cli_status_maps_each_state_to_its_exit_code(monkeypatch, capsys):
    passing = probe(running_payload())
    failing = probe(running_payload(AllowedIPs=["100.100.1.2"]))
    absent_status = probe_overlay(BIND, PORT, which=absent, runner=FakeTailscale())

    for status, expected in (
        (passing, EXIT_PASS),
        (failing, EXIT_FAIL),
        (absent_status, EXIT_NOT_JOINED),
    ):
        _cli_with_status(monkeypatch, status)
        code = overlay.main(["status", "--bind-ip", BIND, "--port", str(PORT)])
        payload = json.loads(capsys.readouterr().out)
        assert code == expected
        assert payload["action"] == "overlay_status"
        assert payload["state"] == status.state
        assert payload["bind_ip"] == BIND and payload["port"] == PORT
        assert payload["code_version"] == store.CODE_VERSION


def test_cli_status_text_renders_pass_fail_and_not_joined(monkeypatch, capsys):
    _cli_with_status(monkeypatch, probe(running_payload()))
    assert overlay.main(["status", "--bind-ip", BIND, "--port", str(PORT), "--format", "text"]) == 0
    text = capsys.readouterr().out
    assert f"overlay status (tailscale) — route {ROUTE}" in text
    assert f"advertised routes: {ROUTE}" in text
    assert "funnel: off" in text
    assert "result: PASS" in text

    _cli_with_status(monkeypatch, probe(running_payload(AllowedIPs=["100.100.1.2"])))
    assert overlay.main(["status", "--bind-ip", BIND, "--port", str(PORT), "--format", "text"]) == 1
    text = capsys.readouterr().out
    assert "result: FAIL — route_not_approved" in text

    _cli_with_status(
        monkeypatch, probe_overlay(BIND, PORT, which=absent, runner=FakeTailscale())
    )
    assert (
        overlay.main(["status", "--bind-ip", BIND, "--port", str(PORT), "--format", "text"]) == 2
    )
    text = capsys.readouterr().out
    assert "installed: no" in text
    assert "result: NOT JOINED (tailscale_not_installed)" in text
    assert "deploy/tailscale.md" in text


def test_cli_status_json_is_byte_identical_twice(monkeypatch, capsys):
    _cli_with_status(monkeypatch, probe(running_payload()))
    args = ["status", "--bind-ip", BIND, "--port", str(PORT)]

    assert overlay.main(args) == 0
    first = capsys.readouterr().out
    assert overlay.main(args) == 0
    second = capsys.readouterr().out

    assert first == second
    payload = json.loads(first)
    assert payload["required_route"] == ROUTE
    assert payload["funnel"] is False
    assert not {"now", "generated_at", "reported_at", "timestamp", "run_at"} & set(payload)


def test_cli_status_refuses_a_bad_port_without_a_traceback(capsys):
    code = overlay.main(["status", "--bind-ip", BIND, "--port", "0"])

    captured = capsys.readouterr()
    assert code == EXIT_NOT_JOINED
    assert captured.out == ""
    assert "port must be an integer 1-65535" in captured.err
    assert "Traceback" not in captured.err


# --- the real host --------------------------------------------------------------------


def test_live_probe_reads_this_hosts_overlay_state_or_skips_visibly():
    if shutil.which("tailscale") is None:
        pytest.skip(
            "skipped: no tailscale binary on this host — the probe is exercised on its "
            "not-installed path here (exit 2); join the host per deploy/tailscale.md and "
            "re-run make overlay-status"
        )

    status = probe_overlay(BIND, PORT)

    assert status.installed is True
    assert status.state in {STATE_PASS, STATE_FAIL, STATE_UNAVAILABLE}
    if status.state != STATE_PASS:
        assert status.problems, "a non-passing probe must name why"
