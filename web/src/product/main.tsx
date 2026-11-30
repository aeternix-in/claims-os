/** Aeternix Claims Engine: the product UI. The sandbox's screens and design, on the real engine.
 * Every number comes from the engine API; nothing is simulated in the browser. */
import React, { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import ReactDOM from 'react-dom/client';
import './fonts.css';
import './sandbox.css';
import { supabase } from '../app/lib/api';
import type { Session } from '@supabase/supabase-js';
import { ICONS } from './icons';

const ENGINE = import.meta.env.VITE_ENGINE_URL as string;
let HOSPITAL = localStorage.getItem('ax.console.hospital') || '';

// ------------------------------------------------------------------ data
async function call<T = any>(path: string, init: RequestInit = {}): Promise<T> {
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

function useLoad<T>(fn: () => Promise<T>, deps: any[], every = 0) {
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
const G = (n: any) => (n == null ? '—' : Number(n).toLocaleString('en-IN'));
const rs = (n: any) => (n == null ? '—' : '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 0 }));
const pct = (x: any) => (x == null ? '—' : `${Math.round(x * 100)}%`);
const dmy = (d: any) => (d ? new Date(d).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: '2-digit' }) : '—');
const when = (d: any) => {
  if (!d) return '';
  const s = (Date.now() - new Date(d).getTime()) / 1000;
  if (s < 60) return 'now';
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
};
const mins = (m: any) => (m == null ? '—' : m < 120 ? `${Math.round(m)} min` : `${(m / 60).toFixed(1)} h`);
const cls = (...a: any[]) => a.filter(Boolean).join(' ');
const humanEvent = (s: string) => (s || '').replace(/[._]/g, ' ').replace(/^\w/, (c) => c.toUpperCase());

// ------------------------------------------------------------------ the sandbox's components
function Icon({ n, s = 16, w = 1.8 }: { n: string; s?: number; w?: number }) {
  return <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={w} strokeLinecap="round" strokeLinejoin="round"
    aria-hidden="true" style={{ flex: 'none' }}><path d={ICONS[n] || ICONS.info} /></svg>;
}
const Pill = ({ tone, icon, children, title }: { tone?: string; icon?: string; children: ReactNode; title?: string }) =>
  <span className={cls('pill', tone)} title={title}>{icon && <Icon n={icon} s={11} w={2.2} />}{children}</span>;
function Btn({ kind, sm, icon, children, ...rest }: any) {
  return <button type="button" className={cls('btn', kind, sm && 'sm')} {...rest}>{icon && <Icon n={icon} s={sm ? 13 : 15} />}{children}</button>;
}
function Card({ title, sub, right, children, flush, id }: { title?: ReactNode; sub?: ReactNode; right?: ReactNode; children?: ReactNode; flush?: boolean; id?: string }) {
  return (
    <section className="card" id={id}>
      {(title || right) && <div className="card-h"><div className="grow"><h3>{title}</h3>{sub && <div className="sub">{sub}</div>}</div>{right && <div className="r">{right}</div>}</div>}
      <div className={cls('card-b', flush && 'flush')}>{children}</div>
    </section>
  );
}
const Stat = ({ l, v, s, tone }: { l: string; v: ReactNode; s?: ReactNode; tone?: string }) =>
  <div className="stat"><div className="l">{l}</div><div className="v num" style={tone ? { color: `var(--${tone})` } : undefined}>{v}</div>{s && <div className="s">{s}</div>}</div>;
const Empty = ({ t, children, action }: { t: string; children?: ReactNode; action?: ReactNode }) =>
  <div className="empty"><h4>{t}</h4><div>{children}</div>{action && <div className="mt12">{action}</div>}</div>;
function Tabs({ tabs, v, on }: { tabs: [string, string, number?, boolean?][]; v: string; on: (k: string) => void }) {
  return <div className="tabs" role="tablist">{tabs.map(([k, l, n, hot]) => (
    <button key={k} role="tab" aria-selected={v === k} className={cls('tab', v === k && 'on')} onClick={() => on(k)}>{l}{n ? <span className={cls('n', hot && 'hot')}>{n}</span> : null}</button>))}</div>;
}
const WHO: Record<string, string> = { engine: 'Engine', desk: 'Insurance desk', doctor: 'Doctor', payer: 'Payer', billing: 'Billing', accounts: 'Accounts', owner: 'Hospital admin' };
const Who = ({ a, s = 26 }: { a: string; s?: number }) =>
  <span className={cls('who', a)} style={{ width: s, height: s }} title={WHO[a] || ''}><Icon n={a === 'engine' ? 'engine' : ICONS[a] ? a : 'user'} s={Math.round(s * 0.54)} /></span>;
const Err = ({ msg }: { msg: string }) => (msg ? <div className="note bad" style={{ margin: '8px 0' }}>{msg}</div> : null);

type Col<T> = { k: string; l: string; r?: (x: T) => ReactNode; num?: boolean; sort?: (x: T) => any; cls?: string; w?: number };
function Table<T>({ cols, rows, onRow, empty, rowKey }: { cols: Col<T>[]; rows: T[]; onRow?: (x: T) => void; empty?: ReactNode; rowKey?: (x: T) => string }) {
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
const ENGINES = [
  { n: 1, id: 'ingestion', name: 'Ingestion', job: 'Turns the claim packet into structured fields, each linked to the page it came from and scored for confidence.' },
  { n: 2, id: 'record', name: 'Claim Record', job: 'Keeps one versioned truth for each claim. Every change makes a new version; a filed version is locked.' },
  { n: 3, id: 'scrubber', name: 'Scrubber', job: 'Predicts what the payer will cut or query, before filing: rules for what can be written as code, and a clinical-defence check for the medical story.' },
  { n: 4, id: 'resolution', name: 'Resolution', job: 'Clears flags. Applies the fixes that change no fact, routes the rest to the right person, and records a named sign-off before anything is filed.' },
  { n: 5, id: 'tracking', name: 'Submission & Tracking', job: 'Files the signed-off claim on the payer’s channel, then follows it through approval, settlement and the bank credit.' },
  { n: 6, id: 'query', name: 'Query', job: 'Turns a payer’s query into a reply a person can send after a quick check: split into asks, answered from the record, every sentence cited.' },
  { n: 7, id: 'knowledge', name: 'Knowledge', job: 'The memory. Rulebooks, tariffs, past replies and every outcome, feeding the Scrubber and the Query engine.' },
];
const STATUSES = ['Draft', 'Scrubbed', 'Ready', 'Filed', 'Queried', 'Approved', 'Settled', 'Reconciled'];
const TONE: Record<string, string> = { Draft: 'line', Scrubbed: 'info', Ready: 'acc', Filed: 'warn', Queried: 'bad', Approved: 'ok', Settled: 'mute', Reconciled: 'solid', Denied: 'bad' };
const NAV: [string, [string, string, string][]][] = [
  ['Overview', [['engine', 'Engine room', 'engine'], ['needs', 'Needs a person', 'inbox'], ['claims', 'Claims', 'list']]],
  ['The seven engines', ENGINES.map((e) => [e.id, e.name, 'n' + e.n] as [string, string, string])],
  ['Money', [['cash', 'Claim to cash', 'cash'], ['bank', 'Bank match', 'bank'], ['leakage', 'Leakage', 'drop']]],
  ['Foundation', [['gateway', 'Model gateway', 'spark'], ['audit', 'Audit log', 'report'], ['access', 'Access control', 'lock']]],
  ['Hospital', [['check', 'Leakage check', 'upload'], ['reports', 'Reports', 'report'], ['setup', 'Setup', 'sliders']]],
];

// ------------------------------------------------------------------ routing (hash, like the sandbox)
type Route = { route: string; arg: string | null };
const parse = (h: string): Route => {
  const e = (h || '').replace(/^#/, '');
  const i = e.indexOf('-');
  return { route: (i < 0 ? e : e.slice(0, i)) || 'engine', arg: i < 0 ? null : e.slice(i + 1) };
};
const Ctx = React.createContext<{ go: (r: string) => void; openClaim: (id: string) => void; me: any; counts: Record<string, number> }>(null as any);
const useApp = () => React.useContext(Ctx);

// ------------------------------------------------------------------ Engine room
function EngineRoom() {
  const { go, openClaim } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/product/engine-room'), [], 30000);
  if (!d) return <Err msg={err} />;
  const L = d.loops;
  return (
    <div className="stack">
      <div className="ph"><div><h1>Engine room</h1><p>Seven engines carry a claim from the packet on the desk to the credit in the bank. This is what each is doing now, and the few things that wait for a person.</p></div>
        <div className="act"><Pill tone={d.mode === 'assist' ? 'ok' : 'warn'}><span className="pulse" />{d.mode === 'assist' ? 'Engine live' : d.mode === 'shadow' ? 'Shadow mode: the engine watches, the desk files' : 'Replay'}</Pill></div></div>
      <section className="board" id="pipeline">
        <div className="engs">{ENGINES.map((e) => {
          const x = d.engines[e.id];
          return (<button key={e.id} className="eng" onClick={() => go(e.id)} title={e.job}>
            <span className="no">{e.n}</span><div className="nm">{e.name}</div><div className="v num">{typeof x.v === 'number' ? G(x.v) : x.v}</div>
            <div className="l">{x.l}</div><div className="d">{x.d}</div>{x.waiting > 0 && <span className="q" title="Waiting for a person">{x.waiting} waiting</span>}</button>);
        })}</div>
        <div className="loops">
          <button className="loop" style={{ gridColumn: '3 / 5' }} onClick={() => go('resolution')}><b>Loop 1 · Scrub and resolve until clean</b>
            <span>{G(L.files)} files went round; {L.clean === L.files ? 'every one' : G(L.clean)} came out clean.</span></button>
          <button className="loop" style={{ gridColumn: '4 / 7' }} onClick={() => go('query')}><b>Loop 2 · A query goes back through sign-off and filing</b>
            <span>{G(L.replies)} replies sent on {G(L.queries)} queries. {L.again} came back a second time.</span></button>
          <button className="loop" style={{ gridColumn: '3 / 8' }} onClick={() => go('knowledge')}><b>Loop 3 · Every outcome feeds the next claim</b>
            <span>{G(L.outcomes)} decisions and settlements recorded. {L.learned} rules learned from them, each approved by a person.</span></button>
        </div>
        <div className="found"><span className="lab">Under all seven</span>
          <button onClick={() => go('gateway')}><Icon n="spark" s={14} /><b>Model gateway</b><span>{G(d.foundation.calls)} calls routed</span></button>
          <button onClick={() => go('audit')}><Icon n="list" s={14} /><b>Audit log</b><span>{G(d.foundation.audit)} entries</span></button>
          <button onClick={() => go('access')}><Icon n="lock" s={14} /><b>Access control</b><span>{d.foundation.access}</span></button>
        </div>
      </section>
      <Card title="Where every claim stands" sub="One status line for every claim, kept by the Claim Record. Click a status to see its claims.">
        <StatusLine counts={d.statuses} onPick={(s) => go('claims-' + s)} />
      </Card>
      <div className="g4">
        <Stat l="Pre-auths approved with no query" v={pct(d.kpis.preauth_no_query)} s={d.kpis.preauth_decided ? `${d.kpis.preauth_decided} pre-auths decided` : 'No pre-auth decisions yet'} />
        <Stat l="Median wait for pre-auth approval" v={mins(d.kpis.preauth_wait_min)} s={d.kpis.preauth_in60 != null ? `${pct(d.kpis.preauth_in60)} inside one hour` : ''} />
        <Stat l="Red flags cleared without a person" v={pct(d.kpis.flags_auto)} s={d.kpis.flags_acted ? `${G(d.kpis.flags_auto_n)} of ${G(d.kpis.flags_acted)} flags acted on` : ''} />
        <Stat l="Final approval wait" v={mins(d.kpis.final_wait_min)} s="Median, from request to the payer’s decision" />
      </div>
      <div className="g21">
        <Card title="What the engine did" sub="The latest steps, as they happened." flush>
          {d.feed.length ? <div className="list feed">{d.feed.slice(0, 14).map((f: any, i: number) => (
            <div key={i} className={cls('item', f.case_id && 'click')} onClick={() => f.case_id && openClaim(f.case_id)}>
              <span className="when">{when(f.created_at)}</span><Who a={WHO[f.who] ? f.who : 'engine'} s={22} />
              <div className="grow t">{humanEvent(f.what)}{f.case_number && <span className="muted"> · {f.patient} ({f.case_number})</span>}</div></div>))}</div>
            : <Empty t="Nothing has happened yet">Admit a patient or upload a document and the engines start on it.</Empty>}
        </Card>
        <Card title="Waiting for a person" right={<button className="lnk sm" onClick={() => go('needs')}>See all {d.needs_total}</button>} flush>
          {d.needs.length ? <div className="list">{d.needs.map((t: any) => <NeedRow key={t.id} t={t} />)}</div>
            : <Empty t="Nothing is waiting">Every claim is with the engine or with a payer.</Empty>}
        </Card>
      </div>
    </div>
  );
}

function StatusLine({ counts, onPick, pick }: { counts: Record<string, number>; onPick?: (s: string) => void; pick?: string }) {
  return <div className="sline">{[...STATUSES, 'Denied'].map((s) => (
    <button key={s} className={cls(pick === s && 'on', s === 'Denied' && 'den')} onClick={() => onPick && onPick(s)} title={`Show the claims that are ${s.toLowerCase()}`}>
      <span className="num">{G(counts[s] || 0)}</span><b>{s}</b></button>))}</div>;
}

function NeedRow({ t }: { t: any }) {
  const { openClaim, go } = useApp();
  const open = () => (t.case_id ? openClaim(t.case_id) : go(t.engine === 'knowledge' ? 'knowledge' : t.engine === 'tracking' ? 'bank' : 'needs'));
  return (
    <div className="item click" onClick={open}>
      <Who a={t.role === 'owner' ? 'owner' : t.role} />
      <div className="grow"><div className="ink sm" style={{ fontWeight: 500 }}>{t.title}</div>
        <div className="xs muted">{t.patient ? `${t.patient} · ${t.case_number}` : WHO[t.role] || t.role}{t.due_at ? ` · due ${dmy(t.due_at)}` : ''}</div></div>
      <Icon n="right" s={14} />
    </div>
  );
}

// ------------------------------------------------------------------ Needs a person
function Needs() {
  const { me } = useApp();
  const { data, err } = useLoad<any[]>(() => call('/product/needs'), [], 20000);
  const mine = ['desk', 'doctor', 'billing', 'accounts', 'owner'].includes(me.role) ? me.role : me.role === 'admin' ? 'all' : 'all';
  const [role, setRole] = useState(mine);
  if (!data) return <Err msg={err} />;
  const n = (r: string) => data.filter((x) => x.role === r).length;
  const rows = data.filter((x) => role === 'all' || x.role === role);
  return (
    <div className="stack">
      <div className="ph"><div><h1>Needs a person</h1><p>The engines stop only where a signature, a decision, a doubtful reading or a missing paper is a person’s to give. This is all of it, from every engine.</p></div></div>
      <Tabs v={role} on={setRole} tabs={[['all', 'Everyone', data.length], ['desk', 'Insurance desk', n('desk')], ['doctor', 'Doctors', n('doctor')],
        ['billing', 'Billing', n('billing')], ['accounts', 'Accounts', n('accounts')], ['owner', 'Hospital admin', n('owner')]]} />
      {rows.length ? <Card flush><div className="list">{rows.map((t) => <NeedRow key={t.id} t={t} />)}</div></Card>
        : <Card><Empty t="Nothing is waiting here">Every claim is with the engine or with a payer.</Empty></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ Claims
function Claims({ arg }: { arg: string | null }) {
  const { openClaim } = useApp();
  const [scope, setScope] = useState<'live' | 'history'>('live');
  const { data, err } = useLoad<any>(() => call(`/product/claims?scope=${scope}`), [scope], 30000);
  const [status, setStatus] = useState(arg && [...STATUSES, 'Denied'].includes(arg) ? arg : '');
  const [q, setQ] = useState('');
  const [payer, setPayer] = useState('');
  if (!data) return <Err msg={err} />;
  const payers = [...new Set<string>(data.claims.map((c: any) => c.payer).filter(Boolean))].sort();
  const rows = data.claims.filter((c: any) => (!status || c.status === status) && (!payer || c.payer === payer) &&
    (!q || `${c.patient} ${c.case_number} ${c.claim_no || ''} ${c.ip_no || ''}`.toLowerCase().includes(q.toLowerCase())));
  const cols: Col<any>[] = [
    { k: 'pt', l: 'Patient', r: (c) => <div><div className="ink" style={{ fontWeight: 500 }}>{c.patient}</div><div className="xs muted">{c.case_number}{c.ip_no ? ` · ${c.ip_no}` : ''}</div></div>, sort: (c) => c.patient },
    { k: 'proc', l: 'Treatment', r: (c) => c.provisional_dx || c.procedure_id || '—', cls: 'hide-sm' },
    { k: 'payer', l: 'Payer', r: (c) => <div>{c.payer || '—'}{c.via_tpa && <div className="xs muted">via {c.via_tpa}</div>}</div>, sort: (c) => c.payer },
    { k: 'st', l: 'Stage', r: (c) => <Pill tone="line">{c.stage_label}</Pill>, sort: (c) => c.stage },
    { k: 'status', l: 'Status', r: (c) => <Pill tone={TONE[c.status]}>{c.status}</Pill>, sort: (c) => [...STATUSES, 'Denied'].indexOf(c.status), cls: 'hide-sm' },
    { k: 'next', l: 'Next step', r: (c) => <div className="sm" style={{ maxWidth: 260 }}><span className="muted">{c.next.who === 'none' ? '' : (WHO[c.next.who] || c.next.who) + ': '}</span>{c.next.t}</div>, cls: 'hide-md' },
    { k: 'flags', l: 'Red flags', num: true, r: (c) => (c.open_flags ? <span className={c.blocking ? 'bad' : ''}>{c.open_flags}</span> : <span className="faint">0</span>), sort: (c) => c.open_flags, cls: 'hide-sm' },
    { k: 'amt', l: 'Approved', num: true, r: (c) => (Number(c.approved_amount) ? rs(c.approved_amount) : <span className="faint">{rs(c.estimate || c.billed_amount)} asked</span>), sort: (c) => Number(c.approved_amount), cls: 'hide-sm' },
    { k: 'at', l: 'Admitted', r: (c) => <span className="nowrap">{dmy(c.admitted_at)}</span>, sort: (c) => c.admitted_at },
  ];
  return (
    <div className="stack">
      <div className="ph"><div><h1>Claims</h1><p>Every cashless claim, where it stands, and what happens next.</p></div>
        <div className="act"><div className="seg">{([['live', 'Live claims'], ['history', 'Imported history']] as const).map(([k, l]) => (
          <button key={k} className={cls(scope === k && 'on')} onClick={() => { setScope(k); setStatus(''); }}>{l}</button>))}</div></div></div>
      <Card><StatusLine counts={data.statuses} pick={status} onPick={(s) => setStatus(status === s ? '' : s)} /></Card>
      <div className="row wrap gap8">
        <input className="inp" style={{ maxWidth: 320 }} placeholder="Search patient, claim or IP number" value={q} onChange={(e) => setQ(e.target.value)} />
        <select className="inp" style={{ maxWidth: 220 }} value={payer} onChange={(e) => setPayer(e.target.value)}><option value="">All payers</option>{payers.map((p) => <option key={p}>{p}</option>)}</select>
        {(status || payer || q) && <button className="lnk sm" onClick={() => { setStatus(''); setPayer(''); setQ(''); }}>Clear filters</button>}
        <span className="grow" /><span className="sm muted">{rows.length} of {data.claims.length}</span>
      </div>
      <Card flush><Table cols={cols} rows={rows} onRow={(c) => openClaim(c.id)} rowKey={(c) => c.id}
        empty={<Empty t={data.claims.length ? 'No claims match' : 'No claims yet'}>{data.claims.length ? 'Change the filters.' : 'Claims appear here as soon as the desk admits a patient or a document arrives.'}</Empty>} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ one claim
function ClaimView({ id }: { id: string }) {
  const { go } = useApp();
  const { data: c, err } = useLoad<any>(() => call(`/product/claims/${id}`), [id], 20000);
  const [tab, setTab] = useState('log');
  if (!c) return err ? <Card><Empty t="This claim can't be opened" action={<Btn onClick={() => go('claims')}>Back to claims</Btn>}>{err}</Empty></Card> : null;
  const verify = c.documents.reduce((a: number, d: any) => a + (d.fields || []).filter((f: any) => f.needs_review && !f.confirmed).length, 0);
  const openFlags = c.flags.filter((f: any) => f.status === 'open').length;
  const openQ = c.queries.filter((q: any) => q.status !== 'answered').length;
  const age = c.dob ? Math.floor((Date.now() - new Date(c.dob).getTime()) / 3.15576e10) : null;
  const T: Record<string, ReactNode> = {
    log: <EngineLog c={c} />, ing: <TabIngestion c={c} />, rec: <TabRecord c={c} />, scrub: <TabScrubber c={c} />,
    res: <TabResolution c={c} />, track: <TabTracking c={c} />, q: <TabQuery c={c} />, know: <TabKnowledge c={c} />,
  };
  return (
    <div className="stack">
      <div>
        <button className="lnk sm row" onClick={() => go('claims')}><Icon n="left" s={13} />Claims</button>
        <div className="ph" style={{ marginBottom: 0, marginTop: 6 }}><div className="grow">
          <div className="row wrap"><h1>{c.patient}</h1><Pill tone={TONE[c.status]} title="Where this claim stands on the status line kept by the Claim Record">{c.status}</Pill>
            <Pill tone="line">{c.stage_label}</Pill>{c.run_mode !== 'assist' && <Pill tone="warn">{c.run_mode}</Pill>}{c.import_id && <Pill tone="line">Imported history</Pill>}</div>
          <p>{[age != null ? `${age} years` : null, c.sex === 'F' ? 'female' : c.sex === 'M' ? 'male' : null, c.provisional_dx || c.procedure_id, c.payer,
            c.treating_doctor, c.room_category, c.ip_no || c.case_number].filter(Boolean).join(' · ')}</p></div></div>
      </div>
      <Card><div className="steps">{c.steps.map((s: any) => (
        <div key={s.l} className={cls('step', s.st)} title={s.l + (s.note ? ': ' + s.note : '')}><i /><b>{s.l}</b><span>{s.note}</span></div>))}</div></Card>
      <div className="claimgrid">
        <div className="stack" style={{ minWidth: 0 }}>
          <Tabs v={tab} on={setTab} tabs={[['log', 'Engine log'], ['ing', '1 Ingestion', verify, true], ['rec', '2 Record'], ['scrub', '3 Scrubber', openFlags, true],
            ['res', '4 Resolution'], ['track', '5 Tracking'], ['q', '6 Query', openQ, openQ > 0], ['know', '7 Knowledge']]} />
          {T[tab]}
        </div>
        <div className="stack">
          <Card title="Next step"><div className="row gap8"><Who a={c.next.who === 'none' ? 'engine' : c.next.who} /><div className="sm">{c.next.t}</div></div></Card>
          <Card title="Money">
            <dl className="kv">
              <dt>Asked</dt><dd className="num">{Number(c.estimate || c.billed_amount) ? rs(c.estimate || c.billed_amount) : "—"}</dd>
              <dt>Approved</dt><dd className="num">{Number(c.approved_amount) ? rs(c.approved_amount) : '—'}</dd>
              <dt>Settled</dt><dd className="num">{rs(c.settled_amount)}</dd>
              <dt>In the bank</dt><dd className="num">{rs(c.received_amount)}</dd>
              {c.deductions.length > 0 && <><dt>Deducted</dt><dd className="num">{rs(c.deductions.reduce((a: number, d: any) => a + Number(d.amount), 0))}</dd></>}
            </dl>
          </Card>
          <Card title="Waiting on this claim" flush>{c.needs.length ? <div className="list">{c.needs.map((t: any) => <NeedRow key={t.id} t={t} />)}</div>
            : <Empty t="Nothing waiting" />}</Card>
        </div>
      </div>
    </div>
  );
}

function EngineLog({ c }: { c: any }) {
  return <Card flush>{c.events.length ? <div className="list feed">{c.events.map((e: any, i: number) => (
    <div key={i} className="item"><span className="when">{when(e.created_at)}</span><Who a={WHO[e.who] ? e.who : 'engine'} s={22} />
      <div className="grow t">{humanEvent(e.name)}{e.from_stage && e.to_stage && e.from_stage !== e.to_stage ? <span className="muted"> · {e.from_stage} → {e.to_stage}</span> : null}
        {e.note ? <div className="xs muted">{e.note}</div> : null}</div><span className="xs faint nowrap">{dmy(e.created_at)}</span></div>))}</div>
    : <Empty t="Nothing logged yet" />}</Card>;
}

function TabIngestion({ c }: { c: any }) {
  return <div className="stack">{c.documents.length ? c.documents.map((d: any) => (
    <Card key={d.id} title={<>{(d.doc_type || 'document').replace(/_/g, ' ')} <span className="muted sm">· {d.filename}</span></>}
      sub={[`${d.pages || 1} page(s)`, d.channel ? `via ${d.channel}` : null, d.read_method, d.quality != null ? `readability ${pct(d.quality)}` : null,
        d.link_method ? `linked by ${d.link_method.replace('_', ' ')}${d.link_confidence === 'low' ? ' (check)' : ''}` : null].filter(Boolean).join(' · ')} flush>
      {(d.fields || []).length ? <Table cols={[
        { k: 'name', l: 'Field', r: (f: any) => f.name.replace(/_/g, ' ') }, { k: 'value', l: 'Read as', r: (f: any) => <span className="ink">{f.value}</span> },
        { k: 'page', l: 'Page', num: true }, { k: 'conf', l: 'Confidence', num: true, r: (f: any) => <span className={cls('conf', (f.confidence ?? 1) < 0.8 && 'lo')}>{pct(f.confidence ?? 1)}</span> },
        { k: 'st', l: '', r: (f: any) => (f.confirmed ? <Pill tone="ok">Confirmed</Pill> : f.needs_review ? <Pill tone="warn">To verify</Pill> : null) },
      ] as Col<any>[]} rows={d.fields} /> : <div className="pad sm muted">No fields read from this document.</div>}
    </Card>)) : <Card><Empty t="No documents yet">Documents arrive by upload, the claims inbox or WhatsApp.</Empty></Card>}</div>;
}

function TabRecord({ c }: { c: any }) {
  return <Card title="Versions" sub="Every change makes a new version, chained by hash; a filed version is locked and can never change." flush>
    <Table cols={[{ k: 'version', l: 'Version', num: true }, { k: 'reason', l: 'Why', r: (v: any) => humanEvent(v.reason) }, { k: 'stage', l: 'Stage' },
      { k: 'changes', l: 'Changes', num: true }, { k: 'lock', l: '', r: (v: any) => (v.locked ? <Pill tone="solid" icon="lock">{v.filing ? `Filed: ${v.filing}` : 'Locked'}</Pill> : null) },
      { k: 'hash', l: 'Hash', r: (v: any) => <span className="mono xs faint">{v.hash.slice(0, 12)}</span>, cls: 'hide-sm' },
      { k: 'at', l: 'When', r: (v: any) => dmy(v.created_at) }] as Col<any>[]} rows={c.versions} empty={<Empty t="No versions yet" />} /></Card>;
}

function TabScrubber({ c }: { c: any }) {
  const s = c.scrub;
  if (!s) return <Card><Empty t="Not checked yet">The Scrubber runs as soon as the claim has a version.</Empty></Card>;
  return <Card title={`Last check: ${s.stage}`} sub={`${dmy(s.at)} · query risk ${pct(s.query_risk)} · rulebook ${s.rulebook || '—'}`} flush>
    {s.results.length ? <div className="list">{s.results.map((r: any, i: number) => (
      <div key={i} className="item"><Pill tone={r.level === 'red' ? 'bad' : 'warn'}>{r.level === 'red' ? 'Block' : 'Warn'}</Pill>
        <div className="grow"><div className="ink sm" style={{ fontWeight: 500 }}>{r.title}</div>
          {r.detail && <div className="xs muted">{r.detail}</div>}<div className="xs faint">{r.source}</div>
          {r.fix && <div className="xs">Fix: {r.fix}</div>}</div>
        {r.rupees_at_risk ? <span className="num sm">{rs(r.rupees_at_risk)}</span> : null}</div>))}</div>
      : <Empty t="Clean">No red or amber flags on the last check.</Empty>}</Card>;
}

function TabResolution({ c }: { c: any }) {
  return <div className="stack">
    <Card title="Flags" flush><Table cols={[{ k: 'title', l: 'Flag', r: (f: any) => <div><div className="sm ink">{f.title}</div><div className="xs faint">{f.rule_id}</div></div> },
      { k: 'sev', l: 'Severity', r: (f: any) => <Pill tone={f.severity === 'block' ? 'bad' : 'warn'}>{f.severity}</Pill> },
      { k: 'status', l: 'Status', r: (f: any) => <Pill tone={f.status === 'open' ? 'warn' : 'ok'}>{f.status.replace('_', ' ')}</Pill> },
      { k: 'why', l: 'Reason', r: (f: any) => <span className="xs muted">{f.desk_reason || ''}</span>, cls: 'hide-md' }] as Col<any>[]} rows={c.flags} empty={<Empty t="No flags" />} /></Card>
    <Card title="Fixes and sign-offs" flush><div className="list">
      {c.fixes.map((f: any, i: number) => <div key={'f' + i} className="item"><Who a="engine" s={22} /><div className="grow sm">Fix applied for {f.rule_id} <span className="muted">({f.fix_type})</span></div><span className="xs faint">{dmy(f.created_at)}</span></div>)}
      {c.signoffs.map((s: any, i: number) => <div key={'s' + i} className="item"><Who a="desk" s={22} /><div className="grow sm">Signed off by <b>{s.signed_name}</b> ({s.signed_role}) on version {s.version}
        {s.accepted_risk ? <div className="xs muted">Risk accepted: {s.accepted_risk}</div> : null}</div><span className="xs faint">{dmy(s.created_at)}</span></div>)}
      {!c.fixes.length && !c.signoffs.length && <Empty t="No fixes or sign-offs yet" />}</div></Card>
  </div>;
}

function TabTracking({ c }: { c: any }) {
  return <div className="stack">
    <Card title="Clocks" flush><Table cols={[{ k: 'kind', l: 'Clock' }, { k: 'started_at', l: 'Started', r: (k: any) => dmy(k.started_at) },
      { k: 'due_at', l: 'Due', r: (k: any) => dmy(k.due_at) }, { k: 'st', l: '', r: (k: any) => (k.stopped_at ? <Pill tone={k.breached ? 'bad' : 'ok'}>{k.breached ? 'Late' : 'Met'}</Pill> : <Pill tone="warn">Running</Pill>) }] as Col<any>[]}
      rows={c.clocks} empty={<div className="pad sm muted">No clocks.</div>} /></Card>
    <Card title="From the payer" flush><Table cols={[{ k: 'kind', l: 'What', r: (e: any) => humanEvent(e.kind) }, { k: 'amount', l: 'Amount', num: true, r: (e: any) => rs(e.amount) },
      { k: 'reference', l: 'Reference' }, { k: 'received_at', l: 'Received', r: (e: any) => dmy(e.received_at) }] as Col<any>[]} rows={c.payer_events} empty={<div className="pad sm muted">Nothing from the payer yet.</div>} /></Card>
    {c.deductions.length > 0 && <Card title="Deductions" flush><Table cols={[{ k: 'reason_text', l: 'Reason' }, { k: 'reason_code', l: 'Code', r: (d: any) => <span className="mono xs">{d.reason_code}</span> },
      { k: 'cause', l: 'Cause' }, { k: 'amount', l: 'Amount', num: true, r: (d: any) => rs(d.amount) }] as Col<any>[]} rows={c.deductions} /></Card>}
    <Card title="Bank" flush><Table cols={[{ k: 'amount', l: 'Credit', num: true, r: (p: any) => rs(p.amount) }, { k: 'utr', l: 'UTR' }, { k: 'match_method', l: 'Matched by' }, { k: 'status', l: 'Status' }] as Col<any>[]}
      rows={c.payments} empty={<div className="pad sm muted">No bank credit matched yet.</div>} /></Card>
    <Card title="Packets and messages" flush><div className="list">
      {c.packets.map((p: any) => <div key={p.id} className="item"><Icon n="doc" s={15} /><div className="grow sm">Packet for {p.stage}, version {p.claim_version} <span className="mono xs faint">{p.manifest_sha256.slice(0, 12)}</span></div><span className="xs faint">{dmy(p.created_at)}</span></div>)}
      {c.messages.map((m: any, i: number) => <div key={i} className="item"><Icon n="chat" s={15} /><div className="grow sm">{humanEvent(m.kind)} on WhatsApp{m.template ? ` (${m.template})` : ''}</div><Pill tone={m.status === 'refused' || m.status === 'failed' ? 'bad' : 'ok'}>{m.status}</Pill><span className="xs faint">{dmy(m.created_at)}</span></div>)}
      {!c.packets.length && !c.messages.length && <Empty t="Nothing sent yet" />}</div></Card>
  </div>;
}

function TabQuery({ c }: { c: any }) {
  return <div className="stack">
    <Card title="Queries from the payer" flush><Table cols={[{ k: 'r', l: 'Round', num: true, r: (q: any) => q.round_no }, { k: 'text', l: 'Ask', r: (q: any) => <span className="sm">{q.text}</span> },
      { k: 'label', l: 'Kind', r: (q: any) => (q.label || '').replace(/_/g, ' ') }, { k: 'status', l: 'Status', r: (q: any) => <Pill tone={q.status === 'answered' ? 'ok' : 'warn'}>{q.status}</Pill> }] as Col<any>[]}
      rows={c.queries} empty={<Empty t="No queries">A query, if the payer sends one, is split into asks here.</Empty>} /></Card>
    {c.replies.length > 0 && <Card title="Replies" flush><Table cols={[{ k: 'v', l: 'Draft', num: true, r: (r: any) => r.draft_version }, { k: 'subject', l: 'Subject' },
      { k: 'signed', l: 'Signed by', r: (r: any) => r.signed_name || <span className="faint">not yet</span> }, { k: 'sent', l: 'Sent', r: (r: any) => (r.sent_at ? dmy(r.sent_at) : '—') },
      { k: 'outcome', l: 'Outcome', r: (r: any) => r.outcome || '—' }] as Col<any>[]} rows={c.replies} /></Card>}
  </div>;
}

function TabKnowledge({ c }: { c: any }) {
  return <Card title="What the engine knows for this claim">
    <dl className="kv">
      <dt>Rules in force for {c.payer || 'this payer'}</dt><dd>{c.rules_for_payer ?? '—'}</dd>
      <dt>Outcome recorded</dt><dd>{c.outcome ? `${rs(c.outcome.settled)} settled, ${rs(c.outcome.deducted)} deducted` : 'Not yet'}</dd>
      <dt>Deductions classified</dt><dd>{c.deductions.length ? c.deductions.map((d: any) => d.reason_code).join(', ') : '—'}</dd>
    </dl>
  </Card>;
}

// ------------------------------------------------------------------ screens still to come (go 2 and 3)
function Soon({ title, what }: { title: string; what: string }) {
  return <div className="stack"><div className="ph"><div><h1>{title}</h1><p>{what}</p></div></div>
    <Card><Empty t="Being connected to the engine">This screen is part of the next step of the build. The engine already does this work; the screen comes next.</Empty></Card></div>;
}

// ------------------------------------------------------------------ shell
function Side({ route, counts, go }: { route: string; counts: Record<string, number>; go: (r: string) => void }) {
  const on = (k: string) => k === route || (k === 'claims' && route === 'claim');
  return (
    <aside className="side">
      <div className="side-logo"><img src="/aeternix-wordmark.png" alt="Aeternix" /></div>
      <div className="side-prod">Claims Engine</div>
      <nav className="side-nav" aria-label="Sections">{NAV.map(([h, items]) => (
        <div key={h}><div className="side-h">{h}</div>{items.map(([k, l, ic]) => (
          <a key={k} href={'#' + k} className={cls('nav', on(k) && 'on')} onClick={(e) => { e.preventDefault(); go(k); }}>
            {ic[0] === 'n' && ic.length === 2 ? <span className="navno">{ic[1]}</span> : <Icon n={ic} />}<span>{l}</span>
            {counts[k] ? <span className="cnt">{counts[k]}</span> : null}</a>))}</div>))}</nav>
    </aside>
  );
}

function App({ me, signOut }: { me: any; signOut: () => void }) {
  const [loc, setLoc] = useState<Route>(() => parse(window.location.hash));
  useEffect(() => { const f = () => setLoc(parse(window.location.hash)); window.addEventListener('hashchange', f); return () => window.removeEventListener('hashchange', f); }, []);
  const go = useCallback((r: string) => { window.location.hash = r; window.scrollTo(0, 0); }, []);
  const openClaim = useCallback((id: string) => go('claim-' + id), [go]);
  const { data: room } = useLoad<any>(() => call('/product/engine-room'), [], 30000);
  const counts = room ? { needs: room.needs_total, ...Object.fromEntries(Object.entries(room.engines).map(([k, v]: any) => [k, v.waiting])) } : {};
  const { route, arg } = loc;
  const page = route === 'engine' ? <EngineRoom /> : route === 'needs' ? <Needs /> : route === 'claims' ? <Claims arg={arg} /> : route === 'claim' && arg ? <ClaimView id={arg} />
    : <Soon title={NAV.flatMap(([, i]) => i).find(([k]) => k === route)?.[1] || 'Engine room'} what={ENGINES.find((e) => e.id === route)?.job || ''} />;
  return (
    <Ctx.Provider value={{ go, openClaim, me, counts }}>
      <div className="app">
        <Side route={route} counts={counts} go={go} />
        <div className="main">
          <header className="topbar">
            <span className="grow ell sm muted">{me.hospital?.name}</span>
            <span className="chip"><span className="dot" /><span>{new Date().toLocaleDateString('en-IN', { weekday: 'short', day: 'numeric', month: 'short' })}</span></span>
            <span className="sm hide-sm">{me.name} · {WHO[me.role] || me.staff_role || me.role}</span>
            <button className="btn sm" onClick={signOut}>Sign out</button>
          </header>
          <main className="page" id="page"><div className="wrap" key={route + (arg || '')}>{page}</div></main>
        </div>
      </div>
    </Ctx.Provider>
  );
}

function Login() {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  async function submit(e: React.FormEvent) {
    e.preventDefault(); setBusy(true); setErr('');
    const { error } = await supabase.auth.signInWithPassword({ email, password });
    if (error) setErr(error.message);
    setBusy(false);
  }
  return (
    <div style={{ minHeight: '100vh', display: 'grid', placeItems: 'center', background: 'var(--side)' }}>
      <form onSubmit={submit} className="card" style={{ width: 360, padding: 24 }}>
        <img src="/aeternix-wordmark.png" alt="Aeternix" style={{ height: 14, filter: 'invert(1)', marginBottom: 6 }} />
        <h2 style={{ fontFamily: 'var(--serif)', margin: '6px 0 16px' }}>Claims Engine</h2>
        <label className="sm muted">Email</label><input className="inp" style={{ width: '100%', marginBottom: 10 }} type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoFocus />
        <label className="sm muted">Password</label><input className="inp" style={{ width: '100%', marginBottom: 14 }} type="password" value={password} onChange={(e) => setPassword(e.target.value)} />
        <Err msg={err} />
        <button className="btn pri" style={{ width: '100%' }} disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
      </form>
    </div>
  );
}

function Root() {
  const [session, setSession] = useState<Session | null | undefined>(undefined);
  const [me, setMe] = useState<any>(null);
  const [err, setErr] = useState('');
  useEffect(() => {
    supabase.auth.getSession().then(({ data }) => setSession(data.session));
    const { data: sub } = supabase.auth.onAuthStateChange((_e, s) => setSession(s));
    return () => sub.subscription.unsubscribe();
  }, []);
  useEffect(() => {
    if (!session) return;
    call('/me').then(setMe).catch((e) => {
      if (HOSPITAL) { HOSPITAL = ''; localStorage.removeItem('ax.console.hospital'); call('/me').then(setMe).catch((e2) => setErr(e2.message)); return; }
      setErr(e.message);
    });
  }, [session]);
  if (session === undefined) return null;
  if (!session) return <Login />;
  if (!me) return <div style={{ padding: 40 }} className="muted">{err || 'Starting the engines…'}</div>;
  return <App me={me} signOut={() => supabase.auth.signOut()} />;
}

ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><Root /></React.StrictMode>);
