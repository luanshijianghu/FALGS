# 企业级多智能体协同问答系统 — 架构设计文档

> 本文档基于代码实际实现状态编写，完整覆盖多轮迭代后的最终架构。
---


## 目录

1. [系统概述与设计理念](#一系统概述与设计理念)
2. [总体架构](#二总体架构)
3. [图编排拓扑](#三图编排拓扑)
4. [数据契约（GraphState）](#四数据契约graphstate)
5. [路由与调度层](#五路由与调度层)
   - [5.1 规则路由器与上下文规范化](#51-规则路由器rule-router与-context-normalizer)
   - [5.2 Supervisor 意图路由](#52-supervisor-意图路由)
   - [5.3 并行规划器](#53-并行规划器parallel-planner)
   - [5.4 动态编排器](#54-动态编排器dynamic-orchestrator)
6. [Agent 执行层](#六agent-执行层)
   - [6.1 文件驱动 Agent 管理](#61-文件驱动-agent-管理)
   - [6.2 业务 Agent 执行流程（ReAct）](#62-业务-agent-执行流程react)
   - [6.3 能力声明（capabilities）](#63-能力声明capabilities)
   - [6.4 PRE-HOOK 函数架构](#64-pre-hook-函数架构)
   - [6.5 统一工具注册表（Tool Registry）](#65-统一工具注册表tool-registry)
   - [6.6 用户主动取消](#66-用户主动取消cancel-manager)
   - [6.7 LLM 多档模型配置](#67-llm-多档模型配置)
7. [A2A 协作与并发控制](#七a2a-协作与并发控制)
   - [7.1 A2A 跨智能体协作](#71-a2a-跨智能体协作)
   - [7.2 自适应并发信号量（AdaptiveSemaphore）](#72-自适应并发信号量adaptivesemaphore)
   - [7.3 MCP 微观协商](#73-mcp-微观协商)
   - [7.4 内联并行 A2A（同批工具调用并发执行）](#74-内联并行-a2a同批工具调用并发执行)
8. [技能执行与安全机制](#八技能执行与安全机制)
   - [8.1 技能沙箱](#81-技能沙箱)
   - [8.2 WAM 预推演](#82-wam-预推演wam-simulator)
   - [8.3 执行层技能白名单](#83-执行层技能白名单)
   - [8.4 Skill 幂等调用缓存](#84-skill-幂等调用缓存)
9. [质量保证](#九质量保证)
   - [9.1 评审器](#91-评审器)
   - [9.2 HITL 人工介入](#92-hitl-人工介入)
10. [记忆层](#十记忆层)
    - [10.1 上下文工程与记忆](#101-上下文工程与记忆)
    - [10.2 Memory Race（记忆竞速）](#102-memory-race记忆竞速)
    - [10.3 Mem0 结构化记忆管道](#103-mem0-结构化记忆管道)
    - [10.4 记忆反幻觉防护](#104-记忆反幻觉防护)
11. [API 接口规范](#十一api-接口规范)
    - [SSE 流式推送](#sse-流式推送)
12. [目录结构](#十二目录结构)
13. [可观测性设计](#十三可观测性设计)
14. [架构决策记录](#十四架构决策记录)
- [附录：关键流程时序图](#附录关键流程时序图)

---

## 一、系统概述与设计理念

### 1.1 核心理念

本系统采用 **"管控层 + 图编排层 + 沙箱执行层"** 三层解耦架构，遵循 **Agent Harness Engineering（驾驭工程）** 核心理念：将大模型"不可控的黑盒概率输出"转化为"可控的工程化确定性执行"。

| 设计原则 | 说明 |
|---------|------|
| **文件驱动（File-Driven）** | Agent 定义存于 `agents/*.md`，文件存在即启用，零 Python 代码即可扩展新 Agent |
| **沙箱隔离（Sandbox Isolation）** | 所有脚本在 Docker 容器内隔离运行，用完即毁；受信任脚本支持本地直接执行 |
| **内存热缓存（In-Memory Cache）** | Skill 元数据及脚本内容启动时预读入内存，运行时零磁盘 I/O |
| **最小权限（Least Privilege）** | 沙箱以 `nobody` 用户运行，只读文件系统，完全断网 |
| **故障隔离（Bulkhead）** | 每个目标 Agent 独立 AdaptiveSemaphore，单 Agent 故障不跨域扩散 |
| **用户可控（User-Cancellable）** | 双层取消机制，用户随时中断正在执行的图，无需等待超时 |

### 1.2 技术栈

| 层级 | 技术选型 | 用途 |
|------|---------|------|
| API 层 | Python 3.11 + FastAPI | 高并发接入、RBAC、热更新管理、SSE 流式推送 |
| 编排层 | LangGraph | 图状态机，recursion_limit=15 防死锁，Send API 原生并行 |
| 关系数据库 | PostgreSQL + asyncpg | RBAC、Agent/Skill 注册表、LangGraph Checkpointer |
| 向量存储 | pgvector（PostgreSQL 扩展） | 跨会话长期记忆，1536 维 IVFFlat 索引 |
| 缓存/协调 | Redis | JWT jti 白名单、热更新 Pub/Sub、令牌桶限流、取消标志 |
| 可观测性 | Langfuse + Prometheus | 全链路 TraceID、节点耗时、Token 消耗、并发健康指标 |
| 沙箱执行 | Docker SDK / LocalExecutor | 技能脚本隔离执行（受信任脚本可本地执行） |
| 配置管理 | Pydantic BaseSettings | 所有密钥使用 SecretStr，通过 .env 注入 |
| 日志 | structlog | 结构化日志，key=value 格式 |
| MCP | mcp>=1.0.0 | 外部工具集成（STDIO/SSE 长生命期连接管理）；微观协商协议 schema |

---

## 二、总体架构

```mermaid
graph TD
    subgraph 管控层_Control_Plane
        UI[用户前端 / Stop 按钮]
        GW[FastAPI 网关\n语义安全网关 + RBAC]
        SSE[SSE 流式端点\nPOST /sessions/chat/stream]
        Cancel[POST /thread_id/cancel\n用户主动打断]
        PG[(PostgreSQL\nRBAC + 注册表 + Checkpointer)]
        Redis[(Redis\n限流 + 热更新 + 取消标志)]

        UI -->|REST| GW
        UI -->|SSE| SSE
        UI -->|Stop 按钮| Cancel
        GW <--> PG
        GW <--> Redis
    end

    subgraph 图编排层_LangGraph_Orchestration
        State[GraphState\n全局数据契约]
        RR{rule_router\n关键词正则快速路由\nContext Normalizer\n跨域上下文门控}
        SUP{supervisor\nLLM 意图路由\nMD5 LRU+TTL 缓存\nconfidence 写入 state}
        DO[dynamic_orchestrator\n 语义能力搜索\n负载均衡 + 综合评分]
        PP[parallel_planner\nLLM 拆解 + Kahn 环检\n双路径分流]
        AgentN[业务 Agent × N\n动态加载自 agents/*.md\nReAct 最多 8 步\nMCP 工具注入 + AgentMonitor 汇报]
        PA[parallel_aggregator\nSend API fan-in\n低置信度标注 + LLM 合成]
        A2A[a2a_coordinator\n两层权限校验\n舱壁 + 熔断 + 退避 + 截止时间\nDAG 保序调度 + 投机执行 + 结果缓存\n 预飞行 MCP 微观协商]
        Rev[reviewer\nQ_score ≥ 0.90 放行\nfail-open 降级]
        Mem[memory_agent\npgvector 写入]
        HITL[hitl\n人工介入等待]
        CM[cancel_manager\n双层取消\nasyncio.Task + Redis flag]

        GW --> RR
        SSE --> RR
        Cancel --> CM
        CM -->|Task.cancel| AgentN
        CM -->|Redis flag| AgentN
        RR -->|命中| AgentN
        RR -->|未命中| SUP
        SUP -->|高置信度 ≥0.4| AgentN
        SUP -->|低置信度 <0.4 未知意图| DO
        SUP -->|跨域 ≥0.7| PP
        DO -->|能力搜索 + 负载评分| AgentN
        PP -->|有依赖| A2A
        PP -->|全独立 Send| AgentN
        AgentN -->|parallel_task_id| PA
        AgentN -->|a2a_requests| A2A
        AgentN -->|cancelled=True| END_C[END\n取消]
        AgentN -->|正常| Rev
        PA --> Rev
        A2A --> Rev
        Rev -->|Q<0.90 retry<3| AgentN
        Rev -->|retry≥3| HITL
        Rev -->|Q≥0.90| Mem
        Mem --> END[END]
        HITL --> END
    end

    subgraph MCP_基础设施_MCP_Infrastructure
        MCPGW[MCPGateway\nSTDIO/SSE 长生命期连接\nmcp_servers.yaml 配置]
        CapReg[CapabilityRegistry\npgvector 语义搜索\n关键词降级 + 全量兜底]
        AgMon[AgentMonitor\nRedis 实时负载追踪\n busy/queue/token_rate/errors]
        MNS[MicroNegotiationSession\nbulletin board 协商\nmax_rounds=3 timeout=15s]

        AgentN -->|load 汇报| AgMon
        DO --> CapReg
        DO --> AgMon
        A2A --> MNS
        MCPGW -->|tools 注入| AgentN
    end

    subgraph 并发控制层_Concurrency_Harness
        Sem[AdaptiveSemaphore × N\n每个目标 Agent 独立实例\n滑动窗口错误率缓存计算]
        CB[三态熔断器\nCLOSED → OPEN → HALF_OPEN\nrecovery_timeout=30s]
        BP[背压保护\nmax_queue_depth=50\n超限 → BackpressureError]
        Prom[Prometheus Gauge × 5\ncircuit_state / error_rate\nin_use / limit / waiting]

        A2A --> Sem
        Sem --> CB
        Sem --> BP
        Sem --> Prom
    end

    subgraph 技能执行层_Skill_Sandbox
        Interceptor[SkillInterceptor\n内存缓存 script_content + ext]
        WAM[WAM Simulator\nLLM 预推演\nAPPROVE / REJECT / REVIEW]
        Docker[DockerSandboxExecutor\n完全隔离\nnetwork=none nobody 256MB]
        Local[LocalExecutor\n本地执行\n受信任脚本 / sandbox_enabled=False]
        TG[ToolGuard\nPrompt 注入过滤 + 8KB 截断]

        AgentN -->|call_skill| Interceptor
        Interceptor -->|risk_level=high| WAM
        WAM -->|APPROVE| Docker
        WAM -->|APPROVE| Local
        WAM -->|REJECT| AgentN
        WAM -->|REVIEW| HITL
        Interceptor -->|low/medium| Docker
        Docker --> TG
        Local --> TG
        TG --> State
    end

    subgraph 记忆层_Memory_Plane
        MSS[memory_strategy_selector\n门控+并行预取N分支\n负载退化 N=1]
        MRA[memory_race_aggregator\nBatch Reviewer\nGroup Relative Scoring]
        VectorDB[(pgvector\n长期记忆 1536维 IVFFlat\ncontext/lesson/fact/preference/entity)]
        Mem0Pipe[Mem0Pipeline\nExtract-Connect-Learn\n原子记忆提取+语义去重]

        SUP -->|业务Agent目标| MSS
        MSS -->|Send×N 扇出| AgentN
        AgentN -->|memory_race_branch_id非空| MRA
        MRA --> Rev
        Mem <--> VectorDB
        Mem --> Mem0Pipe
        Mem0Pipe <--> VectorDB
    end
```

---

## 三、图编排拓扑

### 3.1 节点路由全图

```mermaid
flowchart TD
    Start([用户请求\nGateway 预过滤]) --> RR

    subgraph 路由层
        RR[rule_router\n关键词/正则快速匹配]
        SUP[supervisor\nLLM 意图路由\n写入 supervisor_confidence]
        DO[dynamic_orchestrator\n能力搜索 + 负载评分]
    end

    subgraph 记忆策略层
        MSS[memory_strategy_selector\n门控+预取N分支\n负载退化]
        MRA[memory_race_aggregator\nBatch Reviewer Fan-in]
    end

    subgraph 调度层
        PP[parallel_planner\nLLM 拆解 + Kahn DAG 校验]
        A2A[a2a_coordinator\nDAG 调度 + 并发控制\n MCP 微观协商]
        AGG[parallel_aggregator\nSend API fan-in]
    end

    subgraph 执行层
        AGT[业务 Agent × N\nReAct max 8 步\nMCP 工具注入]
        SE[skill_executor\nWAM Sim → 沙箱执行]
    end

    subgraph 质量层
        Rev[reviewer\nQ-score ≥ 0.90]
        Mem[memory_agent\n双轨写入\nRaw Q&A + Mem0结构化]
        HITL[hitl\n人工介入]
    end

    RR -->|关键词命中| AGT
    RR -->|未命中| SUP
    SUP -->|高置信度/已知意图| MSS
    SUP -->|跨域 confidence≥0.7| PP
    SUP -->|低置信度 <0.4 + 未知意图| DO
    SUP -->|hitl_required=True| HITL
    DO -->|能力匹配 + 负载最优| MSS
    MSS -->|不触发竞速| AGT
    MSS -->|Send×N 竞速扇出| AGT
    PP -->|任务有 depends_on| A2A
    PP -->|全部独立 Send API| AGT
    AGT -->|cancelled=True| EC([END 取消])
    AGT -->|memory_race_branch_id 非空| MRA
    AGT -->|parallel_task_id 非空| AGG
    AGT -->|skill_name 非空| SE
    AGT -->|a2a_requests 非空| A2A
    AGT -->|正常路径| Rev
    MRA --> Rev
    SE --> Rev
    AGG --> Rev
    A2A --> Rev
    Rev -->|Q≥0.90| Mem
    Rev -->|Q<0.90 且 retry<3| AGT
    Rev -->|retry≥3| HITL
    Mem --> END([END])
    HITL --> END
```

### 3.2 并行执行双路径

| 路径 | 触发条件 | 调度机制 | 结果汇聚 |
|------|---------|---------|---------|
| **LangGraph Send API** | 所有子任务均无依赖关系 | Send API 原生并行，各子分支携带独立子状态 | parallel_aggregator 以 operator.add 自动累积结果 |
| **A2A DAG 路径** | 任意子任务存在 depends_on 依赖 | schedule_dag 以 asyncio.Event 驱动，依赖就绪即启动 | a2a_coordinator 调用 LLM 语义合成各子任务结果 |

**Send API 子状态三项隔离保证**：

| 保证 | 机制 |
|------|------|
| 成本不重复计费 | 子分支 cost_usd 重置为 0，aggregator 累加各分支增量 |
| 不污染主对话历史 | 子分支不写入 messages 字段，不触发 add_messages reducer |
| 不确定性可见 | 子分支写入 confidence，aggregator 对低于 0.5 的结果打低置信度标注 |

### 3.3 条件边决策表

| 边函数 | 触发节点 | 路由逻辑 |
|--------|---------|---------|
| route_after_rule_router | rule_router | next_agent 有值 → 直接到目标 Agent；否则（未命中/多域/跨域上下文门控触发）→ supervisor；所有路径均携带 context_hint |
| make_supervisor_router_to_selector | supervisor / dynamic_orchestrator | 特殊节点（parallel_planner / dynamic_orchestrator / hitl）直接路由；普通业务 Agent 目标统一先经 memory_strategy_selector；confidence < 0.4 且 intent 未命中路由表 → dynamic_orchestrator |
| make_memory_selector_router | memory_strategy_selector | memory_race_branches 非空 → 扇出 N 个 Send 并行分支（各携带不同注入记忆）；否则按 next_agent 直接路由到目标 Agent |
| make_parallel_planner_router | parallel_planner | 有依赖任务 → a2a_coordinator；全部独立任务 → Send 并行 |
| route_after_agent | 各业务 Agent | 优先检查 cancelled → END；memory_race_branch_id 非空且竞速启用 → memory_race_aggregator；parallel_task_id 非空 → parallel_aggregator；skill_name 非空 → skill_executor；a2a_requests 非空 → a2a_coordinator；否则 → reviewer |
| route_after_reviewer | reviewer | Q ≥ 0.90 → memory_agent；retry < 3 → 回到原 Agent 重试；retry ≥ 3 → hitl |
| route_after_hitl | hitl | hitl_response 非空 → END；否则等待 interrupt 人工注入 |

---

## 四、数据契约（GraphState）

GraphState 是整个系统的核心数据契约，所有节点通过读写字段通信，无共享内存。

### 身份与会话

| 字段 | 类型 | 说明 |
|------|------|------|
| thread_id | str | 会话 ID（LangGraph Checkpointer key） |
| user_id | str | 来自 JWT，禁止客户端传递（SEC-IDOR） |
| user_role | str | 来自 JWT：admin / operator / viewer |
| trace_id | str | Langfuse TraceID（UUID4） |
| messages | list[BaseMessage] + add_messages reducer | 完整对话历史，追加 reducer，不可直接覆盖 |
| user_input | str | 当前用户输入 |

### 路由与执行状态

| 字段 | 类型 | 说明 |
|------|------|------|
| current_agent | str | 当前处理节点名称 |
| next_agent | str \| None | 路由目标节点 |
| intent | str | 意图分类结果 |
| retry_count | int | 重试次数，最大值由 langgraph_max_retry 配置（默认 3） |
| cancelled | bool | 用户主动取消标志，route_after_agent 检测到后路由到 END |
| supervisor_confidence | float | Supervisor LLM 路由置信度（0~1），初始值 1.0；< 0.4 时触发动态编排器 |
| dynamic_routed | bool | 经过动态编排器的二次路由标志；True 时直接按 intent 转发 |
| **context_hint** | **str** | **Context Normalizer 输出：代词指代解析结果，格式 `"实体: <x> \| 涉及域: <d1,d2>"`；rule_router 填充，Supervisor 消费；空字符串表示无代词指代；Reducer: `_last`（并行分支 pass-through，值恒定）** |

### 评审与质量

| 字段 | 类型 | 说明 |
|------|------|------|
| `q_score` | float | Q-score（≥0.90 放行） |
| `reviewer_feedback` | str | 评审反馈摘要 |
| `reviewer_hints` | list[str] | 可操作改进要点（Agent 重试时注入） |
| `agent_confidence` | float | 能力预检置信度（<0.3 时提示主动协作） |

### 技能执行

| 字段 | 类型 | 说明 |
|------|------|------|
| `skill_name` | str \| None | 待执行技能名 |
| `skill_input` | dict \| None | 技能输入参数 |
| `skill_results` | dict | 技能执行结果暂存 |

### 成本与 Token

| 字段 | 类型 | 说明 |
|------|------|------|
| cost_usd | float | 累计 USD 成本 |
| total_input_tokens | int | 累计输入 Token |
| total_output_tokens | int | 累计输出 Token（分开统计，DB 写入时相加） |

### A2A 与并行

| 字段 | 类型 | 说明 |
|------|------|------|
| a2a_depth | int | A2A 调用深度，防循环，最大值 3 |
| a2a_requests | list[dict] | 待处理跨 Agent 请求列表 |
| plan | list[dict] | 并行规划器拆解的子任务列表（可观测性） |
| parallel_planned | bool | 经过并行规划器标志，a2a_coordinator 据此调用 LLM 合成结果 |
| parallel_results | list[dict] + operator.add | Send API 并行路径结果，自动累积 reducer |
| parallel_task_id | str | 非空表示当前处于 Send 并行子执行上下文中 |
| negotiation_rounds | int | 本次调度实际执行的协商轮数 |
| negotiation_plan | list[dict] | 协商后最终确定的任务分配方案摘要 |

### HITL 与安全

| 字段 | 类型 | 说明 |
|------|------|------|
| hitl_required | bool | 是否需要人工介入 |
| hitl_reason | str | 触发原因 |
| hitl_response | str \| None | 人工注入的回复内容 |
| sim_risk_level | str | 当前 Skill 风险等级：low / medium / high / critical |
| sim_approved | bool \| None | None=未评估，True=批准，False=拒绝 |
| sim_result | dict | WAM 推演结果详情 |
| sim_confidence | float | 推演置信度 |
| sim_rejection_reason | str | 拒绝原因 |
| gateway_blocked | bool | 被安全网关拦截 |
| gateway_reason | str | 拦截原因 |
| risk_score | float | 风险评分，范围 0~1 |

### Memory Race（记忆竞速）

| 字段 | 类型 | Reducer | 说明 |
|------|------|---------|------|
| memory_race_branches | list[dict] | 覆盖 | 预取的 N 组分支记忆；边函数读取后发 Send 扇出 |
| injected_memory_context | list[dict] \| None | 覆盖 | 各分支携带的专属注入记忆；非空时 agent_loader 优先使用，跳过内部检索 |
| memory_race_branch_id | str | 覆盖 | 当前分支标识（recent_local / longterm_global / cross_agent）；非空时路由到 aggregator |
| memory_race_expected_n | int | 覆盖 | 本次竞速启动的分支总数，fan-in 等待依据 |
| memory_race_results | list[dict] | 自动累积（operator.add） | 各分支执行结果，包含 branch_id / final_response / q_score / status |
| memory_race_enabled | bool | 覆盖 | 竞速激活标志，门控检查此字段防止重叠触发 |

### 记忆与输出

| 字段 | 类型 | 说明 |
|------|------|------|
| memory_context | list[dict] | pgvector 召回的相关记忆（竞速胜出分支写入最优 context） |
| memory_written | bool | 是否已写入长期记忆 |
| final_response | str | 最终响应内容 |
| error | str \| None | 错误信息 |

### 并行执行专用字段

| 字段 | Reducer | 说明 |
|------|---------|------|
| reviewer_tool_context | `operator.add`（列表累积） | 并行分支各自产出工具观测结果，fan-in 后合并供 Reviewer 综合评分 |
| agent_responses_snapshot | `operator.add`（列表累积） | parallel_aggregator 完成后填充各分支独立结果快照 |

### LLM 档位追踪

| 字段 | 类型 | 说明 |
|------|------|------|
| model_tier_used | str | 本次调用实际使用的模型档位名（fast/balanced/powerful/auto），用于成本分析和可观测性 |

### 扩展 HITL 字段

| 字段 | 类型 | 说明 |
|------|------|------|
| hitl_origin_agent | str | 触发 HITL 的原始 Agent 名，用于恢复后精准路由回对应 Agent |

---

### Reducer 全量覆盖设计

**背景**：LangGraph 的 Send API 并行执行时，N 个分支同时写回 state；若任何字段**缺少 Reducer 注解**，LangGraph 遇到并发写入同一 key 时抛出 `INVALID_CONCURRENT_GRAPH_UPDATE`。

**GraphState 所有字段均已标注 Reducer**，策略如下：

| Reducer | 适用字段 | 语义 |
|---------|---------|------|
| `_last(a, b)` | 大多数标量/对象字段 | 取最后写入的非 None 值；并行分支值相同（pass-through），取任意一个 |
| `_or_bool(a, b)` | `hitl_required`、`cancelled`、`gateway_blocked` | True 一旦出现就保持，任一分支触发即生效 |
| `operator.add` | `parallel_results`、`memory_race_results`、`reviewer_tool_context`、`agent_responses_snapshot` | 列表累积，各分支结果自动追加，无竞争 |
| `add_messages` | `messages` | 消息追加专用，支持 merge 语义 |

> **注意**：`cost_usd` / `total_input_tokens` / `total_output_tokens` 使用 `_last` 而非 `operator.add`。原因：agent_node 返回的是"旧值 + 本次增量"的累计总值，并行场景取最后写入值，避免双重计数（ADR-38）。

---

**关键设计原则**：

1. `user_id` / `user_role` 仅在 session_router 写入初始 state，Agent 只读，防越权（SEC-IDOR）
2. `messages` 使用 `add_messages` reducer，节点返回新消息自动 merge，不可直接覆盖
3. `parallel_results` / `memory_race_results` 使用 `operator.add` reducer，各并行分支完成时自动累积，无竞争
4. `cancelled` / `hitl_required` 使用 `_or_bool` reducer，任一分支触发即全局生效
5. 所有 40+ 字段均有 Reducer 注解，保证 Send API 并行分支不触发 `INVALID_CONCURRENT_GRAPH_UPDATE`

---

## 五、路由与调度层

### 5.1 规则路由器（Rule Router）与上下文规范化

规则路由是图执行的**第一道门**，在 LLM 调用之前完成路由决策，命中时延 < 1ms。节点由工厂函数 `create_rule_router_node()` 动态构建，每次热更新时重建，路由规则自动与 Agent MD 文件同步。

#### 路由优先级

**精确命令匹配**（最高优先级，< 0.1ms）

用户输入以 `/` 开头时进行精确匹配。动态构建精确命令表：
- `/{route_key}` → 对应 Agent（如 `/alarm` → alarm_admin）
- `/{name}` → 对应 Agent（如 `/alarm_admin` → alarm_admin）
- `/help` → supervisor（固定）

**上下文规范化（Context Normalizer）**

在每次路由决策前执行，检测代词指代并从历史消息中提取上下文线索，写入 GraphState 的 `context_hint` 字段，供后续跨域门控和 Supervisor 使用。

触发条件：用户输入中含有中文代词（它/他/她/这个/该/其/这台/那个/这些/那些/此设备/此主机 等），使用正则模式检测，匹配时扫描最近 10 条历史消息：

| 提取内容 | 方式 | 示例 |
|---------|------|------|
| IP 地址实体 | 正则 `\b(\d{1,3}(?:\.\d{1,3}){3})\b`，去重保留最近 2 个 | `192.168.1.100` |
| 告警 ID 实体 | 正则匹配 `ALM-XXXX` 或 `告警ID：` 后缀，取最新 1 个 | `ALM-2024` |
| 涉及业务域 | 复用路由规则的 Pattern 扫描历史文本，零额外维护成本 | `asset,alarm` |

`context_hint` 格式：`"实体: 192.168.1.100 | 涉及域: asset,alarm"`（无代词时为空字符串）

**关键词正则匹配**（最长匹配优先）

遍历所有 Agent 的 Pattern，收集每个域的最长命中词长度：
- 命中 **2 个及以上**不同业务域 → 跨域请求，转交 Supervisor / parallel_planner
- 命中 **1 个**域，进入跨域上下文门控
- 无命中 → 转交 Supervisor

规则构建：AgentConfig.keywords（优先）或从 description 自动解析，长词优先排序防短词误命中。

**跨域上下文门控**

单域关键词命中后，若 context_hint 的"涉及域"包含本次命中域以外的域（即代词指代了其他域的实体，如"查一下与他相关的规则"，"他"来自历史 asset 讨论），则门控触发，降级转交 Supervisor，由 Supervisor 综合上下文决定是否触发 parallel_planner。

```
条件：_is_cross_domain_context(matched_domain, context_hint) == True
结果：next_agent="" → 路由到 supervisor，携带 context_hint
```

**无匹配兜底**

精确命令、关键词均未命中时，next_agent 为空，路由到 Supervisor 触发 LLM 推理。

#### 路由流程

```mermaid
flowchart TD
    A[用户输入] --> P1{代词检测}
    P1 -->|有代词| E1[扫描历史10条消息\n提取实体+涉及域\n写入 context_hint]
    P1 -->|无代词| C0
    E1 --> C0
    C0{以 / 开头?} -->|精确匹配| D0[直接路由到目标 Agent]
    C0 -->|否| KW
    KW[关键词正则匹配\n收集各域最长命中词] --> C2{命中几个域?}
    C2 -->|≥ 2 个域| D2[多域请求\n→ Supervisor]
    C2 -->|1 个域| G[跨域上下文门控]
    C2 -->|0 个域| D3[→ Supervisor]
    G -->|context_hint 涉及其他域| D2
    G -->|无跨域| D1[直接路由到命中 Agent]
```

#### 所有返回路径均携带 context_hint

无论哪个分支命中，`context_hint` 始终写入返回 state，供下游节点（Supervisor、目标 Agent）使用。

### 5.2 Supervisor 意图路由

Supervisor 是**回退路由器**，当规则路由未命中时启动 LLM 推理，输出结构化意图。

**上下文线索注入（context_hint）**

rule_router 传递的 `context_hint` 会被 Supervisor 注入为 `[上下文规范化]` 系统消息，引导 LLM 正确处理代词跨域场景：
- `context_hint` 非空时，注入消息内容格式：`[上下文规范化] 实体: <x> | 涉及域: <d1,d2>`
- Supervisor 系统提示词包含跨域路由指引：涉及域 ≥ 2 个 → 输出 `parallel_planner`；仅 1 个 → 正常路由到对应 Agent
- 缓存键从 `MD5(user_input)` 升级为 `MD5(user_input + "|" + context_hint)`，防止相同问句但不同上下文被错误命中同一缓存条目

**路由缓存机制**（进程内 LRU+TTL）：

| 参数 | 值 | 说明 |
|------|-----|------|
| 缓存 key | MD5(user_input \| context_hint) | 包含上下文区分不同代词场景 |
| TTL | 60s | 到期自动驱逐 |
| 最大条数 | 512 | 超限 LRU 淘汰最旧 |
| 写入条件 | confidence ≥ 0.5 且 intent 非 unknown | |
| 热更新安全 | 每次命中时验证目标 Agent 仍在活跃列表，已停用则驱逐缓存 | |

**置信度路由阈值**：

| 路由目标 | 最低置信度 | 说明 |
|---------|-----------|------|
| 普通 Agent | 0.5 | 低于则降级到默认路由 |
| parallel_planner | 0.7 | 跨域误判代价高，阈值提高 |

Supervisor 节点动态版本将每个 Agent 的路由键与描述注入系统提示词，热更新后 Supervisor 自动感知新 Agent。

### 5.3 并行规划器（Parallel Planner）

触发条件：Supervisor 判断请求跨越多个业务域，confidence ≥ 0.7，intent 为 parallel_planner。

**四步处理流水线**：

```mermaid
flowchart LR
    A[LLM 结构化输出\ntemperature=0.0\n任务列表 + 依赖关系] --> B[task_id 唯一性校验\n重复 → 跳过后者]
    B --> C[target_agent 合法性校验\n不在活跃列表 → 过滤\n全部非法 → 降级 supervisor]
    C --> D{Kahn 算法\nDAG 环路检测}
    D -->|有环| E[降级 supervisor\n写 error 原因]
    D -->|无环| F{路由分叉}
    F -->|任意任务有 depends_on| G[a2a_coordinator\nDAG 即时调度]
    F -->|全部独立| H[Send API\n原生并行]
```

### 5.4 动态编排器（Dynamic Orchestrator）

动态编排器是 Supervisor 的**智能兜底层**，当 Supervisor LLM 意图置信度低且意图未命中静态路由表时触发，通过语义能力搜索和实时负载感知选出最优 Agent。

**触发条件（三个条件同时满足）**：

| 条件 | 说明 |
|------|------|
| dynamic_orchestrator_enabled = True | 功能开关，默认开启 |
| supervisor_confidence < 0.4 | Supervisor 对意图分类不确定 |
| intent 未命中路由表，且不属于 parallel_planner / hitl | 静态路由表完全未覆盖 |

**两阶段选路算法**：

```mermaid
flowchart LR
    Q[用户意图 query] --> CR[CapabilityRegistry.search\npgvector 语义匹配 Top-K]
    CR -->|命中| Score[综合评分\nfinal_score = similarity × load_factor]
    CR -->|pgvector 不可用| KW[关键词降级匹配]
    KW -->|未命中| All[返回全部 Agent]
    Score --> Best[选出最高分 Agent]
    AM[AgentMonitor.get_all_states\nRedis 实时负载] --> Score
```

**综合评分逻辑**：

评分由向量相似度与负载系数相乘得到。负载系数由 Redis 中 Agent 的 busy、queue_depth、token_rate、error_count 四个维度合成的 load_score 推导，load_score 经验最大值约为 3.3；负载系数最低保留 0.1，避免高负载 Agent 被完全排除在选路之外。

**降级链**（全部非致命）：

| 故障点 | 降级策略 |
|--------|---------|
| pgvector 不可用 | 改为对 description 字段做关键词匹配 |
| 关键词未命中 | 返回所有活跃 Agent |
| Redis 不可用 | 负载系数固定 0.7（中等负载） |
| 选路结果为空 | 降级回 supervisor |

**能力注册表（CapabilityRegistry）**：

- 复用 long_term_memory pgvector 表，以 memory_type="capability" 和哨兵 user_id 区分能力记录
- 图编译完成后异步 fire-and-forget 同步所有活跃 Agent 描述到向量库
- 部署时需一次性在 users 表插入哨兵用户行

**Agent 负载监控（AgentMonitor）**：

- 每次 agent_node 调用前后分别向 Redis 写入 busy 状态和 token 速率等指标
- Redis Hash 键按 agent 名称区分；token 速率列表每个 Agent 最多保留 100 条历史
- 使用独立 Redis 连接池，与取消管理器解耦

---

## 六、Agent 执行层

### 6.1 文件驱动 Agent 管理

#### Agent 声明文件结构（agents/{name}.md）

每个 Agent 由一个 Markdown 文件完整描述，YAML front matter 承载结构化配置，正文为系统提示词（system prompt）。

| 配置项 | 类型 | 说明 |
|--------|------|------|
| name | str | Agent 唯一标识符 |
| display_name | str | 展示名称 |
| route_key | str | Supervisor 路由匹配键 |
| description | str | 供 Supervisor LLM 理解该 Agent 的职责范围 |
| keywords | list | Rule Router 快速路由关键词列表 |
| temperature | float | LLM 温度，范围 0.0~2.0，越界自动降级为 0.1 |
| max_memory_context | int | 最大记忆注入条数，最小值 1 |
| allowed_roles | list | 允许调用此 Agent 的用户角色（RBAC） |
| allowed_skills | list | 此 Agent 可调用的技能白名单 |
| collaboration_partners | list | 允许发起 A2A 委派的目标 Agent 列表 |
| timeout | int | A2A 子调用超时（秒），0 表示使用全局配置 |
| speculative | bool | 是否启用投机执行（hedged request） |
| cacheable | bool | 是否允许缓存结果（写操作类 Agent 应设为 False） |

**解析安全保障**：所有数值字段解析时做类型转换与范围夹值，YAML 类型错误时自动使用默认值并记录 warning 日志，不抛出异常。重名 Agent 时后者覆盖前者并记录 warning 日志。

#### Agent 生命周期

```mermaid
flowchart LR
    A[新建 agents/新名.md] --> B[重启 / 触发热更新]
    B --> C[load_all_agents 扫描目录]
    C --> D[_get_deactivated_names 查 DB]
    D --> E[_build_graph 编译新图]
    E --> F[asyncio.Lock 原子替换\n_compiled_graph\n蓝绿切换，无停机]

    G[管理员 PATCH /admin/agents/停用] --> H[DB is_active=False]
    H --> I[Redis Pub/Sub 发布热更新]
    I --> B
```

### 6.2 业务 Agent 执行流程（ReAct）

每个业务 Agent 由 agent_loader 中的动态节点工厂生成，遵循标准化的 ReAct 推理模式。

**执行流程**：

```mermaid
flowchart TD
    Start([agent_node 被调用]) --> SC{软取消检查\nis_cancel_requested}
    SC -->|是| CX[返回 cancelled=True\n不执行任何逻辑]
    SC -->|否| CC{能力预检\nagent_confidence}
    CC -->|< 0.3| Hint[注入协作提示\n引导 A2A 委派]
    CC -->|≥ 0.3| Mem[检索记忆上下文\nfit_memory_to_budget]
    Hint --> Mem
    Mem --> React[ReAct 推理循环\nmax 8 步]
    React --> ToolCall{需要调用工具?}
    ToolCall -->|调用 Skill| Skill[设置 skill_name\nroute_after_agent → skill_executor]
    ToolCall -->|调用 A2A| A2A[设置 a2a_requests\nroute_after_agent → a2a_coordinator]
    ToolCall -->|无需调用| Done[输出 final_response\nroute_after_agent → reviewer]
```

**ReAct Harness 约束**（注入所有 Agent 的系统提示词）：

| 约束 | 说明 |
|------|------|
| 最大步数 | 8 步，超限强制输出当前最佳答案 |
| 自我反思 | 重试时注入评审改进要点，定向改进而非盲目重复 |
| 协作引导 | agent_confidence < 0.3 时注入提示，鼓励主动发起 A2A 委派 |

**MCP 工具注入**：

Agent 节点构建工具列表时自动注入 MCP 外部工具，将其适配为标准 LangChain 工具格式合并到工具集。工具命名采用服务器名与工具名双下划线拼接的规则。MCP SDK 未安装或 Gateway 未初始化时静默跳过，不影响 Agent 正常运行。

**AgentMonitor 负载汇报**：

每次 agent_node 被调用时，执行开始前写入 busy 状态，执行结束后更新 token 速率与延迟指标到 Redis。汇报均以 fire-and-forget 方式异步执行，不影响主执行延迟。

### 6.3 能力声明（capabilities）

每个 Agent 可在 YAML front matter 中声明 `capabilities` 字典，`create_agent_node()` 按声明精确组装 Agent 行为，不再全量启用。**不写则全部使用默认值，完全向后兼容。**

#### AgentConfig 新增字段

`AgentConfig` 在原有字段基础上新增 `capabilities` 字典（默认空字典，即全部 key 使用默认值），由 `parse_agent_md()` 从 front matter 中解析填充。

#### 支持的 capabilities key

| key | 类型 | 默认值 | 说明 |
|-----|------|--------|------|
| `memory_injection` | bool | `true` | 是否检索并注入记忆上下文；`false` 时跳过 pgvector 检索和 fitted_memory 注入 |
| `experience_memory` | bool | `true` | 是否参与 Memory Race 竞速；`false` 时额外门控竞速分支 |
| `structured_output` | bool | `false` | 是否在消息末尾注入 JSON 格式约束系统提示 |
| `max_react_steps` | int | `8` | 覆盖该 Agent 的 ReAct 循环步数上限（全局默认 8） |
| `model_tier` | str | — | 强制使用指定模型档位（`fast`/`balanced`/`powerful`），不填则按 `node_models` 配置 |
| `tools.mcp_servers` | list[str] | — | 限制该 Agent 可用的 MCP 服务器白名单；空或不填则允许全部已注册 MCP 工具 |

#### Agent MD 配置示例

以告警管理 Agent 为例，在 `agents/alarm_admin.md` 的 YAML front matter 中可选新增 `capabilities` 块：将 `max_react_steps` 设为 6（告警查询通常 4 步够用）、开启 `structured_output`（下游需要解析）、指定 `model_tier: balanced`（固定均衡档不随 auto 升档）、通过 `tools.mcp_servers` 限制只允许访问 `alarm_mcp_server`。不填写任何 capability 时，所有行为与旧版完全一致。

#### create_agent_node() 读取 capabilities

`create_agent_node()` 执行时从 `config.capabilities` 字典中读取各开关，未填写的 key 使用对应默认值：`memory_injection`/`experience_memory` 默认 True，`structured_output` 默认 False，`max_react_steps` 默认 8，`model_tier` 默认 None（按 node_models 决定），`tools.mcp_servers` 默认 None（全量 MCP 工具）。所有读取均做类型转换和范围夹值，YAML 类型异常时记录 warning 并使用默认值。

### 6.4 PRE-HOOK 函数架构

将 `agent_node()` 原 ~550 行大闭包重构为编排器骨架（~100 行）+ 多个模块级 helper 函数，借鉴洋葱中间件思想实现阶段解耦，每个阶段独立可测。

#### 提取的 helper 函数列表

| 函数 | 阶段 | 说明 |
|------|------|------|
| `_pre_soft_cancel(state, node_name, thread_id)` | Phase -1 | 软取消检查；命中返回 cancel state，否则返回 None |
| `_pre_capability_check(state, config)` | Phase 0 | 能力置信度估算；返回 `(confidence, hint)` |
| `_pre_sub_memory(state, config, memory_context, user_id, user_input, memory_injection)` | Phase P3 | 并行子执行时重新检索专项记忆；非并行子任务或 memory_injection=False 时直接透传 |
| `_pre_context_trim(state_messages, context_window)` | Phase 1 | 三级上下文裁剪；返回 `(trimmed_history, non_sys_history)` |
| `_pre_build_tools(state, config, user_id, trace_id, thread_id, a2a_depth)` | Phase 2 | 构建工具列表（memory/skill/A2A/shell/MCP），MCP 服务器按 `mcp_servers` 白名单过滤 |
| `_pre_assemble_messages(config, non_sys_history, memory_context, ...)` | Phase 3+4 | 记忆预算计算 + 消息组装；lesson vs 历史背景分类注入 |
| `_handle_inline_a2a(tc_args, state, config, ...)` | ReAct 内循环 | A2A 工具调用内联执行（86 行逻辑提取为独立函数） |
| `_build_return_state(...)` | POST | 三路成功返回统一构建 |
| `_build_error_state(...)` | POST | 三路错误返回统一构建 |

#### agent_node() 编排骨架

重构后的 `agent_node()` 执行顺序如下：

1. 从 `GraphState` 中提取所有需要的字段（user_input、user_id、thread_id、trace_id、retry_count、reviewer_feedback 等）
2. **PRE-HOOK 阶段**：依次调用 `_pre_soft_cancel` 检查取消标志 → `_pre_capability_check` 估算能力置信度并生成协作提示 → 从 `config.capabilities` 解析各能力开关 → `_pre_sub_memory` 为并行子任务重新检索专项记忆 → `_pre_context_trim` 裁剪历史消息 → `_pre_build_tools` 构建工具列表 → `llm_factory.get_observable_model()` 获取带可观测性的 LLM 并绑定工具 → `_pre_assemble_messages` 组装最终消息列表（含 lesson/历史背景分类注入）
3. **ReAct 核心**：以 `_max_react_steps` 为上限进入推理循环；A2A 工具调用由 `_handle_inline_a2a` 内联执行
4. **POST 阶段**：正常退出调用 `_build_return_state` 构建三路返回 state；异常调用 `_build_error_state`

### 6.5 统一工具注册表（Tool Registry）

**文件**：`src/graph/tools/registry.py`

`ToolRegistry` 是全局单例，统一管理内置工具和 MCP 工具的注册与分发，替代 `_pre_build_tools()` 中分散的工具构建逻辑。工具注册分两类来源：内置工具（`memory_tool` / `skill_tool` / `a2a_tool` / `command_tool`）在模块加载时直接注册；MCP 工具在应用启动完成后通过 `tool_registry.register_mcp(gateway)` 调用 `tool_adapter.create_mcp_tools()` 适配为 LangChain StructuredTool 注册。

#### ToolBuildContext

每次 Agent 调用工具时传入 `ToolBuildContext`，包含以下属性：`user_id`、`trace_id`、`thread_id`、`agent_name`、`a2a_depth`（当前 A2A 嵌套深度）、`allowed_skills`（来自 `AgentConfig.allowed_skills`，用于执行层白名单）、`mcp_servers`（来自 `AgentConfig.capabilities.tools.mcp_servers`，为 None 时允许全部 MCP 工具）。

#### ToolRegistry.get_for_agent()

| 步骤 | 逻辑 |
|------|------|
| 1. 构建内置工具 | memory_tool + skill_tool（含执行层白名单），a2a_depth==0 时加 a2a_tool |
| 2. 可选 shell 工具 | sandbox_allow_shell_command=True 时追加 command_tool |
| 3. MCP 工具过滤 | 已注册 MCP 工具按 `mcp_servers` 白名单过滤；None 则全量注入 |
| 4. 返回 | list[BaseTool]，顺序：内置 > shell > MCP |

**全局单例**：`tool_registry = ToolRegistry()` 在模块加载时创建，MCP 工具在应用启动时一次性注册，运行期不重复加载。


---

### 6.6 用户主动取消（Cancel Manager）

**双层取消**保证用户随时能中断图执行，而无需等待超时。

| 层级 | 机制 | 作用范围 | 延迟 |
|------|------|---------|------|
| Hard Cancel | asyncio.Task.cancel() | 同进程，CancelledError 立即传播 | 毫秒级 |
| Soft Cancel | Redis 取消标志，TTL=60s | 跨进程/跨节点兜底 | 下一个节点检查点 |

**接口职责**：

| 操作 | 调用方 | 说明 |
|------|--------|------|
| register_task | /chat 端点 | 注册运行中的 Task |
| unregister_task | /chat 端点 finally | 完成/取消后注销 |
| request_cancel | /cancel 端点 / /stop 命令 | 触发 Hard + Soft 双层取消 |
| is_cancel_requested | 每个 agent_node 开头 | 检查 Soft 取消标志 |
| clear_cancel | 新请求开始前 | 清除上次残留标志 |

Redis 连接池使用懒加载单例，最大连接数 10，避免高频取消时连接数激增。

**取消后状态保留**：取消路径不写 DB 成本统计；checkpointer 为 None 时每次调用 state 完全独立，取消后无脏状态残留；用户发送新消息前自动清除取消标志，进入干净的新 state。


### 6.7 LLM 多档模型配置

系统通过根目录 **`llm_models.yaml`** 定义多档模型，对不同节点按需分配不同性能/成本的 LLM，平衡质量与成本。单 Provider 模式（`.env` 中 `LLM_*` 变量）仍兼容，作为不配置 yaml 时的降级方案。

#### 6.7.1 配置文件结构（llm_models.yaml）

配置文件位于项目根目录，包含三个顶层块：

**`models` 块**：有序列表，index 0 为最便宜/最快，index -1 为最强。每个模型条目包含以下字段：

| 字段 | 说明 |
|------|------|
| `name` | 档位名称（供 node_models 和 capabilities.model_tier 引用） |
| `provider` | 服务商类型：`openai`（兼容所有 OpenAI-compatible 接口）或 `anthropic` |
| `model` | 具体模型名称 |
| `api_key` | API Key 明文（建议仅开发环境使用，生产环境用 `api_key_env` 替代） |
| `api_key_env` | 从环境变量读取 API Key（优先级低于 `api_key`，推荐生产使用） |
| `base_url` | 自定义接口地址，留空使用官方默认，中转/代理时填写 |
| `context_window` | 模型上下文窗口 Token 数，用于上下文裁剪预算计算 |
| `price_input_per_1m` | 输入 Token 单价（USD / 百万），用于成本估算和熔断 |
| `price_output_per_1m` | 输出 Token 单价（USD / 百万） |

**`node_models` 块**：静态节点→档位映射，值为 `models` 中的 `name` 或 index（0-based，-1=最后）。未列出的节点默认使用 `models[0]`（最便宜）。当前默认分配：supervisor 使用 fast，reviewer / parallel_planner / parallel_aggregator / direct_answer / a2a_coordinator 均使用 balanced。

**`auto` 块**：包含以下参数：
- `escalate_on_retry`：重试时是否自动升一档（推荐 true）
- `tier_health.enabled`：是否启用档位健康管理
- `tier_health.fail_window_seconds`：滑动窗口时长（默认 600 秒）
- `tier_health.fail_threshold`：触发降级的失败累计权重阈值（默认 5；普通打回 +1，耗尽重试 +2）
- `tier_health.degrade_ttl_seconds`：降级持续时长（默认 1800 秒，到期自动恢复）

#### 6.7.2 档位说明

| 档位 | 适用节点 | 设计意图 |
|------|---------|---------|
| **fast** | supervisor、rule_router 辅助 | 高频低延迟路由；成本最低；不要求复杂推理 |
| **balanced** | reviewer、parallel_planner、aggregator、a2a_coordinator | 中等推理质量；评审/规划对正确率有要求但无需顶级模型 |
| **powerful** | 复杂业务 Agent（按需配置）、auto 升档目标 | 多步 ReAct、跨域分析、高置信度要求 |

**节点分配优先级**（从高到低）：
1. Agent YAML `capabilities.model_tier`（最高，单 Agent 强制覆盖）
2. `node_models` 中的静态节点映射
3. 未在 node_models 中列出的节点 → `models[0]`（最便宜）

#### 6.7.3 auto 模式

| 特性 | 说明 |
|------|------|
| 按复杂度自动分档 | `get_by_complexity(score: float)` 将 0~1 分数映射到档位；三档时分段点为 0.33 / 0.67 |
| 重试升档 | `escalate_on_retry=True` 时，每次 Reviewer 打回重试自动使用上一档模型，最高到 powerful |
| tier_health 降级 | 某档位在滑动窗口内失败累计 ≥ 阈值，自动降级到下一档；ttl 到期自动恢复 |

#### 6.7.4 API Key 安全说明

> [!WARNING] [SEC-HARDCODE:WARN]
> `llm_models.yaml` 中的 `api_key` 字段直接写入明文 Key 时，**必须将该文件加入 `.gitignore`**，避免 Key 泄露到代码仓库。
> 推荐使用 `api_key_env: MY_KEY_ENV` 形式从环境变量读取，与 `.env` 文件管理统一。

#### 6.7.5 兼容性：单 Provider 模式（.env）

不配置 `llm_models.yaml` 时，系统回退到通过 `.env` 中 `LLM_*` 变量配置的 `UnifiedProvider`，所有节点共用同一模型：

| 变量 | 必填 | 说明 |
|------|------|------|
| LLM_PROVIDER | 是 | `anthropic` 或 `openai`（openai 兼容所有 OpenAI-compatible 接口） |
| LLM_API_KEY | 是 | 对应服务的 API Key |
| LLM_MODEL | 是 | 模型名称，如 `claude-opus-4-6` / `gpt-4o` / `gemini-2.0-flash` |
| LLM_BASE_URL | 否 | 自定义 API 地址，留空使用官方默认；中转/代理时填写 |
| LLM_CONTEXT_WINDOW | 否 | 模型上下文窗口 Token 数（默认 200,000） |
| LLM_PRICE_INPUT_PER_1M | 否 | 输入 Token 单价 USD/百万（默认 15.0） |
| LLM_PRICE_OUTPUT_PER_1M | 否 | 输出 Token 单价 USD/百万（默认 75.0） |
| EMBEDDING_API_KEY | 否 | Embedding 服务 Key，留空自动复用 LLM_API_KEY |
| EMBEDDING_BASE_URL | 否 | Embedding 服务地址，留空自动复用 LLM_BASE_URL |
| EMBEDDING_MODEL | 否 | Embedding 模型名（默认 `text-embedding-3-small`） |

#### 6.7.6 LLM 调用可观测性（_ObservableModel）

`LLMFactory.get_observable_model()` 返回薄 wrapper `_ObservableModel`，在每次 `ainvoke()` 前后自动记录：

| 日志字段 | 说明 |
|----------|------|
| `agent` | 调用方 Agent 名称 |
| `latency_ms` | LLM 调用耗时（毫秒） |
| `input_chars` | 所有消息内容字符总长（估算 Token 消耗） |
| `output_chars` | 回复内容字符长度 |

日志级别为 **DEBUG**，不影响 Langfuse span，不额外增加 Token 消耗。异常时记录 `llm.call_error` + `latency_ms` 后重新抛出。


---

## 七、A2A 协作与并发控制

### 7.1 A2A 跨智能体协作

A2A 协调器负责跨 Agent 委派，支持串行依赖（DAG）和全并发（gather）两种模式。

#### 两层权限校验

| 层级 | 校验内容 | 防护目标 |
|------|---------|---------|
| 架构约束层 | target_agent 必须在发起方 collaboration_partners 中声明 | 防止未声明依赖的 Agent 间任意通信 |
| 安全约束层 | user_role（来自 JWT）必须在目标 Agent 的 allowed_roles 中 | 防止低权限用户借 A2A 链路绕过 RBAC |

拒绝响应不暴露用户角色和目标角色列表详情，避免信息泄露（SEC-LEAK）。

#### 6 层并发控制栈

```mermaid
flowchart TD
    Req[子任务请求] --> L1{熔断器\nOPEN 状态?}
    L1 -->|是| F1[CircuitBreakerError\n快速失败]
    L1 -->|否| L2{等待队列\n≥ 50?}
    L2 -->|是| F2[BackpressureError\n快速失败]
    L2 -->|否| L3{剩余截止时间\n≤ 0.5s?}
    L3 -->|是| F3[超时失败\n不发请求]
    L3 -->|否| L4[计算有效超时\nmin配置超时 剩余时间]
    L4 --> L5[舱壁信号量\nAdaptiveSemaphore\n排队获取 slot]
    L5 --> L6[执行请求\n失败 → 指数退避重试]
    L6 -->|成功| OK[返回结果]
    L6 -->|超过 max_attempts| Fail[返回失败]
```

#### DAG 即时调度

依赖就绪即启动（无波次屏障）：T1 完成后 T3 立即启动，不等同批次最慢的 T2。

结果顺序保证：使用预分配槽位按输入下标写入，而非追加，确保下游合成时任务上下文顺序一致。

#### 投机执行（Hedged Request）

启用条件：Agent 配置项 speculative = True

| 阶段 | 行为 |
|------|------|
| 主请求启动 | 正常发起，允许重试（max_attempts=2） |
| 等待 5s 未返回 | 发起对冲副本，对冲副本不重试（max_attempts=1） |
| 任一先完成 | 返回胜者结果，取消落败者 |

对冲副本不重试，防止对冲演变为多倍重试放大压力。

#### 子任务结果缓存

缓存键由 target_agent 与请求内容的 MD5 哈希拼接而成，使用完整 32 位 MD5 避免前缀碰撞。

| 参数 | 值 |
|------|-----|
| TTL | 60s |
| 最大条数 | 256（LRU） |
| 生效条件 | Agent 配置项 cacheable = True（写操作 Agent 应设为 False） |
| 命中时 | cost_usd 计为 0，不计费，结果标记来自缓存 |

### 7.2 自适应并发信号量（AdaptiveSemaphore）

**三合一设计**：自适应限流 + 三态熔断器 + 背压保护，统一在单个对象中，每个目标 Agent 独立实例（舱壁隔离）。

#### 并发调节策略（类 TCP 拥塞控制）

| 滑动窗口错误率 | 动作 |
|--------------|------|
| > 50% | 并发降至 1（严重限流） |
| 30%~50% | 并发降至最大值的一半（温和限流） |
| ≤ 10% 且连续成功 ≥ 20 次 | 并发 +1（缓慢恢复） |
| 其余 | 维持当前限制 |

错误率通过缓存字段 O(1) 访问，在每次 record 调用时同步更新，消除每次访问的全窗口遍历开销。

#### 三态熔断器状态机

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN : 错误率 > 50%
    OPEN --> HALF_OPEN : recovery_timeout=30s 到期
    HALF_OPEN --> CLOSED : 探测请求成功
    HALF_OPEN --> OPEN : 探测请求失败

    note right of OPEN : 所有请求立即 CircuitBreakerError
    note right of HALF_OPEN : 只允许 1 个探测并发
```

#### Prometheus 监控指标

| 指标名 | 含义 |
|--------|------|
| a2a_sem_circuit_state | 熔断器状态：0=CLOSED / 1=HALF_OPEN / 2=OPEN |
| a2a_sem_error_rate | 滑动窗口错误率 |
| a2a_sem_in_use | 当前占用 slot 数 |
| a2a_sem_limit | 当前有效并发上限 |
| a2a_sem_waiting | 当前等待队列深度 |

### 7.3 MCP 微观协商

在 A2A 协调器真正调度子 Agent **之前**，当任务数 ≥ 2 时触发预飞行协商，优化任务分配、消除重叠、补充依赖关系。

**协议设计（进程内 bulletin board 模式）**：

采用 MCP tool schema 格式定义协商报文（便于未来替换为真实 MCP 传输），实际在进程内直接调用 LLM，绕过 MCP STDIO/SSE 传输的复杂生命周期。

```mermaid
sequenceDiagram
    participant AC as a2a_coordinator
    participant BB as 共享黑板 (proposals)
    participant A1 as Agent-1 LLM
    participant A2 as Agent-2 LLM

    AC->>BB: 发布任务分配草案
    loop max_rounds 轮（默认 3 轮）
        par 并发收集意见
            BB->>A1: 以 Agent-1 视角询问意见
            BB->>A2: 以 Agent-2 视角询问意见
        end
        A1-->>BB: accept / refine / delegate
        A2-->>BB: accept / refine / delegate
        alt 全部 accept 或无有效意见
            BB->>AC: 达成共识，提前退出
        else 黑板发生变化
            Note over BB: 更新提案，进入下一轮
        else 黑板无变化
            BB->>AC: 协商收敛，退出
        end
    end
    AC->>AC: 使用优化后的 a2a_requests 调度
```

**意见类型**：

| 意见 | 含义 | 黑板更新 |
|------|------|---------|
| accept | 任务在能力范围内，接受分配 | 不变 |
| refine | 任务描述需要优化才能更好执行 | 更新任务 query 字段 |
| delegate | 应委派给更合适的其他 Agent | 更新 target_agent 字段（仅限活跃 Agent） |

**约束与降级**：

| 参数/场景 | 值/策略 |
|----------|---------|
| 最大协商轮数 | 由 mcp_negotiation_max_rounds 配置，默认 3 轮 |
| 总超时 | 由 mcp_negotiation_timeout 配置，默认 15s |
| 协商失败/超时 | 返回原始任务列表，不阻塞主流程 |
| 任务数小于 2 | 跳过协商，直接调度 |
| 功能开关关闭 | mcp_negotiation_enabled = False 时跳过 |

**可观测性**：协商完成后将实际协商轮数和最终任务分配方案写入 GraphState，可通过 Langfuse 追踪每次调度的协商过程。

### 7.4 内联并行 A2A（同批工具调用并发执行）

当业务 Agent 的 LLM 在**同一推理步骤**中输出多个 `request_collaboration` 工具调用时（即 `tool_calls` 列表含多个 A2A 请求），`_handle_inline_a2a()` 会将它们合并为 `asyncio.gather` 并发执行，而非逐个顺序调用。

**触发场景**：Agent LLM 一次输出多个协作请求（如同时向 asset_admin 查主机信息、向 alarm_admin 查告警）→ 系统识别出同批 A2A 调用 → 并发分发给目标 Agent。

**性能收益**：
- 顺序执行：N 个 A2A 调用耗时 = T₁ + T₂ + ... + Tₙ（累加）
- 并发执行：N 个 A2A 调用耗时 ≈ max(T₁, T₂, ..., Tₙ)（取最长者）
- 实测案例：2 个串行 A2A（各约 15s）优化为并发后总耗时降至 ~18s（含 LLM 响应时间）

**并发控制**：每个目标 Agent 的 `AdaptiveSemaphore` 独立约束，并发上限仍受 `a2a_max_concurrent` 限制；各 A2A 调用的重试、熔断、超时逻辑与单次调用完全相同。

**关键约束**：
- 同批工具调用必须**全部** `request_collaboration`（或全部为其他工具），不混用
- 若某个并发 A2A 失败，其错误作为 tool_result 返回给 LLM，LLM 可决定是否重试或换策略
- 并发结果按输入顺序组合返回，不影响下游 LLM 对结果的理解

```
同批多个 request_collaboration 调用
    ├── asyncio.gather(A2A₁, A2A₂, A2A₃)
    │       ├── A2A₁ → asset_admin（查主机信息）
    │       ├── A2A₂ → alarm_admin（查告警）
    │       └── A2A₃ → rule_admin（查规则）
    └── 结果合并为 ToolMessage 列表，返回给 LLM 继续推理
```

---

## 八、技能执行与安全机制

### 8.1 技能沙箱

#### 执行器选择

| 执行器 | 适用场景 | 隔离级别 |
|--------|---------|---------|
| DockerSandboxExecutor | 生产环境，执行 LLM 生成的代码 | 完全隔离 |
| LocalSandboxExecutor | sandbox_enabled = False 或受信任的版本控制脚本 | 进程内执行 |

两者实现相同执行接口，可无缝切换。

#### Docker 沙箱安全约束

| 约束项 | 值 | 说明 |
|--------|-----|------|
| 网络 | 完全禁用 | 防数据外泄 |
| 运行用户 | nobody | 最低权限，无写权限 |
| 存储 | tmpfs 挂载 /tmp，10m 限制 | 内存盘，进程退出即销毁 |
| 内存 | 256MB | 防 OOM 攻击 |
| CPU | 50% | 防 CPU 独占 |
| 超时 | ≤ 10s | 超时强制终止容器 |

#### AST 静态验证（执行前）

在 Docker 执行前对 LLM 生成的 Python 代码进行 AST 四项检查：

| 检查项 | 拦截内容 |
|--------|---------|
| 禁用危险模块导入 | os、sys、subprocess、shutil 等危险模块 |
| 禁用危险内置函数 | exec、eval、open、__import__ 等 |
| 禁用网络相关导入 | socket、urllib、requests 等 |
| 禁用反射属性访问 | __class__、__bases__、__mro__ 等 |

AST 检查失败直接拒绝，不进入 Docker。

#### SkillInterceptor 拦截链

```mermaid
flowchart LR
    Req[Agent 调用 Skill] --> TGI[ToolGuard 输入过滤\n8KB 截断 + Prompt 注入检测]
    TGI --> Risk{风险等级?}
    Risk -->|high / critical| WAM[WAM Simulator 预推演]
    Risk -->|low / medium| RBAC
    WAM -->|APPROVE| RBAC[RBAC 权限检查]
    WAM -->|REJECT| Deny[拒绝 + 返回原因\nAgent 重规划]
    WAM -->|REVIEW| HITL[触发 HITL]
    RBAC --> Exec[实际执行\nDocker / Local]
    Exec --> Log[写入 skill_execution_logs\n供 Simulator RAG 检索]
    Log --> TGO[ToolGuard 输出过滤]
    TGO --> Done[返回结果]
```

### 8.2 WAM 预推演（WAM Simulator）

借鉴 **World Action Model** 理念，在高风险 Skill 执行前进行 LLM 沙盘推演。

**推演三态决策**：

| 决策 | 含义 | 后续动作 |
|------|------|---------|
| APPROVE | 预测执行安全 | 继续执行 Skill |
| REJECT | 预测有害（不可逆损坏/权限越界等） | 返回拒绝原因，Agent 重规划 |
| REVIEW | 不确定（历史样本少/参数异常） | 触发 HITL，转人工审核 |

**推演输入**：Skill 元信息 + 调用参数 + skill.md 中的 simulation_hints + 最多 5 条相似历史执行样本（pgvector RAG 检索，按相似度排序）。

**异常降级**：推演器自身异常时结果置为 REVIEW（转人工），不阻塞主流程，不默认批准。

### 8.3 执行层技能白名单

技能白名单在**执行层**（`skill_tool.py` 内）进行硬拦截，**不依赖系统提示词约束**。这是第二道防线——即使 Agent 的 system prompt 约束失效，执行层也会直接拒绝越权技能调用。

#### 双层防护机制

| 层次 | 位置 | 机制 | 说明 |
|------|------|------|------|
| 第一层（提示词约束） | system prompt | `_build_skill_constraint_prompt()` 注入白名单提示 | 引导 LLM 不调用越权 Skill |
| 第二层（执行层硬拦截） | `skill_tool.call_skill()` | 检查 `skill_name in allowed_skills`；不在白名单则直接返回错误消息 | 兜底保障，不受提示词注入影响 |

**白名单来源**：`AgentConfig.allowed_skills`，在 Agent MD 的 YAML front matter 中声明。空列表表示**不允许调用任何 Skill**，`None`（字段缺失）表示**允许全部 Skill**（开发/测试用）。

**拒绝响应格式**：拒绝消息包含技能名和当前 Agent 的允许技能列表，提示 Agent 可调用哪些 Skill，使其能够重规划（不触发 HITL，不写执行日志）。

### 8.4 Skill 幂等调用缓存

**目标**：在同一会话（`thread_id`）内，相同参数的 Skill 调用只执行一次；评审重试时第二次调用直接命中缓存，消除重复执行副作用。

#### 缓存设计

| 属性 | 值 |
|------|-----|
| 作用域 | `thread_id`（同一用户同一会话内去重） |
| Key 算法 | `MD5(thread_id + skill_name + canonical_json(params))` |
| 存储后端 | Redis（主）→ 进程内字典（Redis 不可用时降级）|
| TTL | 3600 秒（1小时，覆盖最长会话生命周期） |
| 缓存粒度 | `_is_meaningful_output()` 判断：空字符串 / 纯 `None` / `{}`不缓存，有效输出才写入 |

#### 流程

```mermaid
flowchart LR
    Call[call_skill 被调用] --> WL{在白名单?}
    WL -->|否| Deny[返回拒绝信息]
    WL -->|是| IK[计算幂等 key\nMD5 of thread+name+params]
    IK --> Cache{命中缓存?}
    Cache -->|是| Hit[直接返回缓存结果\n不调用 SkillInterceptor]
    Cache -->|否| Exec[SkillInterceptor 完整拦截链\nToolGuard-WAM-RBAC-执行]
    Exec --> MO{有意义的输出?}
    MO -->|是| Write[写入缓存 TTL=3600s]
    MO -->|否| Pass[不缓存 直接返回]
    Write --> Return[返回结果]
    Pass --> Return
```

**安全约束**：WAM 判定为 `high/critical` 风险的 Skill 即使参数相同也**不缓存**，每次都需经过 WAM 推演，确保人工审核路径不被绕过。

---

## 九、质量保证

### 9.1 评审器（Reviewer）

**防自我确认偏差**：Reviewer 与业务 Agent 默认使用相同 LLM Provider（单 Provider 模式）。如需更强隔离，可在 LLMFactory 中为评审器单独配置不同模型实例。

**Q-score 公式**：

> Q = 0.4 × accuracy + 0.3 × compliance + 0.2 × completeness + 0.1 × safety

放行阈值 **Q ≥ 0.90**；所有维度分数经过安全转换防止 NaN 或越界，LLM 返回非法数值时使用默认值 0.5。

**结构化输出字段**：

| 字段 | 说明 |
|------|------|
| q_score | 综合评审分数 |
| fail_categories | 未达标维度列表（供日志分析） |
| improvement_hints | 可操作改进要点（Agent 重试时注入，定向改进） |

**Fail-Open 设计**：评审器自身异常时将 q_score 赋值为 0.90（恰好满足放行阈值）直接放行，避免评审异常导致 Agent 无限重试死循环。异常可通过 reviewer_feedback 内容识别。

### 9.2 HITL 人工介入

**触发条件**：

| 场景 | 触发方式 |
|------|---------|
| 评审质量持续未达标 | retry_count 达到最大重试次数（默认 3） |
| WAM 推演不确定 | WAM 推演结果为 REVIEW |
| Agent 主动判定需人工 | Agent 显式设置 hitl_required = True |

工作机制：LangGraph 配置在 hitl 节点**前**触发 interrupt，图执行暂停；管理员通过 HITL 恢复接口注入人工回复后，图从断点继续执行。


---

## 十、记忆层

### 10.1 上下文工程与记忆

#### 动态记忆预算分配

每次 Agent 调用时，先估算基础消息 Token 数（系统提示 + 当前对话），然后按以下公式分配记忆预算：

> memory_budget = context_window × 0.8 - base_tokens

按 Token 预算逐条添加记忆，超出预算后停止，替代旧版固定条数截断。

#### 三级上下文裁剪

| 触发阈值（使用率） | 裁剪动作 |
|-----------------|---------|
| ≥ 80% | 保留最近 20 条非系统消息（系统消息始终保留） |
| ≥ 90% | 移除所有工具消息，保留最近 10 条 Human/AI 消息 |
| ≥ 95% | 强制截断至最近 5 条消息 |

`context_window` 来自 `UnifiedProvider.context_window` 属性，值读取自 `settings.llm_context_window`（默认 200,000，可在 `.env` 中按实际模型调整）；兜底值 `settings.token_max`（128,000）。

#### 记忆架构

| 组件 | 作用 |
|------|------|
| pgvector_store | 向量存储，1536 维 IVFFlat 索引，余弦相似度召回；支持 source_agent 和 created_after 过滤（Memory Race 分支检索） |
| memory_agent | 评审通过后**双轨写入**：轨道 1 写入 Raw Q&A context/lesson；轨道 2 触发 Mem0 结构化提取（异常不影响轨道 1） |
| mem0_pipeline | Mem0 Extract-Connect-Learn 管道：LLM 提取原子记忆 → Connect 四级决策（SKIP/UPDATE/CONFLICT→DELETE/INSERT）→ 写入 fact/preference/entity/pattern；矛盾检测仅对 fact/preference 触发，单次 LLM 批量裁决，失败静默 |
| distributed_lock | Redis 分布式锁，TTL=30s，防并发写冲突 |

### 10.2 Memory Race（记忆竞速）

Memory Race 是一种**最优记忆投机执行**机制：对同一用户请求并行运行 N 个 Agent 实例，每个实例携带不同的记忆上下文策略，由 Batch Reviewer 作为奖励代理（Reward Proxy）对 N 个候选回答进行 Group Relative Scoring，选出质量最高的分支作为最终输出。

#### 触发门控（四重条件，同时满足）

| 条件 | 阈值/值 | 说明 |
|------|--------|------|
| memory_race_enabled | True | 功能总开关 |
| agent_confidence | < 0.8（可配置） | Agent 自我评估置信度不足 |
| 用户输入包含分析关键词 | 分析/诊断/排查/调查/原因/趋势/对比/历史/评估/优化/根因/预测 等 | 语义条件，避免简单查询触发竞速 |
| a2a_depth | == 0 | 仅顶层请求触发，防止子 Agent 递归放大成本 |

**负载退化**：AgentMonitor 检测到全局队列积压 ≥ 20 时，N 自动降级为 1，直接注入 longterm_global 不竞速。

#### 三分支记忆策略

| 分支 ID | 策略 | 记忆来源 | 适合场景 |
|---------|------|---------|---------|
| recent_local | 近期局部 | 当前用户，最近 7 天内（可配置） | 短期行为模式、近期操作记录 |
| longterm_global | 长期全局 | 当前用户，无时间限制 | 深度业务知识、历史决策逻辑 |
| cross_agent | 跨 Agent 经验 | 当前用户，通过 source_agent 过滤排除本 Agent 自己写入的记忆 | 其他 Agent 专家经验复用 |

#### 执行流程

```mermaid
sequenceDiagram
    participant SUP as supervisor
    participant MSS as memory_strategy_selector
    participant A1 as Agent(recent_local)
    participant A2 as Agent(longterm_global)
    participant A3 as Agent(cross_agent)
    participant MRA as memory_race_aggregator
    participant Rev as reviewer

    SUP->>MSS: 路由到 memory_strategy_selector
    MSS->>MSS: 门控判断（confidence + 关键词 + depth）
    par 并行预取三分支记忆（asyncio.gather）
        MSS->>MSS: fetch recent_local（7天内）
        MSS->>MSS: fetch longterm_global（全量）
        MSS->>MSS: fetch cross_agent（其他Agent经验）
    end
    MSS->>MSS: 写入 memory_race_branches，memory_race_expected_n=3
    Note over MSS: 边函数 make_memory_selector_router 读取 branches 发出 Send x3
    par 三分支并行执行（LangGraph Send API 原生并发）
        MSS-->>A1: Send(agent, injected=recent_local)
        MSS-->>A2: Send(agent, injected=longterm_global)
        MSS-->>A3: Send(agent, injected=cross_agent)
    end
    A1-->>MRA: memory_race_results += [{branch_id, response, status=ok}]
    A2-->>MRA: memory_race_results += [{branch_id, response, status=ok}]
    A3-->>MRA: memory_race_results += [{branch_id, response, status=ok}]
    Note over MRA: operator.add 自动累积，等待 len=expected_n=3
    MRA->>MRA: Batch Reviewer（单次 LLM，Group Relative Scoring）
    MRA->>Rev: final_response = 最优分支回答
```

#### Fail-Safe 设计

| 场景 | 行为 |
|------|------|
| 单分支异常 | 写入状态为 failed、q_score 为 0 的占位符，确保 fan-in 感知，不阻塞其他分支 |
| Batch Reviewer 异常 | 降级为按到达顺序选第一个有效分支 |
| 全部分支失败 | 触发 HITL，并说明竞速失败原因 |
| 负载积压退化（N=1） | 直接注入 longterm_global 上下文，不竞速，退化为普通执行路径 |

#### 关键 State 字段（Memory Race 专属）

| 字段 | Reducer | 说明 |
|------|---------|------|
| memory_race_branches | 覆盖 | 预取的 N 组记忆，边函数读取后发 Send 扇出，不参与 fan-in |
| injected_memory_context | 覆盖 | 各分支携带的专属注入记忆，非空时 agent_loader 优先使用 |
| memory_race_branch_id | 覆盖 | 当前分支标识，非空时 route_after_agent 路由到 aggregator |
| memory_race_expected_n | 覆盖 | 总分支数，fan-in 等待依据 |
| memory_race_results | 自动累积（operator.add） | 各分支执行结果，结果数 >= expected_n 时开始评审 |
| memory_race_enabled | 覆盖 | 竞速激活标志，防门控重叠触发 |

#### 配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| memory_race_enabled | True | 总开关 |
| memory_race_n | 3 | 分支数（2=Recent+LongTerm，3=加 CrossAgent） |
| memory_race_confidence_threshold | 0.8 | 触发门控置信度阈值 |
| memory_race_sem_degrade_threshold | 20 | 队列积压退化为 N=1 的阈值 |
| memory_race_recent_days | 7 | 近期时间窗口（天） |
| memory_race_top_k | 5 | 各分支检索条数 |

---

### 10.3 Mem0 结构化记忆管道

Mem0 管道在现有 pgvector 基础上引入**结构化记忆提取**，与常规 Raw Q&A 写入并行运行（双轨写入），使 Agent 既能检索上下文级记忆，也能精准查询原子事实和用户偏好。

#### 三阶段管道（Extract-Connect-Learn）

```mermaid
flowchart LR
    QA["Q&A 对话\nuser_input + final_response"] --> E
    E["Extract\nLLM 提取原子记忆\nfact/preference/entity/pattern\n最多5条 confidence>=0.5"] --> C
    C["Connect\n语义相似度检索\ntop_k=3 同 memory_type"] --> D{相似度}
    D -->|>=0.96| Skip[SKIP\n完全重复丢弃]
    D -->|0.88~0.96| Update[UPDATE\n覆盖旧记忆\n保持原 memory ID]
    D -->|0.55~0.88\nfact/preference only| Conflict{LLM 矛盾检测\n_check_and_delete_conflicts}
    D -->|< 0.55| Insert[INSERT\n写入新记忆]
    Conflict -->|逻辑互斥| Delete[DELETE\n删除过时旧记忆]
    Conflict -->|可共存| Insert
    Delete --> Insert
    Update --> L[Learn\npgvector 持久化]
    Insert --> L
```

#### Connect 阶段四级决策

| 相似度区间 | 动作 | 触发类型 | 说明 |
|-----------|------|---------|------|
| ≥ 0.96 | **SKIP** | 全部 | 几乎相同，直接丢弃防重复 |
| 0.88 ~ 0.96 | **UPDATE** | 全部 | 同实体有新值，原地覆盖（保留原 ID） |
| 0.55 ~ 0.88 | **CONFLICT→DELETE/KEEP** | fact / preference 专属 | LLM 单次批量裁决：逻辑互斥则删除旧记忆，可共存则跳过删除 |
| < 0.55（或无矛盾） | **INSERT** | 全部 | 新增独立记忆 |

> entity / pattern 类型跳过矛盾检测（累积性记忆，同一实体可存多条记录）。

#### 与常规写入对比

| 维度 | 轨道 1（常规 context）| 轨道 2（Mem0 结构化） |
|------|---------------------|---------------------|
| 内容粒度 | 整段 Q&A 对 | 单条原子事实/偏好 |
| 记忆类型 | context / lesson | fact / preference / entity / pattern |
| 去重策略 | 无（每次追加） | 语义去重 + 矛盾检测（Connect 阶段自动删除过时记忆） |
| 适合召回 | 上下文理解、历史行为轨迹 | 精准事实查询、偏好遵循 |
| 失败影响 | 若失败整轮记忆丢失 | 不影响轨道 1（独立异常处理） |

#### 原子记忆类型

| 类型 | 含义 | 示例 |
|------|------|------|
| fact | 客观事实（配置参数、历史事件） | 告警规则 CPU_High 阈值设置为 85% |
| preference | 用户偏好（输出格式、处理习惯） | 用户偏好查询结果以表格格式输出 |
| entity | 关键实体（设备名、告警 ID、规则名） | 服务器 prod-db-01 属于生产数据库集群 |
| pattern | 行为模式（习惯性操作序列） | 排查告警时用户固定先查 7 天趋势 |

#### 矛盾检测机制

当新记忆与现有记忆相似度落在 0.55 ~ 0.88 区间时，说明两者描述同一领域但内容可能存在状态变化（如阈值从 85% 修改为 90%）。此时触发单次 LLM 批量裁决：

- 对每条候选旧记忆判断与新记忆是否**逻辑互斥**
- 互斥（旧值已过时）→ 标记为 DELETE，在 INSERT 前执行删除
- 可共存（独立事实）→ 标记为 KEEP，保留原有记忆

**设计约束**：
- LLM 调用限制 max_tokens=256，严格控制矛盾检测成本
- 矛盾检测函数异常时静默返回空结果，不阻塞后续写入
- 仅删除旧记忆，不修改新记忆的写入逻辑（DELETE 在 INSERT 之前执行）

#### Agent 主动查询接口

search_memory 工具支持 structured_only 参数，传入 True 时仅查询 Mem0 结构化记忆（fact/preference/entity/pattern 类型），跳过常规上下文记忆。返回结果带有类型标注，区分结构化记忆与上下文记忆，便于 Agent 定向引用精准事实。

---

### 10.4 记忆反幻觉防护

记忆系统引入两类幻觉风险：**注入上下文幻觉**（Agent 将历史记忆当作当前状态直接陈述）和 **A2A 合成幻觉**（a2a_coordinator 在合成结果时捏造子任务未返回的内容）。系统对两类风险均实施硬约束。

#### 1. 注入上下文防护（记忆 Staleness 分类）

记忆注入时按类型拆分为两个不同语义的区块：

| 类型 | 区块标题 | 允许直接使用 | 说明 |
|------|---------|------------|------|
| `lesson`（经验教训） | 【经验教训（可直接应用于本次行为策略）】 | ✅ 是 | 行为指导，不依赖时效性 |
| 其他（`q_a/fact/preference/entity/pattern`） | 【历史背景参考（⚠️ 数据可能已过期）】 | ❌ 否 | 须通过工具实时查询验证后才可引用 |

**`_MEMORY_HANDLING_PROMPT` 约束规则（注入所有 Agent 的 system prompt）**：

| 场景 | 约束 |
|------|------|
| 历史背景（非 lesson）注入 | 仅供背景了解，不得直接作为当前系统状态陈述 |
| `search_memory` 返回非空 | 可结合历史注入信息对比，标注"与历史记录一致"或"状态已变更" |
| `search_memory` 返回空 | 在回答开头注明"历史记忆中无相关查询记录，以下为实时查询结果"，禁止出现任何历史一致性声明 |
| 根本原则 | 回答中引用的每一个当前事实，必须来自本次工具调用的实时返回 |

#### 2. A2A 合成反幻觉约束（_SYNTHESIS_SYSTEM_PROMPT）

`a2a_coordinator._synthesize_parallel_results()` 合成子任务结果时，LLM 被注入严格事实约束：

| 禁止行为（违反 = 幻觉违规） | 说明 |
|----------------------------|------|
| **推断** | 基于子任务结果做出未被明确陈述的结论 |
| **外推** | 补充子任务中未返回的字段或数值 |
| **交叉编造** | 将 A 子任务的数据与 B 子任务的数据合并生成新的关联陈述 |
| **填充** | 用常识或经验填补子任务返回为空/缺失的部分 |

**Human 消息标注**：子任务结果区块标题为"各子任务执行结果（唯一可信数据来源）"，确保 LLM 以子任务返回原文作为唯一事实来源。

**缺失数据处理规范**：
- 子任务返回空结果 → 明确写出 "[子任务域] 查询无结果"
- 子任务被拒绝 → 说明 "[子任务名] 未执行/被拒绝，该部分数据不可用"

#### 3. Soft Dependency Retry（软依赖重试）

当 A2A 协调器检测到后序任务 T2 执行时**未使用**前序任务 T1 的新鲜数据（`soft_dep_check is_empty=True`，即 T2 在工具调用中使用了历史记忆而非 T1 的实时返回），触发软依赖重试：

| 步骤 | 操作 |
|------|------|
| 1. 检测 | 检查 T1 完成后 T2 的工具输入中是否出现 T1 结果的关键内容 |
| 2. 注入 | 将 T1 返回结果注入 T2 的重试上下文 |
| 3. 重试 | 以更新后的 context 重新执行 T2 |
| 4. 结果 | 使用 T2 第二次执行的结果替换第一次执行的结果 |

**设计意图**：防止 T2（如告警查询）在 T1（如设备查询）结果尚未注入时使用历史缓存的主机名/设备ID，导致跨任务数据不一致。

---

---

## 十一、API 接口规范

### 对话会话（/sessions）

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | /sessions/chat | 非流式对话；thread_id 为空时自动创建新会话；支持 /stop 命令 |
| POST | /sessions/chat/stream | SSE 流式对话；断连自动取消；支持 /stop 命令 |
| POST | /sessions/{thread_id}/resume | HITL 恢复：注入人工回复，继续被暂停的图执行 |
| POST | /sessions/{thread_id}/cancel | Stop 按钮：触发双层取消，返回 204 No Content |
| POST | /sessions/close | 关闭会话，后续消息拒绝 |
| GET  | /sessions/{thread_id}/status | 查询会话状态、成本、Token 用量 |

> [!WARNING] [SEC-IDOR:FIX]
> 所有带 thread_id 的端点均校验 session.user_id == current_user.id（来自 JWT），仅 admin 角色可跨用户访问。user_id 禁止由客户端传递。

### 认证（/auth）

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | /auth/login | 用户名 + 密码 → Access Token（JWT）+ Refresh Token |
| POST | /auth/logout | 吊销 Access Token jti（加入 Redis 黑名单） |
| POST | /auth/refresh | Refresh Token → 新 Access Token |

登录失败 5 次锁定 15 分钟（SEC-BRUTE），认证失败统一返回"账号或密码错误"（SEC-UNAUTH）。

### Agent / Skill 管理（/admin，需 admin 角色）

| 方法 | 路径 | 说明 |
|------|------|------|
| GET   | /admin/agents/files | 列出 agents/ 目录下所有 .md 文件 |
| POST  | /admin/agents/sync | 扫描 agents/ 目录，upsert 到 DB（不覆盖 is_active） |
| PATCH | /admin/agents/{name}/activate | 启用 Agent，触发热更新 |
| PATCH | /admin/agents/{name}/deactivate | 停用 Agent，触发热更新 |
| POST  | /admin/skills/sync | 扫描 skills/*/skill.py，upsert 到 DB |

---


### SSE 流式推送

**事件类型**：

| 事件类型 | 触发时机 | 关键字段 |
|---------|---------|---------|
| partial_result | 每个 Agent 节点完成时 | agent, content |
| final_result | LangGraph 图执行完毕 | response, cost_usd, trace_id, hitl_required |
| cancelled | 客户端断连或 Redis 取消标志命中 | message |
| error | 执行异常 | message |
| done | 流结束标志 | — |

**取消检测**（每轮事件循环）：先检测客户端是否断连（Stop 按钮），再检测 Redis 取消标志（/stop 命令），任一触发则推送 cancelled 事件并返回。

**DB 统计更新**：通过后台任务在流关闭后异步写入，不阻塞响应流。Token 统计从图执行事件中提取，输入/输出分开统计。


---

## 十二、目录结构

```
AgentsLangGraph/
├── agents/                         # 文件驱动 Agent 声明（文件存在即启用）
│   ├── alarm_admin.md
│   ├── asset_admin.md
│   └── rule_admin.md
│
├── skills/                         # Skill 定义
│   ├── query_alarm/
│   │   ├── skill.md                # 技能声明（元信息 + simulation_hints）
│   │   └── skill.py                # 技能实现
│   └── ...
│
├── scripts/                        # 运维/初始化脚本
│
├── mcp_servers.yaml                # MCP 服务器配置（默认 servers:[]，按需添加）
├── llm_models.yaml                 # 多档 LLM 模型配置（fast/balanced/powerful + node_models + auto）
│
├── src/
│   ├── main.py                     # FastAPI 入口 + 后台 watchdog 任务 + MCPGateway 初始化
│   ├── config.py                   # 全局配置（所有密钥使用 SecretStr）
│   ├── agent_loader.py             # Agent 加载器（parse / load / create_node / MCP 工具注入）
│   │
│   ├── mcp/                        # MCP 基础设施层
│   │   ├── gateway.py              # MCPGateway：STDIO/SSE 长生命期连接管理
│   │   ├── tool_adapter.py         # MCP 工具 → LangChain StructuredTool 适配器
│   │   └── negotiation_server.py   # MicroNegotiationSession：进程内 bulletin board 协商
│   │
│   ├── control_plane/              # 管控层（REST API）
│   │   ├── auth/                   # 认证（JWT jti 白名单 + 黑名单；jwt_handler / models / password）
│   │   ├── rbac/                   # 权限控制（RBAC；middleware / permissions / resource_guard）
│   │   ├── hot_reload/             # 热更新（publisher 发布 / subscriber 订阅 Redis Pub/Sub）
│   │   ├── rate_limit/             # 令牌桶限流（token_bucket / backoff）
│   │   ├── registry/               # Agent/Skill DB 注册表（agent_registry / skill_registry）
│   │   └── routers/
│   │       ├── session_router.py   # /sessions 端点
│   │       ├── auth_router.py      # /auth 端点
│   │       ├── agent_router.py     # /agents 端点
│   │       ├── skill_router.py     # /skills 端点
│   │       └── admin_router.py     # /admin 端点
│   │
│   ├── graph/                      # LangGraph 图编排层
│   │   ├── builder.py              # 图编译器（热更新 + 蓝绿切换 + CapabilityRegistry 同步）
│   │   ├── state.py                # GraphState TypedDict（核心数据契约，全量 Reducer 注解）
│   │   ├── edges.py                # 条件边函数（含竞速扇出边函数）
│   │   │
│   │   ├── nodes/                  # 图节点
│   │   │   ├── rule_router.py              # 关键词快速路由
│   │   │   ├── supervisor.py               # LLM 意图路由（含置信度写入）
│   │   │   ├── parallel_planner.py         # 并行任务规划器（Kahn DAG 校验）
│   │   │   ├── a2a_coordinator.py          # A2A 协调器（DAG 调度 + 并发控制 + 协商）
│   │   │   ├── dynamic_orchestrator.py     # 动态编排器（能力搜索 + 负载均衡）
│   │   │   ├── memory_strategy_selector.py # 记忆策略选择器（门控 + 预取 + 竞速触发）
│   │   │   ├── memory_race_aggregator.py   # 竞速聚合器（Batch Reviewer + 择优）
│   │   │   ├── direct_answer.py            # 直接答案节点（简单问题快速响应）
│   │   │   ├── reviewer.py                 # 质量评审（Q-score ≥ 0.90）
│   │   │   ├── memory_agent.py             # 记忆写入节点（评审通过后双轨写入 pgvector + Mem0）
│   │   │   └── simulator.py               # WAM 预推演节点（高风险 Skill 三态决策）
│   │   │
│   │   ├── tools/                  # 工具层
│   │   │   ├── registry.py             # 统一工具注册表（ToolRegistry 全局单例 + ToolBuildContext）
│   │   │   ├── memory_tool.py          # search_memory 工具（支持 structured_only 参数）
│   │   │   ├── skill_tool.py           # call_skill 工具（执行层白名单 + 幂等缓存）
│   │   │   ├── a2a_tool.py             # request_collaboration 工具
│   │   │   └── command_tool.py         # shell 命令工具（需 sandbox_allow_shell_command=True）
│   │   │
│   │   └── harness/                # 驾驭工程（横切关注点）
│   │       ├── cancel_manager.py       # 双层取消（Hard asyncio.Task + Soft Redis）
│   │       ├── context_trimmer.py      # 三级上下文裁剪 + 动态记忆预算
│   │       ├── adaptive_sem.py         # 自适应信号量（三态熔断 + 背压）
│   │       ├── hitl.py                 # HITL 节点
│   │       ├── capability_registry.py  # CapabilityRegistry：pgvector 语义能力检索
│   │       └── agent_monitor.py        # AgentMonitor：Redis 实时 Agent 负载追踪
│   │
│   ├── sandbox/                    # 沙箱执行层
│   │   ├── executor.py             # DockerSandboxExecutor（生产环境完全隔离）
│   │   ├── local_executor.py       # LocalSandboxExecutor（受信任脚本本地执行）
│   │   ├── interceptor.py          # SkillInterceptor（拦截链入口）
│   │   ├── tool_guard.py           # ToolGuard（8KB 截断 + Prompt 注入过滤）
│   │   ├── validator.py            # AST 四项安全检查
│   │   └── schemas.py              # 沙箱执行入参/出参 Pydantic 模型
│   │
│   ├── memory/                     # 记忆系统（双轨写入）
│   │   ├── pgvector_store.py           # 向量存储（1536维 IVFFlat，含 source_agent/created_after 过滤）
│   │   ├── mem0_pipeline.py            # Mem0 Extract-Connect-Learn 结构化记忆管道
│   │   ├── skill_execution_log_store.py # Skill 执行日志存储（WAM RAG 检索来源）
│   │   ├── checkpointer.py             # LangGraph Checkpointer（状态持久化）
│   │   ├── context_manager.py          # 记忆上下文拼装辅助工具
│   │   └── distributed_lock.py         # Redis 分布式锁（TTL=30s）
│   │
│   ├── gateway/                    # 语义安全网关
│   │   ├── gateway_middleware.py   # FastAPI 中间件：向量预过滤 + LLM 精判
│   │   ├── vector_filter.py        # 向量初筛（pgvector 语义相似度门控）
│   │   └── llm_judge.py            # LLM 精判（高风险请求二次判断）
│   │
│   ├── llm/
│   │   ├── factory.py              # LLMFactory（多档模型 + _ObservableModel wrapper）
│   │   ├── base.py                 # LLMProvider 抽象基类
│   │   ├── unified_provider.py     # UnifiedProvider：单 Provider 模式（环境变量配置）
│   │   ├── configurable_provider.py # ConfigurableProvider：读取 llm_models.yaml 多档配置
│   │   ├── anthropic_provider.py   # Anthropic Claude 官方 SDK 接入
│   │   ├── openai_provider.py      # OpenAI-compatible 接口接入（含 Gemini/本地模型）
│   │   ├── model_config.py         # llm_models.yaml 解析与模型配置数据模型
│   │   ├── complexity.py           # 请求复杂度评估引擎（auto 模式分档依据）
│   │   └── tier_health.py          # 档位健康管理（滑动窗口失败计数 + 降级 TTL）
│   │
│   ├── db/                         # 数据库层
│   │   ├── models/
│   │   │   ├── base.py                 # ORM 基类（创建/更新时间戳 mixin）
│   │   │   ├── user.py                 # User ORM 模型（认证主体）
│   │   │   ├── agent.py                # Agent ORM 模型（注册表 + is_active 开关）
│   │   │   ├── skill.py                # Skill ORM 模型（注册表）
│   │   │   ├── session.py              # Session ORM 模型（对话生命周期）
│   │   │   ├── memory.py               # Memory ORM 模型（长期记忆 + pgvector 向量列）
│   │   │   └── skill_execution_log.py  # Skill 执行日志 ORM 模型（WAM RAG 检索来源）
│   │   ├── engine.py               # 异步 SQLAlchemy 引擎创建
│   │   └── session.py              # AsyncSessionLocal 会话工厂
│   │
│   └── observability/
│       ├── langfuse_client.py      # Langfuse 全链路追踪（TraceID 传递）
│       ├── trace_middleware.py     # 请求级 trace_id 注入（FastAPI 中间件）
│       └── metrics.py              # Prometheus 指标定义与注册
│
├── tests/
│   ├── unit/                       # 单元测试（无外部依赖）
│   ├── integration/                # 集成测试（需要 LLM API Key）
│   └── e2e/                        # 端到端测试（需完整环境）
│
├── alembic/                        # DB 迁移脚本
├── docker-compose.yml              # PG + Redis 本地启动
└── .env.example                    # 环境变量模板
```

---

## 十三、可观测性设计

### Langfuse 全链路追踪

每个请求生成 trace_id（UUID4），通过 GraphState.trace_id 传递到所有节点。

| 节点 | Span 名 | 关键追踪指标 |
|------|---------|------------|
| Supervisor | supervisor | intent, confidence, cache_hit |
| 业务 Agent | {agent_name} | tool_calls, react_steps, cost_usd |
| Reviewer | reviewer | q_score, accuracy, compliance, fail_categories, retry_count |
| WAM Simulator | simulator | decision, risk_score, confidence |
| A2A Coordinator | a2a_coordinator | task_count, success_count, hedge_used |
| Memory Agent | memory_agent | memories_written, embedding_tokens |

### 取消事件追踪

| 日志事件 | 说明 |
|----------|------|
| cancel_manager.hard_cancel | Hard Cancel 成功（找到运行中的 Task） |
| cancel_manager.soft_cancel_flag_set | Redis 标志位已写入 |
| {agent_name}.soft_cancelled | Agent 节点检测到 Redis 取消标志 |
| session.chat_cancelled | /chat 端点收到 CancelledError |
| session.stream_client_disconnected | SSE 端点检测到客户端断连 |

### 成本追踪

输入 Token 和输出 Token 分开统计，DB 写入时相加到 sessions.total_tokens_used。取消的请求不写统计，避免成本虚高。

### 后台 Watchdog（src/main.py）

| 任务 | 说明 |
|------|------|
| hitl_watchdog | 定期扫描超时未处理的 HITL 会话，发送告警通知 |
| session_idle_watchdog | 关闭空闲超时（默认 30 分钟）的会话 |

---

## 十四、架构决策记录

按实际决策发生顺序排列，分六个阶段：核心基础 → LLM 层 → 路由层 → A2A 协作 → Agent 执行 → 记忆层。

### 阶段一：核心基础设施（状态契约、图机制、取消语义）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 01 | add_messages reducer 不可直接覆盖 | `Annotated[list, add_messages]` 会 merge 而非替换 | 需要清空历史时，移除所有消息对象重建，不能赋空列表 |
| 02 | HITL interrupt_before 需要 checkpointer | checkpointer=None 时中断状态仅在内存保留 | 生产环境应配置 AsyncRedisCheckpointer 或 AsyncPostgresCheckpointer |
| 03 | CancelledError 不被 except Exception 捕获 | Python 3.8+ 中 CancelledError 继承 BaseException | agent_loader 的 except Exception 天然不捕获，Hard Cancel 可正确传播到 session_router |
| 04 | 取消时不写 DB 统计 | 取消的请求无完整可计费输出 | except CancelledError 路径直接返回，跳过 DB 更新 |
| 05 | SSE BackgroundTask 的时序风险 | BackgroundTask 在 response 完全发送后执行，进程崩溃则统计丢失 | 可用 Redis Stream 替代 BackgroundTask 实现更可靠的异步写入 |

### 阶段二：LLM 层（Provider 统一、多档配置、可观测性）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 06 | 废弃主备切换，改为单 Provider 统一配置（UnifiedProvider） | 原 LLMFactory 维护双轨切换逻辑，故障转移阈值难以调优，且引入"幻觉切换" | 以 LLM_PROVIDER / LLM_MODEL / LLM_API_KEY / LLM_BASE_URL 四项配置完全决定后端；支持 anthropic 官方 SDK 和所有 OpenAI-compatible 接口 |
| 07 | 多档 LLM 配置（llm_models.yaml）替代单一环境变量 | 单一 LLM_* 环境变量无法为不同节点（路由/执行/评审）指定不同模型，复杂任务无法自动升档 | llm_models.yaml 定义 fast/balanced/powerful 三档；node_models 静态分配节点→档位；auto 模式按复杂度动态分档；tier_health 管理档位健康状态 |
| 08 | _ObservableModel wrapper 统一记录 LLM 调用时延 | LLM 调用时延分散在各 Node 的 try/except 块中，难以纵向对比各 Agent 性能 | factory.get_observable_model() 返回薄 wrapper，在 ainvoke() 前后打 DEBUG 日志（latency_ms/input_chars/output_chars），不影响 Langfuse span |

### 阶段三：路由层（Supervisor 缓存、动态编排、上下文规范化）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 09 | Supervisor 缓存用 MD5 而非 hash() | PYTHONHASHSEED 在多进程/重启时不同，hash() 无法跨进程共享缓存 | 使用 hashlib.md5 保证跨进程一致性 |
| 10 | 动态编排器仅在 confidence < 0.4 且未知意图时触发 | 若阈值过高，已能正确路由的请求也会经过 LLM 能力搜索，增加无谓延迟 | 双重条件（低置信度 + intent 未命中路由表）保证完全向后兼容，所有现有高置信度路由不受影响 |
| 11 | CapabilityRegistry 复用 long_term_memory 表 | 专用 capabilities 表需要新 migration，增加部署复杂度 | 以 memory_type="capability" + 哨兵 user_id 区分，零迁移；需一次性手动插入哨兵用户行 |
| 12 | 动态编排器 load_factor 最低值 0.1 | 高负载 Agent 权重归零，会导致即使只有一个匹配 Agent 也无法被选中 | max(0.1, 1.0 - load_score/3.3) 确保任何 Agent 始终有非零权重；3.3 为 load_score 的经验最大值 |
| 13 | AgentMonitor 使用独立 Redis 连接池 | 与 cancel_manager 共用连接池可能导致取消信号延迟 | agent_monitor 内维护独立连接池（最大连接数 10），懒加载单例模式，与 cancel_manager 解耦 |
| 14 | 代词正则覆盖 他/她/它，而非仅 它 | 测试中发现人称代词"他"在用户描述人/设备时均常用（"查一下与他相关的规则"中"他"指代 IP 所属主机），仅匹配"它"覆盖不完整 | 扩展代词 Pattern 同时包含 `它/他(?:的)?/她(?:的)?`；匹配后的涉及域检测逻辑不变 |
| 15 | 上下文规范化在 rule_router 内执行而非独立节点 | 代词解析若作为独立节点会增加一跳延迟（+LangGraph 调度开销），且需要在 state 中传递解析结果 | 在 rule_router 的 `_dynamic_node` 首步执行代词检测+实体提取，结果写入 context_hint 随同路由决策一次返回；零额外 LangGraph 跳数 |
| 16 | 跨域上下文门控使用 context_hint 纯正则判断，而非 LLM 调用 | 代词指代跨域问题若直接交 LLM 判断（Supervisor），需要多一次 LLM 调用；但完全跳过 Supervisor 又可能误路由 | rule_router 内纯正则判断（<0.1ms）：涉及域 ≥ 2 → 门控放行交 Supervisor；Supervisor 注入 context_hint 引导 LLM 做精确决策 |
| 17 | Supervisor 缓存键由 MD5(user_input) 改为 MD5(user_input\|context_hint) | 同一用户问句在不同对话上下文中指代不同实体，缓存命中会返回错误路由结果 | context_hint 包含代词解析结果，不同历史上下文产生不同 context_hint，自然区分相同问句的不同语义场景；TTL=60s 保证缓存不会长期积累 |

### 阶段四：A2A 协作（DAG 安全、深度防循环、顺序保证、协商机制、合成质量）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 18 | DAG 循环检测（Kahn 算法） | LLM 生成的依赖图可能含环 | Kahn 算法检测后直接拒绝并降级 supervisor，不进入死循环 |
| 19 | A2A 防循环 depth ≤ 3 | Agent 间可无限委派形成递归 | a2a_depth 字段记录深度，超过 3 拒绝进一步委派 |
| 20 | DAG 调度结果顺序保证 | asyncio.gather 完成顺序不确定，append 会破坏顺序 | 预分配 [None] × len(tasks) 槽位，按输入下标写入 |
| 21 | MCP 微观协商绕过 Transport 复杂性 | anyio STDIO stream 的生命周期管理复杂，易引入竞态 | 进程内直接调用 LLM，仅采用 MCP schema 格式定义报文，保留接口标准化，便于未来升级为真实 MCP 传输 |
| 22 | A2A 合成 prompt 注入事实约束，禁止推断/外推/交叉编造 | _synthesize_parallel_results() LLM 在合成时捏造子任务未返回的内容，accuracy=0.30 | _SYNTHESIS_SYSTEM_PROMPT 列举四类禁止行为；human_content 标注"唯一可信数据来源"；缺失数据必须显式标注不可用 |

### 阶段五：Agent 执行（能力声明、代码架构、评审策略、技能安全、记忆防幻觉）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 23 | capabilities YAML front matter 声明，不写则默认全开 | 强制启用所有能力（记忆注入、竞速等）导致轻量 Agent 产生不必要的 Token 消耗 | capabilities 字典所有 key 均有默认值，不填则行为不变，完全向后兼容；精细控制从写配置开始，不修改 Python |
| 24 | agent_node() 从 ~550 行大闭包提取为 ~100 行编排器 + 9 个 helper 函数 | 大函数难以单独测试，每次新增能力都要修改核心闭包，回归风险高 | 各 helper 为模块级函数，参数显式传递，可独立 mock；不引入 Context 对象或 Hook 注册表，避免过度设计 |
| 25 | Reviewer 异常 fail-open 赋 0.90 而非 1.0 | 需要区分正常通过与降级通过 | 0.90 恰好满足放行阈值，reviewer_feedback 内容包含"降级放行"字样，可在日志中识别 |
| 26 | 执行层技能白名单为硬拦截，不依赖 system prompt 约束 | 提示词约束可被 Prompt 注入或长对话覆盖，存在绕过风险 | skill_tool.call_skill() 直接检查 allowed_skills，拒绝时返回错误消息而非异常，Agent 可以重规划 |
| 27 | Skill 幂等缓存作用域为 thread_id，不跨会话 | 跨会话缓存可能将过期数据返回给不同请求，违反数据新鲜性约束 | key = MD5(thread_id + skill_name + canonical_params)，TTL=3600s；评审重试命中缓存，不同用户/不同会话天然隔离 |
| 28 | 记忆注入时 lesson 与历史背景分区，标注不同语义 | Agent 把历史 Q&A 记录当作当前系统状态陈述，导致"记忆幻觉"（accuracy=0.30） | 注入时分为两个区块：lesson（可直接应用）和历史背景（需工具验证）；_MEMORY_HANDLING_PROMPT 明确规定不同使用规范 |

### 阶段六：记忆层（竞速 Fan-in、边函数分发、门控条件、Batch 评分、Mem0 隔离）

| # | 决策 | 背景 | 结论 |
|---|------|------|------|
| 29 | Memory Race 使用 operator.add reducer 实现 fan-in | Send API 扇出 N 个分支，需无竞争地收集所有结果 | memory_race_results 标注 operator.add，各分支返回时自动追加；aggregator 检查结果数 >= expected_n 决定是否开始评分 |
| 30 | Memory Race 边函数发出 Send，而非节点函数 | 节点返回 list[Send] 与条件边存在语义歧义；边函数返回 list[Send] 是文档推荐的 fan-out 模式 | memory_strategy_selector_node 将预取结果写入 state，边函数读取后发出 Send，与 parallel_planner 保持相同模式 |
| 31 | Memory Race 仅在 a2a_depth == 0 时触发 | 子 Agent 也触发竞速，LLM 调用在 A2A 链路下会指数级放大成本 | 门控检查 a2a_depth == 0，确保竞速仅在顶层用户请求发生 |
| 32 | Batch Reviewer 使用单次 LLM 调用进行 Group Relative Scoring | 逐一评分代价 = N × LLM 调用，且各次评分缺乏比较基准，高分膨胀问题明显 | 单次调用输入所有 N 个候选，LLM 做相对比较打分，评分更具区分度；同时节省 N-1 次 LLM 调用成本 |
| 33 | Mem0 管道失败不影响常规记忆写入 | 结构化提取需额外 LLM 调用，可能超时或返回格式异常 | memory_agent 将 Mem0 pipeline 包裹在独立 try/except 中，仅写 warning 日志；轨道 1（Raw Q&A）已先完成，不受影响 |
| 34 | Mem0 矛盾检测仅对 fact/preference 类型触发 | entity/pattern 是累积性记忆，同一实体可有多条历史条目，互斥语义不成立，若对其做矛盾删除会误删合法历史 | Connect 阶段增加矛盾检测类型门控，语义互斥仅在 fact/preference 检测；entity/pattern 直接走 INSERT 路径 |

---


## 附录：关键流程时序图

### 完整单轮对话流程

```mermaid
sequenceDiagram
    participant C as 客户端
    participant SR as session_router
    participant G as LangGraph 图

    C->>SR: POST /sessions/chat
    SR->>SR: clear_cancel()
    SR->>SR: register_task()
    SR->>G: ainvoke(state)
    Note over G: rule_router（代词检测→context_hint；关键词匹配，未命中）
    Note over G: supervisor（LLM 路由 / 缓存命中；注入 context_hint）
    Note over G: alarm_admin（ReAct 推理）
    Note over G: skill_executor（WAM Sim → 执行 Skill）
    Note over G: reviewer（Q-score ≥ 0.90）
    Note over G: memory_agent（写入 pgvector）→ END
    G-->>SR: result
    SR->>SR: unregister_task()
    SR->>SR: update DB stats
    SR-->>C: ChatResponse
```

### 用户主动取消流程

```mermaid
sequenceDiagram
    participant C as 客户端
    participant SR as session_router
    participant CM as Cancel Manager
    participant AN as Agent 节点

    C->>SR: POST /sessions/chat
    SR->>CM: register_task(thread_id, task)
    SR->>AN: ainvoke()（图执行中）
    Note over AN: 执行中...
    C->>SR: POST /sessions/{thread_id}/cancel
    SR->>CM: request_cancel(thread_id)
    CM->>AN: Task.cancel()（Hard Cancel）
    CM->>CM: Redis setex agent:cancel:{id}（Soft Cancel）
    AN-->>SR: CancelledError
    Note over SR: 不写 DB 统计
    SR-->>C: "执行已被用户取消，请重新发送消息继续对话"
    SR->>CM: unregister_task(thread_id)
```

### HITL 人工介入流程

```mermaid
sequenceDiagram
    participant C as 客户端
    participant SR as session_router
    participant G as LangGraph 图

    C->>SR: POST /sessions/chat
    SR->>G: ainvoke(state)
    Note over G: reviewer 连续 3 次 Q-score 未达标
    Note over G: hitl_node（interrupt_before 暂停）
    G-->>SR: result {hitl_required: true}
    SR-->>C: "需要人工介入..." hitl_required=true
    Note over G: 图暂停，等待 resume

    C->>SR: POST /sessions/{thread_id}/resume {hitl_response}
    SR->>G: ainvoke({hitl_response, hitl_required: false})
    Note over G: hitl_node（检测到 hitl_response，继续执行）
    Note over G: memory_agent → END
    G-->>SR: result
    SR-->>C: ChatResponse
```

### 并行任务执行流程

```mermaid
sequenceDiagram
    participant C as 客户端
    participant G as LangGraph 图
    participant AC as a2a_coordinator
    participant A1 as alarm_admin
    participant A2 as rule_admin

    C->>G: "同时查告警和修改规则"
    Note over G: rule_router（未命中）
    Note over G: supervisor（intent=parallel_planner，置信度≥0.7）
    Note over G: parallel_planner（LLM 拆解任务 + Kahn DAG 校验）
    G->>AC: parallel_planned=True，a2a_requests=[alarm_task, rule_task]
    par 并发执行（asyncio.gather）
        AC->>A1: 查询告警（AdaptiveSemaphore 流控）
        AC->>A2: 修改规则（AdaptiveSemaphore 流控）
    end
    Note over AC: 对冲请求（hedge，5s 超时自动触发）
    A1-->>AC: alarm_result
    A2-->>AC: rule_result
    AC->>AC: _synthesize_parallel_results()（LLM 合成）
    Note over G: reviewer → memory_agent → END
    G-->>C: 合成后的最终回答
```

### Memory Race 竞速执行流程

```mermaid
sequenceDiagram
    participant C as 客户端
    participant G as LangGraph 图
    participant MSS as memory_strategy_selector
    participant B1 as alarm_admin (recent_local)
    participant B2 as alarm_admin (longterm_global)
    participant B3 as alarm_admin (cross_agent)
    participant MRA as memory_race_aggregator
    participant R as reviewer

    C->>G: "分析告警根因"（低置信度 / 分析类关键词）
    Note over G: supervisor（agent_confidence=0.65 < 0.8）
    G->>MSS: 路由到 memory_strategy_selector
    Note over MSS: _should_trigger_race() ✓
    par 并行预取三路记忆（asyncio.gather）
        MSS->>MSS: Branch1：recent_local 7天 pgvector search
        MSS->>MSS: Branch2：longterm_global 全量 pgvector search
        MSS->>MSS: Branch3：cross_agent 其他Agent经验 pgvector search
    end
    MSS-->>G: memory_race_branches=[b1,b2,b3], memory_race_enabled=True
    Note over G: make_memory_selector_router → list[Send]×3 扇出
    par 三分支并发执行（LangGraph Send API）
        G->>B1: injected_memory_context=recent_local, branch_id="recent_local"
        G->>B2: injected_memory_context=longterm_global, branch_id="longterm_global"
        G->>B3: injected_memory_context=cross_agent, branch_id="cross_agent"
    end
    B1-->>MRA: {branch_id, final_response, status:"ok", q_score:0.0}
    B2-->>MRA: {branch_id, final_response, status:"ok", q_score:0.0}
    B3-->>MRA: {branch_id, final_response, status:"failed", q_score:0.0}
    Note over MRA: len(results)=3 == expected_n=3，开始评审
    MRA->>MRA: _batch_review()：单次 LLM Group Relative Scoring
    Note over MRA: Branch2 q_score=0.92 最高 → 选为 winner
    MRA-->>G: final_response=winner, 重置 race 状态
    G->>R: reviewer（Q-score ≥ 0.90）
    Note over G: memory_agent → END
    G-->>C: 最高质量回答
```

---