'use client';

import { useState } from 'react';
import { useResearch } from '@/lib/use-research';
import type {
  ConceptComparison, Operations, Rotation, SelectionFamily, SelectionHistory, SelectionSummaryRow,
} from '@/lib/research-types';
import { percent, timestamp, tone, percentagePoints as diff, decimal, rate } from '@/lib/format';
import { JobButton, JobControl, ResearchError } from './research-common';
import { StockLink } from './stock-detail';
import { jsonFetch, errorMessage } from '@/lib/client-api';
import { activeConceptModelLabel } from '@/lib/concept-model';
import { safeHttpUrl } from '@/lib/safe-url';

const statusText: Record<string, string> = { idle: '未开始', pending: '待生成', running: '运行中', succeeded: '已完成', failed: '失败', not_configured: '未配置' };
const operationsPolling = { active: 5000, idle: 30000, isActive: (data: Operations) => data.jobs.some(job => job.status === 'running') || data.aiRuns.some(run => run.status === 'running') };
const comparisonPolling = { active: 15_000, idle: 0, isActive: (data: ConceptComparison) => !(data.status === 'completed' && data.fullCoverage) };

function researchTaskFamily(provider: string) {
  return provider.startsWith('forecast:') ? 'forecast' : provider.startsWith('concept:') ? 'concept' : null;
}

export function aiTaskEndpoint(provider: string) {
  const family = researchTaskFamily(provider);
  return family === 'forecast' ? '/api/forecast/concepts'
    : family === 'concept' ? '/api/market/concepts/ai' : `/api/strategies/ai?provider=${encodeURIComponent(provider)}`;
}

export function AiAnalysisTask({ run, busy, onRun }: {
  run: Operations['aiRuns'][number]; busy: string | null; onRun: (provider: string, succeeded: boolean) => void;
}) {
  const family = researchTaskFamily(run.provider);
  const title = family === 'forecast' ? '半个月预测' : family === 'concept' ? '近期概念推荐' : `${run.provider} 选股`;
  return <article className="research-card"><h3>{title}</h3><small>{family ? activeConceptModelLabel(run) : run.model}</small><p>{statusText[run.status]}{run.status === 'running' && run.stage ? ` · ${run.stage}` : ''}</p>{run.error && <p className="research-error">{run.error}</p>}<button className="refresh-button" disabled={!!busy || run.status === 'running' || run.status === 'not_configured'} onClick={() => onRun(run.provider, run.status === 'succeeded')}>{busy === run.provider ? '提交中…' : run.status === 'failed' ? '仅重试此 AI 任务' : run.status === 'succeeded' ? '重新生成' : '生成'}</button></article>;
}

export function RotationPanel() {
  const { data, error, refresh } = useResearch<Rotation>('/api/research/rotation', 12_000);
  const [days, setDays] = useState('5');
  const [query, setQuery] = useState('');
  const normalizedQuery = query.trim().toLowerCase();
  const sorted = (data?.items || []).filter(row => `${row.name}${row.code}`.toLowerCase().includes(normalizedQuery)).sort((a, b) => a.ranks[days] - b.ranks[days]);
  return <section className="research-panel"><header className="research-heading"><div><p className="eyebrow">从单日热点到持续趋势</p><h2>板块轮动</h2><p>比较完整交易日涨幅，排名变化相对 5 个交易日前，采用同一已覆盖概念范围。</p></div><JobButton jobKey="rotation" label="更新轮动数据" /></header>
    <ResearchError error={error} retry={refresh} /><div className="research-filters"><div className="feedback-periods">{['5', '10', '20'].map(value => <button key={value} aria-pressed={days === value} onClick={() => setDays(value)}>{value} 个交易日</button>)}</div><input placeholder="搜索概念名称" aria-label="搜索轮动概念" value={query} onChange={event => setQuery(event.target.value)} /></div>
    <p className="data-note">截至 {data?.asOf || '等待数据'} · 已核对 {data?.coveredCount ?? 0}/{data?.totalCount ?? 0} 个概念 · 部分覆盖时排名仅代表已核对范围，缺失值不按 0 计算。</p>
    {data?.scope && <p className="data-note">{data.scope}</p>}
    {sorted.length ? <div className="research-table-wrap" role="region" aria-label="研究数据，可横向滚动" tabIndex={0}><table className="research-table"><thead><tr><th>概念 / 排名</th><th>{days} 日涨幅</th><th>排名升降</th><th>近 26 日走势</th><th>最新上涨广度</th></tr></thead><tbody>{sorted.map(row => {
      const min = Math.min(...row.path.map(point => point.close)); const max = Math.max(...row.path.map(point => point.close));
      const points = row.path.map((point, index) => `${index / Math.max(1, row.path.length - 1) * 140},${35 - (point.close - min) / (max - min || 1) * 30}`).join(' ');
      return <tr key={row.code}><th>{row.ranks[days]} · {row.name}<small>{row.code}</small></th><td className={tone(row.returns[days])}>{percent(row.returns[days])}</td><td>{row.rankChanges[days] > 0 ? '↑' : row.rankChanges[days] < 0 ? '↓' : '—'} {Math.abs(row.rankChanges[days]) || ''}</td><td><svg viewBox="0 0 145 40" className="rotation-sparkline" role="img" aria-label={`${row.name} 近26日收盘走势`}><polyline points={points} fill="none" stroke="currentColor" strokeWidth="2" /></svg></td><td>{row.snapshot ? `${row.snapshot.breadth.toFixed(1)}%` : '—'}</td></tr>;
    })}</tbody></table></div> : <p className="concept-ai-state">尚无匹配的完整日线。可更新数据，后台会每批核对最多 40 个概念。</p>}
    {data?.snapshotAsOf && <p className="data-note">广度快照：{timestamp(data.snapshotAsOf)}；与左侧历史窗口分别标注。</p>}
  </section>;
}

const FAMILY_LABEL: Record<SelectionFamily, string> = {
  rule: '规则', ai: 'AI', consensus: '共识', custom: '自建', other: '其他',
};

type ScorecardSortKey = 'averageReturnPct' | 'medianReturnPct' | 'positiveRate' | 'winLossRatio' | 'sseExcess' | 'sampleCount';

function sortScorecardRows(rows: SelectionSummaryRow[], sortBy: ScorecardSortKey): SelectionSummaryRow[] {
  const metric = (row: SelectionSummaryRow): number | null => {
    if (sortBy === 'sseExcess') return row.benchmarks.sh000001?.averageExcessPct ?? null;
    if (sortBy === 'sampleCount') return row.sampleCount;
    return row[sortBy] ?? null;
  };
  return [...rows].sort((a, b) => {
    const aHas = a.sampleCount > 0 ? 1 : 0;
    const bHas = b.sampleCount > 0 ? 1 : 0;
    if (aHas !== bHas) return bHas - aHas;
    const av = metric(a);
    const bv = metric(b);
    if (av === null && bv === null) return a.key.localeCompare(b.key);
    if (av === null) return 1;
    if (bv === null) return -1;
    return bv - av || b.sampleCount - a.sampleCount || a.key.localeCompare(b.key);
  });
}

export function SelectionScorecardBody({
  data,
  familyFilter,
  strategy,
  sortBy,
}: {
  data: SelectionHistory;
  familyFilter: 'all' | SelectionFamily;
  strategy: string;
  sortBy: ScorecardSortKey;
}) {
  const cohorts = data.cohorts
    ? (['rule', 'ai', 'consensus', 'custom'] as const)
      .map(key => data.cohorts![key])
      .filter(cohort => cohort && (cohort.totalCount > 0 || cohort.family === 'rule' || cohort.family === 'ai'))
    : [];
  const filteredRows = sortScorecardRows(
    data.summaries.filter(row => {
      if (strategy && row.key !== strategy) return false;
      if (familyFilter !== 'all' && (row.family ?? 'other') !== familyFilter) return false;
      return true;
    }),
    sortBy,
  );
  const paired = data.pairedComparison;

  return <>
    {!!cohorts.length && (
      <div className="scorecard-cohorts" aria-label="规则与AI分类汇总">
        {cohorts.map(cohort => (
          <article className={`scorecard-cohort cohort-${cohort.family}`} key={cohort.family}>
            <div className="scorecard-cohort-head">
              <strong>{cohort.label}</strong>
              <span>{cohort.days} 日 · {cohort.sampleCount} 到期</span>
            </div>
            <div className="scorecard-cohort-value">
              <b className={tone(cohort.averageReturnPct)}>{percent(cohort.averageReturnPct)}</b>
              <small>中位 {percent(cohort.medianReturnPct ?? null)} · 胜率 {rate(cohort.positiveRate)}</small>
            </div>
            <small>超额(上证) {diff(cohort.benchmarks.sh000001.averageExcessPct)} · 盈亏比 {decimal(cohort.winLossRatio ?? null)}</small>
          </article>
        ))}
      </div>
    )}

    {paired && paired.sharedDays > 0 && (
      <div className="scorecard-paired" role="region" aria-label="同日配对对比">
        <strong>同日配对对比（{paired.sharedDays} 个重叠选股日）</strong>
        <p>
          规则策略：均值 <b className={tone(paired.rule.averageReturnPct)}>{percent(paired.rule.averageReturnPct)}</b> · 中位 {percent(paired.rule.medianReturnPct ?? null)} · 胜率 {rate(paired.rule.positiveRate)}（{paired.rule.sampleCount} 样本）
          {' ｜ '}
          AI 模型：均值 <b className={tone(paired.ai.averageReturnPct)}>{percent(paired.ai.averageReturnPct)}</b> · 中位 {percent(paired.ai.medianReturnPct ?? null)} · 胜率 {rate(paired.ai.positiveRate)}（{paired.ai.sampleCount} 样本）
        </p>
      </div>
    )}

    {!!filteredRows.length && (
      <div className="research-table-wrap" role="region" aria-label="研究数据，可横向滚动" tabIndex={0}>
        <table className="research-table">
          <thead>
            <tr>
              <th>排名 / 策略</th>
              <th>到期样本</th>
              <th>平均 / 中位涨幅</th>
              <th>上涨比例 / 盈亏比</th>
              <th>最佳 / 最差</th>
              <th>平均最大回撤</th>
              <th>超额：上证 / 科创50</th>
            </tr>
          </thead>
          <tbody>
            {filteredRows.map((row, index) => {
              const family = row.family ?? 'other';
              return (
                <tr key={row.key}>
                  <th>
                    <span className="scorecard-rank">{index + 1}</span>
                    <span className={`scorecard-badge badge-${family}`}>{FAMILY_LABEL[family]}</span>
                    {' '}{row.name}
                    <small>{row.days} 个选股日 · {row.trackingCount} 个跟踪中{row.missingCount ? ` · ${row.missingCount} 缺日线` : ''}</small>
                  </th>
                  <td>{row.sampleCount}</td>
                  <td>
                    <span className={tone(row.averageReturnPct)}>{percent(row.averageReturnPct)}</span>
                    <small>中位 {percent(row.medianReturnPct ?? null)}</small>
                  </td>
                  <td>
                    {rate(row.positiveRate)}
                    <small>盈亏比 {decimal(row.winLossRatio ?? null)}</small>
                  </td>
                  <td>
                    <span className={tone(row.bestReturnPct ?? null)}>{percent(row.bestReturnPct ?? null)}</span>
                    {' / '}
                    <span className={tone(row.worstReturnPct ?? null)}>{percent(row.worstReturnPct ?? null)}</span>
                  </td>
                  <td>{percent(row.averageDrawdownPct)}</td>
                  <td>
                    {diff(row.benchmarks.sh000001.averageExcessPct)} / {diff(row.benchmarks.sh000688.averageExcessPct)}
                    <small>配对样本 {row.benchmarks.sh000001.sampleCount} / {row.benchmarks.sh000688.sampleCount}</small>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    )}
  </>;
}

export function SelectionHistoryPanel() {
  const [sessions, setSessions] = useState(10);
  const [strategy, setStrategy] = useState('');
  const [familyFilter, setFamilyFilter] = useState<'all' | SelectionFamily>('all');
  const [sortBy, setSortBy] = useState<ScorecardSortKey>('averageReturnPct');
  const [page, setPage] = useState(1);
  const { data, previousData, error, refresh } = useResearch<SelectionHistory>(`/api/research/selections?sessions=${sessions}&page=${page}&strategy=${encodeURIComponent(strategy)}`, 12_000);
  const summaryOptions = data?.summaries ?? previousData?.summaries ?? [];
  const pageSize = data?.pageSize || 10;
  return <section className="research-panel"><header className="research-heading"><div><p className="eyebrow">规则策略与 AI 的共同成绩单</p><h2>历史选股表现</h2><p>固定每天首次成功选股，从实际发布后首个交易日开盘开始观察；支持按规则、AI、多策略共识与自建策略横向比较。</p></div><JobButton jobKey="selections" label="更新历史成绩" /></header>
    <ResearchError error={error} retry={refresh} />
    <div className="research-filters">
      <div className="feedback-periods">{[5, 10, 20].map(value => <button key={value} type="button" aria-pressed={sessions === value} onClick={() => { setSessions(value); setPage(1); }}>{value} 个交易日</button>)}</div>
      <div className="feedback-periods" aria-label="按策略类型筛选">
        {([['all', '全部'], ['rule', '规则'], ['ai', 'AI'], ['consensus', '共识'], ['custom', '自建']] as const).map(([value, label]) => (
          <button key={value} type="button" aria-pressed={familyFilter === value} onClick={() => { setFamilyFilter(value); setStrategy(''); setPage(1); }}>{label}</button>
        ))}
      </div>
      <select aria-label="筛选历史策略" value={strategy} onChange={event => { setStrategy(event.target.value); setPage(1); }}><option value="">全部策略</option>{summaryOptions.filter(row => row.key !== 'consensus:multi').map(row => <option key={row.key} value={row.key}>{row.name}</option>)}</select>
      <select aria-label="排行榜排序方式" value={sortBy} onChange={event => setSortBy(event.target.value as ScorecardSortKey)}>
        <option value="averageReturnPct">按平均涨幅排序</option>
        <option value="medianReturnPct">按中位涨幅排序</option>
        <option value="positiveRate">按上涨比例排序</option>
        <option value="winLossRatio">按盈亏比排序</option>
        <option value="sseExcess">按上证超额排序</option>
        <option value="sampleCount">按到期样本数排序</option>
      </select>
    </div>
    {!data && !error && <p className="concept-ai-state">正在读取历史选股表现…</p>}
    {data && <SelectionScorecardBody data={data} familyFilter={familyFilter} strategy={strategy} sortBy={sortBy} />}
    {data && !data.total && <p className="concept-ai-state">暂无已保存的选股档案；完成规则策略、AI 选股或自建策略留档后自动追踪，不补造历史名单。</p>}
    <div className="research-records">{data?.entries.map(entry => <details key={entry.id}><summary>{entry.runDate} · {entry.name} · {entry.picks.length} 只</summary><small>真实发布于 {timestamp(entry.publishedAt)} · {entry.origin === 'retained_cache' ? '升级前留存版本，无法确认是否当日首版' : '当日首次成功名单'}</small>{entry.picks.map(pick => <div className="selection-pick" key={pick.code}><StockLink code={pick.code}>{pick.name} {pick.code}</StockLink><strong className={tone(pick.outcome.returnPct ?? null)}>{percent(pick.outcome.returnPct ?? null)}</strong><span>{pick.outcome.status === 'completed' ? '已到期' : '跟踪 / 等待数据'} · {pick.outcome.entryDate || '—'} → {pick.outcome.exitDate || '—'}</span><p>{pick.outcome.note}</p><small>{pick.reason}</small></div>)}</details>)}</div>
    {!!data && data.total > pageSize && <div className="feedback-pagination"><button disabled={page <= 1} onClick={() => setPage(value => value - 1)}>上一页</button><span>{page} / {Math.ceil(data.total / pageSize)}</span><button disabled={page * pageSize >= data.total} onClick={() => setPage(value => value + 1)}>下一页</button></div>}
    <p className="data-note">升级前缓存按其实际保存版本与发布时间评估，不能恢复已被覆盖的首版。多策略共识按同日至少 2 种独立方法共同选中股票、且取最晚发布时间作为入场基准（无前视偏差）。仅到期且数据完整的个股样本计入均值与中位数，等权统计；重叠样本不独立。前复权价格表现未计手续费、滑点、涨跌停成交限制，不是实际组合收益。</p>
  </section>;
}

export function ComparisonPanel({ reportId, days }: { reportId: number; days: '15' | '30' }) {
  const { data, error, refresh } = useResearch<ConceptComparison>(`/api/research/comparison?report_id=${reportId}&days=${days}`, comparisonPolling);
  return <ComparisonResult data={data} error={error} refresh={refresh} />;
}

export function ComparisonResult({ data, error = null, refresh = () => {} }: { data: ConceptComparison | null; error?: string | null; refresh?: () => void }) {
  const progress = [
    data?.lastCheckedAt ? `最近尝试核对：${timestamp(data.lastCheckedAt)}` : null,
    data?.waitingCount ? `待取得行情 ${data.waitingCount} 个概念` : null,
    data?.missingCount ? `缺少日线 ${data.missingCount} 个概念` : null,
  ].filter(Boolean).join(' · ');
  return <section className="comparison-panel"><h4>{data?.conceptProvider === 'ths' ? '同期样本最强概念对照' : '同期最强概念对照'} <span>事后比较</span></h4><ResearchError error={error} retry={refresh} />
    <p>{data?.entryDate || '等待观察区间'} → {data?.exitDate || '—'} · 已核对 {data?.coveredCount ?? 0}/{data?.totalCount ?? 0} 个概念{data?.status === 'tracking' ? ' · 期间尚未结束' : ''}</p>
    {data?.message && <p className="research-error" role="status">{data.message}</p>}
    {progress && <p className="data-note">{progress}</p>}
    {data?.strongest ? <><div className="comparison-lead"><div><small>{data.fullCoverage ? '比较范围内最强' : '已覆盖范围最强'}</small><strong>{data.strongest.name}</strong><b className={tone(data.strongest.returnPct)}>{percent(data.strongest.returnPct)}</b></div><div><small>已核对预测概念均值</small><strong className={tone(data.averageSelectedReturn)}>{percent(data.averageSelectedReturn)}</strong><span>{data.selected.length}/{data.selectedCount} 个预测概念</span></div><div><small>与同期最强的差距</small><strong>{diff(data.averageSelectedReturn === null ? null : data.averageSelectedReturn - data.strongest.returnPct)}</strong></div></div>
      <div className="research-chips">{data.selected.map(row => <span key={row.code}>{row.name} · 第 {row.rank} 名<small>涨幅 {percent(row.returnPct)} · 差距 {diff(row.gapPct)}</small></span>)}</div>
      <details><summary>查看同期前五名及核对依据</summary>{data.leaders.map((row, index) => { const safeUrl = safeHttpUrl(row.url)?.href; return <p key={row.code}>{index + 1}. {row.name} {percent(row.returnPct)} · 首日开盘 {decimal(row.entryPrice)} → 末日收盘 {decimal(row.exitPrice)}{safeUrl && <> <a href={safeUrl} target="_blank" rel="noopener noreferrer">行情来源</a></>}</p>; })}</details>
    </> : <p className="concept-ai-state">{data?.waitingCount ? '部分概念仍在等待取得行情，暂不能计算同期排名。点击上方“核对同期最强”继续读取；不会额外调用 AI，也不会把未取得的行情记作 0%。'
      : data?.missingCount ? '行情尚未补齐，暂不能计算同期排名；缺失值不会记作 0%。行情恢复后点击“核对同期最强”继续补查。'
      : data?.staleCount ? '正在等待新区间的行情核对。点击上方“核对同期最强”后分批更新。'
      : '尚无同区间的完整对照行情。点击上方“核对同期最强”后分批更新。'}</p>}
    <p className="data-note">{data?.scope || '等待读取比较范围'}{data?.universeAsOf ? ` · 范围记录于 ${timestamp(data.universeAsOf)}` : ''}。统一首日开盘至末日收盘口径，缺失行情不计排名；事后最强不是当时可知的推荐，不计入预测命中率。</p>
  </section>;
}

export function OperationsView() {
  const { data, error, refresh } = useResearch<Operations>('/api/research/operations', operationsPolling);
  const [busy, setBusy] = useState<string | null>(null); const [actionError, setActionError] = useState<string | null>(null);
  const reload = () => { setActionError(null); refresh(); };
  async function runAi(provider: string, succeeded: boolean) {
    if (busy || !window.confirm('这会调用 AI 分析接口，可能产生费用。继续吗？')) return;
    const endpoint = aiTaskEndpoint(provider);
    setBusy(provider); setActionError(null);
    try { await jsonFetch(`${endpoint}${succeeded ? `${endpoint.includes('?') ? '&' : '?'}force=true` : ''}`, { method: 'POST' }); }
    catch (cause) { setActionError(errorMessage(cause, 'AI 任务启动失败')); }
    finally { setBusy(null); refresh(); }
  }
  return <div className="content"><header className="research-heading"><div><p className="eyebrow">数据与任务中心</p><h1>数据与任务</h1><p>页面只读取状态；付费分析由你明确发起。</p></div><button className="refresh-button" onClick={reload}>刷新状态</button></header><ResearchError error={error || actionError} retry={reload} />
    <div className="research-card-grid">{data?.sources.map(source => <article className="research-card" key={source.key}><h3>{source.name}</h3><strong>{({ fresh: '最近取得数据', cached: '已有缓存', degraded: '部分来源异常', unavailable: '尚无成功数据' })[source.state]}</strong><p>行情日期 {source.tradeDate || '—'}<br />最近成功 {source.updatedAt ? timestamp(source.updatedAt) : '—'}</p>{source.error && <p className="research-error">{source.error}</p>}</article>)}</div>
    <section className="research-panel"><h2>后台数据任务</h2><div className="research-card-grid">{data?.jobs.map(job => <article className="research-card" key={job.key}><h3>{job.name}</h3><p>{statusText[job.status]} · {job.finishedAt ? timestamp(job.finishedAt) : '尚未完成'}</p><JobControl jobKey={job.key} job={job} refresh={refresh} label={job.status === 'failed' ? '重试此任务' : '更新此模块'} /></article>)}</div><p className="data-note">下一次规则策略：{data?.nextRulesAt ? timestamp(data.nextRulesAt) : '未启用定时规则策略'} · {data?.researchSchedule}</p></section>
    <section className="research-panel"><h2>AI 分析任务</h2><p>今日生成任务 {data?.aiUsage.runsToday ?? 0} 次 · 分析请求 {data?.aiUsage.requestsToday ?? 0} 次 · 失败任务 {data?.aiUsage.failedToday ?? 0} 次</p><p className="data-note">{data?.aiUsage.note}</p><div className="research-card-grid">{data?.aiRuns.map(run => <AiAnalysisTask run={run} key={run.provider} busy={busy} onRun={runAi} />)}</div></section>
  </div>;
}
