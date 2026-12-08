"""旧版 .doc / .xls 先经 LibreOffice 转换，再交给现有解析器。"""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from aigility.rag import IngestionConfig, IngestionManager
from aigility.rag.office_convert import (
    OfficeConversionError,
    convert_legacy_office,
    soffice_executable,
)


@pytest.mark.parametrize(
    ("extension", "target_ext", "convert_to"),
    [
        (".doc", ".docx", "docx:MS Word 2007 XML"),
        (".xls", ".xlsx", "xlsx:Calc Office Open XML"),
    ],
)
def test_convert_invokes_soffice_with_isolated_profile(
    tmp_path: Path,
    monkeypatch,
    extension: str,
    target_ext: str,
    convert_to: str,
):
    source = tmp_path / f"legacy{extension}"
    source.write_bytes(b"placeholder")
    fake_soffice = tmp_path / "soffice"
    fake_soffice.write_text("", encoding="utf-8")
    monkeypatch.setenv("AIGILITY_SOFFICE_PATH", str(fake_soffice))
    captured = {}

    def fake_run(command, check, capture_output, timeout):
        captured["command"] = command
        captured["timeout"] = timeout
        outdir = command[command.index("--outdir") + 1]
        Path(outdir, f"legacy{target_ext}").write_bytes(b"converted")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(
        "aigility.rag.office_convert.subprocess.run", fake_run
    )
    converted = convert_legacy_office(str(source), target_ext, str(tmp_path / "out"))

    command = captured["command"]
    assert command[0] == str(fake_soffice)
    assert "--headless" in command
    assert "--norestore" in command
    assert command[command.index("--convert-to") + 1] == convert_to
    profile = next(
        part for part in command if part.startswith("-env:UserInstallation=")
    )
    assert profile.startswith("-env:UserInstallation=file:")
    assert captured["timeout"] == 120.0
    assert converted.endswith(f"legacy{target_ext}")


@pytest.mark.parametrize(
    ("extension", "target_ext", "parser_name"),
    [
        (".doc", ".docx", "_parse_docx_struct"),
        (".xls", ".xlsx", "_parse_excel_semantic"),
    ],
)
def test_load_file_keeps_original_legacy_identity(
    tmp_path: Path,
    monkeypatch,
    extension: str,
    target_ext: str,
    parser_name: str,
):
    source = tmp_path / f"合同{extension}"
    source.write_bytes(b"placeholder")

    def fake_convert(path, requested_ext, out_dir):
        assert path == str(source)
        assert requested_ext == target_ext
        dest = Path(out_dir) / f"合同{target_ext}"
        dest.write_bytes(b"converted")
        return str(dest)

    def fake_parse(self, path, ext=None):
        assert Path(path).suffix == target_ext
        assert ext in (None, target_ext)
        return ["合同正文"]

    monkeypatch.setattr(
        "aigility.rag.ingestion.convert_legacy_office", fake_convert
    )
    monkeypatch.setattr(IngestionManager, parser_name, fake_parse)

    documents = IngestionManager(IngestionConfig()).load_file(str(source))

    assert documents[0].page_content == "合同正文"
    assert documents[0].metadata["file_type"] == extension
    assert documents[0].metadata["file_name"] == source.name
    assert documents[0].metadata["file_path"] == str(source)


def test_missing_soffice_is_a_clear_error(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AIGILITY_SOFFICE_PATH", raising=False)
    monkeypatch.setattr(
        "aigility.rag.office_convert.shutil.which", lambda name: None
    )
    source = tmp_path / "legacy.doc"
    source.write_bytes(b"placeholder")

    with pytest.raises(OfficeConversionError, match="LibreOffice"):
        convert_legacy_office(str(source), ".docx", str(tmp_path / "out"))


def test_soffice_timeout_is_a_clear_error(tmp_path: Path, monkeypatch):
    fake_soffice = tmp_path / "soffice"
    fake_soffice.write_text("", encoding="utf-8")
    monkeypatch.setenv("AIGILITY_SOFFICE_PATH", str(fake_soffice))
    monkeypatch.setenv("AIGILITY_SOFFICE_TIMEOUT", "3")

    def fake_run(command, check, capture_output, timeout):
        raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)

    monkeypatch.setattr(
        "aigility.rag.office_convert.subprocess.run", fake_run
    )
    source = tmp_path / "legacy.doc"
    source.write_bytes(b"placeholder")

    with pytest.raises(OfficeConversionError, match="超时"):
        convert_legacy_office(str(source), ".docx", str(tmp_path / "out"))


def _require_soffice() -> str:
    try:
        return soffice_executable()
    except OfficeConversionError as exc:
        pytest.skip(str(exc))


def _soffice_to_legacy(soffice: str, source: Path, target_ext: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    profile = out_dir / "profile"
    profile.mkdir()
    completed = subprocess.run(
        [
            soffice,
            "--headless",
            "--norestore",
            f"-env:UserInstallation={profile.resolve().as_uri()}",
            "--convert-to",
            target_ext.lstrip("."),
            "--outdir",
            str(out_dir),
            str(source),
        ],
        check=False,
        capture_output=True,
        timeout=120,
    )
    produced = out_dir / f"{source.stem}{target_ext}"
    if completed.returncode != 0 or not produced.is_file():
        detail = (completed.stderr or completed.stdout or b"").decode(
            "utf-8", "replace"
        )
        pytest.fail(f"无法准备 {target_ext} 样例: {detail}")
    return produced


@pytest.mark.optional_libreoffice
def test_real_doc_roundtrip(tmp_path: Path):
    import docx

    soffice = _require_soffice()
    modern = tmp_path / "luna.docx"
    document = docx.Document()
    document.add_paragraph("Luna legacy boundary")
    document.save(modern)
    legacy = _soffice_to_legacy(soffice, modern, ".doc", tmp_path / "legacy")

    parsed = IngestionManager(IngestionConfig()).load_file(str(legacy))

    assert parsed
    assert "Luna legacy boundary" in parsed[0].page_content
    assert parsed[0].metadata["file_type"] == ".doc"
    assert parsed[0].metadata["file_name"] == "luna.doc"


@pytest.mark.optional_libreoffice
def test_real_xls_roundtrip(tmp_path: Path):
    import openpyxl

    soffice = _require_soffice()
    modern = tmp_path / "people.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(["name", "role"])
    sheet.append(["Luna", "worker"])
    workbook.save(modern)
    legacy = _soffice_to_legacy(soffice, modern, ".xls", tmp_path / "legacy")

    parsed = IngestionManager(IngestionConfig()).load_file(str(legacy))

    assert parsed
    assert "name: Luna" in parsed[0].page_content
    assert "role: worker" in parsed[0].page_content
    assert parsed[0].metadata["file_type"] == ".xls"
