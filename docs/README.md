# gcc-env documentation

`ge` is a cross-platform GCC/C++ toolchain manager built on conda-forge and uv.
The [project README](../README.md) covers the highlights, installation and a
quick start; these guides cover everything else.

| Guide | What it covers |
| --- | --- |
| [Installation](installation.md) | Requirements, the standalone installer (no Python needed), uv/pipx/pip, updating and uninstalling, how the bootstrap downloads are pinned and verified. |
| [Commands](commands.md) | Every `ge` command with its options, command abbreviations, and the notes worth knowing. |
| [How it works](how-it-works.md) | The `~/.ge` layout, what `ge create` does, activation and the compiler shims, global activation and prompts, CMake projects. |
| [Runtime and portability](runtime.md) | The `libstdc++.so.6` problem, the `static`/`shared`/`bundle` policies, `ge doctor`, and relocatable bundles. |
| [Configuration](configuration.md) | `config.toml`, every `GE_*` environment variable, conda mirrors, self-signed certificates. |
| [Offline environments](offline.md) | `ge pack` and `ge import`: a whole toolchain in one archive, across operating systems, without network access. |
| [Platform notes](platforms.md) | Linux (glibc sysroot, aarch64, WSL), macOS (GCC 15, libc++), Windows (MinGW-w64 UCRT). |
| [Development](development.md) | Running the tests, project layout, CI/CD and releases, limitations. |

[中文文档](README.zh-CN.md)
