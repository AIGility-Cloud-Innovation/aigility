# 变更日志

本文件记录 AIGility 项目的所有重要变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，
本项目遵循 [语义化版本控制](https://semver.org/lang/zh-CN/)。

## [2.1.4] - 2026-12-10

### 修复

- 扫描页识别在创建引擎前关闭图优化和 MKLDNN。PaddleOCR 2.10 会强制打开图优化，无 AVX-512 的 CPU 会在该步骤收到非法指令并退出进程。
- 没有文字层的 PDF 页默认识别。调用方把 `ocr_scanned_pages` 设为 false 时仍可关闭。

## [2.1.3] - 2026-12-09

### 新增

- 检索可以指定 `top_k`。混合检索把融合分写回切片，并标明 `score_type`。
- `.pptx` 按页读取文字、表格和讲者备注。`.ppt` 先转成 `.pptx` 再读。切块带回 `page` 和 `page_end`。
- `add_file` 可以指定片段编号前缀，以及是否对没有文字的 PDF 页做识别。

### 修复

- `RAGService.add_file` 增加 `scope_filter`。传入用户和知识库后，相同内容的查重、恢复和改名只发生在这个范围内。
- 切片写入时先放调用方附加字段，再写文件哈希和片段编号，最后写 `scope_filter` 里的身份字段。

## [2.1.2] - 2026-12-08

### 新增

- 文档摄取支持旧版 `.doc` 与 `.xls`。文件先由 LibreOffice 转成 `.docx` / `.xlsx`，再走现有解析器。未安装 LibreOffice 时直接报错，不会变成空文档。

### 修复

- `ADKClientBuilder.with_llm()` 新增 `temperature`、`max_tokens`、`reasoning`、`reasoning_effort` 参数并写入 `ADKConfig`，由 ModelFactory 在创建模型时生效；此前这些扩展参数会被静默丢弃，通过 Client 设置的温度等配置无效。
- `ChatService.process_chat()` 不再向标准输出打印性能计时：计时改为 `logger.debug`，标题与建议生成失败改为 `logger.warning`，避免污染调用方日志。

### 变更

- 精简部署 workflow、固定镜像版本、忽略 `data` 目录。仅影响部署流程，不改变 SDK 包内容与接口。

## [2.1.1] - 2026-09-29

### 修复

- BM25 在传入租户 `filter` 时只为该知识库建索引，IDF 不再按整库计算，也不会退回整库索引。
- 上传、软删除、恢复只作废对应知识库的索引桶。全局集合上的删除和恢复必须带 `user_id` 与 `kb_id`，避免相同 `file_hash` 改到其他知识库。
- 语义检索为空时仍返回该知识库的 BM25 命中。

## [2.1.0] - 2026-09-27

> **版本线说明：** 0.1.4 / 0.1.5 曾在并行分支上以 0.x 序号发布，但其内容无法被 pip
> 正常解析安装（PyPI 最高版本为 2.0.x，pip 按版本号大小取最高）。自本版本起统一
> 使用 2.x 版本线，0.1.x 线不再继续；0.1.5 的 Qdrant 多租户等改动已包含在本版本中。

### 新增

- **Workflow 模块**（2.0.2 中不可用）：基于 LangGraph 的配置驱动工作流编排
  - `WorkflowBuilder` / `WorkflowEngine`：从自包含 YAML 构建并执行状态图，支持 `function_node` / `llm_node` / `capability_node` 三类节点与条件边；`llm_node` 支持知识库检索、用户记忆与最近对话上下文注入
  - `save_yaml(config, path)`：`WorkflowConfig`/dict → YAML 序列化（别名形式 + 递归清理 None，写出的文件可直接读回校验）
  - `run_yaml_workflow(config_path, **state)` / `arun_yaml_workflow(...)`：一键运行入口，返回 JSON 安全的结果（提取 `result` 键，缺失时回退整个最终 state），异常原样上抛
- **客服记忆闭环**：TiMEM 记忆 recall 检索（user_id / agent_id 隔离）+ save 问答写入 + 瞬时记忆（最近 2 轮）+ 认知干扰屏蔽 + 索引缓存忽略

### 变更

- 基础导入不再提前加载 RAG、文档解析、NLP 或 TiMEM 等可选依赖。
- `RAGService()` 仅在显式构造时从当前工作目录向上查找并加载 `.env`；已有环境变量优先。
- 显式启用的 Memory Provider、Rerank 和文档解析在缺少依赖或必需配置时立即报错。
- 文档摄取明确不支持旧 `.doc` 和 `.xls`，需先转换为 `.docx` 和 `.xlsx`。
- `timem` extra 用于 TiMEM Memory Provider SDK；`timem-rag` 保留为 TiMEM RAG 完整功能组合。
- DashScope Embedding 与 Rerank 分别由对应 extra 安装 `dashscope>=1.16.0`，并纳入 `all` 完整功能组合。

### 修复

- 修复仅安装核心包时，公共导入路径仍可触发可选依赖加载的问题。
- 修复 `capability_node` 在同步 `invoke` 下报 "No synchronous function provided" 的问题：节点包装改为同步/异步双路径（langgraph `RunnableCallable`），同步与异步调用均原生可用。
- 修复无 Embedding 配置时 RAG 默认不启用、不再触发 HuggingFace 下载。
- 修复 `state_schema` 支持点分路径字符串自动解析为类。
- 修复租户 `filter` 在检索中不生效的问题：langchain Qdrant 的 dict filter 键相对 `payload.metadata`（传入 `metadata.user_id` 会被二次前缀为 `metadata.metadata.user_id` 导致语义检索恒为空），现统一做键归一化；`_bm25_search` 补上租户过滤（在 top_k 截断前应用），混合检索两路过滤语义一致，杜绝跨租户泄漏。
- 修复 Qdrant `scroll` 只取一页 10000 条并丢弃 `next_page_offset` 的问题：BM25 建索引、元数据更新、已删除列表和调试列表按游标翻页直到结束。偏移不前进时中止且不采用残缺结果；新 BM25 索引在构建成功后才替换旧索引。

## [0.1.5] - 2026-09-21

### 新增
- **单全局 Qdrant collection 多租户支持**（Qdrant 官方推荐方案，修复 collection 数量膨胀导致 mmap 耗尽/启动超时）
  - `add_file(..., metadata=None)`：向每个 chunk.metadata 注入租户身份字段（落库即 `payload.metadata.user_id/kb_id`）
  - `search / search_bm25_hybrid / _search_with_filter` 新增 `filter` 参数，与默认 `is_deleted` 过滤合并，实现租户级隔离检索
  - payload 默认索引新增 `metadata.user_id`、`metadata.kb_id`（keyword），提升过滤检索性能

### 兼容性
- 参数全部可选，默认行为与 0.1.3 完全一致（不传 filter 时行为不变）

## [0.1.3] - 2026-05-27

### 新增
- **资源使用监控系统**：完整的 RAG 资源监控功能
  - 新增 `usage_tracking.py` 模块，用于跟踪 token 消耗和资源使用情况
  - 为嵌入模型（DashScope、HuggingFace、ZAI）添加监控能力
  - 为重排序操作添加监控
  - 新增 `wrapper.py` 嵌入包装器，支持使用量跟踪
  - 完整的测试套件 `test_usage_tracking.py`
  - 使用量跟踪指南文档 (`USAGE_TRACKING_GUIDE.md`)

- **RAG 模块增强**：
  - 集成重排序功能，支持 DashScope 重排序器
  - 新增 payload 和元数据优化
  - 实现 small2big 机制，提升检索效果
  - 新增 RAGAS 基线评估指标
  - 新增 markdown-AST 切分方式
  - 支持 payload 索引，提升搜索性能

- **开发和发布配置**：
  - 添加发布配置文件
  - 增强 `.gitignore` 设置
  - 添加 Claude 开发配置
  - 新增 AIGility 模块单元测试 (`tests/test_aigility.py`)

### 变更
- 更新 RAG 服务，增强 token 跟踪和监控功能
- 改进所有提供商（DashScope、HuggingFace、ZAI）的嵌入实现
- 增强重排序基类，添加使用量跟踪能力
- 更新工作流模块，集成监控功能

### 修复
- 修复文本处理中的列表切分问题
- 改进元数据处理和 payload 处理
- 修复 GitHub Actions CI 配置中的 Python 版本解析问题（3.10 被解析为 3.1）
- 修复 CI 配置中的目录名错误（`aicv` → `aigility`）
- 修复版本号不一致问题（`__init__.py` 与 `pyproject.toml`）
- 修复 Python 3.8/3.9 兼容性问题（PDF 库设为可选依赖）
- 简化测试文件，提高低版本 Python 兼容性

### 文档
- 添加全面的使用量跟踪指南
- 更新项目文档结构
- 添加中文变更日志

---

## [0.1.2] - 2026-05-20

### 新增
- **RAG 核心模块**：
  - 实现基础 RAG 模块
  - 支持多种嵌入模型（DashScope、HuggingFace、智谱）
  - 集成向量数据库支持（Qdrant）
  - 实现文档解析和切分功能
  - 支持 PDF、Markdown 等多种文档格式

- **核心功能**：
  - 基础聊天和工作流功能
  - 内存管理系统
  - 知识库集成

### 变更
- 重构知识模块，迁移到 RAG 模块
- 优化文档解析策略
- 解耦配置项，减少硬编码

### 修复
- 修复智谱导入错误
- 修复 service 中的 get 方法检查问题

---

## [0.1.1] - 2026-05-10

### 新增
- **Provider 系统**：
  - 新增 Provider 使用文档和配置示例
  - 将 TiEM Provider 服务集成到内存模块
  - 为向量数据库添加 Qdrant 库支持

- **嵌入模型支持**：
  - 为 RAG 嵌入新增智谱嵌入模型支持
  - 添加向量数据库对 Qdrant 的适配

### 变更
- 重构模块结构，更新项目配置
- 更新 API 密钥认证，添加调试日志

---

## [0.1.0] - 2026-05-01

### 新增
- **项目初始化**：
  - 首次发布 AIGility SDK
  - 实现通用 LangGraph ChatFlow
  - 支持思维链（CoT）、RAG 和网络搜索交互
  - 完善 RAG 模块，支持多嵌入模型、多向量数据库兼容

- **核心架构**：
  - 解耦标题和建议生成功能
  - 实现可配置的 LLM 集成
  - 完成 RAG 模块的 use_rag 开关配置项
  - 实现自定义 RAG 使用

### 文档
- 添加核心项目文档
- 添加 RAG 召回效果测试

---

## 版本历史总结

- **0.1.3**：资源监控、RAG 增强、重排序集成
- **0.1.2**：RAG 核心模块、多模型支持
- **0.1.1**：Provider 系统、向量数据库适配
- **0.1.0**：项目初始化、基础架构搭建
