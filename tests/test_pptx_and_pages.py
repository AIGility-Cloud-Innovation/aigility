"""幻灯片读取和页码回填。"""

from types import SimpleNamespace

import pytest

from aigility.rag.config import IngestionConfig
from aigility.rag.ingestion import IngestionManager


def test_page_span_covers_two_pages():
    manager = IngestionManager(IngestionConfig())
    spans = manager._page_spans(["第一页", "第二页"])
    assert spans == [(1, 0, 3), (2, 5, 8)]
    chunk = SimpleNamespace(page_content="第二页", metadata={})
    manager._assign_page_metadata([chunk], "第一页\n\n第二页", spans)
    assert chunk.metadata["page"] == 2
    assert chunk.metadata["page_end"] == 2


@pytest.mark.optional_doc_ppt
def test_pptx_reads_title_table_notes_and_group(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    path = tmp_path / "lesson.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    title = slide.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(8), Inches(0.6))
    title.text_frame.text = "侦查学导论"
    table_shape = slide.shapes.add_table(2, 2, Inches(0.5), Inches(1.2), Inches(6), Inches(1.2))
    table_shape.table.cell(0, 0).text = "项目"
    table_shape.table.cell(0, 1).text = "要求"
    table_shape.table.cell(1, 0).text = "现场"
    table_shape.table.cell(1, 1).text = "先保护"
    notes = slide.notes_slide.notes_text_frame
    notes.text = "先拍照再提取"
    presentation.save(path)

    pages = IngestionManager(IngestionConfig()).load_file(str(path))
    text = "\n".join(doc.page_content for doc in pages)
    assert "侦查学导论" in text
    assert "先保护" in text
    assert "备注：先拍照再提取" in text
    assert "第 1 页" in text
