"""Smoke tests for package import and tooling setup."""

import pytest

import filing_analyst


@pytest.mark.unit
def test_package_version_is_non_empty() -> None:
    assert isinstance(filing_analyst.__version__, str)
    assert filing_analyst.__version__ != ""
