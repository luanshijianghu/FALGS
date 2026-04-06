"""
对话会话路由 — /sessions
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models.session import Session
from src.db.session import get_db, AsyncSessionLocal
from src.dependencies import CurrentUser
from src.graph.builder import get_graph
from src.graph.harness import cancel_manager
from src.graph.state import initial_state
from src.observability.langfuse_client import tracer
from src.observability.trace_middleware import generate_trace_id

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/sessions", tags=["对话会话"])


# ── 请求/响应模型 ──────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    thread_id: str | None = None  # None = 创建新会话


class ChatResponse(BaseModel):
    thread_id: str
    response: str
    trace_id: str
    cost_usd: float
    hitl_required: bool


class ResumeRequest(BaseModel):
    hitl_response: str = Field(
        min_length=1,
        max_length=4000,
        description="人工介入回复内容",
    )


class CloseRequest(BaseModel):
    thread_id: str = Field(description="要关闭的会话 thread_id")


class SessionStatusResponse(BaseModel):
    thread_id: str
    status: str
    total_cost_usd: float
    total_tokens_used: int
    last_message_at: str | None
    created_at: str | None


# ── 公共鉴权辅助 ───────────────────────────────────────────────

async def _get_session_or_403(
    thread_id: str,
    current_user,
    db: AsyncSession,
) -> Session:
    """查询 Session 并校验归属权（水平鉴权 SEC-IDOR:FIX）"""
    result = await db.execute(
        select(Session).where(Session.thread_id == thread_id)
    )
    session_obj = result.scalar_one_or_none()
    if not session_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    if (
        str(session_obj.user_id) != str(current_user.id)
        and current_user.role != "admin"
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问此会话")
    return session_obj


# ── 端点 ───────────────────────────────────────────────────────

@router.post("/{thread_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_session_execution(
    thread_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    """
    主动取消当前正在执行的 Agent 图（Stop 按钮）。

    双层取消：
    1. asyncio.Task.cancel() — 同进程立即传播 CancelledError
    2. Redis flag — 跨进程兜底，各 Agent 节点执行前检查

    取消后用户可直接发新消息继续对话，上下文保持不变。
    """
    await _get_session_or_403(thread_id, current_user, db)
    await cancel_manager.request_cancel(thread_id)


@router.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ChatResponse:
    """
    对话入口：
    - thread_id 为 None 时创建新会话
    - user_id 从 JWT 获取，禁止客户端传递（SEC-IDOR:FIX）
    - 发送 /stop 命令可取消当前执行中的任务
    """
    graph = get_graph()
    if not graph:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="图服务尚未就绪",
        )

    # ── /stop 命令：取消当前执行 ────────────────────────────────────
    if body.message.strip().lower() == "/stop":
        tid = body.thread_id or ""
        if tid:
            await cancel_manager.request_cancel(tid)
        return ChatResponse(
            thread_id=tid or str(uuid.uuid4()),
            response="已发送停止信号，当前执行将在最近的检查点终止。请重新发送消息继续对话。",
            trace_id=generate_trace_id(),
            cost_usd=0.0,
            hitl_required=False,
        )

    # 会话管理
    thread_id = body.thread_id or str(uuid.uuid4())
    trace_id = generate_trace_id()
    tracer.trace(
        name="chat",
        trace_id=trace_id,
        user_id=str(current_user.id),
        session_id=thread_id,
        input=body.message,
    )

    # 确保 session 记录存在
    existing = await db.execute(
        select(Session).where(Session.thread_id == thread_id)
    )
    session_obj = existing.scalar_one_or_none()
    if not session_obj:
        session_obj = Session(
            thread_id=thread_id,
            user_id=current_user.id,
        )
        db.add(session_obj)
        await db.flush()
    else:
        # 校验 session 归属（水平鉴权）
        if (
            str(session_obj.user_id) != str(current_user.id)
            and current_user.role != "admin"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权访问此会话",
            )

        # 已关闭的会话不允许继续对话
        if session_obj.status == "closed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="会话已关闭，请创建新会话",
            )

    # 构建初始状态
    state = initial_state(
        thread_id=thread_id,
        user_id=str(current_user.id),
        user_role=current_user.role,
        user_input=body.message,
        trace_id=trace_id,
    )
    state["messages"] = [HumanMessage(content=body.message)]

    # 运行图
    config = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": settings.langgraph_recursion_limit,
    }

    # 清除上次可能残留的取消标志，确保新请求正常执行
    await cancel_manager.clear_cancel(thread_id)

    # 包装为 asyncio.Task，支持外部 Task.cancel()（Hard Cancel）
    graph_task = asyncio.create_task(graph.ainvoke(state, config=config))
    await cancel_manager.register_task(thread_id, graph_task)
    try:
        result = await graph_task
    except asyncio.CancelledError:
        # 用户主动取消：不写 DB 统计，直接返回取消消息
        logger.info("session.chat_cancelled", thread_id=thread_id)
        tracer.flush()
        return ChatResponse(
            thread_id=thread_id,
            response="执行已被用户取消，请重新发送消息继续对话。",
            trace_id=trace_id,
            cost_usd=0.0,
            hitl_required=False,
        )
    except Exception as e:
        logger.error("session.chat_error", thread_id=thread_id, error=str(e))
        tracer.flush()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"处理失败: {e}",
        )
    finally:
        await cancel_manager.unregister_task(thread_id)

    # 回填 Trace output 与成本（必须在 flush 前）
    tracer.update_trace(
        trace_id=trace_id,
        output=result.get("final_response", ""),
        input_tokens=result.get("total_input_tokens", 0),
        output_tokens=result.get("total_output_tokens", 0),
        cost_usd=result.get("cost_usd", 0.0),
    )

    # 更新 session 统计
    await db.execute(
        update(Session)
        .where(Session.thread_id == thread_id)
        .values(
            last_message_at=datetime.now(timezone.utc),
            total_cost_usd=Session.total_cost_usd + result.get("cost_usd", 0.0),
            total_tokens_used=Session.total_tokens_used
            + result.get("total_input_tokens", 0)
            + result.get("total_output_tokens", 0),
        )
    )
    await db.commit()
    tracer.flush()

    return ChatResponse(
        thread_id=thread_id,
        response=result.get("final_response", ""),
        trace_id=trace_id,
        cost_usd=result.get("cost_usd", 0.0),
        hitl_required=result.get("hitl_required", False),
    )


@router.post("/{thread_id}/resume", response_model=ChatResponse)
async def resume_session(
    thread_id: str,
    body: ResumeRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> ChatResponse:
    """
    HITL 恢复：注入人工回复，恢复被 interrupt_before=["hitl"] 暂停的图。

    调用方式：
    1. /sessions/chat 返回 hitl_required=True 时，系统暂停在 hitl 节点前
    2. 人工审核后，调用此接口注入回复
    3. 图从 hitl 节点继续执行并产生最终响应
    """
    graph = get_graph()
    if not graph:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="图服务尚未就绪",
        )

    # 鉴权（SEC-IDOR:FIX）
    await _get_session_or_403(thread_id, current_user, db)

    trace_id = generate_trace_id()
    tracer.trace(
        name="chat_resume",
        trace_id=trace_id,
        user_id=str(current_user.id),
        session_id=thread_id,
        input=body.hitl_response,
    )
    config = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": settings.langgraph_recursion_limit,
    }

    try:
        # interrupt_before=["hitl"] 暂停在 hitl 节点之前
        # 只注入 hitl_response，不加 as_node —— hitl_node 会在 ainvoke(None) 时正常运行
        await graph.aupdate_state(
            config,
            {"hitl_response": body.hitl_response},
        )
        result = await graph.ainvoke(None, config=config)
    except Exception as e:
        logger.error("session.resume_error", thread_id=thread_id, error=str(e))
        tracer.flush()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"恢复失败: {e}",
        )

    tracer.update_trace(
        trace_id=trace_id,
        output=result.get("final_response", ""),
        input_tokens=result.get("total_input_tokens", 0),
        output_tokens=result.get("total_output_tokens", 0),
        cost_usd=result.get("cost_usd", 0.0),
    )

    # 更新统计
    await db.execute(
        update(Session)
        .where(Session.thread_id == thread_id)
        .values(
            last_message_at=datetime.now(timezone.utc),
            total_cost_usd=Session.total_cost_usd + result.get("cost_usd", 0.0),
            total_tokens_used=Session.total_tokens_used
            + result.get("total_input_tokens", 0)
            + result.get("total_output_tokens", 0),
        )
    )
    await db.commit()
    tracer.flush()

    return ChatResponse(
        thread_id=thread_id,
        response=result.get("final_response", ""),
        trace_id=trace_id,
        cost_usd=result.get("cost_usd", 0.0),
        hitl_required=result.get("hitl_required", False),
    )


@router.post("/close", status_code=status.HTTP_204_NO_CONTENT)
async def close_session(
    body: CloseRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    """
    关闭会话：
    - 将 session.status 置为 'closed'
    - 触发长期记忆写入（通过 memory_agent 异步处理）
    - 关闭后该 thread_id 不再接受新消息
    """
    session_obj = await _get_session_or_403(body.thread_id, current_user, db)

    if session_obj.status == "closed":
        return  # 幂等处理：已关闭则静默成功

    await db.execute(
        update(Session)
        .where(Session.thread_id == body.thread_id)
        .values(status="closed", last_message_at=datetime.now(timezone.utc))
    )
    await db.commit()

    logger.info(
        "session.closed",
        thread_id=body.thread_id,
        user_id=str(current_user.id),
        total_cost=session_obj.total_cost_usd,
    )

    # TODO (P3): 发布 session_close 事件至消息队列，触发异步记忆聚合与去重


@router.post("/chat/stream")
async def chat_stream(
    request: Request,
    body: ChatRequest,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """
    SSE 流式对话：边执行边推送，前端实时展示各 Agent 的中间结果。

    事件格式（text/event-stream）：
    - {"type": "partial_result", "agent": "<node_name>", "content": "<str>"}
      — 每个 Agent 节点完成时推送其 final_response
    - {"type": "final_result", "response": "<str>", "cost_usd": <float>,
         "trace_id": "<str>", "hitl_required": <bool>}
      — 图执行完毕，推送最终汇总结果
    - {"type": "done"}
      — 流结束标志

    DB 统计更新通过 BackgroundTask 异步完成，不阻塞响应流。
    """
    graph = get_graph()
    if not graph:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="图服务尚未就绪",
        )

    # ── /stop 命令：取消当前执行 ───────────────────────────────────
    if body.message.strip().lower() == "/stop":
        tid = body.thread_id or ""
        if tid:
            await cancel_manager.request_cancel(tid)
        async def _stop_gen():
            yield f"data: {json.dumps({'type': 'cancelled', 'message': '已发送停止信号'}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"
        return StreamingResponse(
            _stop_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    thread_id = body.thread_id or str(uuid.uuid4())
    trace_id = generate_trace_id()
    tracer.trace(
        name="chat_stream",
        trace_id=trace_id,
        user_id=str(current_user.id),
        session_id=thread_id,
        input=body.message,
    )

    # 会话鉴权/创建（与 /chat 端点逻辑相同）
    existing = await db.execute(
        select(Session).where(Session.thread_id == thread_id)
    )
    session_obj = existing.scalar_one_or_none()
    if not session_obj:
        session_obj = Session(thread_id=thread_id, user_id=current_user.id)
        db.add(session_obj)
        await db.flush()
        await db.commit()
    else:
        if (
            str(session_obj.user_id) != str(current_user.id)
            and current_user.role != "admin"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权访问此会话",
            )
        if session_obj.status == "closed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="会话已关闭，请创建新会话",
            )

    state = initial_state(
        thread_id=thread_id,
        user_id=str(current_user.id),
        user_role=current_user.role,
        user_input=body.message,
        trace_id=trace_id,
    )
    state["messages"] = [HumanMessage(content=body.message)]

    graph_config = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": settings.langgraph_recursion_limit,
    }

    # 清除上次可能残留的取消标志
    await cancel_manager.clear_cancel(thread_id)

    # 获取当前活跃的业务 Agent 节点名集合（节点名 = agent_name，无后缀）
    from src.graph.builder import get_active_configs
    active_agent_names: frozenset[str] = frozenset(get_active_configs().keys())

    # 合成节点集合（只保留 parallel_aggregator）
    # a2a_coordinator 不加入：其内部 LLM 调用包含 MCP 协商 JSON，不应推送给前端
    _SYNTHESIS_NODES: frozenset[str] = frozenset({"parallel_aggregator"})

    async def _event_generator() -> AsyncIterator[str]:
        """将 LangGraph astream_events 转换为 SSE 格式文本流。

        事件类型：
          token            — LLM 逐 token（业务 Agent + 合成节点）
          partial_result   — 单个 Agent 节点完成（reviewer 通过前即推，含 retry 字段）
          reviewer_rejected— reviewer 打回（含 reason / hints / retry_count）
          synthesis_start  — 合成节点开始（含参与的 agents 列表）
          synthesis_result — 合成节点完成（含合成内容）
          final_result     — 整个图执行完毕
          cancelled        — 用户取消 / 客户端断连
          error            — 执行异常
          done             — 流结束标志
        """
        final_response = ""
        cost_usd = 0.0
        total_tokens = 0
        hitl_required = False

        def _sse(payload: dict) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def _extract_token(chunk) -> str:
            """从 LLM chunk 提取 token 文本，兼容 Anthropic（list）和 OpenAI（str）格式。"""
            content = getattr(chunk, "content", "")
            if isinstance(content, list):
                return "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            return str(content) if content else ""

        try:
            async for event in graph.astream_events(
                state, config=graph_config, version="v2"
            ):
                # ── 断连检测（前端 Stop 按钮关闭连接）──────────────────
                if await request.is_disconnected():
                    logger.info("session.stream_client_disconnected", thread_id=thread_id)
                    await cancel_manager.request_cancel(thread_id)
                    yield _sse({"type": "cancelled", "message": "客户端断开连接，执行已取消"})
                    return

                # ── Redis 取消标志检测（/stop 命令或外部 cancel API）────
                if await cancel_manager.is_cancel_requested(thread_id):
                    logger.info("session.stream_cancel_requested", thread_id=thread_id)
                    yield _sse({"type": "cancelled", "message": "执行已被用户取消，请重新发送消息继续对话。"})
                    return

                event_type = event.get("event", "")
                node_name  = event.get("name", "")
                data       = event.get("data", {})
                output     = data.get("output") or {}

                # ── 1. LLM token 流式 ─────────────────────────────────
                # 路由规则（优先级从高到低）：
                #   1. current_agent:xxx tag → 由 agent_loader 打标，路由到对应 Agent 对话框
                #      （单 Agent 路径 + a2a_coordinator 内联子 Agent 均适用）
                #   2. 其他（supervisor/reviewer/mcp协商等）→ 过滤掉
                # 注：parallel_aggregator 合成 token 在图完成后模拟流式发送（见 ── 4.）
                if event_type == "on_chat_model_stream":
                    tags = event.get("tags", [])
                    # 从 current_agent:xxx tag 取 Agent 名（agent_loader 打的标）
                    agent_from_tag = next(
                        (t[len("current_agent:"):] for t in tags if t.startswith("current_agent:")),
                        None,
                    )
                    if agent_from_tag:
                        token_text = _extract_token(data.get("chunk"))
                        if token_text:
                            yield _sse({
                                "type": "token",
                                "agent": agent_from_tag,
                                "content": token_text,
                            })

                # ── 2. 业务 Agent 节点完成 → partial_result ─────────────
                # 单 Agent 路径和 parallel 子分支均在此处理：
                # - 单 Agent：直接更新 final_response
                # - parallel 子分支（parallel_task_id 非空）：只推 partial_result，
                #   不覆盖 final_response（聚合结果由 parallel_aggregator 写入，
                #   在 on_chain_end(LangGraph) 时读取）
                elif (
                    event_type == "on_chain_end"
                    and node_name in active_agent_names
                    and isinstance(output, dict)
                    and output.get("final_response")
                ):
                    partial = output["final_response"]
                    is_parallel_branch = bool(output.get("parallel_task_id"))
                    if not is_parallel_branch:
                        final_response = partial
                        if "cost_usd" in output:
                            cost_usd = float(output["cost_usd"])
                        if output.get("hitl_required"):
                            hitl_required = True
                    yield _sse({
                        "type": "partial_result",
                        "agent": node_name,
                        "content": partial,
                        "retry": output.get("retry_count", 0),
                    })
                    logger.debug("session.stream_partial", agent=node_name,
                                 parallel=is_parallel_branch, thread_id=thread_id)

                # ── 3. Reviewer 打回 → reviewer_rejected ─────────────────
                elif (
                    event_type == "on_chain_end"
                    and node_name == "reviewer"
                    and isinstance(output, dict)
                ):
                    q = output.get("q_score", 1.0)
                    retry = output.get("retry_count", 0)
                    # 只在打回（未通过且未超最大重试）时推事件，通过或超限转 HITL 不推
                    if q < 0.90 and not output.get("hitl_required"):
                        yield _sse({
                            "type": "reviewer_rejected",
                            "agent": output.get("current_agent", ""),
                            "q_score": round(q, 2),
                            "reason": output.get("reviewer_feedback", ""),
                            "hints": output.get("reviewer_hints", []),
                            "retry_count": retry,
                        })
                        logger.debug(
                            "session.stream_reviewer_rejected",
                            agent=output.get("current_agent"),
                            q_score=q,
                            thread_id=thread_id,
                        )

                # ── 4. 图执行完毕 → 多 Agent 路径收尾 ──────────────────────
                # parallel 路径最终事件顺序：
                #   1. on_chain_end(agent_node × N) → partial_result（上方已实时推送）
                #   2. on_chain_end(LangGraph)       → synthesis_start + token × N + synthesis_result
                #
                # 说明：LangGraph Send API fan-in 节点（parallel_aggregator_node）的
                # on_chat_model_stream 回调无法可靠传播至 astream_events，
                # 因此合成文本在图完成后由本处分块推送，模拟流式效果。
                # 单 Agent 路径：partial_result 已在 on_chain_end(agent_node) 推送，无需额外处理。
                elif event_type == "on_chain_end" and node_name == "LangGraph":
                    if isinstance(output, dict):
                        final_response = output.get("final_response", final_response)
                        cost_usd = float(output.get("cost_usd", cost_usd))
                        hitl_required = bool(output.get("hitl_required", hitl_required))
                        total_tokens = (
                            output.get("total_input_tokens", 0)
                            + output.get("total_output_tokens", 0)
                        )

                        snapshots = output.get("agent_responses_snapshot") or []
                        if snapshots:
                            agents_in_snapshot = [
                                s["agent"] for s in snapshots
                                if s.get("agent") and s.get("content")
                            ]
                            # 1. 打开合成对话框
                            yield _sse({
                                "type": "synthesis_start",
                                "agents": agents_in_snapshot,
                            })

                            # 2. 将合成文本分块推送为 token 事件（20ms 间隔）
                            # LangGraph Send API fan-in 节点的 on_chat_model_stream
                            # 回调无法可靠传播，此处作为唯一可靠的合成流式方案。
                            # 20ms × (len/6) ≈ 300 字符/秒，浏览器可逐块渲染。
                            _chunk_size = 6
                            for _i in range(0, len(final_response), _chunk_size):
                                _chunk = final_response[_i: _i + _chunk_size]
                                if _chunk:
                                    yield _sse({
                                        "type": "token",
                                        "agent": "__synthesis__",
                                        "content": _chunk,
                                    })
                                    await asyncio.sleep(0.02)

                            # 3. 合成完成信号
                            yield _sse({"type": "synthesis_result"})

        except Exception as e:
            logger.error("session.stream_error", thread_id=thread_id, error=str(e))
            yield _sse({"type": "error", "message": str(e)})

        yield _sse({
            "type": "final_result",
            "thread_id": thread_id,
            "response": final_response,
            "trace_id": trace_id,
            "cost_usd": cost_usd,
            "hitl_required": hitl_required,
        })
        yield _sse({"type": "done"})

        # DB 统计更新 + Langfuse 回填 output + flush（后台任务，不阻塞响应流）
        background_tasks.add_task(
            _update_session_stats, thread_id, cost_usd, total_tokens
        )
        background_tasks.add_task(
            tracer.update_trace,
            trace_id, final_response, 0, total_tokens, cost_usd,
        )
        background_tasks.add_task(tracer.flush)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",   # 禁止 Nginx 缓冲，确保实时推送
        },
    )


async def _update_session_stats(
    thread_id: str,
    cost_usd: float,
    input_tokens: int,
) -> None:
    """后台任务：流结束后更新 DB session 统计字段。"""
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(Session)
                .where(Session.thread_id == thread_id)
                .values(
                    last_message_at=datetime.now(timezone.utc),
                    total_cost_usd=Session.total_cost_usd + cost_usd,
                    total_tokens_used=Session.total_tokens_used + input_tokens,
                )
            )
            await db.commit()
    except Exception as e:
        logger.error("session.stream_stats_update_failed", thread_id=thread_id, error=str(e))


@router.get("/{thread_id}/status", response_model=SessionStatusResponse)
async def session_status(
    thread_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> SessionStatusResponse:
    """
    查询会话状态：
    - 返回 status（active/closed）
    - 返回成本、Token 用量、最后消息时间等统计信息
    """
    session_obj = await _get_session_or_403(thread_id, current_user, db)

    return SessionStatusResponse(
        thread_id=thread_id,
        status=session_obj.status,
        total_cost_usd=session_obj.total_cost_usd,
        total_tokens_used=session_obj.total_tokens_used,
        last_message_at=(
            session_obj.last_message_at.isoformat()
            if session_obj.last_message_at
            else None
        ),
        created_at=(
            session_obj.created_at.isoformat()
            if hasattr(session_obj, "created_at") and session_obj.created_at
            else None
        ),
    )


@router.get("/{thread_id}/compensations")
async def get_compensations(
    thread_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    查询本次会话内已成功执行的技能操作清单（失败感知 + 补偿参考）。

    用途：
    - 当 HITL 通知中出现补偿清单提示时，调用此接口查看详细操作列表
    - 人工确认哪些操作需要手动回滚

    返回示例：
    {
      "thread_id": "...",
      "count": 2,
      "compensations": [
        {"skill_name": "create_rule", "skill_input": {...}, "executed_at": "..."},
        ...
      ]
    }
    """
    # SEC-IDOR:FIX — 校验会话归属权，防止跨用户查询
    await _get_session_or_403(thread_id, current_user, db)

    from src.memory.skill_execution_log_store import SkillExecutionLogStore
    items = await SkillExecutionLogStore().list_by_thread(thread_id, successful_only=True)

    return {
        "thread_id": thread_id,
        "count": len(items),
        "compensations": items,
    }
