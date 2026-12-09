# ingestion.py
"""
轻量级文档解析与切分管理器 (RAGFlow 逻辑优化版)

核心改进:
1. PDF: 使用 pdfplumber 基于坐标还原布局，支持表格转 Markdown。
2. Excel: 借鉴 RAGFlow 将行数据序列化为 "键:值" 格式，保留语义。
3. Docx: 区分处理文本段落与表格，防止表格内容错乱。
4. Markdown: 支持基于 AST 的智能切分，保持标题-内容关联性。
5. 旧版 DOC/XLS: 用 LibreOffice 转成 DOCX/XLSX 后再走现有解析。
"""

import os
import re
import logging
import tempfile
from typing import List, Dict, Any, Optional
from hashlib import md5

from langchain_core.documents import Document

from .._optional import MissingOptionalDependencyError, import_optional
from .config import IngestionConfig
from .office_convert import convert_legacy_office


def _force_cpu_inference_safe() -> None:
    """让识别配置忽略打开图优化和 MKLDNN 的请求。"""
    inference = import_optional(
        "paddle.inference",
        feature="scanned PDF OCR",
        extra="doc-ppt",
        dependency="paddlepaddle",
    )
    config_cls = inference.Config
    if getattr(config_cls, "_aigility_ir_safe", False):
        return
    original_ir = config_cls.switch_ir_optim

    def switch_ir_optim(self, enable=True):
        return original_ir(self, False)

    def enable_mkldnn(self, *args, **kwargs):
        return None

    config_cls.switch_ir_optim = switch_ir_optim
    config_cls.enable_mkldnn = enable_mkldnn
    config_cls._aigility_ir_safe = True


class IngestionManager:
    """通用文档解析与切分管理器"""

    def __init__(self, config: IngestionConfig):
        self.config = config
        self._fallback_splitter = None
        self._ast_splitter = None
        self._ast_checked = False

        self.duplicate_cache: Dict[str, set] = {}
        self.ocr_scanned_pages = True

    @property
    def splitter(self):
        """获取兜底的传统切分器"""
        if self._fallback_splitter is None:
            splitters = import_optional(
                "langchain_text_splitters",
                feature="RAG text splitting",
                extra="rag",
                dependency="langchain-text-splitters",
            )
            self._fallback_splitter = splitters.RecursiveCharacterTextSplitter(
                chunk_size=self.config.chunk_size,
                chunk_overlap=self.config.chunk_overlap,
                separators=[
                    r"\n#{1,6} ",
                    r"\n\*\*\*+\n",
                    r"\n---+\n",
                    r"\n___+\n",
                    r"\n\n",
                    r"\n",
                    "。", "！", "？",
                    "; ", "；",
                    " ", ""
                ],
                is_separator_regex=True,
                length_function=len
            )
        return self._fallback_splitter

    def _get_ast_splitter(self):
        """Load the optional Markdown AST splitter on first processing use."""
        if self._ast_checked:
            return self._ast_splitter

        try:
            from .markdown_splitter import MarkdownASTSplitter

            self._ast_splitter = MarkdownASTSplitter(
                chunk_size=self.config.chunk_size,
                chunk_overlap=self.config.chunk_overlap,
                context_buffer_size=self.config.context_buffer_size,
                min_chunk_size=self.config.min_chunk_length,
                enable_small2big=self.config.enable_small2big,
                parent_chunk_size=self.config.parent_chunk_size,
                child_chunk_size=self.config.child_chunk_size,
                child_chunk_overlap=self.config.child_chunk_overlap,
            )
        except MissingOptionalDependencyError:
            logging.debug(
                "markdown-it-py is unavailable; using the standard RAG splitter"
            )
            self._ast_splitter = None
        self._ast_checked = True
        return self._ast_splitter

    def load_file(self, file_path: str) -> List[Document]:
        """统一入口：根据文件类型分发处理逻辑"""
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")
        
        ext = os.path.splitext(file_path)[-1].lower()
        file_name = os.path.basename(file_path)
        
        if ext == ".pdf":
            texts = self._parse_pdf_smart(file_path)
        elif ext in [".xlsx", ".csv"]:
            texts = self._parse_excel_semantic(file_path, ext)
        elif ext == ".docx":
            texts = self._parse_docx_struct(file_path)
        elif ext in [".txt", ".md"]:
            texts = self._parse_txt(file_path)
        elif ext == ".doc":
            texts = self._parse_converted_office(file_path, ".docx")
        elif ext == ".xls":
            texts = self._parse_converted_office(file_path, ".xlsx")
        elif ext == ".pptx":
            texts = self._parse_pptx_struct(file_path)
        elif ext == ".ppt":
            texts = self._parse_converted_office(file_path, ".pptx")
        else:
            raise ValueError(f"Unsupported file type: {ext}")

        docs = []
        for i, text in enumerate(texts):
            if not text.strip():
                continue
            docs.append(Document(
                page_content=text,
                metadata={
                    "file_path": file_path,
                    "file_name": file_name,
                    "file_type": ext,
                    "chunk_index": i
                }
            ))
        return docs

    def _parse_pdf_smart(self, file_path: str) -> List[str]:
        """
        [借鉴 RAGFlow] PDF 解析逻辑
        策略: 使用 pdfplumber 获取布局信息。
        1. 表格: 提取并转为 Markdown 格式，保留结构。
        2. 文本: 尝试基于坐标聚类 (虽然不如 DeepDoc 准确，但比 pypdf 强)。
        """
        pdfplumber = import_optional(
            "pdfplumber",
            feature="PDF parsing",
            extra="doc-pdf",
        )

        full_text_pages = []

        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                page_content = []
                
                # 1. 提取表格 (优先提取，并在原文中占位)
                # pdfplumber 的 extract_tables 基于线条检测，比 DeepDoc 的视觉模型轻量
                tables = page.extract_tables()
                table_texts = []
                if tables:
                    for table in tables:
                        # 将表格转为 Markdown 格式
                        # 过滤 None 值
                        clean_table = [[str(cell or "").replace("\n", " ") for cell in row] for row in table]
                        if clean_table and len(clean_table) > 1:
                            try:
                                header = clean_table[0]
                                data_rows = clean_table[1:]
                                # 手动生成标准 Markdown 表格（不依赖 tabulate）
                                header_line = "| " + " | ".join(header) + " |"
                                separator = "| " + " | ".join(["---"] * len(header)) + " |"
                                data_lines = ["| " + " | ".join(row) + " |" for row in data_rows]
                                md_table = "\n".join([header_line, separator] + data_lines)
                                table_texts.append(f"\n\n{md_table}\n\n")
                            except Exception:
                                pass # 表格结构过于复杂，跳过
                
                # 2. 提取文本
                text = page.extract_text()
                if (not text or not text.strip()) and self.ocr_scanned_pages:
                    text = self._ocr_pdf_page(page)
                if text:
                    # 【关键优化】移除页码标记（常见格式）
                    # 格式: "第 X 页", "Page X", "- X -", "X / Y" 等
                    text = re.sub(r'第\s*\d+\s*页', '', text)
                    text = re.sub(r'[Pp]age\s*\d+', '', text)
                    text = re.sub(r'-\s*\d+\s*-', '', text)
                    text = re.sub(r'\d+\s*/\s*\d+', '', text)
                    # 移除连续的空行
                    text = re.sub(r'\n{3,}', '\n\n', text)
                    
                    if text.strip():
                        page_content.append(text)
                
                # 合并内容: 文本 + 表格
                # 注意: 理想情况是将表格插回原文位置，pdfplumber 可以做到但代码量大
                # 这里采用 "文本在前，表格在后" 的策略，保证数据不丢失
                page_str = "\n".join(page_content)
                if table_texts:
                    page_str += "\n".join(table_texts)
                
                full_text_pages.append(page_str)
                
        return full_text_pages

    def _parse_excel_semantic(self, file_path: str, ext: str) -> List[str]:
        """
        [借鉴 RAGFlow - excel_parser.py]
        策略: 将每一行序列化为 "Key: Value" 形式。
        这对 Text-to-SQL 或基于数据的问答至关重要，因为普通的文本切分会把表头和数值切开。
        """
        docs = []
        pd = import_optional(
            "pandas",
            feature="Excel and CSV parsing",
            extra="doc-excel",
        )
        if ext == ".csv":
            df = pd.read_csv(file_path)
        else:
            import_optional(
                "openpyxl",
                feature="Excel parsing",
                extra="doc-excel",
            )
            # 仅读取第一个 sheet，或者遍历所有 sheets
            dfs = pd.read_excel(file_path, sheet_name=None)
            # 展平所有 sheet
            df = pd.concat(dfs.values(), ignore_index=True)

        # 数据清洗
        df = df.fillna("")
            
        # 序列化逻辑，参考 excel_parser.py 的 __call__ 方法
        # 格式: "列名1: 值1; 列名2: 值2..."
        text_rows = []
        columns = df.columns.tolist()
            
        for _, row in df.iterrows():
            row_parts = []
            for col in columns:
                val = str(row[col]).strip()
                if val:
                    row_parts.append(f"{col}: {val}")
            if row_parts:
                text_rows.append("; ".join(row_parts))
            
        # Excel 数据通常密集，每 X 行作为一个 chunk，避免 token 溢出
        batch_size = 20 # 假设每行 50 tokens，20 行约 1000 tokens
        for i in range(0, len(text_rows), batch_size):
            batch = text_rows[i:i+batch_size]
            docs.append("\n".join(batch))

        return docs

    def _parse_converted_office(self, file_path: str, target_ext: str) -> List[str]:
        """把旧版 Office 文件转成 Open XML 后交给现有解析器。"""
        with tempfile.TemporaryDirectory(prefix="aigility-office-") as out_dir:
            converted = convert_legacy_office(file_path, target_ext, out_dir)
            if target_ext == ".docx":
                return self._parse_docx_struct(converted)
            if target_ext == ".pptx":
                return self._parse_pptx_struct(converted)
            return self._parse_excel_semantic(converted, target_ext)

    def _parse_docx_struct(self, file_path: str) -> List[str]:
        """
        [借鉴 RAGFlow - docx_parser.py]
        策略: 区分段落和表格。
        docx_parser.py 会尝试提取表格并线性化。
        """
        docx = import_optional(
            "docx",
            feature="Word document parsing",
            extra="doc-word",
            dependency="python-docx",
        )
        doc = docx.Document(file_path)
        full_text = []
        
        # python-docx 的 iter_block_items 逻辑需要自行实现来保持顺序
        # 这里简化：按 document.element.body 顺序遍历
        
        def iter_block_items(parent):
            from docx.document import Document
            from docx.oxml.table import CT_Tbl
            from docx.oxml.text.paragraph import CT_P
            from docx.table import _Cell, Table
            from docx.text.paragraph import Paragraph

            if isinstance(parent, _Cell):
                # 对于单元格，获取其底层的XML元素
                parent_elm = parent._tc
            else:
                # 对于文档主体，获取其底层XML元素
                # 🔧 修复：在新版python-docx (1.1.2)中，_Body没有element属性，需要使用_element
                parent_elm = parent._body._element if hasattr(parent._body, '_element') else parent._body

            for child in parent_elm.iterchildren():
                if isinstance(child, CT_P):
                    yield Paragraph(child, parent)
                elif isinstance(child, CT_Tbl):
                    yield Table(child, parent)

        for block in iter_block_items(doc):
            # 处理文本段落
            if 'Paragraph' in str(type(block)):
                text = block.text.strip()
                if text:
                    # 优先检测 Word 标题样式，其次基于文本模式识别标题
                    heading_level = self._get_docx_heading_level(block)
                    if not heading_level:
                        heading_level = self._detect_heading_by_text(text)
                    if heading_level:
                        full_text.append(f"{'#' * heading_level} {text}")
                    else:
                        full_text.append(text)
            
            # 处理表格 [关键优化]
            elif 'Table' in str(type(block)):
                # 将表格转为 Markdown 或 线性KV对
                # 这里选择 Markdown，因为 LLM 对 Markdown 表格理解很好
                rows_data = []
                for row in block.rows:
                    cell_data = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    rows_data.append(cell_data)
                
                if rows_data:
                    try:
                        # 假设第一行是表头
                        header = rows_data[0]
                        data_rows = rows_data[1:]
                        # 手动生成标准 Markdown 表格（不依赖 tabulate）
                        header_line = "| " + " | ".join(header) + " |"
                        separator = "| " + " | ".join(["---"] * len(header)) + " |"
                        data_lines = ["| " + " | ".join(row) + " |" for row in data_rows]
                        md_table = "\n".join([header_line, separator] + data_lines)
                        full_text.append(f"\n{md_table}\n")
                    except Exception:
                        # 如果表格不规范，退化为文本拼接
                        text_table = "\n".join([" | ".join(row) for row in rows_data])
                        full_text.append(f"\n{text_table}\n")

        return ["\n".join(full_text)]

    def _get_docx_heading_level(self, paragraph) -> Optional[int]:
        """
        检测 Word 段落是否为标题样式，返回标题级别

        Args:
            paragraph: python-docx 的 Paragraph 对象

        Returns:
            标题级别 (1-6)，如果不是标题则返回 None
        """
        try:
            style_name = paragraph.style.name.lower() if paragraph.style else ""

            # 直接匹配 "Heading 1" 到 "Heading 6" 样式
            if "heading" in style_name:
                match = re.search(r'heading\s*(\d)', style_name)
                if match:
                    return int(match.group(1))

            # 检查大纲级别 (OutlineLevel)
            pPr = paragraph._p.pPr
            if pPr is not None:
                outlineLvl = pPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}outlineLvl')
                if outlineLvl is not None:
                    level = int(outlineLvl.get('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val', '9'))
                    if level < 9:  # 0-8 是有效标题级别
                        return level + 1  # outlineLvl 从 0 开始，标题从 # 开始

            return None
        except Exception:
            return None

    def _detect_heading_by_text(self, text: str) -> Optional[int]:
        """
        基于文本模式识别标题（中英文混合文档）

        Args:
            text: 段落文本

        Returns:
            标题级别 (1-6)，如果不是标题则返回 None
        """
        # 中文数字标题：一、二、三... 十一、十二...
        if re.match(r'^[一二三四五六七八九十]+[、.]', text):
            return 1

        # 数字编号标题：1.1, 7.1, 10.2, 11.2...
        if re.match(r'^\d+\.\d+[\s\.]', text):
            return 2

        # 单层数字标题：1、2、3... 或 1. 2. 3...
        if re.match(r'^\d+[、.]', text):
            return 1

        # 带括号的标题：（一）（二）
        if re.match(r'^[（(][一二三四五六七八九十]+[）)]', text):
            return 2

        return None

    def _parse_txt(self, file_path: str) -> List[str]:
        with open(file_path, 'r', encoding='utf-8') as f:
            return [f.read()]

    def _parse_pptx_struct(self, file_path: str) -> List[str]:
        """按幻灯片读取文字、表格和讲者备注。图片里的字不识别。"""
        pptx = import_optional(
            "pptx",
            feature="PowerPoint parsing",
            extra="doc-ppt",
            dependency="python-pptx",
        )
        presentation = pptx.Presentation(file_path)
        pages: List[str] = []
        for index, slide in enumerate(presentation.slides, start=1):
            blocks = self._pptx_shape_blocks(slide.shapes)
            notes = ""
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = (slide.notes_slide.notes_text_frame.text or "").strip()
            if notes:
                blocks.append(f"备注：{notes}")
            body = "\n".join(part for part in blocks if part.strip())
            if not body.strip():
                continue
            pages.append(f"## 第 {index} 页\n{body}")
        return pages

    def _pptx_shape_blocks(self, shapes) -> List[str]:
        ordered = sorted(shapes, key=lambda shape: (int(getattr(shape, "top", 0) or 0), int(getattr(shape, "left", 0) or 0)))
        blocks: List[str] = []
        for shape in ordered:
            if getattr(shape, "shape_type", None) is not None and int(shape.shape_type) == 6 and hasattr(shape, "shapes"):
                blocks.extend(self._pptx_shape_blocks(shape.shapes))
                continue
            if getattr(shape, "has_table", False):
                rows = []
                for row in shape.table.rows:
                    cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    rows.append("| " + " | ".join(cells) + " |")
                if rows:
                    blocks.append("\n".join(rows))
                continue
            if getattr(shape, "has_text_frame", False):
                lines = [paragraph.text.strip() for paragraph in shape.text_frame.paragraphs]
                text = "\n".join(line for line in lines if line)
                if text:
                    blocks.append(text)
        return blocks

    def _ocr_pdf_page(self, page) -> str:
        """没有文字层的 PDF 页才渲染成图片再识别。"""
        image = page.to_image(resolution=150).original
        array = image if not hasattr(image, "convert") else __import__("numpy").asarray(image.convert("RGB"))
        engine = self._paddle_ocr_engine()
        result = engine.ocr(array, cls=True)
        lines: List[str] = []
        for block in result or []:
            for item in block or []:
                if not item or len(item) < 2 or not item[1]:
                    continue
                text = str(item[1][0]).strip()
                confidence = float(item[1][1]) if len(item[1]) > 1 else 1.0
                if text and confidence >= 0.3:
                    lines.append(text)
        return "\n".join(lines)

    def _paddle_ocr_engine(self):
        if getattr(self, "_paddle_ocr", None) is not None:
            return self._paddle_ocr
        paddleocr = import_optional(
            "paddleocr",
            feature="scanned PDF OCR",
            extra="doc-ppt",
            dependency="paddleocr",
        )
        # 2.10 在 utility.py 里写死 switch_ir_optim(True)。无 AVX-512 的 CPU 会在 SelfAttentionFusePass 收到非法指令并退出进程。
        _force_cpu_inference_safe()
        self._paddle_ocr = paddleocr.PaddleOCR(
            use_angle_cls=True,
            lang="ch",
            show_log=False,
            use_gpu=False,
            enable_mkldnn=False,
        )
        return self._paddle_ocr

    @staticmethod
    def _page_spans(pages: List[str]) -> List[tuple]:
        """每一页在合并正文中的起止位置。页与页之间隔两个换行。"""
        spans = []
        cursor = 0
        for index, page in enumerate(pages, start=1):
            spans.append((index, cursor, cursor + len(page)))
            cursor += len(page) + 2
        return spans

    @staticmethod
    def _assign_page_metadata(chunks: List[Document], merged: str, spans: List[tuple]) -> None:
        """按切片在合并正文中的位置回填 page 和 page_end。"""
        for chunk in chunks:
            snippet = chunk.page_content.strip()
            start = merged.find(snippet) if snippet else -1
            if start < 0 or not spans:
                page = spans[0][0] if spans else 1
                chunk.metadata["page"] = page
                chunk.metadata["page_end"] = page
                continue
            end = start + max(len(snippet), 1)
            covered = [page for page, page_start, page_end in spans if page_end > start and page_start < end]
            chunk.metadata["page"] = covered[0] if covered else spans[0][0]
            chunk.metadata["page_end"] = covered[-1] if covered else chunk.metadata["page"]

    def process_documents(self, file_path: str) -> List[Document]:
        """完整流程：加载 -> 合并 -> 清洗 -> 切分 -> 标签"""
        # 1. 智能加载 (替代原来的 load_file)
        raw_docs = self.load_file(file_path)
        
        if not raw_docs:
            return []
        
        # 2. 【关键修复】合并所有页面/段落为一个完整文档
        # 这样切分器的 overlap 才能正常工作（跨页 overlap）
        file_name = raw_docs[0].metadata.get("file_name", "unknown")
        file_type = raw_docs[0].metadata.get("file_type", "unknown")
        
        parts = [doc.page_content for doc in raw_docs]
        merged_text = "\n\n".join(parts)
        page_spans = self._page_spans(parts)
        merged_doc = Document(
            page_content=merged_text,
            metadata={
                "file_path": file_path,
                "file_name": file_name,
                "file_type": file_type,
                "total_pages": len(raw_docs)
            }
        )
        
        # 3. 文本清洗 (保留 Markdown 表格结构)
        cleaned_docs = self._clean_docs_light([merged_doc])
        
        # 4. 切分 (默认使用 AST 切分器，保持标题-内容关联)
        if self.config.enable_small2big:
            logging.info(
                "切分配置: parent_chunk_size=%s chunk_overlap=%s "
                "child_chunk_size=%s child_chunk_overlap=%s",
                self.config.parent_chunk_size,
                self.config.chunk_overlap,
                self.config.child_chunk_size,
                self.config.child_chunk_overlap,
            )
        else:
            logging.info(
                "切分配置: chunk_size=%s chunk_overlap=%s",
                self.config.chunk_size,
                self.config.chunk_overlap,
            )

        ast_splitter = self._get_ast_splitter()
        if ast_splitter is not None:
            if self.config.enable_small2big:
                split_docs = ast_splitter.split_documents_small2big(cleaned_docs)
            else:
                split_docs = ast_splitter.split_documents(cleaned_docs)
        else:
            split_docs = self.splitter.split_documents(cleaned_docs)
        
        # 【调试】打印前几个 chunk 的首尾内容，验证 overlap
        if len(split_docs) >= 2:
            logging.info(f"📝 调试 - Chunk 0 末尾 50 字符: ...{split_docs[0].page_content[-50:]}")
            logging.info(f"📝 调试 - Chunk 1 开头 50 字符: {split_docs[1].page_content[:50]}...")
        
        # 5. 补充元数据（chunk 索引）
        for i, doc in enumerate(split_docs):
            doc.metadata["chunk_index"] = i
        
        # 6. 去重
        file_key = md5(file_path.encode("utf-8")).hexdigest()
        unique_docs = self._remove_duplicate(split_docs, file_key)
        self._assign_page_metadata(unique_docs, merged_text, page_spans)
        
        logging.info(f"📊 文档处理完成: {len(raw_docs)} 页 -> {len(unique_docs)} 个 chunks")
        
        return unique_docs

    def _clean_docs_light(self, docs: List[Document]) -> List[Document]:
        """轻量清洗，保留 Markdown 结构字符"""
        for doc in docs:
            text = doc.page_content
            # 仅移除不可见字符，保留表格符号 | -
            text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
            # 修复 Markdown 标题格式: "#标题" -> "# 标题" (确保 # 后有空格)
            text = re.sub(r'^(#{1,6})([^\s#])', r'\1 \2', text, flags=re.MULTILINE)
            doc.page_content = text.strip()
        return docs

    def _remove_duplicate(self, docs: List[Document], file_key: str) -> List[Document]:
        """去重逻辑 (保持不变)"""
        if not self.config.enable_duplicate_removal:
            return docs
        
        if file_key not in self.duplicate_cache:
            self.duplicate_cache[file_key] = set()
        
        unique_docs = []
        for doc in docs:
            # 使用内容 hash 去重
            text_hash = md5(doc.page_content.encode("utf-8")).hexdigest()
            if text_hash not in self.duplicate_cache[file_key]:
                self.duplicate_cache[file_key].add(text_hash)
                unique_docs.append(doc)
        
        return unique_docs

__all__ = ["IngestionManager"]
