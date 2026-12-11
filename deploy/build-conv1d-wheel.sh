#!/bin/sh
# 在节点宿主机上预编译 causal-conv1d wheel，供 CUDA 沙箱镜像安装（deploy/sandbox/Dockerfile.cuda）。
#
# 镜像内不安装 CUDA 工具链：复用宿主机已有的 CUDA（/usr/local/cuda-13.0）与 trainer-venv
# 里的 torch 编译一次，产物放在 deploy/sandbox/wheels/（repo 根 .gitignore 已忽略 wheels/）；
# 之后 docker build 只 COPY 并安装该 wheel。轮子按 venv 的 Python 版本与 torch 大版本编译，
# 升级 torch 后需删除旧 wheel 重新执行本脚本（镜像里的 import 校验会兜住 ABI 不匹配）。
#
# 用法（在节点上、以 TrainHub 运行用户执行；build-sandbox-image.sh cuda 会自动调用）：
#   deploy/build-conv1d-wheel.sh
# 可覆盖的环境变量：
#   CONV1D_VERSION=1.7.0
#   TRAINHUB_TRAINER_PYTHON=/opt/trainhub/trainer-venv/bin/python
#   CUDA_HOME=/usr/local/cuda-13.0
#   SANDBOX_GPU_ARCHS=120   # 逗号分隔；缺省按 nvidia-smi 探测，再兜底 120
#   PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
#   MAX_JOBS=8
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
OUT_DIR="$ROOT/deploy/sandbox/wheels"
VERSION="${CONV1D_VERSION:-1.7.0}"
INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"

PY="${TRAINHUB_TRAINER_PYTHON:-/opt/trainhub/trainer-venv/bin/python}"
[ -x "$PY" ] || {
    echo "未找到训练 venv 解释器：$PY" >&2
    echo "请先部署 TrainHub 训练环境，或用 TRAINHUB_TRAINER_PYTHON 指定带 torch 的解释器" >&2
    exit 1
}

if [ -z "${CUDA_HOME:-}" ]; then
    for candidate in /usr/local/cuda-13.0 /usr/local/cuda; do
        if [ -x "$candidate/bin/nvcc" ]; then
            CUDA_HOME="$candidate"
            break
        fi
    done
fi
[ -n "${CUDA_HOME:-}" ] && [ -x "$CUDA_HOME/bin/nvcc" ] || {
    echo "未找到 CUDA 工具链（nvcc）：可设置 CUDA_HOME（当前 ${CUDA_HOME:-未设置}）" >&2
    exit 1
}
export CUDA_HOME

mkdir -p "$OUT_DIR"
if ls "$OUT_DIR"/causal_conv1d-"$VERSION"-*.whl >/dev/null 2>&1; then
    echo "已存在 causal_conv1d $VERSION wheel：$(ls "$OUT_DIR"/causal_conv1d-"$VERSION"-*.whl)"
    exit 0
fi

ARCHS="${SANDBOX_GPU_ARCHS:-}"
if [ -z "$ARCHS" ] && command -v nvidia-smi >/dev/null 2>&1; then
    ARCHS="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null \
        | tr -d '.' | sort -u | tr '\n' ',' | sed 's/,$//')"
fi
[ -n "$ARCHS" ] || ARCHS=120

echo "预编译 causal-conv1d $VERSION（GPU 架构 $ARCHS，CUDA_HOME=$CUDA_HOME，解释器 $PY）"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT INT TERM

# --no-build-isolation：sdist 的 setup.py 需要 import torch 才能生成元数据，
# 必须复用 trainer-venv 里已装的 torch/setuptools，而不是拉隔离构建环境。
"$PY" -m pip download --no-cache-dir --no-deps --no-binary :all: --no-build-isolation \
    --index-url "$INDEX_URL" "causal-conv1d==$VERSION" -d "$TMP/sdist"
SRC="$("$PY" "$ROOT/deploy/sandbox/patch_conv1d_gencode.py" "$TMP/sdist" "$ARCHS")"

MAX_JOBS="${MAX_JOBS:-8}" "$PY" -m pip wheel --no-cache-dir --no-deps \
    --no-build-isolation --wheel-dir "$OUT_DIR" "$SRC"

ls -l "$OUT_DIR"/causal_conv1d-"$VERSION"-*.whl
echo "wheel 已就绪，可构建沙箱镜像：deploy/build-sandbox-image.sh cuda"
