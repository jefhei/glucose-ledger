"""Scaffold smoke test — replaced and extended as milestones land."""

from pathlib import Path

import glucoseledger
from glucoseledger.leakguard import render_text, scan_repo

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_package_imports():
    assert glucoseledger.__version__


def test_no_secrets_in_tracked_files():
    """Guards PRD invariant: no token material may enter the repo.

    The scan is implemented in ``glucoseledger.leakguard`` (M1-T6) and owned by
    ``tests/test_leakguard.py``; this keeps the invariant reachable from the smoke file
    so it cannot be dropped by moving one test module.
    """
    result = scan_repo(REPO_ROOT)
    assert result.findings == (), render_text(result)
