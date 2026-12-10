'use client';

import { useEffect, useState } from 'react';
import { compactAmount, decimal, percent, shortTradeDate, tone } from '@/lib/format';
import { errorMessage, jsonFetch } from '@/lib/client-api';
import type {
  CustomStrategyPreset, ScreenerBoard, ScreenerFilters, ScreenerPresetList,
  ScreenerPresetRunResult, ScreenerResult, ScreenerSortField, StarterTemplate,
} from '@/lib/research-types';
import { StockLink } from './stock-detail';
import { ResearchError } from './research-common';

const ALL_BOARDS: ScreenerBoard[] = ['主板', '创业板', '科创板', '北交所'];

const SORT_OPTIONS: Array<[ScreenerSortField, string]> = [
  ['amount', '成交额'],
  ['pctChg', '当日涨跌幅'],
  ['change5d', '5日涨跌幅'],
  ['change20d', '20日涨跌幅'],
  ['change60d', '60日涨跌幅'],
  ['mainNetInflow', '主力净流入'],
  ['turnoverRate', '换手率'],
  ['volumeRatio', '量比'],
  ['peTtm', '市盈率 PE-TTM'],
  ['pb', '市净率 PB'],
  ['totalMv', '总市值'],
  ['close', '最新价'],
];

type NumericFieldKey =
  | 'minPrice' | 'maxPrice' | 'minPctChg' | 'maxPctChg'
  | 'minChange5d' | 'maxChange5d' | 'minChange20d' | 'maxChange20d'
  | 'minChange60d' | 'maxChange60d' | 'minAmountYi' | 'maxAmountYi'
  | 'minTurnoverRate' | 'maxTurnoverRate' | 'minVolumeRatio' | 'maxVolumeRatio'
  | 'minPeTtm' | 'maxPeTtm' | 'minPb' | 'maxPb'
  | 'minTotalMvYi' | 'maxTotalMvYi' | 'minMainNetInflowWan' | 'maxMainNetInflowWan';

const FILTER_ROWS: Array<{ label: string; minKey: NumericFieldKey; maxKey: NumericFieldKey; unit?: string }> = [
  { label: '成交额', minKey: 'minAmountYi', maxKey: 'maxAmountYi', unit: '亿元' },
  { label: '总市值', minKey: 'minTotalMvYi', maxKey: 'maxTotalMvYi', unit: '亿元' },
  { label: '市盈率(TTM)', minKey: 'minPeTtm', maxKey: 'maxPeTtm' },
  { label: '市净率(PB)', minKey: 'minPb', maxKey: 'maxPb' },
  { label: '当日涨跌幅', minKey: 'minPctChg', maxKey: 'maxPctChg', unit: '%' },
  { label: '5日涨跌幅', minKey: 'minChange5d', maxKey: 'maxChange5d', unit: '%' },
  { label: '20日涨跌幅', minKey: 'minChange20d', maxKey: 'maxChange20d', unit: '%' },
  { label: '60日涨跌幅', minKey: 'minChange60d', maxKey: 'maxChange60d', unit: '%' },
  { label: '换手率', minKey: 'minTurnoverRate', maxKey: 'maxTurnoverRate', unit: '%' },
  { label: '量比', minKey: 'minVolumeRatio', maxKey: 'maxVolumeRatio' },
  { label: '主力净流入', minKey: 'minMainNetInflowWan', maxKey: 'maxMainNetInflowWan', unit: '万元' },
  { label: '最新价', minKey: 'minPrice', maxKey: 'maxPrice', unit: '元' },
];

function defaultFilters(): ScreenerFilters {
  return {
    query: '',
    boards: ['主板', '创业板', '科创板'],
    excludeSt: true,
    minAmountYi: 2,
    sortBy: 'amount',
    sortDir: 'desc',
    limit: 50,
  };
}

function parseOptionalNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

export function ScreenerResultTable({
  result,
  watchCodes,
  addingCode,
  onAddWatch,
}: {
  result: ScreenerResult;
  watchCodes?: Set<string>;
  addingCode?: string | null;
  onAddWatch?: (tsCode: string, name: string) => void;
}) {
  return (
    <div className="screener-results">
      <div className="screener-result-meta">
        <strong>命中 {result.matchedCount} 只</strong>
        <span>
          全市场样本 {result.universeCount} 只 · 行情 {shortTradeDate(result.tradeDate)} · {result.source}
          {result.matchedCount > result.items.length ? ` · 当前展示前 ${result.items.length} 只` : ''}
        </span>
      </div>
      {!!result.warnings.length && <p className="research-error" role="status">{result.warnings.join('；')}</p>}
      {result.items.length ? (
        <div className="research-table-wrap" role="region" aria-label="全市场筛选结果，可横向滚动" tabIndex={0}>
          <table className="research-table compact-table">
            <thead>
              <tr>
                <th>股票 / 板块</th>
                <th>最新价 / 当日</th>
                <th>5日 / 20日 / 60日</th>
                <th>成交额 / 换手 / 量比</th>
                <th>PE(TTM) / PB</th>
                <th>总市值</th>
                <th>主力净流入</th>
                {onAddWatch && <th>自选</th>}
              </tr>
            </thead>
            <tbody>
              {result.items.map(item => {
                const inWatch = watchCodes?.has(item.tsCode);
                return (
                  <tr key={item.tsCode}>
                    <th>
                      <StockLink code={item.symbol}>{item.name}</StockLink>
                      <small>{item.tsCode} · {item.market || 'A股'}</small>
                    </th>
                    <td>
                      {decimal(item.close)}
                      <small className={tone(item.pctChg)}>{percent(item.pctChg)}</small>
                    </td>
                    <td>
                      <span className={tone(item.change5d)}>{percent(item.change5d)}</span>
                      {' / '}
                      <span className={tone(item.change20d)}>{percent(item.change20d)}</span>
                      {' / '}
                      <span className={tone(item.change60d)}>{percent(item.change60d)}</span>
                    </td>
                    <td>
                      {compactAmount(item.amount)}
                      <small>换手 {item.turnoverRate !== null ? `${item.turnoverRate.toFixed(2)}%` : '—'} · 量比 {decimal(item.volumeRatio)}</small>
                    </td>
                    <td>{decimal(item.peTtm)} / {decimal(item.pb)}</td>
                    <td>{compactAmount(item.totalMv)}</td>
                    <td className={tone(item.mainNetInflow)}>{compactAmount(item.mainNetInflow, true)}</td>
                    {onAddWatch && (
                      <td>
                        <button
                          type="button"
                          className="refresh-button screener-watch-btn"
                          disabled={Boolean(inWatch) || addingCode === item.tsCode}
                          onClick={() => onAddWatch(item.tsCode, item.name)}
                        >
                          {inWatch ? '已在自选' : addingCode === item.tsCode ? '添加中…' : '+ 自选'}
                        </button>
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="concept-ai-state">当前条件下没有匹配股票，可适当放宽筛选区间后重试。</p>
      )}
    </div>
  );
}

export function ScreenerPanel({
  watchCodes,
  onAddWatch,
}: {
  watchCodes?: Set<string>;
  onAddWatch?: (tsCode: string, name: string) => Promise<void>;
}) {
  const [filters, setFilters] = useState<ScreenerFilters>(defaultFilters);
  const [presets, setPresets] = useState<CustomStrategyPreset[]>([]);
  const [templates, setTemplates] = useState<StarterTemplate[]>([]);
  const [result, setResult] = useState<ScreenerResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [addingCode, setAddingCode] = useState<string | null>(null);

  const [saveOpen, setSaveOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [presetName, setPresetName] = useState('');
  const [presetDesc, setPresetDesc] = useState('');
  const [pickLimit, setPickLimit] = useState(8);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let active = true;
    void jsonFetch<ScreenerPresetList>('/api/screener/presets')
      .then(data => {
        if (!active) return;
        setPresets(data.presets);
        setTemplates(data.templates);
      })
      .catch(cause => {
        if (active) setError(errorMessage(cause, '读取自建策略失败'));
      });
    return () => { active = false; };
  }, []);

  async function executeScreen(nextFilters: ScreenerFilters = filters, force = false) {
    setLoading(true);
    setError(null);
    setNotice(null);
    try {
      const data = await jsonFetch<ScreenerResult>('/api/screener/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...nextFilters, force }),
      });
      setResult(data);
    } catch (cause) {
      setError(errorMessage(cause, '全市场筛选失败'));
    } finally {
      setLoading(false);
    }
  }

  function applyTemplate(tpl: StarterTemplate | CustomStrategyPreset) {
    const next: ScreenerFilters = {
      ...tpl.filters,
      sortBy: tpl.sortBy,
      sortDir: tpl.sortDir,
      limit: 50,
    };
    setFilters(next);
    if ('createdAt' in tpl) {
      setEditingId(tpl.id);
      setPresetName(tpl.name);
      setPresetDesc(tpl.description);
      setPickLimit(tpl.pickLimit);
    } else {
      setEditingId(null);
      setPresetName(tpl.name);
      setPresetDesc(tpl.description);
      setPickLimit(tpl.pickLimit);
    }
    void executeScreen(next);
  }

  async function saveCustomStrategy() {
    if (!presetName.trim()) {
      setError('请填写自定义策略名称');
      return;
    }
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const data = await jsonFetch<{ preset: CustomStrategyPreset } & ScreenerPresetList>('/api/screener/presets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          id: editingId,
          name: presetName.trim(),
          description: presetDesc.trim(),
          filters,
          sortBy: filters.sortBy || 'amount',
          sortDir: filters.sortDir || 'desc',
          pickLimit,
        }),
      });
      setPresets(data.presets);
      setEditingId(data.preset.id);
      setSaveOpen(false);
      setNotice(`已保存自建策略“${data.preset.name}”，可随时一键运行并记入历史成绩单。`);
    } catch (cause) {
      setError(errorMessage(cause, '保存自建策略失败'));
    } finally {
      setSaving(false);
    }
  }

  async function removePreset(preset: CustomStrategyPreset) {
    setError(null);
    setNotice(null);
    try {
      const data = await jsonFetch<ScreenerPresetList>(`/api/screener/presets?id=${preset.id}`, { method: 'DELETE' });
      setPresets(data.presets);
      if (editingId === preset.id) setEditingId(null);
      setNotice(`已删除自建策略“${preset.name}”。`);
    } catch (cause) {
      setError(errorMessage(cause, '删除自建策略失败'));
    }
  }

  async function runSavedPreset(preset: CustomStrategyPreset, record: boolean) {
    setLoading(true);
    setError(null);
    setNotice(null);
    try {
      const data = await jsonFetch<ScreenerPresetRunResult>(
        `/api/screener/presets/run?id=${preset.id}&record=${record ? 'true' : 'false'}`,
        { method: 'POST' },
      );
      setFilters({ ...preset.filters, sortBy: preset.sortBy, sortDir: preset.sortDir, limit: 50 });
      setResult(data);
      setNotice(data.recordNote || `已运行自建策略“${preset.name}”，命中 ${data.matchedCount} 只。`);
    } catch (cause) {
      setError(errorMessage(cause, '运行自建策略失败'));
    } finally {
      setLoading(false);
    }
  }

  async function handleAddWatch(tsCode: string, name: string) {
    if (!onAddWatch) return;
    setAddingCode(tsCode);
    try {
      await onAddWatch(tsCode, name);
    } finally {
      setAddingCode(null);
    }
  }

  function toggleBoard(board: ScreenerBoard) {
    setFilters(current => {
      const existing = current.boards ?? [];
      const next = existing.includes(board) ? existing.filter(item => item !== board) : [...existing, board];
      return { ...current, boards: next };
    });
  }

  return (
    <section className="research-panel screener-panel" aria-label="全市场条件筛选与自建策略">
      <header className="research-heading">
        <div>
          <p className="eyebrow">5,500+ 只沪深京 A 股实时快照</p>
          <h2>全市场筛选与自建策略</h2>
          <p>直接按最新价、估值、多周期涨跌幅、量比与主力资金筛选全市场，并将条件保存为自己的每日策略、记入历史成绩单追踪。</p>
        </div>
        <div className="screener-head-actions">
          <button type="button" className="add-button" disabled={loading} onClick={() => void executeScreen(filters, false)}>
            {loading ? '筛选中…' : '开始筛选'}
          </button>
          <button type="button" className="refresh-button" disabled={loading} onClick={() => void executeScreen(filters, true)}>
            刷新快照并筛选
          </button>
        </div>
      </header>

      <ResearchError error={error} retry={() => void executeScreen()} />
      {notice && <p className="screener-notice" role="status">{notice}</p>}

      {!!templates.length && (
        <div className="screener-templates">
          <span>快捷模板：</span>
          {templates.map(tpl => (
            <button key={tpl.id} type="button" className="refresh-button" onClick={() => applyTemplate(tpl)} title={tpl.description}>
              {tpl.name}
            </button>
          ))}
        </div>
      )}

      {!!presets.length && (
        <div className="screener-presets-grid" aria-label="已保存的自建策略">
          {presets.map(preset => (
            <article className="research-card screener-preset-card" key={preset.id}>
              <div>
                <h3>{preset.name}</h3>
                {preset.description && <p>{preset.description}</p>}
                <small>排序：{SORT_OPTIONS.find(opt => opt[0] === preset.sortBy)?.[1] || preset.sortBy}（{preset.sortDir === 'desc' ? '降序' : '升序'}）· 留档前 {preset.pickLimit} 只</small>
              </div>
              <div className="screener-preset-actions">
                <button type="button" className="refresh-button" disabled={loading} onClick={() => void runSavedPreset(preset, false)}>运行</button>
                <button type="button" className="add-button" disabled={loading} onClick={() => void runSavedPreset(preset, true)}>运行并记入成绩单</button>
                <button type="button" className="text-button" onClick={() => applyTemplate(preset)}>载入编辑</button>
                <button type="button" className="text-button" onClick={() => void removePreset(preset)}>删除</button>
              </div>
            </article>
          ))}
        </div>
      )}

      <div className="screener-form">
        <div className="screener-row-top">
          <div className="screener-boards" role="group" aria-label="板块范围">
            {ALL_BOARDS.map(board => (
              <button
                key={board}
                type="button"
                className="board-chip"
                aria-pressed={(filters.boards ?? []).includes(board)}
                onClick={() => toggleBoard(board)}
              >
                {board}
              </button>
            ))}
          </div>
          <label className="screener-checkbox">
            <input type="checkbox" checked={filters.excludeSt !== false} onChange={event => setFilters(current => ({ ...current, excludeSt: event.target.checked }))} />
            剔除 ST / 退市
          </label>
          <input
            className="screener-search"
            placeholder="代码或名称关键词"
            aria-label="筛选代码或名称"
            value={filters.query ?? ''}
            onChange={event => setFilters(current => ({ ...current, query: event.target.value }))}
          />
        </div>

        <div className="screener-grid">
          {FILTER_ROWS.map(row => (
            <div className="screener-field" key={row.minKey}>
              <span>{row.label}{row.unit ? <small>（{row.unit}）</small> : null}</span>
              <div>
                <input
                  type="number"
                  step="any"
                  placeholder="下限"
                  aria-label={`${row.label}下限`}
                  value={filters[row.minKey] ?? ''}
                  onChange={event => setFilters(current => ({ ...current, [row.minKey]: parseOptionalNumber(event.target.value) }))}
                />
                <em>～</em>
                <input
                  type="number"
                  step="any"
                  placeholder="上限"
                  aria-label={`${row.label}上限`}
                  value={filters[row.maxKey] ?? ''}
                  onChange={event => setFilters(current => ({ ...current, [row.maxKey]: parseOptionalNumber(event.target.value) }))}
                />
              </div>
            </div>
          ))}
        </div>

        <div className="screener-controls">
          <label>
            排序字段
            <select value={filters.sortBy ?? 'amount'} onChange={event => setFilters(current => ({ ...current, sortBy: event.target.value as ScreenerSortField }))}>
              {SORT_OPTIONS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <label>
            方向
            <select value={filters.sortDir ?? 'desc'} onChange={event => setFilters(current => ({ ...current, sortDir: event.target.value as 'asc' | 'desc' }))}>
              <option value="desc">从高到低</option>
              <option value="asc">从低到高</option>
            </select>
          </label>
          <label>
            展示数量
            <select value={filters.limit ?? 50} onChange={event => setFilters(current => ({ ...current, limit: Number(event.target.value) }))}>
              <option value={20}>前 20 只</option>
              <option value={50}>前 50 只</option>
              <option value={100}>前 100 只</option>
            </select>
          </label>
          <button type="button" className="refresh-button" onClick={() => { setFilters(defaultFilters()); setEditingId(null); }}>重置条件</button>
          <button type="button" className="refresh-button" onClick={() => setSaveOpen(value => !value)}>
            {saveOpen ? '收起保存框' : editingId ? '更新自建策略' : '保存为自建策略'}
          </button>
        </div>

        {saveOpen && (
          <div className="screener-save-box">
            <input placeholder="策略名称（如：低估成长放量）" value={presetName} onChange={event => setPresetName(event.target.value)} maxLength={40} />
            <input placeholder="简短说明（选填）" value={presetDesc} onChange={event => setPresetDesc(event.target.value)} maxLength={240} />
            <label>
              记入成绩单只数
              <input type="number" min={1} max={10} value={pickLimit} onChange={event => setPickLimit(Math.max(1, Math.min(10, Number(event.target.value) || 8)))} />
            </label>
            <button type="button" className="add-button" disabled={saving} onClick={() => void saveCustomStrategy()}>
              {saving ? '保存中…' : editingId ? '保存修改' : '确认保存'}
            </button>
            {editingId && <button type="button" className="text-button" onClick={() => { setEditingId(null); setPresetName(''); }}>另存为新策略</button>}
          </div>
        )}
      </div>

      {result ? (
        <ScreenerResultTable
          result={result}
          watchCodes={watchCodes}
          addingCode={addingCode}
          onAddWatch={onAddWatch ? (tsCode, name) => void handleAddWatch(tsCode, name) : undefined}
        />
      ) : (
        <p className="concept-ai-state">选择上方快捷模板或自定义条件后点击“开始筛选”，实时检索全市场 5,500+ 只股票（不调用付费 AI）。</p>
      )}
      <p className="data-note">缺失指标的股票不会以 0 填补，设置该指标阈值时自动排除；记入历史成绩单后按发布后首个交易日开盘跟踪 5/10/20 个交易日真实表现。</p>
    </section>
  );
}
