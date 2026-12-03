# 配置

`ge` 从可选的 `~/.ge/config.toml` 读取默认值，所有 `GE_*` 环境变量都会覆盖它。
`ge config` 显示生效的值。

## `config.toml`

所有超时单位均为秒：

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

## 环境变量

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
| `GE_PROMPT_MODIFIER` | `ge activate` 导出的 `"(name) "`，供提示符框架使用（见[全局激活与提示符](how-it-works.zh-CN.md#全局激活与提示符)）；`ge deactivate` 会取消。 |
| `NO_COLOR` / `GE_NO_COLOR` | 禁用 ANSI 颜色。 |

`GE_ENV`、`GE_GCC_VERSION`、`GE_ACTIVE`、`GE_SHELL` 和 `GE_SESSION` 由 `ge`
和 shell hook 自动设置，无需手动配置：`GE_ENV`/`GE_GCC_VERSION` 标识当前激活
的环境和编译器；`GE_ACTIVE=1` 标记已激活的 shell（POSIX shell 中是不导出的
shell 变量）；`GE_SHELL` 标识 shell 方言——hook 在每次调用时注入，也可手动
设置以覆盖 `ge activate`/`ge deactivate`/`ge shell-init` 的检测；`GE_SESSION`
标识该 shell 在 `~/.ge/state/` 下的快照——hook 模式下是 shell 的 pid，仅在
调用时注入且从不导出；`eval` 回退模式下是导出的 uuid。

## 使用 conda 镜像

`ge` 显式传入 channel 并使用 `--no-rc`，还会从求解器的环境中剥离所有
`CONDA_*`/`MAMBA_*` 变量（`CONDA_SUBDIR`、`CONDA_SOLVER`、`CONDA_OVERRIDE_*`
等），因此用户 `.condarc` 和已激活的 conda shell 都不会悄悄改变求解。
使用镜像时显式指定：

```console
GE_CONDA_CHANNELS="https://mirrors.example.edu/conda-forge,conda-forge" ge create gcc13
```

## 自签名证书（内网与 TLS 拦截代理）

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
