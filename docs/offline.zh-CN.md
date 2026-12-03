# 离线环境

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

## 压缩包包含什么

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

## 打包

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
[自签名证书](configuration.zh-CN.md#自签名证书内网与-tls-拦截代理)）。`ge import` 不需要其中任何
一项：它从不建立网络连接。

## 导入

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

## 限制

Linux 压缩包要求目标是 glibc 系统（glibc 2.17 及以上，与钉住的 micromamba
下限相同）；不支持 Alpine 等 musl 系统。解释器压缩包是唯一由 ge 记录而非
校验摘要的文件——uv 没有单独发布它的摘要——因此其在 `bundle.json` 中的
SHA-256 反映的是打包时通过 HTTPS 下载到的内容，并在导入时校验。其余每个
文件在打包时按解析器或 PyPI 的摘要校验，导入时再校验一次。
