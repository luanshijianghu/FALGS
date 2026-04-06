"""
任务复杂度估算器 — 零 LLM 成本的规则评分

返回 0.0（极简单） ~ 1.0（极复杂）的浮点分值，
供 LLMFactory.get_by_complexity() 映射到对应模型档位。
"""
from __future__ import annotations

# ── 关键词集合 ────────────────────────────────────────────────────────────────

# 简单查询词：查、列、显示等 → 降低复杂度
_SIMPLE_KW = frozenset({
    "查询", "查看", "获取", "列出", "显示", "当前", "现在",
    "查", "列", "看", "有哪些", "多少", "几个", "是什么",
    "list", "get", "show", "query", "fetch", "find",
})

# 复杂推理词：分析、优化、为什么等 → 提高复杂度
_COMPLEX_KW = frozenset({
    "分析", "优化", "预测", "趋势", "比较", "对比", "建议",
    "为什么", "原因", "如何解决", "怎么", "影响", "关联",
    "规律", "根因", "根本原因", "溯源", "诊断", "改善",
    "analyze", "optimize", "predict", "compare", "diagnose",
    "why", "how to", "root cause", "impact", "correlation",
})

# 跨域/综合词：同时、既要等 → 进一步提高复杂度
_CROSS_KW = frozenset({
    "同时", "既要", "以及", "综合", "关联", "结合", "全面",
    "并且", "不仅", "而且", "还有", "另外也",
    "both", "also", "combine", "comprehensive", "together",
})


def estimate_complexity(text: str) -> float:
    """
    规则评分：0.0（极简单） ~ 1.0（极复杂）。

    评分逻辑：
      - 文本长度：越长越可能复杂
      - 复杂推理词：显著提高分值（先算，影响简单词是否生效）
      - 简单查询词：仅在无复杂词命中时才降分
        （"根因是什么" 不因 "是什么" 而降档）
      - 跨域/综合词：进一步提高分值
    """
    if not text:
        return 0.0

    score = 0.0
    lower = text.lower()
    length = len(text)

    # ── 复杂推理词（最先算，影响后续所有规则）────────────────────────────
    complex_hits = sum(1 for kw in _COMPLEX_KW if kw in lower)
    if complex_hits >= 2:
        score += 0.45
    elif complex_hits == 1:
        score += 0.35

    # ── 长度贡献（有复杂词时不做短文本惩罚）─────────────────────────────
    # "诊断根因"（6字）含复杂词，不因短而降档；"查"（1字）无复杂词才惩罚
    if length < 20 and complex_hits == 0:
        score -= 0.15     # 极短且无复杂词 → 极可能是简单命令
    elif length > 300:
        score += 0.25
    elif length > 150:
        score += 0.15
    elif length > 60:
        score += 0.05

    # ── 简单查询词（有复杂词命中时不降分）────────────────────────────────
    # 避免 "根因是什么"、"为什么会触发" 等复杂句因含简单词被错误降档
    if complex_hits == 0 and any(kw in lower for kw in _SIMPLE_KW):
        score -= 0.20

    # ── 跨域/综合词 ───────────────────────────────────────────────────────
    if any(kw in lower for kw in _CROSS_KW):
        score += 0.20

    # 问号通常意味着需要推理（不含纯确认句）
    if "?" in text or "？" in text:
        score += 0.05

    return max(0.0, min(1.0, score))


# ── 工具复杂度权重（用于 ReAct 逐步模型选择）────────────────────────────────

# 各工具对下一步推理难度的基础权重（0 = 极简单，1 = 极复杂）
_TOOL_COMPLEXITY: dict[str, float] = {
    "request_collaboration": 0.75,  # A2A 协作结果含多源信息，综合难度高
    "search_memory":         0.55,  # 记忆检索结果需理解整合
    "call_skill":            0.35,  # 技能执行，结果相对结构化
    "execute_command":       0.40,  # 命令输出可能较长
}
_TOOL_COMPLEXITY_DEFAULT = 0.45     # 未知工具的默认权重


def estimate_step_complexity(
    tool_names: list[str],
    observations: list[str],
    base_score: float = 0.5,
) -> float:
    """
    基于工具调用结果估算下一步的推理复杂度（0.0 ~ 1.0）。

    用于 ReAct 循环的逐步模型档位选择：每轮工具调用后重新评估下一步
    所需推理能力，使模型可在不同步骤间自由切换档位（非单调递增）。

    信号来源：
      1. 工具名称权重（协作 > 记忆 > 执行类）
      2. 观测内容长度（信息量大 → 综合难度高）
      3. 观测是否含错误（错误恢复需要推理）
    """
    if not tool_names:
        return base_score

    # 取所有工具最高复杂度权重，与 base_score 加权混合
    tool_score = max(
        _TOOL_COMPLEXITY.get(name, _TOOL_COMPLEXITY_DEFAULT)
        for name in tool_names
    )
    score = max(base_score * 0.4 + tool_score * 0.6, tool_score)

    # 观测内容分析：错误 / 长度两类信号
    _obs_elevated = False  # 标记是否因错误或长内容主动提升了分值
    for obs in observations:
        # 错误/异常 → 需要推理如何恢复
        if "[错误]" in obs or "[工具执行异常]" in obs or "error" in obs.lower():
            score = max(score, 0.65)
            _obs_elevated = True
        # 长结果 → 需要整合大量信息
        if len(obs) > 1500:
            score = max(score, 0.70)
            _obs_elevated = True
        elif len(obs) > 500:
            score = max(score, 0.55)
            _obs_elevated = True

    # 极短观测 → 结果简单，下一步需求也可能较低
    # 只在：① 工具本身权重不高 且 ② 未因错误/长内容主动提升 时才降档
    total_len = sum(len(o) for o in observations)
    if total_len < 100 and tool_score <= _TOOL_COMPLEXITY_DEFAULT and not _obs_elevated:
        score = min(score, 0.40)

    return max(0.0, min(1.0, score))
