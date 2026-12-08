# 参数提取

负责从参数图或详情图得到结构化参数：定位图片、预处理、OCR 或视觉模型提取，再归一化和合并。

`source_originals.py` 将可复用拼接图和已有 Markdown 保存在 `data/parameter-originals/`，按飞书 Base、表、记录及 SKU 关联。参数图生成、字段审核和参数填写的新任务共用此来源；切换任务运行目录、更新字段排序或参数值不会使原图失效。源目录改变、记录身份不符或文件校验失败时停止复用。批量审核中人工补齐的原图会同步保存，任务内仍保留各自的副本。

主要代码：`image_processor.py`、`image_markdown_extractor.py` 处理图片；`ocr_extractor.py`、`parameter_extractor.py` 提取内容；`markdown_merge_service.py`、`deterministic_merge_service.py`、`merger.py` 合并内容；`parameter_normalizer.py` 统一文本。运行提示词放在 `prompts/`，参数图定位规则与文本规范放在 `rules/`。

AI 逐图提取会按 SKU 分类组合通用提示词、`prompts/category/大类.md` 和可选的 `prompts/category/大类/小类.md`，后两层仅在文件存在时加载；分类无法确定则只用通用提示词。`category_prompts.py` 负责选词与提示词指纹，已带指纹的提取检查点在规则变化后重提；历史无指纹结果继续复用。纯 OCR 不使用这些提示词，OCR 失败后的 AI 回退使用同一张图的品类规则。

重点测试：`backend/tests/test_parameter_extraction_errors.py`、`test_ocr_markdown_extraction.py`、`test_dual_stage_merge.py`。改图片路径或输出结构时，同时检查任务执行器的调用。

字段标题和参数路径的兼容归一化保留圈号数字（如 `①`、`⑩`），使它们与普通数字 `1`、`10` 保持不同字段；参数值仍按原有 NFKC 规则归一化。

明确选定填写任务链的原图和Markdown使用`fill_source_task_id`隔离来源；未绑定任务的原记录缓存保留原有行为。填写重跑成功后，该链发布最新内容；原图及Markdown哈希校验后供参数图读取。重新选图必须绕过旧图片缓存，不能将“缓存命中”当作重跑选图结果。

普通填写复用该链最新Markdown时，核对其配套原图与当前拼接图内容一致；失效或不成对时只拦截对应SKU，不回退旧Markdown，其他SKU继续处理。
