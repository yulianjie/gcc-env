# gcc-env 文档

`ge` 是基于 conda-forge 和 uv 的跨平台 GCC/C++ 工具链管理器。
[项目 README](../README.zh-CN.md) 介绍了亮点、安装和快速开始；以下指南涵盖其余全部内容。

| 指南 | 内容 |
| --- | --- |
| [安装](installation.zh-CN.md) | 环境要求、独立安装器（不需要 Python）、uv/pipx/pip、更新与卸载、bootstrap 下载如何钉住版本并校验。 |
| [命令](commands.zh-CN.md) | 所有 `ge` 命令及其选项、命令缩写，以及值得注意的细节。 |
| [工作原理](how-it-works.zh-CN.md) | `~/.ge` 布局、`ge create` 做了什么、激活与编译器 shim、全局激活与提示符、CMake 项目。 |
| [运行时与可移植性](runtime.zh-CN.md) | `libstdc++.so.6` 问题、`static`/`shared`/`bundle` 三种策略、`ge doctor`，以及可重定位的分发目录。 |
| [配置](configuration.zh-CN.md) | `config.toml`、所有 `GE_*` 环境变量、conda 镜像、自签名证书。 |
| [离线环境](offline.zh-CN.md) | `ge pack` 与 `ge import`：把整套工具链装进一个压缩包，跨操作系统，无需网络。 |
| [平台说明](platforms.zh-CN.md) | Linux（glibc sysroot、aarch64、WSL）、macOS（GCC 15、libc++）、Windows（MinGW-w64 UCRT）。 |
| [开发](development.zh-CN.md) | 运行测试、项目结构、CI/CD 与发布、限制。 |

[English](README.md)
