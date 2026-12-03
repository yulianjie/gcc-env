# 开发

## 运行测试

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

## 项目结构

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
（见[离线环境](offline.zh-CN.md)）。

发布（版本号唯一来源是 `src/gcc_env/__init__.py`，由 hatchling 从那里读取）：

```console
git tag v<version>
git push origin v<version>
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
  导入的 venv 不含 pip、setuptools、wheel 预装包（参见[离线环境](offline.zh-CN.md)）。
