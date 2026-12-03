# 运行时策略与可移植性

`ge` 如何让你编出的二进制在别的机器上运行：三种运行时链接策略、用于诊断二进制的
`ge doctor`，以及生成可重定位分发目录的 `ge bundle`。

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

可以按命令或创建环境时选择：

```console
ge create gcc14 --gcc 14
ge create gcc14-shared --gcc 14 --runtime shared

ge c++ --env gcc14 --runtime static -- main.cpp -o app
ge c++ --env gcc14 --runtime shared -- main.cpp -o app-shared
ge c++ --env gcc14 --runtime bundle -- main.cpp -o app-bundle
```

## 用 `ge doctor` 诊断二进制

`ge doctor` 是最终依据：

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

## 生成可分发目录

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
的 `bin/` 和 `lib/`（见[命令](commands.zh-CN.md)）。
