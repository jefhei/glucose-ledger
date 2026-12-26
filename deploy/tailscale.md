# Overlay access for off-LAN uploads (M7-T3)

BUILD_PLAN M7-T3, PRD F13: *"Tailscale (or WireGuard) so the phone can upload from outside
the LAN without opening a port. LAN-only ships first."*

This is the runbook and the probe contract for the remote-access path. It adds one thing to
the exposure model in `README.md` and removes nothing from it: the phone joins a tailnet,
and the server answers it through a tailnet tunnel **to the same LAN-bound listener**. No
port forward is added, no second listener is created, and nothing is published to the
public internet.

## What changes and what does not

| Fact | Before (LAN-only) | With the overlay |
|---|---|---|
| Where the stack listens | `${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}` | unchanged — the same LAN IPv4 and port |
| Router port forward | none | still none |
| Public DNS / TLS terminator | none | still none |
| What the phone dials | `http://<read-token>@${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}/api/v1` | the same URL, from anywhere on the tailnet |
| Auth contract | anonymous `GET /api/v1/entries.json?count=1` → 401 | unchanged (M1-T4 probe still applies) |

The design is a **subnet router advertising one host route**:

- debian2 joins the tailnet and advertises `<GLUCOSE_BIND_IP>/32` — the glucose host only,
  **not** the LAN prefix. A phone that is lost or wiped can reach one address, not the
  printer, the NAS or the rest of the house.
- The phone joins the same tailnet and gets a route to that single address through debian2.
  xDrip+ keeps posting to the LAN address it already uses.
- The tailnet ACL is an allow-list of one destination: `tag:glucose-phone` →
  `<GLUCOSE_BIND_IP>:<GLUCOSE_PORT>`. Everything else is denied by omission.
- `--ssh=false`, `--accept-dns=false`, `--advertise-exit-node=false` are passed explicitly:
  no SSH daemon on the tailnet, no DNS override on the phone, and the server is never an
  internet exit node.

**Funnel is forbidden.** `tailscale funnel` publishes a service to the public internet,
which is exactly what the exposure model exists to prevent. The probe fails a host on
which Funnel is enabled or whose funnel state cannot be read.

## Generate the two artifacts

```sh
make overlay-policy                                    # from ~/glucose/secret.env
make overlay-policy OVERLAY_ARGS="--bind-ip 192.168.0.20 --port 1337"  # no secrets file needed
make overlay-policy OVERLAY_ARGS="--format text"       # readable form
```

`glucoseledger.overlay policy` renders, deterministically and with no secret in the output:

1. **the host route** `<bind_ip>/32`;
2. **the join command** — `sudo tailscale up --advertise-routes=<bind_ip>/32 --ssh=false
   --accept-dns=false --advertise-exit-node=false`;
3. **the tailnet policy fragment** — two `tagOwners` entries (both owned by
   `autogroup:admin`) and one `acls` rule: `accept src [tag:glucose-phone] dst
   [<bind_ip>:<port>]`. `deploy/tailscale-policy.example.json` is the fragment for the
   documentation address `192.0.2.10:1337` and a test pins it to the generator;
4. **the phone URL** — `http://<read-token>@<bind_ip>:<port>/api/v1`, unchanged from the
   LAN URL;
5. **`policy_problems`** — the self-check, which must be empty. It refuses a wildcard or
   CIDR destination, any other port or host, an untagged source, a non-`accept` action, a
   tag owner other than the tailnet admin, an SSH rule, a Funnel attribute, and any
   unvalidated section (`grants`, `nodeAttrs`, …).

## Join the host (one-time, operator hand-off)

Installing Tailscale and logging the host in are **not build steps**: the build never
installs system packages, and `tailscale up` needs an interactive account login in a
browser. Run these once, as the operator, on debian2:

1. Install Tailscale (their apt repository or the static binary). Root is required.
2. Run the join command `make overlay-policy` printed:
   `sudo tailscale up --advertise-routes=<bind_ip>/32 --ssh=false --accept-dns=false
   --advertise-exit-node=false`
3. **Approve the route** in the admin console: Machines → debian2 → Edit route settings →
   tick `<bind_ip>/32`. An advertised route is not routed until it is approved.
4. Tag debian2 `tag:glucose-ledger` and the phone `tag:glucose-phone` (the ACL names those
   tags; `autogroup:admin` owns them).
5. Merge the generated `tagOwners` entries and the one `acls` rule into the tailnet policy
   file. If the tailnet already has a policy, add the rule beside the existing ones — do
   not replace the file.
6. Install Tailscale on the Galaxy A15, sign in, and leave it connected. Add the phone to
   the tailnet as `tag:glucose-phone`.
7. Do **not** change xDrip+. Its upload URL stays
   `http://<read-token>@<bind_ip>:<port>/api/v1`.

## Verify

```sh
make overlay-status     # 0 pass, 1 contract broken, 2 not installed / not joined
make overlay-status OVERLAY_ARGS="--format text"
make overlay-status OVERLAY_ARGS="--bind-ip 192.168.0.20 --port 1337"
```

`glucoseledger.overlay status` is read-only: it runs `tailscale status --json` and
`tailscale serve status --json`, reads no clock, writes nothing and never reads the secrets
file (the bind address and port come from `~/glucose/secret.env` only when not given on the
command line). It passes only when **all** of these hold:

- `BackendState` is `Running` and the node has a tailnet address;
- `<bind_ip>/32` is advertised (`Self.PrimaryRoutes`);
- `<bind_ip>/32` is approved (`Self.AllowedIPs`) — an advertised-but-unapproved route is a
  failure, not a pass;
- neither `0.0.0.0/0` nor `::/0` is advertised (no exit node);
- no `AllowFunnel` entry in `tailscale serve status --json` is true, and the serve status
  can actually be read (an unknown funnel state fails the probe);
- `Self.PrimaryRoutes` is present at all — a missing field is reported as
  `advertised_routes_unknown`, never as a pass.

`Health` warnings from `tailscale status --json` are reported in the output and do not fail
the probe by themselves. Exit codes match the rest of the repo: `0` pass, `1` the contract
is broken, `2` the overlay is not present on this host (binary missing, daemon stopped, or
the node is not logged in — `NeedsLogin` / `Stopped`).

Then confirm from the phone with Wi-Fi off (cellular only):

- the authorised xDrip+ URL grows `/api/v1/entries` as usual;
- an anonymous `GET /api/v1/entries.json?count=1` over the tunnel still answers **401** —
  the M1-T4 access contract is unchanged by remote access;
- `tailscale funnel status` lists nothing.

`make verify` runs the offline half of the probe as `tests/test_overlay.py` (fake
`tailscale status --json` payloads). Its live test **skips visibly** when `tailscale` is not
installed, so the suite never claims a pass it did not measure.

## Honest status of this artifact

As of 2026-12-26 Tailscale is not installed on debian2, so no host has been joined and no
live route has been approved. The probe has been exercised on its not-installed path only:
`make overlay-status` exits `2` with `tailscale_not_installed`. The JSON fields it reads
(`BackendState`, `Self.TailscaleIPs`, `Self.PrimaryRoutes`, `Self.AllowedIPs`, `Health`,
`AllowFunnel`) are the documented `tailscale status --json` / `tailscale serve status
--json` shapes and are pinned against fixtures in the test suite; re-run `make
overlay-status` after step 3 of the runbook and treat any mismatch as a bug in the probe.

## Rollback

`sudo tailscale down` on debian2 (or remove the device from the tailnet). The phone loses
the route and falls back to LAN-only; the stack, its bind and its data are untouched
because the overlay never owned a listener.

## What this file keeps refusing

- no port forward, no UPnP / NAT-PMP, no reverse proxy, no public DNS name;
- no `0.0.0.0` bind — the overlay does not add a second listener, and the config loader
  refuses an all-interfaces address;
- no Funnel, no exit node, no tailnet SSH;
- no credential in this repo: the policy fragment names an address and a port, never a
  token or an API secret.
