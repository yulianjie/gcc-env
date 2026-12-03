# 工作原理

## `~/.ge` 布局

```text
~/.ge/
├── bin/                 # 私有 micromamba 和 uv（仅在找不到时下载）
├── cache/
│   ├── downloads/       # uv 和 micromamba 的 bootstrap 压缩包
│   └── uv/              # uv 缓存
├── python/              # uv 管理的 Python 解释器
├── standalone/          # install.sh / install.ps1 写入的私有 CPython + gcc-env
├── mamba/               # micromamba root prefix / 包缓存
├── envs/
│   └── gcc13/
│       ├── conda/       # conda-forge GCC、binutils、sysroot、patchelf
│       ├── venv/        # uv 创建的 cmake/ninja 虚拟环境
│       ├── bin/         # c/cc/gcc/c++/g++ 裸命令 shim
│       ├── ge-toolchain.cmake  # 由 `ge toolchain` 写入
│       └── env.json     # 解析后的精确版本、路径，以及可复现的 conda 显式锁
├── state/               # 每个 shell 的激活快照，供 ge deactivate 使用
├── active               # 全局自动激活的环境名
├── current              # 当前环境名
├── .lock                # 修改 ~/.ge 的命令持有的互斥锁
└── config.toml          # 可选默认配置
```

## `ge create` 做了什么

1. 查找 micromamba（`GE_MICROMAMBA`、`~/.ge/bin`、`PATH`，或下载一次钉住
   版本），对 conda-forge 求解并安装工具链包，例如 Linux：

    ```text
    gcc_linux-64=13.3.0  gxx_linux-64=13.3.0
    sysroot_linux-64=2.17  patchelf
    ```

   求解结果记录在 `env.json` 中（`conda.packages`，以及可复现的
   `micromamba list --explicit` 锁 `conda.explicit`）。

2. 在 conda 前缀中发现真正的编译器（包括 conda-forge 带 target 前缀的名字）。

3. 执行 `uv venv --seed --python 3.12`，再用 `uv pip install cmake ninja`
   安装构建工具。只需要编译器时可使用 `--no-python`。

## 激活

激活环境时只重建最小必要变量：把环境的 shim 目录、venv 和工具链 `bin` 目录
前置，导出 `CC`/`CXX`/`AR`/`LD` 等，设置 `CMAKE_PREFIX_PATH`、
`CONDA_BUILD_SYSROOT` 和运行库路径。它**不会**导入 conda-build 默认的
`-march=nocona`/`-O2` 等编译选项，你的项目编译参数仍然由你控制。

shim 目录包含 `c`、`cc`、`gcc`、`c++`、`g++` 包装命令，它们委托给 `ge cc` /
`ge c++`，因此裸编译器名也遵循相同的运行时策略。`ge shell-init --install`
负责让 `ge activate`/`ge deactivate` 能修改父 shell；没有安装 hook 时请使用
`eval "$(ge activate ...)"`。激活后可以直接使用 `c`、`cc`、`gcc`、`c++` 和
`g++`，无需 `ge` 前缀。

注意：`cc -v`（以及 `c++ -v`）是 GCC 的详细诊断参数，会按设计打印大量配置
信息；只查看版本请用 `cc --version`。

## 全局激活与提示符

`ge activate NAME` 会写入 `~/.ge/active` 并修改当前 shell。已安装的 shell
hook 会在新 shell 中自动激活该环境，并在提示符前加 `(NAME)`。
`ge deactivate` 同时清理当前 shell 和 `~/.ge/active`。仅当前 shell 激活：

```console
ge activate gcc13 --session
ge deactivate --session
```

在某个 shell 中设置 `GE_NO_AUTO_ACTIVATE=1` 可跳过该 shell 的全局自动激活。

`(NAME)` 前缀只是简单地前置到 `PS1`，因此自己重建提示符的框架（starship、
powerlevel10k 等）看不到它。为此 `ge activate` 会导出 `GE_PROMPT_MODIFIER`
——值为 `"(gcc13) "`（带尾随空格），`ge deactivate` 会将其取消：

```toml
# starship.toml
[env_var.GE_PROMPT_MODIFIER]
format = "[$env_value]($style)"
style = "bold green"
```

```console
# bash：在显示提示符时读取它的自定义 PS1
PS1='${GE_PROMPT_MODIFIER}\u@\h:\w\$ '
```

没有 shell hook（`eval` 回退方式）时，没有任何东西会重新注入会话 id，因此
`ge activate` 会导出 `GE_SESSION`（一个 uuid）；它在 `~/.ge/state/` 下的快照
靠 7 天过期回收。

## 为什么同时需要 micromamba *和* uv？

它们解决不同的问题。conda-forge 提供原生 GCC 工具链、binutils、sysroot 和
运行库；uv 提供隔离的 Python 工具和 Python 解释器。只用 uv 无法安装原生
conda 包；只用 conda 则要为每个编译器复制一份 Python 环境，还没有 uv 的
速度和锁文件生态。`ge` 把两者组合起来。

## CMake 项目

`ge toolchain` 会生成一个 CMake toolchain 文件，包含编译器路径、静态运行时
标志、前缀路径，以及用于 bundle 构建的相对安装 RPATH：

```console
ge toolchain gcc13
# ~/.ge/envs/gcc13/ge-toolchain.cmake

ge run gcc13 -- cmake -S . -B build \
  -DCMAKE_TOOLCHAIN_FILE=$HOME/.ge/envs/gcc13/ge-toolchain.cmake
ge run gcc13 -- cmake --build build
```

环境内的 venv 已提供 `cmake` 和 `ninja`，无需系统安装。静态链接标志写入
`CMAKE_EXE_LINKER_FLAGS_INIT` 和 `CMAKE_MODULE_LINKER_FLAGS_INIT`；
`CMAKE_SHARED_LINKER_FLAGS_INIT` 保持为空，原因同上：`-shared` 目标不注入
静态运行时（见[运行时与可移植性](runtime.zh-CN.md)）。
