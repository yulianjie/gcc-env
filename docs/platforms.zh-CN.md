# 平台说明

`ge` 原生支持 Linux、macOS 和 Windows（MinGW-w64），在 WSL 中与普通 Linux
完全一致。各平台的细节：

## Linux

- 默认 sysroot 为 **glibc 2.17**，兼容性最广；需要更新的 glibc API 时可用
  `--sysroot 2.28` 或 `2.39`。sysroot 只在编译和链接时使用：conda-forge 的包，
  以及用 `ge` 编出来的所有程序，运行时都用目标机器自己的 glibc（版本不低于
  该值）。
- 支持 `x86_64` 和 `aarch64`。
- 仅限 glibc 发行版：钉住版本的 micromamba 和独立安装器的 CPython 都是 glibc
  构建，Alpine 等 musl 系统不支持（请使用 glibc 容器）。
- WSL 就是普通 Linux，命令完全一致。

## macOS

- conda-forge 的原生 GCC 从 **15.2** 开始，因此默认 GCC 15；更老的版本在
  macOS 上没有 conda-forge 包。
- 支持 `arm64` 和 `x86_64`。
- 默认使用 `static` 运行时策略。conda-forge 的 GCC 链接系统 **libc++**
  （macOS 上没有 conda 的 `libstdc++`），因此 `static` 在这里只加
  `-static-libgcc`。`ge doctor` 不会对 `libc++.1.dylib` 报警；只有残留
  `libstdc++.6.dylib`（非默认运行时）或 `libgcc_s` dylib 时才会警告。
- `ge bundle` 适用于动态链接的应用；`install_name_tool` 和 `codesign` 需要
  Xcode Command Line Tools。

## Windows

- 原生 **MinGW-w64（UCRT）** GCC，来自 `gcc_win-64`/`gxx_win-64`，不是 MSVC。
- 仅支持 `x86_64`。要在 Windows 上*运行* Linux 工具链请使用 WSL（Windows on
  ARM 只能这样）。不过，为其他机器*打包* Linux 工具链在任何 Windows 主机上
  都可以原生完成：`ge pack --platform linux-64`（或 `linux-aarch64`）只下载、
  不解压任何东西，压缩包在 Linux 机器上用 `ge import` 导入即可（见
  [离线环境](offline.zh-CN.md)）。
- 默认静态运行时生成的 `.exe` 只依赖 Windows UCRT，便于分发。
- `ge shell` 会启动 PowerShell（不可用时用 `cmd`）并注入环境。
  `ge activate --shell powershell` 打印可供 `Invoke-Expression` 使用的代码。
- 独立安装器需要 PowerShell 5.1+ 和 `tar.exe`（Windows 10 1803+）。它的
  `ge.exe` 就是 pip 生成的启动器，不涉及任何 `.cmd` 包装；同样仅支持
  `x86_64`。
