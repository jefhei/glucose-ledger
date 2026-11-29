"""M1-T6 — tests for the secret-leak guard (``glucoseledger.leakguard``).

The guard is only worth having if it is *proven to fire*, so the suite does three things:

* **Positive controls.** Every rule is handed a planted credential in a throwaway git
  checkout and must report exactly that rule and line — a guard that passes because it
  matches nothing is the failure mode this file exists to prevent.
* **The real repo.** The live checkout is scanned and must be clean, the allowance list
  must still describe something that is actually in the repo (no rot, no blanket
  exemption), and the redacted message must not carry the value it is reporting.
* **The verbatim tier.** A value from a deployed ``secret.env``, planted in a tracked
  file, is a finding with no allowlist involved; with no secrets file the result says so
  instead of passing quietly, and the test that uses the real ``~/glucose/secret.env``
  skips visibly when there is nothing deployed.

Every fixture value below is assembled at run time rather than written out. This file is
scanned by the guard it tests, so a literal credential here would fail the build for the
right reason — and the plants have to be built anyway to be planted.

Everything runs against temp checkouts made in ``tmp_path``; no test reads the real
secrets file except the one that skips when it is absent.
"""

import base64
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from glucoseledger.leakguard import (
    ALLOWED_VALUES,
    DEFAULT_ROOT,
    DEFAULT_SECRET_ENV,
    RULES,
    LeakGuardError,
    main,
    render_text,
    scan_repo,
    tracked_files,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

GIT = shutil.which("git") or "git"
pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="the guard scans `git ls-files` output and needs git installed",
)


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


# 64 hex characters: long enough that the guard treats an API_SECRET-shaped value as real.
SECRET64 = "c1" * 32
# A well-formed JWT shape (header.payload.signature), built from its parts.
JWT = ".".join((_b64url('{"alg":"HS256"}'), _b64url('{"sub":"drill"}'), _b64url("placeholder")))
TOKEN15 = "reader-" + "9f3a2b1c" + "0d4e5f60"
LEGACY16 = "9f3a2b1c" + "0d4e5f60"

PLANTS = [
    ("api_secret_assignment", "API_SECRET=" + SECRET64),
    ("credential_assignment", 'password = "correct-horse-battery-staple"'),
    ("jwt", "id_token: " + JWT),
    ("credentials_in_url", "http://" + "drill:" + "pw-not-real" + "@192.168.0.30:1337/api/v1"),
    ("nightscout_token_in_url", "http://" + TOKEN15 + "@192.168.0.30:1337/api/v1"),
    ("nightscout_token_literal", "reader token: " + TOKEN15),
    ("hex_token_assignment", "GLUCOSE_READ_TOKEN=" + LEGACY16),
    ("bearer_credential", "Authorization: Bearer " + "x" * 32),
]


def make_repo(tmp_path: Path, files: dict[str, str | bytes]) -> Path:
    """A throwaway git checkout with ``files`` staged, so ``git ls-files`` reports them."""
    root = tmp_path / "checkout"
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(textwrap.dedent(content), encoding="utf-8")
    subprocess.run([GIT, "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run([GIT, "-C", str(root), "add", "-A"], check=True)
    return root


def scan_plants(tmp_path: Path, files: dict[str, str | bytes], **kwargs):
    return scan_repo(make_repo(tmp_path, files), **kwargs)


def write_secret_env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "secret.env"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    path.chmod(0o600)
    return path


# --------------------------------------------------------------------------- positive


@pytest.mark.parametrize(("rule", "plant"), PLANTS)
def test_each_rule_catches_its_planted_credential(tmp_path, rule, plant):
    result = scan_plants(tmp_path, {"notes.md": plant + "\n"})

    assert [finding.rule for finding in result.findings] == [rule]
    assert result.findings[0].path == "notes.md"
    assert result.findings[0].line == 1
    assert not result.clean


def test_a_credential_is_caught_whatever_the_file_type(tmp_path):
    files = {
        f"leak{index}{suffix}": PLANTS[0][1] + "\n"
        for index, suffix in enumerate((".md", ".yml", ".sh", ".py", ".json", ".env"))
    }
    result = scan_plants(tmp_path, files)

    assert result.files_scanned == len(files)
    assert len(result.findings) == len(files)
    assert {finding.rule for finding in result.findings} == {"api_secret_assignment"}


def test_several_plants_are_reported_at_their_own_lines(tmp_path):
    text = "clean line\n" + PLANTS[0][1] + "\nclean\n" + PLANTS[3][1] + "\ntail\n"
    result = scan_plants(tmp_path, {"notes.md": text})

    assert [(f.line, f.rule) for f in result.findings] == [
        (2, "api_secret_assignment"),
        (4, "credentials_in_url"),
    ]


def test_duplicate_matches_for_one_value_on_one_line_are_one_finding(tmp_path):
    # A JWT in a bearer header matches both rules; one line, one value, one finding.
    result = scan_plants(tmp_path, {"notes.md": "Authorization: Bearer " + JWT + "\n"})
    assert len(result.findings) == 1
    assert result.findings[0].rule in {"jwt", "bearer_credential"}


def test_a_clean_file_is_clean(tmp_path):
    result = scan_plants(
        tmp_path,
        {
            "README.md": "Read `API_SECRET` from `~/glucose/secret.env` (mode 0600).\n",
            "deploy/compose.yml": "environment:\n  API_SECRET: ${API_SECRET}\n",
            "scripts/run.sh": "printf 'API_SECRET=%s\\n' \"$secret\"\n",
        },
    )
    assert result.findings == ()
    assert result.clean
    assert result.files_scanned == 3


def test_a_secret_outside_its_shape_is_still_a_secret_when_deployed(tmp_path):
    # A bare 64-hex value is not matched by an assignment rule, so tier 2 must catch it.
    secret_env = write_secret_env(tmp_path, "API_SECRET=" + SECRET64 + "\n")
    result = scan_plants(
        tmp_path, {"notes.md": "the value is " + SECRET64 + "\n"}, secret_env=secret_env
    )

    assert [finding.rule for finding in result.findings] == ["deployed_secret"]
    assert result.secret_env_readable is True
    assert result.secret_values_checked == 1


# --------------------------------------------------------------------------- allowlist


def test_an_allowlisted_dummy_is_not_a_finding(tmp_path):
    allowance = ALLOWED_VALUES[0]
    result = scan_plants(tmp_path, {"tests/test_x.py": 'TOKEN = "' + allowance.value + '"\n'})
    assert result.findings == ()


def test_an_allowance_cannot_mask_a_neighbouring_credential(tmp_path):
    allowance = ALLOWED_VALUES[0]
    result = scan_plants(
        tmp_path,
        {"tests/test_x.py": 'good = "' + allowance.value + '"\nbad = "' + TOKEN15 + '"\n'},
    )
    assert [(f.line, f.rule) for f in result.findings] == [(2, "nightscout_token_literal")]


def test_every_allowance_still_appears_in_the_repo():
    """An entry that matches nothing is dead weight that hides future intent."""
    corpus = "\n".join(
        (REPO_ROOT / name).read_text("utf-8", errors="replace") for name in tracked_files(REPO_ROOT)
    )
    for allowance in ALLOWED_VALUES:
        assert allowance.value in corpus, f"stale allowance: {allowance.reason}"


def test_the_allowlist_is_exact_values_with_reasons():
    assert len({a.value for a in ALLOWED_VALUES}) == len(ALLOWED_VALUES)
    for allowance in ALLOWED_VALUES:
        assert re.fullmatch(r"[A-Za-z0-9_-]+", allowance.value), allowance.value
        assert len(allowance.reason) >= 20, allowance


# --------------------------------------------------------------------------- the repo


def test_the_repository_holds_no_credential_shaped_text():
    result = scan_repo(REPO_ROOT)
    assert result.findings == (), render_text(result)
    assert result.files_scanned == len(tracked_files(REPO_ROOT))
    assert result.files_scanned > 20


def test_the_default_root_is_this_checkout():
    assert DEFAULT_ROOT == REPO_ROOT


def test_the_real_secret_env_is_compared_when_present():
    if not DEFAULT_SECRET_ENV.exists():
        pytest.skip(
            f"skipped: no {DEFAULT_SECRET_ENV} deployed here — the verbatim tier is "
            "proven on a temp checkout instead"
        )
    result = scan_repo(REPO_ROOT)
    assert result.secret_env_readable is True
    assert result.findings == (), render_text(result)


# --------------------------------------------------------------------------- mechanics


def test_untracked_files_are_not_scanned(tmp_path):
    root = make_repo(tmp_path, {"README.md": "clean\n"})
    (root / "secret.env").write_text("API_SECRET=" + SECRET64 + "\n", encoding="utf-8")

    result = scan_repo(root, secret_env=tmp_path / "absent.env")

    assert result.files_scanned == 1
    assert result.findings == ()


def test_binary_files_are_skipped_not_decoded(tmp_path):
    result = scan_plants(
        tmp_path,
        {
            "notes.md": "clean\n",
            "fixtures/blob.bin": b"\x00\x01\x02API_SECRET=" + SECRET64.encode(),
        },
    )
    assert result.skipped_binary == 1
    assert result.findings == ()


def test_a_directory_that_is_not_a_checkout_is_an_error(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    with pytest.raises(LeakGuardError, match="git checkout"):
        scan_repo(plain)


def test_the_scan_is_deterministic(tmp_path):
    files = {"notes.md": PLANTS[0][1] + "\n", "deploy/x.yml": PLANTS[3][1] + "\n"}
    root = make_repo(tmp_path, files)
    first = scan_repo(root, secret_env=tmp_path / "absent.env").as_dict()
    second = scan_repo(root, secret_env=tmp_path / "absent.env").as_dict()
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_missing_secret_file_is_reported_not_silently_clean(tmp_path):
    result = scan_plants(tmp_path, {"notes.md": "clean\n"}, secret_env=tmp_path / "absent.env")
    assert result.clean is True
    assert result.secret_env_readable is False
    assert result.secret_values_checked == 0
    assert "no secrets file" in result.secret_note


def test_short_values_in_the_secret_file_are_not_compared(tmp_path):
    text = (
        "GLUCOSE_PORT=1337\nAPI_SECRET=\n"
        "# API_SECRET=" + SECRET64 + " in a comment is ignored\n"
    )
    secret_env = write_secret_env(tmp_path, text)
    result = scan_plants(tmp_path, {"notes.md": "1337\n"}, secret_env=secret_env)
    assert result.secret_values_checked == 0
    assert result.secret_env_readable is True
    assert result.findings == ()


def test_values_are_still_compared_when_the_secret_file_is_loose(tmp_path):
    # The guard reports leaks; judging the file mode is the config loader's job.
    secret_env = write_secret_env(tmp_path, "GLUCOSE_READ_TOKEN=" + LEGACY16 + "\n")
    secret_env.chmod(0o644)
    result = scan_plants(tmp_path, {"notes.md": LEGACY16 + "\n"}, secret_env=secret_env)
    assert [finding.rule for finding in result.findings] == ["deployed_secret"]


def test_the_secret_env_can_be_selected_by_environment(tmp_path, monkeypatch):
    secret_env = write_secret_env(tmp_path, "API_SECRET=" + SECRET64 + "\n")
    monkeypatch.setenv("GLUCOSE_SECRET_ENV", str(secret_env))
    result = scan_plants(tmp_path, {"notes.md": "clean\n"})
    assert result.secret_env == str(secret_env)
    assert result.secret_values_checked == 1


# --------------------------------------------------------------------------- reporting


def test_neither_the_text_nor_the_payload_carries_the_value(tmp_path):
    result = scan_plants(tmp_path, {"notes.md": PLANTS[0][1] + "\n" + TOKEN15 + "\n"})

    rendered = render_text(result)
    payload = json.dumps(result.as_dict(), sort_keys=True)
    for value in (SECRET64, TOKEN15):
        assert value not in rendered
        assert value not in payload
    assert "value 64 chars, not shown" in rendered
    assert "result: FAIL" in rendered


def test_the_text_summary_names_every_rule(tmp_path):
    result = scan_plants(tmp_path, {"notes.md": "clean\n"})
    rendered = render_text(result)
    for rule in RULES:
        assert rule.name in rendered
    assert "result: PASS" in rendered


def test_cli_exit_codes(tmp_path, capsys):
    clean = make_repo(tmp_path / "a", {"notes.md": "clean\n"})
    assert main(["--root", str(clean), "--secret-env", str(tmp_path / "absent.env")]) == 0
    assert "result: PASS" in capsys.readouterr().out

    dirty = make_repo(tmp_path / "b", {"notes.md": PLANTS[0][1] + "\n"})
    assert main(["--root", str(dirty), "--secret-env", str(tmp_path / "absent.env")]) == 1
    assert "result: FAIL" in capsys.readouterr().out

    assert main(["--root", str(tmp_path / "missing")]) == 2
    assert "secret guard" in capsys.readouterr().err


def test_cli_json_payload_is_the_scan_result(tmp_path, capsys):
    root = make_repo(tmp_path, {"notes.md": PLANTS[2][1] + "\n"})
    assert main(["--root", str(root), "--json", "--secret-env", str(tmp_path / "absent.env")]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["clean"] is False
    assert [f["rule"] for f in payload["findings"]] == ["jwt"]
    assert payload["findings"][0]["value_length"] == len(JWT)
    assert payload["secret_env"]["readable"] is False
