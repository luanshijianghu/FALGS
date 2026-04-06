<div align="center">

```
╔═══════════════════════════════════════════════════════════════╗
║                                                               ║
║      ███████╗ █████╗ ██╗      ██████╗  ███████╗              ║
║      ██╔════╝██╔══██╗██║     ██╔════╝ ██╔════╝              ║
║      █████╗  ███████║██║     ██║  ███╗███████╗              ║
║      ██╔══╝  ██╔══██║██║     ██║   ██║╚════██║              ║
║      ██║     ██║  ██║███████╗╚██████╔╝███████║              ║
║      ╚═╝     ╚═╝  ╚═╝╚══════╝ ╚═════╝ ╚══════╝              ║
║                                                               ║
║         Enterprise Multi-Agent Orchestration System          ║
║              企业级多智能体协同系统                         ║
║                                                               ║
╚═══════════════════════════════════════════════════════════════╝
```

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-Latest-FF6B35?style=for-the-badge&logo=langchain&logoColor=white)](https://langchain-ai.github.io/langgraph/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL+pgvector-16+-336791?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/Redis-7+-DC382D?style=for-the-badge&logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Sandbox-2496ED?style=for-the-badge&logo=docker&logoColor=white)](https://www.docker.com/)

[![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)
[![Architecture](https://img.shields.io/badge/Architecture-v7-blueviolet?style=flat-square)](LangGraph-Agents.md)
[![Agents](https://img.shields.io/badge/Agents-File--Driven-orange?style=flat-square)](#-file-driven-agents--文件驱动-agent)
[![Memory](https://img.shields.io/badge/Memory-Race+Mem0-9cf?style=flat-square)](#-memory-system--记忆系统)

**[English](#-overview) · [中文](#-系统概述) · [Architecture Doc 架构文档](LangGraph-Agents.md)**

</div>

---

## ✨ Overview

> *"What if an AI system could be as reliable as a compiler, as observable as a distributed system, and as flexible as a plugin architecture?"*

**FALGS** *(FastAPI + Agent + LangGraph System)* is a production-grade, enterprise multi-agent Q&A orchestration platform. Born from the philosophy of **Agent Harness Engineering** — taming the probabilistic black-box of LLMs into deterministic, auditable, and failure-resistant execution pipelines.

Instead of a single chatbot, FALGS orchestrates a **team of specialized agents** that collaborate, argue, verify, and remember — just like a well-run engineering team.

---

## ✨ 系统概述

> *"如果 AI 系统能像编译器一样可靠、像分布式系统一样可观测、像插件架构一样灵活，会是什么样子？"*

**FALGS** 是一套生产级企业多智能体协同平台，核心理念是 **Agent Harness Engineering（驾驭工程）**：将大模型"不可控的黑盒概率输出"转化为"可控的工程化确定性执行"。

这不是一个聊天机器人，而是一支**专业 Agent 团队**的协同指挥系统——他们会协作、验证、记忆、反思，像一个运转良好的工程团队。

---

## 🏗️ Architecture at a Glance · 架构一览

```mermaid
graph TD
    subgraph CP ["🎛️ Control Plane  管控层"]
        GW["FastAPI Gateway\nRBAC · JWT · Rate-limit"]
        SSE["SSE Stream\n/sessions/chat/stream"]
        CANCEL["POST /{thread_id}/cancel\n用户主动打断"]
    end

    subgraph OL ["🔀 Orchestration Layer  编排层（LangGraph）"]
        RR["⚡ Rule Router\n关键词正则 · Context Normalizer\n< 1ms"]
        SUP["🤖 Supervisor\nLLM 意图路由\nMD5 LRU+TTL Cache"]
        PP["📋 Parallel Planner\nLLM 拆解 · Kahn DAG 校验"]
        A2A["🔗 A2A Coordinator\nDAG 保序 · Bulkhead · Hedge\n结果缓存 · MCP 协商"]
        AG["🤖 Agent × N\nalarm / asset / rule / ...\nReAct max 8 steps\nfile-driven from agents/*.md"]
        REV["✅ Reviewer\nQ_score ≥ 0.90 放行\nfail-open 降级"]
        MEM["🧠 Memory Agent\npgvector + Mem0 双轨写入"]
        HITL["👤 HITL\n人工介入等待"]
    end

    subgraph SB ["🐳 Execution Layer  沙箱层"]
        WAM["⚠️ WAM Simulator\npre-flight 风险推演"]
        DOC["Docker Sandbox\nnobody · no-net · RO-FS · 256MB"]
    end

    GW --> RR
    SSE --> RR
    CANCEL -.->|"取消信号 Redis flag"| AG
    RR -->|"关键词命中"| AG
    RR -->|"无匹配 / 跨域"| SUP
    SUP -->|"单域高置信"| AG
    SUP -->|"并行任务"| PP
    PP --> A2A
    A2A --> AG
    AG --> REV
    REV -->|"通过"| MEM
    REV -->|"重试"| AG
    REV -->|"需人工"| HITL
    AG --> WAM
    WAM -->|"通过"| DOC
    WAM -->|"高风险"| HITL
```

---

## 🌟 Key Features · 核心特性

### 🗂️ File-Driven Agents · 文件驱动 Agent

```yaml
# agents/alarm_admin.md  — 新增一个 Agent 就这么简单
---
name: alarm_admin
display_name: 告警管理专家
description: 负责告警查询、分析、抑制和处置
keywords: [告警, 报警, alarm, alert, 异常, 故障]
capabilities:
  max_react_steps: 6
  structured_output: true
---

你是企业 IT 运维告警专家，负责...
```

> Drop a `.md` file → agent is live. Delete it → agent is gone. Zero Python required.
>
> 放入一个 `.md` 文件 → Agent 立即上线。删除 → 立即下线。无需写任何 Python 代码。

---

### ⚡ Three-Tier Routing · 三级路由

| Tier 层级 | Mechanism 机制 | Latency 延迟 | Use Case 场景 |
|-----------|---------------|-------------|---------------|
| **Rule Router** 规则路由 | Regex keyword match 关键词正则 | **< 1ms** | Single-domain clear intent 单域明确意图 |
| **Supervisor** 监督者 | LLM intent classification (MD5 LRU+TTL cache) | ~200ms (cached: 0ms) | Ambiguous or multi-domain 模糊/跨域 |
| **Dynamic Orchestrator** 动态编排 | pgvector semantic search + load scoring | ~400ms | Low-confidence, capability routing 低置信度/能力路由 |

---

### 🧠 Memory System · 记忆系统

> *"An agent that can't remember its past mistakes is doomed to repeat them. An agent that can't recognize its own limits will confidently give wrong answers."*
>
> *"不记得过去错误的 Agent 注定重蹈覆辙。认不清自身局限的 Agent 会自信地给出错误答案。"*

The memory system has three intertwined philosophies: **self-awareness**, **self-optimization**, and **structured forgetting**.

记忆系统三位一体：**自我意识**、**自我优化**、**有结构地遗忘**。

---

#### 🪞 Self-Awareness · 自我意识

Before executing a single step, every agent **estimates its own competence**:

每个 Agent 在执行第一步之前，先**评估自身胜任度**：

```mermaid
flowchart TD
    REQ(["👤 User Request"])
    CHECK["🔍 _pre_capability_check\nconfidence = f(input, agent keywords, history)"]

    REQ --> CHECK

    CHECK -->|"conf < 0.3"| LOW["💬 Inject A2A hint\n当前任务超出专业范围\n鼓励主动委派给协作 Agent"]
    CHECK -->|"0.3 ≤ conf < 0.8"| MED["⚡ Trigger Memory Race\n三路并行竞速\n用最优记忆增强执行"]
    CHECK -->|"conf ≥ 0.8"| HIGH["✅ Proceed directly\n置信度充足，直接执行"]

    LOW --> EXEC
    MED --> EXEC
    HIGH --> EXEC
    EXEC["🔄 ReAct Loop\nmax_react_steps · PRE-HOOK pipeline"]

    style LOW fill:#fff0f0,stroke:#e88,color:#c33
    style MED fill:#fffbe6,stroke:#d4a,color:#964
    style HIGH fill:#f0fff4,stroke:#6b6,color:#363
    style EXEC fill:#e8f4fd,stroke:#4a90d9
```

`agent_confidence` is written to GraphState — **visible in every Langfuse trace**, enabling post-hoc analysis of where agents felt unsure.

`agent_confidence` 写入 GraphState，**在每条 Langfuse 追踪中可见**，便于事后分析 Agent 在哪里产生了不确定感。

---

#### ⚡ Memory Race · 记忆竞速

When confidence < 0.8 **and** the request contains analytical keywords (分析/诊断/排查/根因/趋势...), three memory strategies race in parallel:

置信度 < 0.8 **且**输入含分析类关键词时，三路记忆策略并行竞速：

```mermaid
flowchart TD
    INP(["👤 User Input\nconf < 0.8 ＋ 分析类关键词触发"])
    SEL["memory_strategy_selector\n门控检查 · 并行预取 N 分支"]

    INP --> SEL

    SEL --> B1["🕐 Branch 1\nrecent_local\n本 Agent 近 7 天\npgvector search"]
    SEL --> B2["🌐 Branch 2\nlongterm_global\n全局长期记忆\n跨会话积累"]
    SEL --> B3["🤝 Branch 3\ncross_agent\n其他 Agent 的经验\nsource_agent ≠ self"]

    B1 --> AGG
    B2 --> AGG
    B3 --> AGG

    AGG["📊 Batch Reviewer\nGroup Relative Scoring\n单次 LLM 批量评分，防自我确认偏差"]
    AGG --> WIN["🏆 Best Answer ✓\nq_score 最高分支写入 GraphState"]

    style B1 fill:#e8f4fd,stroke:#4a90d9
    style B2 fill:#f0f4ff,stroke:#7b8fd4
    style B3 fill:#f4f0ff,stroke:#9b7bd4
    style AGG fill:#fffbe6,stroke:#d4a82f
    style WIN fill:#f0fff4,stroke:#6bbf6b
```

**Fail-safe**: if all branches fail → HITL escalation. Load spike detected (queue ≥ 20) → auto-degrade to N=1.

**故障安全**：全部分支异常 → 升级 HITL。队列积压 ≥ 20 → 自动退化为 N=1。

---

#### 🌱 Self-Optimization · 自我优化（Mem0 双轨写入）

After a response passes the Reviewer, it flows into a **dual-track memory pipeline**:

回答通过评审后，进入**双轨记忆管道**：

```mermaid
flowchart TD
    QA(["📝 Reviewed Q&A\nuser_input + final_response"])

    QA --> TR1
    QA --> TR2

    subgraph TR1 ["🛤️ Track 1 · Raw Write  原始写入"]
        direction LR
        RAW["context / lesson\n整段 Q&A 对"]
        RAW --> PG1[("🗄️ pgvector DB")]
    end

    subgraph TR2 ["🛤️ Track 2 · Mem0 Structured  结构化提取（async）"]
        direction TB
        EX["🔍 EXTRACT\nLLM 提取原子记忆\nmax 5 条 · confidence ≥ 0.5\nfact / preference / entity / pattern"]
        EX --> CO{"🔗 CONNECT\n语义相似度检索\ntop_k = 3, same memory_type"}
        CO -->|"sim ≥ 0.96"| SKIP["⏭️ SKIP\n完全重复，直接丢弃"]
        CO -->|"0.88 ≤ sim < 0.96"| UPD["🔄 UPDATE\n覆盖旧记忆\n保留原 memory ID"]
        CO -->|"0.55 ≤ sim < 0.88\nfact / preference only"| CONF{"⚠️ LLM 矛盾检测\n_check_and_delete_conflicts"}
        CO -->|"sim < 0.55"| INS["✅ INSERT\n全新知识写入"]
        CONF -->|"矛盾"| DEL["🗑️ DELETE outdated\n+ INSERT new\n过时记忆自动清除"]
        CONF -->|"一致/不适用"| INS
        UPD --> PG2
        INS --> PG2
        DEL --> PG2
    end

    PG2[("🧠 pgvector DB\n原子结构化记忆\nKnowledge stays current")]

    style SKIP fill:#f5f5f5,stroke:#bbb,color:#888
    style DEL fill:#fff0f0,stroke:#e88,color:#c33
    style UPD fill:#fffbe6,stroke:#e6c,color:#964
    style INS fill:#f0fff4,stroke:#6b6,color:#363
    style CONF fill:#fff8e1,stroke:#f5a,color:#975
    style PG1 fill:#e8f4fd,stroke:#4a90d9
    style PG2 fill:#e8f4fd,stroke:#4a90d9
```

> **Key insight 核心洞察**: The system doesn't just accumulate memories — it **resolves contradictions automatically**. When a new fact conflicts with an old one, the old memory is deleted before the new one is written. Knowledge stays current, not just growing.
>
> 系统不只是堆积记忆，而是**自动解决矛盾**。新事实与旧记忆冲突时，先删旧再写新。知识库保持鲜活，而不是无限膨胀。

---

#### 📚 Memory Types & Anti-Hallucination · 记忆类型与反幻觉

Not all memories are equal — the system **treats them differently** at injection time:

不同记忆类型注入时有不同的语义标签，**系统区别对待**：

| Type 类型 | Block Label 区块标题 | Can be used directly? 可直接使用？ |
|-----------|---------------------|----------------------------------|
| `lesson` 经验教训 | 【经验教训（可直接应用于本次行为策略）】 | ✅ Yes — behavior guidance, time-agnostic |
| `fact / preference / entity / pattern` | 【历史背景参考（⚠️ 数据可能已过期）】 | ❌ No — must verify via tool call first |

**The golden rule injected into every Agent's system prompt 注入每个 Agent 系统提示的黄金法则**:

```
Every current fact cited in your answer MUST come from a
real-time tool call result in THIS conversation.
Historical memory is background context only — never
state it as current system truth without verification.

你在回答中引用的每一个当前事实，
必须来自本次对话中工具调用的实时返回。
历史记忆仅供背景参考——未经实时查询验证，
禁止将其陈述为当前系统状态。
```

---

### 🔒 Sandbox Execution · 沙箱执行

Every skill script runs in an **ephemeral Docker container** that is:

每个技能脚本都在**一次性 Docker 容器**中运行，该容器：

```mermaid
flowchart LR
    SKILL(["📦 Skill Script\n待执行脚本"])

    SKILL --> AST["🔎 AST Validator\n4项静态检查\n拒绝危险导入/系统调用"]
    AST -->|"通过"| WAM["⚠️ WAM Simulator\nLLM 预推演风险\n评估副作用与影响范围"]
    WAM -->|"低风险"| DOC["🐳 Docker Sandbox\nnobody 用户\n完全断网\n只读文件系统\n256MB 内存上限\n10s 超时"]
    WAM -->|"高风险"| HITL["👤 HITL\n人工审批"]
    HITL -->|"批准"| DOC
    DOC --> OUT(["✅ 执行结果返回 Agent"])

    AST -->|"拒绝"| ERR["❌ 拒绝执行\n返回错误消息\nAgent 可重规划"]

    style AST fill:#fff8e1,stroke:#f5a623
    style WAM fill:#fff0f0,stroke:#e88080
    style DOC fill:#e8f4fd,stroke:#4a90d9
    style HITL fill:#f4f0ff,stroke:#9b7bd4
    style ERR fill:#fff0f0,stroke:#d44,color:#c00
    style OUT fill:#f0fff4,stroke:#6bbf6b
```

---

### 🔄 A2A Collaboration · 跨 Agent 协作

```python
# An agent can request help from another — fully managed
# Agent 可以主动请求其他 Agent 协作，全程受控

await request_collaboration(
    target="asset_admin",
    task="查询IP 192.168.1.100 的资产归属",
    context=current_state
)
# ↑ A2A Coordinator handles: bulkhead · retry · timeout · result cache
# ↑ A2A 协调器负责：舱壁隔离 · 重试 · 超时 · 结果缓存
```

---

### 🧮 Task Complexity → Model Auto-Selection · 任务复杂度自动选模型

> *The right model for the right task — not always the biggest one.*
>
> *每个任务都用对的模型，而不是永远用最贵的。*

When Supervisor scores a task, that `task_complexity` score (0.0 ~ 1.0) **automatically drives model tier selection** across the entire execution chain:

Supervisor 给任务打分后，`task_complexity`（0.0 ~ 1.0）**自动驱动全链路模型档位选择**：

```mermaid
flowchart LR
    SCORE(["📊 task_complexity\n0.0 ~ 1.0\nSupervisor 评分"])

    SCORE -->|"0.0 – 0.33\n简单查询"| FAST["⚡ fast tier\nhaiku\n低延迟 · 低成本\n路由 / 简单问答"]
    SCORE -->|"0.33 – 0.67\n中等任务"| BAL["⚖️ balanced tier\nsonnet  ← default\n评审 / 规划 / 聚合"]
    SCORE -->|"0.67 – 1.0\n复杂分析"| POW["💪 powerful tier\nopus\n多步 ReAct · 跨域推理"]

    BAL -->|"🔁 Reviewer 打回重试\n自动升一档"| POW
    POW -->|"⚠️ 档位故障降级"| BAL
    BAL -->|"⚠️ 档位故障降级"| FAST

    style FAST fill:#f0fff4,stroke:#6bbf6b,color:#2d6a2d
    style BAL fill:#e8f4fd,stroke:#4a90d9,color:#1a4a7a
    style POW fill:#fff0f0,stroke:#d44,color:#8b0000
    style SCORE fill:#fffbe6,stroke:#d4a82f
```

**Dynamic escalation · 动态升档机制**

| Trigger 触发条件 | Action 动作 |
|----------------|------------|
| Reviewer rejects response (retry) | Auto-escalate one tier up 每次打回自动升一档 |
| `capabilities.model_tier: powerful` in agent YAML | Pin to powerful regardless of complexity 强制使用顶级模型 |
| Tier health degrades (errors ≥ threshold) | Auto-fallback to next available tier 档位故障自动降级 |
| Tier health recovers (TTL expired) | Silently restore preferred tier 静默恢复 |

**Priority order · 优先级（高→低）**

```
① Agent YAML  capabilities.model_tier   (per-agent hard pin)
② node_models static mapping             (node-level default)
③ get_by_complexity(task_complexity)     (auto from score)
④ models[0]                              (cheapest fallback)
```

Every execution writes `model_tier_used` into GraphState — visible in Langfuse for cost attribution.

每次执行都将 `model_tier_used` 写入 GraphState，可在 Langfuse 中追溯每次调用的模型档位与成本。

---

### 🤝 Negotiation Network · 协商网络

> *Before any multi-agent task executes, the agents negotiate. Like a pre-flight checklist — eliminate overlap, resolve dependencies, optimize allocation.*
>
> *多 Agent 任务执行前，先协商。像起飞前的检查单——消除重叠、解决依赖、优化分工。*

When A2A Coordinator receives **2 or more tasks**, a **bulletin-board negotiation session** kicks off:

当 A2A 协调器收到 **2 个及以上任务**时，触发**黑板协商会话**：

```mermaid
sequenceDiagram
    participant AC as 🔗 A2A Coordinator
    participant BB as 📋 Bulletin Board
    participant A1 as 🤖 Agent-A
    participant A2 as 🤖 Agent-B
    participant A3 as 🤖 Agent-C

    AC->>BB: Post tasks [T1, T2, T3]

    note over BB: Round 1 开始

    par 并行读取黑板
        A1->>BB: read board
        A2->>BB: read board
        A3->>BB: read board
    end

    A1->>BB: Propose: T2 与 T1 重叠，重分配给 A1
    A3->>BB: Propose: T3 依赖 T1，需排序

    note over BB: Round 2 — 黑板已更新，重新评估

    par 并行读取更新后黑板
        A1->>BB: read board
        A2->>BB: read board
        A3->>BB: read board
    end

    note over BB: Round 3 — 无新提案，收敛 ✓

    BB->>AC: 优化后的任务分配方案
    AC->>AC: DAG 保序调度执行
    note over AC: negotiation_rounds + negotiation_plan\n写入 GraphState → Langfuse 可追溯
```

**Protocol design · 协议设计**

| Aspect 方面 | Design 设计 |
|------------|------------|
| Format 格式 | MCP tool schema（标准化报文，便于未来升级为真实 MCP 传输）|
| Transport 传输 | In-process direct LLM call（进程内直接调用，绕过 STDIO/SSE 复杂生命周期）|
| Pattern 模式 | Bulletin board（黑板模式，所有 Agent 读写同一共享状态）|
| Max rounds 最大轮数 | Configurable, default **3 rounds** 可配置，默认 3 轮 |
| Timeout 超时 | Configurable, default **15s** 可配置，默认 15s |
| Fail-safe 故障安全 | On failure/timeout → original tasks proceed, **negotiation never blocks execution** 失败/超时 → 原始任务直接执行，协商绝不阻塞主流程 |
| Observability 可观测 | `negotiation_rounds` + `negotiation_plan` written to GraphState + Langfuse trace 协商轮数和最终方案写入 GraphState，可追溯 |

---

### 📊 Full Observability · 全链路可观测性

```mermaid
mindmap
  root(("📡 Every Request\n每次请求"))
    TraceID["🔖 Unique TraceID\n唯一链路追踪 ID"]
    Langfuse["🌲 Langfuse Span Tree\n全节点调用树"]
    Latency["⏱️ Per-node Latency\n每节点耗时指标"]
    Tokens["🪙 Token Breakdown\nInput / Output 消耗明细"]
    Confidence["🎯 Agent Confidence\nagent_confidence 置信度分"]
    LLMTiming["🤖 LLM Call Timing\nlatency_ms · DEBUG 级日志"]
    ModelTier["📈 model_tier_used\n模型档位追踪 · 成本归因"]
```

---

## 🚀 Quick Start · 快速开始

### Prerequisites · 前置条件

```bash
# Required services · 必要服务
docker compose up -d     # PostgreSQL + pgvector + Redis

# Python environment · Python 环境
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### Configuration · 配置

```bash
cp .env.example .env
```

```env
# .env — fill in your keys · 填入真实密钥
DATABASE_URL=postgresql+asyncpg://user:pass@localhost/falgs
REDIS_URL=redis://localhost:6379/0

ANTHROPIC_API_KEY=sk-ant-...       # or OpenAI / Azure
LANGFUSE_PUBLIC_KEY=pk-lf-...      # optional, for observability

JWT_SECRET_KEY=your-256-bit-secret
```

### Launch · 启动

```bash
# Database migrations · 数据库迁移
alembic upgrade head

# Start server · 启动服务
uvicorn src.main:app --reload --port 8000

# API docs available at · 接口文档
open http://localhost:8000/docs
```

### Add Your First Agent · 添加你的第一个 Agent

```bash
# Just create a markdown file! · 只需创建一个 Markdown 文件！
cat > agents/my_agent.md << 'EOF'
---
name: my_agent
display_name: 我的专属助手
description: 处理XX业务领域的查询
keywords: [XX, YY, ZZ]
temperature: 0.3
---

你是一个专业的XX领域助手...
EOF

# Sync to DB and hot-reload · 同步到数据库并热更新
curl -X POST http://localhost:8000/admin/agents/sync
# Done! Your agent is now live · 完成！Agent 已上线
```

---

## 📂 Project Structure · 目录结构

```
AgentsLangGraph/
│
├── agents/                    # Agent definitions (just .md files!)
│   ├── alarm_admin.md         #   告警管理 Agent
│   ├── asset_admin.md         #   资产管理 Agent
│   └── rule_admin.md          #   规则管理 Agent
│
├── skills/                    # Skill definitions + scripts
│   └── {skill_name}/
│       ├── skill.md           #   元数据声明
│       └── skill.py           #   执行脚本（沙箱内运行）
│
├── src/
│   ├── main.py                # FastAPI entry point
│   ├── config.py              # Pydantic settings (SecretStr)
│   ├── agent_loader.py        # File-driven agent loading
│   │
│   ├── graph/
│   │   ├── builder.py         # LangGraph compilation
│   │   ├── state.py           # GraphState (core data contract)
│   │   ├── edges.py           # Conditional routing edges
│   │   └── nodes/             # All graph nodes
│   │       ├── rule_router.py
│   │       ├── supervisor.py
│   │       ├── parallel_planner.py
│   │       ├── a2a_coordinator.py
│   │       ├── memory_strategy_selector.py
│   │       ├── memory_race_aggregator.py
│   │       ├── reviewer.py
│   │       └── memory_agent.py
│   │
│   ├── memory/                # Memory subsystem
│   │   ├── pgvector_store.py  # Vector similarity search
│   │   └── mem0_pipeline.py   # Structured memory (Extract-Connect-Learn)
│   │
│   ├── llm/
│   │   ├── factory.py         # Multi-provider LLM factory
│   │   └── unified_provider.py
│   │
│   ├── sandbox/               # Execution isolation
│   │   ├── interceptor.py
│   │   └── local_executor.py
│   │
│   └── mcp/                   # MCP tool integration
│       ├── gateway.py
│       └── tool_adapter.py
│
├── alembic/                   # Database migrations
├── mcp_servers.yaml           # External MCP server config
├── llm_models.yaml            # Multi-tier model configuration
└── LangGraph-Agents.md        # Full architecture document (中文)
```

---

## 🧪 Testing · 测试

```bash
# Unit tests (no external deps) · 单元测试（无需外部依赖）
pytest tests/unit/ -v

# Integration tests (requires LLM API key) · 集成测试
pytest tests/integration/ -m integration

# End-to-end tests (full environment) · 端到端测试
pytest tests/e2e/ -m e2e
```

---

## 🔧 Advanced Configuration · 高级配置

### Multi-Tier LLM · 多档模型配置

```yaml
# llm_models.yaml — configure fast/balanced/powerful tiers
tiers:
  fast:
    model: claude-haiku-4-5
    context_window: 200000
  balanced:
    model: claude-sonnet-4-6      # default
    context_window: 200000
  powerful:
    model: claude-opus-4-6
    context_window: 200000

auto_upgrade:
  threshold: 0.4                  # supervisor_confidence < 0.4 → upgrade tier
```

### Per-Agent Capabilities · 每个 Agent 独立能力声明

```yaml
# In any agents/*.md front matter
capabilities:
  memory_injection: true          # 检索并注入历史记忆
  experience_memory: true         # 参与 Memory Race
  structured_output: false        # 强制 JSON 格式输出
  max_react_steps: 8              # 覆盖 ReAct 最大步数
  model_tier: balanced            # fast / balanced / powerful
```

---

## 🛡️ Security · 安全设计

| Mechanism 机制 | Implementation 实现 |
|---------------|---------------------|
| Authentication 认证 | JWT (jti whitelist in Redis) |
| Authorization 授权 | RBAC + resource-level IDOR guard |
| Rate Limiting 限流 | Token bucket (Redis), 5 failures → 15min lockout |
| Sandbox 沙箱 | Docker: nobody + no-net + RO-FS + 256MB |
| Input Validation 输入校验 | Semantic safety gateway (vector + LLM dual-layer) |
| Secret Management 密钥管理 | Pydantic SecretStr, env-only injection |
| Skill Validation 技能校验 | AST 4-check pre-validation before execution |

---

## 📈 Design Constraints · 工程约束

These are not aspirations — they are enforced by code:

这些不是目标，而是代码强制执行的硬约束：

```
Q_score ≥ 0.90      Reviewer passes responses (fail-open degrades gracefully)
retry ≤ 3           Maximum reviewer retry cycles before HITL
recursion ≤ 15      LangGraph recursion limit (deadlock prevention)
token ≤ 0.8×Tmax   Context trimmer kicks in at 80% of context window
sandbox ≤ 256MB     Docker memory hard limit
sandbox ≤ 10s       Execution timeout
Redis TTL = 30s     Distributed lock max hold time
A2A depth ≤ 3       Maximum agent-to-agent delegation depth
```

---

## 📚 Documentation · 文档

| Document | Description |
|----------|-------------|
| **[LangGraph-Agents.md](LangGraph-Agents.md)** | 完整架构设计文档（中文，14章 + 附录时序图）|
| `agents/*.md` | Agent 定义与 capability 声明 |
| `skills/*/skill.md` | Skill 元数据与权限声明 |
| `http://localhost:8000/docs` | FastAPI Swagger UI（运行时可用）|

---

## 🤝 Contributing · 贡献

The simplest contribution: **write a new Agent**.

最简单的贡献方式：**写一个新的 Agent**。

```bash
# 1. Create agent definition
vim agents/your_domain.md

# 2. Test locally
uvicorn src.main:app --reload
curl -X POST http://localhost:8000/admin/agents/sync

# 3. Send a test message
curl -X POST http://localhost:8000/sessions/chat \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"message": "测试消息", "thread_id": "test-001"}'
```

---

<div align="center">

**Built with ❤️ using [LangGraph](https://langchain-ai.github.io/langgraph/) · [FastAPI](https://fastapi.tiangolo.com/) · [pgvector](https://github.com/pgvector/pgvector)**

*Agent Harness Engineering — 让 AI 像工程系统一样可控*

---

*For the full architecture deep-dive, read [LangGraph-Agents.md](LangGraph-Agents.md)*

</div>
