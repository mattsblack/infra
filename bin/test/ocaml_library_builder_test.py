"""Tests for ocaml_library_builder module."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from lib.library_build_config import LibraryBuildConfig
from lib.ocaml_library_builder import (
    BuildStatus,
    FindlibPackage,
    OCamlLibraryBuilder,
    PackagingError,
    clear_properties_cache,
    format_ocaml_version,
    layout_packages,
    parse_findlib_query,
    parse_ocaml_version,
)


@pytest.fixture(autouse=True)
def clear_props_cache():
    clear_properties_cache()
    yield
    clear_properties_cache()


def make_build_config(extra: dict | None = None) -> MagicMock:
    values = {"build_type": "opam", **(extra or {})}
    config = MagicMock(spec=LibraryBuildConfig)
    config.build_type = "opam"
    config.description = ""
    config.url = "None"
    config.skip_compilers = []
    config.config_get = lambda key, default="": values.get(key, default)
    return config


def make_builder(
    compilers: dict | None = None,
    libraries: dict | None = None,
    extra: dict | None = None,
    dry_run: bool = False,
) -> OCamlLibraryBuilder:
    if compilers is None:
        compilers = {"ocaml5200": {"exe": "/opt/compiler-explorer/ocaml-5.2.0/bin/ocamlopt", "semver": "5.2.0"}}
    install_context = MagicMock()
    install_context.dry_run = dry_run
    with patch("lib.ocaml_library_builder.get_properties_compilers_and_libraries") as mock_props:
        mock_props.return_value = (compilers, libraries or {})
        return OCamlLibraryBuilder(MagicMock(), "ocaml", "yojson", "2.2.2", install_context, make_build_config(extra))


class TestVersionHelpers:
    def test_parse_plain(self):
        assert parse_ocaml_version("5.2.0") == (5, 2, 0)

    def test_parse_flambda_semver(self):
        assert parse_ocaml_version("4.14.1-flambda") == (4, 14, 1)

    def test_parse_two_components(self):
        assert parse_ocaml_version("4.08") == (4, 8, 0)

    def test_parse_garbage(self):
        assert parse_ocaml_version("trunk") is None

    def test_format_pads_4x_minor(self):
        assert format_ocaml_version((4, 8, 1)) == "4.08.1"
        assert format_ocaml_version((4, 14, 2)) == "4.14.2"

    def test_format_5x_unpadded(self):
        assert format_ocaml_version((5, 2, 0)) == "5.2.0"


class TestParseFindlibQuery:
    def test_parses_fields(self):
        output = "seq\t/sw/lib/seq\t\t\nyojson\t/sw/lib/yojson\tyojson.cmxa\t\n"
        assert parse_findlib_query(output) == [
            FindlibPackage("seq", "/sw/lib/seq", [], []),
            FindlibPackage("yojson", "/sw/lib/yojson", ["yojson.cmxa"], []),
        ]

    def test_multiple_archives_and_linkopts(self):
        output = "foo\t/sw/lib/foo\ta.cmxa b.cmxa\t-cclib -lgmp\n"
        assert parse_findlib_query(output) == [
            FindlibPackage("foo", "/sw/lib/foo", ["a.cmxa", "b.cmxa"], ["-cclib", "-lgmp"])
        ]

    def test_drops_duplicates_keeping_first(self):
        output = "a\t/x\t\t\nb\t/y\t\t\na\t/x\t\t\n"
        assert [p.name for p in parse_findlib_query(output)] == ["a", "b"]

    def test_ignores_blank_lines(self):
        assert parse_findlib_query("\n\n") == []

    def test_rejects_malformed_line(self):
        with pytest.raises(ValueError, match="Unexpected ocamlfind output"):
            parse_findlib_query("just-a-name\n")


class TestLayoutPackages:
    def test_switch_packages_are_copied(self, tmp_path: Path):
        switch_lib = tmp_path / "sw" / "lib"
        stdlib = tmp_path / "ocaml" / "lib" / "ocaml"
        packages = [
            FindlibPackage("yojson", str(switch_lib / "yojson"), ["yojson.cmxa"]),
            FindlibPackage("fmt.tty", str(switch_lib / "fmt" / "tty"), ["fmt_tty.cmxa"]),
        ]
        entries, to_copy = layout_packages(packages, switch_lib, stdlib)
        assert to_copy == {"yojson", "fmt"}
        assert entries == [
            {"name": "yojson", "dir": "lib/yojson", "archives": ["lib/yojson/yojson.cmxa"], "linkopts": []},
            {"name": "fmt.tty", "dir": "lib/fmt/tty", "archives": ["lib/fmt/tty/fmt_tty.cmxa"], "linkopts": []},
        ]

    def test_stdlib_packages_use_plus_syntax(self, tmp_path: Path):
        switch_lib = tmp_path / "sw" / "lib"
        stdlib = tmp_path / "ocaml" / "lib" / "ocaml"
        packages = [
            FindlibPackage("unix", str(stdlib / "unix"), ["unix.cmxa"]),
            FindlibPackage("str", str(stdlib), ["str.cmxa"]),
        ]
        entries, to_copy = layout_packages(packages, switch_lib, stdlib)
        assert to_copy == set()
        assert entries[0] == {"name": "unix", "dir": "+unix", "archives": ["unix.cmxa"], "linkopts": []}
        assert entries[1] == {"name": "str", "dir": "+", "archives": ["str.cmxa"], "linkopts": []}

    def test_package_elsewhere_is_an_error(self, tmp_path: Path):
        packages = [FindlibPackage("odd", "/usr/lib/odd", [])]
        with pytest.raises(PackagingError, match="outside both"):
            layout_packages(packages, tmp_path / "sw" / "lib", tmp_path / "stdlib")


class TestInit:
    def test_defaults(self):
        builder = make_builder()
        assert builder.libid == "ocaml_yojson"
        assert builder.opam_package == "yojson"
        assert builder.findlib_packages == ["yojson"]
        assert builder.min_ocaml_version == (4, 8, 0)

    def test_overrides(self):
        builder = make_builder(extra={"opam_package": "ppx_deriving_yojson", "findlib": "ppx_deriving_yojson.runtime"})
        assert builder.opam_package == "ppx_deriving_yojson"
        assert builder.findlib_packages == ["ppx_deriving_yojson.runtime"]

    def test_findlib_list(self):
        builder = make_builder(extra={"findlib": ["fmt", "fmt.tty"]})
        assert builder.findlib_packages == ["fmt", "fmt.tty"]

    def test_invalid_min_version(self):
        with pytest.raises(RuntimeError, match="min_ocaml_version"):
            make_builder(extra={"min_ocaml_version": "new"})

    def test_description_from_properties(self):
        builder = make_builder(
            libraries={"yojson": {"name": "Yojson", "url": "https://github.com/ocaml-community/yojson"}}
        )
        assert builder.buildconfig.description == "Yojson"
        assert builder.buildconfig.url == "https://github.com/ocaml-community/yojson"


class TestOcamlVersion:
    def test_from_semver(self):
        builder = make_builder(compilers={"c": {"exe": "/x/ocamlopt", "semver": "4.14.1-flambda"}})
        assert builder.get_ocaml_version("c") == (4, 14, 1)

    @patch("lib.ocaml_library_builder.subprocess.run")
    def test_falls_back_to_running_compiler(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="5.1.1\n")
        builder = make_builder(compilers={"c": {"exe": "/x/ocamlopt"}})
        assert builder.get_ocaml_version("c") == (5, 1, 1)
        assert mock_run.call_args[0][0] == ["/x/ocamlopt", "-version"]

    @patch("lib.ocaml_library_builder.subprocess.run", side_effect=OSError("missing"))
    def test_unknown_when_compiler_wont_run(self, _mock_run):
        builder = make_builder(compilers={"c": {"exe": "/x/ocamlopt"}})
        assert builder.get_ocaml_version("c") is None


class TestOpamEnv:
    def test_puts_compiler_first_and_strips_overrides(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("OCAMLLIB", "/elsewhere")
        monkeypatch.setenv("OPAMSWITCH", "other")
        monkeypatch.setenv("PATH", "/usr/bin")
        env = make_builder().opam_env(tmp_path / "root", Path("/opt/ocaml/bin"))
        assert env["OPAMROOT"] == str(tmp_path / "root")
        assert env["PATH"].startswith("/opt/ocaml/bin")
        assert env["OPAMYES"] == "1"
        assert "OCAMLLIB" not in env
        assert "OPAMSWITCH" not in env


class TestBuildInSwitch:
    @patch("lib.ocaml_library_builder.subprocess.run")
    def test_runs_opam_steps(self, mock_run, tmp_path: Path):
        def fake_run(args, **_kwargs):
            if args[1] == "var":
                stdout = "/root/ce-ocaml5200/lib\n" if args[-1] == "lib" else "/opt/ocaml/lib/ocaml\n"
            elif "ocamlfind" in args:
                stdout = "yojson\t/root/ce-ocaml5200/lib/yojson\tyojson.cmxa\t\n"
            else:
                stdout = ""
            return MagicMock(returncode=0, stdout=stdout, stderr="")

        mock_run.side_effect = fake_run
        staging = MagicMock()
        staging.path = tmp_path
        log_file = tmp_path / "log.txt"

        builder = make_builder()
        result = builder.build_in_switch("ocaml5200", (5, 2, 0), staging, log_file)

        assert result is not None
        packages, switch_lib, stdlib = result
        assert [p.name for p in packages] == ["yojson"]
        assert switch_lib == Path("/root/ce-ocaml5200/lib")
        assert stdlib == Path("/opt/ocaml/lib/ocaml")

        commands = [call[0][0][1:] for call in mock_run.call_args_list]
        assert commands[0][0] == "init"
        assert ["switch", "create", "ce-ocaml5200", "ocaml-system.5.2.0"] in commands
        assert ["install", "--switch", "ce-ocaml5200", "ocamlfind", "yojson.2.2.2"] in commands
        assert "$ " in log_file.read_text()

    @patch("lib.ocaml_library_builder.subprocess.run")
    def test_failed_install_returns_none(self, mock_run, tmp_path: Path):
        def fake_run(args, **_kwargs):
            failed = args[1] == "install"
            return MagicMock(returncode=1 if failed else 0, stdout="", stderr="no solution")

        mock_run.side_effect = fake_run
        staging = MagicMock()
        staging.path = tmp_path
        assert make_builder().build_in_switch("ocaml5200", (5, 2, 0), staging, tmp_path / "log.txt") is None

    @patch("lib.ocaml_library_builder.subprocess.run")
    def test_opam_root_initialised_once(self, mock_run, tmp_path: Path):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="")
        mock_run.side_effect = None
        staging = MagicMock()
        staging.path = tmp_path
        builder = make_builder()
        builder._opam_root = tmp_path / "existing"
        builder.build_in_switch("ocaml5200", (5, 2, 0), staging, tmp_path / "log.txt")
        assert all(call[0][0][1] != "init" for call in mock_run.call_args_list)


class TestWritePackage:
    def test_copies_dirs_and_writes_metadata(self, tmp_path: Path):
        switch_lib = tmp_path / "sw" / "lib"
        (switch_lib / "yojson").mkdir(parents=True)
        (switch_lib / "yojson" / "yojson.cmxa").write_text("x")
        (switch_lib / "unrelated").mkdir()
        stdlib = tmp_path / "stdlib"
        build_folder = tmp_path / "build"
        build_folder.mkdir()

        packages = [
            FindlibPackage("unix", str(stdlib / "unix"), ["unix.cmxa"]),
            FindlibPackage("yojson", str(switch_lib / "yojson"), ["yojson.cmxa"]),
        ]
        make_builder().write_package(build_folder, "ocaml5200", (5, 2, 0), packages, switch_lib, stdlib)

        assert (build_folder / "lib" / "yojson" / "yojson.cmxa").exists()
        assert not (build_folder / "lib" / "unrelated").exists()
        metadata = json.loads((build_folder / "metadata.json").read_text())
        assert metadata["opam_package"] == "yojson"
        assert metadata["version"] == "2.2.2"
        assert metadata["ocaml_version"] == "5.2.0"
        assert metadata["findlib_packages"] == ["yojson"]
        assert [p["name"] for p in metadata["packages"]] == ["unix", "yojson"]


class TestConanFiles:
    def test_conanfile_packages_lib_and_metadata(self, tmp_path: Path):
        builder = make_builder()
        builder.writeconanfile(tmp_path)
        content = (tmp_path / "conanfile.py").read_text()
        assert 'name = "ocaml_yojson"' in content
        assert 'self.copy("lib/*"' in content
        assert 'self.copy("metadata.json"' in content

    def test_build_parameters(self, tmp_path: Path):
        builder = make_builder()
        builder.set_current_conan_build_parameters("Linux", "Debug", "ocaml5200", "x86_64")
        assert builder.current_buildparameters_obj["compiler"] == "ocaml"
        assert builder.current_buildparameters_obj["compiler_version"] == "ocaml5200"
        assert builder.current_buildparameters_obj["library"] == "ocaml_yojson"
        builder.writeconanscript(tmp_path)
        script = (tmp_path / "conanexport.sh").read_text()
        assert "conan export-pkg . ocaml_yojson/2.2.2 -f" in script
        assert "compiler=ocaml" in script


class TestMakebuildfor:
    def _staging(self, tmp_path: Path) -> MagicMock:
        staging = MagicMock()
        staging.path = tmp_path
        return staging

    def test_skips_old_compilers(self, tmp_path: Path):
        builder = make_builder(compilers={"ocaml4071": {"exe": "/x/ocamlopt", "semver": "4.07.1"}})
        status = builder.makebuildfor("ocaml4071", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.Skipped

    def test_skips_previous_failures(self, tmp_path: Path):
        builder = make_builder()
        with patch.object(builder, "has_failed_before", return_value=True):
            status = builder.makebuildfor("ocaml5200", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.Skipped

    def test_failed_build_is_reported(self, tmp_path: Path):
        builder = make_builder()
        with (
            patch.object(builder, "has_failed_before", return_value=False),
            patch.object(builder, "is_already_uploaded", return_value=False),
            patch.object(builder, "conanproxy_login"),
            patch.object(builder, "build_in_switch", return_value=None),
            patch.object(builder, "save_build_logging") as mock_save,
        ):
            status = builder.makebuildfor("ocaml5200", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.Failed
        assert mock_save.call_args[0][0] == BuildStatus.Failed

    def test_timeout_is_reported(self, tmp_path: Path):
        builder = make_builder()
        with (
            patch.object(builder, "has_failed_before", return_value=False),
            patch.object(builder, "is_already_uploaded", return_value=False),
            patch.object(builder, "conanproxy_login"),
            patch.object(builder, "build_in_switch", side_effect=subprocess.TimeoutExpired("opam", 1)),
            patch.object(builder, "save_build_logging") as mock_save,
        ):
            status = builder.makebuildfor("ocaml5200", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.TimedOut
        assert mock_save.call_args[0][0] == BuildStatus.TimedOut

    def test_packaging_error_fails_build(self, tmp_path: Path):
        builder = make_builder()
        built = ([FindlibPackage("odd", "/usr/lib/odd", [])], tmp_path / "sw", tmp_path / "stdlib")
        with (
            patch.object(builder, "has_failed_before", return_value=False),
            patch.object(builder, "is_already_uploaded", return_value=False),
            patch.object(builder, "conanproxy_login"),
            patch.object(builder, "build_in_switch", return_value=built),
            patch.object(builder, "save_build_logging") as mock_save,
        ):
            status = builder.makebuildfor("ocaml5200", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.Failed
        assert mock_save.call_args[0][0] == BuildStatus.Failed

    def test_dry_run_success(self, tmp_path: Path):
        builder = make_builder(dry_run=True)
        switch_lib = tmp_path / "sw"
        (switch_lib / "yojson").mkdir(parents=True)
        built = ([FindlibPackage("yojson", str(switch_lib / "yojson"), ["yojson.cmxa"])], switch_lib, tmp_path / "std")
        with (
            patch.object(builder, "has_failed_before", return_value=False),
            patch.object(builder, "build_in_switch", return_value=built),
            patch.object(builder, "executeconanscript") as mock_export,
        ):
            status = builder.makebuildfor("ocaml5200", "Linux", "Debug", "x86_64", self._staging(tmp_path))
        assert status == BuildStatus.Ok
        mock_export.assert_not_called()


class TestMakebuild:
    def test_unknown_compiler(self):
        assert make_builder().makebuild("nope") == [0, 0, 1]

    def test_counts_and_filters(self):
        compilers = {
            "ocaml5200": {"exe": "/a/ocamlopt", "semver": "5.2.0"},
            "ocaml5100": {"exe": "/b/ocamlopt", "semver": "5.1.0"},
            "noexe": {"semver": "5.0.0"},
        }
        builder = make_builder(compilers=compilers)
        builder.buildconfig.skip_compilers = ["ocaml5100"]
        builder.install_context.new_staging_dir.return_value.__enter__.return_value = MagicMock()
        with (
            patch.object(builder, "makebuildfor", return_value=BuildStatus.Ok) as mock_build,
            patch.object(builder, "upload_builds"),
        ):
            assert builder.makebuild("") == [1, 0, 0]
        assert mock_build.call_args[0][0] == "ocaml5200"
