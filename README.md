# 言据（Yanju RAG）· 可审计的 Agent 事实层与多跳知识库

[![tests](https://github.com/gaozhe114514/yanju-rag/actions/workflows/tests.yml/badge.svg)](https://github.com/gaozhe114514/yanju-rag/actions/workflows/tests.yml)

> **一个可审计、会自愈、能给任意 Agent 当可信记忆体的企业知识库**：答得出来就带逐字原文引用，答不出来就明说并记缺口。

**当前版本 `v0.87.0`** ｜ **514 条单元测试全绿** ｜ **在线演示**：[http://101.42.26.64/](http://101.42.26.64/) ｜ Python 3.11 · FastAPI · LangGraph · MCP · PostgreSQL 16 + pgvector · 单文件零构建前端

![言据问答首页（反重力 Catppuccin 主题）](docs/screens/home-catppuccin-1440.png)

---

## 为什么做「言据」

普通 RAG 问答在企业真实场景里常有四个痛点：**幻觉编造引用、跨文档多跳漏证据、新旧制度冲突无人察觉、外部 Agent 无法复用可信知识**。

言据围绕「**可验证（Verifiable）**」与「**可自愈（Self-Healing）**」构建完整工程闭环：
- **Agent 只做编排，不碰事实**：LangGraph 状态图 + 原生 Function Calling 决定直答、实时工具或检索知识库；一旦进入 `search_kb`，强制经过拒答闸门与逐字引用校验，任何路径都无法绕过。
- **三层知识图谱反哺检索**：将 `Wiki 页面 — 实体 — 原文片段` 构成有机力导向图谱，支持在前端点击节点滑出右侧详情边栏浏览，并在检索阶段沿共享实体与双向内链做 1–2 跳跨文档证据展开。
- **原生 MCP 可信事实层**：内置标准 JSON-RPC 2.0 MCP Server（`stdio` + `POST /mcp`），可直接挂载给 Claude Code / Cursor 做防幻觉检索与 `verify_claim` 声明核查。
- **内置可体验语料**：默认知识库内置 12 篇公开示例（免登录只读）；公司知识库预置 18 篇多领域企业制度与研发规范（含新旧差旅标准冲突样本，登录后全员可读、管理员可维护）。

---

## 界面一览

| 有机力导向知识图谱与右侧详情边栏 | 多级目录知识库工作台（18 篇公司规范） |
|---|---|
| <img src="docs/screens/graph-drawer-1440.png" width="100%" alt="有机知识图谱与右侧详情边栏"> | <img src="docs/screens/library-docs-1440.png" width="100%" alt="多级目录知识库工作台"> |

| 知识库健康体检：跨文档冲突侦测与 `verify_claim` | 在线问答与防幻觉闭环流程图 |
|---|---|
| <img src="docs/screens/health-check-1440.png" width="100%" alt="知识库健康体检与冲突侦测"> | <img src="docs/screens/workflow-archify-1440.png" width="100%" alt="可验证问答与多跳检索流程图"> |

---

## 核心能力

| 模块 | 实现机制 |
|---|---|
| **LangGraph 有界编排** | `plan → agent(原生函数调用，最多 2 轮) → search_kb → gate → generate(强制 JSON) → verify(逐字校验) → retry(限 1 次) / refuse`；流式 SSE 校验未过自动发 `reset` 清空重试；线程记忆支持内存与 PostgreSQL `PostgresSaver` checkpoint |
| **混合检索 + 图谱多跳** | 进程内中文 bigram BM25 + `pgvector` HNSW 向量（`bge-small-zh-v1.5`）→ RRF 融合 → `bge-reranker-v2-m3` Cross-Encoder 精排 → Wiki-Graph 1–2 跳跨文档证据展开（输出可回跳原文的 `evidence_path`） |
| **防幻觉硬约束** | 生成强制 JSON；每条引用 `quote` 须逐字命中原文 chunk（去空白 ≥ 6 字），首次不过改写查询重检 1 次，仍不过直接拒答并落库 `gap_log` |
| **原生 MCP 事实层** | JSON-RPC 2.0（`stdio` + HTTP `POST /mcp`），暴露 `ask_verified`、`verify_claim`（三态声明核查）、`search_kb`、`list_collections`、`read_wiki`、`query_graph` 共 6 个工具 |
| **健康体检与自愈** | 跨文档定量标准与规则极性冲突侦测（并排逐字原文对照）、历史拒答盲区聚类与一键回放自愈验证、单条声明实时核查 |
| **多格式进料与权限** | 支持 PDF / Word / Excel / PPT / Markdown / HTML / 图片本地 OCR 与结构化表格提取；支持多级文件夹真树、每库独立切片参数、编辑版本对比、默认/公司/个人三类可见性隔离 |

---

## 离线基准评测（零 API Key，一键可复现）

基于 18 篇企业文档（49 原文片段）与本地真实 `BAAI/bge-small-zh-v1.5` + `BAAI/bge-reranker-v2-m3` 模型实测：

```bash
# 全链路基准评测（36 单跳 + 12 库外负样本 + 10 声明核查 + 10 引用防幻觉 + 冲突侦测）
py -3.11 scripts/eval_benchmark.py

# 跨文档多跳与声明核查专项评测
py -3.11 scripts/eval_innovations.py
```

### 1. 单跳检索对比（36 题，含标准问法与口语同义改写）

| 检索方案 | Recall@1 | Recall@3 | MRR@3 | CPU P50 耗时 | 说明 |
|---|---:|---:|---:|---:|---|
| 仅 BM25（中文 bigram） | 94.4% | 100.0% | 0.972 | 0.1 ms | 词面精准，口语改写偶有首条偏移 |
| Hybrid（BM25 + `bge-small-zh-v1.5` + RRF） | 88.9% | 100.0% | 0.944 | 11.6 ms | 候选召回全覆盖，但 RRF 排序受词面/语义权重影响 |
| **Hybrid + Cross-Encoder（`bge-reranker-v2-m3`）** | **100.0%** | **100.0%** | **1.000** | 8049 ms | Top-1 较 BM25 提升 **+5.6pp**，较 RRF 提升 **+11.1pp**；配合弱证据跳过与 24h 版本缓存控延迟 |

### 2. 防幻觉、多跳与冲突侦测实测

| 评测维度 | 测试集 | 实测结果 |
|---|---|---|
| 拒答闸门（`hybrid-ce`，阈值 0.25） | 12 库外负样本 + 36 库内正样本 | 库外拒答率 **100.0% (12/12)**，库内误拒率 **2.8% (1/36)** |
| 引用逐字校验（`verify_payload`） | 5 合法引用 + 5 编造/篡改/过短/错配 | 合法通过 **100% (5/5)**，幻觉拦截 **100% (5/5)** |
| 跨文档多跳完整召回（top-2 上下文） | `scripts/eval_innovations.py` | 单跳 `67% (2/3)` → **Wiki-Graph 多跳 `100% (3/3)`** |
| 声明事实核查（`verify_claim`） | 专项集（5 条）/ 企业全库集（10 条） | **100% (5/5)** / **80% (8/10)**（三态：`supported / contradicted / unsupported`） |
| 跨文档规则冲突侦测 | 18 篇公司制度库 | 精准检出 2026 新版 vs 2025 旧版差旅住宿标准冲突并定位双方原文 |

---

## 三联工程：事实层 / 执行层 / 评测层

- **言据（本项目）**：可审计的事实层，回答必须逐字回到原文；通过 MCP 把 `search_kb`、`ask_verified`、
  `verify_claim`、`read_wiki`、`query_graph` 等能力开放给其他 Agent。
- **值守（[ops-copilot](https://github.com/gaozhe114514/ops-copilot)）**：高危变更受控的执行层，排查时通过
  `YANJU_MCP_URL` 调言据检索故障规范，MCP 不可达时降级到内置 Runbook。
- **衡据（[hengju-evalops](https://github.com/gaozhe114514/hengju-evalops)）**：数据治理与 7 维评测层，
  通过 `yanju_http` 适配器对言据跑真实基准，检查引用、拒答、幻觉、延迟与成本。

真实联调路径：`文档 → 衡据治理/数据集 → 言据知识库与 Wiki/实体图谱 → 值守诊断（MCP 取规范）→ 审批执行 → 衡据评测/Badcase 回流`。

2026-12-10 真实基准：言据公司知识库跑 7 条 RAG 用例，通过 **5/7**、幻觉率 **0%**、拒答准确率 **100%**；
两条失败分别是知识缺口（search-service 内存泄漏未覆盖）和回答未写出「审批」二字，记录在衡据评测库里。

## 关键工程选型与取舍

| 选型项 | 当前方案 | 为什么这么选（2C4G 生产约束） |
|---|---|---|
| 业务库 + 向量库 | **PostgreSQL 16 + pgvector（HNSW）** | 单库统一承载知识库、权限、会话 checkpoint 与 512 维向量，免去维护独立 Milvus/Qdrant 集群的内存与同步开销 |
| 中文词面检索 | **应用进程内中文 bigram BM25** | 省去 Postgres `zhparser` 分词扩展运维成本，数万片段以内毫秒级响应（P50 0.1 ms） |
| 向量与精排 | **`bge-small-zh-v1.5` + `bge-reranker-v2-m3`** | CPU 仅精排 top-10 候选；双路均弱证据时跳过精排直达拒答闸门；按检索模式/模型/库版本隔离 24h 缓存，兼顾精度与响应时间 |
| 可信输出 | **强制 JSON + 逐字校验 + 限 1 次重试** | 拒绝“大概一致”的软评估；引用必须逐字命中原文片段，宁可拒答写缺口日志也不放行幻觉 |
| 前端架构 | **`web/index.html` 单文件零构建** | 零打包依赖、部署即生效；反重力 Catppuccin 雾灰白默认主题 + 石墨/雪白/琉璃四套即时换肤，桌面与手机一套页面 |

更多架构与数据模型细节见 [架构设计](docs/架构设计.md)、[Agent 层](docs/Agent层.md) 与 [存储层](docs/存储层.md)。

---

## 快速开始

### 1. Docker 一键部署（含 PostgreSQL + pgvector）

```bash
cp .env.example .env          # 配置 DEEPSEEK_API_KEY / POSTGRES_PASSWORD（公网按需设 KB_ACCESS_TOKEN）
mkdir -p logs && sudo chown -R 1000:1000 logs
docker compose up -d --build
curl -s http://127.0.0.1:8000/health
```

### 2. 本地预览与测试（Python 3.11）

```bash
# 本地启动（未配 API Key 自动走抽取式 mock，可完整体验链路与界面）
py -3.11 -m uvicorn api.app:app --host 127.0.0.1 --port 8011 --reload

# 全量单元测试（514 条）
py -3.11 -m unittest discover -s tests -t .
```

### 3. 作为 MCP Server 接入 Claude Code / Cursor

```json
{
  "mcpServers": {
    "yanju": {
      "command": "python",
      "args": ["-m", "mcp_server"]
    }
  }
}
```

---

## 目录结构

```text
agent/       LangGraph 状态图、原生函数调用循环、工具与线程记忆（内存 / Postgres）
answer/      拒答闸门、强制 JSON 生成、逐字引用校验、版本隔离缓存、表格统计与文档创作
api/         FastAPI 路由、账号权限、并发槽位与限流、缺口反馈、MCP HTTP 与健康体检接口
kb/          默认/公司/个人知识库、多格式解析与本地 OCR、自动 Wiki/实体图谱、冲突侦测与自愈
mcp_server/  标准 JSON-RPC 2.0 MCP Server（stdio / HTTP）与 verify_claim 声明核查器
retrieval/   中文 bigram BM25、pgvector 向量召回、RRF 融合、Cross-Encoder 精排与 Wiki-Graph 多跳
db/          PostgreSQL + pgvector 数据模型与迁移
scripts/     离线全链路基准评测（eval_benchmark.py / eval_innovations.py）
web/         单文件零构建前端（反重力 Catppuccin v4.0 主题、有机知识图谱与右侧详情边栏）
tests/       514 条单元与接口测试
```

## 文档导航

| 文档 | 内容 |
|---|---|
| [设计规范](design.md) | 配色、字体、间距、组件与布局规范 |
| [架构设计](docs/架构设计.md) | 在线链路、分层架构、数据模型与核心设计决策 |
| [Agent 层](docs/Agent层.md) | LangGraph 状态图、原生工具调用、线程记忆与 SSE 事件 |
| [功能说明](docs/功能说明.md) | 产品框架、三类知识库权限、文件进料与跨设备同步 |
| [在线问答与接口](docs/接口.md) | HTTP 接口一览、访问口令、限流与缓存策略 |
| [存储层](docs/存储层.md) | PostgreSQL + pgvector 表结构与索引设计 |
| [部署指南](docs/部署.md) | ECS Docker + Nginx 部署、热更新与历次上线记录 |
