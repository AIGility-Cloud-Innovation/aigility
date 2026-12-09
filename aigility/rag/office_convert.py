"""用 LibreOffice 把旧版 Office 二进制文件转成 Open XML。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


_TARGET_FILTERS = {
    ".docx": "docx:MS Word 2007 XML",
    ".xlsx": "xlsx:Calc Office Open XML",
    ".pptx": "pptx:Impress MS PowerPoint 2007 XML",
}
_DEFAULT_TIMEOUT_SECONDS = 120.0


class OfficeConversionError(RuntimeError):
    """LibreOffice 没能把旧版 Office 文件转成 Open XML。"""


def soffice_executable() -> str:
    """返回 soffice 可执行文件路径。环境变量优先于 PATH。"""
    override = os.environ.get("AIGILITY_SOFFICE_PATH", "").strip()
    if override:
        if os.path.isfile(override):
            return override
        raise OfficeConversionError(
            f"AIGILITY_SOFFICE_PATH 指向的程序不存在: {override}"
        )
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if not found:
        raise OfficeConversionError(
            "解析 .doc/.xls 需要 LibreOffice。"
            "请安装 libreoffice-writer、libreoffice-calc 与 libreoffice-impress，"
            "或设置 AIGILITY_SOFFICE_PATH 指向 soffice。"
        )
    return found


def soffice_timeout_seconds() -> float:
    """读取转换超时秒数。未设置时用 120 秒。"""
    raw = os.environ.get("AIGILITY_SOFFICE_TIMEOUT", "").strip()
    if not raw:
        return _DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise OfficeConversionError(
            f"AIGILITY_SOFFICE_TIMEOUT 必须是正数，当前为 {raw!r}"
        ) from exc
    if value <= 0:
        raise OfficeConversionError(
            f"AIGILITY_SOFFICE_TIMEOUT 必须是正数，当前为 {raw!r}"
        )
    return value


def convert_legacy_office(path: str, target_ext: str, out_dir: str) -> str:
    """把源文件转成 target_ext，返回转换后的文件路径。

    每次调用使用独立的 LibreOffice 用户配置目录，避免并发转换互相锁住。
    """
    normalized_ext = target_ext.lower()
    convert_to = _TARGET_FILTERS.get(normalized_ext)
    if convert_to is None:
        raise ValueError(f"unsupported conversion target: {target_ext}")

    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    output_dir = Path(out_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    expected = output_dir / f"{source.stem}{normalized_ext}"
    executable = soffice_executable()
    timeout = soffice_timeout_seconds()

    with tempfile.TemporaryDirectory(prefix="aigility-soffice-") as profile_dir:
        command = [
            executable,
            "--headless",
            "--norestore",
            f"-env:UserInstallation={Path(profile_dir).resolve().as_uri()}",
            "--convert-to",
            convert_to,
            "--outdir",
            str(output_dir.resolve()),
            str(source.resolve()),
        ]
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise OfficeConversionError(
                f"LibreOffice 转换超时（{timeout:g} 秒）: {source.name}"
            ) from exc

    if completed.returncode != 0 or not expected.is_file():
        detail = (completed.stderr or completed.stdout or b"").decode(
            "utf-8", "replace"
        ).strip()
        message = f"LibreOffice 未能把 {source.name} 转成 {normalized_ext}。"
        if detail:
            message = f"{message} {detail}"
        raise OfficeConversionError(message)
    return str(expected)
