from __future__ import annotations

from helpers import notebook_bytes, upload_dataset, upload_notebook, wait_for_status

ADMIN = {"X-Admin-Token": "admin-test-token"}


async def _submit(client, headers, notebook_id, **overrides):
    response = await client.post(
        "/api/runs",
        headers=headers,
        json={"notebookId": notebook_id, **overrides},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_rerun_failed_run_copies_inputs(client, headers):
    dataset = await upload_dataset(client, headers, name="retry data")
    notebook = await upload_notebook(
        client,
        headers,
        'raise RuntimeError("boom")',
        name="failing notebook",
    )
    run = await _submit(
        client,
        headers,
        notebook["id"],
        datasetId=dataset["id"],
        name="will fail",
        parameters={"epochs": 3, "task": {"name": "demo"}},
        timeoutSeconds=30,
    )
    final = await wait_for_status(client, headers, run["id"], ("failed",))
    assert final["status"] == "failed"

    response = await client.post(f"/api/runs/{run['id']}/rerun", headers=headers)
    assert response.status_code == 200, response.text
    rerun = response.json()["data"]

    assert rerun["id"] != run["id"]
    assert rerun["status"] == "queued"
    assert rerun["notebookId"] == notebook["id"]
    assert rerun["datasetId"] == dataset["id"]
    assert rerun["parameters"] == {"epochs": 3, "task": {"name": "demo"}}
    assert rerun["timeoutSeconds"] == 30
    assert rerun["name"].endswith("· 重试")

    await wait_for_status(client, headers, rerun["id"], ("failed",))


async def test_rerun_cancelled_run_copies_inputs(client, headers, customer, db):
    notebook = await upload_notebook(
        client, headers, 'print("cancelled")', name="cancelled notebook"
    )
    row = db.get_notebook(customer["id"], notebook["id"])
    assert row is not None
    run = db.create_run(
        customer_id=customer["id"],
        notebook=row,
        dataset=None,
        name="cancelled run",
        kernel=None,
        parameters_json='{"reason":"manual"}',
        timeout_seconds=0,
    )
    db._execute("UPDATE runs SET status = 'cancelled' WHERE id = ?", (run["id"],))

    response = await client.post(f"/api/runs/{run['id']}/rerun", headers=headers)
    assert response.status_code == 200, response.text
    rerun = response.json()["data"]
    assert rerun["id"] != run["id"]
    assert rerun["status"] == "queued"
    assert rerun["parameters"] == {"reason": "manual"}
    assert rerun["name"].endswith("· 重试")

    await wait_for_status(client, headers, rerun["id"], ("succeeded", "failed"))


async def test_rerun_rejects_succeeded_run(client, headers):
    notebook = await upload_notebook(client, headers, 'print("ok")', name="ok notebook")
    run = await _submit(client, headers, notebook["id"], name="ok run")
    await wait_for_status(client, headers, run["id"], ("succeeded",))

    response = await client.post(f"/api/runs/{run['id']}/rerun", headers=headers)
    assert response.status_code == 409
    assert "失败或取消" in response.json()["message"]


async def test_rerun_rejects_platform_run_without_snapshot(client, headers, customer, db):
    run_id = "tr_platform_retry"
    db.create_execution_run(
        run_id=run_id,
        name="platform run",
        kernel=None,
        parameters_json=None,
        timeout_seconds=0,
        control_job_id="job-1",
        code_archive_path="/tmp/code.zip",
        code_sha256="deadbeef",
        entry=None,
        dataset_archive_path=None,
        dataset_sha256=None,
        assets_archive_path=None,
        assets_sha256=None,
        base_model=None,
        customer_id=customer["id"],
    )
    db._execute("UPDATE runs SET status = 'failed' WHERE id = ?", (run_id,))

    response = await client.post(f"/api/runs/{run_id}/rerun", headers=headers)
    assert response.status_code == 409
    assert "平台" in response.json()["message"]


async def test_rerun_platform_single_notebook_uses_executed_snapshot(client, headers, customer):
    response = await client.post(
        "/api/admin/executions",
        headers=ADMIN,
        data={
            "name": "platform failing run",
            "controlJobId": "job-rerun",
            "customerId": customer["id"],
            "parameters": '{"epochs": 2}',
            "timeoutSeconds": "30",
        },
        files={
            "code": (
                "train.ipynb",
                notebook_bytes('raise RuntimeError("platform boom")'),
                "application/json",
            )
        },
    )
    assert response.status_code == 200, response.text
    run = response.json()["data"]
    final = await wait_for_status(client, headers, run["id"], ("failed",))
    assert final["status"] == "failed"

    detail = (await client.get(f"/api/runs/{run['id']}", headers=headers)).json()["data"]
    assert detail["rerunnable"] is True

    response = await client.post(f"/api/runs/{run['id']}/rerun", headers=headers)
    assert response.status_code == 200, response.text
    rerun = response.json()["data"]
    assert rerun["id"] != run["id"]
    assert rerun["origin"] == "platform"
    assert rerun["parameters"] == {"epochs": 2}
    assert rerun["timeoutSeconds"] == 30
    assert rerun["name"].endswith("· 重试")

    await wait_for_status(client, headers, rerun["id"], ("failed",))
    for run_id in (rerun["id"], run["id"]):
        deleted = await client.delete(f"/api/runs/{run_id}", headers=headers)
        assert deleted.status_code == 200, deleted.text
