# Runtime policies and portability

How `ge` makes the binaries you build run on other machines: the three runtime
linking policies, `ge doctor` for diagnosing a binary, and `ge bundle` for a
relocatable distribution folder.

## The `libstdc++.so.6` problem

A binary linked with GCC 13/14/15 may require `GLIBCXX_3.4.32` (or newer), while
the target machine's `/usr/lib/.../libstdc++.so.6` only provides an older
version. The usual results are:

```text
./app: /lib/x86_64-linux-gnu/libstdc++.so.6: version `GLIBCXX_3.4.32' not found
./app: /lib/x86_64-linux-gnu/libstdc++.so.6: version `CXXABI_1.3.15' not found
```

Setting `LD_LIBRARY_PATH` globally or shipping a newer libstdc++ "somewhere"
often breaks other applications. `ge` gives you three explicit policies:

| Policy | What happens | Best for |
| --- | --- | --- |
| `static` (default) | Adds `-static-libstdc++ -static-libgcc` when linking (`-static` too on Windows; only `-static-libgcc` on macOS, where conda-forge's GCC uses the system libc++). Shared-library targets (`-shared`) get no static runtime, because GCC links those with `-shared-libgcc` by default so exceptions unwind across library boundaries; an explicit `--runtime static` combined with `-shared` prints a warning. | Shipping standalone tools; maximum compatibility. |
| `shared` | Normal dynamic linking. conda's GCC adds an RPATH to the environment's `lib`, so it runs locally. | Debugging, plugins, shared-library-heavy projects. |
| `bundle` | Dynamic linking plus a relative RPATH (`$ORIGIN/../lib` on Linux, `@loader_path/../lib` on macOS). Then `ge bundle` copies the exact runtime libraries. | Applications that must ship their C++ runtime but stay dynamically linked. |

Choose per command or when creating the environment:

```console
ge create gcc14 --gcc 14
ge create gcc14-shared --gcc 14 --runtime shared

ge c++ --env gcc14 --runtime static -- main.cpp -o app
ge c++ --env gcc14 --runtime shared -- main.cpp -o app-shared
ge c++ --env gcc14 --runtime bundle -- main.cpp -o app-bundle
```

## Diagnosing binaries with `ge doctor`

`ge doctor` is the source of truth:

```console
$ ge doctor gcc13
   ✓  environment gcc13 (Linux x86_64)
   ✓  compiler: ~/.ge/envs/gcc13/conda/bin/x86_64-conda-linux-gnu-cc
   ✓  compiled a C++20 filesystem/format probe
   ✓  maximum GLIBC symbol: GLIBC_2.17
   ✓  GLIBC requirements fit the target (2.17)
   ✓  no libstdc++.so.6 dependency (static runtime); portable across ...
   ✓  Python venv: .../venv/bin/python (3.12.3)
   ✓  uv-installed tool: cmake
   ✓  uv-installed tool: ninja
ok doctor passed
```

Inspect an existing binary instead of compiling a probe:

```console
ge doctor gcc13 --binary ./app
ge doctor gcc13 --binary ./app --target-glibc 2.17 --json
```

`ge doctor` exits non-zero only on errors, making it usable in CI. It reports:

- the maximum `GLIBC_*` requirement versus the sysroot target;
- the maximum `GLIBCXX_*` / `CXXABI_*` requirement versus the system
  libstdc++ (on Linux);
- development RPATHs;
- MinGW runtime DLL dependencies on Windows;
- missing Python/uv tooling.

The `GLIBC_*`/`GLIBCXX_*`/`CXXABI_*` requirements are read from the binary's
version-needs section with `readelf`. When `readelf` is unavailable (or the
section is missing), they are extracted heuristically from the raw bytes and
may be *higher* than the real requirement, so `ge doctor` reports those lines
as `warn` rather than `ok`, and `--json` carries `version_source`
(`readelf`, `raw-scan`, or `none`).

The `GLIBC_*` check is the glibc counterpart of the libstdc++ problem, with one
difference: unlike `libstdc++`, glibc cannot be shipped next to a binary.
`sysroot_linux-64` is a *link-time* target — its headers and libraries cap the
glibc symbol versions the compiler emits (2.17 by default), which is why
binaries built with `ge` run on any distribution with a newer glibc — but every
binary still starts through the system's own `ld-linux` and `libc.so.6`,
exactly like every conda-forge package. When the target machine's glibc is
older than the symbols a binary needs, the fixes are an older `--sysroot` for
the toolchain or a fully static link (`ge c++ -- -static …`, with the usual
caveats: `dlopen` then does not work and NSS functions such as `getaddrinfo`
still expect a matching glibc on the target), never a bundled `libc.so.6`.

## Creating a portable bundle

```console
ge c++ --env gcc13 --runtime bundle -- app.cpp -o app
ge bundle ./app --env gcc13 --dest ./dist

find ./dist
# dist/bin/app
# dist/lib/libstdc++.so.6
# dist/lib/libgcc_s.so.1
```

`ge bundle` copies the binary into `bin/` and then the **transitive closure**
of its dependencies — `DT_NEEDED` on ELF, `LC_LOAD_DYLIB` on Mach-O, the import
table on PE — into `lib/` (next to the `.exe` on Windows), re-inspecting every
copied library so nothing is missed. System libraries (glibc, `libc++`, the
Windows system/UCRT DLLs) are the boundary. Each copied library gets its
RPATH/install name rewritten to point at its siblings: `$ORIGIN` on Linux,
`@rpath/<name>` plus `@loader_path` on macOS. A non-system dependency that is
not in the environment is reported with a `warn` and must be provided by the
target system.

On Linux, `ge bundle` uses `patchelf` (installed in the environment) to replace
the absolute development RPATH with `$ORIGIN/../lib`. On macOS it uses
`install_name_tool` and ad-hoc codesigning when available. On Windows it copies
the required MinGW DLLs next to the `.exe`. `--force` replaces only `bin/` and
`lib/` inside an existing destination (see [Commands](commands.md)).
