"""Inject-JSON E2E driver.

Read a JSON config and drive the full E2E flow:
  1. Health check
  2. Confirm single backend on port 8000
  3. Update config (sku_image_mode)
  4. Create task
  5. Run task
  6. Poll until completed/failed (timeout from inject)
  7. Fetch result + review-excel
  8. Delete task

Usage:
  uv run python backend\\run_e2e_inject.py --config data\\test_reports\\e2e_inject.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib import request as urlreq
from urllib import error as urlerr


def http(method: str, url: str, body: dict | None = None, timeout: float = 30.0):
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
        raw = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return e.code, payload


def step(title: str):
    print(f"\n=== {title} ===")


def check_single_backend(port: int) -> tuple[bool, str]:
    """Confirm only ONE uvicorn instance is bound to port.

    Uses PowerShell because psutil is not installed.
    Returns (passed, detail).
    """
    import subprocess
    ps = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
         f"| Select-Object -ExpandProperty OwningProcess -Unique"],
        capture_output=True, text=True, timeout=10,
    )
    pids = [ln.strip() for ln in ps.stdout.splitlines() if ln.strip().isdigit()]
    detail = f"distinct PIDs on :{port} LISTEN = {pids}"
    return (len(pids) == 1, detail)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--report", default=None, help="override output report path")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    base = cfg["base_url"].rstrip("/")
    failures: list[str] = []

    report = {
        "config": str(cfg_path),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "steps": [],
        "failures": [],
    }

    def finish_step(name: str, ok: bool, detail: str = ""):
        report["steps"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            failures.append(f"{name}: {detail}")

    # ---- 0. health ----
    step("0. /health")
    code, body = http("GET", f"{base}/health")
    print(f"  {code} {body}")
    finish_step("health", code == 200 and body.get("status") == "healthy", repr(body))

    # ---- 0b. single backend ----
    if cfg.get("e2e", {}).get("expect_single_backend", True):
        step("0b. Single backend on :8000")
        ok, detail = check_single_backend(8000)
        print(f"  {detail}")
        finish_step("single_backend", ok, detail)
        if not ok:
            print("  !! 端口 8000 上有多个 PID，强制 kill 后重试")
            # 强力兜底：所有 LISTEN 的 PID 都 kill
            import subprocess
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue "
                 "| ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }; "
                 "Start-Sleep -Seconds 3"],
                timeout=10, check=False,
            )
            ok, detail = check_single_backend(8000)
            print(f"  after kill: {detail}")
            finish_step("single_backend_after_kill", ok, detail)

    # ---- 1. update config (sku_image_mode) ----
    step("1. PUT /api/config sku_image_mode=long-image")
    code, body = http("PUT", f"{base}/api/config",
                      {"sku_image_mode": cfg["task"]["sku_image_mode"]})
    print(f"  {code} {body}")
    finish_step("config_set", code == 200, repr(body))

    # ---- 2. create task ----
    step("2. POST /api/tasks")
    code, body = http("POST", f"{base}/api/tasks", cfg["task"])
    print(f"  {code} id={body.get('id')} status={body.get('status')}")
    if code != 200 or not body.get("id"):
        finish_step("task_create", False, repr(body))
        return _finalize(report, failures, args)
    task_id = body["id"]
    finish_step("task_create", True, f"id={task_id}")

    # ---- 3. run task ----
    step(f"3. POST /api/tasks/{task_id}/run")
    code, body = http("POST", f"{base}/api/tasks/{task_id}/run", {})
    print(f"  {code} {body}")
    if code != 200:
        finish_step("task_run", False, repr(body))
        return _finalize(report, failures, args)
    finish_step("task_run", True, repr(body)[:200])

    # ---- 4. poll ----
    max_wait = cfg.get("e2e", {}).get("max_wait_seconds", 180)
    interval = cfg.get("e2e", {}).get("poll_interval_seconds", 5)
    step(f"4. Poll task (max {max_wait}s, interval {interval}s)")
    deadline = time.time() + max_wait
    final_status = None
    final_body = None
    while time.time() < deadline:
        code, body = http("GET", f"{base}/api/tasks/{task_id}")
        if code != 200:
            print(f"  poll failed: {code} {body}")
            time.sleep(interval)
            continue
        steps = body.get("steps", []) or []
        running = [s for s in steps if s.get("status") == "running"]
        completed = [s for s in steps if s.get("status") == "completed"]
        failed = [s for s in steps if s.get("status") == "failed"]
        print(f"  status={body.get('status')} "
              f"completed={len(completed)} running={len(running)} failed={len(failed)}")
        for s in steps:
            print(f"    {s['step']}: {s['status']} ({s.get('progress', 0):.0f}%) "
                  f"{s.get('message','')[:80]}")
        if body.get("status") in ("completed", "failed"):
            final_status = body["status"]
            final_body = body
            break
        time.sleep(interval)
    if final_status is None:
        finish_step("task_poll", False, f"timeout {max_wait}s")
        return _finalize(report, failures, args)
    finish_step("task_poll", True, f"final_status={final_status}")

    if final_status == "failed":
        for s in final_body.get("steps", []) or []:
            if s.get("status") == "failed":
                failures.append(f"step failed: {s['step']} - {s.get('error','')}")
        finish_step("task_completed", False,
                    f"task failed: {[(s['step'], s.get('error','')) for s in final_body.get('steps', []) if s.get('status') == 'failed']}")
        return _finalize(report, failures, args)

    # ---- 5. fetch result ----
    step("5. GET /api/tasks/{id}/result")
    if final_body.get("result_file"):
        code, body = http("GET", f"{base}/api/tasks/{task_id}/result")
        n_params = len(body.get("parameters", []))
        print(f"  {code} parameters={n_params}")
        if n_params > 0:
            print(f"  sample: {json.dumps(body['parameters'][0], ensure_ascii=False)}")
        finish_step("result", n_params > 0, f"parameters={n_params}")
    else:
        finish_step("result", False, "no result_file")
        return _finalize(report, failures, args)

    # ---- 6. download review-excel ----
    step("6. GET /api/tasks/{id}/review-excel")
    if final_body.get("review_file"):
        try:
            req = urlreq.Request(f"{base}/api/tasks/{task_id}/review-excel")
            with urlreq.urlopen(req, timeout=30) as resp:
                data = resp.read()
            out = Path(cfg["task"]["sku_file"]).parent / "downloaded_review.xlsx"
            out.write_bytes(data)
            print(f"  200 size={len(data)} -> {out}")
            finish_step("review_excel", True, f"size={len(data)}")
        except Exception as e:
            finish_step("review_excel", False, str(e))
    else:
        finish_step("review_excel", False, "no review_file")

    # ---- 7. sync auth-status ----
    step("7. GET /api/tasks/sync/auth-status")
    code, body = http("GET", f"{base}/api/tasks/sync/auth-status")
    print(f"  {code} {body}")
    expected_auth = cfg.get("sync", {}).get("expected_auth_status", True)
    finish_step("sync_auth_status", code == 200,
                f"authenticated={body.get('authenticated')} (expected={expected_auth})")

    # ---- 8. delete task ----
    step(f"8. DELETE /api/tasks/{task_id}")
    code, body = http("DELETE", f"{base}/api/tasks/{task_id}")
    print(f"  {code} {body}")
    finish_step("task_delete", code == 200, repr(body))

    return _finalize(report, failures, args)


def _finalize(report: dict, failures: list[str], args) -> int:
    report["failures"] = failures
    report["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    out_path = Path(args.report) if args.report else (
        Path("data/test_reports/e2e_inject_report.json"))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\n[report] -> {out_path}")
    if failures:
        print("\n=== Summary ===")
        for f in failures:
            print(f"  FAIL: {f}")
        return 1
    print("\nALL STEPS PASSED ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
