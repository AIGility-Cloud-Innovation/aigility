"""扫描页识别在无 AVX-512 的 CPU 上必须关掉图优化。"""

from aigility.rag.ingestion import _force_cpu_inference_safe
from aigility.rag.service import RAGService


class _Config:
    def switch_ir_optim(self, enable=True):
        self.ir_enabled = enable

    def enable_mkldnn(self):
        self.mkldnn = True


def test_ir_optim_request_is_forced_off(monkeypatch):
    config_cls = type("Config", (_Config,), {})
    monkeypatch.setattr(
        "aigility.rag.ingestion.import_optional",
        lambda *args, **kwargs: type("Inference", (), {"Config": config_cls}),
    )
    _force_cpu_inference_safe()
    config = config_cls()
    config.switch_ir_optim(True)
    config.enable_mkldnn()
    assert config.ir_enabled is False
    assert not hasattr(config, "mkldnn")


def test_add_file_recognizes_blank_pdf_pages_by_default():
    assert RAGService.add_file.__defaults__[-1] is True
