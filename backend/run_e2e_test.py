"""End-to-end test driver.

Usage:
  .venv\Scripts\python.exe run_e2e_test.py
"""
import os
import sys
import json
import time
from pathlib import Path
from urllib import request as urlreq
from urllib import error as urlerr

BASE = "http://127.0.0.1:8000"
DATA_DIR = Path(r"d:\project\BOYANG\yunying\lark-field-value\data\test_sample")
SKU_FILE = str(DATA_DIR / "sku.xlsx")
ADD_FILE = str(DATA_DIR / "add_field.xlsx")


def http(method: str, path: str, body: dict | None = None, timeout: float = 30.0):
    url = BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urlreq.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urlreq.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode("utf-8")
            return resp.status, json.loads(payload) if payload else {}
    except urlerr.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"raw": body}
        return e.code, payload


def step(title: str):
    print(f"\n=== {title} ===")


def main():
    failures: list[str] = []

    step("0. /health")
    code, body = http("GET", "/health")
    print(f"  {code} {body}")
    if code != 200 or body.get("status") != "healthy":
        failures.append("health check failed")

    step("1. GET /")
    code, body = http("GET", "/")
    print(f"  {code} {body.get('name')}")
    if code != 200:
        failures.append("root failed")

    step("2. GET /api/config")
    code, body = http("GET", "/api/config")
    print(f"  {code} sku_image_mode={body.get('sku_image_mode')} model={body.get('model')}")
    if code != 200:
        failures.append("config get failed")

    step("3. PUT /api/config (set long-image)")
    code, body = http("PUT", "/api/config", {"sku_image_mode": "long-image"})
    print(f"  {code} {body}")
    if code != 200:
        failures.append("config update failed")

    step("4. POST /api/tasks (create)")
    # 从 .env 读默认模型，避免在脚本里硬编码
    default_model = "qwen3.8-max"
    env_file = Path(r"d:\project\BOYANG\yunying\lark-field-value\backend\.env")
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("DEFAULT_MODEL="):
                default_model = line.split("=", 1)[1].strip()
                break

    payload = {
        "name": "e2e-test-e1",
        "sku_file": SKU_FILE,
        "add_field_file": ADD_FILE,
        "lark_url": "",
        "sku_image_mode": "long-image",
        "lark_image_mode": "sku",
        "model": default_model,
    }
    code, body = http("POST", "/api/tasks", payload)
    print(f"  {code} id={body.get('id')} status={body.get('status')}")
    if code != 200 or not body.get("id"):
        failures.append(f"task create failed: {body}")
        print("ABORT - cannot continue without task id")
        return failures
    task_id = body["id"]

    step("5. GET /api/tasks (list)")
    code, body = http("GET", "/api/tasks?page=1&page_size=5")
    print(f"  {code} total={body.get('total')} items={len(body.get('items', []))}")

    step("6. POST /api/tasks/{id}/run (execute)")
    code, body = http("POST", f"/api/tasks/{task_id}/run", {})
    print(f"  {code} {body}")
    if code != 200:
        failures.append(f"task run failed: {body}")

    step("7. Poll task status (max 120s)")
    final_status = None
    final_body = None
    deadline = time.time() + 120
    while time.time() < deadline:
        code, body = http("GET", f"/api/tasks/{task_id}")
        steps = body.get("steps", [])
        running = [s for s in steps if s.get("status") == "running"]
        completed = [s for s in steps if s.get("status") == "completed"]
        failed = [s for s in steps if s.get("status") == "failed"]
        print(f"  status={body.get('status')} "
              f"completed={len(completed)} running={len(running)} failed={len(failed)}")
        for s in steps:
            print(f"    {s['step']}: {s['status']} ({s.get('progress', 0):.0f}%) {s.get('message','')[:60]}")
        if body.get("status") in ("completed", "failed"):
            final_status = body["status"]
            final_body = body
            break
        time.sleep(5)
    else:
        failures.append("task did not finish in 120s")
        final_body = body

    if final_status == "failed":
        for s in final_body.get("steps", []):
            if s.get("status") == "failed":
                failures.append(f"step failed: {s['step']} - {s.get('error','')}")

    step("8. GET /api/tasks/{id}/result")
    if final_body and final_body.get("result_file"):
        code, body = http("GET", f"/api/tasks/{task_id}/result")
        n_params = len(body.get("parameters", []))
        print(f"  {code} parameters={n_params}")
        if code == 200 and n_params == 0:
            failures.append("result has 0 parameters - LLM extraction failed")
        if code == 200 and n_params > 0:
            print(f"  sample: {json.dumps(body['parameters'][0], ensure_ascii=False)}")

    step("9. GET /api/tasks/{id}/review-excel")
    if final_body and final_body.get("review_file"):
        # Download via raw http
        try:
            req = urlreq.Request(BASE + f"/api/tasks/{task_id}/review-excel")
            with urlreq.urlopen(req, timeout=30) as resp:
                data = resp.read()
            review_path = Path(final_body["review_file"])
            local_copy = DATA_DIR / "downloaded_review.xlsx"
            local_copy.write_bytes(data)
            print(f"  200 size={len(data)} -> {local_copy}")
        except Exception as e:
            failures.append(f"review excel download failed: {e}")

    step("10. GET /api/tasks/sync/auth-status")
    code, body = http("GET", "/api/tasks/sync/auth-status")
    print(f"  {code} authenticated={body.get('authenticated')}")
    # 不强制要求已登录，仅验证响应结构

    step("11. DELETE /api/tasks/{id}")
    code, body = http("DELETE", f"/api/tasks/{task_id}")
    print(f"  {code} {body}")
    if code != 200:
        failures.append(f"task delete failed: {body}")

    print("\n=== Summary ===")
    if failures:
        for f in failures:
            print(f"  FAIL: {f}")
        sys.exit(1)
    print("ALL STEPS PASSED")


if __name__ == "__main__":
    main()