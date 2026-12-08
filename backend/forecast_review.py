"""Versioned forecast review rules and compact, immutable candidate audit data."""
from __future__ import annotations

import hashlib
from copy import deepcopy


PRESENTATION_POLICY = "snapshot-code-hash-v1"


def prompt_candidates(evidence: dict) -> list[dict]:
    """Present the same pool reproducibly without encoding momentum in its order."""
    day = str(evidence.get("tradeDate") or "").replace("-", "")
    # Separate this salt from exploratory sampling; otherwise sampled low-hash
    # codes would systematically appear first and introduce a new position bias.
    return sorted(evidence.get("candidates", []), key=lambda row: (
        hashlib.sha256(f"forecast-presentation:{day}:{row['code']}".encode()).digest(), row["code"]))


FORWARD_SELECTION_INSTRUCTION = (
    "\n## 一、前瞻选择准则（核心决策门槛）\n"
    "- 核心问题：研究预测窗口内仍可能兑现的增量及失败风险；当日涨幅、近5/10日收益和历史排名只描述已有状态，不能直接作为未来排序。"
    "候选输入按日期与代码稳定打散，位置、召回通道和被检索次数都不是推荐评分。\n"
    "- 全池审视：对全部候选先区分已发生事实、未来窗口待验证的变化、已有价格反应和反面证据，再决定0至3个方向；"
    "比较趋势延续、早期修复与事件推进，不给任何阶段固定名额；尚未上涨不能证明存在预期差；探索席位只是比较机会，不是必须推荐的冷门配额。\n"
    "- 增量检验：入选理由须回答“去掉当日涨幅排名后，还有什么具体依据支持未来半个月发生变化？”"
    "依据可以是已公开但尚待推进的经营/政策事件，或有量价、广度、相对强度证据的技术结构变化；"
    "不能只复述上涨、成交活跃、均线多头、长期行业空间或强者恒强。\n"
    "- 阶段平衡：趋势延续可以入选，但需说明原驱动还有哪个未完成环节、何种新增验证能支持延续及兑现后转弱的风险；"
    "低位修复也需证据，不能仅因滞涨、跌幅大、低RSI或近期输给大盘而推荐。\n"
    "- 窗口适配与计价判断：有来源支持的日程才写确定日期；无确定日程时给出窗口内可跟踪的条件并承认时点不确定，"
    "不能把长期逻辑硬塞进15天或假定政策、订单必定在两周落地。"
    "预期是否已反映在价格中只能作为研究推断：结合事件首发时间、change20d、均线偏离与动量变化讨论兑现风险；"
    "资料不足就写无法判断，不能断言市场尚未发现、低估或未计价。\n"
    "- 必填thesis结构：每项入选thesis简要写清‘剩余增量；窗口内验证机会；已兑现或失败风险；相对另一个候选的取舍’。"
    "取舍须引用本次候选中另一个真实名称或代码及其已给事实，解释为何本方向的未来依据更合适；"
    "只有一个候选时明确缺少横向比较，不虚构对手；不要求输出完整内部推理过程。\n"
    "- 严格观望线：如果候选只剩已有涨势和泛化叙事，或无法说明窗口内的验证机会，输出concepts=[]并解释等待什么，"
    "不能只把conviction降为low后仍为凑数入选。\n"
)


REVIEW_INSTRUCTION = (
    "\n## 四、数据口径、共同风险与历史复盘细则\n"
    "- 技术历史准入：候选已按交易日历核对最近21个交易日且截至行情快照日期；historyQuality仅证明价格覆盖，不证明未来胜率或现实催化。"
    "盘中末日仍未收盘，不能称全部日线已收盘；缺历史方向不会进入本次AI比较。"
    "candidateSelection说明实际发现范围（快照数、历史已读取/对齐数与入池数不同），不能将有限读取说成全市场扫描，"
    "未覆盖方向不能被宣称已研究或不存在机会；行情召回通道只解释发现范围，不是买入评分或未来胜率。\n"
    "- 动量与阶段口径：区分‘初期修复、趋势延续、加速后拥挤、转弱、证据不足’，阶段必须有当期资料支持。"
    "discoveryFeatures与技术指标中，momentumChange3d/5d为最近窗口收益减上一相邻窗口收益（单位百分点），"
    "动量改善仍可能是负收益下跌减速，不等于趋势已反转；distanceToMa20为现价偏离20日均线百分比，"
    "upDays5d为近5个收盘变动中上涨次数，drawdown5d为近5日收盘路径最大回撤；historyContinuity未验证时不宣称已核对全部交易日。"
    "近5日负收益或低于MA20不单独排除反转候选，可结合公开新催化及change3d、previousChange5d、momentumChange5d、ma5Slope5d、广度和成交额检验改善；"
    "对已大涨方向审查change20d、均线偏离、动量减速和回撤，评估新增催化是否足以抵消已兑现预期，不因高涨幅/高RSI机械追涨或机械淘汰；"
    "所有指标均无经回测验证的固定买卖阈值。\n"
    "- 催化与产业链边界：eventClues只是筛选前的名称与新闻匹配，不能当作新利好、首次公开或确定受益，须重新核对主体、时间与传导链。"
    "催化判断须写清具体主体、受益环节、订单/收入转化路径和反证；首次公开时间未核实时不得断言新催化。"
    "可沿产业链寻找有本概念来源支持的间接受益环节（不将AI等叙事仅限于硬件），但不能把相邻概念订单当本概念订单；"
    "公司经营增长、行业合作、股价上涨是不同证据，无订单/收入证据时只表述需求预期，不编造本地企业与海外事件主体的客户关系。"
    "休市期间价格未刷新不等于催化延续，须重新核验新闻与复市兑现风险。\n"
    "- 相对强度与共同风险：relativeStrength按实际startDate/endDate给出5/10个观测交易日相对上证及科创50的收益差（单位百分点）；"
    "仅status=available可用且须标明实际日期，跑赢单基准不能称同时跑赢两个，旧截至日不能称今日转强；无同区间基准数据不得称相对大盘走强。"
    "动量改善与相对强度是技术验证而非硬门槛。"
    "结合riskContext.pairs与产业链核查共同暴露：correlation20d样本不足或无波动时未知不能当0；"
    "strongStockSampleOverlap仅为强势股样本重合，不能推断全成份股重合或组合权重；"
    "sharedNewsSources为共同URL，不同URL仍可能转载同一事件，低相关也不证明产业链风险独立。"
    "若拟选方向依赖同一产业链、同一客户资本开支或高度共振，证据无差异时减少重复名额；确需同时保留则在summary说明共同驱动及保留理由。\n"
    "- 历史反馈与漏选对照：historicalFeedback.missedLeaderCases是已到期、已核对的同口径漏选对照，仅用于复盘，不是本次候选或推荐标签。"
    "candidateAvailability=outside_pool提示召回缺口，in_pool提示核查排序，unknown不能推断模型当时看过或拒绝过；"
    "prePredictionTechnicalData为空时禁止用后验涨幅倒造当时信号。"
    "覆盖不足时只称已覆盖范围最强；relatedObservationCount表示重叠观察，不能作多次独立成功；"
    "旧赢家后来新闻不得倒灌原预测，历史缺口不记为0，阶段反馈不得当最终成败。"
    "学习可复用条件及反例而非记住概念名称；不把东财与同花顺同名指数串成一条收益序列，不声称本次提示词已提高准确率。\n"
)


def candidate_audit(evidence: dict, selected: set[str]) -> dict:
    """Save what the model could see, including unselected names; never backfill old runs."""
    candidates = []
    for item in evidence["candidates"]:
        candidates.append({
            **{key: deepcopy(item.get(key)) for key in (
                "code", "name", "tradeDate", "pctChg", "change5d", "change10d", "amount", "breadth",
                "mainNetInflow", "technicalData", "historyQuality", "candidateSignals", "discoveryFeatures", "eventClues", "relativeStrength", "warnings")},
            "selected": item["code"] in selected,
            "stocks": [{key: stock.get(key) for key in ("code", "name", "pctChg", "tradeDate")} for stock in item.get("stocks", [])],
            "news": [{key: source.get(key) for key in ("id", "title", "publishedAt", "publishedAtPrecision", "temporalRelation", "source", "url")}
                     for source in item.get("evidence", []) if source.get("kind") == "news"],
        })
    return {"version": 2, "complete": True, "decisionAt": evidence.get("decisionAt"),
            "presentationPolicy": PRESENTATION_POLICY,
            "modelCandidateOrder": [row["code"] for row in prompt_candidates(evidence)],
            "dataAsOf": evidence.get("dataAsOf"), "quoteAsOf": evidence.get("quoteAsOf"),
            "scope": evidence.get("scope"), "selection": deepcopy(evidence.get("candidateSelection")),
            "candidates": candidates,
            "note": "生成时模型候选摘要；selected仅记录最终入选，不是模型评分或完整推理；新闻保留标题与来源用于回查。"}
