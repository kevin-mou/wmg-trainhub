from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import zipfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .config import Settings
from .dataset_catalog import (
    accessible_dataset_entries,
    dataset_catalog_path,
    dataset_entry,
    write_dataset_catalog,
)
from .dataset_mount import sync_dataset_mount
from .db import Database
from .environment import environment_snapshot
from .runtime_env import (
    RUNTIME_PACKAGE_ROOT,
    host_base_env,
    kernel_runtime_env,
    sandbox_env,
)
from .sandbox import DockerSandbox, SandboxSpec
from .sandbox_kernel import SandboxKernelManager
from .kernels import list_kernels
from .storage import Storage, extract_zip_safe, iter_files
from .utils import truncate

logger = logging.getLogger("trainhub.runner")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_CELL_OUTPUT_LIMIT = 20_000
_MESSAGE_LIMIT = 1000

# 训练脚本在训练过程中逐轮落盘的最佳检查点（完整模型包 + best_checkpoint.json），
# 训练被超时/中断杀掉时由它兜底生成结果清单。
CHECKPOINT_DIR_NAME = "best-checkpoint"
CHECKPOINT_INFO_NAME = "best_checkpoint.json"
RESULT_MANIFEST_NAME = "trainhub_result.json"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


@lru_cache(maxsize=1)
def _jupyter_bits() -> SimpleNamespace:
    try:
        import nbclient  # noqa: F401
        import nbformat
        from jupyter_core.utils import ensure_async
    except ImportError as exc:  # pragma: no cover - 部署缺依赖时给出明确提示
        raise RuntimeError(
            "服务器缺少 Jupyter 执行环境（nbclient / nbformat / ipykernel），"
            "请按 requirements.txt 安装后再提交训练"
        ) from exc
    return SimpleNamespace(nbformat=nbformat, ensure_async=ensure_async)


@lru_cache(maxsize=1)
def _streaming_client_class() -> type:
    from nbclient import NotebookClient

    class StreamingNotebookClient(NotebookClient):
        """把内核输出实时写入训练日志，同时保留 notebook 自身的输出结构。"""

        def __init__(self, *args: Any, log_writer: RunLogWriter | None = None, **kwargs: Any):
            self._trainhub_log = log_writer
            self.last_error: str | None = None
            super().__init__(*args, **kwargs)

        def output(self, outs: list, msg: dict, display_id: str | None, cell_index: int):
            writer = self._trainhub_log
            if writer is not None:
                try:
                    self._stream_message(writer, msg)
                except Exception:  # 日志写入失败不能影响训练本身
                    logger.debug("写入训练日志失败", exc_info=True)
            return super().output(outs, msg, display_id, cell_index)

        def _stream_message(self, writer: RunLogWriter, msg: dict) -> None:
            msg_type = msg.get("msg_type")
            content = msg.get("content") or {}
            if msg_type == "stream":
                writer.chunk(str(content.get("text") or ""))
            elif msg_type in ("execute_result", "display_data", "update_display_data"):
                data = content.get("data") or {}
                text = data.get("text/plain")
                if isinstance(text, list):
                    text = "".join(str(part) for part in text)
                if text:
                    text = str(text)
                    if len(text) > _CELL_OUTPUT_LIMIT:
                        text = text[:_CELL_OUTPUT_LIMIT] + "\n…（输出过长，已截断）"
                    writer.chunk(text if text.endswith("\n") else text + "\n")
            elif msg_type == "error":
                ename = str(content.get("ename") or "Error")
                evalue = str(content.get("evalue") or "")
                self.last_error = f"{ename}: {evalue}" if evalue else ename
                traceback_lines = content.get("traceback") or []
                if traceback_lines:
                    writer.chunk(
                        "\n".join(_strip_ansi(str(line)) for line in traceback_lines) + "\n"
                    )
                else:
                    writer.chunk(self.last_error + "\n")

        async def async_execute_cell(
            self,
            cell: Any,
            cell_index: int,
            execution_count: int | None = None,
            store_history: bool = True,
        ):
            writer = self._trainhub_log
            is_code = cell.cell_type == "code" and str(cell.source).strip()
            if writer is not None and is_code:
                writer.line(f"── 单元格 [{cell_index + 1}] ──")
            started = time.monotonic()
            try:
                return await super().async_execute_cell(
                    cell,
                    cell_index,
                    execution_count=execution_count,
                    store_history=store_history,
                )
            except Exception:
                if writer is not None and is_code:
                    writer.line(
                        f"✗ 单元格 [{cell_index + 1}] 失败（{time.monotonic() - started:.1f}s）"
                    )
                raise
            else:
                if writer is not None and is_code:
                    writer.line(f"✓ 单元格 [{cell_index + 1}]（{time.monotonic() - started:.1f}s）")

    return StreamingNotebookClient


class RunLogWriter:
    """训练日志落盘：逐行加时间戳，有大小上限；可选镜像到任务日志回调。"""

    def __init__(self, path: Path, max_bytes: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = path.open("a", encoding="utf-8", errors="replace")
        self._max_bytes = max(1024, max_bytes)
        try:
            self._bytes = path.stat().st_size
        except OSError:
            self._bytes = 0
        self._at_line_start = True
        self._truncated = False

    @staticmethod
    def _stamp() -> str:
        # 日志是给人看的原始文本，按服务所在主机的本地时间打戳；
        # 任务/接口时间仍统一用 UTC ISO（见 utils.utc_now）。
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S ")

    def _write(self, text: str) -> None:
        if self._truncated or not text:
            return
        size = len(text.encode("utf-8"))
        if self._bytes + size > self._max_bytes:
            notice = "\n[日志已达到大小上限，后续输出被截断]\n"
            self._fh.write(notice)
            self._fh.flush()
            self._truncated = True
            return
        self._fh.write(text)
        self._fh.flush()
        self._bytes += size

    def line(self, text: str = "") -> None:
        prefix = "" if self._at_line_start else "\n"
        self._write(f"{prefix}{self._stamp()}{text}\n")
        self._at_line_start = True

    def chunk(self, text: str) -> None:
        if not text:
            return
        parts: list[str] = []
        for piece in text.splitlines(keepends=True):
            if self._at_line_start:
                parts.append(self._stamp())
                self._at_line_start = False
            parts.append(piece)
            if piece.endswith("\n") or piece.endswith("\r"):
                self._at_line_start = True
        self._write("".join(parts))

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


def _format_exception(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return truncate(_strip_ansi(text), _MESSAGE_LIMIT) or exc.__class__.__name__


def _format_local_time(value: str | None) -> str:
    """把接口/DB 里的 UTC ISO 时间转成日志阅读用的本地时间。"""
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _run_parameters(run: dict[str, Any]) -> dict[str, Any]:
    raw = run.get("parameters") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        payload = json.loads(str(raw))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_checkpoint_fallback(
    output_dir: Path, run: dict[str, Any], message: str | None
) -> dict[str, Any] | None:
    """训练异常结束时，从已落盘的 best-checkpoint 生成可导入的结果清单。

    训练脚本每轮验证刷新最佳时把完整检查点写到 ``output/best-checkpoint/``
    （含 ``best_checkpoint.json`` 元数据）。超时/异常被杀时打包步骤不会执行，
    这里按与正常打包相同的清单口径补写 ``trainhub_result.json``（``partial: true``），
    使 output 产物可被控制面导入登记。返回写入的清单；不满足条件返回 None。
    """
    checkpoint = output_dir / CHECKPOINT_DIR_NAME
    if not (checkpoint / "model.safetensors").is_file():
        return None
    if not (checkpoint / "rl_agent_config.json").is_file():
        return None
    if (output_dir / RESULT_MANIFEST_NAME).is_file():
        # 正常打包已写出清单（或上次兜底已写过），不覆盖。
        return None
    info = _read_json_object(checkpoint / CHECKPOINT_INFO_NAME)
    params = _run_parameters(run)
    model_name = str(info.get("modelName") or params.get("modelName") or "").strip()
    base_model = str(info.get("baseModel") or run.get("base_model") or "").strip()
    if not model_name or not base_model:
        logger.warning("best-checkpoint 缺少 modelName/baseModel，跳过兜底清单")
        return None
    dataset = info.get("dataset") if isinstance(info.get("dataset"), dict) else {}
    dataset_name = str(dataset.get("name") or run.get("dataset_name") or "").strip() or None
    reason = (message or "").strip() or None
    epoch = info.get("epoch")
    family = str(info.get("family") or params.get("family") or "").strip() or None
    manifest = {
        "modelName": model_name,
        "baseModel": base_model,
        "adapterPath": CHECKPOINT_DIR_NAME,
        "packagePath": CHECKPOINT_DIR_NAME,
        "family": family,
        "dataset": {"name": dataset_name, "version": None},
        "metrics": info.get("metrics") if isinstance(info.get("metrics"), dict) else {},
        "backend": str(info.get("backend") or "cuda"),
        "partial": True,
        "fallback": {
            "source": CHECKPOINT_DIR_NAME,
            "epoch": epoch,
            "reason": reason,
            "writtenAt": info.get("writtenAt"),
        },
        "notes": (
            f"训练未正常结束（{reason or '未知原因'}）；从 epoch {epoch} 的最佳检查点导出"
            "（训练过程中逐轮落盘，非完整训练产物）"
        ),
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    target = output_dir / RESULT_MANIFEST_NAME
    temp = output_dir / f".{RESULT_MANIFEST_NAME}.tmp"
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, target)
    return manifest


class RunExecutor:
    """单实例内的训练执行器：DB 队列 + 固定并发 worker。"""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        storage: Storage,
        *,
        sandbox: DockerSandbox | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._storage = storage
        self._sandbox = sandbox or DockerSandbox(settings)
        self._queue: asyncio.Queue[str] | None = None
        self._workers: list[asyncio.Task] = []
        self._active_tasks: dict[str, asyncio.Task] = {}
        self._active_clients: dict[str, Any] = {}
        self._cancel_requested: set[str] = set()
        self._stopping = False
        self._started = False
        # 节点执行槽：客户 Notebook 训练与平台推送作业共享同一并发额度
        self.slot = asyncio.Semaphore(max(1, settings.max_concurrent_runs))

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._started:
            return
        self._queue = asyncio.Queue()
        self._stopping = False
        interrupted = self._db.recover_interrupted_runs("服务重启，训练中断")
        if interrupted:
            logger.warning("已把 %s 个中断的训练任务标记为失败", interrupted)
        for run_id in self._db.list_queued_run_ids():
            self._queue.put_nowait(run_id)
        worker_count = max(1, self._settings.max_concurrent_runs)
        self._workers = [
            asyncio.create_task(self._worker(index), name=f"trainhub-worker-{index}")
            for index in range(worker_count)
        ]
        self._started = True
        logger.info("训练执行器已启动（并发 %s）", worker_count)

    async def stop(self) -> None:
        if not self._started:
            return
        self._stopping = True
        for task in list(self._active_tasks.values()):
            task.cancel()
        for worker in self._workers:
            worker.cancel()
        pending = [*self._workers, *self._active_tasks.values()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._workers.clear()
        self._active_tasks.clear()
        self._active_clients.clear()
        self._db.recover_interrupted_runs("服务停止，训练中断")
        self._started = False
        logger.info("训练执行器已停止")

    def enqueue(self, run_id: str) -> None:
        if self._queue is None:
            logger.error("执行器尚未启动，训练任务 %s 将在服务启动后被拾取", run_id)
            return
        self._queue.put_nowait(run_id)

    def request_cancel(self, run_id: str, status: str) -> bool:
        if status == "queued" and self._db.cancel_queued_run(run_id):
            return True
        # 状态可能在读取与取消之间由 queued 变成 running：以数据库现值再判一次。
        current = self._db.get_run_any(run_id)
        if current is None or current["status"] not in ("queued", "running"):
            return False
        if current["status"] == "queued":
            return self._db.cancel_queued_run(run_id)
        self._cancel_requested.add(run_id)
        task = self._active_tasks.get(run_id)
        if task is not None:
            task.cancel()
        # 任务尚未登记时保留标记，_execute 入口会检查并直接结束。
        return True

    # ------------------------------------------------------------------ workers

    async def _worker(self, index: int) -> None:
        assert self._queue is not None
        while True:
            run_id = await self._queue.get()
            if self._stopping:
                self._queue.task_done()
                return
            task = asyncio.create_task(self._execute(run_id), name=f"trainhub-run-{run_id}")
            self._active_tasks[run_id] = task
            try:
                # 与平台作业共享执行槽：平台作业运行期间客户训练在此排队
                async with self.slot:
                    await task
            except asyncio.CancelledError:
                if self._stopping:
                    raise
                # 单个训练被用户取消，worker 继续下一个任务
            except Exception:
                logger.exception("训练任务执行异常：%s", run_id)
            finally:
                self._active_tasks.pop(run_id, None)
                self._queue.task_done()

    # ------------------------------------------------------------------ execution

    async def _execute(self, run_id: str) -> None:
        run = self._db.get_run_any(run_id)
        if run is None:
            return
        if not self._db.mark_run_running(run_id):
            return
        if run_id in self._cancel_requested:
            self._db.finish_run(
                run_id,
                status="cancelled",
                exit_code=None,
                message="训练已取消",
                log_path=None,
                output_path=None,
            )
            self._cancel_requested.discard(run_id)
            return
        run = self._db.get_run_any(run_id)
        assert run is not None

        customer_id = run["customer_id"]
        run_dir = self._storage.run_dir(customer_id, run_id)
        workdir = self._storage.run_work_dir(customer_id, run_id)
        output_dir = self._storage.run_output_dir(customer_id, run_id)
        log_path = self._storage.run_log_path(customer_id, run_id)
        metrics_path = self._storage.run_metrics_path(customer_id, run_id)
        environment_path = self._storage.run_environment_path(customer_id, run_id)
        home_dir = self._storage.run_home_dir(customer_id, run_id)
        tmp_dir = self._storage.run_tmp_dir(customer_id, run_id)

        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        for directory in (workdir / "dataset", output_dir, log_path.parent, home_dir, tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)

        writer = RunLogWriter(log_path, self._settings.max_log_bytes)
        nb = None
        nbformat = None
        client = None
        status = "failed"
        exit_code: int | None = 1
        message: str | None = None
        started = time.monotonic()

        try:
            writer.line("TrainHub 训练开始")
            writer.line(f"任务：{run['name']}（{run_id}）")
            writer.line(f"Notebook：{run['notebook_name']}")
            dataset_label = run["dataset_name"] or "无"
            if run.get("dataset_owner_id") and run["dataset_owner_id"] != run["customer_id"]:
                dataset_label += f"（来自 {run.get('dataset_owner_name') or '其他客户'}）"
            writer.line(f"数据集：{dataset_label}")
            writer.line(f"提交时间：{_format_local_time(run.get('created_at'))}")

            bits = _jupyter_bits()
            nbformat = bits.nbformat

            bundle_mode = bool(run.get("code_archive_path"))
            if bundle_mode:
                writer.line(
                    f"来源：平台执行（控制面作业 {run.get('control_job_id') or '-'}）；"
                    f"代码 sha256 {str(run.get('code_sha256') or '')[:12]}"
                )
                notebook_path, exec_cwd = self._prepare_bundle(run, workdir, writer)
                if run.get("dataset_archive_path"):
                    dataset_dir = workdir / "dataset"
                    dataset_dir.mkdir(parents=True, exist_ok=True)
                    count = extract_zip_safe(
                        Path(run["dataset_archive_path"]),
                        dataset_dir,
                        self._settings.max_dataset_bytes,
                    )
                    writer.line(
                        f"数据集已解压：{count} 个文件；sha256 "
                        f"{str(run.get('dataset_sha256') or '')[:12]} → dataset/"
                    )
                    if exec_cwd != workdir:
                        link = exec_cwd / "dataset"
                        if not link.exists():
                            try:
                                os.symlink(dataset_dir, link)
                            except OSError:
                                pass
                else:
                    writer.line("数据集：未随任务上传（由脚本按名称从节点 hub 加载）")
                if run.get("assets_archive_path"):
                    assets_dir = workdir / "assets"
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    count = extract_zip_safe(
                        Path(run["assets_archive_path"]),
                        assets_dir,
                        self._settings.max_assets_bytes,
                    )
                    writer.line(
                        f"资产包已解压：{count} 个文件；sha256 "
                        f"{str(run.get('assets_sha256') or '')[:12]} → assets/"
                    )
            else:
                notebook = self._db.get_notebook_any(run["notebook_id"])
                if notebook is None:
                    raise RuntimeError("Notebook 不存在（可能在排队期间被删除）")
                source_path = Path(notebook["storage_path"])
                if not source_path.is_file():
                    raise RuntimeError("Notebook 源文件缺失，请重新上传")
                notebook_path = workdir / "notebook.ipynb"
                shutil.copy2(source_path, notebook_path)
                exec_cwd = workdir

                self._link_dataset(run.get("dataset_id"), workdir / "dataset", writer)

            catalog_entries = self._dataset_catalog_entries(run, workdir)
            try:
                write_dataset_catalog(workdir, customer_id=customer_id, entries=catalog_entries)
            except OSError:
                logger.warning("写入数据集清单失败", exc_info=True)

            kernel = self._resolve_kernel(run)
            writer.line(f"内核：{kernel or 'Jupyter 默认'}")
            env = self._build_env(run, workdir, output_dir, home_dir, tmp_dir, metrics_path)

            nb = nbformat.read(str(notebook_path), as_version=4)
            self._apply_kernel(nb, kernel)

            kernel_spec: dict[str, Any] = {}
            try:
                metadata = nb.get("metadata") or {}
                raw_spec = metadata.get("kernelspec") or {}
                if isinstance(raw_spec, dict):
                    kernel_spec = raw_spec
            except (AttributeError, TypeError):
                kernel_spec = {}
            try:
                snapshot = await asyncio.to_thread(
                    environment_snapshot,
                    requested_kernel=kernel,
                    kernel_spec=kernel_spec,
                )
                if getattr(self._settings, "sandbox_mode", "none") == "docker":
                    snapshot["sandbox"] = {
                        "mode": "docker",
                        "image": self._settings.sandbox_image,
                        "network": self._settings.sandbox_network,
                        "readOnlyRootfs": True,
                        "capDrop": "ALL",
                    }
                temp_environment = environment_path.with_name(
                    f"{environment_path.name}.{os.getpid()}.tmp"
                )
                temp_environment.write_text(
                    json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(temp_environment, environment_path)
            except Exception:
                logger.warning("写入执行环境快照失败", exc_info=True)

            client_class = _streaming_client_class()
            client_kwargs: dict[str, Any] = {
                "timeout": self._settings.cell_timeout_seconds or None,
                "log_writer": writer,
            }
            # 未显式指定内核时不传 kernel_name，让 nbclient 使用 notebook
            # metadata 或 Jupyter 的默认内核（节点环境自行准备）。
            if kernel and getattr(self._settings, "sandbox_mode", "none") != "docker":
                client_kwargs["kernel_name"] = kernel
            if getattr(self._settings, "sandbox_mode", "none") == "docker":
                self._sandbox.ensure_available()
                dataset_dirs: list[Path] = []
                work_root = workdir.resolve()
                for entry in catalog_entries:
                    # 清单里的每个目录都要挂进容器：load_dataset 可能返回任一条目，
                    # 共享数据集的目录属于其他客户，不能按当前客户 ID 推导。
                    # 落在 work 目录内的（平台任务随任务上传的数据集）已随 work 挂载。
                    directory = Path(str(entry.get("dir") or ""))
                    if not directory.is_absolute():
                        continue
                    try:
                        directory.resolve().relative_to(work_root)
                    except ValueError:
                        dataset_dirs.append(directory)
                ipc_dir = self._sandbox.new_ipc_dir()
                sandbox_environment = sandbox_env(
                    self._settings,
                    env,
                    home_dir=home_dir,
                    model_dir=self._settings.model_dir_path,
                    network=self._settings.sandbox_network,
                )
                spec = SandboxSpec(
                    name=self._sandbox.container_name("run", run_id),
                    kind="run",
                    key=run_id,
                    customer_id=customer_id,
                    work_dir=workdir,
                    cwd=exec_cwd,
                    output_dir=output_dir,
                    home_dir=home_dir,
                    ipc_dir=ipc_dir,
                    env=sandbox_environment,
                    dataset_dirs=dataset_dirs,
                    logs_dir=log_path.parent,
                    model_dir=self._settings.model_dir_path,
                    runtime_dir=RUNTIME_PACKAGE_ROOT,
                    python=getattr(self._settings, "sandbox_python", "python3"),
                )
                manager = SandboxKernelManager(sandbox=self._sandbox, spec=spec)
                client = client_class(nb, km=manager, **client_kwargs)
            else:
                client = client_class(nb, **client_kwargs)
            self._active_clients[run_id] = client

            timeout_seconds = int(run.get("timeout_seconds") or 0)
            execution = client.async_execute(cwd=str(exec_cwd), env=env)
            exec_task = asyncio.create_task(execution, name=f"trainhub-exec-{run_id}")
            writer.line("开始执行 notebook")
            try:
                if timeout_seconds > 0:
                    done, _pending = await asyncio.wait({exec_task}, timeout=timeout_seconds)
                    if not done:
                        exec_task.cancel()
                        try:
                            await exec_task
                        except BaseException:
                            pass
                        raise RuntimeError(f"训练超时（超过 {timeout_seconds} 秒）")
                    exec_task.result()
                else:
                    await exec_task
            except asyncio.CancelledError:
                exec_task.cancel()
                try:
                    await exec_task
                except BaseException:
                    pass
                raise
            if getattr(client, "last_error", None):
                raise RuntimeError(f"单元格执行失败：{client.last_error}")

            status = "succeeded"
            exit_code = 0
            message = "训练完成"
            writer.line(f"训练完成（{time.monotonic() - started:.1f}s）")
        except asyncio.CancelledError:
            if run_id in self._cancel_requested:
                status, exit_code, message = "cancelled", None, "训练已取消"
            else:
                status, exit_code, message = "failed", 1, "服务停止，训练中断"
            writer.line(message)
            raise
        except Exception as exc:
            if run_id in self._cancel_requested:
                # 取消会中断内核，nbclient 清理期可能抛 DeadKernelError 之类的异常，
                # 以取消标记为准，而不是异常类型。
                status, exit_code, message = "cancelled", None, "训练已取消"
                writer.line(message)
            else:
                status, exit_code = "failed", 1
                message = _format_exception(exc)
                last_error = getattr(client, "last_error", None)
                if last_error and last_error not in message:
                    message = f"{last_error}｜{message}"
                writer.line(f"训练失败：{message}")
        finally:
            await self._shutdown_client(client)
            if status != "succeeded":
                try:
                    fallback = _write_checkpoint_fallback(output_dir, run, message)
                    if fallback is not None:
                        writer.line(
                            "训练未正常结束：已从 best-checkpoint 生成结果清单"
                            f"（epoch {fallback.get('fallback', {}).get('epoch')}，"
                            f"partial=true），产物可导入登记"
                        )
                except Exception:  # 兜底失败不能影响正常收尾
                    logger.warning("生成 best-checkpoint 兜底结果清单失败", exc_info=True)
            if nb is not None and nbformat is not None:
                try:
                    nbformat.write(nb, str(output_dir / "executed_notebook.ipynb"))
                except Exception:
                    logger.warning("保存执行后的 notebook 失败", exc_info=True)
            try:
                writer.line(f"结束状态：{status}")
            finally:
                writer.close()
            message = truncate(message, _MESSAGE_LIMIT)
            self._db.finish_run(
                run_id,
                status=status,
                exit_code=exit_code,
                message=message,
                log_path=str(log_path),
                output_path=str(output_dir),
            )
            if not self._settings.keep_run_workdir:
                shutil.rmtree(workdir, ignore_errors=True)
                shutil.rmtree(home_dir, ignore_errors=True)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if run.get("code_archive_path"):
                    # 平台推送的输入包只是本次执行的搬运件：代码/数据版本在控制面，
                    # 执行完即可回收（产物与日志仍保留）。
                    self._storage.remove_tree(self._storage.execution_dir(run_id))
            self._active_clients.pop(run_id, None)
            self._cancel_requested.discard(run_id)
            elapsed = time.monotonic() - started
            if status == "succeeded":
                logger.info("训练 %s 完成（%.1fs）", run_id, elapsed)
            else:
                logger.warning(
                    "训练 %s 结束：%s（%.1fs）%s", run_id, status, elapsed, message or ""
                )

    # ------------------------------------------------------------------ helpers

    def _prepare_bundle(
        self, run: dict[str, Any], workdir: Path, writer: RunLogWriter
    ) -> tuple[Path, Path]:
        """解开平台推送的代码包，返回 (入口 notebook, 执行 cwd)。

        代码包支持单个 .ipynb 或 zip（zip 内可带辅助模块）；TrainHub 只按本次运行
        的输入执行，不保存/解释版本信息（版本由控制面作业记录）。
        """
        archive = Path(str(run.get("code_archive_path") or ""))
        if not archive.is_file():
            raise RuntimeError("代码包缺失，请重新提交")
        code_root = workdir / "code"
        code_root.mkdir(parents=True, exist_ok=True)
        entry = (run.get("entry") or "").strip()
        if archive.suffix.lower() == ".ipynb" and not zipfile.is_zipfile(archive):
            target = code_root / "notebook.ipynb"
            shutil.copy2(archive, target)
            writer.line("代码包：单个 notebook")
            return target, code_root
        if not zipfile.is_zipfile(archive):
            raise RuntimeError("代码包只支持 .ipynb 或 zip")
        count = extract_zip_safe(archive, code_root, self._settings.max_code_bytes)
        writer.line(f"代码包已解压：{count} 个文件 → code/")
        root_resolved = code_root.resolve()
        candidate: Path | None = None
        if entry:
            candidate = (root_resolved / entry).resolve()
            try:
                candidate.relative_to(root_resolved)
            except ValueError as exc:
                raise RuntimeError(f"入口 notebook 超出代码包目录: {entry}") from exc
            if not candidate.is_file():
                raise RuntimeError(f"入口 notebook 不存在: {entry}")
        else:
            top_level = sorted(root_resolved.glob("*.ipynb"))
            nested = sorted(path for path in root_resolved.rglob("*.ipynb") if path.is_file())
            candidate = (top_level or nested or [None])[0]  # type: ignore[assignment]
        if candidate is None:
            raise RuntimeError("代码包内没有 .ipynb 入口")
        writer.line(f"入口 notebook：{candidate.relative_to(root_resolved)}")
        return candidate, candidate.parent

    def _link_dataset(self, dataset_id: str | None, target: Path, writer: RunLogWriter) -> None:
        if not dataset_id:
            return
        files = self._db.get_dataset_files(dataset_id)
        linked, missing = sync_dataset_mount(files, target)
        for name in missing:
            writer.line(f"警告：数据集文件缺失或无法挂载 {name}")
        writer.line(f"数据集已挂载：{linked}/{len(files)} 个文件 → work/dataset")

    def _dataset_catalog_entries(self, run: dict[str, Any], workdir: Path) -> list[dict[str, Any]]:
        """本次执行可见的数据集清单（trainhub_runtime.load_dataset 的数据源）。

        - 随任务上传了数据集归档（仅通用 Admin API 入口显式传入时）：只暴露这一份；
        - 否则（训练与受控评估都只提交代码）：暴露当前客户可见的全部数据集（自有 + 共享），
          路径按数据集所有者解析，避免用当前客户 ID 拼路径；脚本/评估器按 hub 数据集名
          （``<name>@v<version>``）用 ``trainhub_runtime.load_dataset`` 读取。
        """
        customer_id = run["customer_id"]
        if run.get("dataset_archive_path"):
            return [
                dataset_entry(
                    name=(run.get("dataset_name") or "").strip() or "dataset",
                    directory=workdir / "dataset",
                    owner_id=customer_id,
                    selected=True,
                )
            ]

        selected_id = (run.get("dataset_id") or "").strip() or None
        entries = accessible_dataset_entries(
            self._db, self._storage, customer_id, selected_id=selected_id
        )
        if selected_id and not any(entry.get("dataset_id") == selected_id for entry in entries):
            # 提交后所有者取消共享：任务按提交时的快照继续执行，路径仍取所有者目录。
            owner_id = (run.get("dataset_owner_id") or "").strip() or customer_id
            directory = self._storage.dataset_files_dir(owner_id, selected_id)
            if directory.is_dir():
                entries.append(
                    dataset_entry(
                        name=(run.get("dataset_name") or "").strip() or selected_id,
                        directory=directory,
                        dataset_id=selected_id,
                        owner_id=owner_id,
                        owner_name=run.get("dataset_owner_name") or "",
                        shared=owner_id != customer_id,
                        selected=True,
                    )
                )
        return entries

    def _resolve_kernel(self, run: dict[str, Any]) -> str | None:
        """任务显式指定时校验；未指定则返回 None，交给 Jupyter 决定。"""
        requested = str(run.get("kernel") or "").strip()
        if getattr(self._settings, "sandbox_mode", "none") == "docker":
            # 沙箱镜像自带 Python 内核；宿主 kernelspec 只用于本机模式。
            return requested or None
        if not requested:
            return None
        names = {item["name"] for item in list_kernels()}
        if not names:
            raise RuntimeError("服务器没有可用的 Jupyter 内核，请在节点上准备 Jupyter 环境")
        if requested not in names:
            raise RuntimeError(f"内核不可用：{requested}；可用内核：{', '.join(sorted(names))}")
        return requested

    @staticmethod
    def _apply_kernel(nb: Any, kernel: str | None) -> None:
        if not kernel:
            return
        metadata = nb.setdefault("metadata", {})
        spec = metadata.setdefault("kernelspec", {})
        spec["name"] = kernel
        spec["display_name"] = spec.get("display_name") or kernel
        spec["language"] = spec.get("language") or "python"

    def _build_env(
        self,
        run: dict[str, Any],
        workdir: Path,
        output_dir: Path,
        home_dir: Path,
        tmp_dir: Path,
        metrics_path: Path,
    ) -> dict[str, str]:
        env = host_base_env(self._settings)
        parameters = run.get("parameters") or "{}"
        env.update(
            {
                "WMG_RUN_ID": run["id"],
                "WMG_RUN_NAME": run["name"],
                "WMG_CUSTOMER_ID": run["customer_id"],
                "WMG_NOTEBOOK_NAME": run.get("notebook_name") or "",
                "WMG_DATASET_NAME": run.get("dataset_name") or "",
                "WMG_DATASET_ID": run.get("dataset_id") or "",
                "WMG_DATASET_CATALOG": str(dataset_catalog_path(workdir)),
                "WMG_DATASET_DIR": str(workdir / "dataset"),
                "DATASET_DIR": str(workdir / "dataset"),
                "WMG_OUTPUT_DIR": str(output_dir),
                "OUTPUT_DIR": str(output_dir),
                "WMG_METRICS_FILE": str(metrics_path),
                "WMG_WORK_DIR": str(workdir),
                "WMG_PARAMS": parameters,
                "HOME": str(home_dir),
                "XDG_CACHE_HOME": str(home_dir / ".cache"),
                "MPLCONFIGDIR": str(home_dir / ".matplotlib"),
                "IPYTHONDIR": str(home_dir / ".ipython"),
                "JUPYTER_RUNTIME_DIR": str(home_dir / "runtime"),
                "TMPDIR": str(tmp_dir),
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "PYTHONUNBUFFERED": "1",
            }
        )
        if run.get("code_archive_path"):
            env.update(
                {
                    "WMG_EXECUTION_ORIGIN": "platform",
                    "WMG_CONTROL_JOB_ID": str(run.get("control_job_id") or ""),
                    "WMG_CODE_SHA256": str(run.get("code_sha256") or ""),
                    "WMG_DATASET_SHA256": str(run.get("dataset_sha256") or ""),
                    "WMG_ASSETS_SHA256": str(run.get("assets_sha256") or ""),
                    "WMG_BASE_MODEL": str(run.get("base_model") or ""),
                }
            )
            assets_dir = workdir / "assets"
            if assets_dir.is_dir():
                env["WMG_ASSETS_DIR"] = str(assets_dir)
                if (assets_dir / "model").is_dir():
                    env["WMG_MODEL_DIR"] = str(assets_dir / "model")
                if (assets_dir / "baseline").is_dir():
                    env["WMG_BASELINE_MODEL_DIR"] = str(assets_dir / "baseline")
        # 共享模型缓存 + 运行时助手：交互式内核与整本训练运行使用同一份缓存。
        env.update(kernel_runtime_env(self._settings, env))
        return env

    async def _shutdown_client(self, client: Any) -> None:
        if client is None:
            return
        from jupyter_core.utils import ensure_async

        manager = getattr(client, "km", None)
        if manager is None:
            return
        try:
            await ensure_async(manager.shutdown_kernel(now=True))
        except Exception:
            logger.debug("关闭训练内核失败", exc_info=True)
        try:
            await ensure_async(manager.cleanup_resources())
        except Exception:
            logger.debug("清理训练内核资源失败", exc_info=True)


def scan_outputs(output_dir: Path) -> dict[str, Any]:
    files, truncated = iter_files(output_dir, limit=2000)
    return {
        "files": [{"path": path, "sizeBytes": size} for path, size in files],
        "count": len(files),
        "bytes": sum(size for _path, size in files),
        "truncated": truncated,
    }
