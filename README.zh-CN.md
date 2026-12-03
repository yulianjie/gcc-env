# gcc-env（`ge`）

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml)
[![Release](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**任意版本的 GCC，在 Linux、macOS 或 Windows 上一条命令安装，各版本相互隔离，编出的二进制能在别的机器上直接运行。**

`ge` 是基于 conda-forge 和 uv 的跨平台 GCC/C++ 工具链管理器。它把每个 GCC 版本安装到 `~/.ge` 下的独立前缀中，为每个工具链创建由 uv 管理的 Python 构建环境（CMake、Ninja 等），切换编译器只需一条命令。同时它专门处理令人头疼的 `libstdc++.so.6: version 'GLIBCXX_3.4.xx' not found` 部署问题。

```console
$ ge setup
$ ge create gcc13 --gcc 13.3.0 --use
$ ge c++ -- -std=c++20 main.cpp -o app
$ ge doctor
   ✓  compiled a C++20 filesystem/format probe
   ✓  maximum GLIBC symbol: GLIBC_2.17
   ✓  no libstdc++.so.6 dependency (static runtime); portable across ...
ok doctor passed
```

原生支持 **Linux**、**macOS** 和 **Windows**（MinGW-w64），在 **WSL** 中与普通 Linux 完全一致。

## 亮点

| | |
| --- | --- |
| 🧰 **任意 GCC，并存安装** | GCC 13、14、15……每个版本都在 `~/.ge/envs/<name>` 下拥有独立前缀和私有的 CMake/Ninja 虚拟环境。不安装任何系统级组件；不需要 conda、Mamba 或系统编译器。 |
| 📦 **编出的二进制到处能跑** | `ge c++` 默认静态链接 C++ 运行时；`ge doctor` 读取二进制的 `GLIBC_*`/`GLIBCXX_*`/`CXXABI_*` 需求，明确告诉你它在目标机器上会在哪里出问题；`ge bundle` 生成把 `libstdc++` 放在应用旁边的可重定位目录。 |
| 🕰️ **新编译器，旧发行版** | Linux 工具链默认通过 conda-forge sysroot 以 glibc **2.17** 为目标，即使用 GCC 15 也能编出在旧发行版上运行的二进制。 |
| 🔄 **像 virtualenv 一样切换** | `ge activate gcc13`——新开的 shell 提示符显示 `(gcc13)`，`c`、`cc`、`gcc`、`c++`、`g++` 直接可用。 |
| ✈️ **离线、跨平台** | `ge pack` 把整套工具链——本机的，或用 `--platform` 指定的其他操作系统的——下载成一个压缩包；`ge import` 在完全没有网络的机器上安装它。 |
| 🔐 **钉住版本并校验** | micromamba 和 uv 都以钉住的发行版获取，解压前先用 SHA-256 摘要校验。`ge config` 显示所有生效的钉住版本。 |

## 安装

### 独立安装器——不需要 Python

```console
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh | sh

# Windows，PowerShell 5.1 或更高
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1 | iex"
```

打开一个新 shell，运行 `ge --version`。

### 通过 uv、pipx 或 pip（Python 3.11+）

```console
uv tool install gcc-env
```

在包发布到 PyPI 之前：`uv tool install "git+https://github.com/yulianjie/gcc-env"`。

首次 `ge setup` 需要联网（conda-forge、PyPI、GitHub），每个工具链约占 1 GB 磁盘。镜像、自签名证书、离线安装、更新与卸载等内容见[安装指南](docs/installation.zh-CN.md)。

## 快速开始

```console
ge setup                         # 引导 micromamba/uv，创建默认工具链（GCC 14；macOS 为 15）
ge create gcc13 --gcc 13.3.0     # 再装一个工具链，并存
ge use gcc13                     # 设为默认

ge c++ -- -std=c++20 main.cpp -o app
ge run gcc13 -- cmake -S . -B build
ge doctor                        # 编译探针并对照目标 glibc 检查

ge shell-init --install          # 一次性操作：让 `ge activate` 能修改当前 shell
ge activate gcc13                # 新提示符：(gcc13) ... 裸命令 c++/gcc 已在 PATH 中
ge deactivate
```

## 文档

| 指南 | |
| --- | --- |
| [安装](docs/installation.zh-CN.md) | 独立安装器、uv/pipx/pip、镜像、更新与卸载 |
| [命令](docs/commands.zh-CN.md) | 所有命令与选项 |
| [工作原理](docs/how-it-works.zh-CN.md) | `~/.ge` 布局、环境、激活、CMake |
| [运行时与可移植性](docs/runtime.zh-CN.md) | `libstdc++` 策略、`ge doctor`、`ge bundle` |
| [配置](docs/configuration.zh-CN.md) | `config.toml`、环境变量、镜像、TLS |
| [离线环境](docs/offline.zh-CN.md) | `ge pack` / `ge import` |
| [平台说明](docs/platforms.zh-CN.md) | Linux、macOS、Windows |
| [开发](docs/development.zh-CN.md) | 贡献、CI/CD、项目结构 |

## 许可证

MIT，详见 [LICENSE](LICENSE)。
