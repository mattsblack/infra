# OCaml Library Building

How OCaml libraries are built and packaged for Compiler Explorer. The design follows Go
(`docs/go_library_building.md`): one Conan package per (library, version, compiler), consumed by
CE at compile time.

## Background

OCaml compiled interfaces (`.cmi`) and cross-module optimisation info (`.cmx`) are checked by
digest against the exact compiler and stdlib that produced them. A library built with 5.2.0 can't
be used by 5.1.1, and flambda and non-flambda builds of one release are not interchangeable either.
So every CE compiler id gets its own build.

## Build process

For each compiler whose version is at least `min_ocaml_version` (default 4.08.0):

1. Create an opam root in the staging dir (once per library version), using `opam_repository`
   (default https://opam.ocaml.org).
2. Create a switch `ce-<compiler>` with `ocaml-system.<version>`, with the CE compiler's `bin/`
   first on `PATH`. opam builds against the existing installation and doesn't rebuild the
   compiler. `ocaml-system` packages don't write into the compiler's own directory.
3. `opam install ocamlfind <opam_package>.<version>`. opam resolves and builds dependencies.
4. `ocamlfind query -r -predicates native` on the `findlib` packages gives every findlib package
   needed, in dependency (link) order, with its directory, native archives and linkopts.
5. Directories of packages that live in the switch are copied to `lib/` in the package. Packages
   that ship with the compiler (`unix`, `str`, `threads`...) aren't copied. They're recorded
   relative to the stdlib (`+unix`) and their archives by bare name, which ocamlopt finds through
   its load path.
6. Write `metadata.json`, export with `conan export-pkg` and upload.

## Package contents

```
lib/
  yojson/
    yojson.cmi yojson.cmx yojson.cmxa yojson.a META ...
metadata.json
```

```json
{
  "opam_package": "yojson",
  "version": "2.2.2",
  "compiler": "ocaml5200",
  "ocaml_version": "5.2.0",
  "findlib_packages": ["yojson"],
  "packages": [
    {"name": "yojson", "dir": "lib/yojson", "archives": ["lib/yojson/yojson.cmxa"], "linkopts": []}
  ]
}
```

At compile time CE adds `-I <dir>` for each package, so `ocamlopt -S -c` can see the interfaces.
For binaries and execution it also passes the archives, in order, before the source file. Packages
are de-duplicated by findlib name across all selected libraries, so two libraries that share a
dependency don't link it twice.

## YAML configuration

```yaml
ocaml:
  yojson:
    build_type: opam
    type: opam
    targets:
    - 2.2.2
  fmt_tty:
    build_type: opam
    type: opam
    opam_package: fmt
    findlib: [fmt, fmt.tty]
    targets:
    - 0.9.0
```

Fields:

- `opam_package` (optional): opam package name. Defaults to the library id.
- `findlib` (optional): findlib package(s) to make available. Defaults to the library id.
- `min_ocaml_version` (optional): older compilers are skipped. Defaults to 4.08.0.
- `opam` (optional): path to the opam binary. Defaults to
  `/opt/compiler-explorer/opam-2.3.0/opam`, installed via `ce_install install tools/opam`.
- `opam_repository` (optional): repository URL, e.g. a pinned git commit for reproducible builds.

The Conan package name is `ocaml_<id>` and the Conan compiler type is `ocaml`
(registered in `init/settings.yml`). CE's `etc/config/ocaml.amazon.properties` must list the
library with `lookupname=ocaml_<id>` and `packagedheaders=true`.

## Limitations

- Only native-code (ocamlopt) artifacts are used; CE has no bytecode compilers.
- ppx rewriters aren't wired up: CE doesn't pass `-ppx`, so libraries whose use requires a ppx
  won't work beyond their runtime part.
- Libraries whose stubs link against system C libraries (e.g. zarith and libgmp) need those
  libraries on the CE runtime machines.
- If two selected libraries ship different versions of the same dependency, the first one wins.
  This can produce "inconsistent assumptions" errors.

## CLI usage

```bash
ce_install install tools/opam
ce_install --dry-run build 'libraries/ocaml/yojson' --buildfor ocaml5200
ce_install build 'libraries/ocaml'
```
