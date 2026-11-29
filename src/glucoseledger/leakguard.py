"""M1-T6 — the secret-leak guard: no credential may reach a tracked file.

PRD §Closed-World Invariants: *"No secrets in the repo; ``API_SECRET`` and read tokens
live in ``0600`` files under ``~/glucose/``, and a grep test fails the build if a token
appears in tracked files."* BUILD_PLAN M1-T6 is that test, and this module is its
implementation — the scan lives here rather than in a test file so the same code can be
run by hand (`make secretcheck`) as a pre-commit or cron check.

Two independent checks, both fatal:

1. **Shape scan.** Every path ``git ls-files`` reports is searched for credential-shaped
   text: an ``API_SECRET`` assignment with a real-looking value, a quoted credential
   assignment, a JWT, ``user:password`` or a Nightscout token in a URL, a bare Nightscout
   subject token, a quoted 16-hex token and a bearer credential. A match is a finding
   unless its *exact value* is in :data:`ALLOWED_VALUES` — a short list of documented
   dummies, each with the reason it is there. A test fails if an entry stops matching
   anything, so the list cannot rot into a blanket exemption.
2. **Verbatim scan.** When ``~/glucose/secret.env`` exists, the deployed ``API_SECRET``
   and read token are read straight out of it (without validating it — that is the
   config loader's job) and searched for verbatim in every tracked file. This tier has
   **no allowlist at all**: a real secret in a tracked file is always a finding. With no
   secrets file present the tier reports ``readable: false`` instead of quietly passing,
   and the test that exercises it against the real file skips visibly.

A finding never carries the value: the message shows the path, the line, the rule name
and the value's length. A guard that leaks the secret into a chat log is not a guard.

The scan is a pure function of the tracked file bytes (plus the secrets file for tier 2):
no clock reads, no network, no writes, findings sorted, so two runs produce identical
output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from glucoseledger.config import DEFAULT_SECRET_ENV, ENV_OVERRIDE

__all__ = [
    "ALLOWED_VALUES",
    "DEFAULT_ROOT",
    "RULES",
    "Allowance",
    "Finding",
    "LeakGuardError",
    "Rule",
    "ScanResult",
    "main",
    "render_text",
    "scan_repo",
    "tracked_files",
]

#: The repo root used when none is given (the Makefile and pytest both run from here).
DEFAULT_ROOT = Path(__file__).resolve().parents[2]

#: Bytes that mark a file as binary; those are skipped rather than decoded.
BINARY_SNIFF_BYTES = 8192

#: A credential value shorter than this is not worth comparing verbatim (a port, a unit).
MIN_MEANINGFUL_VALUE = 8

#: Secret file keys whose values are compared verbatim against the tracked files.
SECRET_KEY_RE = re.compile(r"SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY")


@dataclass(frozen=True)
class Rule:
    """One credential shape. ``value`` is the credential itself, for redaction."""

    name: str
    pattern: re.Pattern[str]
    note: str


RULES: tuple[Rule, ...] = (
    Rule(
        "api_secret_assignment",
        re.compile(
            r"""^[ \t]*(?:export[ \t]+)?(?:[A-Z][A-Z0-9_]*)?API_SECRET[ \t]*[=:][ \t]*"""
            r"""["']?(?!\$\{)(?P<value>[^\s"',;]{32,})""",
            re.MULTILINE,
        ),
        "an API_SECRET assignment whose value is long enough to be a real secret",
    ),
    Rule(
        "credential_assignment",
        re.compile(
            r"""^[ \t]*(?:self\.)?"""
            r"""(?:api_secret|read_token|access_token|auth_token|api_key|password|passwd)"""
            r"""\s*[=:]\s*["'](?P<value>[^"'\s]{16,})["']""",
            re.MULTILINE,
        ),
        "a quoted credential assigned to a name that says it is one",
    ),
    Rule(
        "jwt",
        re.compile(
            r"""\b(?P<value>eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"""
        ),
        "a JSON Web Token (header.payload.signature)",
    ),
    Rule(
        "credentials_in_url",
        re.compile(r"""\b[a-z][a-z0-9+.-]*://(?P<value>[^\s/@:]+:[^\s/@]+)@""", re.IGNORECASE),
        "a user:password pair embedded in a URL",
    ),
    Rule(
        "nightscout_token_in_url",
        re.compile(
            r"""\b[a-z][a-z0-9+.-]*://"""
            r"""(?P<value>(?:[A-Za-z0-9_]{4,10}-[0-9a-fA-F]{16})|(?:[0-9a-fA-F]{16}))@""",
            re.IGNORECASE,
        ),
        "a Nightscout access token in the xDrip+ upload URL form",
    ),
    Rule(
        # The name prefix is 4-10 characters here where the loader accepts 1-10: a
        # one- or two-character prefix is prose (a space-separated fragment), not how
        # Nightscout abbreviates a subject. Detection prefers precision; a real token is
        # caught verbatim by the deployed-secret tier whatever shape it has.
        "nightscout_token_literal",
        re.compile(r"""\b(?P<value>[a-z0-9_]{4,10}-[0-9a-fA-F]{16})\b""", re.IGNORECASE),
        "a bare Nightscout subject token (<name-abbrev>-<16 hex>)",
    ),
    Rule(
        "hex_token_assignment",
        re.compile(
            r"""^[ \t]*(?:export[ \t]+)?(?:[A-Z][A-Z0-9_]*)?(?:READ_)?TOKEN[ \t]*[=:][ \t]*"""
            r"""["']?(?P<value>[0-9a-fA-F]{16})["']?[ \t]*$""",
            re.MULTILINE,
        ),
        "a literal 16-hex token assigned to a token key (legacy Nightscout form)",
    ),
    Rule(
        "bearer_credential",
        re.compile(r"""(?i)\bBearer[ \t]+(?P<value>[A-Za-z0-9._~+/-]{20,}={0,2})"""),
        "a bearer credential after an Authorization header name",
    ),
)


@dataclass(frozen=True)
class Allowance:
    """An exact value that is allowed to appear in a tracked file, and why."""

    value: str
    reason: str


#: Documented dummies only. Matching is on the whole value, never on a file, a directory
#: or a pattern, so an allowance can never cover a credential it was not written for.
#: ``tests/test_leakguard.py`` fails if an entry here stops appearing in the repo.
ALLOWED_VALUES: tuple[Allowance, ...] = (
    Allowance(
        "0123456789abcdef",
        "sequential test digest in tests/test_config.py (legacy token form)",
    ),
    Allowance(
        "reader-0123456789abcdef",
        "test fixture token in tests/test_config.py (Nightscout 15 subject form)",
    ),
    Allowance(
        "drillreade-0123456789ABCDEF",
        "test fixture token in tests/test_config.py (uppercase digest case)",
    ),
    Allowance(
        "drillreade-3f9a1c2d4b5e6f70",
        "documented example token in README.md and deploy/README.md",
    ),
)

ALLOWED_INDEX = {allowance.value: allowance for allowance in ALLOWED_VALUES}


class LeakGuardError(Exception):
    """The scan could not run (no git, or the root is not a checkout)."""


@dataclass(frozen=True, order=True)
class Finding:
    """One credential-shaped string in one tracked file, with the value redacted."""

    path: str
    line: int
    rule: str
    length: int

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} (value {self.length} chars, not shown)"


@dataclass(frozen=True)
class ScanResult:
    """The outcome of one scan. Every field is derived from file bytes, never the clock."""

    root: str
    files_scanned: int
    skipped_binary: int
    skipped_unreadable: int
    findings: tuple[Finding, ...]
    secret_env: str
    secret_env_readable: bool
    secret_values_checked: int
    secret_note: str

    @property
    def clean(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict[str, object]:
        return {
            "root": self.root,
            "files_scanned": self.files_scanned,
            "skipped_binary": self.skipped_binary,
            "skipped_unreadable": self.skipped_unreadable,
            "rules": [rule.name for rule in RULES],
            "findings": [
                {"path": f.path, "line": f.line, "rule": f.rule, "value_length": f.length}
                for f in self.findings
            ],
            "clean": self.clean,
            "secret_env": {
                "path": self.secret_env,
                "readable": self.secret_env_readable,
                "values_checked": self.secret_values_checked,
                "note": self.secret_note,
            },
        }


def tracked_files(root: str | Path) -> list[str]:
    """Every path git tracks under ``root``, sorted. Untracked and ignored files are out.

    Only tracked bytes can be committed, so only tracked bytes are a leak. That also
    means a working ``secret.env`` sitting in the checkout is correctly not a finding.
    """
    root_path = Path(root)
    try:
        proc = subprocess.run(
            ["git", "-C", str(root_path), "ls-files", "-z"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        raise LeakGuardError(
            "git is not installed; the guard scans tracked files and needs it"
        ) from None
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise LeakGuardError(f"{root_path}: not a git checkout ({detail})")
    names = [name for name in proc.stdout.decode("utf-8", "replace").split("\0") if name]
    return sorted(names)


def _resolve_secret_env(path: str | Path | None) -> Path:
    """``path`` wins; otherwise ``$GLUCOSE_SECRET_ENV``; otherwise the deployment default."""
    if path is not None:
        return Path(path).expanduser()
    from_env = os.environ.get(ENV_OVERRIDE)
    if from_env:
        return Path(from_env).expanduser()
    return DEFAULT_SECRET_ENV


def _deployed_values(source: Path) -> tuple[list[str], bool, str]:
    """Credential values from the deployed secrets file, plus ``(readable, note)``.

    Deliberately not the config loader: a file with a bad mode or a short secret is still
    worth comparing verbatim, and a guard that refuses to look is worse than one that
    looks and reports. Order-preserving and de-duplicated so the count is stable.
    """
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], False, f"no secrets file at {source} — no verbatim comparison this run"
    except OSError as exc:
        return [], False, f"{source}: unreadable ({exc.strerror}) — no verbatim comparison"

    values: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if not SECRET_KEY_RE.search(key.strip().upper()):
            continue
        value = value.strip().strip("'\"")
        if len(value) >= MIN_MEANINGFUL_VALUE:
            values.append(value)
    unique = list(dict.fromkeys(values))
    if not unique:
        return [], True, f"{source}: readable but holds no credential-shaped value"
    return unique, True, f"{source}: {len(unique)} credential value(s) compared verbatim"


def scan_repo(
    root: str | Path | None = None,
    *,
    secret_env: str | Path | None = None,
) -> ScanResult:
    """Scan every tracked file under ``root`` for credential-shaped text."""
    repo = Path(root) if root is not None else DEFAULT_ROOT
    repo = repo.resolve()
    names = tracked_files(repo)
    secrets_path = _resolve_secret_env(secret_env)
    secret_values, secrets_readable, secret_note = _deployed_values(secrets_path)

    findings: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()
    binary = unreadable = 0

    def record(where: str, lineno: int, rule: str, value: str) -> None:
        key = (where, lineno, value)
        if key in seen:  # one line, one value, one finding (e.g. a token inside a URL)
            return
        seen.add(key)
        findings.append(Finding(path=where, line=lineno, rule=rule, length=len(value)))

    for name in names:
        path = repo / name
        try:
            data = path.read_bytes()
        except OSError:
            unreadable += 1
            continue
        if b"\0" in data[:BINARY_SNIFF_BYTES]:
            binary += 1
            continue
        text = data.decode("utf-8", "replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule in RULES:
                for match in rule.pattern.finditer(line):
                    value = match.group("value")
                    if value in ALLOWED_INDEX:
                        continue
                    record(name, lineno, rule.name, value)
            for value in secret_values:
                if value in line:
                    record(name, lineno, "deployed_secret", value)

    findings.sort()
    return ScanResult(
        root=str(repo),
        files_scanned=len(names),
        skipped_binary=binary,
        skipped_unreadable=unreadable,
        findings=tuple(findings),
        secret_env=str(secrets_path),
        secret_env_readable=secrets_readable,
        secret_values_checked=len(secret_values),
        secret_note=secret_note,
    )


def render_text(result: ScanResult) -> str:
    """Human-readable summary. Never contains a credential value."""
    lines = [
        f"secret guard: {result.root}",
        f"  tracked files scanned: {result.files_scanned}"
        f" (binary {result.skipped_binary}, unreadable {result.skipped_unreadable})",
        f"  shape rules: {', '.join(rule.name for rule in RULES)}",
        f"  deployed secrets: {result.secret_note}",
    ]
    if result.findings:
        lines.append(f"  findings: {len(result.findings)}")
        lines.extend(f"    {finding.render()}" for finding in result.findings)
        lines.append("  result: FAIL — remove the credential, rotate it, and never commit it")
    else:
        lines.append("  findings: 0")
        lines.append("  result: PASS")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Exit 0 clean, 1 findings, 2 the scan could not run."""
    parser = argparse.ArgumentParser(
        prog="glucoseledger.leakguard",
        description="Fail if a credential-shaped string or a deployed secret is tracked.",
    )
    parser.add_argument(
        "--root",
        default=None,
        help=f"checkout to scan (default: {DEFAULT_ROOT})",
    )
    parser.add_argument(
        "--secret-env",
        default=None,
        help=f"deployed secrets file (default: ${ENV_OVERRIDE} or {DEFAULT_SECRET_ENV})",
    )
    parser.add_argument("--json", action="store_true", help="print the deterministic payload")
    args = parser.parse_args(argv)

    try:
        result = scan_repo(args.root, secret_env=args.secret_env)
    except LeakGuardError as exc:
        print(f"secret guard: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        print(render_text(result))
    return 0 if result.clean else 1


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
