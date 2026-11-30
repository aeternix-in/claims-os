import React, { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { supabase } from '../app/lib/api';
import { ICONS } from './icons';
export function setHospital(h: string) { HOSPITAL = h; }
export const ENGINE = import.meta.env.VITE_ENGINE_URL as string;
export let HOSPITAL = localStorage.getItem('ax.console.hospital') || '';

// ------------------------------------------------------------------ data
export async function call<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const { data } = await supabase.auth.getSession();
  const headers: Record<string, string> = { Authorization: `Bearer ${data.session?.access_token ?? ''}` };
  if (HOSPITAL) headers['X-Hospital'] = HOSPITAL;
  if (init.body && !(init.body instanceof FormData)) headers['Content-Type'] = 'application/json';
  const res = await fetch(`${ENGINE}${path}`, { ...init, headers: { ...headers, ...(init.headers as any) } });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const d = body.detail;
    throw new Error(d?.message ?? (typeof d === 'string' ? d : res.statusText));
  }
  return body;
}

export function useLoad<T>(fn: () => Promise<T>, deps: any[], every = 0) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState('');
  const reload = useCallback(() => { fn().then((d) => { setData(d); setErr(''); }).catch((e) => setErr(e.message)); }, deps); // eslint-disable-line
  useEffect(() => {
    reload();
    if (!every) return;
    const t = setInterval(reload, every);
    return () => clearInterval(t);
  }, [reload, every]);
  return { data, err, reload };
}

// ------------------------------------------------------------------ format
export const G = (n: any) => (n == null ? '—' : Number(n).toLocaleString('en-IN'));
export const rs = (n: any) => (n == null ? '—' : '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 0 }));
export const pct = (x: any) => (x == null ? '—' : `${Math.round(x * 100)}%`);
export const dmy = (d: any) => (d ? new Date(d).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: '2-digit' }) : '—');
export const when = (d: any) => {
  if (!d) return '';
  const s = (Date.now() - new Date(d).getTime()) / 1000;
  if (s < 60) return 'now';
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
};
export const mins = (m: any) => (m == null ? '—' : m < 120 ? `${Math.round(m)} min` : `${(m / 60).toFixed(1)} h`);
export const cls = (...a: any[]) => a.filter(Boolean).join(' ');
export const humanEvent = (s: string) => (s || '').replace(/[._]/g, ' ').replace(/^\w/, (c) => c.toUpperCase());

// ------------------------------------------------------------------ the sandbox's components
export function Icon({ n, s = 16, w = 1.8 }: { n: string; s?: number; w?: number }) {
  return <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={w} strokeLinecap="round" strokeLinejoin="round"
    aria-hidden="true" style={{ flex: 'none' }}><path d={ICONS[n] || ICONS.info} /></svg>;
}
export const Pill = ({ tone, icon, children, title }: { tone?: string; icon?: string; children: ReactNode; title?: string }) =>
  <span className={cls('pill', tone)} title={title}>{icon && <Icon n={icon} s={11} w={2.2} />}{children}</span>;
export function Btn({ kind, sm, icon, children, ...rest }: any) {
  return <button type="button" className={cls('btn', kind, sm && 'sm')} {...rest}>{icon && <Icon n={icon} s={sm ? 13 : 15} />}{children}</button>;
}
export function Card({ title, sub, right, children, flush, id }: { title?: ReactNode; sub?: ReactNode; right?: ReactNode; children?: ReactNode; flush?: boolean; id?: string }) {
  return (
    <section className="card" id={id}>
      {(title || right) && <div className="card-h"><div className="grow"><h3>{title}</h3>{sub && <div className="sub">{sub}</div>}</div>{right && <div className="r">{right}</div>}</div>}
      <div className={cls('card-b', flush && 'flush')}>{children}</div>
    </section>
  );
}
export const Stat = ({ l, v, s, tone }: { l: string; v: ReactNode; s?: ReactNode; tone?: string }) =>
  <div className="stat"><div className="l">{l}</div><div className="v num" style={tone ? { color: `var(--${tone})` } : undefined}>{v}</div>{s && <div className="s">{s}</div>}</div>;
export const Empty = ({ t, children, action }: { t: string; children?: ReactNode; action?: ReactNode }) =>
  <div className="empty"><h4>{t}</h4><div>{children}</div>{action && <div className="mt12">{action}</div>}</div>;
export function Tabs({ tabs, v, on }: { tabs: [string, string, number?, boolean?][]; v: string; on: (k: string) => void }) {
  return <div className="tabs" role="tablist">{tabs.map(([k, l, n, hot]) => (
    <button key={k} role="tab" aria-selected={v === k} className={cls('tab', v === k && 'on')} onClick={() => on(k)}>{l}{n ? <span className={cls('n', hot && 'hot')}>{n}</span> : null}</button>))}</div>;
}
export const WHO: Record<string, string> = { engine: 'Engine', desk: 'Insurance desk', doctor: 'Doctor', payer: 'Payer', billing: 'Billing', accounts: 'Accounts', owner: 'Hospital admin' };
export const Who = ({ a, s = 26 }: { a: string; s?: number }) =>
  <span className={cls('who', a)} style={{ width: s, height: s }} title={WHO[a] || ''}><Icon n={a === 'engine' ? 'engine' : ICONS[a] ? a : 'user'} s={Math.round(s * 0.54)} /></span>;
export const Err = ({ msg }: { msg: string }) => (msg ? <div className="note bad" style={{ margin: '8px 0' }}>{msg}</div> : null);

export type Col<T> = { k: string; l: string; r?: (x: T) => ReactNode; num?: boolean; sort?: (x: T) => any; cls?: string; w?: number };
export function Table<T>({ cols, rows, onRow, empty, rowKey }: { cols: Col<T>[]; rows: T[]; onRow?: (x: T) => void; empty?: ReactNode; rowKey?: (x: T) => string }) {
  const [o, setO] = useState<{ k: string; dir: number } | null>(null);
  const [n, setN] = useState(40);
  const sorted = useMemo(() => {
    if (!o) return rows;
    const c = cols.find((x) => x.k === o.k);
    const f = c?.sort || ((x: any) => x[o.k]);
    return [...rows].sort((a, b) => { const x = f(a), y = f(b); return (x == null ? 1 : y == null ? -1 : x > y ? 1 : x < y ? -1 : 0) * o.dir; });
  }, [rows, o, cols]);
  if (!rows.length) return <>{empty || <Empty t="Nothing here yet" />}</>;
  return (
    <div className="tblw"><table className="tbl">
      <thead><tr>{cols.map((c) => (
        <th key={c.k} className={cls(c.num && 'r', c.sort && 's', c.cls)} style={c.w ? { width: c.w } : undefined}
          onClick={c.sort ? () => setO((p) => (p && p.k === c.k ? { k: c.k, dir: -p.dir } : { k: c.k, dir: c.num ? -1 : 1 })) : undefined}>
          {c.l}{o && o.k === c.k ? (o.dir > 0 ? ' ↑' : ' ↓') : ''}</th>))}</tr></thead>
      <tbody>{sorted.slice(0, n).map((x: any, i) => (
        <tr key={rowKey ? rowKey(x) : i} className={onRow ? 'click' : ''} onClick={onRow ? () => onRow(x) : undefined}>
          {cols.map((c) => <td key={c.k} className={cls(c.num && 'r num', c.cls)}>{c.r ? c.r(x) : x[c.k]}</td>)}</tr>))}</tbody>
    </table>
    {sorted.length > n && <div className="center" style={{ padding: 12 }}><Btn sm onClick={() => setN(n + 40)}>Show {Math.min(40, sorted.length - n)} more of {sorted.length - n}</Btn></div>}
    </div>
  );
}

// ------------------------------------------------------------------ the seven engines (wording from the sandbox)
export const ENGINES = [
  { n: 1, id: 'ingestion', name: 'Ingestion', job: 'Turns the claim packet into structured fields, each linked to the page it came from and scored for confidence.' },
  { n: 2, id: 'record', name: 'Claim Record', job: 'Keeps one versioned truth for each claim. Every change makes a new version; a filed version is locked.' },
  { n: 3, id: 'scrubber', name: 'Scrubber', job: 'Predicts what the payer will cut or query, before filing: rules for what can be written as code, and a clinical-defence check for the medical story.' },
  { n: 4, id: 'resolution', name: 'Resolution', job: 'Clears flags. Applies the fixes that change no fact, routes the rest to the right person, and records a named sign-off before anything is filed.' },
  { n: 5, id: 'tracking', name: 'Submission & Tracking', job: 'Files the signed-off claim on the payer’s channel, then follows it through approval, settlement and the bank credit.' },
  { n: 6, id: 'query', name: 'Query', job: 'Turns a payer’s query into a reply a person can send after a quick check: split into asks, answered from the record, every sentence cited.' },
  { n: 7, id: 'knowledge', name: 'Knowledge', job: 'The memory. Rulebooks, tariffs, past replies and every outcome, feeding the Scrubber and the Query engine.' },
];
export const STATUSES = ['Draft', 'Scrubbed', 'Ready', 'Filed', 'Queried', 'Approved', 'Settled', 'Reconciled'];
export const TONE: Record<string, string> = { Draft: 'line', Scrubbed: 'info', Ready: 'acc', Filed: 'warn', Queried: 'bad', Approved: 'ok', Settled: 'mute', Reconciled: 'solid', Denied: 'bad' };
export const NAV: [string, [string, string, string][]][] = [
  ['Overview', [['engine', 'Engine room', 'engine'], ['needs', 'Needs a person', 'inbox'], ['claims', 'Claims', 'list']]],
  ['The seven engines', ENGINES.map((e) => [e.id, e.name, 'n' + e.n] as [string, string, string])],
  ['Money', [['cash', 'Claim to cash', 'cash'], ['bank', 'Bank match', 'bank'], ['leakage', 'Leakage', 'drop']]],
  ['Foundation', [['gateway', 'Model gateway', 'spark'], ['audit', 'Audit log', 'report'], ['access', 'Access control', 'lock']]],
  ['Hospital', [['check', 'Leakage check', 'upload'], ['reports', 'Reports', 'report'], ['setup', 'Setup', 'sliders']]],
];

// ------------------------------------------------------------------ routing (hash, like the sandbox)
export type Route = { route: string; arg: string | null };
export const parse = (h: string): Route => {
  const e = (h || '').replace(/^#/, '');
  const i = e.indexOf('-');
  return { route: (i < 0 ? e : e.slice(0, i)) || 'engine', arg: i < 0 ? null : e.slice(i + 1) };
};
export const Ctx = React.createContext<{ go: (r: string) => void; openClaim: (id: string) => void; me: any; counts: Record<string, number> }>(null as any);
export const useApp = () => React.useContext(Ctx);

