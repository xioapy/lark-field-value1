"""
参数合并服务
"""

from models.task import Parameter
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)


MERGE_ORDER_VERSION = 5


def _parameter_key(parameter: Parameter) -> tuple[str, str, str]:
    """按归一化后的完整参数路径构建大小写无关键。"""
    return (
        parameter.一级.casefold(),
        parameter.二级.casefold(),
        parameter.参数名称.casefold(),
    )


class Merger:
    """参数合并器"""

    @staticmethod
    def _normalize_extracted_parameter(parameter: Parameter) -> Parameter:
        return Parameter(
            一级=normalize_parameter_hierarchy("一级", parameter.一级),
            二级=normalize_parameter_hierarchy("二级", parameter.二级),
            参数名称=normalize_parameter_text(parameter.参数名称),
            参数值=normalize_parameter_value(parameter.参数值),
            是否新增=False,
            人工保留=True,
        )

    @staticmethod
    def _normalize_additional_parameter(add_parameter: dict) -> Parameter:
        # 一级必须已由候选项归类流程写入，不能再使用产品分类兜底，
        # 否则会制造识图结果中不存在的参数一级目录。
        primary = normalize_parameter_hierarchy("一级", add_parameter.get("一级"))
        if not primary:
            raise ValueError("新增参数缺少经候选项归类后的一级目录")
        return Parameter(
            一级=primary,
            二级=normalize_parameter_hierarchy("二级", add_parameter.get("二级")),
            参数名称=normalize_parameter_text(add_parameter.get("参数名称")),
            参数值=normalize_parameter_value(add_parameter.get("参数值")),
            是否新增=True,
            人工保留=True,
        )

    @staticmethod
    def _unique_parameter_count(parameters: list[Parameter]) -> int:
        return len({_parameter_key(parameter) for parameter in parameters})

    def merge_ranked(
        self,
        extraction_results: list[list[Parameter]],
        add_field_params: list[dict],
        source_metadata: list[dict] | None = None,
    ) -> tuple[list[Parameter], dict]:
        """以参数项最多的识图结果为基准，稳定合并多张图片的参数。"""
        normalized_results = [
            [self._normalize_extracted_parameter(parameter) for parameter in parameters]
            for parameters in extraction_results
        ]
        unique_counts = [
            self._unique_parameter_count(parameters)
            for parameters in normalized_results
        ]
        processing_indexes = sorted(
            range(len(normalized_results)),
            key=lambda index: (-unique_counts[index], index),
        )

        metadata = source_metadata or [{} for _ in normalized_results]
        if len(metadata) != len(normalized_results):
            raise ValueError("识图结果与来源元数据数量不一致")
        processing_order = [
            {
                "source_index": index,
                **metadata[index],
                "unique_parameter_count": unique_counts[index],
            }
            for index in processing_indexes
        ]
        ordering = {
            "version": MERGE_ORDER_VERSION,
            "anchor": processing_order[0] if processing_order else None,
            "processing_order": processing_order,
        }

        # 三级有序容器分别保持一级、二级、参数名称的首次出现顺序。
        # 后续来源的新二级会进入已有一级末尾，不会再把同一一级拆散到整表各处。
        parameters_by_hierarchy: dict[
            str,
            dict[str, dict[str, Parameter]],
        ] = {}
        merged_by_key: dict[tuple[str, str, str], Parameter] = {}

        def add_candidate(candidate: Parameter) -> None:
            key = _parameter_key(candidate)
            existing = merged_by_key.get(key)
            if existing is not None:
                # 只有同一路径的全部来源都是新增参数表时才保留新增标记。
                existing.是否新增 = existing.是否新增 and candidate.是否新增
                return
            primary_key, secondary_key, name_key = key
            secondary_groups = parameters_by_hierarchy.setdefault(primary_key, {})
            named_parameters = secondary_groups.setdefault(secondary_key, {})
            named_parameters[name_key] = candidate
            merged_by_key[key] = candidate

        for index in processing_indexes:
            for parameter in normalized_results[index]:
                add_candidate(parameter)
        for add_parameter in add_field_params:
            add_candidate(self._normalize_additional_parameter(add_parameter))

        merged = [
            parameter
            for secondary_groups in parameters_by_hierarchy.values()
            for named_parameters in secondary_groups.values()
            for parameter in named_parameters.values()
        ]
        return merged, ordering
    
    def merge(
        self, 
        extracted_params: list[Parameter], 
        add_field_params: list[dict]
    ) -> list[Parameter]:
        """
        合并大模型提取的参数和新增字段表的参数
        
        Args:
            extracted_params: 大模型提取的参数列表
            add_field_params: 新增字段表数据（dict 列表）
        
        Returns:
            合并后的参数列表
        """
        result, _ = self.merge_ranked([extracted_params], add_field_params)
        return result
    
    def merge_with_groups(
        self,
        extracted_params: list[Parameter],
        add_field_params: list[dict]
    ) -> dict[str, list[Parameter]]:
        """
        按分类分组合并参数
        
        Args:
            extracted_params: 大模型提取的参数列表
            add_field_params: 新增字段表数据
        
        Returns:
            按一级分类分组的参数 dict
        """
        merged = self.merge(extracted_params, add_field_params)
        
        # 按一级分类分组
        groups: dict[str, list[Parameter]] = {}
        for param in merged:
            if param.一级 not in groups:
                groups[param.一级] = []
            groups[param.一级].append(param)
        
        return groups
