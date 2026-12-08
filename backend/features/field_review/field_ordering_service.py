"""基于全部 SKU 原始出现顺序生成可审计字段排序。"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from models.task import Parameter
from features.shared.parameter_matcher import parameter_key
from features.shared.parameter_path import parse_parameter_path


def merge_field_order(base_paths: list[str], reviewed_paths: list[str]) -> list[str]:
    """按层级合并部分审核结果，未出现字段保留，二级区块保持连续。"""
    base = list(dict.fromkeys([*base_paths, *reviewed_paths]))
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    reviewed_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for path in base:
        groups[parse_parameter_path(path)[:2]].append(path)
    for path in reviewed_paths:
        reviewed_groups[parse_parameter_path(path)[:2]].append(path)
    result = []
    for primary in dict.fromkeys(group[0] for group in groups):
        group_keys = [group for group in groups if group[0] == primary]
        replacements = iter(group for group in reviewed_groups if group[0] == primary)
        ordered_groups = [next(replacements) if group in reviewed_groups else group for group in group_keys]
        for group in ordered_groups:
            fields = groups[group]
            reviewed = reviewed_groups.get(group, [])
            replacements_fields = iter(reviewed)
            result.extend(next(replacements_fields) if path in reviewed else path for path in fields)
    return result


def mapped_order_parameters(raw_parameters, resolution, snapshot=None):
    """保留获选原路径在 SKU 中的位置，避免映射分组改变投票证据。"""
    if (snapshot or {}).get("meeting_parameters") is not None:
        return list(resolution.parameters)
    by_path = {parameter_key(item): item for item in resolution.parameters}
    ordered = []
    seen = set()
    corrections = (snapshot or {}).get("path_corrections") or {}
    discarded = {str(path).casefold() for path in (snapshot or {}).get("discarded_source_paths", [])}
    if (snapshot or {}).get("value_splits"):
        from features.field_review.value_split_service import split_parameters
        raw_parameters = split_parameters(raw_parameters, snapshot["value_splits"])
    for raw in raw_parameters:
        item = raw if isinstance(raw, Parameter) else Parameter.model_validate(raw)
        source = parameter_key(item).casefold()
        if source in discarded:
            continue
        source = corrections.get(source, source).casefold()
        target = resolution.targets_by_source.get(source)
        if target in by_path and target not in seen:
            ordered.append(by_path[target])
            seen.add(target)
    return ordered


def _pair_votes(sequences, weights):
    """每对字段只采用共同出现过的最高优先档，一份 SKU 一票。"""
    new, old = Counter(), Counter()
    best = {}
    for sequence, weight in zip(sequences, weights, strict=True):
        unique = list(dict.fromkeys(sequence))
        for index, left in enumerate(unique):
            for right in unique[index + 1:]:
                pair = frozenset((left, right))
                previous = best.get(pair, 0)
                if weight < previous:
                    continue
                if weight > previous:
                    for counter in (new, old):
                        counter.pop((left, right), None)
                        counter.pop((right, left), None)
                    best[pair] = weight
                votes = new if weight > 1 else old
                votes[left, right] += 1
    return new, old, best


def _median(values: list[int]) -> float:
    return float(statistics.median(values)) if values else 0.0


def _creates_cycle(graph: dict[str, set[str]], source: str, target: str) -> bool:
    stack = [target]
    seen: set[str] = set()
    while stack:
        node = stack.pop()
        if node == source:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, set()))
    return False


def _field_order(
    names: list[str],
    sku_sequences: list[list[str]],
    sku_weights: list[int] | None = None,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    weights = sku_weights or [1] * len(sku_sequences)
    if len(weights) != len(sku_sequences):
        raise ValueError("字段排序投票权重与 SKU 序列数量不一致")
    coverage = Counter()
    new_version_coverage = Counter()
    positions: dict[str, list[int]] = defaultdict(list)
    new_votes, old_votes, priorities = _pair_votes(sku_sequences, weights)
    evidence = defaultdict(list)
    first_seen = {name: index for index, name in enumerate(names)}
    for sequence, weight in zip(sku_sequences, weights, strict=True):
        unique = list(dict.fromkeys(sequence))
        for position, name in enumerate(unique, start=1):
            coverage[name] += 1
            if weight > 1:
                new_version_coverage[name] += 1
            positions[name].append(position)

    edges: list[tuple[int, int, int, str, str]] = []
    conflicts: dict[str, list[str]] = defaultdict(list)
    comparisons: dict[str, list[float]] = defaultdict(list)
    for left_index, left in enumerate(names):
        for right in names[left_index + 1:]:
            is_new = bool(new_votes[left, right] + new_votes[right, left])
            votes = new_votes if is_new else old_votes
            left_votes = votes.get((left, right), 0)
            right_votes = votes.get((right, left), 0)
            total = left_votes + right_votes
            if not total:
                continue
            evidence[left].append({"other": right, "source": "new" if is_new else "old", "before": left_votes, "after": right_votes})
            evidence[right].append({"other": left, "source": "new" if is_new else "old", "before": right_votes, "after": left_votes})
            margin = abs(left_votes - right_votes)
            comparisons[left].append(margin / total)
            comparisons[right].append(margin / total)
            if left_votes == right_votes:
                conflicts[left].append(f"与 {right} 前后票数相同（{left_votes}:{right_votes}）")
                conflicts[right].append(f"与 {left} 前后票数相同（{right_votes}:{left_votes}）")
                continue
            source, target = (left, right) if left_votes > right_votes else (right, left)
            winner, loser = max(left_votes, right_votes), min(left_votes, right_votes)
            priority = priorities[frozenset((left, right))]
            edges.append((priority, winner - loser, winner, source, target))
            if loser:
                conflicts[source].append(f"相对 {target} 存在反向证据 {loser}/{total}")
                conflicts[target].append(f"相对 {source} 存在反向证据 {loser}/{total}")

    graph: dict[str, set[str]] = {name: set() for name in names}
    indegree = {name: 0 for name in names}
    for _new, _margin, _winner, source, target in sorted(edges, key=lambda edge: (-edge[0], -edge[1], -edge[2], edge[3], edge[4])):
        if target in graph[source] or _creates_cycle(graph, source, target):
            conflicts[source].append(f"为消除循环，忽略 {source} → {target}")
            conflicts[target].append(f"为消除循环，忽略 {source} → {target}")
            continue
        graph[source].add(target)
        indegree[target] += 1

    def fallback(name: str) -> tuple[bool, float, int, str]:
        return (
            coverage[name] == 0,
            _median(positions[name]),
            first_seen[name],
            name.casefold(),
        )

    ready = sorted([name for name in names if indegree[name] == 0], key=fallback)
    ordered: list[str] = []
    while ready:
        node = ready.pop(0)
        ordered.append(node)
        for target in sorted(graph[node], key=fallback):
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
                ready.sort(key=fallback)
    if len(ordered) != len(names):
        ordered.extend(sorted(set(names) - set(ordered), key=fallback))

    stats = {
        name: {
            "coverage": coverage[name],
            "new_version_coverage": new_version_coverage[name],
            "pair_evidence": evidence[name],
            "median_position": _median(positions[name]),
            "confidence": (
                sum(comparisons[name]) / len(comparisons[name])
                if comparisons[name] else 0.0
            ),
            "conflict_evidence": conflicts[name][:8],
        }
        for name in names
    }
    return ordered, stats


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _select_anchor(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """按本层数量、下层数量、非空值数量和稳定来源顺序选择骨架。"""
    candidates = [source for source in sources if source.get("sequence")]
    best_priority = min((source.get("version_priority", 1 if source.get("is_new_version") else 5)
                         for source in candidates), default=5)
    candidates = [source for source in candidates
                  if source.get("version_priority", 1 if source.get("is_new_version") else 5) == best_priority]
    if not candidates:
        return {
            "source_index": None,
            "sku": "",
            "unique_count": 0,
            "downstream_count": 0,
            "non_empty_count": 0,
            "sequence": [],
            "source": "task",
        }
    selected = min(
        candidates,
        key=lambda source: (
            -len(source["sequence"]),
            -int(source.get("downstream_count") or 0),
            -int(source.get("non_empty_count") or 0),
            int(source["source_index"]),
            str(source.get("sku") or "").casefold(),
        ),
    )
    return {
        "source_index": int(selected["source_index"]),
        "sku": str(selected.get("sku") or ""),
        "unique_count": len(selected["sequence"]),
        "downstream_count": int(selected.get("downstream_count") or 0),
        "non_empty_count": int(selected.get("non_empty_count") or 0),
        "sequence": list(selected["sequence"]),
        "source": "task",
        "is_new_version": bool(selected.get("is_new_version")),
        "version_priority": best_priority,
    }


def is_new_version(parameters: list[Parameter | dict[str, Any]]) -> bool:
    return version_priority(parameters) < 5


def version_priority(parameters: list[Parameter | dict[str, Any]]) -> int:
    """只检查映射前结构，1 最高，其他结构为 5。"""
    items = [item if isinstance(item, Parameter) else Parameter.model_validate(item) for item in parameters]
    primaries = {item.一级 for item in items}
    basic = any(item.一级 == "技术参数" and item.二级 == "基本信息" for item in items)
    if primaries == {"技术参数", "接口说明"}:
        return 1 if basic else 2
    if primaries == {"技术参数"}:
        return 3 if basic else 4
    return 5


def _insertion_gap(
    name: str,
    anchor: list[str],
    sku_sequences: list[list[str]],
    sku_weights: list[int] | None = None,
) -> tuple[int, list[list[int]], int]:
    """选择额外项目最受全部 SKU 前后证据支持的骨架间隙。"""
    observed_gaps: list[int] = []
    raw_positions: list[int] = []
    weights = sku_weights or [1] * len(sku_sequences)
    tiers = sorted(set([2, 1, *weights]), reverse=True)
    scores = [[0] * len(tiers) for _ in range(len(anchor) + 1)]
    new_votes, old_votes, priorities = _pair_votes(sku_sequences, weights)
    for raw_sequence, weight in zip(sku_sequences, weights, strict=True):
        sequence = _unique(raw_sequence)
        if name not in sequence:
            continue
        position = sequence.index(name)
        raw_positions.append(position)
        present_anchor = [item for item in anchor if item in sequence]
        observed_gaps.append(sum(sequence.index(item) < position for item in present_anchor))
    comparison_count = 0
    for index, anchor_name in enumerate(anchor):
        is_new = bool(new_votes[anchor_name, name] + new_votes[name, anchor_name])
        votes = new_votes if is_new else old_votes
        before, after = votes[anchor_name, name], votes[name, anchor_name]
        comparison_count += before + after
        priority = priorities.get(frozenset((name, anchor_name)), 1)
        for gap in range(len(anchor) + 1):
            scores[gap][tiers.index(priority)] += before if index < gap else after

    if comparison_count:
        preferred_gap = _median(observed_gaps)
    elif raw_positions:
        preferred_gap = min(float(len(anchor)), _median(raw_positions))
    else:
        preferred_gap = float(len(anchor))
    best_gap = min(
        range(len(scores)),
        key=lambda gap: (*(-score for score in scores[gap]), abs(gap - preferred_gap), gap),
    )
    return best_gap, scores, comparison_count


def _anchored_order(
    names: list[str],
    sku_sequences: list[list[str]],
    anchor: dict[str, Any],
    sku_weights: list[int] | None = None,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """锁定骨架相对顺序，只用投票决定剩余项目的插入位置。"""
    anchor_sequence = [name for name in anchor.get("sequence") or [] if name in names]
    if anchor.get("source") == "task":
        anchor_sequence, _ = _field_order(anchor_sequence, sku_sequences, sku_weights)
        anchor["sequence"] = anchor_sequence
    _voted_order, stats = _field_order(names, sku_sequences, sku_weights)
    anchor_set = set(anchor_sequence)
    extras = [name for name in names if name not in anchor_set]
    extras_by_gap: dict[int, list[str]] = defaultdict(list)

    for name in anchor_sequence:
        stats[name].update({
            "order_origin": "anchor",
            "anchor_sku": str(anchor.get("sku") or ""),
            "insertion_gap": None,
            "gap_scores": [],
        })
    for name in extras:
        gap, scores, comparison_count = _insertion_gap(
            name, anchor_sequence, sku_sequences, sku_weights
        )
        extras_by_gap[gap].append(name)
        stats[name].update({
            "order_origin": "voted",
            "anchor_sku": str(anchor.get("sku") or ""),
            "insertion_gap": gap,
            "gap_scores": scores,
        })
        if comparison_count == 0:
            stats[name]["conflict_evidence"] = [
                *stats[name]["conflict_evidence"],
                "与骨架无共同前后证据，使用稳定兜底位置",
            ][:8]
        elif scores.count(max(scores)) > 1:
            stats[name]["conflict_evidence"] = [
                *stats[name]["conflict_evidence"],
                "多个骨架插入间隙得票相同，使用位置中位数兜底",
            ][:8]

    ordered: list[str] = []
    for gap in range(len(anchor_sequence) + 1):
        gap_names = extras_by_gap.get(gap, [])
        if gap_names:
            gap_order, _ = _field_order(gap_names, sku_sequences, sku_weights)
            ordered.extend(gap_order)
        if gap < len(anchor_sequence):
            ordered.append(anchor_sequence[gap])
    return ordered, stats


def build_order_review(
    task_id: str,
    contexts: list[dict[str, Any]],
    *,
    ordering_mode: str = "global",
    global_order_paths: list[str] | None = None,
    global_order_version: int = 0,
    candidate_paths: list[str] | None = None,
) -> dict[str, Any]:
    """contexts 中的 parameters 必须已经应用人工确认的完整路径映射。"""
    sources: list[dict[str, Any]] = []
    sample_by_path: dict[str, str] = {}
    for source_index, context in enumerate(contexts):
        parameters = [
            item if isinstance(item, Parameter) else Parameter.model_validate(item)
            for item in context.get("parameters") or []
        ]
        # 目标层级必须在 SKU 原文中真实存在过才有排序资格；取得资格后，
        # 同义路径映射仍可保留原始前后关系，避免丢失“商品名称 → 商品配置”
        # 这类有效证据。
        original_parameters = [
            item if isinstance(item, Parameter) else Parameter.model_validate(item)
            for item in context.get("original_parameters", context.get("parameters") or [])
        ]
        priority = context.get("version_priority") or version_priority(original_parameters)
        sources.append({
            "source_index": source_index,
            "sku": str(context.get("sku") or ""),
            "parameters": parameters,
            "original_parameters": original_parameters,
            "is_new_version": priority < 5,
            "version_priority": priority,
        })
        for item in parameters:
            path = parameter_key(item)
            if path not in sample_by_path and str(item.参数值 or "").strip():
                sample_by_path[path] = str(item.参数值).strip()

    # 数字表示证据档位，投票始终一份 SKU 一票。
    sku_weights = [6 - source["version_priority"] for source in sources]
    configured_global_paths = _unique(global_order_paths or []) if ordering_mode == "global" else []
    standard_paths = _unique([*configured_global_paths, *(candidate_paths or [])])
    standard_parts = [parse_parameter_path(path) for path in standard_paths]
    primary_sequences: list[list[str]] = []
    secondary_sequences: dict[str, list[list[str]]] = defaultdict(list)
    secondary_weights: dict[str, list[int]] = defaultdict(list)
    field_sequences: dict[tuple[str, str], list[list[str]]] = defaultdict(list)
    field_weights: dict[tuple[str, str], list[int]] = defaultdict(list)
    all_paths: dict[tuple[str, str], list[str]] = defaultdict(list)
    primary_sources: list[dict[str, Any]] = []
    secondary_sources: dict[str, list[dict[str, Any]]] = defaultdict(list)
    field_sources: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    observed_primaries = {
        item.一级 for source in sources for item in source["original_parameters"]
    } | {primary for primary, _, _ in standard_parts}
    observed_groups = {
        (item.一级, item.二级)
        for source in sources for item in source["original_parameters"]
    } | {(primary, secondary) for primary, secondary, _ in standard_parts}
    observed_path_keys = {
        parameter_key(item).casefold()
        for source in sources for item in source["original_parameters"]
    } | {path.casefold() for path in standard_paths}
    for source in sources:
        parameters = source["parameters"]
        vote_weight = 6 - source["version_priority"]
        mapped_primaries = _unique([item.一级 for item in parameters])
        primaries = _unique([
            item.一级 for item in parameters if item.一级 in observed_primaries
        ])
        primary_sequences.append(primaries)
        primary_sources.append({
            **source,
            "sequence": primaries,
            "downstream_count": len({(item.一级, item.二级) for item in parameters}),
            "non_empty_count": len({
                parameter_key(item) for item in parameters if str(item.参数值 or "").strip()
            }),
        })
        for primary in mapped_primaries:
            mapped_secondaries = {
                item.二级 for item in parameters if item.一级 == primary
            }
            secondary_sequence = _unique([
                item.二级 for item in parameters
                if item.一级 == primary
                and item.二级 in mapped_secondaries
                and (item.一级, item.二级) in observed_groups
            ])
            secondary_sequences[primary].append(secondary_sequence)
            secondary_weights[primary].append(vote_weight)
            secondary_sources[primary].append({
                **source,
                "sequence": secondary_sequence,
                "downstream_count": len({
                    parameter_key(item) for item in parameters if item.一级 == primary
                }),
                "non_empty_count": len({
                    parameter_key(item) for item in parameters
                    if item.一级 == primary and str(item.参数值 or "").strip()
                }),
            })
        groups = list(dict.fromkeys(
            (item.一级, item.二级) for item in parameters
        ))
        for group in groups:
            mapped_paths = _unique([
                parameter_key(item) for item in parameters
                if (item.一级, item.二级) == group
            ])
            mapped_path_keys = {path.casefold() for path in mapped_paths}
            paths = _unique([
                parameter_key(item) for item in parameters
                if (item.一级, item.二级) == group
                and parameter_key(item).casefold() in mapped_path_keys
                and parameter_key(item).casefold() in observed_path_keys
            ])
            field_sequences[group].append(paths)
            field_weights[group].append(vote_weight)
            field_sources[group].append({
                **source,
                "sequence": paths,
                "downstream_count": 0,
                "non_empty_count": len({
                    parameter_key(item) for item in parameters
                    if (item.一级, item.二级) == group
                    and str(item.参数值 or "").strip()
                }),
            })
            for path in mapped_paths:
                if path not in all_paths[group]:
                    all_paths[group].append(path)

    for path in candidate_paths or []:
        primary, secondary, _ = parse_parameter_path(path)
        if path not in all_paths[primary, secondary]:
            all_paths[primary, secondary].append(path)
    primary_names = _unique([name for seq in primary_sequences for name in seq] + [group[0] for group in all_paths])
    primary_anchor = _select_anchor(primary_sources)
    primary_order, _ = _anchored_order(
        primary_names, primary_sequences, primary_anchor, sku_weights
    )
    groups_payload: list[dict[str, Any]] = []
    suggested_paths: list[str] = []
    secondary_anchors: dict[str, dict[str, Any]] = {}
    for primary in primary_order:
        secondary_names = _unique([
            *[name for seq in secondary_sequences[primary] for name in seq],
            *[group[1] for group in all_paths if group[0] == primary],
        ])
        secondary_anchor = _select_anchor(secondary_sources[primary])
        secondary_anchors[primary] = secondary_anchor
        secondary_order, _ = _anchored_order(
            secondary_names, secondary_sequences[primary], secondary_anchor, secondary_weights[primary]
        )
        for secondary in secondary_order:
            group = (primary, secondary)
            field_anchor = _select_anchor(field_sources[group])
            ordered, stats = _anchored_order(
                all_paths[group], field_sequences[group], field_anchor, field_weights[group]
            )
            fields = []
            for path in ordered:
                fields.append({
                    "path": path,
                    "sample_value": sample_by_path.get(path, ""),
                    **stats[path],
                })
            groups_payload.append({
                "primary": primary,
                "secondary": secondary,
                "anchor_sku": field_anchor["sku"],
                "anchor_source_index": field_anchor["source_index"],
                "anchor_paths": field_anchor["sequence"],
                "anchor_source": field_anchor["source"],
                "anchor_is_new_version": bool(field_anchor.get("is_new_version")),
                "anchor_version_priority": field_anchor.get("version_priority", 5),
                "fields": fields,
            })
            suggested_paths.extend(ordered)
    return {
        "version": 6,
        "ordering_strategy": "hierarchical_version_priority_v6",
        "task_id": task_id,
        "ordering_mode": ordering_mode,
        "global_order_version": global_order_version if ordering_mode == "global" else None,
        "global_anchor_paths": [],
        "new_version_sku_count": sum(source["is_new_version"] for source in sources),
        "evidence_policy": "new_first",
        "status": "pending",
        "primary_anchor": primary_anchor,
        "secondary_anchors": secondary_anchors,
        "groups": groups_payload,
        "suggested_paths": suggested_paths,
        "final_paths": [],
        "created_at": datetime.now().isoformat(),
    }


def save_order_review(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def load_order_review(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("字段排序审核尚未生成")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("version") != 6:
        raise ValueError("字段排序审核文件格式无效")
    return payload


def complete_order_review(path: Path, final_paths: list[str]) -> dict[str, Any]:
    payload = load_order_review(path)
    expected = payload.get("suggested_paths") or []
    if len(final_paths) != len(expected) or set(final_paths) != set(expected):
        raise ValueError("最终字段顺序必须完整且不能包含重复字段")
    # 二级区块可在同一一级内重排，但服务端仍需确保每个二级区块连续。
    group_by_path = {
        item["path"]: (group["primary"], group["secondary"])
        for group in payload.get("groups") or []
        for item in group.get("fields") or []
    }
    positions: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, field_path in enumerate(final_paths):
        positions[group_by_path[field_path]].append(index)
    if any(max(items) - min(items) + 1 != len(items) for items in positions.values()):
        raise ValueError("同一一级、二级下的字段必须保持连续")
    final_by_group: dict[tuple[str, str], list[str]] = defaultdict(list)
    for field_path in final_paths:
        final_by_group[group_by_path[field_path]].append(field_path)
    payload["manual_override_groups"] = [
        {"primary": group["primary"], "secondary": group["secondary"]}
        for group in payload.get("groups") or []
        if group.get("anchor_paths")
        and [
            item for item in final_by_group[(group["primary"], group["secondary"])]
            if item in set(group["anchor_paths"])
        ] != group["anchor_paths"]
    ]
    payload["status"] = "completed"
    payload["final_paths"] = final_paths
    payload["completed_at"] = datetime.now().isoformat()
    save_order_review(path, payload)
    return payload


def reopen_order_review(path: Path) -> dict[str, Any]:
    """重新打开已完成的字段排序，并保留人工确认过的顺序。"""
    payload = load_order_review(path)
    if payload.get("status") != "completed":
        raise ValueError("当前字段排序审核尚未完成，无法返回字段排序")
    payload["status"] = "pending"
    payload.pop("completed_at", None)
    save_order_review(path, payload)
    return payload
