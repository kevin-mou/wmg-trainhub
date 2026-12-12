from __future__ import annotations

import hashlib
import json
import secrets
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from ..db import Database
from ..metrics import DEFAULT_MAX_POINTS
from ..responses import ApiError, ok, page_data
from ..runner import RunExecutor
from ..schemas import RunCreate
from ..serializers import run_public
from ..services import (
    create_run,
    delete_run,
    get_run_or_404,
    output_file,
    output_zip,
    read_run_log_slice,
    run_environment,
    run_log_file,
    run_metrics,
    run_outputs,
)
from ..storage import Storage
from ..utils import truncate
from .deps import (
    client_ip,
    current_customer,
    get_db,
    get_executor,
    get_storage,
)

router = APIRouter(prefix="/api/runs", tags=["runs"])

RUN_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")


def _has_logs(storage: Storage, run: dict) -> bool:
    path = (
        Path(run["log_path"])
        if run.get("log_path")
        else storage.run_log_path(run["customer_id"], run["id"])
    )
    return path.is_file()


def _executed_notebook_path(storage: Storage, run: dict) -> Path:
    return storage.run_output_dir(run["customer_id"], run["id"]) / "executed_notebook.ipynb"


def _rerunnable(storage: Storage, run: dict) -> bool:
    """当前节点是否具备重新运行所需的输入。

    客户任务依赖原 Notebook 当前版本；平台任务不再保存原始代码包，
    只支持单个 .ipynb 且无数据集/资产包的任务从 executed_notebook 快照重跑。
    """
    if run["status"] not in ("failed", "cancelled"):
        return False
    origin = run.get("origin") or "customer"
    if origin == "customer":
        return bool(run.get("notebook_id"))
    if origin != "platform":
        return False
    if run.get("dataset_archive_path") or run.get("assets_archive_path"):
        return False
    code = Path(str(run.get("code_archive_path") or ""))
    if code.suffix.lower() != ".ipynb":
        return False
    return _executed_notebook_path(storage, run).is_file()


@router.get("")
def list_runs(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    if status and status not in RUN_STATUSES:
        raise ApiError(f"status 只能是：{', '.join(RUN_STATUSES)}", 400)
    rows, total = db.list_runs(customer["id"], page, size, status, q)
    records = [
        run_public(row, has_logs=_has_logs(storage, row), rerunnable=_rerunnable(storage, row))
        for row in rows
    ]
    return ok(page_data(records, total, page, size))


@router.post("")
def submit_run(
    request: Request,
    payload: RunCreate,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    executor: RunExecutor = Depends(get_executor),
) -> dict:
    run = create_run(
        db=db,
        settings=request.app.state.settings,
        customer=customer,
        notebook_id=payload.notebookId,
        dataset_id=payload.datasetId,
        name=payload.name,
        kernel=payload.kernel,
        parameters=payload.parameters,
        timeout_seconds=payload.timeoutSeconds,
        ip=client_ip(request),
    )
    executor.enqueue(run["id"])
    return ok(run_public(run, has_logs=False), message="训练任务已入队", code=201)


def _create_platform_rerun(*, db: Database, storage: Storage, run: dict, ip: str | None) -> dict:
    """从平台任务的 executed_notebook 快照重建一次平台执行。"""
    source = _executed_notebook_path(storage, run)
    if not source.is_file():
        raise ApiError("平台任务没有可用的执行快照，无法重新运行", 409)
    filename = Path(str(run.get("code_archive_path") or "")).name or "notebook.ipynb"
    new_run_id = "tr_" + secrets.token_hex(6)
    target = storage.execution_code_path(new_run_id, filename)
    name = truncate(f"{run['name']} · 重试", 120) or run["name"]
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    try:
        rerun = db.create_execution_run(
            run_id=new_run_id,
            name=name,
            kernel=run.get("kernel"),
            parameters_json=run.get("parameters"),
            timeout_seconds=int(run.get("timeout_seconds") or 0),
            control_job_id=run.get("control_job_id"),
            code_archive_path=str(target),
            code_sha256=digest,
            entry=None,
            dataset_archive_path=None,
            dataset_sha256=None,
            assets_archive_path=None,
            assets_sha256=None,
            base_model=run.get("base_model"),
            customer_id=run["customer_id"],
            dataset_name=run.get("dataset_name"),
        )
    except BaseException:
        storage.remove_tree(storage.execution_dir(new_run_id))
        raise
    db.add_activity(
        run["customer_id"],
        "run.create",
        target_type="run",
        target_id=new_run_id,
        detail=name,
        ip=ip,
    )
    return rerun


@router.post("/{run_id}/rerun")
def rerun_run(
    request: Request,
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
    executor: RunExecutor = Depends(get_executor),
) -> dict:
    """重新运行：客户任务复制当前输入；平台单 Notebook 任务用执行快照重建。"""
    run = get_run_or_404(db, customer, run_id)
    if run["status"] not in ("failed", "cancelled"):
        raise ApiError("只有失败或取消的任务可以重新运行", 409)
    origin = run.get("origin") or "customer"
    if origin == "customer":
        if not run.get("notebook_id"):
            raise ApiError("任务没有关联 Notebook，无法重新运行", 400)
        parameters = None
        if run.get("parameters"):
            try:
                parameters = json.loads(run["parameters"])
            except (TypeError, ValueError) as exc:
                raise ApiError("任务参数快照损坏，无法重新运行", 400) from exc
            if not isinstance(parameters, dict):
                raise ApiError("任务参数快照不是 JSON 对象，无法重新运行", 400)

        rerun = create_run(
            db=db,
            settings=request.app.state.settings,
            customer=customer,
            notebook_id=run["notebook_id"],
            dataset_id=run.get("dataset_id"),
            name=f"{run['name']} · 重试",
            kernel=run.get("kernel"),
            parameters=parameters,
            timeout_seconds=run.get("timeout_seconds"),
            ip=client_ip(request),
        )
    elif origin == "platform":
        if not _rerunnable(storage, run):
            raise ApiError(
                "平台任务仅支持单个 Notebook、无数据集/资产包的执行快照重新运行",
                409,
            )
        rerun = _create_platform_rerun(db=db, storage=storage, run=run, ip=client_ip(request))
    else:
        raise ApiError("该类型任务不支持重新运行", 409)
    executor.enqueue(rerun["id"])
    return ok(run_public(rerun, has_logs=False), message="任务已重新提交", code=201)


@router.get("/{run_id}")
def get_run(
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    run = get_run_or_404(db, customer, run_id)
    payload = run_public(
        run, has_logs=_has_logs(storage, run), rerunnable=_rerunnable(storage, run)
    )
    log_path = (
        Path(run["log_path"])
        if run.get("log_path")
        else storage.run_log_path(customer["id"], run_id)
    )
    payload["logBytes"] = log_path.stat().st_size if log_path.is_file() else 0
    payload["outputs"] = run_outputs(storage, customer, run)
    payload["environment"] = run_environment(storage=storage, customer=customer, run=run)
    return ok(payload)


@router.post("/{run_id}/cancel")
def cancel_run(
    request: Request,
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    executor: RunExecutor = Depends(get_executor),
) -> dict:
    run = get_run_or_404(db, customer, run_id)
    if run["status"] not in ("queued", "running"):
        raise ApiError("训练任务已结束，无法取消", 409)
    accepted = executor.request_cancel(run_id, run["status"])
    refreshed = db.get_run(customer["id"], run_id) or run
    if not accepted and refreshed["status"] in ("queued", "running"):
        raise ApiError("取消请求未能生效，请重试", 409)
    db.add_activity(
        customer["id"],
        "run.cancel",
        target_type="run",
        target_id=run_id,
        detail=run["name"],
        ip=client_ip(request),
    )
    return ok(run_public(refreshed), message="已请求取消训练")


@router.get("/{run_id}/logs")
def get_run_logs(
    run_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(256 * 1024, ge=1, le=1024 * 1024),
    tail: bool = Query(False),
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    run = get_run_or_404(db, customer, run_id)
    return ok(
        read_run_log_slice(
            db=db,
            storage=storage,
            customer=customer,
            run=run,
            offset=offset,
            limit=limit,
            tail=tail,
        )
    )


@router.get("/{run_id}/metrics")
def get_run_metrics(
    run_id: str,
    maxPoints: int = Query(DEFAULT_MAX_POINTS, ge=100, le=5000),
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    run = get_run_or_404(db, customer, run_id)
    return ok(run_metrics(storage=storage, customer=customer, run=run, max_points=maxPoints))


@router.get("/{run_id}/logs/download")
async def download_run_logs(
    request: Request,
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> FileResponse:
    run = get_run_or_404(db, customer, run_id)
    path, filename = await run_in_threadpool(
        run_log_file, storage=storage, customer=customer, run=run
    )
    db.add_activity(
        customer["id"],
        "log.download",
        target_type="run",
        target_id=run_id,
        detail=run["name"],
        ip=client_ip(request),
    )
    return FileResponse(Path(path), filename=filename, media_type="text/plain; charset=utf-8")


@router.get("/{run_id}/outputs")
def list_run_outputs(
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    run = get_run_or_404(db, customer, run_id)
    return ok(run_outputs(storage, customer, run))


@router.get("/{run_id}/outputs/download")
async def download_run_outputs(
    request: Request,
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> FileResponse:
    run = get_run_or_404(db, customer, run_id)
    path, filename = await run_in_threadpool(
        output_zip, storage=storage, customer=customer, run=run
    )
    db.add_activity(
        customer["id"],
        "outputs.download",
        target_type="run",
        target_id=run_id,
        detail=run["name"],
        ip=client_ip(request),
    )
    return FileResponse(Path(path), filename=filename, media_type="application/zip")


@router.get("/{run_id}/outputs/file")
async def download_single_output(
    request: Request,
    run_id: str,
    path: str = Query(..., min_length=1, max_length=1024),
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> FileResponse:
    run = get_run_or_404(db, customer, run_id)
    resolved, filename, media_type = output_file(
        storage=storage, customer=customer, run=run, relative=path
    )
    db.add_activity(
        customer["id"],
        "output.download",
        target_type="run",
        target_id=run_id,
        detail=path,
        ip=client_ip(request),
    )
    return FileResponse(Path(resolved), filename=filename, media_type=media_type)


@router.delete("/{run_id}")
def remove_run(
    request: Request,
    run_id: str,
    customer: dict = Depends(current_customer),
    db: Database = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> dict:
    delete_run(
        db=db,
        storage=storage,
        customer=customer,
        run_id=run_id,
        ip=client_ip(request),
    )
    return ok(None, message="训练任务已删除")
