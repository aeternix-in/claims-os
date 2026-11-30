/** Aeternix internal console (/console/): Replay imports, the review queue and Replay runs. Staff only: hospitals
 * never see this page. Signs in with Supabase; who you are and which hospitals you may act in come from GET /me. */
import React, { useCallback, useEffect, useState } from 'react';
import ReactDOM from 'react-dom/client';
import '../app/index.css';
import Login from '../app/screens/Login';
import { supabase } from '../app/lib/api';
import type { Session } from '@supabase/supabase-js';

const ENGINE = import.meta.env.VITE_ENGINE_URL as string;
let HOSPITAL = localStorage.getItem('ax.console.hospital') || '';

async function call<T = any>(path: string, init: RequestInit = {}, raw = false): Promise<T> {
  const { data } = await supabase.auth.getSession();
  const headers: Record<string, string> = { Authorization: `Bearer ${data.session?.access_token ?? ''}` };
  if (HOSPITAL) headers['X-Hospital'] = HOSPITAL;
  if (init.body && !(init.body instanceof FormData)) headers['Content-Type'] = 'application/json';
  const res = await fetch(`${ENGINE}${path}`, { ...init, headers: { ...headers, ...(init.headers as any) } });
  if (raw && res.ok) return res as any;
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const d = body.detail;
    throw new Error(d?.message ?? (typeof d === 'string' ? d : res.statusText));
  }
  return body;
}
const post = (p: string, b?: unknown) => call(p, { method: 'POST', body: b === undefined ? undefined : JSON.stringify(b) });
const rs = (n: any) => (n == null ? '—' : '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 0 }));
const pct = (x: any) => (x == null ? '—' : `${Math.round(x * 100)}%`);
const ci = (x: any) => (x ? ` (${Math.round(x[0] * 100)}–${Math.round(x[1] * 100)}%)` : '');
const day = (d: any) => (d ? new Date(d).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: '2-digit' }) : '—');

function useLoad<T>(fn: () => Promise<T>, deps: any[]) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState('');
  const reload = useCallback(() => { fn().then(setData).catch((e) => setErr(e.message)); }, deps); // eslint-disable-line
  useEffect(reload, [reload]);
  return { data, err, reload };
}

function Err({ msg }: { msg: string }) { return msg ? <div className="my-2 rounded bg-red-50 px-3 py-2 text-[13px] text-red-700">{msg}</div> : null; }

/** Runs queued jobs now, so an operator doesn't wait for the worker poll. */
async function runJobs() { try { await post('/jobs/run'); } catch { /* the worker will pick them up */ } }

// ------------------------------------------------------------------ Imports
function Imports({ open }: { open: (id: string) => void }) {
  const { data, err, reload } = useLoad<any[]>(() => call('/imports'), []);
  const [busy, setBusy] = useState(false);
  const [e2, setE2] = useState('');
  async function upload(f: File | undefined) {
    if (!f) return;
    setBusy(true); setE2('');
    try {
      const fd = new FormData(); fd.append('file', f);
      const r: any = await call('/imports', { method: 'POST', body: fd });
      await runJobs(); reload(); open(r.import_id);
    } catch (e: any) { setE2(e.message); }
    setBusy(false);
  }
  return (
    <div>
      <div className="mb-4 flex items-center gap-3">
        <h1 className="font-serif text-[26px]">Imports</h1>
        <label className="btn btn-primary ml-auto cursor-pointer">{busy ? 'Uploading…' : 'Upload bundle (ZIP)'}
          <input type="file" accept=".zip" className="hidden" disabled={busy} onChange={(e) => upload(e.target.files?.[0])} /></label>
      </div>
      <p className="mb-3 text-[13px] text-ink-3">One ZIP per hospital hand-over: claim folders of PDFs, the TPA/insurer register (CSV) and the bank statement (CSV).</p>
      <Err msg={err || e2} />
      <div className="card divide-y">
        {(data ?? []).map((i) => (
          <button key={i.id} onClick={() => open(i.id)} className="flex w-full items-center gap-4 px-4 py-3 text-left hover:bg-surface-2">
            <div className="flex-1"><div className="font-medium">{i.filename}</div><div className="text-[12px] text-ink-3">{day(i.created_at)}</div></div>
            <div className="text-[13px] text-ink-2">{i.summary ? `${i.summary.claims} claims · ${i.summary.complete} complete` : ''}</div>
            <Status s={i.status} />
          </button>
        ))}
        {data && !data.length && <div className="px-4 py-6 text-ink-3">No imports yet.</div>}
      </div>
    </div>
  );
}

function Status({ s }: { s: string }) {
  const c = s === 'built' ? 'bg-good-soft text-good' : s === 'needs_mapping' || s === 'failed' ? 'bg-red-50 text-red-700' : 'bg-surface-3 text-ink-2';
  return <span className={`rounded px-2 py-0.5 text-[12px] font-medium ${c}`}>{s.replace('_', ' ')}</span>;
}

function Mapping({ imp, done }: { imp: any; done: () => void }) {
  const need = imp.mapping_needed;
  const [m, setM] = useState<Record<string, string>>(need.guess || {});
  const [err, setErr] = useState('');
  async function save() {
    setErr('');
    try {
      await call(`/imports/${imp.id}/mapping`, { method: 'PUT', body: JSON.stringify({ name: imp.filename, columns: Object.fromEntries(Object.entries(m).filter(([, v]) => v)) }) });
      await runJobs(); done();
    } catch (e: any) { setErr(e.message); }
  }
  return (
    <div className="card mb-4 p-4">
      <div className="mb-1 font-medium">The register's columns weren't recognised</div>
      <p className="mb-3 text-[13px] text-ink-3">Say which column holds what. Required: {need.required.join(', ')}. Saved for this export format.</p>
      <div className="grid grid-cols-2 gap-2 md:grid-cols-3">
        {need.canonical.map((k: string) => (
          <label key={k} className="text-[13px]"><span className="label">{k.replace('_', ' ')}</span>
            <select className="input w-full" value={m[k] || ''} onChange={(e) => setM({ ...m, [k]: e.target.value })}>
              <option value="">—</option>{need.columns.map((c: string) => <option key={c}>{c}</option>)}
            </select></label>
        ))}
      </div>
      <Err msg={err} />
      <button className="btn btn-primary mt-3" onClick={save}>Save mapping and continue</button>
    </div>
  );
}

function ImportView({ id, back, tab, setTab }: { id: string; back: () => void; tab: string; setTab: (t: string) => void }) {
  const { data: imp, err, reload } = useLoad<any>(() => call(`/imports/${id}`), [id]);
  useEffect(() => {                       // keep refreshing while jobs run
    if (!imp || ['built', 'needs_mapping', 'failed'].includes(imp.status)) return;
    const t = setTimeout(() => { runJobs().then(reload); }, 1500);
    return () => clearTimeout(t);
  }, [imp, reload]);
  if (!imp) return <Err msg={err} />;
  const s = imp.report?.summary;
  return (
    <div>
      <button className="btn-ghost mb-2 text-[13px]" onClick={back}>← Imports</button>
      <div className="mb-3 flex items-center gap-3"><h1 className="font-serif text-[26px]">{imp.filename}</h1><Status s={imp.status} /></div>
      {imp.status === 'needs_mapping' && <Mapping imp={imp} done={reload} />}
      {!['built', 'needs_mapping'].includes(imp.status) && (
        <div className="card mb-4 p-4 text-[13px]">{imp.jobs.map((j: any, k: number) => <div key={k}>{j.kind} — {j.status}{j.error ? `: ${j.error}` : ''}</div>)}</div>)}
      {s && <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Tile label="Claims" value={s.claims} sub={`${s.complete} with a complete outcome`} />
        <Tile label="Deducted" value={rs(s.deducted)} sub={`${rs(s.preventable_deducted)} preventable`} />
        <Tile label="To decide" value={s.conflicts + s.documents_unlinked} sub={`${s.conflicts} conflicts · ${s.documents_unlinked} unlinked`} />
        <Tile label="Paid, matched to bank" value={s.paid_matched} sub={`of ${s.claims}`} />
      </div>}
      {imp.status === 'built' && <>
        <div className="mb-3 flex gap-1 border-b">{['claims', 'review', 'replay'].map((t) =>
          <button key={t} onClick={() => setTab(t)} className={`px-3 py-2 text-[14px] capitalize ${tab === t ? 'border-b-2 border-ink font-medium' : 'text-ink-3'}`}>{t === 'replay' ? 'Replay runs' : t}</button>)}</div>
        {tab === 'claims' && <Claims id={id} />}
        {tab === 'review' && <Review id={id} onChange={reload} />}
        {tab === 'replay' && <Runs id={id} />}
      </>}
    </div>
  );
}

function Tile({ label, value, sub }: { label: string; value: any; sub?: string }) {
  return <div className="card p-4"><div className="label">{label}</div><div className="num text-[22px]">{value}</div>{sub && <div className="text-[12px] text-ink-3">{sub}</div>}</div>;
}

function Claims({ id }: { id: string }) {
  const { data, err } = useLoad<any[]>(() => call(`/imports/${id}/cases`), [id]);
  return (
    <div className="card overflow-x-auto"><Err msg={err} />
      <table className="w-full text-[13px]"><thead className="text-left text-ink-3"><tr>
        {['Claim', 'Patient', 'Payer', 'Admitted', 'Billed', 'Settled', 'Deducted', 'Received', 'Docs', ''].map((h) => <th key={h} className="px-3 py-2 font-medium">{h}</th>)}</tr></thead>
        <tbody className="divide-y">{(data ?? []).map((c) => (
          <tr key={c.id}><td className="px-3 py-2 font-mono">{c.claim_no}</td><td className="px-3">{c.patient}</td><td className="px-3">{c.payer}</td>
            <td className="px-3">{day(c.admitted_at)}</td><td className="num px-3">{rs(c.billed_amount)}</td><td className="num px-3">{rs(c.settled)}</td>
            <td className="num px-3">{rs(c.deducted)}</td><td className="num px-3">{rs(c.received)}</td><td className="px-3">{c.documents}</td>
            <td className="px-3 text-[12px]">{c.conflicts ? <span className="text-red-700">conflict</span> : c.low_links ? <span className="text-accent">check link</span> : c.complete ? '' : 'incomplete'}</td></tr>))}</tbody></table>
    </div>
  );
}

// ------------------------------------------------------------------ Review queue
function Review({ id, onChange }: { id: string; onChange: () => void }) {
  const { data: q, err, reload } = useLoad<any>(() => call(`/imports/${id}/review`), [id]);
  const [e2, setE2] = useState('');
  async function act(p: string, body: unknown) {
    setE2('');
    try { await post(p, body); await runJobs(); reload(); onChange(); } catch (e: any) { setE2(e.message); }
  }
  if (!q) return <Err msg={err} />;
  const n = q.counts;
  return (
    <div className="space-y-6"><Err msg={e2} />
      <Section title="Documents to link" count={n.documents + n.low_links} hint="Not linked, or linked only by patient name and admission date (low confidence). Confirm or pick the claim.">
        {q.documents.map((d: any) => <DocRow key={d.id} d={d} act={(cid: string | null) => act(`/imports/${id}/documents/${d.id}/link`, { case_id: cid })} />)}
      </Section>
      <Section title="Outcome conflicts" count={n.conflicts} hint="The settlement letter and the register disagree. Say which is right.">
        {q.conflicts.map((c: any) => c.conflicts.map((x: any, k: number) => (
          <div key={c.case_id + k} className="flex flex-wrap items-center gap-3 px-4 py-3 text-[13px]">
            <span className="font-mono">{c.claim_no}</span><span className="text-ink-3">{x.field}</span>
            {x.letter != null && <button className="btn" onClick={() => act(`/imports/${id}/cases/${c.case_id}/resolve`, { field: x.field, value: x.letter })}>Letter: {x.letter}</button>}
            {x.register != null && <button className="btn" onClick={() => act(`/imports/${id}/cases/${c.case_id}/resolve`, { field: x.field, value: x.register })}>Register: {x.register}</button>}
            {x.note && <span className="text-ink-3">{x.note}</span>}
          </div>)))}
      </Section>
      <Section title="Bank credits not matched" count={n.credits} hint="The matcher only matches when exactly one answer fits. Pick the claims this credit paid, or mark it not a claim payment.">
        {q.credits.map((cr: any) => <CreditRow key={cr.id} cr={cr} act={(b: any) => act(`/imports/${id}/credits/${cr.id}/match`, b)} />)}
      </Section>
      <Section title="Deductions to code" count={n.deductions} hint="The rules couldn't code these (or the model did). Your code is used for scoring only.">
        {q.deductions.map((d: any) => (
          <div key={d.id} className="flex flex-wrap items-center gap-3 px-4 py-3 text-[13px]">
            <span className="font-mono">{d.claim_no}</span><span className="num">{rs(d.amount)}</span><span className="flex-1">{d.reason_text}</span>
            <select className="input" defaultValue="" onChange={(e) => e.target.value && act('/labels', { target_type: 'deduction', target_ref: d.id, value: { code: e.target.value } })}>
              <option value="">{d.reason_code} ({d.reason_method})</option>{q.reason_codes.map((c: string) => <option key={c}>{c}</option>)}</select>
          </div>))}
      </Section>
    </div>
  );
}

function Section({ title, count, hint, children }: any) {
  return <div><div className="mb-1 flex items-baseline gap-2"><h2 className="text-[17px] font-medium">{title}</h2><span className="text-ink-3">{count}</span></div>
    <p className="mb-2 text-[12px] text-ink-3">{hint}</p><div className="card divide-y">{count ? children : <div className="px-4 py-3 text-[13px] text-ink-3">Nothing to decide.</div>}</div></div>;
}

function DocRow({ d, act }: { d: any; act: (c: string | null) => void }) {
  const [pick, setPick] = useState(d.case_id || d.candidates[0]?.case_id || '');
  return (
    <div className="flex flex-wrap items-center gap-3 px-4 py-3 text-[13px]">
      <div className="min-w-[260px] flex-1"><div className="font-mono text-[12px]">{d.source_ref}</div>
        <div className="text-ink-3">{d.doc_type} · read: {Object.entries(d.read).map(([k, v]) => `${k} ${v}`).join(', ') || 'nothing identifying'}
          {d.link_method && ` · linked by ${d.link_method} (${d.link_confidence})`}</div></div>
      <select className="input" value={pick} onChange={(e) => setPick(e.target.value)}>
        {d.candidates.map((c: any) => <option key={c.case_id} value={c.case_id}>{c.claim_no} · {c.patient} · {c.doa}{c.score ? ` · ${c.score}` : ''}</option>)}</select>
      <button className="btn btn-primary" onClick={() => act(pick)}>{d.case_id === pick ? 'Confirm' : 'Link'}</button>
      <button className="btn-ghost" onClick={() => act(null)}>Not a claim document</button>
    </div>
  );
}

function CreditRow({ cr, act }: { cr: any; act: (b: any) => void }) {
  const [sel, setSel] = useState<string[]>([]);
  const total = cr.candidates.filter((c: any) => sel.includes(c.case_id)).reduce((a: number, c: any) => a + Number(c.net), 0);
  return (
    <div className="px-4 py-3 text-[13px]">
      <div className="mb-2 flex flex-wrap gap-3"><span>{day(cr.txn_date)}</span><span className="num font-medium">{rs(cr.amount)}</span><span className="flex-1 text-ink-2">{cr.narration}</span></div>
      <div className="flex flex-wrap items-center gap-2">
        {cr.candidates.map((c: any) => (
          <label key={c.case_id} className={`cursor-pointer rounded border px-2 py-1 ${sel.includes(c.case_id) ? 'border-ink' : ''}`}>
            <input type="checkbox" className="mr-1" checked={sel.includes(c.case_id)} onChange={(e) => setSel(e.target.checked ? [...sel, c.case_id] : sel.filter((x) => x !== c.case_id))} />
            {c.claim_no} · {c.payer} · {rs(c.net)}</label>))}
        <button className="btn btn-primary" disabled={!sel.length} onClick={() => act({ case_ids: sel })}>Match{sel.length > 1 ? ` (${rs(total)})` : ''}</button>
        <button className="btn-ghost" onClick={() => act({ ignore: true })}>Not a claim payment</button>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ Replay runs
function Runs({ id }: { id: string }) {
  const { data, err, reload } = useLoad<any[]>(() => call(`/replay/runs?import_id=${id}`), [id]);
  const [open, setOpen] = useState<string | null>(null);
  const [e2, setE2] = useState('');
  useEffect(() => {
    if (!data?.some((r) => r.status === 'running')) return;
    const t = setTimeout(() => runJobs().then(reload), 1500);
    return () => clearTimeout(t);
  }, [data, reload]);
  async function start() {
    setE2('');
    try { const r: any = await post('/replay/runs', { import_id: id }); await runJobs(); reload(); setOpen(r.run_id); } catch (e: any) { setE2(e.message); }
  }
  return (
    <div>
      <div className="mb-3 flex items-center"><p className="flex-1 text-[13px] text-ink-3">A run predicts every claim at four checkpoints, seeing only what existed then. The latest 30% of claims (by admission date) stay hidden until you freeze the run.</p>
        <button className="btn btn-primary" onClick={start}>New run</button></div>
      <Err msg={err || e2} />
      <div className="card divide-y">{(data ?? []).map((r) => (
        <div key={r.id}>
          <button className="flex w-full items-center gap-4 px-4 py-3 text-left text-[13px] hover:bg-surface-2" onClick={() => setOpen(open === r.id ? null : r.id)}>
            <span className="font-mono">{r.id.slice(0, 8)}</span><span>{day(r.created_at)}</span><span className="text-ink-3">code {String(r.commit_sha).slice(0, 8)} · rules {r.rulebook}</span>
            <span className="flex-1" />{r.frozen ? <span className="rounded bg-good-soft px-2 py-0.5 text-good">frozen · holdout {pct(r.holdout_catch)}</span> : <Status s={r.status} />}
          </button>
          {open === r.id && r.status === 'done' && <RunView id={r.id} onChange={reload} />}
        </div>))}
        {data && !data.length && <div className="px-4 py-6 text-ink-3">No runs yet.</div>}</div>
    </div>
  );
}

function Metrics({ m, title }: { m: any; title: string }) {
  if (!m) return null;
  return (
    <div className="mb-4"><div className="mb-2 font-medium">{title} <span className="text-[12px] font-normal text-ink-3">{m.claims} claims{m.small_sample ? ' · fewer than 100: read the ranges' : ''}</span></div>
      <div className="mb-2 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Tile label="Preventable ₹ caught" value={pct(m.catch_rate_rupees)} sub={`${rs(m.caught_rupees)} of ${rs(m.preventable_rupees)}`} />
        <Tile label="Flagged → then cut" value={pct(m.claim_precision)} sub={ci(m.claim_precision_ci)} />
        <Tile label="Cut → was flagged" value={pct(m.claim_recall)} sub={ci(m.claim_recall_ci)} />
        <Tile label="Queried → had a doc flag" value={pct(m.query.recall)} sub={ci(m.query.recall_ci)} />
      </div>
      <table className="text-[13px]"><tbody>{Object.entries(m.by_reason).map(([k, b]: any) => (
        <tr key={k}><td className="pr-4 font-mono text-[12px]">{k}</td><td className="pr-4">{b.caught}/{b.deductions} caught</td><td className="num">{rs(b.rupees_caught)} of {rs(b.rupees)}</td></tr>))}</tbody></table>
    </div>
  );
}

function RunView({ id, onChange }: { id: string; onChange: () => void }) {
  const { data: r, err, reload } = useLoad<any>(() => call(`/replay/runs/${id}`), [id]);
  const [e2, setE2] = useState('');
  async function freeze() {
    if (!confirm('Freeze this run and score the held-out claims? This is done once; later changes need a new run.')) return;
    try { await post(`/replay/runs/${id}/freeze`); reload(); onChange(); } catch (e: any) { setE2(e.message); }
  }
  async function pdf() {
    const res: Response = await call(`/replay/runs/${id}/report.pdf`, {}, true);
    window.open(URL.createObjectURL(await res.blob()), '_blank');
  }
  if (!r) return <div className="px-4 pb-4"><Err msg={err} /></div>;
  return (
    <div className="bg-surface-2 px-4 py-4"><Err msg={e2} />
      {r.frozen && <Metrics m={r.holdout?.final_filed} title="Held-out claims, at final filing (frozen: the number to quote)" />}
      <Metrics m={r.dev} title="Development claims, at final filing (rules were tuned on these)" />
      <div className="flex gap-2">{!r.frozen && <button className="btn btn-primary" onClick={freeze}>Freeze and score holdout</button>}
        <button className="btn" onClick={pdf}>Report PDF</button></div>
      {r.frozen && <div className="mt-2 font-mono text-[11px] text-ink-3">metrics sha256 {r.metrics_sha256}</div>}
    </div>
  );
}

// ------------------------------------------------------------------ shell
function Console() {
  const [session, setSession] = useState<Session | null | undefined>(undefined);
  const [me, setMe] = useState<any>(null);
  const [err, setErr] = useState('');
  const [view, setView] = useState<{ imp?: string; tab: string }>({ tab: 'claims' });
  useEffect(() => {
    supabase.auth.getSession().then(({ data }) => setSession(data.session));
    const { data: sub } = supabase.auth.onAuthStateChange((_e, s) => setSession(s));
    return () => sub.subscription.unsubscribe();
  }, []);
  const loadMe = useCallback(() => {
    call('/me').then((m) => { setMe(m); setErr(''); }).catch((e) => {
      if (HOSPITAL) { HOSPITAL = ''; localStorage.removeItem('ax.console.hospital'); call('/me').then(setMe).catch((e2) => setErr(e2.message)); return; }
      setErr(e.message);
    });
  }, []);
  useEffect(() => { if (session) loadMe(); }, [session, loadMe]);
  if (session === undefined) return <div className="grid min-h-screen place-items-center text-ink-3">Loading…</div>;
  if (!session) return <Login />;
  if (!me) {
    return <div className="grid min-h-screen place-items-center px-4 text-center">
      <div><p className="mb-3 text-ink-2">{err || 'Loading…'}</p>
        {err && <HospitalPicker onPick={loadMe} />}
        <button className="btn-ghost mt-3" onClick={() => supabase.auth.signOut()}>Sign out</button></div></div>;
  }
  if (!me.staff_role && !['admin', 'owner'].includes(me.role)) {
    return <div className="grid min-h-screen place-items-center text-ink-2">This console is for Aeternix staff.</div>;
  }
  return (
    <div className="min-h-screen bg-surface">
      <header className="flex items-center gap-4 bg-rail px-5 py-3 text-white">
        <span className="font-serif text-[18px]">Aeternix console</span>
        {me.grants?.length > 1 ? (
          <select className="rounded bg-white/10 px-2 py-1 text-[13px]" value={me.hospital.id}
            onChange={(e) => { HOSPITAL = e.target.value; localStorage.setItem('ax.console.hospital', HOSPITAL); setView({ tab: 'claims' }); loadMe(); }}>
            {me.grants.map((g: any) => <option key={g.id} value={g.id} className="text-black">{g.name}</option>)}</select>
        ) : <span className="text-[13px] opacity-80">{me.hospital?.name}</span>}
        <span className="flex-1" /><span className="text-[13px] opacity-80">{me.name} · {me.staff_role || me.role}</span>
        <button className="text-[13px] underline opacity-80" onClick={() => supabase.auth.signOut()}>Sign out</button>
      </header>
      <main className="mx-auto max-w-6xl px-5 py-6">
        {view.imp ? <ImportView id={view.imp} back={() => setView({ tab: 'claims' })} tab={view.tab} setTab={(t) => setView({ ...view, tab: t })} />
          : <Imports open={(id) => setView({ imp: id, tab: 'claims' })} />}
      </main>
    </div>
  );
}

/** Shown when /me asks which hospital: staff with several grants pick one. */
function HospitalPicker({ onPick }: { onPick: () => void }) {
  const [grants, setGrants] = useState<any[]>([]);
  useEffect(() => {
    (async () => {
      const { data } = await supabase.auth.getSession();
      const res = await fetch(`${ENGINE}/me`, { headers: { Authorization: `Bearer ${data.session?.access_token ?? ''}` } });
      const b = await res.json().catch(() => ({}));
      setGrants(b.detail?.grants ?? []);
    })();
  }, []);
  if (!grants.length) return null;
  return <div className="flex flex-col gap-2">{grants.map((g) => (
    <button key={g.id} className="btn" onClick={() => { HOSPITAL = g.id; localStorage.setItem('ax.console.hospital', g.id); onPick(); }}>{g.name}</button>))}</div>;
}

ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><Console /></React.StrictMode>);
