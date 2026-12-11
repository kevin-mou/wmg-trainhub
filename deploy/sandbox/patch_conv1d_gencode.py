#!/usr/bin/env python3
"""解包 causal-conv1d sdist，并把 setup.py 的 gencode 裁剪到目标 GPU 架构。

与 deploy/install-trainer-kernels.sh 的补丁逻辑保持一致（那个脚本服务宿主
trainer-venv，本脚本服务沙箱镜像的构建）。用法：

    python3 patch_conv1d_gencode.py <sdist目录> <逗号分隔架构，如 120 或 80,90>

向 stdout 打印解包后的源码目录（供 pip install 使用）。
"""

import pathlib
import sys
import tarfile


def main() -> None:
    build = pathlib.Path(sys.argv[1])
    raw_archs = sys.argv[2] if len(sys.argv) > 2 else "120"
    archs = [arch.strip() for arch in raw_archs.split(",") if arch.strip()]
    if not archs:
        raise SystemExit(f"GPU 架构为空：{raw_archs!r}")

    tgz = next(build.glob("causal_conv1d-*.tar.gz"), None)
    if tgz is None:
        raise SystemExit(f"{build} 下没有 causal_conv1d 源码包")
    with tarfile.open(tgz) as tar:
        tar.extractall(build, filter="data")

    src = build / tgz.name[: -len(".tar.gz")]
    setup = src / "setup.py"
    lines = setup.read_text().splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if 'cc_flag.append("-gencode")' in line)
    end = next(
        i for i, line in enumerate(lines) if line.strip().startswith("# HACK: The compiler flag")
    )
    replacement = []
    for arch in archs:
        replacement += [
            '        cc_flag.append("-gencode")\n',
            f'        cc_flag.append("arch=compute_{arch},code=sm_{arch}")\n',
        ]
    replacement.append("\n")
    lines[start:end] = replacement
    setup.write_text("".join(lines))
    print(src)


if __name__ == "__main__":
    main()
