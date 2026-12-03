# 开发路线图

> 各阶段均已完成，保留作为开发过程记录。

## 开发路线图（历史记录）

### ✅ 阶段 1: 基础框架（已完成）

- [x] 项目目录结构
- [x] 配置管理（复用config.py）
- [x] LLM客户端（LLM集成，支持 function calling）
- [x] **Skill 注册系统**（SkillRegistry）
- [x] **Agent Loop**（LLM 驱动的 Skill 调用循环）
- [x] **3个医疗 Skills**（知识库搜索、风险评估、症状分析）
- [x] BaseAgent（支持 Skill 注册和执行）
- [x] ConsultationAgent（支持 Skill 调用）
- [x] 主入口 main.py（交互式+单次查询）
- [x] 基础示例和测试

### ✅ 阶段 2: Agent Swarm 群体智能（已完成）

- [x] **SharedContext**（共享环境 - 类似蚁群信息素）
- [x] **Events**（事件驱动通信）
- [x] **LeadAgent**（任务分解和结果汇总）
- [x] **DiagnosticAgent**（症状诊断 Worker）
- [x] **ResearchAgent**（文献检索 Worker）
- [x] **AgentIdentity**（Agent 身份）
- [x] **SessionSummary**（会话总结和经验提取）
- [x] **SwarmCoordinator**（智能路由）
- [x] 自主任务认领机制
- [x] 并行执行支持
- [x] 完全向后兼容

### ✅ 阶段 3: 记忆系统增强（已完成）

- [x] Agent Identity Files（IDENTITY.md）
- [x] Session Summaries（会话总结）
- [x] **短期记忆**（会话级对话历史，支持内存/Redis）
- [x] **长期记忆**（Mem0云服务集成，向量相似度搜索）
- [x] 跨会话记忆检索
- [x] 相似案例推荐
- [x] 优雅降级（Mem0不可用时系统继续工作）

### ✅ 阶段 4: Skills 扩展（已完成）

- [x] **ConsultationAgent Skills 扩展**
  - [x] `recommend_lifestyle`: 饮食、运动、睡眠、用药的具体建议
  - [x] 建议数据库：高血压、糖尿病、感冒、冠心病、哮喘等常见疾病

- [x] **DiagnosticAgent Skills 扩展**
  - [x] `disease_code`: ICD-10编码查询和疾病分类
  - [x] ICD-10数据库：20+常见疾病编码和分类信息

- [x] **ResearchAgent Skills 扩展**
  - [x] `clinical_guideline`: 临床指南和专家共识检索
  - [x] 指南数据库：10+中华医学会权威指南

- [x] **测试和文档**
  - [x] Skills 单元测试（`examples/test_all.py`）
  - [x] 阶段 4测试套件（3个测试用例）

### ✅ 阶段 5: DeepResearch（已完成）

- [x] **网络搜索模块**（WebSearchTool）
  - [x] DuckDuckGo 搜索API集成
  - [x] 医学领域网站白名单
  - [x] 重试机制和错误处理
  - [x] 网页内容抓取和清洗

- [x] **本地知识库**（KnowledgeBase）
  - [x] Qdrant 向量数据库集成
  - [x] Sentence Transformers embedding（BAAI/bge-small-zh-v1.5，统一使用中文模型）
  - [x] 双模式支持（Qdrant / 内存存储）
  - [x] 向量相似度检索

- [x] **证据综合器**（EvidenceSynthesizer）
  - [x] 多来源信息整合
  - [x] LLM 驱动的证据综合
  - [x] 结构化报告生成（关键发现、证据等级、置信度）
  - [x] 信息冲突识别

- [x] **深度研究工作流**（DeepResearchWorkflow）
  - [x] 多步骤研究流程（查询规划 → 并行搜索 → 证据综合 → 质量验证）
  - [x] LLM 驱动的查询拆解
  - [x] 并行执行（asyncio.gather）
  - [x] 迭代式研究支持

- [x] **ResearchAgent 集成**
  - [x] 注册 `deep_research` 工具
  - [x] 更新 system prompt
  - [x] 自动判断是否需要 DeepResearch

- [x] **测试和文档完善**
  - [x] 核心组件单元测试（使用模拟数据）
  - [x] 端到端集成测试（18个测试用例全部通过）
  - [x] 集成到统一测试套件（examples/test_all.py）

### ✅ 阶段 6: 统一知识库架构（已完成）

- [x] **Milvus 向量数据库集成**
  - [x] Milvus Lite 本地部署
  - [x] BAAI/bge-small-zh-v1.5 中文 Embedding 模型
  - [x] 512维向量，COSINE 相似度

- [x] **数据迁移**
  - [x] 生活方式建议（5种疾病）
  - [x] ICD-10疾病编码（20+疾病）
  - [x] 临床指南（10+指南）
  - [x] 数据导入脚本（knowledge/scripts/import_hardcoded_data.py）

- [x] **Skills 重构**
  - [x] `search_knowledge` → Milvus 语义检索
  - [x] `recommend_lifestyle` → Milvus 检索生活方式建议
  - [x] `disease_code` → Milvus 检索 ICD-10 编码
  - [x] `clinical_guideline` → Milvus 检索临床指南

- [x] **语义检索能力**
  - [x] 模糊查询支持（"血压高" → "高血压"）
  - [x] 按类型过滤（lifestyle, disease_classification, clinical_guideline）
  - [x] 相似度评分

### ✅ 阶段 7: Harness Engineering 融合（已完成）

**核心理念**："人类设计约束，AI代理执行" —— 让 AI 在明确的约束下自主工作、自我修正。

#### Phase 1: 约束系统（Explicit Constraint System）

**目标**：将隐式的规则显式化为可验证的约束

- [x] **约束定义文件**
  - `constraints/agent_constraints.yaml`: 定义 Agent 能力边界、允许的工具、输出约束
  - `constraints/swarm_constraints.yaml`: 定义 Swarm 协作规则、任务分解规则、Agent 选择规则

- [x] **约束验证器**（`constraints/validator.py`）
  - `validate_tool_call()`: 验证工具调用是否允许
  - `validate_output()`: 验证输出是否符合约束（免责声明、高危警告等）
  - `validate_task_decomposition()`: 验证任务分解是否合理
  - `get_required_agents()`: 根据问题推荐必须包含的 Agent

- [x] **自动修复器**（`validation/auto_fixer.py`）
  - `fix_missing_disclaimer()`: 自动添加免责声明
  - `fix_high_risk_warning()`: 自动添加高危症状警告
  - `fix_output()`: 综合修复输出违规

- [x] **非侵入式集成**
  - 在 `core/agent_loop.py` 注入约束检查（工具调用前、输出生成后）
  - 不修改现有 Agent 代码，保持向后兼容
  - 优雅降级：约束模块不存在时系统继续工作
