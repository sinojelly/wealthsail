import { fundOperationDistance } from "./fund-operation-distance";
import { planPrice } from "./plan-display";
import { finitePrice } from "./quantitative-position";
import { readingText } from "./research-reading";
import type { TodayFund } from "./today-action-board";

const internalResearch =
  /\b(?:entryReady|entryBlocked|currentExecutable|READY|PARTIAL|RETRIEVAL_ONLY)\b|旧报告.{0,10}(?:未执行|等待补齐)|产业周期反方核查|冻结.{0,10}查询|输入申购|证据未闭合|部分依据可用|轨道仍标|内部校验|审校/i;
const tradeComment =
  /买区|卖区|追高|低吸|止盈|止损|加仓|减仓|建议买入|买入推荐|增配|风控规则|口径|样本不足/;

function industryReading(value: string, code: string) {
  let omitted = false;
  const sentences = value.split(/(?<=[。！？；;\n])/).filter((sentence) => {
    const crossFund = [...sentence.matchAll(/\d{6,}/g)].some((match) => {
      const [digits] = match;
      const suffix = sentence.slice(match.index + digits.length);
      return digits !== code &&
        !/^\s*(?:[%％.]|亿元|万元|元|万|亿|人|辆|台|套|吨|股)/.test(suffix) &&
        (digits.length === 6 ? /^[0125]/.test(digits) : digits.includes(code) || /基金|左轨|右轨|候选/.test(sentence));
    });
    if (crossFund || internalResearch.test(sentence)) {
      omitted = true;
      return false;
    }
    return !tradeComment.test(sentence);
  });
  return {
    text: readingText(sentences.join(""), 190),
    original: omitted ? value : null,
  };
}

export function todayFundReading(fund: TodayFund) {
  const plan = fund.plans[0];
  const position = fundOperationDistance(plan);
  const { tone } = fund.priority;
  const read = (value?: string | null) => industryReading(value ?? "", fund.code);
  const directions = fund.insights.map(({ thesis }) => read(thesis));
  const evidence = [
    ...(plan.industryCycle?.riskChecks ?? [])
      .filter(
        (row) =>
          row.status === "FOUND" &&
          row.claimSupported &&
          row.industryScopeVerified,
      )
      .map(({ summary }) => summary),
    plan.industryCycle?.evidenceSummary,
    fund.industry?.driver,
    fund.industry?.summary,
  ].map(read);
  const macro = read(
    tone === "sell" || tone === "stop"
      ? null
      : plan.macroOpportunity?.rationale,
  );
  const insights = [...new Set([
    evidence.find(({ text }) => text)?.text,
    directions.find(({ text }) => text)?.text,
    macro.text,
  ].filter(Boolean))]
    .slice(0, 2)
    .join(" ");
  const industry = insights || "暂无可关联的行业催化或基本面更新。";
  const {
    current,
    percentile,
    low,
    high,
    stop,
    buyDistance,
    sellDistance,
    sellLow,
  } = position;
  const price = (value: number) => planPrice(value, plan);
  const readings: string[] = [];
  if (current != null) readings.push(`单位净值 ${price(current)}`);
  if (percentile != null)
    readings.push(`近两年 ${percentile.toFixed(1)}% 分位`);
  if (tone === "buy" && low != null && high != null)
    readings.push(`已落在参考买区 ${price(low)}–${price(high)}`);
  else if (buyDistance != null && buyDistance > 0)
    readings.push(`距买区 ${buyDistance.toFixed(2)}%`);
  if (tone === "sell")
    readings.push(
      position.inSellZone
        ? "已达卖出参考区"
        : `距卖区 ${sellDistance!.toFixed(2)}%`,
    );
  if (tone === "stop" && stop != null)
    readings.push(`低于止损参考价 ${price(stop)}`);
  if (tone === "buy" && current != null) {
    if (stop != null && stop < current)
      readings.push(
        `下行至止损参考价 ${price(stop)} 为 -${((1 - stop / current) * 100).toFixed(1)}%`,
      );
    const firstTarget = finitePrice(position.track?.takeProfitT1) ?? sellLow;
    if (firstTarget != null && firstTarget > current)
      readings.push(
        `到第一止盈参考价的价格差为 +${((firstTarget / current - 1) * 100).toFixed(1)}%`,
      );
    if (
      firstTarget != null &&
      firstTarget > current &&
      stop != null &&
      stop < current
    )
      readings.push(
        `上下行价差比约 ${((firstTarget - current) / (current - stop)).toFixed(1)} 倍`,
      );
  }
  const entryRestricted =
    plan.entryBlocked ||
    position.track?.entryBlocked ||
    plan.subscriptionRestricted ||
    plan.subscriptionStatus?.restricted ||
    plan.subscriptionStatus?.purchaseStatus === "SUSPENDED";
  const advice =
    tone === "stop"
      ? "暂停补仓，复核止损参考和仓位。"
      : tone === "sell"
        ? position.inSellZone
          ? "已达卖区，持仓可评估分批止盈，避免追高。"
          : "高位勿追，持仓可关注接近卖区后的止盈条件。"
        : tone === "buy"
          ? entryRestricted
            ? "净值已到参考区，先核对申购与执行条件。"
            : plan.macroOpportunity?.stance === "HEADWIND"
              ? "处于买区，宏观逆风下控制仓位，分批观察。"
              : "关注买区内分批低吸的条件，跌破止损参考价时暂停补仓。"
          : tone === "near"
            ? "关注净值是否进入买区，等价格触发。"
            : tone === "trend"
              ? "跟踪均线与超额收益能否维持，等待合适价位。"
              : current == null
                ? "等待可靠净值与参考区间补齐。"
                : "维持观察，等待进入参考区或出现有效趋势。";
  return {
    price: readings.length
      ? `${readings.join("，")}。`
      : "净值及参考区间待补齐。",
    industry,
    advice,
    audit: [...new Set(
      [...evidence, ...directions, macro].flatMap(({ original }) =>
        original ? [original] : [],
      ),
    )],
  };
}
