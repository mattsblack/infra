"""Tests for opam_package installable."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from lib.installable.opam_package import OpamPackageInstallable
from lib.installation_context import InstallationContext


@pytest.fixture
def mock_context(tmp_path: Path):
    context = MagicMock(spec=InstallationContext)
    context.destination = tmp_path / "destination"
    context.destination.mkdir(parents=True, exist_ok=True)
    context.dry_run = False
    return context


def test_opam_package_defaults_to_library_name(mock_context):
    installable = OpamPackageInstallable(
        mock_context, {"name": "2.2.2", "type": "opam", "context": ["libraries", "ocaml", "yojson"]}
    )
    assert installable.opam_package == "yojson"
    assert installable.target_name == "2.2.2"
    assert installable.language == "ocaml"


def test_opam_package_override(mock_context):
    installable = OpamPackageInstallable(
        mock_context,
        {"name": "1.0", "type": "opam", "opam_package": "ppx_foo", "context": ["libraries", "ocaml", "foo"]},
    )
    assert installable.opam_package == "ppx_foo"


def test_always_installed_and_not_squashable(mock_context):
    installable = OpamPackageInstallable(
        mock_context, {"name": "2.2.2", "type": "opam", "context": ["libraries", "ocaml", "yojson"]}
    )
    assert installable.is_installed()
    assert not installable.is_squashable
    assert "yojson" in repr(installable)
