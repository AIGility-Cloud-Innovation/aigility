# rag_service.py
# [服务层] 对外暴露的统一入口 (RAGService)

import os
import shutil
import hashlib
import logging
import threading
from functools import lru_cache
from datetime import datetime, timezone
from typing import Callable, Optional, Dict, List, Any, Tuple
from collections import OrderedDict, defaultdict

from .usage_tracking import UsageStats, TokenUsage, SearchResult, AddFileResult
from .embeddings.wrapper import EmbeddingWrapper

from .config import RAGConfig
from .embeddings.factory import EmbeddingFactory
from .vector_stores.factory import VectorStoreFactory
from .ingestion import IngestionManager
from .rerank.factory import RerankFactory


def _load_dotenv_for_rag_service() -> None:
    """Load the caller's .env file only at the explicit service-use boundary."""
    from dotenv import find_dotenv, load_dotenv

    dotenv_path = find_dotenv(usecwd=True)
    if dotenv_path:
        load_dotenv(dotenv_path=dotenv_path, override=False)


@lru_cache(maxsize=1)
def _load_nlp_tools():
    """Load optional keyword-extraction enhancements on first use."""
    try:
        import jieba
        from sklearn.feature_extraction.text import TfidfVectorizer
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        requested_modules = {
            "jieba",
            "sklearn",
            "sklearn.feature_extraction",
            "sklearn.feature_extraction.text",
        }
        if missing not in requested_modules:
            raise
        return None
    return jieba, TfidfVectorizer


@lru_cache(maxsize=1)
def _load_rank_bm25():
    """Load the optional BM25 accelerator on first use."""
    try:
        from rank_bm25 import BM25Okapi
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing != "rank_bm25":
            raise
        return None
    return BM25Okapi


def _normalize_filter_keys(filter: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """过滤键归一化: 'metadata.user_id' → 'user_id'。

    对外 API 与 PayloadIndexConfig 一致，使用 payload 路径风格（metadata.user_id）；
    但 langchain 向量库的 dict filter 键相对 payload.metadata（内部自动补
    metadata. 前缀），BM25 文档 metadata 也是顶层键，统一在此剥掉前缀。
    """
    if not filter:
        return filter
    prefix = "metadata."
    return {key[len(prefix):] if key.startswith(prefix) else key: value
            for key, value in filter.items()}


def _matches_metadata_filter(metadata: Dict[str, Any], filter: Dict[str, Any]) -> bool:
    """文档 metadata 是否匹配归一化后的过滤字典（全部键相等才算匹配）"""
    for key, expected in filter.items():
        if metadata.get(key) != expected:
            return False
    return True


def _payload_field_key(key: str) -> str:
    """归一化键 user_id → Qdrant payload 路径 metadata.user_id。已带前缀的不再叠加。"""
    if key.startswith("metadata."):
        return key
    return f"metadata.{key}"


def _scope_field_conditions(scope_filter: Optional[Dict[str, Any]]):
    """把租户范围转成 Qdrant 条件。键可以是 user_id 或 metadata.user_id。"""
    from qdrant_client.models import FieldCondition, MatchValue

    normalized = _normalize_filter_keys(scope_filter) or {}
    conditions = []
    for key, value in normalized.items():
        if value is None:
            continue
        conditions.append(
            FieldCondition(key=_payload_field_key(key), match=MatchValue(value=value))
        )
    return conditions


def _apply_scope_identity(metadata: Dict[str, Any], scope_filter: Optional[Dict[str, Any]]) -> None:
    """租户范围最后写入，调用方 metadata 里的同名字段不能盖过它。"""
    normalized = _normalize_filter_keys(scope_filter) or {}
    for key, value in normalized.items():
        if value is not None:
            metadata[key] = value


def _bm25_bucket_key(normalized_filter: Dict[str, Any]) -> Tuple[Tuple[str, str], ...]:
    """租户桶的稳定键。值转成字符串，避免不可哈希类型进不了字典。"""
    return tuple(sorted(
        (str(key), "" if value is None else str(value))
        for key, value in normalized_filter.items()
    ))


SCROLL_PAGE_SIZE = 256
BM25_BUCKET_LIMIT = 8


class QdrantScrollError(RuntimeError):
    """scroll 游标没有前进，已取到的记录不能当成全集。"""


def scroll_all_points(
    client: Any,
    collection_name: str,
    scroll_filter: Optional[Any] = None,
    page_size: int = SCROLL_PAGE_SIZE,
) -> List[Any]:
    """按 Qdrant 游标翻完匹配的 points。偏移不前进时抛错，不返回残缺列表。"""
    points: List[Any] = []
    offset = None
    pages = 0
    while True:
        batch, next_offset = client.scroll(
            collection_name=collection_name,
            scroll_filter=scroll_filter,
            limit=page_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        pages += 1
        if batch:
            points.extend(batch)
        if next_offset is None:
            break
        if next_offset == offset:
            raise QdrantScrollError(
                f"Qdrant scroll 偏移未前进: collection={collection_name} offset={offset!r}"
            )
        offset = next_offset
    logging.info(
        "Qdrant scroll 完成: collection=%s pages=%s points=%s",
        collection_name,
        pages,
        len(points),
    )
    return points


class RAGService:
    """RAG 服务主类，提供文档入库和检索能力"""
    
    def __init__(self, config: Optional[RAGConfig] = None):
        """
        初始化 RAG 服务
        Args:
            config: RAG 配置对象。如果不传，使用默认配置。
        """
        _load_dotenv_for_rag_service()
        self.config = config or RAGConfig()
        self._enabled = False  # RAG 是否启用 (provider 未配置时为 False)

        logging.info(f"🔧 Initializing RAG with: Embedding={self.config.embedding.provider}, Store={self.config.vector_store.provider}")

        # 1. 初始化 Embedding 模型 (provider='none' 时 RAG 不启用, 不下载模型)
        try:
            raw_embedding = EmbeddingFactory.get_embedding_model(self.config.embedding)
        except ValueError as e:
            self._enabled = False
            self.embedding_model = None
            self._embedding_wrapper = None
            self.vector_store = None
            self.ingestion = None
            logging.warning(f"⚠️ RAG 未启用: {e}")
            return
        self._enabled = True
        self.embedding_model = raw_embedding
        self._embedding_wrapper = EmbeddingWrapper(raw_embedding)

        # 2. 初始化 Vector Store (注入 wrapper 以追踪 usage)
        self.vector_store = VectorStoreFactory.get_vector_store(
            self.config.vector_store,
            self._embedding_wrapper
        )

        # 2.1 确保 Payload Index 已建立（仅 Qdrant）
        if self.config.vector_store.provider == "qdrant":
            try:
                from .vector_stores.qdrant import QdrantAdapter
                QdrantAdapter.ensure_payload_indexes(
                    self.vector_store.client,
                    self.config.vector_store
                )
            except Exception as e:
                logging.warning(f"⚠️ Payload Index 初始化失败: {e}")
        
        # 3. 初始化数据处理模块 (核心解析逻辑在此)
        self.ingestion = IngestionManager(self.config.ingestion)

        # 4. 文档元信息存储 (内存缓存，生产环境建议持久化到 SQLite/MySQL)
        self.doc_meta_info: Dict[str, dict] = {}
        self.global_doc_keywords: List[str] = []

        # 5. BM25 混合检索（延迟初始化）
        # 无 filter 的整库索引只给旧的 per-kb collection。有 filter 时按知识库分桶。
        self._bm25_corpus = []  # BM25 语料库
        self._bm25_doc_mapping = {}  # 文档映射
        self._bm25_index = None  # BM25 索引
        self._bm25_built = False  # 索引是否已构建
        self._bm25_buckets: "OrderedDict[Tuple[Tuple[str, str], ...], dict]" = OrderedDict()
        self._bm25_lock = threading.RLock()

        # 6. Rerank 重排序（可选）
        self._reranker = None
        if self.config.rerank.enabled:
            self._reranker = RerankFactory.get_reranker(self.config.rerank)
            logging.info(f"✅ Rerank 已启用: {self.config.rerank.provider}/{self.config.rerank.model_name}")

        # 7. Usage 追踪
        self._total_usage = UsageStats()
        self._usage_callbacks: List[Callable[[UsageStats], None]] = []

    @property
    def usage(self) -> UsageStats:
        """累计 token 用量"""
        return self._total_usage

    def on_usage(self, callback: Callable[[UsageStats], None]):
        """注册 usage 回调，每次 API 调用后触发"""
        self._usage_callbacks.append(callback)

    def reset_usage(self):
        """重置累计用量"""
        self._total_usage = UsageStats()

    def _notify_usage(self, usage: UsageStats):
        for cb in self._usage_callbacks:
            try:
                cb(usage)
            except Exception as e:
                logging.warning(f"⚠️ Usage callback error: {e}")

    def _generate_meta_from_chunks(self, chunks: List, doc_name: str) -> dict:
        """
        基于处理好的 Chunks 反向生成文档元信息
        优势：Chunks 已经包含了清洗后的表格 Markdown 和 Excel 键值对，关键词提取更准确。
        """
        if not chunks:
            return {}

        # 聚合前 N 个 Chunk 的内容作为摘要依据 (避免全文拼接太长)
        # 假设前 5000 个字符包含核心信息
        combined_text = "\n".join([c.page_content for c in chunks[:10]])
        
        # 生成摘要 (简单截取)
        doc_summary = combined_text[:300].replace("\n", " ").strip() + "..."

        # 生成关键词
        doc_keywords = []
        nlp_tools = _load_nlp_tools()
        if nlp_tools is not None:
            try:
                jieba, TfidfVectorizer = nlp_tools
                # 简单清洗
                clean_text = combined_text.replace("\n", " ").replace("|", " ").replace("-", " ")
                word_list = jieba.lcut(clean_text)
                seg_text = " ".join([w for w in word_list if len(w) > 1]) # 过滤单字
                
                if seg_text.strip():
                    tfidf = TfidfVectorizer(max_features=10, stop_words=None)
                    tfidf.fit_transform([seg_text])
                    doc_keywords = tfidf.get_feature_names_out().tolist()
            except Exception as e:
                logging.warning(f"⚠️ 提取 {doc_name} 关键词失败: {e}，使用文件名作为关键词")
                doc_keywords = self._fallback_keywords(doc_name)
        else:
            doc_keywords = self._fallback_keywords(doc_name)

        # 构造元数据对象
        doc_meta = {
            "name": doc_name,
            "keywords": doc_keywords,
            "summary": doc_summary,
            "chunk_count": len(chunks)
        }
        
        # 更新全局索引
        self.doc_meta_info[doc_name] = doc_meta
        self.global_doc_keywords.extend(doc_keywords)
        # 去重并保持列表大小适中
        self.global_doc_keywords = list(set(self.global_doc_keywords))[-500:]

        return doc_meta

    def _fallback_keywords(self, doc_name: str) -> List[str]:
        """兜底关键词提取策略"""
        base_name = os.path.splitext(doc_name)[0]
        # 用下划线或空格分割文件名
        import re
        return [w for w in re.split(r"[_ -]", base_name) if w.strip()]

    def _boost_keyword_matches(self, query: str, docs: List, top_k: int) -> List:
        """
        关键词增强：提升包含精确关键词的文档的排名

        Args:
            query: 查询文本
            docs: 候选文档列表
            top_k: 返回数量

        Returns:
            重新排序后的文档列表
        """
        import re

        # 提取查询中的关键词和短语
        keywords = set()
        phrases = []

        # 分词并过滤停用词
        for word in query.split():
            if len(word) > 1 and word not in {'的', '了', '是', '在', '和', '与', '或', '|||'}:
                keywords.add(word)

        # 提取2-3个词的短语组合
        words_list = [w for w in query.split() if len(w) > 1 and w not in {'的', '了', '是', '在', '和', '与', '或', '|||'}]
        if len(words_list) >= 2:
            # 2词短语
            for i in range(len(words_list) - 1):
                phrases.append(f"{words_list[i]}{words_list[i+1]}")  # 无空格
                phrases.append(f"{words_list[i]} {words_list[i+1]}")  # 有空格
        if len(words_list) >= 3:
            # 3词短语
            for i in range(len(words_list) - 2):
                phrases.append(f"{words_list[i]}{words_list[i+1]}{words_list[i+2]}")
                phrases.append(f"{words_list[i]} {words_list[i+1]} {words_list[i+2]}")

        if not keywords and not phrases:
            return docs[:top_k]

        # 计算每个文档的关键词匹配分数
        scored_docs = []
        for doc in docs:
            content = doc.page_content.lower()
            score = 0

            # 1. 完整短语匹配（最高优先级）
            for phrase in phrases:
                phrase_lower = phrase.lower()
                if phrase_lower in content:
                    score += 200  # 短语匹配给高分

            # 2. 关键词匹配
            for kw in keywords:
                kw_lower = kw.lower()
                if kw_lower in content:
                    # 关键词出现次数
                    count = content.count(kw_lower)
                    score += count * 50  # 每次出现加50分

                    # 如果是完整词匹配（前后有边界），额外加分
                    if re.search(r'\b' + re.escape(kw_lower) + r'\b', content):
                        score += 30

            # 保存分数
            if score > 0:
                scored_docs.append((doc, score))
            else:
                scored_docs.append((doc, 0))

        # 按分数排序（分数高的在前）
        scored_docs.sort(key=lambda x: x[1], reverse=True)

        # 返回前 top_k 个文档
        return [doc for doc, score in scored_docs[:top_k]]

    def add_file(
        self,
        file_path: str,
        auto_build_bm25: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
        scope_filter: Optional[Dict[str, Any]] = None,
        chunk_id_prefix: Optional[str] = None,
        ocr_scanned_pages: bool = False,
    ) -> AddFileResult:
            """
            加载文件 -> 智能解析 -> 注入上下文元数据 -> 存入向量库

            Args:
                file_path: 文件路径
                auto_build_bm25: 是否自动构建BM25索引（默认True）
                                 批量添加文件时建议设为False，最后统一调用build_bm25_index()
                metadata: 调用方附加字段，先写入每个切片。
                scope_filter: 查重、恢复、改名使用的租户范围，如
                    {"metadata.user_id": ..., "metadata.kb_id": ...}。
                    传入后只在该范围内认同一份内容；写入时这些字段最后落盘。

            Returns:
                AddFileResult 对象，包含：
                - file_hash: 基于文件内容的MD5哈希（用于删除操作）
                - file_name: 文件名（用于删除操作）
                - usage: 本次操作的 token 用量（embedding tokens）

            注意：
                - 返回的 file_hash 可用于后续的 delete_document 和 restore_document 操作
                - 相同内容的文件会有相同的 file_hash
                - 全局集合删除时要同时传入租户 filter，避免相同 file_hash 改到其他知识库
                - 批量添加文件时建议设置 auto_build_bm25=False，最后手动调用 build_bm25_index(force_rebuild=True)
            """
            try:
                if not isinstance(file_path, str): raise TypeError(f"file_path must be str")
                file_path = os.path.abspath(file_path)
                if not os.path.exists(file_path): raise FileNotFoundError(f"文件不存在: {file_path}")

                doc_name = os.path.basename(file_path)
                with open(file_path, "rb") as f:
                    file_hash = hashlib.md5(f.read()).hexdigest()

                # 检查是否存在相同 file_hash 的文件（包括已删除的）
                # 如果存在，恢复并更新元数据；否则添加新文件
                existing_with_same_hash = None
                qdrant_lookup_done = False

                # 使用Qdrant client直接查询（更可靠）
                if self.config.vector_store.provider == "qdrant":
                    try:
                        from qdrant_client.models import Filter, FieldCondition, MatchValue

                        client = self.vector_store.client
                        collection_name = self.vector_store.collection_name

                        hash_condition = FieldCondition(
                            key="metadata.file_hash",
                            match=MatchValue(value=file_hash),
                        )
                        points, _ = client.scroll(
                            collection_name=collection_name,
                            scroll_filter=Filter(
                                must=[hash_condition, *_scope_field_conditions(scope_filter)]
                            ),
                            limit=1,
                            with_payload=True
                        )

                        if points:
                            # 转换为get方法返回的格式
                            existing_with_same_hash = {
                                "ids": [p.id for p in points],
                                "metadatas": [p.payload.get("metadata", {}) for p in points]
                            }
                            logging.info(f"🔍 检测到相同file_hash的文件: {file_hash}")
                        qdrant_lookup_done = True

                    except Exception as e:
                        logging.warning(f"⚠️ 查询file_hash失败: {e}，使用原有方法")

                # Qdrant 查空就表示这个范围内没有同内容文件，不再走不带范围的后备查询。
                if not qdrant_lookup_done and not existing_with_same_hash and hasattr(self.vector_store, "get"):
                    vector_store_type = self.config.vector_store.provider

                    where = {"file_hash": file_hash}
                    where.update(_normalize_filter_keys(scope_filter) or {})
                    if vector_store_type == "chroma":
                        existing_with_same_hash = self.vector_store.get(
                            where=where,
                            limit=1
                        )
                    else:
                        existing_with_same_hash = self.vector_store.get(
                            where=where,
                            limit=1
                        )

                # 如果找到相同 file_hash 的文件（无论是否已删除）
                if existing_with_same_hash and existing_with_same_hash.get("ids"):
                    # 检查文件是否已删除
                    is_deleted = False
                    if existing_with_same_hash.get("metadatas"):
                        first_metadata = existing_with_same_hash["metadatas"][0]
                        # 对于 Qdrant，元数据可能嵌套在 payload 中
                        if isinstance(first_metadata, dict):
                            is_deleted = first_metadata.get("is_deleted", False)

                    if is_deleted:
                        # 文件已删除：恢复文件并更新文件名
                        logging.info(f"♻️ 检测到相同内容的已删除文件，恢复中: {doc_name} (hash: {file_hash[:16]}...)")
                        success = self.restore_document(
                            file_hash=file_hash,
                            filter=scope_filter,
                        )

                        if success:
                            # 更新文件名为新上传的文件名
                            logging.info(f"📝 更新文件名: {doc_name}")
                            try:
                                self._update_chunks_metadata(
                                    filter_dict={"file_hash": file_hash},
                                    updates={"file_name": doc_name, "source_file": doc_name},
                                    tenant_filter=scope_filter,
                                )
                            except Exception as e:
                                logging.warning(f"⚠️ 更新文件名失败: {e}")

                            logging.info(f"✅ 文件恢复成功，跳过重复添加")
                            return AddFileResult(
                                file_hash=file_hash,
                                file_name=doc_name,
                            )
                        else:
                            logging.warning(f"⚠️ 恢复文件失败，将作为新文件添加: {doc_name}")
                    else:
                        # 文件未删除：仅更新文件名（如果不同）
                        logging.info(f"✅ 文件已存在且未被删除: {doc_name} (hash: {file_hash[:16]}...)")
                        logging.info(f"ℹ️  跳过重复添加， chunks已存在于数据库中")
                        return AddFileResult(
                            file_hash=file_hash,
                            file_name=doc_name,
                        )

                logging.info(f"📄 Processing file: {doc_name}")
                self.ingestion.ocr_scanned_pages = bool(ocr_scanned_pages)
                chunks = self.ingestion.process_documents(file_path)

                if not chunks:
                    return AddFileResult(
                        file_hash=file_hash,
                        file_name=doc_name,
                    )

                # ========================================================
                # 注入元数据 + 上下文扩展
                # ========================================================
                total_chunks = len(chunks)
                created_at = datetime.now(timezone.utc).isoformat()
                id_prefix = chunk_id_prefix or file_hash

                # 单全局 collection 方案：注入租户身份字段到 chunk.metadata
                # （落库后即 payload.metadata.{key}，配合 search(filter=...) 做隔离检索）
                if metadata:
                    for _chunk in chunks:
                        for _k, _v in metadata.items():
                            if _v is not None:
                                _chunk.metadata[_k] = _v

                if self.config.ingestion.enable_small2big:
                    # Small2Big: parent_text 已由 splitter 注入 metadata
                    # 这里只需要注入 file_hash 相关的元数据和 parent_chunk_id
                    for i, chunk in enumerate(chunks):
                        chunk.metadata["file_hash"] = file_hash
                        chunk.metadata["file_name"] = doc_name
                        chunk.metadata["source_file"] = doc_name
                        chunk.metadata["chunk_id"] = f"{id_prefix}_c{i:04d}"
                        chunk.metadata["chunk_index"] = i
                        chunk.metadata["total_chunks"] = total_chunks
                        chunk.metadata["is_deleted"] = False
                        chunk.metadata["created_at"] = created_at
                        # 注入真实的 parent_chunk_id（splitter 不知道 file_hash）
                        parent_idx = chunk.metadata.get("parent_index", 0)
                        chunk.metadata["parent_chunk_id"] = f"{id_prefix}_p{parent_idx:04d}"
                else:
                    # Legacy: 注入 prev/next buffer
                    CONTEXT_BUFFER_SIZE = 250
                    for i, chunk in enumerate(chunks):
                        chunk.metadata["file_hash"] = file_hash
                        chunk.metadata["file_name"] = doc_name
                        chunk.metadata["source_file"] = doc_name
                        chunk.metadata["chunk_id"] = f"{id_prefix}_c{i:04d}"
                        chunk.metadata["chunk_index"] = i
                        chunk.metadata["total_chunks"] = total_chunks
                        chunk.metadata["is_deleted"] = False
                        chunk.metadata["created_at"] = created_at

                        if i > 0:
                            prev_text = chunks[i-1].page_content
                            chunk.metadata["prev_buffer"] = prev_text[-CONTEXT_BUFFER_SIZE:]
                        else:
                            chunk.metadata["prev_buffer"] = ""

                        if i < total_chunks - 1:
                            next_text = chunks[i+1].page_content
                            chunk.metadata["next_buffer"] = next_text[:CONTEXT_BUFFER_SIZE]
                        else:
                            chunk.metadata["next_buffer"] = ""

                for chunk in chunks:
                    _apply_scope_identity(chunk.metadata, scope_filter)

                doc_meta = self._generate_meta_from_chunks(chunks, doc_name)

                # 预计算 embeddings 并追踪 usage，然后通过 context manager 防止向量库重复 embedding
                texts = [chunk.page_content for chunk in chunks]
                precomputed_embeddings = self._embedding_wrapper.embed_documents(texts)
                add_usage = UsageStats(
                    embedding=self._embedding_wrapper.last_usage or TokenUsage()
                )
                self._embedding_wrapper.reset_usage()

                with self._embedding_wrapper.use_precomputed(texts, precomputed_embeddings):
                    self.vector_store.add_documents(chunks)

                if self.config.ingestion.enable_small2big:
                    logging.info(f"✅ 已添加 {len(chunks)} 个切片 (Small2Big: parent→child)")
                else:
                    logging.info(f"✅ 已添加 {len(chunks)} 个切片 (带上下文缓冲)")

                # 上传后只作废该知识库的桶，下次检索再按当前数据重建。
                # 无租户字段时无法定位桶，丢掉本服务上的全部索引。
                if auto_build_bm25:
                    try:
                        scope_identity = _normalize_filter_keys(scope_filter) or {}
                        tenant_user = scope_identity.get("user_id") or (metadata or {}).get("user_id")
                        tenant_kb = scope_identity.get("kb_id") or (metadata or {}).get("kb_id")
                        if tenant_user and tenant_kb:
                            self._invalidate_bm25({
                                "user_id": tenant_user,
                                "kb_id": tenant_kb,
                            })
                        else:
                            self._invalidate_bm25()
                        logging.info("🔄 BM25索引已作废，将在下次检索时重建")
                    except Exception as e:
                        logging.warning(f"⚠️ BM25索引作废失败: {e}")

                self._total_usage += add_usage
                self._notify_usage(add_usage)

                return AddFileResult(
                    file_hash=file_hash,
                    file_name=doc_name,
                    usage=add_usage,
                )

            except Exception as e:
                logging.error(f"❌ Error adding file {file_path}: {str(e)}")
                raise e
    @staticmethod
    def _stamp_scores(docs, score_type: str, scores) -> None:
        """把本次排序分写回切片。没有现成分时用名次，保证结果非 0 且从高到低。"""
        for index, doc in enumerate(docs):
            meta = getattr(doc, "metadata", None)
            if not isinstance(meta, dict):
                continue
            if scores is not None and index < len(scores) and scores[index] is not None:
                value = float(scores[index])
            else:
                value = 1.0 / (1 + index)
            meta["score"] = value
            meta["score_type"] = score_type

    def search(
        self,
        query: str,
        expand_context: bool = True,
        enable_keyword_boost: bool = True,
        filter: Optional[Dict[str, Any]] = None,
        top_k: Optional[int] = None,
    ) -> SearchResult:
        """
        检索并融合上下文（使用BM25混合检索）

        这是默认的检索方法，内部使用BM25混合检索以获得最佳的检索效果。

        Args:
            query: 查询文本
            expand_context: 是否启用利用 metadata 进行上下文补全（默认True）
            enable_keyword_boost: 是否启用关键词增强（默认True）
                                 - True: 增加BM25权重（0.6），适合精确查询
                                 - False: 平衡权重（0.5），适合语义查询

        Returns:
            SearchResult 对象，包含 content (str), documents, usage, metadata

        示例:
            >>> result = service.search("目标市场")
            >>> print(str(result))  # 格式化字符串（向后兼容）
            >>> print(result.usage.embedding.total_tokens)  # embedding token 消耗
        """
        if not getattr(self, '_enabled', False):
            raise RuntimeError(
                "[aigility] RAG 未启用: 未配置 Embedding Provider (provider='none')。"
                "请显式配置 provider (dashscope/openai/zhipuai/huggingface) 后使用检索。"
            )

        try:
            # 根据enable_keyword_boost设置BM25权重
            if enable_keyword_boost:
                # 启用关键词增强：增加BM25权重，更适合精确查询
                bm25_weight = 0.6
                semantic_weight = 0.4
            else:
                # 不启用关键词增强：平衡权重，更适合语义查询
                bm25_weight = 0.5
                semantic_weight = 0.5

            # 使用BM25混合检索
            result = self.search_bm25_hybrid(
                query=query,
                semantic_weight=semantic_weight,
                bm25_weight=bm25_weight,
                expand_context=expand_context,
                filter=filter,
                top_k=top_k,
            )
            self._total_usage += result.usage
            self._notify_usage(result.usage)
            return result

        except Exception as e:
            logging.error(f"❌ Search failed: {str(e)}")
            # 降级策略：使用纯语义检索
            limit = top_k if top_k is not None else self.config.search_top_k
            docs = self._search_with_filter(query, k=limit, filter=filter)
            self._stamp_scores(docs, "vector", None)
            content = self._format_search_results(docs, expand_context)
            fallback_usage = UsageStats(
                embedding=self._embedding_wrapper.last_usage or TokenUsage()
            )
            self._embedding_wrapper.reset_usage()
            result = SearchResult(content=content, documents=docs, usage=fallback_usage)
            self._total_usage += fallback_usage
            self._notify_usage(fallback_usage)
            return result

    def clear_knowledge_base(self):
        """(危险操作) 清空知识库"""
        try:
            if self.config.vector_store.provider == "chroma":
                path = self.config.vector_store.persist_path
                if os.path.exists(path):
                    shutil.rmtree(path)
                    os.makedirs(path, exist_ok=True)
                    logging.info(f"✅ Chroma 知识库已重置: {path}")

            elif self.config.vector_store.provider == "qdrant":
                # 获取 Qdrant client
                from qdrant_client import QdrantClient
                from qdrant_client.models import Filter, FilterSelector

                url = self.config.vector_store.get_url() if hasattr(self.config.vector_store, 'get_url') else (
                    self.config.vector_store.url or "http://localhost:6333"
                )

                client = QdrantClient(url=url)
                collection_name = self.config.vector_store.collection_name

                # 删除集合中的所有数据 - 使用空的 Filter 来匹配所有点
                client.delete(
                    collection_name=collection_name,
                    points_selector=FilterSelector(
                        filter=Filter(must=[])  # 空条件匹配所有点
                    )
                )
                logging.info(f"✅ Qdrant 集合 '{collection_name}' 中的所有数据已清空")

            else:
                logging.warning("当前配置不支持自动清空")

            # 清空内存中的元数据
            self.doc_meta_info = {}
            self.global_doc_keywords = []

            # 清空BM25索引（整库索引和按知识库分的桶）
            self._invalidate_bm25()
            logging.info("✅ BM25索引已清空")

        except Exception as e:
            logging.error(f"❌ 清空知识库失败: {str(e)}")

    def _search_with_filter(
        self,
        query: str,
        k: int = 5,
        filter: Optional[Dict[str, Any]] = None,
    ) -> List:
        """
        带过滤条件的检索，只返回未删除的chunk

        Args:
            query: 查询文本
            k: 返回结果数量
            filter: 可选租户过滤字典（如 {"metadata.user_id": ..., "metadata.kb_id": ...}），
                    与默认 is_deleted 过滤合并

        Returns:
            检索结果列表
        """
        try:
            # 根据不同的vector store实现使用不同的过滤方式
            vector_store_type = self.config.vector_store.provider
            # 对外键为 payload 路径风格（metadata.user_id），归一化为 metadata 顶层键
            tenant_filter = _normalize_filter_keys(filter) or {}

            if vector_store_type == "chroma":
                # Chroma使用where参数过滤
                _chroma_filter = {"is_deleted": {"$ne": True}}  # is_deleted != True
                _chroma_filter.update(tenant_filter)
                docs = self.vector_store.similarity_search(
                    query,
                    k=k,
                    filter=_chroma_filter
                )
            elif vector_store_type == "qdrant":
                # Qdrant: 使用字典格式的filter
                # LangChain 的 Qdrant adapter 接受字典格式的 filter（键相对 payload.metadata，
                # 内部自动补 metadata. 前缀，因此这里传顶层键，不能带 metadata. 前缀）
                _qdrant_filter = {"is_deleted": False}
                _qdrant_filter.update(tenant_filter)
                docs = self.vector_store.similarity_search(
                    query,
                    k=k,
                    filter=_qdrant_filter
                )
            else:
                # 其他向量库，先检索然后手动过滤
                all_docs = self.vector_store.similarity_search(query, k=k * 3)  # 多取一些以确保有足够结果
                docs = [
                    doc for doc in all_docs
                    if doc.metadata.get("is_deleted") != True
                    and (not tenant_filter or _matches_metadata_filter(doc.metadata, tenant_filter))
                ][:k]

            return docs
        except Exception as e:
            logging.warning(f"⚠️ 过滤检索失败，降级为普通检索: {str(e)}")
            # 降级策略：使用普通检索
            docs = self.vector_store.similarity_search(query, k=k)
            tenant_filter = _normalize_filter_keys(filter) or {}
            return [
                doc for doc in docs
                if doc.metadata.get("is_deleted") != True
                and (not tenant_filter or _matches_metadata_filter(doc.metadata, tenant_filter))
            ]

    def delete_document(
        self,
        file_name: Optional[str] = None,
        file_hash: Optional[str] = None,
        filter: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        软删除文档（标记为已删除，不实际从向量库中删除）

        Args:
            file_name: 文件名（如果有多个同名文件会全部删除）
            file_hash: 文件哈希值（基于文件内容，推荐使用）
            filter: 可选租户过滤（如 {"metadata.user_id": ..., "metadata.kb_id": ...}）。
                    全局集合必须传入，否则相同内容哈希会改到其他知识库。

        Returns:
            是否删除成功

        注意：
            - 推荐使用 file_hash，并同时传入租户 filter
            - 不传 filter 时仍按文件标识在当前集合内更新（旧的单库集合）
        """
        try:
            # 至少需要一个标识符
            if not file_name and not file_hash:
                raise ValueError("必须提供 file_name 或 file_hash 参数")

            # 构建过滤条件
            filter_dict = {}
            if file_hash:
                filter_dict["file_hash"] = file_hash
            if file_name:
                filter_dict["file_name"] = file_name

            # 更新所有匹配的chunk的metadata
            success = self._update_chunks_metadata(
                filter_dict=filter_dict,
                updates={"is_deleted": True},
                tenant_filter=filter,
            )

            if success:
                identifier = file_hash or file_name
                logging.info(f"✅ 文档已标记为删除: {identifier}")

            return success

        except Exception as e:
            logging.error(f"❌ 删除文档失败: {str(e)}")
            return False

    def restore_document(
        self,
        file_name: Optional[str] = None,
        file_hash: Optional[str] = None,
        filter: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        恢复已删除的文档

        Args:
            file_name: 文件名（如果有多个同名文件会全部恢复）
            file_hash: 文件哈希值（基于文件内容，推荐使用）
            filter: 可选租户过滤（如 {"metadata.user_id": ..., "metadata.kb_id": ...}）。
                    全局集合必须传入，否则相同内容哈希会改到其他知识库。

        Returns:
            是否恢复成功

        注意：
            - 推荐使用 file_hash，并同时传入租户 filter
            - 不传 filter 时仍按文件标识在当前集合内更新（旧的单库集合）
        """
        try:
            # 至少需要一个标识符
            if not file_name and not file_hash:
                raise ValueError("必须提供 file_name 或 file_hash 参数")

            # 构建过滤条件
            filter_dict = {}
            if file_hash:
                filter_dict["file_hash"] = file_hash
            if file_name:
                filter_dict["file_name"] = file_name

            # 更新所有匹配的chunk的metadata
            success = self._update_chunks_metadata(
                filter_dict=filter_dict,
                updates={"is_deleted": False},
                tenant_filter=filter,
            )

            if success:
                identifier = file_hash or file_name
                logging.info(f"✅ 文档已恢复: {identifier}")

            return success

        except Exception as e:
            logging.error(f"❌ 恢复文档失败: {str(e)}")
            return False

    def _update_chunks_metadata(
        self,
        filter_dict: Dict,
        updates: Dict,
        tenant_filter: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        更新匹配条件的chunk的metadata

        Args:
            filter_dict: 过滤条件，例如 {"file_name": "test.pdf"}
            updates: 要更新的字段，例如 {"is_deleted": True}

        Returns:
            是否更新成功
        """
        try:
            vector_store_type = self.config.vector_store.provider

            normalized_tenant = _normalize_filter_keys(tenant_filter) or {}

            if vector_store_type == "chroma":
                # Chroma: 使用update方法
                # 1. 先查询符合条件的文档
                where = dict(filter_dict)
                where.update(normalized_tenant)
                results = self.vector_store.get(where=where, limit=None)
                if results and results.get("ids"):
                    # 2. 更新metadata
                    metadatas = results["metadatas"]
                    ids = results["ids"]

                    # 应用更新
                    updated_metadatas = []
                    for metadata in metadatas:
                        new_metadata = metadata.copy()
                        new_metadata.update(updates)
                        updated_metadatas.append(new_metadata)

                    # 3. 执行更新
                    self.vector_store.update(
                        ids=ids,
                        metadatas=updated_metadatas
                    )
                    self._invalidate_bm25_for_metadatas(metadatas, tenant_filter)
                    logging.info(f"✅ Chroma: 更新了 {len(ids)} 个chunk的metadata")
                    return True
                else:
                    logging.warning(f"⚠️ Chroma: 未找到匹配的文档，filter={filter_dict}")

            elif vector_store_type == "qdrant":
                # Qdrant: 使用overwrite_payload方法
                from qdrant_client.models import Filter, FieldCondition, MatchValue

                # 获取client
                client = self.vector_store.client
                collection_name = self.config.vector_store.collection_name

                # 构建过滤条件 - 注意：LangChain 将 metadata 存在 payload['metadata'] 中
                must_conditions = []
                for key, value in filter_dict.items():
                    must_conditions.append(
                        FieldCondition(
                            key=f"metadata.{key}",  # 使用 metadata. 前缀访问嵌套字段
                            match=MatchValue(value=value)
                        )
                    )
                for key, value in normalized_tenant.items():
                    must_conditions.append(
                        FieldCondition(
                            key=_payload_field_key(key),
                            match=MatchValue(value=value),
                        )
                    )

                logging.debug(f"🔍 Qdrant scroll查询，filter={must_conditions}")

                points = scroll_all_points(
                    client,
                    collection_name,
                    scroll_filter=Filter(must=must_conditions) if must_conditions else None,
                )

                logging.debug(f"🔍 Qdrant scroll找到 {len(points)} 个points")

                if points:
                    # 更新每个point的payload
                    for point in points:
                        # 获取现有payload并更新 metadata 字段
                        payload = dict(point.payload) if point.payload else {}
                        metadata = dict(payload.get("metadata", {}))

                        # 应用更新
                        metadata.update(updates)
                        payload["metadata"] = metadata

                        # 使用overwrite_payload更新
                        client.overwrite_payload(
                            collection_name=collection_name,
                            payload=payload,
                            points=[point.id]
                        )

                    self._invalidate_bm25_for_points(points, tenant_filter)
                    logging.info(f"✅ Qdrant: 更新了 {len(points)} 个chunk的metadata")
                    return True
                else:
                    logging.warning(f"⚠️ Qdrant: 未找到匹配的文档，filter={filter_dict}")

            else:
                logging.warning(f"⚠️ 不支持向量库 {vector_store_type} 的metadata更新")

            return False

        except Exception as e:
            logging.error(f"❌ 更新chunk metadata失败: {str(e)}")
            import traceback
            logging.error(traceback.format_exc())
            return False

    def get_deleted_documents(self) -> List[str]:
        """
        获取所有已删除的文档列表

        Returns:
            已删除文档的file_name列表
        """
        try:
            deleted_docs = set()

            # 根据不同的向量库实现不同的查询方式
            vector_store_type = self.config.vector_store.provider

            if vector_store_type == "chroma":
                # Chroma: 使用where参数查询
                results = self.vector_store.get(
                    where={"is_deleted": True},
                    limit=None
                )
                if results and results.get("metadatas"):
                    for metadata in results["metadatas"]:
                        file_name = metadata.get("file_name")
                        if file_name:
                            deleted_docs.add(file_name)

            elif vector_store_type == "qdrant":
                # Qdrant: 使用filter查询
                from qdrant_client.models import Filter, FieldCondition, MatchValue

                client = self.vector_store.client
                collection_name = self.config.vector_store.collection_name

                # 注意：LangChain 将 metadata 存在 payload['metadata'] 中
                points = scroll_all_points(
                    client,
                    collection_name,
                    scroll_filter=Filter(
                        must=[
                            FieldCondition(
                                key="metadata.is_deleted",  # 使用 metadata. 前缀
                                match=MatchValue(value=True)
                            )
                        ]
                    ),
                )

                for point in points:
                    metadata = self._get_qdrant_metadata(point.payload)
                    file_name = metadata.get("file_name")
                    if file_name:
                        deleted_docs.add(file_name)

            return list(deleted_docs)

        except Exception as e:
            logging.error(f"❌ 获取已删除文档列表失败: {str(e)}")
            return []

    def get_global_keywords(self) -> List[str]:
        return self.global_doc_keywords

    def get_all_doc_meta(self) -> Dict[str, dict]:
        return self.doc_meta_info

    def _get_qdrant_metadata(self, payload: dict) -> dict:
        """
        从 Qdrant payload 中提取 metadata
        LangChain 将 metadata 存储在 payload['metadata'] 中
        """
        if not payload:
            return {}

        # LangChain 的 Qdrant adapter 将 metadata 存储在嵌套的 'metadata' 字段中
        return payload.get("metadata", {})

    def debug_list_all_documents(self) -> List[Dict]:
        """
        [调试方法] 列出向量库中的所有文档及其metadata

        Returns:
            文档信息列表，每个元素包含 file_name, file_hash, is_deleted 等信息
        """
        try:
            vector_store_type = self.config.vector_store.provider
            documents = []

            if vector_store_type == "chroma":
                # Chroma: 获取所有文档
                results = self.vector_store.get(limit=None)
                if results and results.get("metadatas"):
                    for metadata in results["metadatas"]:
                        documents.append({
                            "file_name": metadata.get("file_name"),
                            "file_hash": metadata.get("file_hash"),
                            "is_deleted": metadata.get("is_deleted"),
                            "chunk_index": metadata.get("chunk_index")
                        })

            elif vector_store_type == "qdrant":
                # Qdrant: 获取所有文档
                client = self.vector_store.client
                collection_name = self.config.vector_store.collection_name

                points = scroll_all_points(client, collection_name)

                for point in points:
                    metadata = self._get_qdrant_metadata(point.payload)
                    documents.append({
                        "file_name": metadata.get("file_name"),
                        "file_hash": metadata.get("file_hash"),
                        "is_deleted": metadata.get("is_deleted"),
                        "chunk_index": metadata.get("chunk_index")
                    })

            return documents

        except Exception as e:
            logging.error(f"❌ 调试：列出所有文档失败: {str(e)}")
            import traceback
            logging.error(traceback.format_exc())
            return []

    # ========================================================
    # BM25 混合检索功能
    # ========================================================

    def _ensure_bm25_state(self) -> None:
        """白盒构造的实例可能没有走过 __init__，只补缺失字段，不覆盖已有索引。"""
        if not hasattr(self, "_bm25_corpus"):
            self._bm25_corpus = []
        if not hasattr(self, "_bm25_doc_mapping"):
            self._bm25_doc_mapping = {}
        if not hasattr(self, "_bm25_index"):
            self._bm25_index = None
        if not hasattr(self, "_bm25_built"):
            self._bm25_built = False
        if not hasattr(self, "_bm25_buckets"):
            self._bm25_buckets = OrderedDict()
        if not hasattr(self, "_bm25_lock"):
            self._bm25_lock = threading.RLock()

    def _invalidate_bm25(self, filter: Optional[Dict[str, Any]] = None) -> None:
        """丢掉一个知识库的桶。没有租户字段时丢掉本服务上的全部索引。"""
        self._ensure_bm25_state()
        normalized = _normalize_filter_keys(filter) or {}
        with self._bm25_lock:
            if not normalized:
                self._bm25_buckets.clear()
                self._bm25_corpus = []
                self._bm25_doc_mapping = {}
                self._bm25_index = None
                self._bm25_built = False
                return
            self._bm25_buckets.pop(_bm25_bucket_key(normalized), None)

    def _invalidate_bm25_for_metadatas(
        self,
        metadatas: List[dict],
        tenant_filter: Optional[Dict[str, Any]] = None,
    ) -> None:
        identities = []
        incomplete = False
        for metadata in metadatas or []:
            meta = metadata or {}
            user_id = meta.get("user_id")
            kb_id = meta.get("kb_id")
            if user_id and kb_id:
                identities.append({"user_id": user_id, "kb_id": kb_id})
            else:
                incomplete = True
        if incomplete or (tenant_filter and not identities):
            if tenant_filter and not incomplete:
                self._invalidate_bm25(tenant_filter)
                return
            self._invalidate_bm25()
            return
        if tenant_filter:
            self._invalidate_bm25(tenant_filter)
        for identity in identities:
            self._invalidate_bm25(identity)

    def _invalidate_bm25_for_points(
        self,
        points: List[Any],
        tenant_filter: Optional[Dict[str, Any]] = None,
    ) -> None:
        metadatas = []
        for point in points or []:
            payload = point.payload or {}
            metadatas.append(payload.get("metadata") or {})
        self._invalidate_bm25_for_metadatas(metadatas, tenant_filter)

    def _bm25_scroll_filter(self, normalized_filter: Dict[str, Any]):
        """Scroll 用 payload 路径。内存比对才用剥前缀的键。"""
        from qdrant_client.models import Filter, FieldCondition, MatchValue

        must_not = [
            FieldCondition(
                key="metadata.is_deleted",
                match=MatchValue(value=True),
            )
        ]
        must = [
            FieldCondition(
                key=_payload_field_key(key),
                match=MatchValue(value=value),
            )
            for key, value in normalized_filter.items()
        ]
        if must:
            return Filter(must=must, must_not=must_not)
        return Filter(must_not=must_not)

    def _store_bm25_bucket(self, key: Tuple[Tuple[str, str], ...], bucket: dict) -> None:
        self._bm25_buckets[key] = bucket
        self._bm25_buckets.move_to_end(key)
        while len(self._bm25_buckets) > BM25_BUCKET_LIMIT:
            self._bm25_buckets.popitem(last=False)

    def _lookup_bm25_bucket(self, normalized_filter: Dict[str, Any]):
        self._ensure_bm25_state()
        key = _bm25_bucket_key(normalized_filter)
        with self._bm25_lock:
            bucket = self._bm25_buckets.get(key)
            if bucket is None:
                return None
            self._bm25_buckets.move_to_end(key)
            return bucket

    def build_bm25_index(
        self,
        force_rebuild: bool = False,
        filter: Optional[Dict[str, Any]] = None,
    ):
        """
        构建 BM25 索引

        Args:
            force_rebuild: 是否强制重建索引（默认False，只在未构建时构建）
            filter: 可选租户过滤。传入时只为该知识库建一桶，禁止退回整库索引。
                    不传时维持整库索引，只给旧的单库集合使用。

        注意：
            - 首次使用BM25检索前必须调用此方法
            - 添加/删除文档后桶会被作废，下次检索再重建
            - 索引构建过程可能需要几秒钟（取决于文档数量）
        """
        self._ensure_bm25_state()
        normalized = _normalize_filter_keys(filter) or {}
        bucket_key = _bm25_bucket_key(normalized) if normalized else None

        with self._bm25_lock:
            if bucket_key is None:
                if self._bm25_built and not force_rebuild:
                    logging.info("✅ BM25索引已存在，跳过构建（使用 force_rebuild=True 强制重建）")
                    return
            else:
                existing = self._bm25_buckets.get(bucket_key)
                if existing and not force_rebuild:
                    self._bm25_buckets.move_to_end(bucket_key)
                    logging.info("✅ 该知识库的BM25索引已存在，跳过构建")
                    return

            try:
                logging.info("📦 开始构建BM25索引...")
                client = self.vector_store.client
                collection_name = self.vector_store.collection_name
                points = scroll_all_points(
                    client,
                    collection_name,
                    scroll_filter=self._bm25_scroll_filter(normalized),
                )
            except Exception as e:
                logging.error(f"❌ 构建BM25索引失败: {e}")
                import traceback
                logging.error(traceback.format_exc())
                return

            if not points:
                logging.warning("⚠️ 没有文档可用于构建BM25索引")
                return

            # 先在局部变量里建好，成功后再整份替换，避免中途失败留下半份语料
            corpus: List[List[str]] = []
            doc_mapping: Dict[int, dict] = {}

            for point in points:
                payload = point.payload or {}
                metadata = payload.get('metadata', {})

                # 过滤已删除的文档
                if metadata.get('is_deleted', False):
                    continue
                if normalized and not _matches_metadata_filter(metadata, normalized):
                    continue

                content = payload.get('page_content', '')
                tokens = self._tokenize_for_bm25(content)

                doc_idx = len(corpus)
                corpus.append(tokens)
                doc_mapping[doc_idx] = {
                    'content': content,
                    'metadata': metadata,
                    'point_id': point.id
                }

            if not corpus:
                logging.warning("⚠️ 没有未删除文档可用于构建BM25索引")
                return

            BM25Okapi = _load_rank_bm25()
            if BM25Okapi is not None:
                index = BM25Okapi(corpus, k1=1.5, b=0.75, epsilon=0.25)
                logging.info("✅ BM25索引构建完成 (使用 rank_bm25 库)")
            else:
                index = self._CustomBM25(corpus, k1=1.5, b=0.75)
                logging.info("✅ BM25索引构建完成 (使用自定义实现)")

            if bucket_key is None:
                self._bm25_corpus = corpus
                self._bm25_doc_mapping = doc_mapping
                self._bm25_index = index
                self._bm25_built = True
            else:
                self._store_bm25_bucket(bucket_key, {
                    "corpus": corpus,
                    "mapping": doc_mapping,
                    "index": index,
                })

            logging.info(f"   索引文档数: {len(corpus)}")
            avg_len = sum(len(doc) for doc in corpus) / len(corpus)
            logging.info(f"   平均文档长度: {avg_len:.2f} 词")

    def _tokenize_for_bm25(self, text: str) -> List[str]:
        """
        为BM25分词

        Args:
            text: 输入文本

        Returns:
            分词结果列表
        """
        # 使用jieba分词（如果可用）
        nlp_tools = _load_nlp_tools()
        if nlp_tools is not None:
            jieba, _ = nlp_tools
            words = jieba.lcut(text)
            # 过滤停用词和单字
            stopwords = {'的', '了', '是', '在', '和', '与', '或', '|||', '、', '，', '。', '（', '）', '(', ')', '[', ']'}
            return [w for w in words if len(w) > 1 and w not in stopwords]
        else:
            # 简单的空格和符号分词
            import re
            words = re.findall(r'[\w]+', text)
            return [w for w in words if len(w) > 1]

    def _bm25_search(
        self,
        query: str,
        top_k: int = 5,
        filter: Optional[Dict[str, Any]] = None,
    ) -> List:
        """
        BM25 关键词检索

        Args:
            query: 查询文本
            top_k: 返回结果数量
            filter: 可选租户过滤字典（如 {"metadata.user_id": ..., "metadata.kb_id": ...}），
                    与语义检索侧的租户过滤保持一致。有 filter 时只用该知识库的桶，
                    不退回整库索引。

        Returns:
            [(doc, score), ...] 检索结果列表
        """
        self._ensure_bm25_state()
        tenant_filter = _normalize_filter_keys(filter) or {}
        if tenant_filter:
            bucket = self._lookup_bm25_bucket(tenant_filter)
            if not bucket:
                logging.warning("⚠️ 该知识库的BM25索引未构建，请先调用 build_bm25_index(filter=...)")
                return []
            index = bucket["index"]
            mapping = bucket["mapping"]
        elif self._bm25_built and self._bm25_index is not None:
            index = self._bm25_index
            mapping = self._bm25_doc_mapping
        else:
            logging.warning("⚠️ BM25索引未构建，请先调用 build_bm25_index()")
            return []

        try:
            # 查询分词
            query_tokens = self._tokenize_for_bm25(query)

            if not query_tokens:
                return []

            # BM25检索
            scores = index.get_scores(query_tokens)

            # 租户过滤必须在 top_k 截断之前，否则可能被其他租户的 chunk 挤占名额
            candidates = []
            for idx, score in enumerate(scores):
                if score <= 0:  # 只保留有分数的文档
                    continue
                doc_info = mapping.get(idx)
                if not doc_info:
                    continue
                if tenant_filter and not _matches_metadata_filter(
                    doc_info.get("metadata", {}), tenant_filter
                ):
                    continue
                candidates.append((score, doc_info))

            # 按分数排序并截断 top_k
            candidates.sort(key=lambda item: item[0], reverse=True)

            # 转换为文档对象
            from langchain_core.documents import Document
            return [
                (
                    Document(
                        page_content=doc_info['content'],
                        metadata=doc_info['metadata']
                    ),
                    score,
                )
                for score, doc_info in candidates[:top_k]
            ]

        except Exception as e:
            logging.error(f"❌ BM25检索失败: {e}")
            return []

    def search_bm25_hybrid(
        self,
        query: str,
        semantic_weight: float = 0.6,
        bm25_weight: float = 0.4,
        expand_context: bool = True,
        filter: Optional[Dict[str, Any]] = None,
        top_k: Optional[int] = None,
    ) -> SearchResult:
        """
        BM25混合检索：结合语义检索和关键词检索

        这是推荐的生产环境检索方法，结合了：
        - 语义检索：理解查询意图，找到语义相关的内容
        - BM25检索：精确关键词匹配，确保关键信息不遗漏

            Args:
                query: 查询文本
                semantic_weight: 语义检索权重（0-1，默认0.5）
                bm25_weight: BM25检索权重（0-1，默认0.5）
                expand_context: 是否扩展上下文（默认True）
                filter: 可选租户过滤字典（如 {"metadata.user_id": ..., "metadata.kb_id": ...}），
                        同时作用于语义检索与 BM25 检索两路

        Returns:
            SearchResult 对象，包含 content, documents, usage, metadata

        使用示例：
            >>> service.build_bm25_index()
            >>> result = service.search_bm25_hybrid("目标市场")
            >>> print(str(result))
            >>> print(result.usage.embedding.total_tokens)
        """
        search_usage = UsageStats()
        limit = top_k if top_k is not None else self.config.search_top_k

        try:
            # 有租户 filter 时只建该知识库的桶，不建整库索引。
            self._ensure_bm25_state()
            if _normalize_filter_keys(filter):
                self.build_bm25_index(filter=filter)
            elif not self._bm25_built:
                logging.info("📦 BM25索引未构建，自动构建中...")
                self.build_bm25_index()

            # 1. 语义检索
            semantic_docs = self._search_with_filter(
                query, k=limit * 3, filter=filter
            )
            if self._embedding_wrapper.last_usage:
                search_usage.embedding = search_usage.embedding + self._embedding_wrapper.last_usage
                self._embedding_wrapper.reset_usage()

            # 2. BM25检索（与语义检索侧一致的租户过滤，防止跨租户泄漏）
            bm25_results = self._bm25_search(query, top_k=limit * 3, filter=filter)
            if not semantic_docs:
                if not bm25_results:
                    return SearchResult(content="", documents=[], usage=search_usage)
                bm25_docs = [doc for doc, score in bm25_results][:limit]
                self._stamp_scores(bm25_docs, "bm25", [score for _doc, score in bm25_results[:limit]])
                content = self._format_search_results(bm25_docs, expand_context)
                return SearchResult(
                    content=content,
                    documents=bm25_docs,
                    usage=search_usage,
                    metadata={"bm25_only": True, "doc_count": len(bm25_docs)},
                )
            if not bm25_results:
                # BM25无结果，降级到纯语义检索
                logging.warning("⚠️ BM25检索无结果，使用纯语义检索")
                self._stamp_scores(semantic_docs, "vector", None)
                content = self._format_search_results(semantic_docs, expand_context)
                return SearchResult(
                    content=content,
                    documents=semantic_docs,
                    usage=search_usage,
                )

            # 3. RRF (Reciprocal Rank Fusion) 融合
            import hashlib
            from collections import defaultdict

            def get_doc_id(doc):
                return hashlib.md5(doc.page_content.encode()).hexdigest()

            doc_scores = defaultdict(float)

            # 语义检索得分
            for rank, doc in enumerate(semantic_docs):
                doc_id = get_doc_id(doc)
                doc_scores[doc_id] += semantic_weight / (1 + rank)

            # BM25检索得分
            for rank, (doc, score) in enumerate(bm25_results):
                doc_id = get_doc_id(doc)
                doc_scores[doc_id] += bm25_weight / (1 + rank)

            # 按得分排序
            all_docs_dict = {}
            for doc in semantic_docs:
                doc_id = get_doc_id(doc)
                all_docs_dict[doc_id] = doc
            for doc, _ in bm25_results:
                doc_id = get_doc_id(doc)
                all_docs_dict[doc_id] = doc

            sorted_doc_ids = sorted(doc_scores.keys(), key=lambda x: doc_scores[x], reverse=True)

            # Small2Big 模式下多取一些 child chunks，避免去重后结果不足
            sample_doc = all_docs_dict.get(sorted_doc_ids[0]) if sorted_doc_ids else None
            is_small2big = sample_doc and sample_doc.metadata.get("parent_chunk_id")
            fetch_count = limit * 3 if is_small2big else limit
            final_docs = [all_docs_dict[doc_id] for doc_id in sorted_doc_ids[:fetch_count]]
            self._stamp_scores(final_docs, "rrf", [doc_scores[get_doc_id(doc)] for doc in final_docs])

            # 4. Rerank 重排序（可选）
            if self._reranker and final_docs:
                try:
                    top_n = self.config.rerank.top_n or (limit * 3 if is_small2big else limit)
                    final_docs = self._reranker.rerank_documents(
                        query, final_docs, top_n=top_n
                    )
                    if self._reranker.last_usage:
                        search_usage.rerank = search_usage.rerank + self._reranker.last_usage
                        self._reranker.reset_usage()
                    logging.info(f"✅ Rerank 完成，保留 {len(final_docs)} 个文档")
                    for index, doc in enumerate(final_docs):
                        relevance = doc.metadata.get("relevance_score")
                        if relevance is not None:
                            doc.metadata["score"] = float(relevance)
                            doc.metadata["score_type"] = "rerank"
                except Exception as e:
                    logging.warning(f"⚠️ Rerank 失败，使用原始排序: {e}")

            content = self._format_search_results(final_docs, expand_context)
            return SearchResult(
                content=content,
                documents=final_docs,
                usage=search_usage,
                metadata={
                    "semantic_weight": semantic_weight,
                    "bm25_weight": bm25_weight,
                    "doc_count": len(final_docs),
                },
            )

        except Exception as e:
            logging.error(f"❌ BM25混合检索失败: {e}")
            # 降级到纯语义检索
            semantic_docs = self._search_with_filter(
                query, k=limit, filter=filter
            )
            self._stamp_scores(semantic_docs, "vector", None)
            content = self._format_search_results(semantic_docs, expand_context)
            return SearchResult(
                content=content,
                documents=semantic_docs,
                usage=search_usage,
            )

    def _format_search_results(self, docs: List, expand_context: bool) -> str:
        """
        格式化检索结果（提取为独立方法以便复用）

        支持两种上下文扩展模式:
        - Small2Big: 使用 parent_text 替代 child chunk 内容，通过 parent_chunk_id 去重
        - Legacy: 使用 prev_buffer/next_buffer 拼接前后文标记

        Args:
            docs: 文档列表
            expand_context: 是否扩展上下文

        Returns:
            格式化后的结果字符串
        """
        if not docs:
            return ""

        final_results = []
        seen_parent_ids = set()

        for doc in docs:
            content = doc.page_content.strip()
            parent_text = doc.metadata.get("parent_text", "")

            # Small2Big: 使用 parent_text 作为扩展上下文
            if expand_context and parent_text:
                parent_chunk_id = doc.metadata.get("parent_chunk_id", "")
                if parent_chunk_id and parent_chunk_id in seen_parent_ids:
                    continue  # 同一 parent 已输出过，跳过
                if parent_chunk_id:
                    seen_parent_ids.add(parent_chunk_id)
                full_text = parent_text
            elif expand_context:
                # Legacy 回退: 使用 buffer 标记
                prev_buffer = doc.metadata.get("prev_buffer", "")
                next_buffer = doc.metadata.get("next_buffer", "")
                parts = []
                if prev_buffer:
                    parts.append(f" [...前文: {prev_buffer}...]")
                parts.append(content)
                if next_buffer:
                    parts.append(f" [>>接下文: {next_buffer}...]")
                full_text = "".join(parts)
            else:
                full_text = content

            # 构建引用头信息
            source_name = doc.metadata.get("file_name", "Unknown")
            heading = doc.metadata.get("heading", "")
            content_type = doc.metadata.get("content_type", "")

            header_parts = [f"来源: {source_name}"]
            if heading:
                header_parts.append(f"章节: {heading}")
            if content_type and content_type != "text":
                header_parts.append(f"类型: {content_type}")

            result_item = (
                f"--- [{' | '.join(header_parts)}] ---\n"
                f"{full_text}\n"
            )
            final_results.append(result_item)

        return "\n".join(final_results)

    # ========================================================
    # 内部类：自定义BM25实现（当rank_bm25不可用时）
    # ========================================================

    class _CustomBM25:
        """
        自定义BM25实现（当rank_bm25库不可用时）

        BM25公式:
        score(D,Q) = Σ IDF(qi) * (f(qi,D) * (k1 + 1)) / (f(qi,D) + k1 * (1 - b + b * |D| / avgdl))
        """

        def __init__(self, corpus: List[List[str]], k1: float = 1.5, b: float = 0.75, epsilon: float = 0.25):
            """
            初始化自定义BM25

            Args:
                corpus: 分词后的文档语料库
                k1: 词频饱和参数
                b: 长度归一化参数
                epsilon: IDF平滑参数
            """
            self.k1 = k1
            self.b = b
            self.epsilon = epsilon
            self.corpus = corpus

            # 计算文档长度
            self.doc_lens = [len(doc) for doc in corpus]

            # 计算平均文档长度
            self.avgdl = sum(self.doc_lens) / len(self.doc_lens) if self.doc_lens else 0

            # 初始化TF、DF、IDF
            self.tf = []  # 每个文档的词频字典
            self.df = defaultdict(int)  # 文档频率

            self._initialize()

        def _initialize(self):
            """初始化TF、DF、IDF"""
            for doc in self.corpus:
                # 计算每个文档的词频
                tf_dict = defaultdict(int)
                for word in doc:
                    tf_dict[word] += 1

                self.tf.append(tf_dict)

                # 更新文档频率
                for word in tf_dict.keys():
                    self.df[word] += 1

        def get_scores(self, query: List[str]) -> List[float]:
            """
            计算查询对所有文档的BM25分数

            Args:
                query: 分词后的查询

            Returns:
                每个文档的分数列表
            """
            import math

            scores = []

            for i, doc in enumerate(self.corpus):
                score = 0
                doc_len = self.doc_lens[i]

                for word in query:
                    if word not in self.tf[i]:
                        continue

                    # 词频
                    freq = self.tf[i][word]

                    # IDF
                    N = len(self.corpus)
                    df = self.df.get(word, 0)
                    idf = math.log((N - df + 0.5) / (df + 0.5) + 1.0)

                    # BM25分数
                    numerator = freq * (self.k1 + 1)
                    denominator = freq + self.k1 * (1 - self.b + self.b * doc_len / self.avgdl)
                    score += idf * (numerator / denominator)

                scores.append(score)

            return scores


__all__ = ["RAGService", "delete_document", "restore_document"]



# ====================== 测试代码 ======================
# 见test_simple.py
