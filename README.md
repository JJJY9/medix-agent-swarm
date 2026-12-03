# MediX 多智能体医疗助手

[![CI](https://github.com/JJJY9/medix-agent-swarm/actions/workflows/ci.yml/badge.svg)](https://github.com/JJJY9/medix-agent-swarm/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)

本地优先的中文家庭医疗助手：Skills-Agent 两层架构 + Agent Loop + Agent Swarm + 两层记忆 + 本地向量知识库，FastAPI + SQLite + 原生 JS PWA，健康数据保存在本机。

## 项目说明

本项目及其代码（Agent 架构、Skills、Swarm 协作、记忆系统、本地知识库、Web 会诊界面与健康数据功能）由仓库作者原创实现并持续改进，采用 MIT License。

## 核心特性

### 智能会诊

- **多学科会诊**：全科门诊 / 急诊医学科 / 循证医学中心并行协作（Agent Swarm），支持单科接诊；SSE 流式输出，逐科室点亮接诊进度。
- **急症预检**：调用模型前先做红旗症状筛查（胸痛、呼吸困难、卒中样表现等），命中立即提示拨打 120；并结合年龄、免疫状态与抗凝用药补充高危规则（3 个月以下婴儿发热、免疫抑制伴发热、孕产期出血、抗凝期间头部外伤等）。
- **用药安全**：按主诉、在用药物与过敏史规则化筛查重复用药、常见相互作用与过敏交叉风险，在模型回复前提示。
- **临床工具 20+**：BMI、eGFR（CKD-EPI 2021）、CHA₂DS₂-VASc、HAS-BLED、CURB-65、GCS、Wells DVT/PE、Child-Pugh、PHQ-9、GAD-7、qSOFA、FIB-4、APRI、MELD、eAG、STOP-BANG、Padua、ABCD2、Morse 与药物相互作用检查，可一键带入档案与最近化验结果。
- **会诊记录**：SQLite 持久化，支持搜索、标签、归档、收藏、两次会诊对比、意见反馈、用量与费用估算；可导出 Markdown、单文件 HTML 报告与整库备份。

### 健康数据（本地 SQLite）

- 健康指标与目标、症状日记、用药清单与打卡（库存/效期提醒、依从率）、疫苗接种、就诊预约、就诊记录、化验结果（危急值与趋势）、过敏史、慢病清单、复查计划、就医资料附件。
- 家庭健康总览、健康时间线 / 月历 / 全局搜索、健康小结、就诊摘要、复诊准备单、急救信息卡。
- CSV 导入导出、Markdown 健康档案、整库备份与恢复。

### 工程与运维

- **记忆**：短期会话记忆 + Mem0 长期记忆（未配置自动降级），多轮追问可用。
- **知识库**：Milvus Lite 语义检索（Windows 自动降级为本地 numpy 实现）；Web 端可上传 TXT / Markdown / PDF 并一键重建索引。
- **安全**：访问令牌、Host 校验、请求限流、密钥脱敏与 CI 密钥扫描、CSP 等安全响应头。
- **体验**：PWA 可安装、深色模式、语音输入、快捷键与无障碍。
- **Harness Engineering**：YAML 约束校验 + 输出自动修复 + 记忆熵管理。
- **测试**：6,700+ 离线用例（无需 API Key，CI 覆盖 Python 3.10/3.12 × Linux/Windows）。

> 完整功能清单与界面逐项说明见 [docs/features.md](docs/features.md)。

## 架构

```
用户问题
  ├─ 简单问题 → 单 Agent：Agent Loop（Think → Act → Observe）自主调用 Skills
  └─ 复杂问题 → SwarmCoordinator → LeadAgent 分解 → Worker 并行认领 → 汇总
Skills（自包含函数）→ OpenAI function calling 格式 → LLM 直接调用
```

- **Skills 直达**：Skill 函数由 SkillRegistry 统一注册并直接转换为 OpenAI function calling 格式，无额外 Tool 层；3 个专业 Agent 都注册全部 7 个原子 Skills，按任务自主选择。
- **Agent Swarm**：借助 SharedContext（信息素）去中心化协作，LeadAgent 负责任务分解与结果汇总，SessionSummary 沉淀经验。
- **记忆分层**：短期记忆保存会话上下文（内存或 Redis），会话结束把总结写入 Mem0 长期记忆，供跨会话相似案例检索。
- **本地知识库**：统一存放在 Milvus Lite；Windows 无官方 wheel，自动切换为接口一致的纯 numpy 向量库。

> 架构细节见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

### 环境

- Python 3.10+
- 可选：Node.js（截图脚本）、Redis（短期记忆持久化）

### 安装

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

> 桌面端如需 `torch`，建议安装 CPU 版：
> `pip install torch --index-url https://download.pytorch.org/whl/cpu`

### 配置

复制配置模板并填写 API Key（任何 OpenAI 兼容接口均可）：

```bash
cp .env.example .env
```

```ini
MEDIX_API_KEY=你的-api-key
MEDIX_MODEL=doubao-seed-1-6-flash-250828
MEDIX_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
```

环境变量优先于 `config.py`。`MEDIX_TIMEOUT`（默认 60s）、`MEDIX_RATE_LIMIT`（默认 30 次/分钟）等完整列表见 [docs/deployment.md](docs/deployment.md)。

**保护 API Key**：`.env` 已被 `.gitignore` 忽略，仓库只保留空占位模板；日志与错误响应经 `core/security.py` 脱敏；`tests/test_secret_hygiene.py` 会在 CI 中扫描疑似密钥。Key 若已进入 Git 历史，请立即在服务商控制台轮换。

### 初始化知识库

```bash
python knowledge/scripts/import_hardcoded_data.py
```

首次运行会下载中文 Embedding 模型 `BAAI/bge-small-zh-v1.5`（约 100 MB）；访问 HuggingFace 缓慢可先设置镜像 `HF_ENDPOINT=https://hf-mirror.com`。默认重建索引，重复执行不会产生重复向量块。

### 运行

```bash
python api_server.py     # Web 界面：http://127.0.0.1:8000
python main.py           # 命令行对话
```

> 绑定 `0.0.0.0` 暴露到局域网时**必须**设置 `MEDIX_ACCESS_TOKEN`，否则服务拒绝启动；反向代理、Host 校验与代理头信任的完整说明见 [docs/deployment.md](docs/deployment.md)。

### 测试与自检

```bash
python -m pytest tests                  # 离线单元测试（CI 跑的就是这套）
python scripts/diagnose.py              # 环境自检
python scripts/diagnose.py --llm --kb   # 同时验证模型接口与知识库
python examples/test_all.py             # 完整集成测试（真实调用 LLM，会产生费用）
```

### Windows 说明

Milvus Lite 官方只提供 Linux / macOS wheel，项目会自动降级到 `knowledge/local_vector_store.py` 的纯 numpy 实现，接口一致、无需手动切换。

### VSCode

项目附带 `.vscode/` 配置：打开项目文件夹后按 `F5` 选择「启动 Web 服务（浏览器界面）」等配置，或按 `Ctrl+Shift+B` 运行默认任务。

## Web 界面

按门诊多学科会诊（MDT）场景设计：顶部心电监护带，左侧问诊记录，右侧科室面板实时显示接诊状态；命中红旗时在模型回复前显示红色警示条，用药风险显示橙色提示。

<img src="docs/screenshots/01-空状态-首页.png" width="49%"> <img src="docs/screenshots/03-完整会诊意见.png" width="49%">

主要入口：会诊记录、健康记录、随访提醒、就诊摘要、临床工具、知识库管理、系统自检。健康记录覆盖指标、症状、用药、疫苗、预约、就诊、化验、过敏、慢病、复查与就医资料，并提供家庭总览、时间线、月历、小结、复诊准备单与急救卡。

> 界面逐项说明、API 列表与重新生成截图的步骤见 [docs/features.md](docs/features.md) 与 [docs/api.md](docs/api.md)。

## 项目结构

```
medix-agent-swarm/
├── agents/          # 3 个专业 Agent 与基类
├── swarm/           # SwarmCoordinator / LeadAgent / SharedContext / Events
├── core/            # Agent Loop、LLM 客户端、分诊、用药安全、临床工具、安全
├── memory/          # 短期/长期记忆、SQLite 会话库、熵管理
├── constraints/     # YAML 约束定义与运行时校验（Harness）
├── validation/      # 输出自动修复（免责声明/高危警告）
├── knowledge/       # Milvus Lite 知识库、本地向量库降级、导入脚本
├── research/        # DeepResearch 工作流、证据综合、网络搜索
├── web/             # 原生 HTML/CSS/JS 前端、PWA、Service Worker
├── tests/           # 离线测试（6,700+ 用例）
├── docs/            # 截图与 API / 功能 / 部署 / 隐私 / 架构 / 路线图文档
├── .claude/skills/  # 9 个 Claude Code Skills
├── api_server.py    # FastAPI Web 服务入口
└── main.py          # 命令行入口
```

## Skills 与 Agent

| 原子 Skill | 功能 |
|---|---|
| `search_knowledge` | 医学知识库语义检索 |
| `recommend_lifestyle` | 生活方式与用药建议 |
| `assess_risk` | 风险等级评估 |
| `analyze_symptoms` | 症状模式分析 |
| `disease_code` | ICD-10 编码查询 |
| `clinical_guideline` | 临床指南检索 |
| `deep_research` | 联网深度研究 |

3 个专业 Agent（ConsultationAgent / DiagnosticAgent / ResearchAgent）都注册全部 7 个原子 Skills，按任务自主选择；`SwarmCoordinator` 负责简单/复杂问题路由，`LeadAgent` 负责任务分解与汇总。另有 9 个 Claude Code Skills（`.claude/skills/`）可单独调用。

## 配置

常用环境变量（未设置时使用括号内默认值）：

| 变量 | 说明 |
|---|---|
| `MEDIX_API_KEY` / `MEDIX_BASE_URL` / `MEDIX_MODEL` | LLM 密钥、地址与模型名（默认取 `config.py`） |
| `MEDIX_ACCESS_TOKEN` | 访问令牌；设置后除 `/api/status` 外所有 API 需 `Authorization: Bearer` 或 `X-Medix-Token` |
| `MEDIX_RATE_LIMIT` | 会诊接口每分钟请求上限（30，`0` 关闭） |
| `MEDIX_TIMEOUT` | 模型请求超时秒数（60） |
| `MEDIX_SESSION_DB` | SQLite 会话库路径（`data/sessions.db`） |
| `MEDIX_AUTO_BACKUP_HOURS` / `MEDIX_BACKUP_KEEP` | 自动备份间隔与保留份数（关闭 / 7） |
| `MEDIX_PRICE_INPUT` / `MEDIX_PRICE_OUTPUT` / `MEDIX_CURRENCY` | 每百万 Token 单价与货币符号（费用展示） |
| `MEDIX_MONTHLY_TOKEN_BUDGET` | 每月 Token 预算（0 不启用） |
| `MEDIX_AUTO_ARCHIVE_DAYS` | 超过 N 天未更新的会话自动归档（0 关闭） |
| `MEDIX_DISABLE_WEB_SEARCH` | 设为 `1` 关闭深度研究的联网搜索 |
| `MEDIX_ALLOWED_HOSTS` 等 | 局域网域名与反向代理信任，详见 [docs/deployment.md](docs/deployment.md) |

**记忆与知识库**：未配置 Mem0 时长期记忆自动降级，仅使用短期记忆；短期记忆默认内存存储，可切换 Redis；知识库使用 Milvus Lite（Windows 自动降级），数据位于 `knowledge/data/`。

## 数据与隐私

MediX 默认在本机运行，但**会诊本身会调用你配置的第三方大模型**：每次提问会把原始问题、档案上下文（年龄/性别/病史/过敏/用药/近期指标等）与最近对话发送给该 LLM。启用 Mem0 时会话摘要与检索问题会发送到 Mem0（命名空间使用哈希，不含档案姓名）；「深度研究」会把查询串发送给第三方搜索引擎（可设 `MEDIX_DISABLE_WEB_SEARCH=1` 关闭）。附件与本地备份不会上传。

| 数据 | 位置 |
|---|---|
| 会话、消息与健康数据 | `data/sessions.db`（SQLite） |
| 短期记忆 | 进程内存，或配置后的 Redis |
| 会诊总结 | `memory/swarm/session_summaries/` |
| 长期记忆 | Mem0（配置后） |
| 本地备份 | `data/backups/*.json`（明文，请勿提交 Git） |
| 就医资料附件 | `data/attachments`（不进入 JSON 备份，需单独备份） |

> 完整的数据流向、删除行为与旧版命名空间清理说明见 [docs/privacy.md](docs/privacy.md)。

## 免责声明

本系统仅供学习和研究使用，不能替代专业医生的诊断和治疗。所有医疗建议仅供参考，如有健康问题请及时就医。

## 许可证

本项目采用 [MIT License](LICENSE)。

## 致谢

- 感谢 [FastAPI](https://fastapi.tiangolo.com/)、[Milvus](https://milvus.io/)、[Mem0](https://mem0.ai/) 等开源项目
- 感谢 [火山引擎](https://www.volcengine.com/) 提供的 LLM API
