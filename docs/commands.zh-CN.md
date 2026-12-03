# 命令

所有 `ge` 命令及值得了解的选项。完整列表请用 `ge COMMAND --help`。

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

有几点值得单独说明：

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
  [离线环境](offline.zh-CN.md)。
