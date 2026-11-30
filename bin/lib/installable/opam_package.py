"""opam package installable for OCaml library support.

Like GoModuleInstallable, this is a marker class: OCamlLibraryBuilder builds the packages and they reach CE
through Conan.
"""

from __future__ import annotations

from typing import Any

from lib.installable.installable import Installable
from lib.installation_context import InstallationContext


class OpamPackageInstallable(Installable):
    def __init__(self, install_context: InstallationContext, config: dict[str, Any]):
        super().__init__(install_context, config)
        self.opam_package = self.config_get("opam_package", self.context[-1] if self.context else "")

    def is_installed(self) -> bool:
        """Conan handles the actual installation."""
        return True

    @property
    def is_squashable(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"OpamPackageInstallable({self.name}, {self.opam_package})"
