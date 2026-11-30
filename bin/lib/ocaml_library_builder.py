"""OCaml library builder for Compiler Explorer.

OCaml has no stable binary interface between compiler versions: a library's .cmi/.cmx files are only usable by
the exact compiler that produced them (flambda and non-flambda builds of one release differ too). So, like Go, each
library is built once per compiler.

opam does the actual work. For each compiler a throwaway opam switch is created on top of the CE installation via
the `ocaml-system` package, the library is installed into it, and ocamlfind is asked which findlib packages
(transitively) are needed, in link order. Those packages' directories are copied into the Conan package together
with a metadata.json that tells CE which -I directories and .cmxa archives to pass to ocamlopt.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from collections import defaultdict
from collections.abc import Generator
from dataclasses import dataclass, field
from enum import Enum, unique
from pathlib import Path
from typing import Any, TextIO

import requests

from lib.amazon import get_ssm_param
from lib.amazon_properties import get_properties_compilers_and_libraries
from lib.installation_context import InstallationContext, PostFailure
from lib.library_build_config import LibraryBuildConfig
from lib.library_builder import (
    AnnotationsBulk,
    FailedBuilds,
    PossibleBuilds,
    build_target_settings,
    fetch_all_annotations,
    fetch_failed_builds,
    fetch_possible_builds,
    find_matching_package_id,
    match_failed_build,
    resil_get,
    resil_post,
)
from lib.library_platform import LibraryPlatform
from lib.staging import StagingDir

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = 600
OPAM_INSTALL_TIMEOUT = 1800

DEFAULT_OPAM = "/opt/compiler-explorer/opam-2.3.0/opam"
DEFAULT_OPAM_REPOSITORY = "https://opam.ocaml.org"
# opam-repository has no usable package set for anything much older than this.
DEFAULT_MIN_OCAML_VERSION = "4.08.0"

CONAN_COMPILER_TYPE = "ocaml"
BUILD_METHOD = "opam"

BUILD_SUPPORTED_OS = ["Linux"]
BUILD_SUPPORTED_BUILDTYPE = ["Debug"]
BUILD_SUPPORTED_ARCH = ["x86_64"]

CONANSERVER_URL = "https://conan.compiler-explorer.com"

# ocamlfind -format output: package name, directory, archives, linkopts
_FINDLIB_FORMAT = "%p\t%d\t%a\t%o"

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")

_propsandlibs: dict[str, Any] = defaultdict(lambda: [])


def clear_properties_cache() -> None:
    """Clear the compiler properties cache. Used for testing."""
    _propsandlibs.clear()


@unique
class BuildStatus(Enum):
    Ok = 0
    Failed = 1
    Skipped = 2
    TimedOut = 3


@dataclass
class FindlibPackage:
    name: str
    directory: str
    archives: list[str] = field(default_factory=list)
    linkopts: list[str] = field(default_factory=list)


class PackagingError(RuntimeError):
    """A resolved findlib package lives somewhere we can't ship."""


def parse_ocaml_version(text: str) -> tuple[int, int, int] | None:
    """Parse '4.14.1', '4.14.1-flambda' or '5.2.0+trunk' into a comparable tuple."""
    match = _VERSION_RE.search(text)
    if not match:
        return None
    return int(match[1]), int(match[2]), int(match[3] or 0)


def format_ocaml_version(version: tuple[int, int, int]) -> str:
    """Format a version the way opam's ocaml-system package names it: '4.08.1', '4.14.1', '5.2.0'."""
    major, minor, patch = version
    return f"{major}.{minor:02d}.{patch}" if major < 5 else f"{major}.{minor}.{patch}"


def parse_findlib_query(output: str) -> list[FindlibPackage]:
    """Parse `ocamlfind query -r -format` output produced with _FINDLIB_FORMAT."""
    packages: list[FindlibPackage] = []
    seen: set[str] = set()
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            raise ValueError(f"Unexpected ocamlfind output line: {line!r}")
        name, directory = parts[0], parts[1]
        if name in seen:
            continue
        seen.add(name)
        archives = parts[2].split() if len(parts) > 2 else []
        linkopts = parts[3].split() if len(parts) > 3 else []
        packages.append(FindlibPackage(name, directory, archives, linkopts))
    return packages


def _relative_to(path: Path, base: Path) -> Path | None:
    try:
        return path.resolve().relative_to(base.resolve())
    except ValueError:
        return None


def layout_packages(
    packages: list[FindlibPackage], switch_lib: Path, stdlib: Path
) -> tuple[list[dict[str, Any]], set[str]]:
    """Work out where each package will live in the Conan package and what CE must pass to ocamlopt.

    Packages installed into the switch are shipped under lib/<dir>. Packages that come with the compiler itself
    (unix, str, threads...) are referred to relative to the standard library with ocamlopt's '+dir' syntax, and
    their archives by bare name, which ocamlopt resolves through the load path.

    Returns the metadata entries and the top-level directories under switch_lib to copy.
    """
    entries: list[dict[str, Any]] = []
    to_copy: set[str] = set()
    for package in packages:
        directory = Path(package.directory)
        in_switch = _relative_to(directory, switch_lib)
        in_stdlib = _relative_to(directory, stdlib)
        if in_switch is not None and in_switch.parts:
            to_copy.add(in_switch.parts[0])
            dir_ref = f"lib/{in_switch.as_posix()}"
            archives = [f"{dir_ref}/{archive}" for archive in package.archives]
        elif in_stdlib is not None:
            sub = in_stdlib.as_posix()
            dir_ref = "+" if sub == "." else f"+{sub}"
            archives = list(package.archives)
        else:
            raise PackagingError(
                f"findlib package {package.name} is in {directory}, outside both the switch and the stdlib"
            )
        entries.append({
            "name": package.name,
            "dir": dir_ref,
            "archives": archives,
            "linkopts": package.linkopts,
        })
    return entries, to_copy


@contextlib.contextmanager
def open_script(script: Path) -> Generator[TextIO, None, None]:
    with script.open("w", encoding="utf-8") as f:
        yield f
    script.chmod(0o755)


class OCamlLibraryBuilder:
    """Builds opam packages for each OCaml compiler and uploads them to Conan."""

    def __init__(
        self,
        logger: logging.Logger,
        language: str,
        libname: str,
        target_name: str,
        install_context: InstallationContext,
        buildconfig: LibraryBuildConfig,
    ):
        self.logger = logger
        self.language = language
        self.libname = libname
        self.buildconfig = buildconfig
        self.install_context = install_context
        self.target_name = target_name
        self.forcebuild = False
        self.current_buildparameters_obj: dict[str, Any] = defaultdict(lambda: [])
        self.current_buildparameters: list[str] = []
        self.needs_uploading = 0
        # Prefix to avoid Conan namespace collisions with libraries of other languages
        self.libid = f"ocaml_{self.libname}"
        self.conanserverproxy_token: str | None = None
        self._possible_builds: PossibleBuilds | None = None
        self._failed_builds: FailedBuilds | None = None
        self._annotations_bulk: AnnotationsBulk | None = None
        self._annotations_cache: dict[str, dict] = {}
        self.http_session = requests.Session()
        self._opam_root: Path | None = None

        self.opam_package = buildconfig.config_get("opam_package", libname)
        findlib = buildconfig.config_get("findlib", [libname])
        self.findlib_packages: list[str] = [findlib] if isinstance(findlib, str) else list(findlib)
        if not self.findlib_packages:
            raise RuntimeError(f"Empty 'findlib' config for OCaml library {libname}")
        min_version = parse_ocaml_version(buildconfig.config_get("min_ocaml_version", DEFAULT_MIN_OCAML_VERSION))
        if min_version is None:
            raise RuntimeError(f"Invalid 'min_ocaml_version' for OCaml library {libname}")
        self.min_ocaml_version = min_version
        self.opam = Path(buildconfig.config_get("opam", DEFAULT_OPAM))
        self.opam_repository = buildconfig.config_get("opam_repository", DEFAULT_OPAM_REPOSITORY)

        if self.language in _propsandlibs:
            self.compilerprops, self.libraryprops = _propsandlibs[self.language]
        else:
            self.compilerprops, self.libraryprops = get_properties_compilers_and_libraries(
                self.language, self.logger, LibraryPlatform.Linux, True
            )
            _propsandlibs[self.language] = [self.compilerprops, self.libraryprops]

        self._complete_build_config()

    def _complete_build_config(self) -> None:
        # CE's properties name the library by its own id, not the Conan one
        lib_props = self.libraryprops.get(self.libname) or self.libraryprops.get(self.libid)
        if not lib_props:
            return
        if "description" in lib_props:
            self.buildconfig.description = lib_props["description"]
        if "name" in lib_props:
            self.buildconfig.description = lib_props["name"]
        if "url" in lib_props:
            self.buildconfig.url = lib_props["url"]

    def _get_ocamlopt(self, compiler: str) -> Path:
        exe = self.compilerprops[compiler].get("exe", "")
        if not exe:
            raise RuntimeError(f"No exe found for compiler {compiler}")
        return Path(exe)

    def get_ocaml_version(self, compiler: str) -> tuple[int, int, int] | None:
        semver = self.compilerprops[compiler].get("semver", "")
        version = parse_ocaml_version(semver) if semver else None
        if version is not None:
            return version
        try:
            result = subprocess.run(
                [str(self._get_ocamlopt(compiler)), "-version"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return parse_ocaml_version(result.stdout) if result.returncode == 0 else None

    def opam_env(self, opam_root: Path, compiler_bin: Path | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env.update({
            "OPAMROOT": str(opam_root),
            "OPAMYES": "1",
            "OPAMCONFIRMLEVEL": "unsafe-yes",
            "OPAMCOLOR": "never",
            "OPAMNODEPEXTS": "1",
            "OPAMROOTISOK": "1",
            "OPAMDOWNLOADJOBS": "4",
        })
        # Stop a stray OCAMLLIB/OPAMSWITCH from the builder's own environment pointing at another compiler
        for var in ("OCAMLLIB", "CAMLLIB", "OCAMLFIND_CONF", "OPAMSWITCH"):
            env.pop(var, None)
        if compiler_bin is not None:
            # ocaml-system picks up whichever compiler is first on PATH
            env["PATH"] = f"{compiler_bin}{os.pathsep}{env.get('PATH', '')}"
        return env

    def _run(self, args: list[str], env: dict[str, str], log_file: Path, timeout: int = _TIMEOUT) -> str | None:
        """Run a command, appending its output to the build log. Returns stdout, or None on failure."""
        command = " ".join(args)
        self.logger.info("Running %s", command)
        with log_file.open("a", encoding="utf-8") as log:
            log.write(f"$ {command}\n")
            try:
                result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                log.write(f"Timed out after {timeout}s\n")
                raise
            log.write(result.stdout)
            log.write(result.stderr)
        if result.returncode != 0:
            self.logger.error("%s failed with %d: %s", command, result.returncode, result.stderr[-2000:])
            return None
        return result.stdout

    def _ensure_opam_root(self, staging: StagingDir, log_file: Path) -> Path | None:
        if self._opam_root is not None:
            return self._opam_root
        opam_root = staging.path / "opam-root"
        output = self._run(
            [
                str(self.opam),
                "init",
                "--bare",
                "--no-setup",
                "--disable-sandboxing",
                "default",
                self.opam_repository,
            ],
            self.opam_env(opam_root),
            log_file,
        )
        if output is None:
            return None
        self._opam_root = opam_root
        return opam_root

    def _switch_var(self, switch: str, var: str, env: dict[str, str], log_file: Path) -> Path | None:
        output = self._run([str(self.opam), "var", "--switch", switch, var], env, log_file)
        return Path(output.strip()) if output else None

    def build_in_switch(
        self, compiler: str, ocaml_version: tuple[int, int, int], staging: StagingDir, log_file: Path
    ) -> tuple[list[FindlibPackage], Path, Path] | None:
        """Install the library into a fresh switch for this compiler.

        Returns the resolved findlib packages, the switch lib dir and the compiler's stdlib dir.
        """
        opam_root = self._ensure_opam_root(staging, log_file)
        if opam_root is None:
            return None

        ocamlopt = self._get_ocamlopt(compiler)
        env = self.opam_env(opam_root, ocamlopt.parent)
        switch = f"ce-{compiler}"
        opam = str(self.opam)

        # A switch left behind by an earlier version of this library would carry its packages along
        self._run([opam, "switch", "remove", switch], env, log_file)
        system_package = f"ocaml-system.{format_ocaml_version(ocaml_version)}"
        if self._run([opam, "switch", "create", switch, system_package], env, log_file) is None:
            return None

        to_install = ["ocamlfind", f"{self.opam_package}.{self.target_name}"]
        if self._run([opam, "install", "--switch", switch, *to_install], env, log_file, OPAM_INSTALL_TIMEOUT) is None:
            return None

        switch_lib = self._switch_var(switch, "lib", env, log_file)
        stdlib = self._switch_var(switch, "ocaml:lib", env, log_file)
        if switch_lib is None or stdlib is None:
            return None

        query = self._run(
            [
                opam,
                "exec",
                "--switch",
                switch,
                "--",
                "ocamlfind",
                "query",
                "-r",
                "-predicates",
                "native",
                "-format",
                _FINDLIB_FORMAT,
                *self.findlib_packages,
            ],
            env,
            log_file,
        )
        if query is None:
            return None
        return parse_findlib_query(query), switch_lib, stdlib

    def write_package(
        self,
        build_folder: Path,
        compiler: str,
        ocaml_version: tuple[int, int, int],
        packages: list[FindlibPackage],
        switch_lib: Path,
        stdlib: Path,
    ) -> None:
        entries, to_copy = layout_packages(packages, switch_lib, stdlib)
        lib_dir = build_folder / "lib"
        lib_dir.mkdir(parents=True, exist_ok=True)
        for directory in sorted(to_copy):
            shutil.copytree(switch_lib / directory, lib_dir / directory, symlinks=False, dirs_exist_ok=True)
        metadata = {
            "opam_package": self.opam_package,
            "version": self.target_name,
            "compiler": compiler,
            "ocaml_version": ".".join(map(str, ocaml_version)),
            "findlib_packages": self.findlib_packages,
            "packages": entries,
        }
        (build_folder / "metadata.json").write_text(json.dumps(metadata, indent=2))

    def makebuildhash(self, compiler: str, buildos: str, buildtype: str, arch: str) -> str:
        hasher = hashlib.sha256()
        hasher.update(f"{compiler},{buildos},{buildtype},{arch}".encode())
        self.logger.info(
            "Building %s %s for [%s,%s,%s,%s]", self.libname, self.target_name, compiler, buildos, buildtype, arch
        )
        return f"{compiler}_{hasher.hexdigest()[:16]}"

    def set_current_conan_build_parameters(self, buildos: str, buildtype: str, compiler: str, arch: str) -> None:
        self.current_buildparameters_obj["os"] = buildos
        self.current_buildparameters_obj["buildtype"] = buildtype
        self.current_buildparameters_obj["compiler"] = CONAN_COMPILER_TYPE
        self.current_buildparameters_obj["compiler_version"] = compiler
        self.current_buildparameters_obj["libcxx"] = ""
        self.current_buildparameters_obj["arch"] = arch
        self.current_buildparameters_obj["stdver"] = ""
        self.current_buildparameters_obj["flagcollection"] = ""
        self.current_buildparameters_obj["library"] = self.libid
        self.current_buildparameters_obj["library_version"] = self.target_name

        self.current_buildparameters = [
            "-s",
            f"os={buildos}",
            "-s",
            f"build_type={buildtype}",
            "-s",
            f"compiler={CONAN_COMPILER_TYPE}",
            "-s",
            f"compiler.version={compiler}",
            "-s",
            "compiler.libcxx=",
            "-s",
            f"arch={arch}",
            "-s",
            "stdver=",
            "-s",
            "flagcollection=",
        ]

    def writeconanscript(self, buildfolder: Path) -> None:
        conanparamsstr = " ".join(self.current_buildparameters)
        with open_script(buildfolder / "conanexport.sh") as f:
            f.write("#!/bin/sh\n\n")
            f.write(f"conan export-pkg . {self.libid}/{self.target_name} -f {conanparamsstr}\n")

    def writeconanfile(self, buildfolder: Path) -> None:
        underscoredlibid = self.libid.replace("-", "_").replace("/", "_").replace(".", "_")
        with (buildfolder / "conanfile.py").open(mode="w", encoding="utf-8") as f:
            f.write("from conans import ConanFile\n")
            f.write(f"class {underscoredlibid}Conan(ConanFile):\n")
            f.write(f'    name = "{self.libid}"\n')
            f.write(f'    version = "{self.target_name}"\n')
            f.write('    settings = "os", "compiler", "build_type", "arch", "stdver", "flagcollection"\n')
            f.write(f'    description = "{self.buildconfig.description}"\n')
            f.write(f'    url = "{self.buildconfig.url}"\n')
            f.write('    license = "None"\n')
            f.write('    author = "None"\n')
            f.write("    topics = None\n")
            f.write("    def package(self):\n")
            f.write('        self.copy("lib/*", dst=".", keep_path=True)\n')
            f.write('        self.copy("metadata.json", dst=".", keep_path=False)\n')

    def _get_possible_builds(self) -> PossibleBuilds:
        if self._possible_builds is None:
            self._possible_builds = fetch_possible_builds(
                self.libid,
                self.target_name,
                lambda url: resil_get(self.http_session, url, stream=False, timeout=_TIMEOUT),
                self.logger,
            )
        return self._possible_builds

    def get_conan_hash(self, buildfolder: Path) -> str | None:
        if self.install_context.dry_run:
            return None
        target = build_target_settings(self.current_buildparameters_obj)
        return find_matching_package_id(self._get_possible_builds(), target)

    def conanproxy_login(self) -> None:
        url = f"{CONANSERVER_URL}/login"
        login_body: dict[str, Any] = defaultdict(lambda: [])
        login_body["password"] = get_ssm_param("/compiler-explorer/conanpwd")
        req_data = json.dumps(login_body)

        request = resil_post(self.http_session, url, req_data)
        if isinstance(request, dict) or not request.ok:
            error_text = request.get("text", "") if isinstance(request, dict) else request.text
            raise RuntimeError(f"Conan login failed: {error_text}")

        response = json.loads(request.content)
        self.conanserverproxy_token = response["token"]

    def save_build_logging(self, builtok: BuildStatus, logfolder: Path) -> None:
        if builtok in (BuildStatus.Failed, BuildStatus.TimedOut):
            url = f"{CONANSERVER_URL}/buildfailed"
        elif builtok == BuildStatus.Ok:
            url = f"{CONANSERVER_URL}/buildsuccess"
        else:
            return

        if self.install_context.dry_run:
            self.logger.info("Dry run: would report %s to %s", builtok.name, url)
            return

        logging_data = ""
        log_file = logfolder / "buildlog.txt"
        if log_file.exists():
            logging_data = log_file.read_text(encoding="utf-8", errors="replace")

        if builtok == BuildStatus.TimedOut:
            logging_data += "\n\nBUILD TIMED OUT!!"

        buildparameters_copy = dict(self.current_buildparameters_obj)
        buildparameters_copy["logging"] = logging_data
        buildparameters_copy["commithash"] = self.target_name

        if builtok != BuildStatus.Ok:
            buildparameters_copy["flagcollection"] = BUILD_METHOD

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.conanserverproxy_token}",
        }

        req_data = json.dumps(buildparameters_copy)
        request = resil_post(self.http_session, url, req_data, headers)
        if isinstance(request, dict) or not request.ok:
            error_text = request.get("text", "") if isinstance(request, dict) else request.text
            raise PostFailure(f"Post failure for {url}: {error_text}")

        # Failed/TimedOut add a failure row server-side; Ok deletes one. Either way the cache is stale.
        self._failed_builds = None

    def _get_failed_builds(self) -> FailedBuilds:
        if self._failed_builds is None:
            self._failed_builds = fetch_failed_builds(
                self.libid,
                self.target_name,
                lambda url: resil_get(self.http_session, url, stream=False, timeout=_TIMEOUT),
                self.logger,
            )
        return self._failed_builds

    def has_failed_before(self) -> bool:
        params = dict(self.current_buildparameters_obj)
        params["flagcollection"] = BUILD_METHOD
        return match_failed_build(self._get_failed_builds(), params, None)

    def _get_annotations_bulk(self) -> AnnotationsBulk:
        if self._annotations_bulk is None:
            self._annotations_bulk = fetch_all_annotations(
                self.libid,
                self.target_name,
                lambda url: resil_get(self.http_session, url, stream=False, timeout=_TIMEOUT),
                self.logger,
            )
        return self._annotations_bulk

    def get_build_annotations(self, buildfolder: Path) -> dict:
        if str(buildfolder) in self._annotations_cache:
            return self._annotations_cache[str(buildfolder)]

        conanhash = self.get_conan_hash(buildfolder)
        if conanhash is None:
            result: dict = defaultdict(lambda: [])
            self._annotations_cache[str(buildfolder)] = result
            return result

        bulk_entry = self._get_annotations_bulk().get(conanhash, {})
        result = dict(bulk_entry) if bulk_entry else defaultdict(lambda: [])
        self._annotations_cache[str(buildfolder)] = result
        return result

    def is_already_uploaded(self, buildfolder: Path) -> bool:
        annotations = self.get_build_annotations(buildfolder)
        if "commithash" in annotations:
            return self.target_name == annotations["commithash"]
        return False

    def set_as_uploaded(self, buildfolder: Path) -> None:
        # The package id comes from the proxy's /search index, which only knows about uploaded packages
        annotations = self.get_build_annotations(buildfolder)
        if "commithash" not in annotations:
            self.upload_builds()

        conanhash = self.get_conan_hash(buildfolder)
        if conanhash is None:
            raise RuntimeError(f"Error determining conan hash in {buildfolder}")

        self.logger.info("conanhash: %s", conanhash)
        annotations["commithash"] = self.target_name
        annotations["build_method"] = BUILD_METHOD

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.conanserverproxy_token}",
        }
        url = f"{CONANSERVER_URL}/annotations/{self.libid}/{self.target_name}/{conanhash}"

        request = resil_post(self.http_session, url, json.dumps(annotations), headers)
        if isinstance(request, dict) or not request.ok:
            error_text = request.get("text", "") if isinstance(request, dict) else request.text
            raise RuntimeError(f"Post failure for {url}: {error_text}")

        self._annotations_bulk = None

    def executeconanscript(self, buildfolder: Path) -> BuildStatus:
        try:
            if subprocess.call(["./conanexport.sh"], cwd=buildfolder, timeout=_TIMEOUT) == 0:
                self.logger.info("Export successful")
                return BuildStatus.Ok
            return BuildStatus.Failed
        except subprocess.TimeoutExpired:
            return BuildStatus.TimedOut

    def upload_builds(self) -> None:
        if self.needs_uploading > 0:
            if not self.install_context.dry_run:
                self.logger.info("Uploading cached builds")
                subprocess.check_call([
                    "conan",
                    "upload",
                    f"{self.libid}/{self.target_name}",
                    "--all",
                    "-r=ceserver",
                    "-c",
                ])
                self.logger.debug("Clearing cache to speed up next upload")
                subprocess.check_call(["conan", "remove", "-f", f"{self.libid}/{self.target_name}"])
            self.needs_uploading = 0
            self._possible_builds = None

    def build_cleanup(self, buildfolder: Path) -> None:
        if self.install_context.dry_run:
            self.logger.info("Would remove directory %s but in dry-run mode", buildfolder)
        else:
            shutil.rmtree(buildfolder, ignore_errors=True)
            self.logger.info("Removing %s", buildfolder)

    def makebuildfor(self, compiler: str, buildos: str, buildtype: str, arch: str, staging: StagingDir) -> BuildStatus:
        ocaml_version = self.get_ocaml_version(compiler)
        if ocaml_version is None:
            self.logger.info("Can't determine the OCaml version of %s, skipping", compiler)
            return BuildStatus.Skipped
        if ocaml_version < self.min_ocaml_version:
            self.logger.debug("Skipping %s (older than %s)", compiler, self.min_ocaml_version)
            return BuildStatus.Skipped

        combined_hash = self.makebuildhash(compiler, buildos, buildtype, arch)
        build_folder = staging.path / combined_hash
        build_folder.mkdir(parents=True, exist_ok=True)
        log_folder = build_folder / "log"
        log_folder.mkdir(exist_ok=True)
        log_file = log_folder / "buildlog.txt"

        self.set_current_conan_build_parameters(buildos, buildtype, compiler, arch)
        self.writeconanfile(build_folder)

        if not self.forcebuild and self.has_failed_before():
            self.logger.info("Build has failed before, not re-attempting")
            return BuildStatus.Skipped

        if self.is_already_uploaded(build_folder):
            self.logger.info("Build already uploaded")
            if not self.forcebuild:
                return BuildStatus.Skipped

        # Log in before anything that can fail: save_build_logging needs the token
        if not self.install_context.dry_run and not self.conanserverproxy_token:
            self.conanproxy_login()

        try:
            built = self.build_in_switch(compiler, ocaml_version, staging, log_file)
        except subprocess.TimeoutExpired:
            self.save_build_logging(BuildStatus.TimedOut, log_folder)
            return BuildStatus.TimedOut
        if built is None:
            self.save_build_logging(BuildStatus.Failed, log_folder)
            return BuildStatus.Failed

        packages, switch_lib, stdlib = built
        try:
            self.write_package(build_folder, compiler, ocaml_version, packages, switch_lib, stdlib)
        except PackagingError as e:
            with log_file.open("a", encoding="utf-8") as log:
                log.write(f"{e}\n")
            self.logger.error("%s", e)
            self.save_build_logging(BuildStatus.Failed, log_folder)
            return BuildStatus.Failed

        self.writeconanscript(build_folder)
        if not self.install_context.dry_run:
            export_status = self.executeconanscript(build_folder)
            if export_status == BuildStatus.Ok:
                self.needs_uploading += 1
                self.set_as_uploaded(build_folder)
            self.save_build_logging(export_status, log_folder)
            if export_status != BuildStatus.Ok:
                return export_status
        else:
            self.logger.info("Dry run: would export package from %s", build_folder)

        self.build_cleanup(build_folder)
        return BuildStatus.Ok

    def makebuild(self, buildfor: str) -> list[int]:
        """Build the library for all compilers, or one.

        Args:
            buildfor: A compiler id, "forceall" to rebuild everything, or empty for everything not yet built.

        Returns:
            [succeeded, skipped, failed] counts.
        """
        builds_failed = 0
        builds_succeeded = 0
        builds_skipped = 0

        if buildfor:
            self.forcebuild = True

        if buildfor == "forceall":
            checkcompiler = ""
        else:
            checkcompiler = buildfor
            if checkcompiler and checkcompiler not in self.compilerprops:
                self.logger.error("Unknown compiler %s", checkcompiler)
                return [0, 0, 1]

        with self.install_context.new_staging_dir() as staging:
            self._opam_root = None
            for compiler in self.compilerprops:
                if checkcompiler and compiler != checkcompiler:
                    continue

                if compiler in self.buildconfig.skip_compilers:
                    self.logger.debug("Skipping %s (in skip_compilers)", compiler)
                    continue

                if "exe" not in self.compilerprops[compiler]:
                    self.logger.debug("Skipping %s (no exe)", compiler)
                    continue

                for buildos in BUILD_SUPPORTED_OS:
                    for buildtype in BUILD_SUPPORTED_BUILDTYPE:
                        for arch in BUILD_SUPPORTED_ARCH:
                            buildstatus = self.makebuildfor(compiler, buildos, buildtype, arch, staging)
                            if buildstatus == BuildStatus.Ok:
                                builds_succeeded += 1
                            elif buildstatus == BuildStatus.Skipped:
                                builds_skipped += 1
                            else:
                                builds_failed += 1

                if builds_succeeded > 0:
                    self.upload_builds()

        return [builds_succeeded, builds_skipped, builds_failed]
