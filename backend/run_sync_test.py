"""Sync end-to-end test.

流程：
  1. 读取与目标飞书数据表同名的审核表
  2. 筛选“人工保留”为 TRUE 的行并创建“一级.二级.参数名称”文本字段
  3. 仅为“是否新增”为 TRUE 的本轮新建字段用 ColorService 填色

用法：
  uv run python backend/run_sync_test.py
  uv run python backend/run_sync_test.py --review <审核表.xlsx>
  uv run python backend/run_sync_test.py --lark-url <bitable_url>
"""
import sys
import json
import time
import argparse
from pathlib import Path

ROOT = Path(r"d:\project\BOYANG\yunying\lark-field-value")
BACKEND = ROOT / "backend"
DATA_DIR = ROOT / "data"
TEST_SAMPLE_DIR = DATA_DIR / "test_sample"
EXPORTS_DIR = DATA_DIR / "exports"
EXPORTS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_LARK_URL = (
    "https://ycn7ux3gnsdc.feishu.cn/base/"
    "O4rlbHQaDaNR8SsFoWwcUAvJnvc?table=tbljGlI5WRQQwEMr&view=vewO3lrxpV"
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--review", default=None, help="自动化审核表 xlsx 路径")
    p.add_argument("--lark-url", default=DEFAULT_LARK_URL, help="飞书多维表格 URL")
    p.add_argument(
        "--color-token",
        default="basetoken-table-bg-purple-02",
        help="字段填色 token",
    )
    return p.parse_args()


def find_latest_review() -> Path | None:
    """递归查找最新一份审核表。"""
    candidates = sorted(
        (path for path in EXPORTS_DIR.rglob("*.xlsx") if not path.name.startswith(".")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def main() -> int:
    args = parse_args()
    sys.path.insert(0, str(BACKEND))

    # 1. 选审核表
    review_path = Path(args.review) if args.review else find_latest_review()
    if not review_path or not review_path.exists():
        print("✗ 找不到自动化审核表，请先跑 backend/run_e2e_test.py")
        return 1
    print(f"[1] 审核表: {review_path}")

    # 2. 飞书同步
    print(f"[2] 同步到飞书: {args.lark_url}")
    t0 = time.time()
    from features.lark_sync.syncer import Syncer, SyncError  # noqa: E402

    syncer = Syncer(
        lark_url=args.lark_url,
        color_token=args.color_token,
        progress_callback=lambda m: print(f"    {m}"),
    )

    auth = syncer.check_auth_status()
    if not auth.get("authenticated"):
        print(f"✗ 飞书未登录: {auth.get('error')}")
        return 2
    print(f"    ✓ 飞书认证 OK")

    try:
        result = syncer.sync_from_review_excel(str(review_path))
    except SyncError as e:
        print(f"✗ 同步失败: {e}")
        return 3

    elapsed = time.time() - t0
    print(f"\n=== 同步结果（生成字段+填色） ===")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    reused_tables = {
        cat: info.get("table_id")
        for cat, info in result.get("categories", {}).items()
    }
    print(f"\n审核表同名数据表 ({len(reused_tables)}): {list(reused_tables.keys()) or '无'}")
    print(f"\n耗时: {elapsed:.1f}s")
    print("本阶段只创建并填色字段，不创建记录或写入参数值。")

    # 保存报告
    report_path = DATA_DIR / "test_reports" / "last_sync_result.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps({
            "review": str(review_path),
            "sync": result,
            "reused_tables": reused_tables,
            "elapsed_sec": elapsed,
            "lark_url": args.lark_url,
            "color_token": args.color_token,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"报告: {report_path}")

    return 0 if result.get("success") else 4


if __name__ == "__main__":
    sys.exit(main())
