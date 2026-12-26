"""M7-T3 — overlay access for off-LAN uploads (Tailscale subnet router, one-host ACL).

BUILD_PLAN M7-T3, PRD F13: *"Tailscale (or WireGuard) so the phone can upload from outside
the LAN without opening a port. LAN-only ships first."* The stack's exposure model
(deploy/README.md) does not move a millimetre to make that true:

* **The only listener is still ``${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}``** — the LAN IPv4 the
  compose file publishes. No second bind, no all-interfaces address, no port forward, no
  TLS terminator. The config loader already refuses ``0.0.0.0``; this module never proposes
  a bind to replace it.
* **The server joins the tailnet as a subnet router advertising exactly one host route,
  ``<bind_ip>/32``** — not the LAN prefix. A phone that is lost or wiped therefore cannot
  reach the printer, the NAS or anything else in the house; it can reach one address and
  one port through the tunnel.
* **The tailnet ACL is an allow-list of one destination** — ``src: tag:glucose-phone`` to
  ``dst: <bind_ip>:<port>``. Every other destination is denied by omission, so the policy
  fragment this module renders has no wildcard, no CIDR, no ``autogroup:internet`` and no
  SSH rule.
* **Funnel and exit-node advertisement are forbidden.** Funnel publishes a service to the
  public internet, which is the one thing the exposure model exists to prevent; an exit
  node turns a home server into a route for third-party traffic. The join command disables
  both explicitly and ``probe_overlay`` fails the host if either is on.
* **The phone's xDrip+ URL does not change**: it dials the same
  ``http://<read-token>@<bind_ip>:<port>/api/v1`` it uses at home, because the tailnet
  routes that same LAN address over the tunnel. Nothing in the Nightscout config changes.

Two artifacts, both deterministic and credential-free:

* ``make overlay-policy`` — the tailnet policy fragment (``tagOwners`` + one ``acls`` rule)
  and the exact ``sudo tailscale up ...`` command derived from the deployed bind address
  and port. Renders with no secrets file when ``--bind-ip``/``--port`` are given, because
  an ACL names an address and a port, never a token.
* ``make overlay-status`` — a read-only host probe over ``tailscale status --json`` and
  ``tailscale serve status --json``. Exit ``0`` pass, ``1`` the contract is broken, ``2``
  the overlay is not present on this host (binary missing, daemon stopped, or the node is
  not logged in). No mock mode: a probe that passes with no overlay would be a false green.

Installing Tailscale and logging the host in are **operator hand-offs**, not build steps:
this repo's build never installs system packages and ``tailscale up`` needs an interactive
account login. The runbook is ``deploy/tailscale.md``. The probe itself was written against
the documented ``tailscale status --json`` fields and, as of 2026-12-26, has only been
exercised on its not-installed path on debian2; re-run it after joining.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from glucoseledger import store
from glucoseledger.config import ConfigError, load_config

__all__ = [
    "CLIENT_TAG",
    "EXIT_FAIL",
    "EXIT_NOT_JOINED",
    "EXIT_PASS",
    "HOST_TAG",
    "PROTOCOL",
    "SERVE_TIMEOUT",
    "STATUS_TIMEOUT",
    "STATE_FAIL",
    "STATE_PASS",
    "STATE_UNAVAILABLE",
    "Command",
    "OverlayError",
    "OverlayPlan",
    "OverlayStatus",
    "build_plan",
    "check_plan",
    "main",
    "parse_policy",
    "policy_problems",
    "probe_overlay",
    "render_policy_text",
    "render_status_text",
]

#: The overlay protocol this repo's runbook uses. WireGuard is the named alternative in the
#: PRD; the artifacts here are Tailscale's because it needs no port forward and no key
#: exchange to reach the router.
PROTOCOL = "tailscale"

#: Tailnet tags. The phone is the only member of the client tag, so revoking access is
#: removing the tag from that one device.
CLIENT_TAG = "tag:glucose-phone"
HOST_TAG = "tag:glucose-ledger"

#: Tag ownership: the tailnet admin can assign either tag; nobody else can self-tag.
TAG_OWNER = "autogroup:admin"

#: Sections the rendered policy fragment may contain. Anything else in a policy document
#: this module is asked to validate (``grants``, ``ssh``, ``nodeAttrs``…) is reported as an
#: unexpected section rather than silently accepted — a merge into a live policy file has
#: to be a human decision.
ALLOWED_POLICY_SECTIONS = ("acls", "tagOwners")

#: Subnet-route prefixes that would make the host an internet exit node. Never advertised.
EXIT_ROUTES = ("0.0.0.0/0", "::/0")

#: Flags appended to ``tailscale up``. Each one is a control, not a preference: no SSH
#: daemon, no tailnet DNS override (the LAN resolver stays authoritative), no exit node.
UP_SAFETY_FLAGS = ("--ssh=false", "--accept-dns=false", "--advertise-exit-node=false")

#: Exit codes (shared vocabulary with authprobe/stackctl): 0 pass, 1 contract broken,
#: 2 the overlay is not present on this host.
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_NOT_JOINED = 2

STATE_PASS = "pass"
STATE_FAIL = "fail"
STATE_UNAVAILABLE = "unavailable"

STATUS_TIMEOUT = 10.0
SERVE_TIMEOUT = 10.0


class OverlayError(Exception):
    """The overlay request itself is invalid (bad address, bad port)."""


@dataclass(frozen=True)
class Command:
    """One finished subprocess, reduced to what the probe needs (as in stackctl)."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""


#: A runner takes the argv and a timeout and returns a :class:`Command`. Tests substitute a
#: fake so the probe contract is exercised with no tailscale installed.
Runner = Callable[[Sequence[str], float], Command]


def _default_runner(argv: Sequence[str], timeout: float) -> Command:
    try:
        proc = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), 124, "", "timeout")
    except OSError as exc:
        return Command(tuple(argv), 127, "", str(exc))
    return Command(tuple(argv), proc.returncode, proc.stdout, proc.stderr)


def _validate_target(bind_ip: str, port: int) -> tuple[str, int]:
    """Normalise and validate the one endpoint the overlay exposes."""
    try:
        address = ipaddress.IPv4Address(str(bind_ip))
    except ValueError:
        raise OverlayError(
            f"bind address must be a bare IPv4 address, got {bind_ip!r}"
        ) from None
    if address.is_unspecified:
        raise OverlayError(
            "bind address must be the LAN address, never 0.0.0.0 "
            "(the UI must not listen on every interface)"
        )
    if address.is_loopback or address.is_multicast or address.is_reserved:
        raise OverlayError(
            f"bind address {address} is not a LAN address a phone can route to"
        )
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise OverlayError(f"port must be an integer 1-65535, got {port!r}")
    return str(address), port


@dataclass(frozen=True)
class OverlayPlan:
    """The two artifacts for one deployment: where the tunnel points, and who may use it."""

    bind_ip: str
    port: int
    routes: tuple[str, ...]
    up_argv: tuple[str, ...]
    phone_api_url: str
    policy: dict[str, Any]
    code_version: str = store.CODE_VERSION

    @property
    def host_route(self) -> str:
        return self.routes[0]

    @property
    def endpoint(self) -> str:
        return f"{self.bind_ip}:{self.port}"

    def as_json(self) -> dict[str, Any]:
        """Fixed-key, credential-free, timestamp-free payload."""
        return {
            "action": "overlay_policy",
            "protocol": PROTOCOL,
            "bind_ip": self.bind_ip,
            "port": self.port,
            "host_route": self.host_route,
            "routes": list(self.routes),
            "endpoint": self.endpoint,
            "tailscale_up": list(self.up_argv),
            "phone_api_url": self.phone_api_url,
            "policy": self.policy,
            "policy_problems": list(check_plan(self)),
            "code_version": self.code_version,
        }


def build_plan(bind_ip: str, port: int) -> OverlayPlan:
    """Derive the overlay plan for one deployed bind address and port. Pure."""
    address, clean_port = _validate_target(bind_ip, port)
    endpoint = f"{address}:{clean_port}"
    route = f"{address}/32"
    up_argv = (
        "sudo",
        "tailscale",
        "up",
        f"--advertise-routes={route}",
        *UP_SAFETY_FLAGS,
    )
    policy: dict[str, Any] = {
        "tagOwners": {CLIENT_TAG: [TAG_OWNER], HOST_TAG: [TAG_OWNER]},
        "acls": [
            {
                "action": "accept",
                "src": [CLIENT_TAG],
                "dst": [endpoint],
            }
        ],
    }
    return OverlayPlan(
        bind_ip=address,
        port=clean_port,
        routes=(route,),
        up_argv=up_argv,
        phone_api_url=f"http://<read-token>@{address}:{clean_port}/api/v1",
        policy=policy,
    )


def parse_policy(text: str) -> dict[str, Any]:
    """Parse a policy fragment (JSON). Raises :class:`OverlayError` on anything else."""
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise OverlayError(f"policy fragment is not JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise OverlayError("policy fragment must be a JSON object")
    return payload


def policy_problems(policy: Any, *, endpoint: str) -> tuple[str, ...]:
    """Every way ``policy`` could over-expose the stack, in a fixed order.

    Empty exactly when the fragment grants ``tag:glucose-phone`` access to ``endpoint`` and
    nothing else: no wildcard destination, no CIDR, no other port, no untagged source, no
    Funnel attribute, no SSH rule, and no tag anyone but the tailnet admin can assign.
    """
    problems: list[str] = []
    if not isinstance(policy, dict):
        return ("policy_not_object",)
    for key in sorted(policy):
        if key not in ALLOWED_POLICY_SECTIONS:
            problems.append(f"unexpected_section:{key}")

    owners = policy.get("tagOwners")
    if not isinstance(owners, dict):
        problems.append("tag_owners_missing")
    else:
        for tag in (CLIENT_TAG, HOST_TAG):
            if owners.get(tag) != [TAG_OWNER]:
                problems.append(f"tag_owner_not_admin:{tag}")
        for key in sorted(owners):
            if key not in (CLIENT_TAG, HOST_TAG):
                problems.append(f"tag_owner_unexpected:{key}")

    acls = policy.get("acls")
    if not isinstance(acls, list) or not acls:
        problems.append("no_acl_entries")
        return tuple(problems)

    for index, rule in enumerate(acls):
        if not isinstance(rule, dict):
            problems.append(f"acl_not_object:{index}")
            continue
        if rule.get("action") != "accept":
            problems.append(f"acl_action_not_accept:{index}")
        for key in sorted(set(rule) - {"action", "dst", "src"}):
            problems.append(f"acl_unexpected_key:{index}:{key}")
        src = rule.get("src")
        if not isinstance(src, list) or not src or any(item != CLIENT_TAG for item in src):
            problems.append(f"acl_source_not_client_tag:{index}")
        dst = rule.get("dst")
        if not isinstance(dst, list) or not dst:
            problems.append(f"acl_destination_missing:{index}")
            continue
        for entry in dst:
            if entry != endpoint:
                problems.append(f"acl_destination_not_exact:{index}:{entry}")
    return tuple(problems)


def check_plan(plan: OverlayPlan) -> tuple[str, ...]:
    """Internal consistency of a plan: one host route, the safety flags, a clean policy."""
    problems: list[str] = []
    expected_route = f"{plan.bind_ip}/32"
    if plan.routes != (expected_route,):
        problems.append("route_not_single_host")
    expected_argv = (
        "sudo",
        "tailscale",
        "up",
        f"--advertise-routes={expected_route}",
        *UP_SAFETY_FLAGS,
    )
    if plan.up_argv != expected_argv:
        problems.append("up_command_drifted")
    policy_text = json.dumps(plan.policy, sort_keys=True).lower()
    if "funnel" in policy_text:
        problems.append("policy_mentions_funnel")
    problems.extend(policy_problems(plan.policy, endpoint=plan.endpoint))
    return tuple(problems)


@dataclass(frozen=True)
class OverlayStatus:
    """The outcome of one host probe. ``problems`` is empty exactly when ``ok``."""

    bind_ip: str
    port: int
    installed: bool
    state: str
    backend_state: str
    tailscale_ips: tuple[str, ...]
    advertised_routes: tuple[str, ...]
    approved_routes: tuple[str, ...]
    funnel: bool | None
    health: tuple[str, ...]
    problems: tuple[str, ...]
    code_version: str = store.CODE_VERSION

    @property
    def required_route(self) -> str:
        return f"{self.bind_ip}/32"

    @property
    def ok(self) -> bool:
        return self.state == STATE_PASS

    def as_json(self) -> dict[str, Any]:
        """Fixed-key, credential-free, timestamp-free payload."""
        return {
            "action": "overlay_status",
            "protocol": PROTOCOL,
            "bind_ip": self.bind_ip,
            "port": self.port,
            "installed": self.installed,
            "state": self.state,
            "backend_state": self.backend_state,
            "tailscale_ips": list(self.tailscale_ips),
            "required_route": self.required_route,
            "advertised_routes": list(self.advertised_routes),
            "approved_routes": list(self.approved_routes),
            "funnel": self.funnel,
            "health": list(self.health),
            "problems": list(self.problems),
            "code_version": self.code_version,
        }


def _unavailable(
    bind_ip: str,
    port: int,
    *,
    installed: bool,
    backend_state: str,
    problem: str,
    health: tuple[str, ...] = (),
) -> OverlayStatus:
    return OverlayStatus(
        bind_ip=bind_ip,
        port=port,
        installed=installed,
        state=STATE_UNAVAILABLE,
        backend_state=backend_state,
        tailscale_ips=(),
        advertised_routes=(),
        approved_routes=(),
        funnel=None,
        health=health,
        problems=(problem,),
    )


def _probe_funnel(runner: Runner) -> tuple[bool | None, str | None]:
    """Is Funnel publishing anything? ``(None, problem)`` when it cannot be determined."""
    cmd = runner(("tailscale", "serve", "status", "--json"), SERVE_TIMEOUT)
    if cmd.returncode != 0:
        return None, "funnel_status_unavailable"
    text = cmd.stdout.strip()
    if not text:
        # Nothing is served at all, so nothing can be funneled.
        return False, None
    try:
        payload = json.loads(text)
    except ValueError:
        return None, "funnel_status_unavailable"
    if not isinstance(payload, dict):
        return None, "funnel_status_unavailable"
    allow = payload.get("AllowFunnel")
    if allow is None:
        return False, None
    if not isinstance(allow, dict):
        return None, "funnel_status_unavailable"
    return any(bool(value) for value in allow.values()), None


def probe_overlay(
    bind_ip: str,
    port: int,
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Runner = _default_runner,
) -> OverlayStatus:
    """Read-only probe of the host's overlay state against the required single-host route.

    Reads ``tailscale status --json`` (``BackendState``, ``Self.TailscaleIPs``,
    ``Self.PrimaryRoutes``, ``Self.AllowedIPs``, ``Health``) and ``tailscale serve status
    --json`` (``AllowFunnel``). It writes nothing, reads no clock and never touches the
    secrets file.
    """
    address, clean_port = _validate_target(bind_ip, port)
    route = f"{address}/32"

    if which("tailscale") is None:
        return _unavailable(
            address,
            clean_port,
            installed=False,
            backend_state="NotInstalled",
            problem="tailscale_not_installed",
        )

    status_cmd = runner(("tailscale", "status", "--json"), STATUS_TIMEOUT)
    if status_cmd.returncode != 0:
        return _unavailable(
            address,
            clean_port,
            installed=True,
            backend_state="Unavailable",
            problem="status_command_failed",
        )
    try:
        payload = json.loads(status_cmd.stdout)
    except ValueError:
        return _unavailable(
            address,
            clean_port,
            installed=True,
            backend_state="Unavailable",
            problem="status_not_json",
        )
    if not isinstance(payload, dict):
        return _unavailable(
            address,
            clean_port,
            installed=True,
            backend_state="Unavailable",
            problem="status_not_object",
        )

    backend = str(payload.get("BackendState") or "NoState")
    health_raw = payload.get("Health") or ()
    health = tuple(str(item) for item in health_raw) if isinstance(health_raw, list) else ()
    if backend != "Running":
        return _unavailable(
            address,
            clean_port,
            installed=True,
            backend_state=backend,
            problem=f"backend_not_running:{backend}",
            health=health,
        )

    self_entry = payload.get("Self")
    self_obj: dict[str, Any] = self_entry if isinstance(self_entry, dict) else {}
    ips = _string_tuple(self_obj.get("TailscaleIPs"))
    advertised = _string_tuple(self_obj.get("PrimaryRoutes"))
    approved = _string_tuple(self_obj.get("AllowedIPs"))

    problems: list[str] = []
    if not ips:
        problems.append("no_tailnet_address")
    if "PrimaryRoutes" not in self_obj:
        problems.append("advertised_routes_unknown")
    elif route not in advertised:
        problems.append("route_not_advertised")
    if route not in approved:
        problems.append("route_not_approved")
    if any(exit in advertised for exit in EXIT_ROUTES):
        problems.append("exit_node_advertised")

    funnel, funnel_problem = _probe_funnel(runner)
    if funnel_problem is not None:
        problems.append(funnel_problem)
    if funnel:
        problems.append("funnel_enabled")

    return OverlayStatus(
        bind_ip=address,
        port=clean_port,
        installed=True,
        state=STATE_PASS if not problems else STATE_FAIL,
        backend_state=backend,
        tailscale_ips=ips,
        advertised_routes=advertised,
        approved_routes=approved,
        funnel=funnel,
        health=health,
        problems=tuple(problems),
    )


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


# --- rendering ----------------------------------------------------------------------


def render_policy_text(plan: OverlayPlan) -> str:
    """Human-readable plan: route, join command, phone URL, policy fragment."""
    problems = check_plan(plan)
    lines = [
        f"overlay policy ({PROTOCOL}) — one host route, no port forward, no funnel",
        f"  bind address: {plan.bind_ip}",
        f"  published port: {plan.port}",
        f"  advertise: {plan.host_route} (single host, not the LAN prefix)",
        f"  join: {' '.join(plan.up_argv)}",
        f"  phone URL: {plan.phone_api_url} (unchanged from the LAN URL)",
        f"  tailnet policy fragment for {plan.endpoint}:",
    ]
    fragment = json.dumps(plan.policy, indent=2, sort_keys=True)
    lines.extend("    " + line for line in fragment.splitlines())
    lines.append("  policy self-check: PASS" if not problems else "  policy self-check: FAIL")
    lines.extend(f"    problem: {problem}" for problem in problems)
    return "\n".join(lines)


def _funnel_text(funnel: bool | None) -> str:
    if funnel is None:
        return "unknown"
    return "ON" if funnel else "off"


def render_status_text(status: OverlayStatus) -> str:
    """Plain text: one line per fact the probe reads, then the result."""
    lines = [
        f"overlay status ({PROTOCOL}) — route {status.required_route}",
        f"  installed: {'yes' if status.installed else 'no'}",
        f"  backend_state: {status.backend_state}",
    ]
    if status.state == STATE_UNAVAILABLE:
        lines.append(f"  result: NOT JOINED ({', '.join(status.problems)})")
        lines.append("  next: deploy/tailscale.md § Join the host")
        return "\n".join(lines)
    lines.extend(
        [
            f"  tailnet addresses: {', '.join(status.tailscale_ips) or 'none'}",
            f"  advertised routes: {', '.join(status.advertised_routes) or 'none'}",
            f"  approved routes: {', '.join(status.approved_routes) or 'none'}",
            f"  funnel: {_funnel_text(status.funnel)}",
            f"  health: {'; '.join(status.health) or 'none'}",
            "  result: PASS"
            if status.ok
            else "  result: FAIL — " + ", ".join(status.problems),
        ]
    )
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.overlay",
        description="Tailscale overlay access for off-LAN uploads: render the tailnet "
        "policy fragment and join command, or probe the host. Never opens a port.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("policy", "render the policy fragment, route and join command"),
        ("status", "probe the host's overlay state against the contract"),
    ):
        sub_parser = sub.add_parser(name, help=help_text)
        sub_parser.add_argument(
            "--bind-ip",
            default=None,
            help="LAN IPv4 the stack is published on (default: from the secrets file)",
        )
        sub_parser.add_argument(
            "--port",
            type=int,
            default=None,
            help="published port (default: from the secrets file, else 1337)",
        )
        sub_parser.add_argument(
            "--secret-env",
            default=None,
            help="deployed secrets file to read bind address and port from",
        )
        sub_parser.add_argument(
            "--format",
            choices=("json", "text"),
            default="json",
            help="json for a machine (default), text for a terminal",
        )
    return parser


def _resolve_target(args: argparse.Namespace) -> tuple[str, int]:
    bind_ip, port = args.bind_ip, args.port
    if bind_ip is None or port is None:
        try:
            loaded = load_config(args.secret_env)
        except ConfigError as exc:
            raise OverlayError(str(exc)) from None
        bind_ip = bind_ip if bind_ip is not None else loaded.bind_ip
        port = port if port is not None else loaded.port
    return _validate_target(str(bind_ip), int(port))


def main(argv: Sequence[str] | None = None) -> int:
    """``policy`` (always exit 0 or 2) or ``status`` (0 pass, 1 fail, 2 not joined)."""
    args = _parser().parse_args(argv)
    try:
        bind_ip, port = _resolve_target(args)
    except OverlayError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_NOT_JOINED

    if args.command == "policy":
        plan = build_plan(bind_ip, port)
        if args.format == "text":
            sys.stdout.write(render_policy_text(plan) + "\n")
        else:
            _emit(plan.as_json())
        return EXIT_PASS

    status = probe_overlay(bind_ip, port)
    if args.format == "text":
        sys.stdout.write(render_status_text(status) + "\n")
    else:
        _emit(status.as_json())
    if status.state == STATE_PASS:
        return EXIT_PASS
    if status.state == STATE_FAIL:
        return EXIT_FAIL
    return EXIT_NOT_JOINED


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
