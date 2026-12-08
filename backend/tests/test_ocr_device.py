"""OCR 计算设备配置测试。"""

from types import SimpleNamespace

import pytest

from components.pipeline_models import configure_paddle_device


class FakePaddle:
    def __init__(self, *, compiled_with_cuda: bool, gpu_count: int):
        self._compiled_with_cuda = compiled_with_cuda
        self.selected_device = None
        self.device = SimpleNamespace(
            cuda=SimpleNamespace(device_count=lambda: gpu_count)
        )

    def is_compiled_with_cuda(self):
        return self._compiled_with_cuda

    def set_device(self, device):
        self.selected_device = device


def test_gpu_device_is_validated_and_selected():
    paddle = FakePaddle(compiled_with_cuda=True, gpu_count=1)

    assert configure_paddle_device("gpu", paddle) == "gpu:0"
    assert paddle.selected_device == "gpu:0"


def test_gpu_mode_rejects_cpu_paddle_build():
    paddle = FakePaddle(compiled_with_cuda=False, gpu_count=0)

    with pytest.raises(RuntimeError, match="不包含 CUDA"):
        configure_paddle_device("gpu:0", paddle)


def test_gpu_mode_rejects_missing_device_index():
    paddle = FakePaddle(compiled_with_cuda=True, gpu_count=1)

    with pytest.raises(RuntimeError, match="仅检测到 1 张"):
        configure_paddle_device("gpu:1", paddle)


def test_cpu_requires_explicit_configuration():
    paddle = FakePaddle(compiled_with_cuda=True, gpu_count=1)

    assert configure_paddle_device("cpu", paddle) == "cpu"
    assert paddle.selected_device == "cpu"
