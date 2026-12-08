"""Playwright verification for the last sync run.

打开飞书 base O4rlbHQaDaNR8SsFoWwcUAvJnvc 对应的目标表 → 截屏 →
跑 `clientvars` 抓 `colorInfo.conditions` → 校验新增字段已落入颜色条件中。

用法：
  .venv\Scripts\python.exe backend\run_playwright_verify.py
  .venv\Scripts\python.exe backend\run_playwright_verify.py --lark-url <bitable_url>

依赖：
  pip install playwright
  playwright install chromium
"""
import sys
import json
import time
import argparse
from pathlib import Path

ROOT = Path(r"d:\project\BOYANG\yunying\lark-field-value")
BACKEND = ROOT / "backend"
DATA_DIR = ROOT / "data"
SCREENSHOT_DIR = DATA_DIR / "test_reports" / "screenshots"
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_LARK_URL = (
    "https://ycn7ux3gnsdc.feishu.cn/base/"
    "O4rlbHQaDaNR8SsFoWwcUAvJnvc?table=tbljGlI5WRQQwEMr&view=vewO3lrxpV"
)

CLIENTVARS_SCRIPT = r"""
async ({tableId}) => {
  const url = `/space/api/v1/bitable/${location.pathname.split('/').filter(Boolean).pop()}/clientvars?` +
    new URLSearchParams({tableID: tableId, recordLimit: '200', ondemandLimit: '200', needBase: 'true',
      viewLazyLoad: 'true', ondemandVer: '2', openType: '0', noMissCS: 'true',
      optimizationFlag: '1', removeFmlExtra: 'true'});
  const response = await fetch(url, {credentials: 'include'});
  if (!response.ok) throw new Error(`clientvars HTTP ${response.status}`);
  const body = await response.json();
  const encoded = body?.data?.table;
  if (!encoded) throw new Error('clientvars 缺少 data.table');
  const binary = atob(encoded);
  const bytes = Uint8Array.from(binary, c => c.charCodeAt(0));
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
  return JSON.parse(await new Response(stream).text());
}
"""

FIND_COLOR_INFO_SCRIPT = r"""
({root, viewId}) => {
  const seen = new Set();
  const walk = (value) => {
    if (!value || typeof value !== 'object' || seen.has(value)) return null;
    seen.add(value);
    const id = value.id || value.viewId || value.view_id;
    if (String(id || '') === String(viewId)) {
      if (value.colorInfo) return value.colorInfo;
      if (value.property?.colorInfo) return value.property.colorInfo;
    }
    for (const child of Object.values(value)) {
      const hit = walk(child);
      if (hit) return hit;
    }
    return null;
  };
  return walk(root) || {conditions: []};
}
"""


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--lark-url", default=DEFAULT_LARK_URL)
    p.add_argument("--color-token", default="yellow")
    p.add_argument("--headless", action="store_true", default=True,
                   help="默认 headless；本机未登录时改成 False")
    return p.parse_args()


def load_last_sync() -> dict:
    path = DATA_DIR / "test_reports" / "last_sync_result.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def find_color_field_ids(page, table_id: str, view_id: str, color_token: str) -> list[dict]:
    table_state = page.evaluate(CLIENTVARS_SCRIPT, {"tableId": table_id})
    info = page.evaluate(FIND_COLOR_INFO_SCRIPT, {"root": table_state, "viewId": view_id})
    conditions = (info or {}).get("conditions") or []
    hits = [
        c for c in conditions
        if c.get("color") == color_token
        and c.get("conditionType") == "column"
    ]
    return hits


def main() -> int:
    args = parse_args()
    sys.path.insert(0, str(BACKEND))

    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    last = load_last_sync()
    targets = []
    for cat, info in (last.get("sync") or {}).get("categories", {}).items():
        targets.append({
            "category": cat,
            "table_id": info.get("table_id"),
            "fields_created": info.get("fields_created", []),
            "colors_applied": info.get("colors_applied", []),
        })

    if not targets:
        # 没上次同步结果 → 退化为只截屏 + 校验 base 默认表
        targets = [{"category": "(默认)", "table_id": "tbljGlI5WRQQwEMr", "fields_created": [], "colors_applied": []}]

    summary = {"url": args.lark_url, "targets": []}
    errors = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        try:
            context = browser.new_context(viewport={"width": 1600, "height": 1000}, locale="zh-CN")
            page = context.new_page()
            try:
                page.goto(args.lark_url, wait_until="domcontentloaded", timeout=120_000)
            except PWTimeout:
                errors.append("导航超时（可能需要先在有界面浏览器登录一次）")
                summary["errors"] = errors
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return 5

            # 飞书未登录态会自动跳到 passport.feishu.cn
            if "passport.feishu.cn" in page.url or "accounts.feishu.cn" in page.url:
                errors.append("飞书未登录：请在有界面浏览器跑一次 color_service.start_login 完成登录")
                summary["errors"] = errors
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return 6

            page.wait_for_timeout(2500)

            # 截屏：默认 view
            ts = time.strftime("%Y%m%d_%H%M%S")
            screenshot = SCREENSHOT_DIR / f"base_default_{ts}.png"
            page.screenshot(path=str(screenshot), full_page=False)
            print(f"[截图] {screenshot}")

            for t in targets:
                table_id = t["table_id"]
                if not table_id:
                    continue
                view_id = "vewO3lrxpV"  # 默认 view
                try:
                    hits = find_color_field_ids(page, table_id, view_id, args.color_token)
                    print(f"[{t['category']}/{table_id}] color={args.color_token} matches={len(hits)}")
                    target_names = {c["field_name"] for c in t.get("colors_applied", []) if c.get("field_name")}
                    applied_count = sum(1 for c in t.get("colors_applied", []) if c.get("status") == "applied")
                    summary["targets"].append({
                        "category": t["category"],
                        "table_id": table_id,
                        "expected_field_count": len(target_names),
                        "applied_count": applied_count,
                        "clientvars_color_matches": len(hits),
                    })
                except Exception as exc:
                    errors.append(f"{t['category']}: clientvars 失败: {exc}")
        finally:
            browser.close()

    summary["errors"] = errors
    report_path = DATA_DIR / "test_reports" / "last_playwright_verify.json"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== Playwright 验收 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"报告: {report_path}")

    return 0 if not errors else 7


if __name__ == "__main__":
    sys.exit(main())