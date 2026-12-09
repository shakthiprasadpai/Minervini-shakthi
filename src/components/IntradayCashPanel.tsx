import React, { useEffect, useState } from 'react';
import { Zap } from 'lucide-react';

interface Size { quantity?: number; lots?: number; lotSize?: number; marginRequired: number; lossAtStop: number; profitAtTarget1: number; profitAtTarget2: number }
interface Row {
  ticker: string; cap: string; entry: number; stop: number; target1: number; target2: number;
  cashSize: Size; futuresSize: Size | null; status: string; lastPrice: number | null;
  events: { type: string; price: number; time: string }[];
}
interface Snapshot { enabled: boolean; asOf: string | null; rows: Row[] }

const STATUS_STYLE: Record<string, string> = {
  WATCHING: 'border-slate-500/40 bg-slate-500/10 text-slate-400',
  ENTRY: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  TARGET1: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  TARGET2: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  STOP: 'border-rose-400/40 bg-rose-400/10 text-rose-300',
  SQUARE_OFF: 'border-amber-400/40 bg-amber-400/10 text-amber-300',
  SKIPPED_CHASE: 'border-amber-400/40 bg-amber-400/10 text-amber-300',
  NO_ENTRY_CLOSE: 'border-slate-500/40 bg-slate-500/10 text-slate-400'
};

/** Today's intraday plan for the cash segment (MIS) and stock futures, with live price and signal state. Alerts only. */
export const IntradayCashPanel: React.FC<{ currencySymbol: string }> = ({ currencySymbol }) => {
  const [snap, setSnap] = useState<Snapshot | null>(null);

  useEffect(() => {
    let live = true;
    const load = () => fetch('/api/intraday/plan').then(r => (r.ok ? r.json() : null)).then(d => { if (live && d) setSnap(d); }).catch(() => {});
    load();
    const id = setInterval(load, 15000);
    return () => { live = false; clearInterval(id); };
  }, []);

  const money = (n: number) => `${currencySymbol}${n.toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

  return (
    <div className="rounded-2xl border border-white/10 bg-[#0d1119] p-5">
      <h3 className="flex items-center gap-2 text-[11px] font-black uppercase tracking-[0.2em] text-slate-400">
        <Zap className="h-3.5 w-3.5 text-amber-400" /> Intraday plan — cash (MIS) and futures
      </h3>
      {!snap || !snap.enabled ? (
        <p className="mt-3 text-xs text-slate-500">Off. Set INTRADAY_CAPITAL in .env and restart the app to turn this on.</p>
      ) : snap.rows.length === 0 ? (
        <p className="mt-3 text-xs text-slate-500">
          {snap.asOf ? 'No intraday trade qualifies today.' : 'Waiting for the morning run (09:10 IST by default).'}
        </p>
      ) : (
        <div className="mt-4 overflow-x-auto">
          <table className="w-full min-w-[820px] text-left text-xs">
            <thead>
              <tr className="text-[10px] uppercase tracking-wider text-slate-500">
                <th className="pb-2 pr-3">Cap</th><th className="pb-2 pr-3">Stock</th>
                <th className="pb-2 pr-3 text-right">Buy above</th><th className="pb-2 pr-3 text-right">Stop</th>
                <th className="pb-2 pr-3 text-right">T1 / T2</th><th className="pb-2 pr-3 text-right">Last</th>
                <th className="pb-2 pr-3">Cash (MIS)</th><th className="pb-2 pr-3">Futures</th><th className="pb-2">Signal</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-white/5">
              {snap.rows.map(r => (
                <tr key={r.ticker}>
                  <td className="py-2 pr-3 text-slate-400">{r.cap}</td>
                  <td className="py-2 pr-3 font-bold text-white">{r.ticker}</td>
                  <td className="py-2 pr-3 text-right tabular-nums text-slate-200">{money(r.entry)}</td>
                  <td className="py-2 pr-3 text-right tabular-nums text-rose-300">{money(r.stop)}</td>
                  <td className="py-2 pr-3 text-right tabular-nums text-emerald-300">{money(r.target1)} / {money(r.target2)}</td>
                  <td className="py-2 pr-3 text-right tabular-nums text-slate-300">{r.lastPrice != null ? money(r.lastPrice) : '—'}</td>
                  <td className="py-2 pr-3 text-slate-300">
                    {r.cashSize.quantity
                      ? <>{r.cashSize.quantity} sh<div className="text-[10px] text-slate-500">margin {money(r.cashSize.marginRequired)} · risk {money(r.cashSize.lossAtStop)}</div></>
                      : <span className="text-slate-500">skip</span>}
                  </td>
                  <td className="py-2 pr-3 text-slate-300">
                    {r.futuresSize == null
                      ? <span className="text-slate-600">no lot size set</span>
                      : r.futuresSize.lots
                        ? <>{r.futuresSize.lots} lot × {r.futuresSize.lotSize}<div className="text-[10px] text-slate-500">margin {money(r.futuresSize.marginRequired)} · risk {money(r.futuresSize.lossAtStop)}</div></>
                        : <span className="text-slate-500">skip</span>}
                  </td>
                  <td className="py-2">
                    <span className={`rounded-md border px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider ${STATUS_STYLE[r.status] ?? STATUS_STYLE.WATCHING}`}>
                      {r.status.replace(/_/g, ' ')}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-3 text-[10px] text-slate-600">
        Signals come from live 5paisa prices, so sign in first. Entry needs a break above the 15-minute opening range; square off by 15:15.
        Sizes use your INTRADAY_CAPITAL, risk % and leverage; charges are estimates. Alerts only, no orders are placed.
      </p>
    </div>
  );
};
