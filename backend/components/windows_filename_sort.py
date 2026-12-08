"""Windows 资源管理器风格的文件名排序。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeVar

from natsort import os_sorted


T = TypeVar("T")


def sort_windows_filenames(
    items: Iterable[T],
    *,
    key: Callable[[T], str],
) -> list[T]:
    """按完整文件名排序；Windows 下与资源管理器顺序一致。"""
    return os_sorted(items, key=key)
