"""GPU metrics stay in Prometheus units when a device reports an unsupported counter."""

from subprocess import CompletedProcess

from scripts import gpu_metrics


def test_gpu_exposition_keeps_memory_and_labels_when_utilization_is_unavailable(monkeypatch):
    monkeypatch.setattr(gpu_metrics.subprocess, "run", lambda *_, **__: CompletedProcess(
        [], 0, stdout='0, Tesla V100, 25, 8192, 32768, 51\n1, "GPU, second", [N/A], 256, 16384, 40\n',
    ))

    lines = gpu_metrics.gpu_metrics("synthetic-host").decode().splitlines()
    value = next(line.rsplit(" ", 1)[1] for line in lines
                 if line.startswith('catix_gpu_memory_used_bytes{gpu="1",name="GPU, second"}'))
    assert float(value) == 256 * 1024**2
    assert 'catix_gpu_utilization_percent{gpu="0",name="Tesla V100"} 25' in lines
    assert not any(line.startswith('catix_gpu_utilization_percent{gpu="1"') for line in lines)
