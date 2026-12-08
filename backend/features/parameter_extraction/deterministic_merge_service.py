"""经人工路径审核后的确定性参数合并。"""

from __future__ import annotations

from dataclasses import dataclass

from models.task import Parameter
from features.shared.parameter_path import serialize_parameter_path
from features.review_data.traceability import SourceParameter, TraceableParameter


DETERMINISTIC_MERGE_VERSION = 1
UNASSIGNED_PRIMARY = "待映射一级"


def parameter_path(parameter: Parameter) -> str:
    return serialize_parameter_path([parameter.一级, parameter.二级, parameter.参数名称])


@dataclass(frozen=True)
class DeterministicMergeResult:
    parameters: list[TraceableParameter]


class DeterministicMergeService:
    """只按已审核的标准路径归并，不做任何语义推断。"""

    @staticmethod
    def merge(
        baseline: list[SourceParameter],
        additions: list[SourceParameter],
    ) -> DeterministicMergeResult:
        if not baseline:
            raise ValueError("确定性合并缺少基准 SKU 参数")

        allowed_primary = {item.primary for item in baseline}
        result = [
            TraceableParameter(item.as_parameter().model_copy(update={"是否新增": False}), (item.original_id,))
            for item in baseline
        ]
        by_path = {parameter_path(item.parameter).casefold(): index for index, item in enumerate(result)}

        for record in additions:
            parameter = record.as_parameter()
            path_key = parameter_path(parameter).casefold()
            existing_index = by_path.get(path_key)
            if existing_index is not None:
                existing = result[existing_index]
                result[existing_index] = TraceableParameter(
                    existing.parameter,
                    existing.original_ids + (record.original_id,),
                )
                continue
            if parameter.一级 not in allowed_primary:
                raise ValueError(f"新增参数一级不在基准 SKU 中：{parameter.一级}")

            same_secondary = [
                index for index, item in enumerate(result)
                if item.parameter.一级 == parameter.一级 and item.parameter.二级 == parameter.二级
            ]
            same_primary = [
                index for index, item in enumerate(result)
                if item.parameter.一级 == parameter.一级
            ]
            insert_at = (same_secondary[-1] if same_secondary else same_primary[-1]) + 1
            result.insert(
                insert_at,
                TraceableParameter(parameter.model_copy(update={"是否新增": True}), (record.original_id,)),
            )
            by_path = {parameter_path(item.parameter).casefold(): index for index, item in enumerate(result)}

        # “是否新增”用于控制飞书字段填色，必须按最终标准组的全部来源判定：
        # 只有该组完全来自新增参数表时才填色。参考 SKU 发现的新字段，以及
        # 同时含 SKU 与新增参数表证据的字段，都不能标为新增。
        source_by_id = {item.original_id: item for item in [*baseline, *additions]}
        flagged_result = [
            TraceableParameter(
                item.parameter.model_copy(update={
                    "是否新增": bool(item.original_ids) and all(
                        source_by_id[original_id].source_type == "additional"
                        for original_id in item.original_ids
                    ),
                }),
                item.original_ids,
            )
            for item in result
        ]
        return DeterministicMergeResult(parameters=flagged_result)
