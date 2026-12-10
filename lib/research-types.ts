import type { Quote, StockBasic, WatchlistStock, SectorBoard } from './types';
import type { FeedbackSummary, ForecastOutcome } from './forecast-history-types';

export type ResearchJob = { key: string; name: string; status: 'idle' | 'running' | 'succeeded' | 'failed';
  error?: string | null; startedAt?: string; finishedAt?: string; progress: { done?: number; total?: number; stage?: string } };
export type Operations = {
  sources: { key: string; name: string; state: string; updatedAt: string | null; tradeDate: string | null; error: string | null }[];
  jobs: ResearchJob[];
  aiRuns: { provider: string; model: string; promptVersion?: string | null; status: string; stage?: string; error?: string; finishedAt?: string }[];
  aiUsage: { runsToday: number; requestsToday: number; failedToday: number; note: string };
  nextRulesAt: string | null; researchSchedule: string; asOf: string;
};
export type StockProfile = { stock: StockBasic; quote: Quote | null; conceptScope: string;
  concepts: { code: string; name: string; asOf: string; source: string }[];
  selections: { date: string; publishedAt: string; strategy: string; reason: string; score: number | null }[] };
export type Candle = { date: string; open: number | null; close: number; high: number | null; low: number | null; vol: number | null; amount: number | null };
export type StockSeries = { rows: Candle[]; asOf: string; adjustment: string; source: string; warning: string | null };
export type StockNews = { asOf: string; items: { id: string; title: string; url: string; excerpt: string; publishedAt: string; source: string }[] };
export type ValuationBand = {
  current: number | null; percentile: number | null; min: number | null; median: number | null; max: number | null; sampleCount: number;
};
export type FinancialPeriod = {
  reportDate: string; reportName: string; revenue: number | null; revenueYoy: number | null;
  netProfit: number | null; netProfitYoy: number | null; deductNetProfit: number | null; deductNetProfitYoy: number | null;
  roe: number | null; grossMargin: number | null; netMargin: number | null; debtRatio: number | null;
  eps: number | null; bps: number | null; ocfPerShare: number | null;
};
export type StockFundamentals = {
  code: string; tsCode: string; asOf: string; financialSource: string; periods: FinancialPeriod[];
  valuation: {
    asOf: string | null; startDate: string | null; endDate: string | null; sampleDays: number;
    peTtm: ValuationBand; pb: ValuationBand; psTtm: number | null; pcfTtm: number | null;
    dividendYield: number | null; source: string;
  };
  warnings: string[]; note: string;
};
export type EarningsForecastEvent = {
  reportDate: string | null; noticeDate: string | null; predictType: string;
  ampLower: number | null; ampUpper: number | null; content: string;
};
export type DividendEvent = {
  reportDate: string | null; planNoticeDate: string | null; exDividendDate: string | null;
  pretaxBonusPer10: number | null; planProfile: string;
};
export type UnlockEvent = {
  freeDate: string; shareType: string; freeShares: number | null; marketCap: number | null;
  totalRatioPct: number | null; upcoming: boolean;
};
export type ShareholderChangeEvent = {
  holderName: string; direction: string; changeShares: number | null; totalRatioPct: number | null;
  endDate: string | null; noticeDate: string | null;
};
export type StockEvents = {
  code: string; asOf: string; source: string; riskFlags: string[];
  earningsForecasts: EarningsForecastEvent[]; dividends: DividendEvent[];
  unlocks: UnlockEvent[]; shareholderChanges: ShareholderChangeEvent[];
  warnings: string[];
};
export type RotationItem = { code: string; name: string; asOf: string; returns: Record<string, number>;
  ranks: Record<string, number>; rankChanges: Record<string, number>; path: { date: string; close: number }[];
  snapshot?: { breadth: number; amount: number | null; pctChg: number } };
export type Rotation = { items: RotationItem[]; coveredCount: number; totalCount: number; asOf: string | null; updatedAt: string | null; snapshotAsOf?: string;
  sourceProvider?: 'ths' | 'eastmoney'; scope?: string };
export type ScorecardMetrics = FeedbackSummary & {
  medianReturnPct?: number | null; bestReturnPct?: number | null; worstReturnPct?: number | null;
  avgWinPct?: number | null; avgLossPct?: number | null; winLossRatio?: number | null;
};
export type SelectionFamily = 'rule' | 'ai' | 'consensus' | 'custom' | 'other';
export type SelectionSummaryRow = ScorecardMetrics & { key: string; name: string; days: number; family?: SelectionFamily };
export type SelectionCohort = ScorecardMetrics & { family: SelectionFamily; label: string; strategyCount: number; days: number };
export type SelectionHistory = { sessions: number; page: number; pageSize: number; total: number; asOf: string;
  summaries: SelectionSummaryRow[];
  cohorts?: Record<'rule' | 'ai' | 'consensus' | 'custom', SelectionCohort>;
  pairedComparison?: { sharedDays: number; sharedRunDates: string[]; rule: ScorecardMetrics; ai: ScorecardMetrics };
  entries: { id: number; runDate: string; strategyKey: string; family?: SelectionFamily; name: string; publishedAt: string; origin: 'first_success' | 'retained_cache';
    picks: { code: string; name: string; reason: string; outcome: Partial<ForecastOutcome> & { status: string; note: string } }[] }[] };
export type ScreenerBoard = '主板' | '创业板' | '科创板' | '北交所';
export type ScreenerSortField =
  | 'amount' | 'pctChg' | 'close' | 'turnoverRate' | 'volumeRatio'
  | 'peTtm' | 'pb' | 'totalMv' | 'change5d' | 'change10d' | 'change20d' | 'change60d' | 'mainNetInflow';
export type ScreenerFilters = {
  query?: string;
  boards?: ScreenerBoard[];
  excludeSt?: boolean;
  minPrice?: number | null; maxPrice?: number | null;
  minPctChg?: number | null; maxPctChg?: number | null;
  minChange5d?: number | null; maxChange5d?: number | null;
  minChange20d?: number | null; maxChange20d?: number | null;
  minChange60d?: number | null; maxChange60d?: number | null;
  minAmountYi?: number | null; maxAmountYi?: number | null;
  minTurnoverRate?: number | null; maxTurnoverRate?: number | null;
  minVolumeRatio?: number | null; maxVolumeRatio?: number | null;
  minPeTtm?: number | null; maxPeTtm?: number | null;
  minPb?: number | null; maxPb?: number | null;
  minTotalMvYi?: number | null; maxTotalMvYi?: number | null;
  minMainNetInflowWan?: number | null; maxMainNetInflowWan?: number | null;
  sortBy?: ScreenerSortField;
  sortDir?: 'asc' | 'desc';
  limit?: number;
  force?: boolean;
};
export type ScreenerItem = {
  tsCode: string; symbol: string; name: string; market: string | null; exchange: string | null;
  tradeDate: string | null; close: number | null; pctChg: number | null;
  change5d: number | null; change10d: number | null; change20d: number | null; change60d: number | null;
  amount: number | null; turnoverRate: number | null; volumeRatio: number | null;
  peTtm: number | null; pb: number | null; totalMv: number | null; floatMv: number | null;
  mainNetInflow: number | null;
};
export type ScreenerResult = {
  tradeDate: string | null; source: string; asOf: string; universeCount: number; matchedCount: number;
  items: ScreenerItem[]; availableMetrics: Record<string, boolean>; warnings: string[];
};
export type CustomStrategyPreset = {
  id: number; name: string; description: string; filters: ScreenerFilters;
  sortBy: ScreenerSortField; sortDir: 'asc' | 'desc'; pickLimit: number;
  createdAt: string; updatedAt: string;
};
export type StarterTemplate = {
  id: string; name: string; description: string; filters: ScreenerFilters;
  sortBy: ScreenerSortField; sortDir: 'asc' | 'desc'; pickLimit: number;
};
export type ScreenerPresetList = { presets: CustomStrategyPreset[]; templates: StarterTemplate[]; asOf: string };
export type ScreenerPresetRunResult = ScreenerResult & {
  preset: CustomStrategyPreset; recorded: boolean; strategyKey: string; recordNote: string | null;
};
export type ComparisonWinner = { code: string; name: string; returnPct: number; entryPrice: number; exitPrice: number; url: string; checkedAt: string };
export type ConceptComparison = { reportId: number; days: number; status: string; strongest: ComparisonWinner | null;
  conceptProvider?: 'ths' | 'eastmoney' | null;
  leaders: ComparisonWinner[]; coveredCount: number; totalCount: number; scope: string; universeAsOf: string | null;
  entryDate: string | null; exitDate: string | null; fullCoverage?: boolean; averageSelectedReturn: number | null; selectedCount?: number;
  waitingCount?: number; missingCount?: number; staleCount?: number; lastCheckedAt?: string | null; message?: string | null;
  selected: { code: string; name: string; rank: number; returnPct: number; gapPct: number }[] };
export type DailyDigestData = { asOf: string; quoteDate: string | null; watchMovers: WatchlistStock[];
  market: { tradeDate: string; updatedAt: string; snapshot: { breadth: number; turnover: number }; warnings: string[] } | null;
  strongBoards: SectorBoard[]; sectorAsOf: string | null; sectorTradeDate: string | null;
  recentSelections: (Omit<SelectionHistory['entries'][number], 'picks'> & { picks: { code: string; name: string }[] })[];
  forecastSummaries: Record<'15' | '30', FeedbackSummary>; note: string };
