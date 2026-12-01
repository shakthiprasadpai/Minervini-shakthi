import React, { useState, useEffect, lazy, Suspense } from 'react';
import { motion, AnimatePresence } from 'motion/react';
import { Navbar, AppNavTab } from './components/Navbar';
import { GlobalNotificationToast } from './components/GlobalNotificationToast';
import { QuickScanner } from './components/QuickScanner';
import { requestBacktest } from './utils/backtestRequest';
import type { StageView } from './utils/stageScan';
import { runtimeConfig } from './config/runtime';
import { MOCK_STOCKS } from './data/mockStocks';
import { MinerviniTradeSetup } from './types';
import { formatCurrency, formatVolume, getCurrencySymbol, calculateBreakoutProbability } from './utils/sepaCalculator';
import { TrendingUp, ShieldCheck, Target, Droplets, ArrowUpRight, Flame, BarChart3, Calculator, Sparkles, Gem } from 'lucide-react';
import { LiveMarketStatus } from './components/LiveMarketStatus';
import { TradingDashboard } from './components/TradingDashboard';

// Tab-only views are code-split so the first load doesn't ship the whole app.
const HermesDashboard = lazy(() => import('./components/HermesDashboard').then(m => ({ default: m.HermesDashboard })));
const ScreenerTable = lazy(() => import('./components/ScreenerTable').then(m => ({ default: m.ScreenerTable })));
const VcpChart = lazy(() => import('./components/VcpChart').then(m => ({ default: m.VcpChart })));
const TrendTemplateChecklist = lazy(() => import('./components/TrendTemplateChecklist').then(m => ({ default: m.TrendTemplateChecklist })));
const TradePlanCard = lazy(() => import('./components/TradePlanCard').then(m => ({ default: m.TradePlanCard })));
const AiMinerviniAnalyst = lazy(() => import('./components/AiMinerviniAnalyst').then(m => ({ default: m.AiMinerviniAnalyst })));
const CustomTickerScanner = lazy(() => import('./components/CustomTickerScanner').then(m => ({ default: m.CustomTickerScanner })));
const EducationalGuide = lazy(() => import('./components/EducationalGuide').then(m => ({ default: m.EducationalGuide })));
const GoogleSheetsIntegration = lazy(() => import('./components/GoogleSheetsIntegration').then(m => ({ default: m.GoogleSheetsIntegration })));
const MarketSentimentRibbon = lazy(() => import('./components/MarketSentimentRibbon').then(m => ({ default: m.MarketSentimentRibbon })));
const PriceAlertSystem = lazy(() => import('./components/PriceAlertSystem').then(m => ({ default: m.PriceAlertSystem })));
const MyPortfolio = lazy(() => import('./components/MyPortfolio').then(m => ({ default: m.MyPortfolio })));
const EarningsCalendar = lazy(() => import('./components/EarningsCalendar').then(m => ({ default: m.EarningsCalendar })));
const MinerviniVideoMasterclass = lazy(() => import('./components/MinerviniVideoMasterclass').then(m => ({ default: m.MinerviniVideoMasterclass })));
const TickerNewsGrounding = lazy(() => import('./components/TickerNewsGrounding').then(m => ({ default: m.TickerNewsGrounding })));
const ObsidianIntegration = lazy(() => import('./components/ObsidianIntegration').then(m => ({ default: m.ObsidianIntegration })));
const PocketPivotScanner = lazy(() => import('./components/PocketPivotScanner').then(m => ({ default: m.PocketPivotScanner })));
const VcpPatternScanner = lazy(() => import('./components/VcpPatternScanner').then(m => ({ default: m.VcpPatternScanner })));
const TradeJournal = lazy(() => import('./components/TradeJournal').then(m => ({ default: m.TradeJournal })));
const BigMoneyTracker = lazy(() => import('./components/BigMoneyTracker').then(m => ({ default: m.BigMoneyTracker })));
const HistoricalBacktestPanel = lazy(() => import('./components/HistoricalBacktestPanel').then(m => ({ default: m.HistoricalBacktestPanel })));
const BreakoutProbabilityEngine = lazy(() => import('./components/BreakoutProbabilityEngine').then(m => ({ default: m.BreakoutProbabilityEngine })));
const SectorStrengthView = lazy(() => import('./components/SectorStrengthView').then(m => ({ default: m.SectorStrengthView })));
const PatternVisualsLibrary = lazy(() => import('./components/PatternVisualsLibrary').then(m => ({ default: m.PatternVisualsLibrary })));
const ExportTradeData = lazy(() => import('./components/ExportTradeData').then(m => ({ default: m.ExportTradeData })));
const StageScanner = lazy(() => import('./components/StageScanner').then(m => ({ default: m.StageScanner })));

const TabFallback = () => (
  <div className="py-24 text-center text-xs uppercase tracking-widest text-slate-500">Loading…</div>
);

const EMPTY_STOCK: MinerviniTradeSetup = {
  ticker: '—', name: 'No market data loaded', exchange: 'NSE', sector: '—', industry: '—',
  currentPrice: 0, changePercent: 0, sma50: 0, sma150: 0, sma200: 0, sma200_1mo_ago: 0,
  high52w: 0, low52w: 0, rsRating: 0, patternType: 'Pivot Pullback', vcpStage: 'Breakout Pending',
  trendScore: 0, avgVolume20d: 0, pivotVolume: 0, volumeDryUpPercent: 0, isTightVolume: false,
  pivotPrice: 0, buyZoneMax: 0, stopLossPrice: 0, stopLossPercent: 0, target1Price: 0,
  target1Percent: 0, target2Price: 0, target2Percent: 0, riskRewardRatio: 0, contractions: [],
  priceHistory: [], sepaNotes: 'Connect XTS market data to load the live screener.'
};

export default function App() {
  const [stocksList, setStocksList] = useState<MinerviniTradeSetup[]>(runtimeConfig.demoMode ? MOCK_STOCKS : []);
  const [selectedStock, setSelectedStock] = useState<MinerviniTradeSetup | null>(runtimeConfig.demoMode ? MOCK_STOCKS[0] : null);
  const [marketDataStatus, setMarketDataStatus] = useState<'LOADING' | 'LIVE' | 'UNAVAILABLE'>('LOADING');
  const [realtimeStatus, setRealtimeStatus] = useState<any>(null);
  // The screener needs the 5paisa sign-in, so it is read again the moment a sign-in appears.
  const signedIn = Boolean(realtimeStatus?.auth?.hasToken);
  const [activeTab, setActiveTab] = useState<AppNavTab>('dashboard');
  const [stageView, setStageView] = useState<StageView>('STAGE_2');
  const [quickOpen, setQuickOpen] = useState(false);
  const openStageScan = (view: StageView) => { setStageView(view); setActiveTab('stage_scan'); };
  const [isObsidian, setIsObsidian] = useState<boolean>(true); // Default to Obsidian Dark theme for luxury feel

  useEffect(() => {
    const controller = new AbortController();
    const loadLiveScreener = async () => {
      try {
        const response = await fetch(`${runtimeConfig.apiBaseUrl}/api/screener`, { signal: controller.signal });
        if (!response.ok) throw new Error(await response.text());
        const data = await response.json();
        const live = Array.isArray(data.results) ? data.results : [];
        if (live.length > 0) {
          setStocksList(live);
          setSelectedStock(current =>
            current
              ? live.find((x: MinerviniTradeSetup) => x.ticker === current.ticker && x.exchange === current.exchange) ?? live[0]
              : live[0]
          );
          setMarketDataStatus('LIVE');
        } else {
          setMarketDataStatus('UNAVAILABLE');
        }
      } catch (error) {
        if ((error as Error).name !== 'AbortError') {
          console.error('Live screener unavailable:', error);
          if (!runtimeConfig.demoMode) {
            setStocksList([]);
            setSelectedStock(null);
          }
          setMarketDataStatus('UNAVAILABLE');
        }
      }
    };
    loadLiveScreener();
    return () => controller.abort();
  }, [signedIn]);

  useEffect(() => {
    if (runtimeConfig.demoMode) return;
    const poll = async () => { try { const response = await fetch(`${runtimeConfig.apiBaseUrl}/api/market/realtime-status`); if (response.ok) { const status = await response.json(); setRealtimeStatus(status); setMarketDataStatus(status.connected ? 'LIVE' : 'LOADING'); } } catch { setMarketDataStatus('UNAVAILABLE'); } };
    poll(); const timer = window.setInterval(poll, 5000); return () => window.clearInterval(timer);
  }, [runtimeConfig.apiBaseUrl, runtimeConfig.demoMode]);

  useEffect(() => {
    if (runtimeConfig.demoMode) return;
    const stream = new EventSource(`${runtimeConfig.apiBaseUrl}/api/market/stream`);
    stream.onmessage = event => {
      try {
        const tick = JSON.parse(event.data);
        setStocksList(current => current.map(stock =>
          stock.exchange === tick.exchange && stock.ticker === tick.symbol
            ? (tick.screenerResult ? { ...tick.screenerResult } : { ...stock, currentPrice: tick.price, changePercent: tick.changePercent, pivotVolume: tick.volume })
            : stock
        ));
        setSelectedStock(current =>
          current && current.exchange === tick.exchange && current.ticker === tick.symbol
            ? (tick.screenerResult ? { ...tick.screenerResult } : { ...current, currentPrice: tick.price, changePercent: tick.changePercent, pivotVolume: tick.volume })
            : current
        );
        setMarketDataStatus('LIVE');
      } catch (error) {
        console.error('Invalid realtime market tick:', error);
      }
    };
    stream.onerror = () => {
      // Keep the screener's last known values; the backend reconnects to 5paisa.
    };
    return () => stream.close();
  }, [runtimeConfig.apiBaseUrl, runtimeConfig.demoMode]);

  useEffect(() => {
    if (isObsidian) {
      document.body.classList.add('obsidian-theme');
    } else {
      document.body.classList.remove('obsidian-theme');
    }
  }, [isObsidian]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setQuickOpen(open => !open); }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const totalSetupsCount = stocksList.length;
  const tightVolumeCount = stocksList.filter(s => s.isTightVolume || s.volumeDryUpPercent < -50).length;

  const handleAddStock = (newStock: MinerviniTradeSetup) => {
    // Generate dummy price history if empty
    if (!newStock.priceHistory || newStock.priceHistory.length === 0) {
      newStock.priceHistory = [];
    }
    setStocksList([newStock, ...stocksList]);
    setSelectedStock(newStock);
    setActiveTab('screener');
  };

  const handleImportStocks = (imported: MinerviniTradeSetup[]) => {
    const updated = [...imported, ...stocksList];
    setStocksList(updated);
    if (imported.length > 0) {
      setSelectedStock(imported[0]);
    }
  };

  const currencySymbol = selectedStock ? getCurrencySymbol(selectedStock?.exchange ?? 'NSE') : '₹';

  if (!selectedStock) {
    return (
      <div className="min-h-screen bg-[#080b10] text-white">
        <LiveMarketStatus apiBaseUrl={runtimeConfig.apiBaseUrl} demoMode={runtimeConfig.demoMode} status={realtimeStatus} />
        <main className="max-w-[1600px] mx-auto px-4 sm:px-6 lg:px-8 pt-6 pb-16">
          <TradingDashboard
            apiBaseUrl={runtimeConfig.apiBaseUrl}
            demoMode={runtimeConfig.demoMode}
            stocks={stocksList}
            realtimeStatus={realtimeStatus}
            onSelectStock={(stock) => setSelectedStock(stock)}
            onViewChart={(stock) => { setSelectedStock(stock); setActiveTab('chart'); }}
          />
        </main>
      </div>
    );
  }

  return (
    <div className={`min-h-screen font-sans antialiased selection:bg-[#1a1a1a] selection:text-white pb-16 transition-colors duration-300 ${
      isObsidian ? 'bg-[#0b0d11] text-[#f1f5f9]' : 'bg-[#f9f8f5] text-[#1a1a1a]'
    }`}>
      
      {/* Global Background LocalStorage Pivot Price Checker Toast */}
      <QuickScanner open={quickOpen} stocks={stocksList} onClose={() => setQuickOpen(false)} onPick={(stock) => { setSelectedStock(stock); setActiveTab('chart'); }} />
      <GlobalNotificationToast
        stocks={stocksList}
        onSelectStock={(stock) => setSelectedStock(stock)}
        onNavigateTab={(tab) => setActiveTab(tab)}
      />

      {/* Top Navbar */}
      <Navbar
        activeTab={activeTab}
        realtimeStatus={realtimeStatus}
        setActiveTab={setActiveTab}
        selectedStockTicker={selectedStock?.ticker ?? '—'}
        totalSetupsCount={totalSetupsCount}
        tightVolumeCount={tightVolumeCount}
        isObsidian={isObsidian}
        onToggleObsidian={() => setIsObsidian(!isObsidian)}
        onStageScan={openStageScan}
      />

      <LiveMarketStatus apiBaseUrl={runtimeConfig.apiBaseUrl} demoMode={runtimeConfig.demoMode} status={realtimeStatus} />

      {/* Main Container */}
      <main className="max-w-[1600px] mx-auto px-4 sm:px-6 lg:px-8 pt-6 space-y-6">
        
        {/* Banner Quick Info - Editorial Style */}
        <div className={`relative overflow-hidden rounded-2xl border border-white/10 p-6 sm:p-8 shadow-2xl flex flex-wrap items-center justify-between gap-6 ${isObsidian ? 'bg-gradient-to-br from-[#121722] via-[#0f141d] to-[#0a0e14]' : 'bg-white border-[#e5e4e1]'}`}>
          <div className="absolute -right-24 -top-24 h-64 w-64 rounded-full bg-amber-400/10 blur-3xl pointer-events-none" />
          <div className="space-y-3 max-w-2xl">
            <div className="flex items-center space-x-3">
              <span className="inline-block bg-[#1a1a1a] text-white text-[10px] px-3 py-1 uppercase tracking-[0.2em] font-medium">
                Priority Setup
              </span>
              <span className="text-[10px] uppercase tracking-[0.2em] font-bold text-amber-300/80">
                Mark Minervini SEPA Engine
              </span>
            </div>
            <h1 className="text-2xl sm:text-4xl font-serif font-black text-white tracking-tight leading-tight">
              Stage 2 Trend Continuation & VCP Screener
            </h1>
            <p className="text-sm font-serif italic text-slate-400 leading-relaxed">
              Identifies high-momentum growth stocks in Stage 2 uptrends forming Volatility Contraction Patterns (VCP) with extreme volume dry-ups prior to pivot breakouts.
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3 text-xs">
            <div className="bg-[#f9f8f5] border border-[#e5e4e1] p-3 text-center min-w-[110px]">
              <span className="text-[10px] uppercase tracking-[0.2em] text-[#b5a68d] font-bold block">Selected Stock</span>
              <strong className="text-2xl font-serif italic font-black text-white">{selectedStock.ticker}</strong>
            </div>
            <div className="bg-[#f9f8f5] border border-[#e5e4e1] p-3 text-center min-w-[110px]">
              <span className="text-[10px] uppercase tracking-[0.2em] text-[#b5a68d] font-bold block">Pivot Entry</span>
              <strong className="text-xl font-mono font-bold text-[#1a1a1a]">
                {formatCurrency(selectedStock?.pivotPrice ?? 0, currencySymbol)}
              </strong>
            </div>
            <div className="bg-red-50/50 border border-red-200 p-3 text-center min-w-[110px]">
              <span className="text-[10px] uppercase tracking-[0.2em] text-red-700 font-bold block">Tight Stop</span>
              <strong className="text-xl font-mono font-bold text-red-600">
                {formatCurrency(selectedStock?.stopLossPrice ?? 0, currencySymbol)}
              </strong>
            </div>
            <div className="bg-amber-50 border border-amber-300 p-3 text-center min-w-[130px]">
              <span className="text-[10px] uppercase tracking-[0.2em] text-amber-800 font-bold block">Breakout Prob</span>
              <strong className="text-xl font-mono font-black text-amber-900">
                {(selectedStock ? calculateBreakoutProbability(selectedStock) : { score: 0 }).score}%
              </strong>
            </div>
          </div>
        </div>

        {/* Actions for the selected stock */}
        <section aria-label="Actions for the selected stock" className="flex flex-wrap items-center gap-3">
          {(() => {
            const has = selectedStock && selectedStock.ticker !== '—';
            const btn = 'inline-flex items-center gap-2 rounded-xl border px-4 py-2.5 text-xs font-bold transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-400 disabled:opacity-40 disabled:cursor-not-allowed';
            return (
              <>
                <a
                  href={has ? `https://www.tradingview.com/chart/?symbol=${selectedStock.exchange === 'BSE' ? 'BSE' : 'NSE'}%3A${encodeURIComponent(selectedStock.ticker)}` : undefined}
                  target="_blank" rel="noopener noreferrer" aria-disabled={!has}
                  className={`${btn} border-blue-500/50 bg-blue-600 text-white hover:bg-blue-500 ${has ? '' : 'pointer-events-none opacity-40'}`}
                >
                  Live chart on TradingView
                </a>
                <button disabled={!has} onClick={() => setActiveTab('chart')} className={`${btn} border-white/10 bg-white/5 text-slate-100 hover:border-amber-400/50`}>
                  VCP chart
                </button>
                <button
                  disabled={!has}
                  onClick={() => { setActiveTab('dashboard'); requestBacktest(selectedStock.ticker); }}
                  className={`${btn} border-indigo-500/50 bg-indigo-600 text-white hover:bg-indigo-500`}
                >
                  Backtest {has ? selectedStock.ticker : 'this stock'}
                </button>
                <button onClick={() => openStageScan('STAGE_4')} className={`${btn} border-rose-500/50 bg-rose-600 text-white hover:bg-rose-500`}>
                  Bear market screen
                </button>
                <button onClick={() => setQuickOpen(true)} className={`${btn} border-amber-400/60 bg-amber-400/10 text-amber-200 hover:bg-amber-400/20`}>
                  Find a stock <kbd className="rounded bg-black/40 px-1.5 py-0.5 font-mono text-[10px]">Ctrl+K</kbd>
                </button>
              </>
            );
          })()}
        </section>

        {/* Trading Command Center */}
        <section className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-9 gap-3">
          {[
            ['screener','📊','LIVE SCREENER','Scan NSE/BSE/MCX'],
            ['chart','📈','VCP RADAR','Patterns & charts'],
            ['calculator','🎯','TRADE PLAN','Entry / SL / Target'],
            ['portfolio','💼','PORTFOLIO','Positions & P&L'],
            ['sector_heatmap','🗺️','SECTORS','Strength heatmap'],
            ['pocket_pivot','⚡','BREAKOUT','Pocket pivots'],
            ['vcp_scanner','🔎','VCP SCANNER','Contractions'],
            ['stage_scan','🐻','STAGE SCAN','Stage 2 and bear'],
            ['alert_history','🔔','ALERTS','Live notifications'],
          ].map(([tab, icon, title, sub]) => (
            <button key={tab} onClick={() => setActiveTab(tab as AppNavTab)}
              className={`group text-left rounded-2xl border p-4 transition-all duration-200 hover:-translate-y-0.5 hover:border-amber-400/50 hover:bg-amber-400/10 ${activeTab === tab ? 'border-amber-400/60 bg-amber-400/10 shadow-lg shadow-amber-500/10' : 'border-white/10 bg-white/[0.035]'}`}>
              <div className="text-2xl mb-3">{icon}</div>
              <div className="text-[11px] font-black tracking-wider text-white">{title}</div>
              <div className="text-[9px] text-slate-500 mt-1">{sub}</div>
            </button>
          ))}
        </section>

        <section className="grid grid-cols-2 md:grid-cols-4 gap-3">
          {[
            ['UNIVERSE', stocksList.length.toLocaleString(), 'Stocks in scanner'],
            ['QUALIFIED', totalSetupsCount.toLocaleString(), 'Minervini setups'],
            ['VOLUME DRY-UP', tightVolumeCount.toLocaleString(), 'Tight volume setups'],
            ['LIVE TICKS', Number(realtimeStatus?.liveTicks || 0).toLocaleString(), realtimeStatus?.connected ? '5Paisa connected' : 'Awaiting feed'],
          ].map(([label, value, sub]) => (
            <div key={label} className="rounded-2xl border border-white/10 bg-[#11151c] px-5 py-4">
              <div className="text-[9px] uppercase tracking-[0.2em] text-slate-500 font-bold">{label}</div>
              <div className="text-2xl font-black text-white mt-1">{value}</div>
              <div className="text-[9px] text-slate-600 mt-1">{sub}</div>
            </div>
          ))}
        </section>

        {/* TAB ANIMATED CONTAINER */}
        <Suspense fallback={<TabFallback />}>
        <AnimatePresence mode="wait">
          {activeTab === 'dashboard' && (
            <motion.div
              key="dashboard"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.2 }}
            >
              <TradingDashboard
                apiBaseUrl={runtimeConfig.apiBaseUrl}
                demoMode={runtimeConfig.demoMode}
                stocks={stocksList}
                realtimeStatus={realtimeStatus}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => { setSelectedStock(stock); setActiveTab('chart'); }}
              />
            </motion.div>
          )}

          {activeTab === 'screener' && (
            <motion.div
              key="screener"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              
              {/* Market Sentiment & Health Ribbon */}
              <MarketSentimentRibbon />

              {/* Screener Table */}
              <ScreenerTable
                stocks={stocksList}
                selectedTicker={selectedStock.ticker}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />

              {/* Price Alert System Monitor */}
              <PriceAlertSystem
                stocks={stocksList}
                selectedStock={selectedStock}
                onSelectStock={(stock) => setSelectedStock(stock)}
              />

              {/* Upcoming Earnings Release Calendar & SEPA Risk Guard */}
              <EarningsCalendar
                stocks={stocksList}
                selectedStockTicker={selectedStock.ticker}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />

              {/* My Portfolio Section */}
              <MyPortfolio
                stocks={stocksList}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />

              {/* Google Sheets Live Sync & Watchlist Export */}
              <GoogleSheetsIntegration
                stocks={stocksList}
                selectedStock={selectedStock}
                onImportStocks={handleImportStocks}
              />


              {/* Deep Dive Panel for Selected Stock */}
              <div className="space-y-8">
                
                {/* Selected Stock Overview Ribbon */}
                <div className="bg-white border border-[#e5e4e1] p-6 flex flex-wrap items-center justify-between gap-4 shadow-xs">
                  <div className="flex items-center space-x-4">
                    <div className="w-14 h-14 bg-[#1a1a1a] text-white border border-black flex flex-col items-center justify-center font-mono">
                      <span className="text-lg font-bold">{selectedStock.ticker}</span>
                      <span className="text-[9px] text-gray-300 uppercase tracking-widest">{selectedStock.exchange}</span>
                    </div>
                    <div>
                      <h2 className="text-xl font-serif font-black text-[#1a1a1a] flex items-center space-x-2">
                        <span>{selectedStock?.name ?? 'No live stock selected'}</span>
                        <span className="text-xs font-sans font-normal text-gray-500">
                          — {selectedStock?.sector ?? '—'} / {selectedStock?.industry ?? '—'}
                        </span>
                      </h2>
                      <div className="flex items-center space-x-4 text-xs font-mono mt-1">
                        <span className="text-[#1a1a1a] font-bold">
                          Price: {formatCurrency(selectedStock?.currentPrice ?? 0, currencySymbol)}
                        </span>
                        <span
                          className={`font-bold ${
                            selectedStock?.changePercent ?? 0 >= 0 ? 'text-green-700' : 'text-red-600'
                          }`}
                        >
                          {selectedStock.changePercent >= 0 ? '+' : ''}
                          {selectedStock.changePercent}%
                        </span>
                        <span className="bg-[#1a1a1a] text-white px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider">
                          RS Rating: {selectedStock?.rsRating ?? 0}
                        </span>
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center space-x-3">
                    <button
                      onClick={() => setActiveTab('chart')}
                      className="bg-[#1a1a1a] hover:bg-black text-white font-bold px-5 py-2.5 text-xs uppercase tracking-widest flex items-center space-x-2 transition-all border border-black"
                    >
                      <BarChart3 className="w-4 h-4" />
                      <span>View Interactive VCP Chart</span>
                    </button>
                  </div>
                </div>

                {/* Trade Plan & Position Size Card */}
                <TradePlanCard stock={selectedStock} />

                {/* Historical VCP Backtest & Win-Rate Summary Engine */}
                <HistoricalBacktestPanel stock={selectedStock} />

                {/* 'Big Money' Institutional Volume Spike Tracker */}
                <BigMoneyTracker
                  stock={selectedStock}
                  onViewChart={(stock) => {
                    setSelectedStock(stock);
                    setActiveTab('chart');
                  }}
                />

                {/* Live Google Search Grounded Financial Headlines Module */}
                <TickerNewsGrounding stock={selectedStock} />

                {/* 8-Rule Trend Template Checklist */}
                <TrendTemplateChecklist stock={selectedStock} />

                {/* AI Gemini Analysis Desk */}
                <AiMinerviniAnalyst stock={selectedStock} />

              </div>

            </motion.div>
          )}

          {/* TAB 2: VCP INTERACTIVE CHART VIEW */}
          {activeTab === 'chart' && (
            <motion.div
              key="chart"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              
              {/* Chart Component */}
              <VcpChart stock={selectedStock} />

              {/* Breakout Probability Engine & Interactive Simulator */}
              <BreakoutProbabilityEngine stock={selectedStock} />

              {/* 'Big Money' Institutional Volume Spike Tracker */}
              <BigMoneyTracker stock={selectedStock} />

              {/* Live Google Search Grounded Financial Headlines Module */}
              <TickerNewsGrounding stock={selectedStock} />

              {/* Trade Execution Levels Card */}
              <TradePlanCard stock={selectedStock} />

              {/* Trend Template Check */}
              <TrendTemplateChecklist stock={selectedStock} />

            </motion.div>
          )}

          {/* TAB 3: POSITION RISK CALCULATOR */}
          {activeTab === 'calculator' && (
            <motion.div
              key="calculator"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <TradePlanCard stock={selectedStock} />
              <TrendTemplateChecklist stock={selectedStock} />
            </motion.div>
          )}

          {/* TAB: MY PORTFOLIO TRACKER */}
          {activeTab === 'portfolio' && (
            <motion.div
              key="portfolio"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <MyPortfolio
                stocks={stocksList}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB: EARNINGS CALENDAR & RISK GUARD */}
          {activeTab === 'earnings' && (
            <motion.div
              key="earnings"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <EarningsCalendar
                stocks={stocksList}
                selectedStockTicker={selectedStock.ticker}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB 4: CUSTOM TICKER TESTER */}
          {activeTab === 'custom' && (
            <motion.div
              key="custom"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <CustomTickerScanner onAddStock={handleAddStock} />
            </motion.div>
          )}

          {/* TAB 5: MINERVINI PLAYBOOK */}
          {activeTab === 'playbook' && (
            <motion.div
              key="playbook"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <EducationalGuide />
            </motion.div>
          )}

          {/* TAB 6: MINERVINI VIDEO MASTERCLASS & 3C CHEAT HUB */}
          {activeTab === 'masterclass' && (
            <motion.div
              key="masterclass"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <MinerviniVideoMasterclass
                stocks={stocksList}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB 7: OBSIDIAN VAULT SYNC HUB */}
          {activeTab === 'obsidian' && (
            <motion.div
              key="obsidian"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <ObsidianIntegration
                stocks={stocksList}
                selectedStock={selectedStock}
                onSelectStock={(stock) => setSelectedStock(stock)}
              />
            </motion.div>
          )}

          {/* TAB 8: POCKET PIVOT & VOLUME SCANNER */}
          {activeTab === 'pocket_pivot' && (
            <motion.div
              key="pocket_pivot"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <PocketPivotScanner
                stocks={stocksList}
                onSelectStock={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB 9: VCP PATTERN SCANNER */}
          {activeTab === 'vcp_scanner' && (
            <motion.div
              key="vcp_scanner"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <VcpPatternScanner
                stocks={stocksList}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB: HERMES AGENT */}
          {activeTab === 'hermes' && (
            <motion.div
              key="hermes"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
            >
              <HermesDashboard
                stock={selectedStock}
                totalSetupsCount={stocksList.length}
                currencySymbol={currencySymbol}
                onOpenScanner={() => setQuickOpen(true)}
                onOpenCalculator={() => setActiveTab('calculator')}
                onViewChart={() => setActiveTab('chart')}
              />
            </motion.div>
          )}

          {/* TAB: STAGE SCAN */}
          {activeTab === 'stage_scan' && (
            <motion.div
              key="stage_scan"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <StageScanner
                stocks={stocksList}
                view={stageView}
                onViewChange={setStageView}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB: TRADE JOURNAL */}
          {activeTab === 'journal' && (
            <motion.div
              key="journal"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <TradeJournal
                stocks={stocksList}
                selectedStock={selectedStock}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
              />
            </motion.div>
          )}

          {/* TAB: SECTOR HEAT MAP */}
          {activeTab === 'sector_heatmap' && (
            <motion.div
              key="sector_heatmap"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <SectorStrengthView
                stocks={stocksList}
                onSelectStock={(stock) => setSelectedStock(stock)}
                onViewChart={(stock) => {
                  setSelectedStock(stock);
                  setActiveTab('chart');
                }}
                onFilterBySector={(sec) => {
                  setActiveTab('screener');
                }}
              />
            </motion.div>
          )}

          {/* TAB: PRICE ALERT HISTORY */}
          {activeTab === 'alert_history' && (
            <motion.div
              key="alert_history"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <PriceAlertSystem
                stocks={stocksList}
                selectedStock={selectedStock}
                onSelectStock={(stock) => setSelectedStock(stock)}
              />
            </motion.div>
          )}

          {/* TAB: PATTERN VISUALS LIBRARY */}
          {activeTab === 'pattern_library' && (
            <motion.div
              key="pattern_library"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <PatternVisualsLibrary />
            </motion.div>
          )}

          {/* TAB: EXPORT TRADE DATA */}
          {activeTab === 'export_data' && (
            <motion.div
              key="export_data"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -12 }}
              transition={{ duration: 0.25, ease: 'easeInOut' }}
              className="space-y-8"
            >
              <ExportTradeData stocks={stocksList} />
            </motion.div>
          )}
        </AnimatePresence>
        </Suspense>

      </main>

      {/* Footer - Editorial Style */}
      <footer className="mt-16 bg-[#0a0e14] border-t border-white/10 py-8 text-xs text-slate-500 font-sans">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 flex flex-col sm:flex-row items-center justify-between gap-4 uppercase tracking-[0.15em] font-semibold text-[10px]">
          <div>
            Market Outlook: <span className="text-green-700 font-bold">Confirmed Uptrend</span>
          </div>
          <div>
            Mark Minervini SEPA (Specific Entry Point Analysis) Engine
          </div>
          <div className="italic text-gray-400 font-serif normal-case text-xs">
            &copy; 2026 Growth Stock Alpha — Editorial Intelligence
          </div>
        </div>
      </footer>

    </div>
  );
}
