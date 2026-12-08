"""图片定位器：从父目录查找技术参数图"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Optional, Protocol
from PIL import Image

from .pipeline_models import OcrDocument
from .image_stitcher import ImageStitcher
from .parameter_image_rules import (
    ParameterImageRules,
    ParameterImageRuleLoader,
    load_parameter_image_rules,
)
from .windows_filename_sort import sort_windows_filenames


logger = logging.getLogger(__name__)


_PARAMETER_ITEM_RE = re.compile(
    r"[一-龥A-Za-z0-9\(\)（）]+[：:]\s*[^：:\s][^\s]*(?:\s+[^一-龥：:][^\s]*)?"
)


def _extract_parameter_items(ocr_text: str) -> list[str]:
    """提取有效的“参数名：参数值”文本，供页面判定和评分共用。"""
    valid_params: list[str] = []
    for match in _PARAMETER_ITEM_RE.findall(ocr_text or ""):
        separator = "：" if "：" in match else ":"
        name, value = (part.strip() for part in match.split(separator, 1))
        if 2 <= len(name) <= 20 and 1 <= len(value) <= 100:
            valid_params.append(match)
    return valid_params


PageDecision = Literal[
    "force_exclude", "exclude_continue", "force_include", "score"
]
ImageScanCallback = Callable[[dict[str, object]], None]


@dataclass
class ImageCandidate:
    """候选技术参数图"""

    path: Path
    confidence: float  # 0-1，基于综合评分的置信度
    ocr_keywords: list[str]  # 检测到的关键词
    reason: str  # 选中原因
    score_detail: dict[str, int] | None = None  # 详细评分（可选）
    decision: Literal["force_include", "score", "continuity"] = "score"
    matched_titles: tuple[str, ...] = ()


@dataclass(frozen=True)
class PageTypeDecision:
    """OCR 页面类型判定结果。"""

    decision: PageDecision
    matched_titles: tuple[str, ...] = ()
    matched_evidence: tuple[str, ...] = ()
    reason: str = "未命中明确页面类型，使用综合评分"


class OcrEngine(Protocol):
    """OCR引擎协议（用于图片扫描）"""

    def analyze(self, image_path: str) -> OcrDocument: ...


class DetailImageLocator:
    """详情图定位器：从父目录查找技术参数图"""

    # 详情目录匹配规则（优先级从高到低）
    DETAIL_DIR_RULES = [
        ("exact", "详情页"),  # 精确匹配
        ("exact", "详情"),  # 精确匹配
        ("contains", "APP"),  # 包含，忽略大小写
        ("contains", "PC"),  # 包含，忽略大小写
    ]

    # 连续性只能补入本身已有一定参数证据的页面。
    CONTINUITY_MIN_CONFIDENCE = 0.45

    _TITLE_DECORATION_RE = re.compile(
        r"^[#*\u2022\u00b7▪■◆◇▶▷_=—|\[\]【】()（）<>《》]+|"
        r"[#*\u2022\u00b7▪■◆◇▶▷_=—|\[\]【】()（）<>《》]+$"
    )

    def __init__(
        self,
        ocr_engine: Optional[OcrEngine] = None,
        *,
        rule_loader: ParameterImageRuleLoader | None = None,
    ) -> None:
        """
        初始化图片定位器

        Args:
            ocr_engine: OCR引擎，用于扫描图片内容。如果为None，则只根据文件名判断
        """
        self.ocr_engine = ocr_engine
        self.scorer = TechSpecScorer()
        self.rule_loader = rule_loader

    def find_detail_directory(self, parent_path: Path) -> Optional[Path]:
        """
        根据规则查找详情目录

        规则优先级：详情（精确）> APP（包含）> PC（包含）

        Args:
            parent_path: 父目录路径

        Returns:
            详情目录路径，未找到返回None
        """
        if not parent_path.exists() or not parent_path.is_dir():
            return None

        # 遍历所有子目录
        subdirs = [d for d in parent_path.iterdir() if d.is_dir()]

        # 按规则优先级查找
        for rule_type, pattern in self.DETAIL_DIR_RULES:
            for subdir in subdirs:
                if rule_type == "exact" and subdir.name == pattern:
                    return subdir
                elif rule_type == "contains" and pattern.casefold() in subdir.name.casefold():
                    return subdir

        return None

    def find_tech_spec_images(
        self,
        detail_dir: Path,
        max_candidates: int = 6,
        confidence_threshold: float = 0.65,
        ocr_concurrency: int = 3,
        progress_callback: ImageScanCallback | None = None,
    ) -> list[ImageCandidate]:
        """
        在详情目录中查找技术参数图，并选择一个连续参数图片区间。

        Args:
            detail_dir: 详情目录路径
            max_candidates: 最多返回的候选图片数量
            confidence_threshold: 最低置信度阈值

        Returns:
            按自然文件名顺序排列的连续候选图片列表
        """
        if not detail_dir.exists() or not detail_dir.is_dir():
            return []

        # 查找所有图片文件（使用集合去重）
        image_files_set = set()
        for ext in [".jpg", ".jpeg", ".png", ".webp"]:
            image_files_set.update(detail_dir.glob(f"*{ext}"))
            image_files_set.update(detail_dir.glob(f"*{ext.upper()}"))

        return self.find_tech_spec_images_in_paths(
            list(image_files_set), max_candidates=max_candidates,
            confidence_threshold=confidence_threshold,
            ocr_concurrency=ocr_concurrency, progress_callback=progress_callback,
        )

    def find_tech_spec_images_in_paths(
        self,
        paths: list[Path],
        max_candidates: int = 6,
        confidence_threshold: float = 0.65,
        ocr_concurrency: int = 3,
        progress_callback: ImageScanCallback | None = None,
    ) -> list[ImageCandidate]:
        """从已限定在当前 SKU 路径下的图片中定位连续参数图区间。"""
        image_files = sort_windows_filenames(set(paths), key=lambda path: path.name)

        if not image_files:
            return []

        rules = self.rule_loader.load() if self.rule_loader else load_parameter_image_rules()
        self.scorer.rules = rules
        scanned: dict[Path, ImageCandidate] = {}
        hard_excluded: set[Path] = set()
        transparent_excluded: set[Path] = set()
        total_images = len(image_files)

        scan_targets: list[tuple[int, Path]] = []
        for image_index, image_path in enumerate(image_files, start=1):
            if self._should_exclude_by_filename(image_path.name, rules):
                hard_excluded.add(image_path)
                continue
            scan_targets.append((image_index, image_path))

        if self.ocr_engine:
            batch_size = max(1, int(ocr_concurrency))
            for batch_start in range(0, len(scan_targets), batch_size):
                self._scan_ocr_batch(
                    scan_targets[batch_start:batch_start + batch_size],
                    scanned,
                    hard_excluded,
                    transparent_excluded,
                    rules=rules,
                    total_images=total_images,
                    progress_callback=progress_callback,
                )
        else:
            for _, image_path in scan_targets:
                candidate = self._analyze_image_by_filename(image_path, rules)
                scanned[image_path] = candidate or ImageCandidate(
                    path=image_path,
                    confidence=0,
                    ocr_keywords=[],
                    reason="未命中文件名参数关键词",
                )

        selected = self._select_continuous_range(
            image_files,
            scanned,
            hard_excluded,
            transparent_excluded,
            max_candidates=max_candidates,
            confidence_threshold=confidence_threshold,
        )
        selected_indexes = {image_files.index(candidate.path) for candidate in selected}
        skipped_images = [
            path.name
            for index, path in enumerate(image_files)
            if path in transparent_excluded
            and selected_indexes
            and min(selected_indexes) < index < max(selected_indexes)
        ]
        self._notify_scan(
            progress_callback,
            {
                "kind": "selection",
                "scope": "parameter_locator",
                "phase": "completed",
                "selected_count": len(selected),
                "selected_images": [candidate.path.name for candidate in selected],
                "skipped_images": skipped_images,
                "message": (
                    f"已选择参数图：{', '.join(candidate.path.name for candidate in selected)}"
                    + (f"；已跳过：{', '.join(skipped_images)}" if skipped_images else "")
                    if selected else "未找到达到阈值的连续参数图区间"
                ),
            },
        )
        return selected

    def _scan_ocr_batch(
        self,
        batch: list[tuple[int, Path]],
        scanned: dict[Path, ImageCandidate],
        hard_excluded: set[Path],
        transparent_excluded: set[Path],
        *,
        rules: ParameterImageRules,
        total_images: int,
        progress_callback: ImageScanCallback | None,
    ) -> None:
        """批量执行 OCR；批量接口异常时只对当前批次逐图降级。"""
        if not self.ocr_engine or not batch:
            return

        started_by_path = {path: time.monotonic() for _, path in batch}
        for image_index, image_path in batch:
            self._notify_scan(progress_callback, {
                "kind": "ocr",
                "scope": "parameter_locator",
                "phase": "started",
                "image_name": image_path.name,
                "image_path": str(image_path),
                "current": image_index,
                "total": total_images,
                "batch_size": len(batch),
                "message": "开始 OCR 判断参数图",
            })

        outcomes: list[OcrDocument | Exception]
        analyze_many = getattr(self.ocr_engine, "analyze_many", None)
        if len(batch) > 1 and callable(analyze_many):
            try:
                outcomes = list(analyze_many([str(path) for _, path in batch]))
                if len(outcomes) != len(batch):
                    raise RuntimeError(
                        f"批量 OCR 结果数量异常：输入 {len(batch)}，输出 {len(outcomes)}"
                    )
            except Exception as batch_error:
                logger.warning(
                    "批量 OCR 失败，降级为逐图识别（batch_size=%s）：%s",
                    len(batch),
                    batch_error,
                )
                outcomes = self._analyze_individually(batch)
        else:
            outcomes = self._analyze_individually(batch)

        for (image_index, image_path), outcome in zip(batch, outcomes, strict=True):
            started = started_by_path[image_path]
            if isinstance(outcome, Exception):
                self._notify_scan(progress_callback, {
                    "kind": "ocr",
                    "scope": "parameter_locator",
                    "phase": "failed",
                    "image_name": image_path.name,
                    "image_path": str(image_path),
                    "current": image_index,
                    "total": total_images,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "message": str(outcome),
                })
                continue

            page_type = self.classify_page_type(outcome, rules=rules)
            if page_type.decision in {"force_exclude", "exclude_continue"}:
                hard_excluded.add(image_path)
                if page_type.decision == "exclude_continue":
                    transparent_excluded.add(image_path)
                logger.info("%s %s", image_path, page_type.reason)
                decision = page_type.decision
                score = 0
                reason = page_type.reason
            else:
                candidate = self._candidate_from_ocr_document(
                    image_path,
                    outcome,
                    page_type,
                )
                scanned[image_path] = candidate
                decision = candidate.decision
                score = int((candidate.score_detail or {}).get("total_score", 0))
                reason = candidate.reason
            self._notify_scan(progress_callback, {
                "kind": "ocr",
                "scope": "parameter_locator",
                "phase": "completed",
                "image_name": image_path.name,
                "image_path": str(image_path),
                "current": image_index,
                "total": total_images,
                "decision": decision,
                "score": score,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "message": reason,
            })

    def _analyze_individually(
        self,
        batch: list[tuple[int, Path]],
    ) -> list[OcrDocument | Exception]:
        if not self.ocr_engine:
            return []
        outcomes: list[OcrDocument | Exception] = []
        for _, image_path in batch:
            try:
                outcomes.append(self.ocr_engine.analyze(str(image_path)))
            except Exception as error:
                outcomes.append(error)
        return outcomes

    @staticmethod
    def _notify_scan(
        callback: ImageScanCallback | None,
        event: dict[str, object],
    ) -> None:
        if callback is not None:
            callback(event)

    def _select_continuous_range(
        self,
        ordered_files: list[Path],
        scanned: dict[Path, ImageCandidate],
        hard_excluded: set[Path],
        transparent_excluded: set[Path],
        *,
        max_candidates: int,
        confidence_threshold: float,
    ) -> list[ImageCandidate]:
        """以强参数页为锚点，允许跨越明确标记的透明排除页。"""
        anchor_indexes = [
            index
            for index, path in enumerate(ordered_files)
            if path in scanned
            and (
                scanned[path].decision == "force_include"
                or scanned[path].confidence >= confidence_threshold
            )
        ]
        if not anchor_indexes:
            return []

        clusters: list[list[int]] = []
        for index in anchor_indexes:
            if not clusters:
                clusters.append([index])
                continue
            previous = clusters[-1][-1]
            gap = ordered_files[previous + 1:index]
            if (
                all(
                    path in transparent_excluded
                    or (
                        path in scanned
                        and path not in hard_excluded
                        and scanned[path].confidence >= self.CONTINUITY_MIN_CONFIDENCE
                    )
                    for path in gap
                )
            ):
                clusters[-1].append(index)
            else:
                clusters.append([index])

        intervals: list[tuple[int, int]] = []
        for cluster in clusters:
            start, end = cluster[0], cluster[-1]
            while start > 0:
                neighbor = ordered_files[start - 1]
                candidate = scanned.get(neighbor)
                if candidate is None or neighbor in hard_excluded:
                    break
                if candidate.confidence < self.CONTINUITY_MIN_CONFIDENCE:
                    break
                start -= 1
            while end < len(ordered_files) - 1:
                neighbor = ordered_files[end + 1]
                candidate = scanned.get(neighbor)
                if candidate is None or neighbor in hard_excluded:
                    break
                if candidate.confidence < self.CONTINUITY_MIN_CONFIDENCE:
                    break
                end += 1
            intervals.append((start, end))

        limit = max_candidates if max_candidates > 0 else len(ordered_files)

        def interval_indexes(start: int, end: int) -> list[int]:
            return [
                index
                for index in range(start, end + 1)
                if ordered_files[index] in scanned
                and ordered_files[index] not in hard_excluded
            ]

        def window_key(indexes: list[int]) -> tuple[int, int, float, float, int]:
            values = [scanned[ordered_files[index]] for index in indexes]
            force_count = sum(item.decision == "force_include" for item in values)
            strong_count = sum(
                item.decision == "force_include" or item.confidence >= confidence_threshold
                for item in values
            )
            score_sum = sum(item.confidence for item in values)
            density = strong_count / max(len(values), 1)
            return force_count, strong_count, score_sum, density, indexes[0]

        windows: list[list[int]] = []
        for start, end in intervals:
            indexes = interval_indexes(start, end)
            if len(indexes) <= limit:
                windows.append(indexes)
                continue
            windows.extend(
                indexes[window_start:window_start + limit]
                for window_start in range(len(indexes) - limit + 1)
                if any(
                    index in anchor_indexes for index in indexes[window_start:window_start + limit]
                )
            )
        selected_indexes = max(windows, key=window_key)
        target_titles = set().union(*(
            set(candidate.matched_titles) for path, candidate in scanned.items()
            if path not in hard_excluded
        ))
        selection_note = ""
        if target_titles:
            sizes = {}
            max_width = ImageStitcher().max_width
            for path in scanned:
                if path in hard_excluded:
                    continue
                with Image.open(path) as image:
                    width, height = image.size
                if width > max_width:
                    height = int(height * (max_width / width))
                    width = max_width
                sizes[path] = (width, height)

            def coverage_key(indexes: list[int]):
                covered = set().union(*(set(scanned[ordered_files[index]].matched_titles) for index in indexes))
                dimensions = [sizes[ordered_files[index]] for index in indexes]
                area = max(width for width, _ in dimensions) * sum(height for _, height in dimensions)
                return len(covered), -area, -len(indexes), window_key(indexes)

            # ponytail: 目录通常只有几十张图，枚举片段；上千张时改为滑动窗口。
            title_windows = []
            for start, end in intervals:
                indexes = interval_indexes(start, end)
                for left in range(len(indexes)):
                    for right in range(left + 1, min(len(indexes), left + limit) + 1):
                        fragment = indexes[left:right]
                        if any(index in anchor_indexes for index in fragment):
                            title_windows.append(fragment)
            selected_indexes = max(title_windows, key=coverage_key)
            covered = set().union(*(set(scanned[ordered_files[index]].matched_titles) for index in selected_indexes))
            missing = sorted(target_titles - covered)
            selection_note = f"标题覆盖 {len(covered)}/{len(target_titles)}，拼接面积 {-coverage_key(selected_indexes)[1]} 像素，选择最小连续片段"
            if missing:
                selection_note += f"；未覆盖：{'、'.join(missing)}；连续性或候选数量上限 {max_candidates} 限制"
            logger.info(selection_note)
        selected: list[ImageCandidate] = []
        for index in selected_indexes:
            candidate = scanned[ordered_files[index]]
            is_anchor = (
                candidate.decision == "force_include"
                or candidate.confidence >= confidence_threshold
            )
            if candidate.decision == "score" and is_anchor:
                total_score = (candidate.score_detail or {}).get(
                    "total_score",
                    round(candidate.confidence * 100),
                )
                candidate.reason = (
                    f"综合评分锚点：总分 {total_score}，"
                    f"达到阈值 {confidence_threshold * 100:.0f}"
                )
            elif not is_anchor:
                candidate = ImageCandidate(
                    path=candidate.path,
                    confidence=candidate.confidence,
                    ocr_keywords=candidate.ocr_keywords,
                    reason="连续区间补入：位于参数图锚点的连续范围内",
                    score_detail=candidate.score_detail,
                    decision="continuity",
                    matched_titles=candidate.matched_titles,
                )
            if selection_note:
                candidate.reason += f"；{selection_note}"
            selected.append(candidate)
        return selected

    def _should_exclude_by_filename(
        self,
        filename: str,
        rules: ParameterImageRules | None = None,
    ) -> bool:
        """根据文件名判断是否应该排除"""
        filename_lower = filename.lower()
        active_rules = rules or load_parameter_image_rules()
        for keyword in active_rules.filename_exclude_keywords:
            if keyword in filename_lower:
                return True
        return False

    def _analyze_image_with_ocr(self, image_path: Path) -> Optional[ImageCandidate]:
        """使用OCR分析图片内容"""
        if not self.ocr_engine:
            return None

        document = self.ocr_engine.analyze(str(image_path))
        page_type = self.classify_page_type(document)
        if page_type.decision in {"force_exclude", "exclude_continue"}:
            logger.info("%s %s", image_path, page_type.reason)
            return None

        return self._candidate_from_ocr_document(image_path, document, page_type)

    def _candidate_from_ocr_document(
        self,
        image_path: Path,
        document: OcrDocument,
        page_type: PageTypeDecision,
    ) -> ImageCandidate:
        """根据已完成的 OCR 文档构建候选，避免连续选择阶段重复 OCR。"""

        # 提取所有文本
        all_text = " ".join(line.text for line in document.lines)

        # 使用综合评分系统
        score_result = self.scorer.score_image(image_path, all_text)

        confidence = score_result.total_score / 100.0

        if page_type.decision == "force_include":
            reason = page_type.reason
            decision: Literal["force_include", "score"] = "force_include"
        else:
            reason = score_result.summary
            decision = "score"

        return ImageCandidate(
            path=image_path,
            confidence=confidence,
            ocr_keywords=score_result.matched_keywords,
            reason=reason,
            matched_titles=page_type.matched_titles if page_type.decision == "force_include" else (),
            score_detail={
                "param_score": score_result.param_score,
                "keyword_score": score_result.keyword_score,
                "color_score": score_result.color_score,
                "total_score": int(score_result.total_score),
            },
            decision=decision,
        )

    @classmethod
    def classify_page_type(
        cls,
        document: OcrDocument,
        *,
        rules: ParameterImageRules | None = None,
    ) -> PageTypeDecision:
        """参数标题默认纳入；仅在负面页面信号共存且参数不足时排除。"""
        active_rules = rules or load_parameter_image_rules()
        lines = [cls._normalize_ocr_line(line.text) for line in document.lines]
        lines = [line for line in lines if line]

        excluded_titles = cls._matched_title_lines(lines, active_rules.page_title_exclude)
        transparent_titles = cls._matched_title_lines(
            lines, active_rules.page_title_exclude_continue
        )
        included_titles = cls._matched_title_lines(lines, active_rules.page_title_include)
        normalized_text = "".join(lines)
        evidence = tuple(
            item
            for item in active_rules.page_evidence_exclude
            if cls._normalize_ocr_line(item) in normalized_text
        )
        parameter_count = len(_extract_parameter_items(" ".join(lines)))
        has_negative_page_signal = bool(excluded_titles) or len(evidence) >= 2

        if transparent_titles:
            title = transparent_titles[0]
            return PageTypeDecision(
                decision="exclude_continue",
                matched_titles=transparent_titles,
                matched_evidence=evidence,
                reason=f'跳过但不中断：命中页面标题“{title}”',
            )

        if included_titles and not (has_negative_page_signal and parameter_count < 2):
            title = included_titles[0]
            return PageTypeDecision(
                decision="force_include",
                matched_titles=included_titles,
                matched_evidence=evidence,
                reason=f'强制纳入：命中参数页标题“{title}”',
            )

        if excluded_titles:
            title = excluded_titles[0]
            return PageTypeDecision(
                decision="force_exclude",
                matched_titles=excluded_titles,
                matched_evidence=evidence,
                reason=f'硬排除：命中页面标题“{title}”',
            )
        if len(evidence) >= 2:
            return PageTypeDecision(
                decision="force_exclude",
                matched_evidence=evidence,
                reason=f"硬排除：命中稳定证据 {'、'.join(evidence)}",
            )

        return PageTypeDecision(decision="score", matched_evidence=evidence)

    @classmethod
    def _normalize_ocr_line(cls, text: str) -> str:
        """清洗 OCR 标题行，保留冒号以限定标题前缀匹配。"""
        normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
        normalized = re.sub(r"\s+", "", normalized)
        previous = None
        while normalized and normalized != previous:
            previous = normalized
            normalized = cls._TITLE_DECORATION_RE.sub("", normalized)
        return normalized

    @classmethod
    def _matched_title_lines(
        cls,
        lines: list[str],
        titles: list[str],
    ) -> tuple[str, ...]:
        matched: list[str] = []
        for title in titles:
            normalized_title = cls._normalize_ocr_line(title)
            if any(
                line == normalized_title or line.startswith(f"{normalized_title}:")
                for line in lines
            ):
                matched.append(title)
        return tuple(matched)

    def _analyze_image_by_filename(
        self,
        image_path: Path,
        rules: ParameterImageRules | None = None,
    ) -> Optional[ImageCandidate]:
        """仅根据文件名分析（无OCR引擎时使用）"""
        filename = image_path.stem.lower()
        active_rules = rules or load_parameter_image_rules()

        matched_keywords = []
        for keyword in active_rules.filename_scoring_keywords:
            if keyword in filename:
                matched_keywords.append(keyword)

        if not matched_keywords:
            return None

        confidence = min(0.5 + len(matched_keywords) * 0.2, 0.9)

        return ImageCandidate(
            path=image_path,
            confidence=confidence,
            ocr_keywords=matched_keywords,
            reason=f"文件名包含: {', '.join(matched_keywords)}",
        )

    def locate_from_parent_path(
        self,
        parent_path: str | Path,
        max_candidates: int = 6,
        confidence_threshold: float = 0.6,
        ocr_concurrency: int = 3,
        progress_callback: ImageScanCallback | None = None,
    ) -> tuple[Optional[Path], list[ImageCandidate]]:
        """
        从父目录定位技术参数图（完整流程）

        Args:
            parent_path: 父目录路径
            max_candidates: 最多返回的候选图片数量
            confidence_threshold: 最低置信度阈值

        Returns:
            (详情目录路径, 候选图片列表)
        """
        parent = Path(parent_path) if isinstance(parent_path, str) else parent_path

        # 1. 查找详情目录
        detail_dir = self.find_detail_directory(parent)
        if not detail_dir:
            return None, []

        # 2. 在详情目录中查找技术参数图
        candidates = self.find_tech_spec_images(
            detail_dir,
            max_candidates=max_candidates,
            confidence_threshold=confidence_threshold,
            ocr_concurrency=ocr_concurrency,
            progress_callback=progress_callback,
        )

        return detail_dir, candidates


# ============ TechSpecScorer ============


@dataclass
class ScoreResult:
    """评分结果"""

    total_score: float  # 总分（0-110）
    param_score: int  # 参数项得分（0-30）
    keyword_score: int  # 关键词得分（0-40）
    color_score: int  # 色彩特征得分（0-40）
    matched_keywords: list[str]  # 匹配的关键词
    param_items: list[str]  # 检测到的参数项
    summary: str  # 评分摘要


class TechSpecScorer:
    """技术参数图综合评分器"""

    def __init__(self, rules: ParameterImageRules | None = None) -> None:
        self.rules = rules

    def score_image(self, image_path: str | Path, ocr_text: Optional[str] = None) -> ScoreResult:
        """综合评分"""
        image_path = Path(image_path)

        # 1. 参数项模式 (30分)
        param_score, param_items = self._detect_parameter_items(ocr_text or "")

        # 2. 关键词检测 (40分)
        keyword_score, matched_keywords = self._detect_keywords(ocr_text or "")

        # 3. 色彩特征 (40分)
        color_score = self._detect_color_features(str(image_path))

        # 总分
        total_score = param_score + keyword_score + color_score

        # 生成摘要
        summary = self._generate_summary(total_score, param_score, keyword_score, color_score)

        return ScoreResult(
            total_score=total_score,
            param_score=param_score,
            keyword_score=keyword_score,
            color_score=color_score,
            matched_keywords=matched_keywords,
            param_items=param_items[:5],
            summary=summary,
        )

    def _detect_parameter_items(self, ocr_text: str) -> tuple[int, list[str]]:
        """检测参数项："参数名：参数值"格式"""
        if not ocr_text:
            return 0, []

        valid_params = _extract_parameter_items(ocr_text)

        count = len(valid_params)

        # 评分
        if count >= 8:
            score = 30
        elif count >= 5:
            score = 20
        elif count >= 2:
            score = 10
        else:
            score = 0

        return score, valid_params

    def _detect_keywords(self, ocr_text: str) -> tuple[int, list[str]]:
        """检测技术关键词"""
        if not ocr_text:
            return 0, []

        # 清洗OCR文本
        cleaned_text = ocr_text.replace(" ", "").replace("\n", "").replace("\t", "").replace("\r", "")

        rules = self.rules or load_parameter_image_rules()
        matched = [kw for kw in rules.scoring_keywords if kw in cleaned_text]
        count = len(matched)

        # 每个10分，最多40分
        score = min(count * 10, 40)

        return score, matched

    def _detect_color_features(self, image_path: str) -> int:
        """检测色彩特征（OpenCV）"""
        try:
            import cv2
            import numpy as np

            # 读取图片
            with open(image_path, "rb") as f:
                img_bytes = f.read()
            img_array = np.frombuffer(img_bytes, dtype=np.uint8)
            img = cv2.imdecode(img_array, cv2.IMREAD_COLOR)
            if img is None:
                return 0

            # 转换到 HSV 色彩空间
            hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)

            # 计算平均饱和度
            avg_saturation = float(np.mean(hsv[:, :, 1]))

            # 计算背景亮度
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            bg_brightness = float(np.median(gray))

            # 评分规则
            if bg_brightness > 240 and avg_saturation < 20:
                return 5
            elif bg_brightness > 240 and avg_saturation < 40:
                return 3
            elif avg_saturation < 60:
                return 1
            else:
                return 0

        except (ImportError, Exception):
            return 0

    def _generate_summary(
        self,
        total_score: float,
        param_score: int,
        keyword_score: int,
        color_score: int,
    ) -> str:
        """生成评分摘要"""
        components = []

        if param_score >= 20:
            components.append("参数项密集")
        elif param_score >= 10:
            components.append("有参数项")

        if keyword_score >= 30:
            components.append("关键词丰富")
        elif keyword_score >= 20:
            components.append("关键词较多")
        elif keyword_score >= 10:
            components.append("有关键词")

        if color_score >= 40:
            components.append("典型色彩")
        elif color_score >= 24:
            components.append("简洁色彩")
        elif color_score >= 10:
            components.append("中等色彩")

        if not components:
            return f"总分{total_score:.0f}"

        return f"总分{total_score:.0f}({'+'.join(components)})"
