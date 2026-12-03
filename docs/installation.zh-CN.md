# 安装

`ge` 是一个 Python 包，所以可以像其他包一样安装——但 Python 只用来*运行*它，
安装时从来不需要。按机器情况任选其一：

- [独立安装器](#独立安装器不需要-python)——不需要 Python；一条 `curl` 或 PowerShell 命令。
- [uv、pipx 或 pip](#通过-uvpipx-或-pippython-311)——机器上已有 Python 3.11+ 时使用。
- [更新与卸载](#更新与卸载)——无论 `ge` 以哪种方式安装，`ge update` 和
  `ge uninstall` 的用法都一样。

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
  [离线环境](offline.zh-CN.md)）。
- 每个工具链约 1 GB 磁盘空间（共享包缓存可以减少占用）

`ge` 按顺序使用找到的第一个 **micromamba** 和 **uv**：先看 `GE_MICROMAMBA`/
`GE_UV` 变量，再看 `~/.ge/bin` 中的私有副本，最后看 `PATH`。只有以上都没有
时才会把钉住版本的发行版下载到 `~/.ge/bin`。不需要系统安装 conda、Mamba 或
GCC。

## 独立安装器（不需要 Python）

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

- `GE_VERSION` — 要安装的发行版：`latest`（默认）、`0.5.1` 或 `v0.5.1`。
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

## 通过 uv、pipx 或 pip（Python 3.11+）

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

## 更新与卸载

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

## Bootstrap 下载是钉住版本并校验的

当 `ge` 确实需要下载引擎时，它只会获取**钉住**的发行版——默认 uv 0.13.10 和
micromamba 2.10.0——并在任何内容解压到 `~/.ge/bin` 之前用 SHA-256 摘要校验
压缩包；被截断或篡改的下载会被删除。要使用镜像或其他版本，请设置 `GE_UV_URL`
和/或 `GE_UV_VERSION`（`GE_MICROMAMBA_*` 同理），并**同时**提供对应的
`GE_UV_SHA256`/`GE_MICROMAMBA_SHA256`：没有校验和的覆盖会在任何网络访问之前
被拒绝。非 `https://` 的 URL 同样会被拒绝，除非设置
`GE_ALLOW_INSECURE_BOOTSTRAP_URL=1`（仅限隔离网络）。`ge` 自己发起或委托出去的
每一个 HTTPS 请求——自身的下载、uv 的 PyPI 与托管 Python 下载、micromamba 的
conda-forge 下载——都会校验 TLS 证书；使用自签名证书的镜像通过 `GE_CA_BUNDLE`
或 `GE_SSL_VERIFY=false` 来支持（见[自签名证书](configuration.zh-CN.md#自签名证书内网与-tls-拦截代理)）。
`ge config` 会显示生效的钉住版本、校验和与覆盖项。
