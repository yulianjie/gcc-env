# gcc-env（`ge`）

[![CI](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml)
[![Release](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**基于 conda-forge 和 uv 的跨平台 GCC/C++ 工具链管理器。**

`ge` 把每个 GCC 版本安装到 `~/.ge` 下的独立前缀中，为每个工具链创建由 uv
管理的 Python 构建环境（CMake、Ninja 等），切换编译器只需一条命令。同时它
专门处理 Linux 上常见的 `libstdc++.so.6` / `GLIBCXX_3.4.xx not found` 部署问题。

```console
$ ge setup
$ ge create gcc13 --gcc 13.3.0 --use
$ ge c++ -- -std=c++20 main.cpp -o app
$ ge doctor
```

原生支持 **Linux**、**macOS** 和 **Windows（MinGW-w64）**，在 **WSL** 中与普通
Linux 完全一致。

## 为什么需要它？

在同一台机器上安装多个 GCC 通常要处理系统编译器冲突、`libstdc++` ABI 不兼容、
构建脚本缓存 `CC` 等问题。`ge` 将每个工具链完全隔离：

- **真正的 GCC**：编译器来自 conda-forge 的 `gcc_*` / `gxx_*` 包。Linux 默认
  使用 `sysroot_linux-64`（glibc **2.17**），新编译器也能产出兼容旧发行版的
  二进制：sysroot 限定了二进制可能需要的 glibc 符号版本上限，而运行时
  二进制使用的是目标机器自己的 glibc（见[平台说明](#平台说明)）。
- **每个版本独立前缀**：`~/.ge/envs/<name>` 同时包含 conda 工具链和独立的 uv
  虚拟环境，不污染系统。
- **uv 管理构建工具**：每个环境有自己的 Python venv，由 uv 安装 `cmake`、
  `ninja`（可配置）。
- **可分发产物**：`ge c++` 默认静态链接 C++ 运行时；`ge bundle` 可把
  `libstdc++` 等运行库复制到应用目录，生成可重定位分发包。
- **离线、跨平台打包**：`ge pack` 把整套工具链——本机的，或用 `--platform`
  指定的其他操作系统的——下载成一个压缩包；`ge import` 在没有网络的机器上
  安装它。
- **裸编译器名**：激活后可直接使用 `c`、`cc`、`gcc`、`c++`、`g++`，无需
  `ge` 前缀。
- **可解释的诊断**：`ge doctor` 会编译探针，读取 `GLIBC_*`、`GLIBCXX_*`、
  `CXXABI_*` 符号需求，与目标 glibc 和系统 libstdc++ 比较，告诉你为什么会在
  目标机器上崩溃。

## 环境要求

- 使用独立安装器时**不需要你自己的 Python**：它会自带钉住版本的 CPython 3.12
  （python-build-standalone），在 Linux/macOS 上只需要 `sh` 以及 `curl` 或
  `wget`，在 Windows 上需要 PowerShell 5.1+ 和 `tar.exe`（Windows 10 1803+）。
  如果改为通过 pip、uv 或 pipx 安装，则运行 `ge` 本身需要 Python **3.11+**。
- 首次 bootstrap 需要联网访问：**conda-forge**（GCC 工具链）、
  **micro.mamba.pm**（micromamba 发行版）、**GitHub**（uv 发行版、独立安装器
  的 CPython 与 wheel；uv 需要下载 CPython 时也从这里获取）以及
  **pypi.org**（`pip` 种子和 cmake/ninja 等构建工具）。没有网络的机器可以用
  别处生成的 `ge pack` 压缩包来部署：`ge import` 完全不需要联网（见
  [离线环境](#离线环境)）。
- 每个工具链约 1 GB 磁盘空间（共享包缓存可以减少占用）

`ge` 按顺序使用找到的第一个 **micromamba** 和 **uv**：先看 `GE_MICROMAMBA`/
`GE_UV` 变量，再看 `~/.ge/bin` 中的私有副本，最后看 `PATH`。只有以上都没有
时才会把钉住版本的发行版下载到 `~/.ge/bin`。不需要系统安装 conda、Mamba 或
GCC。

## 安装

`ge` 是一个 Python 包，所以可以像其他包一样安装——但 Python 只用来*运行*它，
安装时从来不需要。按机器情况任选其一：

### 独立安装器（不需要 Python）

与 uv 自己的安装器一样，它是自包含的：从
[python-build-standalone](https://github.com/astral-sh/python-build-standalone)
（uv 使用的同一批构建）下载一个**钉住版本**的 CPython，再从最新的 GitHub
Release 下载 gcc-env wheel，在解压任何内容之前先用 SHA-256 摘要校验二者，然后
把一切安装到 `~/.ge/standalone`，并在 `~/.local/bin` 放置启动器：

```console
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh | sh

# Windows，PowerShell 5.1 或更高
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1 | iex"
```

然后打开一个新 shell 并运行：

```console
ge --version
ge setup
```

两个脚本也会作为附件随每个 Release 发布，并计入其 `SHA256SUMS`，因此镜像可以
从 `https://github.com/yulianjie/gcc-env/releases/download/v<version>/` 提供
它们，而不必使用 `main` 分支。

再次运行安装器会原地升级（同一钉住版本的运行时会被复用，旧版本会被删除）；
`ge update` 不用脚本也能做到同样的事（见[更新与卸载](#更新与卸载)）。
安装器不接受参数（它被管道送入 `sh`/`iex`），因此通过环境变量配置：

- `GE_VERSION` — 要安装的发行版：`latest`（默认）、`0.5.0` 或 `v0.5.0`。
- `GE_INSTALL_DIR` — 启动器的位置（`~/.local/bin`，或 `$XDG_BIN_HOME`）。
- `GE_STANDALONE_DIR` — 运行时的位置（`$GE_ROOT/standalone`）。
- `GE_WHEEL` — 安装这个本地 wheel，而不是下载。
- `GE_WHEEL_URL` + `GE_WHEEL_SHA256` — 从镜像获取 wheel。没有校验和的覆盖会在
  任何网络访问之前被拒绝，与下文的 bootstrap 下载完全一致。
- `GE_PYTHON_ARCHIVE` — 使用本地的 python-build-standalone `install_only` 压缩包。
- `GE_PYTHON_URL` + `GE_PYTHON_SHA256` — 从镜像获取 CPython。
- `GE_ALLOW_INSECURE_BOOTSTRAP_URL` — `1` 允许非 `https://` 的覆盖 URL（仅限
  隔离网络）。
- `GE_SSL_VERIFY` — `false` 跳过所有下载的 TLS 证书校验（使用自签名证书的镜像；
  仅限隔离网络）。
- `GE_CA_BUNDLE` — 信任这个 PEM 证书包，而不是系统证书库。
- `GE_FORCE` — `1` 替换并非由本安装器创建的 `ge` 启动器（例如来自
  `uv tool install` 的那个）。

本地文件按原样信任；设置对应的 `*_SHA256` 变量时会校验它们。压缩包缓存在
`~/.ge/cache/downloads`，`ge clean --downloads` 会清空它。启动器以 Python 的隔离
模式运行运行时（Unix 上是 `-I`，Windows 上是一个 `python._pth` 文件），因此来自
`uv run`、已激活的 conda 环境或内嵌 Python 的应用残留的 `PYTHONHOME`/`PYTHONPATH`
都不会弄坏 `ge`。

### 通过 uv、pipx 或 pip（Python 3.11+）

推荐使用 uv 安装为独立工具（机器上已有 uv 时）：

```console
uv tool install gcc-env
```

在尚未发布到 PyPI 前，可直接从 GitHub 安装：

```console
uv tool install "git+https://github.com/yulianjie/gcc-env"
```

或从 Release wheel 安装：

```console
uv tool install ./gcc_env-<version>-py3-none-any.whl
```

验证：

```console
ge --version
ge bootstrap
```

### 更新与卸载

`ge` 能管理自己的安装，无论它是通过上面哪种方式来到这台机器的。它会根据正在
运行的 `ge` 所在的位置判断安装方式，因此同样的两个命令在任何情况下都适用：

```console
ge update              # 把 gcc-env 本身升级到最新的 GitHub Release
ge update --check      # 只报告；有新版本时退出状态为 1
ge update 0.3.3        # 安装（或降级到）这个版本
ge uninstall           # 删除启动器、包和 shell hook
ge uninstall --purge   # ……连同所有环境、缓存和 config.toml
```

- **独立安装**的更新方式与安装器一致：由 Release 的 `SHA256SUMS` 指明 wheel 及其
  摘要，下载 wheel（摘要匹配时直接复用 `~/.ge/cache/downloads` 中的副本），
  校验后用它自带的 pip 装进私有运行时。`GE_WHEEL`、`GE_WHEEL_URL` 和
  `GE_WHEEL_SHA256` 在这里的作用与在安装器中完全相同（本地 wheel、镜像）。
  `~/.ge` 下的其他内容一律不动，钉住的 CPython 运行时也保持不变。
- **uv tool**、**pipx** 和 **pip** 安装交给各自的管理工具：`uv tool upgrade gcc-env`
  （指定版本时为 `uv tool install --force gcc-env==X`）、`pipx upgrade gcc-env`
  和 `python -m pip install --upgrade gcc-env`。`ge` 会先查询最新版本，因此已经
  是最新的安装根本不会运行任何包管理器；如果查询本身失败（例如无法访问
  GitHub），包管理器仍会自行尝试。
- `ge update` 从不触碰环境和配置，更新后 profile 中的 shell hook 也无需改动
  （它在每次 shell 启动时向 `ge shell-init` 获取当前代码）。正在运行的 `ge`
  进程在退出前继续使用旧版本。
- `ge uninstall` 会要求确认（脚本中用 `--yes`；非交互式会话下不加 `--yes` 会报错，
  exit 2）。它先从 `ge shell-init --install` 编辑过的每个 profile 中删除
  `gcc-env` 块（或只从 `--profile PATH` 指定的自定义 profile 中删除），再删除程序本身。除非给出 `--purge`，否则 `~/.ge` 下的环境、
  缓存和 `config.toml` 都会保留；`--purge` 只删除 `ge` 在其中创建的内容（如果
  `GE_ROOT` 里还有其他文件，它们会留下；配置在 `GE_ROOT` 之外的 micromamba root
  也从不删除）。之后请重启已打开的 shell：它们仍带着 `ge()` shell 函数。
- Windows 会锁定正在运行的程序的文件，因此独立安装的 `ge` 无法在运行期间删除
  自己的解释器或启动器；`ge uninstall` 会把它们交给一个 PowerShell，在 `ge`
  退出约两秒后删除，并明确告知这一点。

### Bootstrap 下载是钉住版本并校验的

当 `ge` 确实需要下载引擎时，它只会获取**钉住**的发行版——默认 uv 0.13.10 和
micromamba 2.10.0——并在任何内容解压到 `~/.ge/bin` 之前用 SHA-256 摘要校验
压缩包；被截断或篡改的下载会被删除。要使用镜像或其他版本，请设置 `GE_UV_URL`
和/或 `GE_UV_VERSION`（`GE_MICROMAMBA_*` 同理），并**同时**提供对应的
`GE_UV_SHA256`/`GE_MICROMAMBA_SHA256`：没有校验和的覆盖会在任何网络访问之前
被拒绝。非 `https://` 的 URL 同样会被拒绝，除非设置
`GE_ALLOW_INSECURE_BOOTSTRAP_URL=1`（仅限隔离网络）。`ge` 自己发起或委托出去的
每一个 HTTPS 请求——自身的下载、uv 的 PyPI 与托管 Python 下载、micromamba 的
conda-forge 下载——都会校验 TLS 证书；使用自签名证书的镜像通过 `GE_CA_BUNDLE`
或 `GE_SSL_VERIFY=false` 来支持（见[自签名证书](#自签名证书内网与-tls-拦截代理)）。
`ge config` 会显示生效的钉住版本、校验和与覆盖项。

## 快速开始

```console
# 查找 uv/micromamba，创建默认环境（Linux/Windows 为 GCC 14，
# macOS 为 GCC 15），包含 Python 3.12 + cmake + ninja，并设为当前环境。
ge setup

# 一次性安装 shell 集成：让 ge activate 直接修改当前 shell，
# 而不是仅仅打印激活代码。
ge shell-init --install
# 重启 shell（或 source 配置文件）后：
ge create gcc13 --gcc 13.3.0
ge activate gcc13

# 激活后可直接使用编译器名，不需要 ge 前缀。
c++ --version
c++ -std=c++20 main.cpp -o app

ge status
ge deactivate
```

`ge activate` 默认同时开启**全局激活**：新开的、加载了 profile hook 的 shell 会
自动激活 `gcc13`，提示符显示 `(gcc13)`。只想影响当前 shell 时使用
`--session`。`ge deactivate` 会移除提示符并恢复环境，同时关闭全局激活；
`ge deactivate --session` 只退出当前 shell，保留全局激活。`ge status` 可查看
当前 shell、全局激活和默认环境状态。

`ge activate` 必须修改**当前 shell**。普通可执行程序无法做到这一点，因此
`ge shell-init --install` 会在 profile（bash/zsh/fish/PowerShell）中安装一个
轻量 wrapper 函数。没有安装 hook 时，使用显式方式：

```console
eval "$(ge activate gcc13)"
```

hook 是幂等的，可用 `ge shell-init --uninstall` 移除。`ge deactivate` 会恢复到
该 shell 第一次激活前的环境，并把编译器 shim 从 `PATH` 移除。

PowerShell 用户可以直接安装/打印 hook：

```powershell
ge shell-init --install
Invoke-Expression ((ge shell-init --shell powershell) -join [Environment]::NewLine)
```

Windows 上 `ge shell-init --install` 会同时写入 PowerShell 7
（`Documents\PowerShell\...`）和 Windows PowerShell 5.1
（`Documents\WindowsPowerShell\...`）的 profile。如果 `ge activate` 仍提示
“This shell has no gcc-env hook”，说明当前终端是在安装前打开的，或者启动时
带了 `-NoProfile`。关闭重开，或在当前会话执行：

```powershell
Invoke-Expression ((ge shell-init --shell powershell) -join [Environment]::NewLine)
ge activate gcc13
```

其他常用命令：

```console
ge list
ge use gcc13
ge shell
ge run gcc13 -- cmake --version
ge create gcc15 --gcc 15.2.0
# 仅 Linux：指定更新的 glibc/sysroot 目标
ge create gcc15-glibc228 --gcc 15.2.0 --sysroot 2.28
# 离线机器或另一个操作系统：在这里把整套工具链下载成一个压缩包，
# 在那里无需联网即可导入。
ge pack --platform linux-64 --gcc 14
ge import gcc-14-linux-64.tar.gz
```

`ge` 还提供 `ge cc`、`ge gcc`、`ge g++`。`ge` 自己的选项必须放在第一个编译器
参数之前：

```console
ge c++ --env gcc13 --runtime shared -- -O2 main.cpp -o app
ge c++ --print-command -- -std=c++20 main.cpp -o app
```

## 常用命令

| 命令 | 说明 |
| --- | --- |
| `ge setup` | 引导 micromamba/uv，创建并选中默认环境（`--name`、`--gcc`、`--sysroot`、`--python`、`--no-python`、`--tools`、`--runtime`、`--recreate`）。 |
| `ge bootstrap` | 只查找、下载并校验 micromamba 和 uv（`--json`）。 |
| `ge create [NAME]` | 创建环境（`--gcc`、`--sysroot`、`--python`、`--no-python`、`--tools`、`--runtime`、`--use`、`--force`）。 |
| `ge list` / `ge ls` | 列出环境并标记当前环境（`--json`）。 |
| `ge info [NAME]` | 显示编译器路径、版本、sysroot、Python 和 conda 包（`--json`）。 |
| `ge use NAME` / `ge switch` | 切换默认环境。 |
| `ge current` | 打印当前环境名（`--json`）。 |
| `ge status` | 显示 shell 激活、全局激活、当前默认环境和提示符状态（`--json`）。 |
| `ge remove NAME` / `ge rm` | 删除环境。默认需要确认，脚本中加 `--yes`/`-y`。非交互式且无 `--yes` 时会报错（exit 2），而不是静默取消。 |
| `ge clean` | 回收缓存和孤立 Python 解释器占用的磁盘空间，不会触碰已安装的环境（`--downloads`、`--uv`、`--pkgs`、`--python`、`--all`、`--dry-run`）。 |
| `ge shell [NAME]` | 打开已激活工具链的干净交互 shell（`--shell`、`--rc`、`--quiet`）。 |
| `ge run [NAME] -- CMD` | 在环境中运行一条命令，设置 `CC`、`CXX`、`PATH` 和运行库路径。 |
| `ge activate [NAME]` | 在当前 shell 激活，并默认开启新 shell 的全局自动激活（`--session` 仅当前 shell；`--shell`、`--print-code`）。 |
| `ge deactivate` | 恢复环境并关闭全局自动激活（`--session` 保留全局激活；`--shell`、`--print-code`）。 |
| `ge shell-init` | 打印/安装/卸载 shell hook（`--install`、`--uninstall`；`--shell`、`--profile`）。 |
| `ge cc` / `ge c++` | 按运行时策略调用环境 C/C++ 编译器（`ge gcc`/`ge g++` 是别名）。 |
| `ge doctor [NAME]` | 检查编译器、glibc 目标、libstdc++、RPATH 和 uv 工具（`--binary`、`--target-glibc`、`--runtime`、`--json`）。 |
| `ge bundle BINARY` | 复制二进制和所需 GCC 运行库，生成可重定位目录（`--dest`、`--env`、`--force`）。 |
| `ge pack [NAME]` | 把整套工具链下载成一个可离线导入的压缩包：本机或 `--platform` 目标平台的 conda 包、Python 解释器、工具 wheel 和 micromamba/uv；本机不安装任何东西（`-o`、`--platform`、`--gcc`、`--sysroot`、`--python`、`--no-python`、`--tools`、`--runtime`、`--name`、`--no-engines`、`--force`）。 |
| `ge import FILE` / `ge unpack FILE` | 不联网安装 `ge pack` 生成的压缩包：校验每个文件，缺少 micromamba/uv 时从包内安装，离线构建 conda 前缀，并用包内解释器创建 venv（`--name`、`--no-python`、`--use`、`--force`）。 |
| `ge toolchain [NAME]` | 生成 CMake toolchain 文件（`--output`、`--print` 输出到 stdout、`--runtime`）。 |
| `ge config` | 显示生效的默认值、超时、bootstrap 钉住版本/覆盖项、channel 和路径（`--json`）。 |
| `ge version` | 打印 gcc-env 版本（`--json`）。 |
| `ge update [VERSION]` / `ge upgrade` | 按安装方式更新 gcc-env 本身：独立安装把校验过的 Release wheel 装进自己的运行时，uv tool/pipx/pip 安装交给对应的包管理器；从不触碰环境（`--check` 只报告且有新版本时退出 1，`--force` 重新安装，`--json`）。 |
| `ge uninstall` | 删除 gcc-env 本身，并从每个 profile 移除其 shell hook（或只用 `--profile PATH` 指定的那个）；`GE_ROOT` 下的环境和缓存默认保留，`--purge` 才删除（`--yes` 跳过确认）。 |

任何命令都可以简写为能唯一确定一条命令的前缀：`ge a gcc13` 等价于
`ge activate gcc13`，`ge cl` 等价于 `ge clean`，`ge unp` 等价于 `ge import`。
完整命令名或别名总是优先（`ge shell` 绝不会被当作 `shell-init`）；若一个前缀
同时是多条命令的前缀，则报错并列为歧义，同时列出候选命令（例如 `ge c` 会列出
`cc`、`c++`、`clean`、`config`、`create` 和 `current`）。

详情请用 `ge COMMAND --help`。有几点值得单独说明：

- `ge shell` 默认启动的 bash/zsh/fish 不加载启动文件；`--rc` 加载它们，
  `--shell` 指定可执行文件（`bash`、`zsh`、`fish`、`sh`、`pwsh`、`powershell`、
  `cmd` 或路径），`--quiet` 不打印横幅。
- `ge activate`/`ge deactivate` 在交互式终端中没有 hook 时拒绝打印代码；
  `--print-code` 强制打印（`--shell` 选择方言）。`ge shell-init --profile PATH`
  覆盖 `--install`/`--uninstall` 要编辑的 profile 文件。
- `ge doctor --runtime` 和 `ge toolchain --runtime` 为探针/toolchain 文件覆盖
  环境的策略；`ge toolchain --output PATH` 指定目标路径，而不是
  `~/.ge/envs/NAME/ge-toolchain.cmake`。
- `ge bundle --force` 只替换已有目标目录中的 `bin/` 和 `lib/`，其他文件原样
  保留。当目标目录是（或包含）你的 home 目录、当前目录、文件系统根、gcc-env
  根目录、某个环境目录或二进制所在目录时，会被拒绝。
- `ge clean` 清理 `ge` 刻意保留的内容，至少需要选择一项：`--downloads` 删除
  `~/.ge/cache/downloads/*`；`--uv` 运行 `uv cache clean`；`--pkgs` 运行
  `micromamba clean --all --yes`（这也是 `ge remove` 提示它的原因）；
  `--python` 删除 `~/.ge/python/` 下不再被任何 `envs/*/venv/pyvenv.cfg` 引用的
  解释器；`--all` 全部执行；`--dry-run` 只列出将要删除的内容。
- `ge pack` 为*目标*平台下载而不在本机安装任何东西（`ge pack NAME` 按已有
  环境自己的锁定来打包），`ge import` 在没有网络的机器上安装结果；参见
  [离线环境](#离线环境)。

## 工作原理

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

`ge create` 依次完成：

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

激活环境时只重建最小必要变量：把环境的 shim 目录、venv 和工具链 `bin` 目录
前置，导出 `CC`/`CXX`/`AR`/`LD` 等，设置 `CMAKE_PREFIX_PATH`、
`CONDA_BUILD_SYSROOT` 和运行库路径。它**不会**导入 conda-build 默认的
`-march=nocona`/`-O2` 等编译选项，你的项目编译参数仍然由你控制。

shim 目录包含 `c`、`cc`、`gcc`、`c++`、`g++` 包装命令，它们委托给 `ge cc` /
`ge c++`，因此裸编译器名也遵循相同的运行时策略。`ge shell-init --install`
负责让 `ge activate`/`ge deactivate` 能修改父 shell；没有安装 hook 时请使用
`eval "$(ge activate ...)"`。

注意：`cc -v`（以及 `c++ -v`）是 GCC 的详细诊断参数，会按设计打印大量配置
信息；只查看版本请用 `cc --version`。

### 全局激活与提示符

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

### 为什么同时需要 micromamba *和* uv？

它们解决不同的问题。conda-forge 提供原生 GCC 工具链、binutils、sysroot 和
运行库；uv 提供隔离的 Python 工具和 Python 解释器。只用 uv 无法安装原生
conda 包；只用 conda 则要为每个编译器复制一份 Python 环境，还没有 uv 的
速度和锁文件生态。`ge` 把两者组合起来。

## `libstdc++.so.6` 问题

用 GCC 13/14/15 编译的程序可能要求 `GLIBCXX_3.4.32` 或更新的符号，而目标机器
的 `/usr/lib/.../libstdc++.so.6` 较旧，典型报错：

```text
./app: /lib/x86_64-linux-gnu/libstdc++.so.6: version `GLIBCXX_3.4.32' not found
./app: /lib/x86_64-linux-gnu/libstdc++.so.6: version `CXXABI_1.3.15' not found
```

全局设置 `LD_LIBRARY_PATH` 或随意复制新 libstdc++ 往往会破坏其他程序。`ge`
提供三种明确策略：

| 策略 | 行为 | 适用场景 |
| --- | --- | --- |
| `static`（默认） | 链接时附加 `-static-libstdc++ -static-libgcc`（Windows 还加 `-static`；macOS 只加 `-static-libgcc`，因为 conda-forge 的 GCC 使用系统 libc++）。共享库目标（`-shared`）不注入静态运行时：GCC 对它们默认使用 `-shared-libgcc`，以便异常能跨库边界展开；显式 `--runtime static` 遇到 `-shared` 会打印警告。 | 独立可执行程序、最大兼容性。 |
| `shared` | 正常动态链接；conda GCC 自带指向环境 `lib` 的 RPATH，在本机可运行。 | 调试、插件、大量共享库项目。 |
| `bundle` | 动态链接并加入相对 RPATH（Linux `$ORIGIN/../lib`，macOS `@loader_path/../lib`），再用 `ge bundle` 复制精确运行库。 | 必须动态链接但需要分发的应用。 |

```console
ge create gcc14 --gcc 14
ge create gcc14-shared --gcc 14 --runtime shared

ge c++ --env gcc14 --runtime static -- main.cpp -o app
ge c++ --env gcc14 --runtime shared -- main.cpp -o app-shared
ge c++ --env gcc14 --runtime bundle -- main.cpp -o app-bundle
```

诊断示例：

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

检查已有二进制：

```console
ge doctor gcc13 --binary ./app
ge doctor gcc13 --binary ./app --target-glibc 2.17 --json
```

`ge doctor` 只在出现 error 时返回非零，可直接用于 CI。它会报告：

- 最大 `GLIBC_*` 需求与 sysroot 目标 glibc 的对比；
- 最大 `GLIBCXX_*` / `CXXABI_*` 需求与系统 libstdc++ 的对比（Linux）；
- 开发机绝对 RPATH；
- Windows MinGW 运行库 DLL 依赖；
- 缺失的 Python/uv 工具。

`GLIBC_*`/`GLIBCXX_*`/`CXXABI_*` 需求通过 `readelf` 从二进制的 version-needs
节读取。当 `readelf` 不可用（或缺少该节）时，会从原始字节启发式提取，结果
可能*高于*真实需求，因此 `ge doctor` 会把这些行报告为 `warn` 而非 `ok`，
`--json` 输出中的 `version_source`（`readelf`、`raw-scan` 或 `none`）会标明
来源。

`GLIBC_*` 检查是 glibc 版的 libstdc++ 问题，但有一点不同：glibc 不能像
`libstdc++` 那样随二进制一起分发。`sysroot_linux-64` 是一个*链接期*目标——
它的头文件和库限定了编译器生成的 glibc 符号版本上限（默认 2.17），这也是用
`ge` 编出的二进制能在任何 glibc 更新的发行版上运行的原因；但每个二进制启动
时走的仍然是系统自己的 `ld-linux` 和 `libc.so.6`，与所有 conda-forge 包一样。
如果目标机器的 glibc 比二进制需要的符号更旧，解决办法是给工具链换更旧的
`--sysroot`，或者完全静态链接（`ge c++ -- -static …`，并接受通常的代价：
`dlopen` 不可用，`getaddrinfo` 等 NSS 函数在目标机上仍需要匹配的 glibc），
而不是打包一份 `libc.so.6`。

### 生成可分发目录

```console
ge c++ --env gcc13 --runtime bundle -- app.cpp -o app
ge bundle ./app --env gcc13 --dest ./dist

find ./dist
# dist/bin/app
# dist/lib/libstdc++.so.6
# dist/lib/libgcc_s.so.1
```

`ge bundle` 把二进制复制到 `bin/`，然后把依赖的**传递闭包**——ELF 的
`DT_NEEDED`、Mach-O 的 `LC_LOAD_DYLIB`、PE 的导入表——复制到 `lib/`（Windows
上放在 `.exe` 旁边），并对每个复制的库再次检查，确保没有遗漏。系统库（glibc、
`libc++`、Windows 系统/UCRT DLL）是边界。每个复制进来的库都会改写 RPATH/
install name 以指向同目录的兄弟库：Linux 为 `$ORIGIN`，macOS 为
`@rpath/<name>` 加 `@loader_path`。环境中找不到的非系统依赖会以 `warn` 报告，
需要由目标系统提供。

Linux 上 `ge bundle` 使用环境内置的 `patchelf`，把绝对开发 RPATH 改成
`$ORIGIN/../lib`；macOS 使用 `install_name_tool` 并在可用时进行 ad-hoc 签名；
Windows 会把所需 MinGW DLL 复制到 `.exe` 旁边。`--force` 只替换已有目标目录中
的 `bin/` 和 `lib/`（见[常用命令](#常用命令)）。

## CMake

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
静态运行时。

## 配置

可选 `~/.ge/config.toml`（所有超时单位均为秒）：

```toml
[defaults]
gcc = "14"
sysroot = "2.17"     # 仅 Linux；设为 "none" 使用默认 sysroot
python = "3.12"
runtime = "static"   # static | shared | bundle
tools = ["cmake", "ninja"]
channels = ["conda-forge"]
mamba_root = "~/.ge/mamba"  # 默认：<GE_ROOT>/mamba
download_timeout = 60   # bootstrap 下载（GE_DOWNLOAD_TIMEOUT）
solve_timeout = 3600    # conda 求解；期间 `ge create` 一直持有锁（GE_SOLVE_TIMEOUT）
venv_timeout = 900      # 每一步 uv venv / uv pip install（GE_VENV_TIMEOUT）
ssl_verify = true       # false 跳过 TLS 证书校验（GE_SSL_VERIFY）
```

常用环境变量（优先于 `config.toml`）：

| 变量 | 含义 |
| --- | --- |
| `GE_ROOT` | 数据目录，默认 `~/.ge`。 |
| `GE_GCC` / `GE_SYSROOT` / `GE_PYTHON` / `GE_RUNTIME` | 覆盖默认值。 |
| `GE_CONDA_CHANNELS` | 逗号分隔的 channel URL，便于使用镜像。 |
| `GE_MAMBA_ROOT` | micromamba root/cache 目录。 |
| `GE_DOWNLOAD_TIMEOUT` | bootstrap 下载超时秒数（默认 60）。 |
| `GE_SOLVE_TIMEOUT` | conda 求解超时秒数（默认 3600）。 |
| `GE_VENV_TIMEOUT` | 每一步 uv venv / `uv pip install` 的超时秒数（默认 900）。 |
| `GE_UV` / `GE_MICROMAMBA` | 指定外部二进制；跳过 `~/.ge/bin`/`PATH` 查找。 |
| `GE_UV_URL` / `GE_MICROMAMBA_URL` | 覆盖 bootstrap 下载地址；需要同时提供对应的 `*_SHA256`。 |
| `GE_UV_VERSION` / `GE_MICROMAMBA_VERSION` | 覆盖钉住的 bootstrap 版本；需要同时提供对应的 `*_SHA256`。 |
| `GE_UV_SHA256` / `GE_MICROMAMBA_SHA256` | bootstrap 压缩包的预期 SHA-256（64 位十六进制；可带 `sha256:` 前缀）。 |
| `GE_ALLOW_INSECURE_BOOTSTRAP_URL` | 设为 `1` 允许非 `https://` 的 bootstrap URL（仅限隔离网络）。 |
| `GE_SSL_VERIFY` | 设为 `false` 关闭 ge、uv 和 micromamba 的 TLS 证书校验（仅限隔离网络；也可用 `[defaults].ssl_verify`）。 |
| `GE_CA_BUNDLE` | 所有 HTTPS 请求信任的 PEM 证书包，替代系统证书库（也可用 `[defaults].ca_bundle`）。 |
| `GE_WHEEL` | 独立安装：`ge update` 安装这个本地 wheel，而不是下载最新 Release（设置了 `GE_WHEEL_SHA256` 时会校验）；安装器同样接受它。 |
| `GE_WHEEL_URL` / `GE_WHEEL_SHA256` | 独立安装：`ge update`（或安装器）从这个镜像 URL 获取 wheel；该 URL 必须同时提供 `GE_WHEEL_SHA256`。 |
| `GE_NO_AUTO_ACTIVATE` | 在某个 shell 中设为 `1`，跳过该 shell 的全局自动激活。 |
| `GE_PROMPT_MODIFIER` | `ge activate` 导出的 `"(name) "`，供提示符框架使用（见[全局激活与提示符](#全局激活与提示符)）；`ge deactivate` 会取消。 |
| `NO_COLOR` / `GE_NO_COLOR` | 禁用 ANSI 颜色。 |

`GE_ENV`、`GE_GCC_VERSION`、`GE_ACTIVE`、`GE_SHELL` 和 `GE_SESSION` 由 `ge`
和 shell hook 自动设置，无需手动配置：`GE_ENV`/`GE_GCC_VERSION` 标识当前激活
的环境和编译器；`GE_ACTIVE=1` 标记已激活的 shell（POSIX shell 中是不导出的
shell 变量）；`GE_SHELL` 标识 shell 方言——hook 在每次调用时注入，也可手动
设置以覆盖 `ge activate`/`ge deactivate`/`ge shell-init` 的检测；`GE_SESSION`
标识该 shell 在 `~/.ge/state/` 下的快照——hook 模式下是 shell 的 pid，仅在
调用时注入且从不导出；`eval` 回退模式下是导出的 uuid。

### 使用 conda 镜像

`ge` 显式传入 channel 并使用 `--no-rc`，还会从求解器的环境中剥离所有
`CONDA_*`/`MAMBA_*` 变量（`CONDA_SUBDIR`、`CONDA_SOLVER`、`CONDA_OVERRIDE_*`
等），因此用户 `.condarc` 和已激活的 conda shell 都不会悄悄改变求解。
使用镜像时显式指定：

```console
GE_CONDA_CHANNELS="https://mirrors.example.edu/conda-forge,conda-forge" ge create gcc13
```

### 自签名证书（内网与 TLS 拦截代理）

`ge` 自己发起或委托出去的每一个 HTTPS 请求都会校验服务器证书：自身的
bootstrap 下载、`ge pack` 获取的 PyPI 元数据、wheel、解释器与引擎压缩包、
uv 的 PyPI 与托管 Python 下载、micromamba 的 conda-forge 下载，以及独立
安装器。如果所在网络的代理或镜像使用自签名或私有 CA 签发的
证书，可以信任其签发者——这是推荐做法，一切仍处于校验状态：

```console
GE_CA_BUNDLE=/etc/corp-ca/ca-bundle.pem ge setup
```

或者，仅在隔离网络中，完全跳过校验：

```console
GE_SSL_VERIFY=false ge setup
```

两者会自动应用到 uv 和 micromamba：`ge` 为 uv 导出 `UV_INSECURE_HOST=*` 或
`SSL_CERT_FILE`，为 micromamba 导出 `MAMBA_SSL_VERIFY=false` 或证书包路径
（`--no-rc` 不会屏蔽这些变量）。它们可以持久化到 `config.toml`
（`ca_bundle = "/etc/corp-ca/ca-bundle.pem"`、`ssl_verify = false`）供 `ge`
使用；安装器读取同样的变量；`ge config` 会在 `tls verify` / `ca bundle`
下打印该策略。只要校验被关闭，就会打印一条警告。即使 TLS 未校验，钉住的
SHA-256 摘要仍会保护 bootstrap 压缩包；此时唯一没有证明的是服务器的身份。
对 ge、uv、micromamba、curl 和 wget 而言，证书包就是全部信任库，因此如果机器
还能直接访问 PyPI 或 conda-forge，请把公共根证书也包含进去（Windows 安装器
则是在系统证书库之上追加）。注意 uv 默认不会读取操作系统的证书库（设置
`UV_SYSTEM_CERTS=true` 可开启），所以只把 CA 装进系统证书库并不足以让
`uv pip install` 工作。

## 离线环境

`ge create` 要求运行它的机器能联网：micromamba 要拉取 repodata 和 conda 包，
uv 要拉取解释器和 wheel。`ge pack` 把这些工作挪到*能*联网的机器上，生成一个
压缩包，再由 `ge import` 在完全离线的机器上安装——隔离网服务器、容器构建、
教室都适用。它也能跨操作系统使用，因为打包时不会解压任何东西：Windows
机器可以打包一套它根本跑不起来的 Linux 工具链。

```console
# 任何能联网的地方：为 Linux x86_64 解析 GCC 14 + glibc 2.17 sysroot，
# 把所有东西（约 200 MB）下载进一个压缩包。
ge pack --platform linux-64 --gcc 14 --sysroot 2.17
# gcc-14-linux-64.tar.gz

# 或者按已有环境的锁定原样打包：conda-meta 记录里有包的 URL 和摘要，
# 缓存中的压缩包会被直接复用。
ge pack gcc13

# 在目标机器上，它只需要装好 `ge` 本身：
ge import gcc-14-linux-64.tar.gz
ge use gcc-14
```

压缩包里只有一个目录：

```text
gcc-14-linux-64/
├── bundle.json     # 清单：平台、规格，以及每个文件及其 SHA-256
├── explicit.txt    # micromamba explicit 锁定（<url>#<sha256>），供参考
├── pkgs/           # conda 包，与 conda-forge 发布的完全一致
├── python/         # 目标平台的独立 CPython 构建
├── wheels/         # cmake、ninja——即 --tools 列出的工具——的目标平台 wheel
└── engines/        # 目标平台的 micromamba 和 uv
```

`ge pack` 用 `micromamba create --dry-run --json --platform` 解析*目标*平台的
工具链，逐个下载并按解析结果中的 SHA-256 校验；向 uv 询问在该平台上
`--python` 会使用哪个解释器并下载该构建；用 `uv pip compile` 按目标平台的
wheel 标签解析 `--tools`，再从 PyPI 拉取匹配的 wheel；最后附上目标平台钉住
版本的 micromamba 与 uv 压缩包。`--platform` 取 conda 子目录名（`linux-64`、
`linux-aarch64`、`osx-64`、`osx-arm64`、`win-64`），默认为本机。`--gcc`、
`--sysroot`、`--runtime`、`--tools` 的含义与 `ge create` 相同，但默认值取
*目标*平台的（例如 macOS 上是 GCC 15、没有 sysroot）。`-o` 指定压缩包
（后缀 `.zip` 则写 zip；给目录则在其中使用默认文件名），`--name` 指定压缩包
里记录的环境名；`--no-python` 省略解释器和 wheel，`--no-engines` 省略
micromamba/uv 压缩包。

打包机访问 conda-forge、PyPI 和 GitHub 时使用与 `ge create` 相同的设置：
`GE_CONDA_CHANNELS` 让试算（dry-run）求解指向 conda 镜像，uv 自己的
`UV_DEFAULT_INDEX` 让 `uv pip compile` 指向 PyPI 镜像；代理或镜像使用自签名
证书时，和其他下载一样通过 `GE_CA_BUNDLE` / `GE_SSL_VERIFY` 处理（见
[自签名证书](#自签名证书内网与-tls-拦截代理)）。`ge import` 不需要其中任何
一项：它从不建立网络连接。

`ge import`（别名 `ge unpack`）不需要网络：

1. 读取压缩包中的 `bundle.json`（已解压的目录也可以），在解压任何内容之前
   拒绝为其他平台打包的 bundle——conda 工具链是平台相关的。
2. 解压压缩包并按 `bundle.json` 中的 SHA-256 校验每个文件；文件缺失或损坏
   会在安装任何东西之前终止导入。
3. 当机器上既没有 micromamba 也没有 uv 时，从 `engines/` 安装到 `~/.ge/bin`，
   安装前按 `ge setup` 使用的同一组钉住摘要校验。
4. 用 `micromamba create --offline` 从包内的压缩包构建 conda 前缀，发现
   编译器并像 `ge create` 一样写入 `env.json`（含 explicit 锁定），因此导入
   的环境与创建的环境没有区别。
5. 用包内解释器创建 venv，并用 `uv pip install --no-index` 从包内 wheel 安装
   工具。venv 不预装 pip、setuptools 和 wheel（否则还要多下载三个包）；如果
   机器日后能联网，可用 `uv pip install pip` 补装。

`--name` 以其他名字安装，`--no-python` 跳过 venv，`--use` 选中该环境，
`--force` 像 `ge create --force` 一样以事务方式替换已有环境。导入的解释器位于
`~/.ge/envs/NAME/python/`，因此 `ge remove` 会随环境一起回收它。

Linux 压缩包要求目标是 glibc 系统（glibc 2.17 及以上，与钉住的 micromamba
下限相同）；不支持 Alpine 等 musl 系统。解释器压缩包是唯一由 ge 记录而非
校验摘要的文件——uv 没有单独发布它的摘要——因此其在 `bundle.json` 中的
SHA-256 反映的是打包时通过 HTTPS 下载到的内容，并在导入时校验。其余每个
文件在打包时按解析器或 PyPI 的摘要校验，导入时再校验一次。

## 平台说明

### Linux

- 默认 sysroot 为 **glibc 2.17**，兼容性最广；需要更新的 glibc API 时可用
  `--sysroot 2.28` 或 `2.39`。sysroot 只在编译和链接时使用：conda-forge 的包，
  以及用 `ge` 编出来的所有程序，运行时都用目标机器自己的 glibc（版本不低于
  该值）。
- 支持 `x86_64` 和 `aarch64`。
- 仅限 glibc 发行版：钉住版本的 micromamba 和独立安装器的 CPython 都是 glibc
  构建，Alpine 等 musl 系统不支持（请使用 glibc 容器）。
- WSL 就是普通 Linux，命令完全一致。

### macOS

- conda-forge 的原生 GCC 从 **15.2** 开始，因此默认 GCC 15；更老的版本在
  macOS 上没有 conda-forge 包。
- 支持 `arm64` 和 `x86_64`。
- 默认使用 `static` 运行时策略。conda-forge 的 GCC 链接系统 **libc++**
  （macOS 上没有 conda 的 `libstdc++`），因此 `static` 在这里只加
  `-static-libgcc`。`ge doctor` 不会对 `libc++.1.dylib` 报警；只有残留
  `libstdc++.6.dylib`（非默认运行时）或 `libgcc_s` dylib 时才会警告。
- `ge bundle` 适用于动态链接的应用；`install_name_tool` 和 `codesign` 需要
  Xcode Command Line Tools。

### Windows

- 原生 **MinGW-w64（UCRT）** GCC，来自 `gcc_win-64`/`gxx_win-64`，不是 MSVC。
- 仅支持 `x86_64`。要在 Windows 上*运行* Linux 工具链请使用 WSL（Windows on
  ARM 只能这样）。不过，为其他机器*打包* Linux 工具链在任何 Windows 主机上
  都可以原生完成：`ge pack --platform linux-64`（或 `linux-aarch64`）只下载、
  不解压任何东西，压缩包在 Linux 机器上用 `ge import` 导入即可（见
  [离线环境](#离线环境)）。
- 默认静态运行时生成的 `.exe` 只依赖 Windows UCRT，便于分发。
- `ge shell` 会启动 PowerShell（不可用时用 `cmd`）并注入环境。
  `ge activate --shell powershell` 打印可供 `Invoke-Expression` 使用的代码。
- 独立安装器需要 PowerShell 5.1+ 和 `tar.exe`（Windows 10 1803+）。它的
  `ge.exe` 就是 pip 生成的启动器，不涉及任何 `.cmd` 包装；同样仅支持
  `x86_64`。

## CI/CD

仓库包含：

- `ci.yml`：Linux/macOS/Windows 单元测试、Python 3.11–3.13、lint、构建，
  Linux 真实工具链集成测试、macOS/Windows 平台 smoke test，以及独立安装器：
  在三个操作系统上针对刚构建的 wheel 运行（随后在该安装上执行
  `ge update --force` 和 `ge uninstall --purge`），并在一个完全没有 Python 的
  `debian:bookworm-slim` 容器里针对真实的最新 Release 运行。
- `release.yml`：推送 `v*` tag 后构建 sdist/wheel、校验 wheel、创建带产物、
  `install.sh`/`install.ps1` 和 SHA-256 校验和的 **GitHub Release**，针对这个
  新 Release 对两个安装器做 smoke test；配置 `PYPI_PUBLISH` 仓库变量和
  `PYPI_API_TOKEN` secret 后可发布到 PyPI。

没有网络的构建节点也可以照此拆分：在能联网的机器或 CI 阶段运行 `ge pack`，
把压缩包送到节点后用 `ge import` 导入；导入的环境与创建的环境没有区别
（见[离线环境](#离线环境)）。

发布（版本号唯一来源是 `src/gcc_env/__init__.py`，由 hatchling 从那里读取）：

```console
git tag v<version>
git push origin v<version>
```

## 开发

```console
git clone https://github.com/yulianjie/gcc-env
cd gcc-env
uv sync --dev
uv run pytest -m "not integration"
uv run ruff check src tests
uv run pytest -m integration   # 需要网络，下载数百 MB
```

集成测试会在 `~/.ge` 下创建 `ge-it-*` 环境并在结束后删除；它们还会在一个
临时 `GE_ROOT` 下端到端运行 `install.sh`/`install.ps1`。`GE_INTEGRATION_ROOT`
只供集成测试使用：为它们指定其他根目录（回退到 `GE_ROOT`），`ge` 本身不会
读取它。

项目结构：

```text
src/gcc_env/
├── __init__.py      # 包元数据；版本号的唯一来源
├── __main__.py      # `python -m gcc_env`
├── cli.py           # argparse CLI，以及 cc/c++/run 的手工解析器
├── config.py        # ~/.ge 布局、config.toml、默认值与超时
├── platforms.py     # 平台/架构检测；conda 与 uv 的目标名
├── errors.py        # 带用户可见退出码的异常类型
├── util.py          # 终端输出、安全解压、下载、文件锁
├── bootstrap.py     # 钉住版本的 micromamba/uv 查找、下载与 SHA-256 校验
├── conda.py         # micromamba 封装：隔离、--no-rc 的 conda 求解
├── uvtools.py       # 隔离缓存的 uv venv + pip 集成
├── compiler.py      # conda 规格、编译器发现、运行时链接标志
├── envs.py          # env.json 元数据；事务化的 create/remove/use
├── activation.py    # 工具链环境变量与 shell 代码片段
├── shellinit.py     # shell hook 渲染与 profile 安装/卸载
├── state.py         # 每个 shell 的激活快照及其清理
├── runtime.py       # ELF/PE/Mach-O 检查，ge doctor
├── bundle.py        # 可重定位打包：依赖闭包、RPATH 改写
├── cmake.py         # CMake toolchain 生成
├── clean.py         # ge clean：回收缓存与孤立解释器
├── pack.py          # ge pack / ge import：离线 bundle、清单、压缩包
└── selfmanage.py    # ge update / ge uninstall：安装方式检测、wheel 更新、移除
```

## 限制

- 每个环境拥有完整工具链前缀，这是刻意隔离，不是轻量级多路复用；包缓存共享。
- `~/.ge/standalone` 下的独立运行时仅供 `ge` 自己使用：`ge create` 仍会把 venv
  的 CPython 下载到 `~/.ge/python`，因此独立安装会多占一个约 30 MB 的解释器。
  `ge update` 只替换该运行时里的 gcc-env 包，安装时钉住的 CPython 保持不变；
  要换用更新的运行时版本，请重新运行安装器。
- Python venv 可选（`--no-python`），但 `ge doctor` 的工具检查和 CMake/Ninja
  便利依赖它。
- 静态 libstdc++ 非常适合可执行程序，但共享库/插件边界可能更适合
  `shared`/`bundle`。
- Linux 上 glibc 仍是系统依赖。2.17 sysroot 提供较广兼容性，但无法让程序运行
  在比该 glibc 更老的系统上。
- macOS conda-forge GCC 版本较新；Apple 框架相关开发仍建议使用 Apple Clang。
- `ge pack` 生成的 bundle 与平台相关，Linux bundle 要求目标机器的 glibc ≥ 2.17，
  导入的 venv 不含 pip、setuptools、wheel 预装包（参见[离线环境](#离线环境)）。

## 许可证

MIT，详见 [LICENSE](LICENSE)。
