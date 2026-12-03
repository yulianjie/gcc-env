# Platform notes

`ge` runs natively on Linux, macOS and Windows (MinGW-w64), and inside WSL
like any other Linux distribution. Platform-specific details:

## Linux

- Default sysroot: **glibc 2.17**, the conda-forge default, for broad
  compatibility. Use `--sysroot 2.28` or `2.39` when you need newer glibc APIs.
  The sysroot is used at compile and link time only: conda-forge packages, and
  therefore everything built with `ge`, run against the target machine's own
  glibc, which must be at least that version.
- Native `x86_64` and `aarch64` are supported.
- glibc distributions only: the pinned micromamba and the standalone
  installer's CPython are glibc builds, so Alpine and other musl systems are
  not supported (use a glibc container).
- WSL is a normal Linux platform; the same commands work unchanged.

## macOS

- conda-forge's native GCC packages start at **15.2**, so the default is GCC 15.
  Use `--gcc 15.2.0` or newer explicitly; older GCC versions are not available
  for macOS from conda-forge.
- `arm64` and `x86_64` are supported.
- The `static` runtime policy is the default. conda-forge's GCC links against
  the system **libc++** (there is no conda `libstdc++` on macOS), so `static`
  only adds `-static-libgcc` here. `ge doctor` does not flag `libc++.1.dylib`;
  it only warns when `libstdc++.6.dylib` (a non-default runtime) or `libgcc_s`
  dylibs remain.
- `ge bundle` works for dynamically linked applications; `install_name_tool`
  and `codesign` require Xcode command line tools.

## Windows

- Native **MinGW-w64 (UCRT)** GCC is installed from `gcc_win-64`/`gxx_win-64`.
  This is not MSVC: it produces native Windows executables with the MinGW ABI.
- `x86_64` only. Use WSL to *run* a Linux toolchain on Windows (on Windows on
  ARM that is the only way). *Packing* a Linux toolchain for another machine
  works natively on any Windows host, though: `ge pack --platform linux-64`
  (or `linux-aarch64`) downloads without extracting anything, and the archive
  is imported on the Linux machine with `ge import` (see
  [Offline environments](offline.md)).
- The default static runtime produces an `.exe` whose only imports are Windows
  UCRT functions, making it easy to distribute.
- `ge shell` starts PowerShell (or `cmd` if PowerShell is unavailable) with the
  environment applied. `ge activate --shell powershell` prints code for
  `Invoke-Expression`.
- The standalone installer needs PowerShell 5.1+ and `tar.exe` (Windows 10
  1803+). Its `ge.exe` is the launcher pip generates, so no `.cmd` wrapper is
  involved; `x86_64` only, as above.
