'use client';

import { compactAmount, decimal, percent, rate, shortTradeDate, timestamp, tone } from '@/lib/format';
import { safeHttpUrl } from '@/lib/safe-url';

import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useResearch } from '@/lib/use-research';
import type {
  Candle, StockEvents, StockFundamentals, StockNews, StockProfile, StockSeries, ValuationBand,
} from '@/lib/research-types';
import { ResearchError } from './research-common';

const StockContext = createContext<(code: string) => void>(() => {});

export function StockLink({ code, children }: { code: string; children: ReactNode }) {
  const open = useContext(StockContext);
  return <button className="stock-detail-link" onClick={() => open(code)} aria-label={`查看 ${code} 个股详情`}>{children}</button>;
}

function compactDayKey(value: string): string {
  return value.replaceAll('-', '').slice(0, 8);
}

function movingAverage(closes: number[], period: number): Array<number | null> {
  const result: Array<number | null> = [];
  let sum = 0;
  for (let i = 0; i < closes.length; i += 1) {
    sum += closes[i];
    if (i >= period) sum -= closes[i - period];
    result.push(i >= period - 1 ? sum / period : null);
  }
  return result;
}

function bollingerBands(closes: number[], period = 20): { upper: Array<number | null>; lower: Array<number | null> } {
  const upper: Array<number | null> = [];
  const lower: Array<number | null> = [];
  for (let i = 0; i < closes.length; i += 1) {
    if (i < period - 1) {
      upper.push(null);
      lower.push(null);
      continue;
    }
    const slice = closes.slice(i - period + 1, i + 1);
    const mean = slice.reduce((acc, v) => acc + v, 0) / period;
    const variance = slice.reduce((acc, v) => acc + (v - mean) ** 2, 0) / period;
    const sd = Math.sqrt(variance);
    upper.push(mean + 2 * sd);
    lower.push(mean - 2 * sd);
  }
  return { upper, lower };
}

function wilderRsiSeries(closes: number[], period = 14): Array<number | null> {
  const result: Array<number | null> = new Array(closes.length).fill(null);
  if (closes.length <= period) return result;
  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i <= period; i += 1) {
    const delta = closes[i] - closes[i - 1];
    if (delta > 0) avgGain += delta;
    else avgLoss += -delta;
  }
  avgGain /= period;
  avgLoss /= period;
  result[period] = avgLoss === 0 ? (avgGain > 0 ? 100 : 50) : 100 - 100 / (1 + avgGain / avgLoss);
  for (let i = period + 1; i < closes.length; i += 1) {
    const delta = closes[i] - closes[i - 1];
    const gain = delta > 0 ? delta : 0;
    const loss = delta < 0 ? -delta : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    result[i] = avgLoss === 0 ? (avgGain > 0 ? 100 : 50) : 100 - 100 / (1 + avgGain / avgLoss);
  }
  return result;
}

function polylinePoints(values: Array<number | null>, xOf: (index: number) => number, yOf: (value: number) => number): string {
  const segments: string[] = [];
  for (let i = 0; i < values.length; i += 1) {
    const value = values[i];
    if (value !== null && Number.isFinite(value)) {
      segments.push(`${xOf(i).toFixed(1)},${yOf(value).toFixed(1)}`);
    }
  }
  return segments.join(' ');
}

export function CandleChart({
  rows,
  selections = [],
}: {
  rows: Candle[];
  selections?: StockProfile['selections'];
}) {
  const [windowSize, setWindowSize] = useState<60 | 120>(60);
  const [showMa, setShowMa] = useState(true);
  const [showBoll, setShowBoll] = useState(false);
  const [showPicks, setShowPicks] = useState(true);
  const [showRsi, setShowRsi] = useState(false);

  const validAll = useMemo(() => rows.filter(row => {
    const prices = [row.open, row.high, row.low, row.close];
    return prices.every(value => typeof value === 'number' && Number.isFinite(value) && value > 0)
      && row.high! >= Math.max(row.open!, row.close)
      && row.low! <= Math.min(row.open!, row.close);
  }).map(row => ({
    ...row,
    vol: typeof row.vol === 'number' && Number.isFinite(row.vol) && row.vol >= 0 ? row.vol : null,
  })), [rows]);

  const picksByDay = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const item of selections) {
      const key = compactDayKey(item.date);
      const list = map.get(key) ?? [];
      if (!list.includes(item.strategy)) list.push(item.strategy);
      map.set(key, list);
    }
    return map;
  }, [selections]);

  if (!validAll.length) return <p className="concept-ai-state">尚无可展示的完整日线。</p>;

  const closesAll = validAll.map(row => row.close);
  const ma5All = movingAverage(closesAll, 5);
  const ma10All = movingAverage(closesAll, 10);
  const ma20All = movingAverage(closesAll, 20);
  const ma60All = movingAverage(closesAll, 60);
  const bollAll = bollingerBands(closesAll, 20);
  const rsiAll = wilderRsiSeries(closesAll, 14);

  const startIdx = Math.max(0, validAll.length - windowSize);
  const bars = validAll.slice(startIdx);
  const ma5 = ma5All.slice(startIdx);
  const ma10 = ma10All.slice(startIdx);
  const ma20 = ma20All.slice(startIdx);
  const ma60 = ma60All.slice(startIdx);
  const bollUpper = bollAll.upper.slice(startIdx);
  const bollLower = bollAll.lower.slice(startIdx);
  const rsi = rsiAll.slice(startIdx);

  const extraHighs = [
    ...(showMa ? [...ma5, ...ma10, ...ma20, ...ma60] : []),
    ...(showBoll ? bollUpper : []),
  ].filter((value): value is number => value !== null && Number.isFinite(value));
  const extraLows = [
    ...(showMa ? [...ma5, ...ma10, ...ma20, ...ma60] : []),
    ...(showBoll ? bollLower : []),
  ].filter((value): value is number => value !== null && Number.isFinite(value));

  const low = Math.min(...bars.map(row => row.low!), ...extraLows);
  const high = Math.max(...bars.map(row => row.high!), ...extraHighs);
  const range = high - low || high * 0.02 || 1;
  const y = (value: number) => 25 + (high - value) / range * 180;
  const width = 720 / bars.length;
  const xAt = (index: number) => 60 + index * width;
  const maxVolume = Math.max(1, ...bars.map(row => row.vol ?? 0));
  const svgHeight = showRsi ? 395 : 310;
  const yRsi = (value: number) => 318 + (100 - value) / 100 * 60;
  const matchedPickDays = bars.filter(row => picksByDay.has(compactDayKey(row.date))).length;

  return <div className="candle-wrap">
    <div className="chart-toolbar" role="toolbar" aria-label="K线图指标与区间切换">
      <div className="chart-toggle-group">
        {([60, 120] as const).map(size => (
          <button key={size} type="button" aria-pressed={windowSize === size} onClick={() => setWindowSize(size)}>{size}日</button>
        ))}
      </div>
      <div className="chart-toggle-group">
        <button type="button" aria-pressed={showMa} onClick={() => setShowMa(value => !value)}>MA5/10/20/60</button>
        <button type="button" aria-pressed={showBoll} onClick={() => setShowBoll(value => !value)}>布林带</button>
        <button type="button" aria-pressed={showRsi} onClick={() => setShowRsi(value => !value)}>RSI(14)</button>
        {!!selections.length && (
          <button type="button" aria-pressed={showPicks} onClick={() => setShowPicks(value => !value)}>
            策略标记{matchedPickDays ? ` (${matchedPickDays})` : ''}
          </button>
        )}
      </div>
    </div>

    <figure className="stock-candles" tabIndex={0} aria-label="K线与成交量图，可横向滚动">
      <svg viewBox={`0 0 800 ${svgHeight}`} role="img" aria-label={`最近${bars.length}个交易日日K线与成交量`}>
        {[0, 1, 2, 3].map(index => (
          <g key={index}>
            <line x1="55" x2="780" y1={25 + index * 60} y2={25 + index * 60} stroke="#dbe6df" />
            <text x="2" y={29 + index * 60} fontSize="11" fill="#637469">{(high - range * index / 3).toFixed(2)}</text>
          </g>
        ))}

        {showBoll && <>
          <polyline points={polylinePoints(bollUpper, xAt, y)} fill="none" stroke="#8a72a8" strokeWidth="1.2" strokeDasharray="4 3" />
          <polyline points={polylinePoints(bollLower, xAt, y)} fill="none" stroke="#8a72a8" strokeWidth="1.2" strokeDasharray="4 3" />
        </>}

        {showMa && <>
          <polyline points={polylinePoints(ma5, xAt, y)} fill="none" stroke="#c77d24" strokeWidth="1.25" />
          <polyline points={polylinePoints(ma10, xAt, y)} fill="none" stroke="#2d779e" strokeWidth="1.25" />
          <polyline points={polylinePoints(ma20, xAt, y)} fill="none" stroke="#7d4ea6" strokeWidth="1.25" />
          <polyline points={polylinePoints(ma60, xAt, y)} fill="none" stroke="#2d7c54" strokeWidth="1.25" />
        </>}

        {bars.map((row, index) => {
          const x = xAt(index);
          const color = row.close >= row.open! ? '#cc4b37' : '#20805b';
          const dayPicks = showPicks ? picksByDay.get(compactDayKey(row.date)) : undefined;
          const markerY = Math.max(12, y(row.high!) - 9);
          return (
            <g key={row.date}>
              <title>{`${row.date} 开 ${row.open} 高 ${row.high} 低 ${row.low} 收 ${row.close} 成交量 ${row.vol ?? '缺失'} 股${dayPicks ? ` · 策略入选：${dayPicks.join(' / ')}` : ''}`}</title>
              <line x1={x} x2={x} y1={y(row.high!)} y2={y(row.low!)} stroke={color} />
              <rect x={x - width * 0.3} y={Math.min(y(row.open!), y(row.close))} width={Math.max(1.2, width * 0.6)} height={Math.max(1, Math.abs(y(row.open!) - y(row.close)))} fill={color} />
              <rect x={x - width * 0.3} y={280 - (row.vol ?? 0) / maxVolume * 55} width={Math.max(1.2, width * 0.6)} height={(row.vol ?? 0) / maxVolume * 55} fill={color} opacity=".6" />
              {dayPicks && (
                <g className="chart-pick-marker">
                  <polygon points={`${x},${markerY + 6} ${x - 4.5},${markerY - 2} ${x + 4.5},${markerY - 2}`} fill="#b26b1b" />
                  <circle cx={x} cy={markerY - 5} r="2.2" fill="#b26b1b" />
                </g>
              )}
            </g>
          );
        })}

        <text x="55" y="303" fontSize="11" fill="#637469">{bars[0].date}</text>
        <text x="690" y="303" fontSize="11" fill="#637469">{bars.at(-1)?.date}</text>
        <text x="2" y="248" fontSize="11" fill="#637469">成交量</text>

        {showRsi && (
          <g>
            <line x1="55" x2="780" y1={yRsi(70)} y2={yRsi(70)} stroke="#e3c9c2" strokeDasharray="3 3" />
            <line x1="55" x2="780" y1={yRsi(30)} y2={yRsi(30)} stroke="#c5dfd0" strokeDasharray="3 3" />
            <text x="2" y={yRsi(70) + 4} fontSize="10" fill="#8b5c50">RSI 70</text>
            <text x="2" y={yRsi(30) + 4} fontSize="10" fill="#3a7254">RSI 30</text>
            <polyline points={polylinePoints(rsi, xAt, yRsi)} fill="none" stroke="#2c6f8c" strokeWidth="1.5" />
          </g>
        )}
      </svg>
      <figcaption>
        前复权日线 · 上方价格，下方成交量（股）；可横向滚动，悬停查看单日数据
        {showMa && <span className="chart-legend"><i style={{ background: '#c77d24' }} />MA5 <i style={{ background: '#2d779e' }} />MA10 <i style={{ background: '#7d4ea6' }} />MA20 <i style={{ background: '#2d7c54' }} />MA60</span>}
        {showPicks && matchedPickDays > 0 && <span className="chart-legend"><i style={{ background: '#b26b1b' }} />策略/AI 入选日</span>}
      </figcaption>
    </figure>
  </div>;
}

function ValuationCard({ label, band }: { label: string; band: ValuationBand }) {
  const pct = band.percentile;
  return (
    <article className="valuation-card">
      <div className="valuation-card-head">
        <span>{label}</span>
        <strong>{decimal(band.current)}</strong>
      </div>
      {pct !== null ? (
        <>
          <div className="percentile-bar" aria-label={`${label} 处于近三年 ${pct.toFixed(1)}% 分位`}>
            <i style={{ left: `${Math.min(98, Math.max(2, pct))}%` }} />
          </div>
          <small>近3年分位 <b>{pct.toFixed(1)}%</b>（低 {decimal(band.min)} · 中位 {decimal(band.median)} · 高 {decimal(band.max)} · {band.sampleCount}日）</small>
        </>
      ) : (
        <small>{band.current !== null && band.current <= 0 ? '当前为负值/亏损，不计算正估值分位' : '历史估值样本不足'}</small>
      )}
    </article>
  );
}

export function FundamentalsView({ data }: { data: StockFundamentals }) {
  return (
    <div className="fundamentals-block">
      <div className="valuation-grid">
        <ValuationCard label="市盈率 PE-TTM" band={data.valuation.peTtm} />
        <ValuationCard label="市净率 PB-MRQ" band={data.valuation.pb} />
        <article className="valuation-card valuation-compact">
          <div><span>市销率 PS-TTM</span><strong>{decimal(data.valuation.psTtm)}</strong></div>
          <div><span>市现率 PCF</span><strong>{decimal(data.valuation.pcfTtm)}</strong></div>
          <div><span>TTM 股息率</span><strong>{rate(data.valuation.dividendYield, 2)}</strong></div>
          <small>{data.valuation.startDate && data.valuation.endDate ? `样本 ${data.valuation.startDate} → ${data.valuation.endDate}` : data.valuation.source}</small>
        </article>
      </div>

      {data.periods.length ? (
        <div className="research-table-wrap" role="region" aria-label="季报财务指标，可横向滚动" tabIndex={0}>
          <table className="research-table compact-table">
            <thead>
              <tr>
                <th>报告期</th>
                <th>营业收入 / 同比</th>
                <th>归母净利 / 同比</th>
                <th>扣非同比</th>
                <th>加权 ROE</th>
                <th>毛利率 / 净利率</th>
                <th>资产负债率</th>
                <th>每股经营现金流</th>
              </tr>
            </thead>
            <tbody>
              {data.periods.map(row => (
                <tr key={row.reportDate}>
                  <th>{row.reportName}<small>{row.reportDate}</small></th>
                  <td>{compactAmount(row.revenue)}<small className={tone(row.revenueYoy)}>{percent(row.revenueYoy)}</small></td>
                  <td>{compactAmount(row.netProfit)}<small className={tone(row.netProfitYoy)}>{percent(row.netProfitYoy)}</small></td>
                  <td className={tone(row.deductNetProfitYoy)}>{percent(row.deductNetProfitYoy)}</td>
                  <td>{rate(row.roe)}</td>
                  <td>{rate(row.grossMargin)} / {rate(row.netMargin)}</td>
                  <td>{rate(row.debtRatio)}</td>
                  <td>{decimal(row.ocfPerShare)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="concept-ai-state">暂未取得该股票的季报主要财务指标。</p>
      )}
      {!!data.warnings.length && <p className="data-note">{data.warnings.join('；')}</p>}
      <p className="data-note">{data.financialSource} · {data.note}</p>
    </div>
  );
}

export function EventsView({ data }: { data: StockEvents }) {
  const [tab, setTab] = useState<'unlocks' | 'earnings' | 'dividends' | 'holders'>(
    data.unlocks.some(item => item.upcoming) ? 'unlocks'
      : data.earningsForecasts.length ? 'earnings'
        : data.dividends.length ? 'dividends' : 'holders',
  );
  return (
    <div className="events-block">
      {!!data.riskFlags.length && (
        <div className="event-risk-flags" role="status">
          <strong>事件风险提醒</strong>
          <ul>{data.riskFlags.map(flag => <li key={flag}>{flag}</li>)}</ul>
        </div>
      )}
      <div className="feedback-periods event-tabs" role="tablist" aria-label="个股事件分类">
        <button type="button" role="tab" aria-selected={tab === 'unlocks'} onClick={() => setTab('unlocks')}>限售解禁 ({data.unlocks.length})</button>
        <button type="button" role="tab" aria-selected={tab === 'earnings'} onClick={() => setTab('earnings')}>业绩预告 ({data.earningsForecasts.length})</button>
        <button type="button" role="tab" aria-selected={tab === 'dividends'} onClick={() => setTab('dividends')}>分红派息 ({data.dividends.length})</button>
        <button type="button" role="tab" aria-selected={tab === 'holders'} onClick={() => setTab('holders')}>股东增减持 ({data.shareholderChanges.length})</button>
      </div>

      {tab === 'unlocks' && (
        data.unlocks.length ? (
          <div className="event-list">
            {data.unlocks.map((item, idx) => (
              <article key={`${item.freeDate}-${idx}`} className={item.upcoming ? 'event-item event-upcoming' : 'event-item'}>
                <div><strong>{item.freeDate}</strong><span>{item.upcoming ? '即将解禁' : '已解禁'} · {item.shareType}</span></div>
                <small>占总股本 {rate(item.totalRatioPct, 2)} · 解禁市值约 {compactAmount(item.marketCap)}</small>
              </article>
            ))}
          </div>
        ) : <p className="data-note">近期无限售解禁记录。</p>
      )}

      {tab === 'earnings' && (
        data.earningsForecasts.length ? (
          <div className="event-list">
            {data.earningsForecasts.map((item, idx) => (
              <article key={`${item.noticeDate}-${idx}`} className="event-item">
                <div><strong>{item.predictType}</strong><span>公告 {item.noticeDate || '—'} · 报告期 {item.reportDate || '—'}</span></div>
                {(item.ampLower !== null || item.ampUpper !== null) && (
                  <small>预计变动幅度：{percent(item.ampLower)} ～ {percent(item.ampUpper)}</small>
                )}
                {item.content && <p>{item.content}</p>}
              </article>
            ))}
          </div>
        ) : <p className="data-note">近期无业绩预告披露。</p>
      )}

      {tab === 'dividends' && (
        data.dividends.length ? (
          <div className="event-list">
            {data.dividends.map((item, idx) => (
              <article key={`${item.reportDate}-${idx}`} className="event-item">
                <div><strong>{item.planProfile}</strong><span>报告期 {item.reportDate || '—'}</span></div>
                <small>除权除息日 {item.exDividendDate || '待定'} · 预案公告 {item.planNoticeDate || '—'}</small>
              </article>
            ))}
          </div>
        ) : <p className="data-note">近期无分红派息记录。</p>
      )}

      {tab === 'holders' && (
        data.shareholderChanges.length ? (
          <div className="event-list">
            {data.shareholderChanges.map((item, idx) => (
              <article key={`${item.holderName}-${item.endDate}-${idx}`} className="event-item">
                <div><strong>{item.direction} · {item.holderName}</strong><span>截止 {item.endDate || '—'}</span></div>
                <small>占总股本 {rate(item.totalRatioPct)} · 公告 {item.noticeDate || '—'}</small>
              </article>
            ))}
          </div>
        ) : <p className="data-note">近期无重要股东增减持披露。</p>
      )}

      {!!data.warnings.length && <p className="data-note">{data.warnings.join('；')}</p>}
      <p className="data-note">{data.source} · 读取于 {timestamp(data.asOf)}；仅展示已披露公开事件，不代表未来兑现。</p>
    </div>
  );
}

function Detail({ code, close }: { code: string; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const profile = useResearch<StockProfile>(`/api/research/stock?code=${code}`);
  const series = useResearch<StockSeries>(`/api/research/stock?code=${code}&part=history`);
  const fundamentals = useResearch<StockFundamentals>(`/api/research/stock?code=${code}&part=fundamentals`);
  const events = useResearch<StockEvents>(`/api/research/stock?code=${code}&part=events`);
  const news = useResearch<StockNews>(`/api/research/stock?code=${code}&part=news`);
  useEffect(() => {
    const element = dialog.current;
    const prior = document.activeElement;
    if (element && !element.open) element.showModal();
    return () => {
      if (element?.open) element.close();
      if (prior instanceof HTMLElement) prior.focus();
    };
  }, []);
  return <dialog ref={dialog} className="stock-detail-dialog" onCancel={event => { event.preventDefault(); close(); }} onMouseDown={event => { if (event.target === event.currentTarget) close(); }} aria-labelledby="stock-detail-title">
    <div className="stock-detail-inner" onMouseDown={event => event.stopPropagation()}><header className="research-heading"><div><p className="eyebrow">个股研究</p><h2 id="stock-detail-title">{profile.data?.stock.name || code} <small>{code}</small></h2></div><button className="refresh-button" onClick={close} autoFocus>关闭</button></header>
      <ResearchError error={profile.error} retry={profile.refresh} />
      {profile.data?.quote && <div className="research-metrics"><strong>{profile.data.quote.close.toFixed(2)}</strong><strong className={tone(profile.data.quote.pctChg)}>{percent(profile.data.quote.pctChg)}</strong><span>{profile.data.stock.industry || '行业待补'} · 行情 {shortTradeDate(profile.data.quote.tradeDate)} · {profile.data.quote.source}</span></div>}
      <section><h3>走势、均线与策略标记</h3><ResearchError error={series.error} retry={series.refresh} />{series.data ? <><CandleChart rows={series.data.rows} selections={profile.data?.selections} /><p className="data-note">{series.data.source} · 读取于 {timestamp(series.data.asOf)}{series.data.warning && ` · ${series.data.warning}`}</p></> : !series.error && <p className="concept-ai-state">正在按需读取日线…</p>}</section>
      <section><h3>财务指标与近三年估值分位</h3><ResearchError error={fundamentals.error} retry={fundamentals.refresh} />{fundamentals.data ? <FundamentalsView data={fundamentals.data} /> : !fundamentals.error && <p className="concept-ai-state">正在读取季报财务与历史估值分位…</p>}</section>
      <section><h3>事件风险日历（解禁 / 业绩预告 / 分红 / 增减持）</h3><ResearchError error={events.error} retry={events.refresh} />{events.data ? <EventsView data={events.data} /> : !events.error && <p className="concept-ai-state">正在读取公开事件披露…</p>}</section>
      <section><h3>关联概念</h3><p className="data-note">{profile.data?.conceptScope}</p><div className="research-chips">{profile.data?.concepts.map(item => <span key={item.code}>{item.name}<small>{timestamp(item.asOf)} · {item.source}</small></span>)}</div>{profile.data && !profile.data.concepts.length && <p>暂未采集到可靠的概念关联，不据名称推断。</p>}</section>
      <section><h3>哪些策略曾选中过它</h3>{profile.data?.selections.length ? <div className="research-records">{profile.data.selections.map((item, index) => <article key={`${item.date}-${item.strategy}-${index}`}><strong>{item.date} · {item.strategy}</strong><p>{item.reason}</p></article>)}</div> : <p>已保存的策略记录中暂无该股票。</p>}</section>
      <section><h3>相关新闻</h3><ResearchError error={news.error} retry={news.refresh} />{news.data?.items.map(item => { const safeUrl = safeHttpUrl(item.url)?.href; return <article className="research-news" key={item.id}>{safeUrl ? <a href={safeUrl} target="_blank" rel="noopener noreferrer">{item.title}</a> : <strong>{item.title}</strong>}<small>{item.source} · {timestamp(item.publishedAt)}</small><p>{item.excerpt}</p></article>; })}{news.data && !news.data.items.length && <p>暂未检索到近期匹配报道。</p>}{!news.data && !news.error && <p>正在读取新闻，其他资料可先查看…</p>}</section>
    </div>
  </dialog>;
}

export function StockDetailProvider({ children }: { children: ReactNode }) {
  const [code, setCode] = useState<string | null>(null);
  return <StockContext.Provider value={setCode}>{children}{code && <Detail key={code} code={code} close={() => setCode(null)} />}</StockContext.Provider>;
}
