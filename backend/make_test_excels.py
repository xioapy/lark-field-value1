"""Build test SKU + add-field Excel files using real network-share images.

The E1.xlsx 详情图路径 column points to detail JPGs in \\192.168.1.240\...
We use those as parameter images directly (long-image mode), since the
network folder has no '详情' subdirectory layout required by SKU mode.
"""
import openpyxl
from pathlib import Path

DATA_DIR = Path(r"d:\project\BOYANG\yunying\lark-field-value\data\test_sample")
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Remove old synthetic PNG to avoid confusion
old_png = DATA_DIR / "spec_e1.png"
if old_png.exists():
    old_png.unlink()

# Real detail image paths (UNC)
img1 = r"\\192.168.1.240\设计中心\博扬\电脑备份\许\许工作文件7\表头\E1倒换设备(无课件，仅识别详情)\E1倒换设备-100012681049.jpg"
img2 = r"\\192.168.1.240\设计中心\博扬\电脑备份\许\许工作文件7\表头\E1倒换设备(无课件，仅识别详情)\E1切换器-100165683995.jpg"

# --- SKU table (参数图路径模式) ---
wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Sheet1"
# Mirror the headers from the source E1.xlsx so column names match
ws.append(["分类", "sku", "详情图路径", "课件路径", "模板路径", "提示词"])
ws.append([
    "E1倒换设备",
    100012681049,
    img1,
    "无",
    "",
    "1+1 备份 8 路 E1 进 16 路 E1 出 倒换设备详情",
])
ws.append([
    "E1倒换设备",
    100165683995,
    img2,
    "无",
    "",
    "2 路 E1 切换器详情",
])
sku_path = DATA_DIR / "sku.xlsx"
wb.save(sku_path)
print(f"Wrote {sku_path}")

# --- Add field table ---
wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Sheet1"
ws.append(["分类", "一级", "二级", "参数名称", "参数值"])
ws.append(["E1倒换设备", "E1倒换设备", "包装及售后", "包装清单", "主机 × 1、电源线 × 1、说明书 × 1"])
ws.append(["E1倒换设备", "E1倒换设备", "包装及售后", "质保期限", "3 年"])
add_path = DATA_DIR / "add_field.xlsx"
wb.save(add_path)
print(f"Wrote {add_path}")

# Verify paths reachable
import os
for p in [img1, img2]:
    print(f"  {os.path.exists(p)}  size={os.path.getsize(p) if os.path.exists(p) else 0}  {p}")