/** Aeternix internal console (/console/): Replay imports, the review queue and Replay runs. Staff only: hospitals
 * never see this page. Signs in with Supabase; who you are and which hospitals you may act in come from GET /me. */
import React, { useCallback, useEffect, useState } from 'react';
import ReactDOM from 'react-dom/client';
import '../app/index.css';
import Login from '../app/screens/Login';
import { supabase } from '../app/lib/api';
import type { Session } from '@supabase/supabase-js';

const ENGINE = import.meta.env.VITE_ENGINE_URL as string;
const EMBED = new URLSearchParams(window.location.search).has('embed');   // shown inside the product UI: no header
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
        <div className="card mb-4 p-4 text-[13px]">
          {imp.progress?.total > 0 && <Bar done={imp.progress.done} total={imp.progress.total} label="files read" />}
          {imp.jobs.map((j: any, k: number) => <div key={k}>{STEP[j.kind] ?? j.kind}: {j.status}{j.error ? ` (${j.error})` : ''}</div>)}
        </div>)}
      {s && <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Tile label="Claims" value={s.claims} sub={`${s.complete} with a complete outcome`} />
        <Tile label="Deducted" value={rs(s.deducted)} sub={`${rs(s.preventable_deducted)} preventable`} />
        <Tile label="To decide" value={s.conflicts + s.documents_unlinked} sub={`${s.conflicts} conflicts · ${s.documents_unlinked} unlinked`} />
        <Tile label="Paid, matched to bank" value={s.paid_matched} sub={`of ${s.claims}`} />
      </div>}
      {imp.status === 'built' && <>
        <div className="mb-3 flex gap-1 border-b">{['claims', 'review', 'labelling', 'replay'].map((t) =>
          <button key={t} onClick={() => setTab(t)} className={`px-3 py-2 text-[14px] capitalize ${tab === t ? 'border-b-2 border-ink font-medium' : 'text-ink-3'}`}>{t === 'replay' ? 'Replay runs' : t}</button>)}</div>
        {tab === 'claims' && <Claims id={id} toReview={() => setTab('review')} />}
        {tab === 'review' && <Review id={id} onChange={reload} />}
        {tab === 'replay' && <Runs id={id} />}
        {tab === 'labelling' && <Labelling id={id} />}
      </>}
    </div>
  );
}

const STEP: Record<string, string> = {
  'replay.unpack': 'Unpack the bundle', 'replay.parse_register': 'Read the register', 'replay.ingest': 'Read every document',
  'replay.link': 'Link documents to claims', 'replay.outcomes': 'Build outcomes (letters, register, bank)', 'replay.report': 'Write the report',
};

function Bar({ done, total, label }: { done: number; total: number; label: string }) {
  const p = total ? Math.round((done / total) * 100) : 0;
  return (
    <div className="mb-3">
      <div className="mb-1 flex justify-between text-[12px] text-ink-3"><span>{done} of {total} {label}</span><span>{p}%</span></div>
      <div style={{ height: 8, background: '#e7e5e4', borderRadius: 4 }}><div style={{ width: `${p}%`, height: 8, background: '#1c1917', borderRadius: 4, transition: 'width .4s' }} /></div>
    </div>
  );
}

function Tile({ label, value, sub }: { label: string; value: any; sub?: string }) {
  return <div className="card p-4"><div className="label">{label}</div><div className="num text-[22px]">{value}</div>{sub && <div className="text-[12px] text-ink-3">{sub}</div>}</div>;
}

function Claims({ id, toReview }: { id: string; toReview: () => void }) {
  const { data, err } = useLoad<any[]>(() => call(`/imports/${id}/cases`), [id]);
  return (
    <div className="card overflow-x-auto"><Err msg={err} />
      <table className="w-full text-[13px]"><thead className="text-left text-ink-3"><tr>
        {['Claim', 'Patient', 'Payer', 'Admitted', 'Billed', 'Settled', 'Deducted', 'Received', 'Docs', ''].map((h) => <th key={h} className="px-3 py-2 font-medium">{h}</th>)}</tr></thead>
        <tbody className="divide-y">{(data ?? []).map((c) => (
          <tr key={c.id}><td className="px-3 py-2 font-mono">{c.claim_no}</td><td className="px-3">{c.patient}</td><td className="px-3">{c.payer}</td>
            <td className="px-3">{day(c.admitted_at)}</td><td className="num px-3">{rs(c.billed_amount)}</td><td className="num px-3">{rs(c.settled)}</td>
            <td className="num px-3">{rs(c.deducted)}</td><td className="num px-3">{rs(c.received)}</td><td className="px-3">{c.documents}</td>
            <td className="px-3 text-[12px]">{c.conflicts ? <button className="text-red-700 underline" onClick={toReview}>conflict: resolve</button>
              : c.low_links ? <button className="text-accent underline" onClick={toReview}>check link</button> : c.complete ? '' : 'incomplete'}</td></tr>))}</tbody></table>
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
      <button className="btn" onClick={() => openDoc(d.id)}>View page</button>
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

/** Opens the original document (PDF or image) from the engine, with the staff token. */
async function docUrl(id: string): Promise<string> {
  const res: Response = await call(`/documents/${id}/file`, {}, true);
  if ((res.headers.get('content-type') || '').includes('json')) return (await res.json()).url;
  return URL.createObjectURL(await res.blob());
}
async function openDoc(id: string) { window.open(await docUrl(id), '_blank'); }

// ------------------------------------------------------------------ Blind labelling
function Labelling({ id }: { id: string }) {
  const [n, setN] = useState<any>(null);
  const [url, setUrl] = useState('');
  const [val, setVal] = useState('');
  const [reveal, setReveal] = useState<any>(null);
  const [err, setErr] = useState('');
  const { data: acc, reload: reloadAcc } = useLoad<any>(() => call(`/labelling/accuracy?import_id=${id}`), [id]);
  const next = useCallback(async () => {
    setErr(''); setReveal(null); setVal('');
    try {
      const r = await call(`/labelling/next?import_id=${id}`); setN(r);
      if (r.field) setUrl(await docUrl(r.field.document_id) + `#page=${r.field.page}`);
    } catch (e: any) { setErr(e.message); }
  }, [id]);
  useEffect(() => { next(); }, [next]);
  async function save() {
    try {
      await post('/labels', { target_type: 'field', target_ref: n.field.id, value: { value: val } });
      const r = await call(`/labelling/reveal/${n.field.id}`);
      if (r.bbox) {
        const res: Response = await call(`/documents/${n.field.document_id}/pages/${n.field.page}.png`, {}, true);
        r.png = URL.createObjectURL(await res.blob());
      }
      setReveal(r); reloadAcc();
    } catch (e: any) { setErr(e.message); }
  }
  const f = n?.field;
  return (
    <div>
      <p className="mb-3 text-[13px] text-ink-3">Read the value off the page yourself. The engine's reading is hidden until you save, so it can't steer you. These labels measure reading accuracy; engines never see them.</p>
      <Err msg={err} />
      {n && !f && <div className="card p-4 text-ink-3">Nothing left to label in this import ({n.done} done).</div>}
      {f && <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0,1fr) 340px', gap: 16 }}>
        <div className="card overflow-hidden">
          {reveal?.png ? (
            <div style={{ position: 'relative' }}>
              <img alt="page" src={reveal.png} style={{ width: '100%', display: 'block' }} />
              <div title="Where the engine read it" style={{ position: 'absolute', left: `${reveal.bbox[0] * 100}%`, top: `${reveal.bbox[1] * 100}%`,
                width: `${(reveal.bbox[2] - reveal.bbox[0]) * 100}%`, height: `${(reveal.bbox[3] - reveal.bbox[1]) * 100}%`,
                outline: '2px solid #d97706', background: 'rgba(217,119,6,.15)', borderRadius: 2 }} />
            </div>
          ) : f.mime === 'application/pdf' || !f.mime?.startsWith('image/')
            ? <iframe title="page" src={url} style={{ width: '100%', height: 720, border: 0 }} />
            : <img alt="page" src={url} style={{ width: '100%' }} />}
          <details className="border-t px-3 py-2 text-[12px]"><summary className="cursor-pointer text-ink-3">Page text</summary><pre className="whitespace-pre-wrap">{f.page_text}</pre></details>
        </div>
        <div className="card h-fit p-4">
          <div className="label">{f.doc_type} · page {f.page} · {f.filename}</div>
          <div className="mb-2 text-[18px] font-medium">{f.name.replace(/_/g, ' ')}</div>
          <input className="input mb-2 w-full" autoFocus value={val} disabled={!!reveal} onChange={(e) => setVal(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && val && !reveal && save()} placeholder="As printed on the page" />
          {!reveal ? <button className="btn btn-primary w-full" disabled={!val} onClick={save}>Save</button> : <>
            <div className={`mb-2 rounded px-3 py-2 text-[13px] ${reveal.agree ? 'bg-good-soft text-good' : 'bg-red-50 text-red-700'}`}>
              {reveal.agree ? 'Engine agrees' : <>Engine read: <b>{reveal.engine ?? '—'}</b></>}
              {reveal.bbox ? <div className="text-[12px] opacity-80">Marked on the page where it was read.</div> : <div className="text-[12px] opacity-80">No position for this value.</div>}</div>
            <button className="btn btn-primary w-full" onClick={next}>Next</button></>}
          <div className="mt-2 text-[12px] text-ink-3">{n.done + (reveal ? 1 : 0)} labelled</div>
        </div>
      </div>}
      {acc && Object.keys(acc).length > 0 && <div className="card mt-4 p-4"><div className="mb-2 font-medium">Reading accuracy (from your labels)</div>
        <table className="text-[13px]"><tbody>{Object.entries(acc).map(([k, v]: any) => (
          <tr key={k}><td className="pr-4">{k.replace(/_/g, ' ')}</td><td className="pr-4">{pct(v.accuracy)}{ci(v.ci)}</td><td className="text-ink-3">{v.agree}/{v.labelled}</td></tr>))}</tbody></table></div>}
    </div>
  );
}

// ------------------------------------------------------------------ AI cost
function Cost({ back }: { back: () => void }) {
  const { data, err } = useLoad<any>(() => call('/gateway/calls?limit=100'), []);
  return (
    <div>
      <button className="btn-ghost mb-2 text-[13px]" onClick={back}>← Imports</button>
      <h1 className="mb-3 font-serif text-[26px]">AI usage and cost</h1><Err msg={err} />
      {data && <>
        <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
          <Tile label="Cost, all time" value={rs(data.total_inr)} />
          <Tile label="Calls" value={data.by_purpose.reduce((a: number, r: any) => a + r.calls, 0)} />
          <Tile label="Cache hits" value={data.by_purpose.reduce((a: number, r: any) => a + r.cache_hits, 0)} />
          <Tile label="Failed / refused" value={data.by_purpose.reduce((a: number, r: any) => a + r.failed, 0)} />
        </div>
        <div className="card mb-4 overflow-x-auto"><table className="w-full text-[13px]"><thead className="text-left text-ink-3"><tr>
          {['Engine', 'Purpose', 'Calls', 'Replay', 'Failed', 'Tokens in / out', 'Avg ms', 'Cost'].map((h) => <th key={h} className="px-3 py-2 font-medium">{h}</th>)}</tr></thead>
          <tbody className="divide-y">{data.by_purpose.map((r: any) => (
            <tr key={r.purpose}><td className="px-3 py-2">{r.engine}</td><td className="px-3">{r.purpose}</td><td className="px-3">{r.calls}</td><td className="px-3">{r.replay_calls}</td>
              <td className="px-3">{r.failed}</td><td className="num px-3">{r.input_tokens.toLocaleString('en-IN')} / {r.output_tokens.toLocaleString('en-IN')}</td>
              <td className="px-3">{r.avg_ms}</td><td className="num px-3">{rs(r.cost_inr)}</td></tr>))}</tbody></table></div>
        <div className="card p-4 text-[13px]"><div className="mb-2 font-medium">Last 30 days</div>
          {data.by_day.map((d: any) => <div key={d.day} className="flex gap-4"><span className="w-24">{day(d.day)}</span><span className="w-16">{d.calls}</span><span className="num">{rs(d.cost_inr)}</span></div>)}
          {!data.by_day.length && <span className="text-ink-3">No calls yet.</span>}</div>
      </>}
    </div>
  );
}


// ------------------------------------------------------------------ Knowledge loop
function Knowledge() {
  const { data, err, reload } = useLoad<any>(() => call('/knowledge/summary'), []);
  const [e2, setE2] = useState('');
  const [busy, setBusy] = useState(false);
  async function run() { setBusy(true); try { await post('/knowledge/run'); reload(); } catch (e: any) { setE2(e.message); } setBusy(false); }
  async function decide(id: string, approve: boolean) {
    const note = approve ? (prompt('Note (optional)') ?? '') : prompt('Why reject it?');
    if (!approve && !note) return;
    try { await post(`/knowledge/candidates/${id}/decide`, { approve, note }); reload(); } catch (e: any) { setE2(e.message); }
  }
  if (!data) return <Err msg={err} />;
  const t = data.totals;
  return (
    <div>
      <div className="mb-3 flex items-center"><h1 className="flex-1 font-serif text-[26px]">Knowledge</h1>
        <button className="btn" disabled={busy} onClick={run}>{busy ? 'Running…' : 'Run tonight’s job now'}</button></div>
      <p className="mb-3 text-[13px] text-ink-3">Every payer deduction is marked predicted or missed. Missed preventable cuts that recur {data.min_rows}+ times in {data.window_days} days become rule candidates; a backtest shows what the rule would have done. Nothing goes live until a person approves it. Clinical reasons are never drafted from data.</p>
      <Err msg={e2} />
      <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Tile label="Deductions seen" value={t.n} sub={`${t.k} predicted before filing`} />
        <Tile label="Preventable ₹ caught" value={pct(Number(t.prev) ? Number(t.prev_caught) / Number(t.prev) : null)} sub={`${rs(t.prev_caught)} of ${rs(t.prev)}`} />
        <Tile label="Missed patterns (90 days)" value={data.groups.length} />
        <Tile label="Candidates waiting" value={data.candidates.filter((x: any) => ['proposed', 'backtested', 'needs_author'].includes(x.status)).length} />
      </div>
      <Section title="Rule candidates" count={data.candidates.length} hint="Approve to add the rule to that payer's layer (same checks as a hand-written rule). Rejections are kept so the same pattern isn't proposed again.">
        {data.candidates.map((x: any) => (
          <div key={x.id} className="px-4 py-3 text-[13px]">
            <div className="mb-1 flex flex-wrap items-center gap-2"><span className="font-medium">{x.payer}</span><span className="font-mono text-[12px]">{x.reason_code}</span>
              <span className="text-ink-3">“{x.signature}” · {x.rows_90d} in 90 days · {rs(x.rupees_90d)}</span><span className="flex-1" /><Status s={x.status} /></div>
            {x.rule ? <div className="mb-1"><div>{x.rule.title}</div><code className="text-[12px] text-ink-2">{x.rule.when}</code></div>
              : <div className="text-ink-3">{x.rationale}</div>}
            {x.backtest && <div className="text-[12px] text-ink-2">Backtest on {x.backtest.claims_checked} past claims: fires on {x.backtest.fired}, {x.backtest.with_this_cut} of them really cut this way
              ({pct(x.backtest.precision)}{ci(x.backtest.precision_ci)}); catches {x.backtest.group_caught}/{x.backtest.group_size} of the pattern; {rs(x.backtest.rupees)}.
              {x.backtest.fixture_problems?.length ? <span className="text-red-700"> Fixtures: {x.backtest.fixture_problems.join('; ')}</span> : null}</div>}
            {x.decision_note && <div className="text-[12px] text-ink-3">Note: {x.decision_note}</div>}
            {['proposed', 'backtested'].includes(x.status) && <div className="mt-2 flex gap-2">
              <button className="btn btn-primary" onClick={() => decide(x.id, true)}>Approve</button>
              <button className="btn" onClick={() => decide(x.id, false)}>Reject</button></div>}
          </div>))}
      </Section>
      <div className="mt-6"><Section title="Catch rate by month" count={data.months.length} hint="Preventable rupees flagged before filing, by settlement month, for the current rules. A fall of more than 10 points is drift.">
        {data.months.map((m: any) => (<div key={m.month} className="flex gap-4 px-4 py-2 text-[13px]"><span className="w-24">{new Date(m.month).toLocaleDateString('en-IN', { month: 'short', year: 'numeric' })}</span>
          <span className="w-16">{pct(m.metrics.catch_rate_rupees)}</span><span className="text-ink-3">{m.metrics.caught}/{m.metrics.deductions} cuts · {rs(m.metrics.rupees_caught)} of {rs(m.metrics.rupees)}</span></div>))}
      </Section></div>
    </div>
  );
}

// ------------------------------------------------------------------ Payers: tariff, clocks
function Payers() {
  const { data, err, reload } = useLoad<any[]>(() => call('/payers'), []);
  const [open, setOpen] = useState<string | null>(null);
  return (
    <div><h1 className="mb-3 font-serif text-[26px]">Payers</h1><Err msg={err} />
      <div className="card divide-y">{(data ?? []).map((p) => (
        <div key={p.id}>
          <button className="flex w-full items-center gap-4 px-4 py-3 text-left text-[13px] hover:bg-surface-2" onClick={() => setOpen(open === p.id ? null : p.id)}>
            <span className="flex-1 font-medium">{p.name}{p.via_tpa ? <span className="font-normal text-ink-3"> via {p.via_tpa}</span> : null}</span>
            <span className="text-ink-3">{p.tariff ? `tariff from ${day(p.tariff.effective_from)} · ${p.tariff.rows} rows` : 'no tariff'}</span>
            <span className="text-ink-3">{p.own_rules} own rules</span></button>
          {open === p.id && <PayerView p={p} done={reload} />}
        </div>))}</div>
    </div>
  );
}

function PayerView({ p, done }: { p: any; done: () => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [eff, setEff] = useState(new Date().toISOString().slice(0, 10));
  const [cols, setCols] = useState<Record<string, string> | null>(null);
  const [pre, setPre] = useState<any>(null);
  const [need, setNeed] = useState<any>(null);
  const [err, setErr] = useState('');
  const [clk, setClk] = useState<any>(p.clocks || {});
  async function send(dry: boolean) {
    if (!file) return;
    setErr('');
    const fd = new FormData(); fd.append('file', file); fd.append('effective_from', eff); fd.append('dry_run', String(dry));
    if (cols) fd.append('columns', JSON.stringify(cols));
    const { data } = await supabase.auth.getSession();
    const res = await fetch(`${ENGINE}/payers/${p.id}/tariff`, { method: 'POST', body: fd, headers: { Authorization: `Bearer ${data.session?.access_token}`, ...(HOSPITAL ? { 'X-Hospital': HOSPITAL } : {}) } });
    const b = await res.json();
    if (res.status === 422 && b.detail?.code === 'mapping') { setNeed(b.detail); setCols(b.detail.guess); return; }
    if (!res.ok) { setErr(typeof b.detail === 'string' ? b.detail : b.detail?.message || 'Failed'); return; }
    setPre(b); setNeed(null);
    if (!dry) done();
  }
  async function saveClocks() {
    try { await call(`/payers/${p.id}/clocks`, { method: 'PUT', body: JSON.stringify(Object.fromEntries(Object.entries(clk).map(([k, v]) => [k, v ? Number(v) : null]))) }); done(); }
    catch (e: any) { setErr(e.message); }
  }
  return (
    <div className="grid gap-4 bg-surface-2 px-4 py-4 text-[13px] md:grid-cols-2">
      <div><div className="mb-2 font-medium">Tariff (MoU rates and packages)</div>
        <div className="mb-2 flex flex-wrap items-center gap-2"><input type="file" accept=".csv" onChange={(e) => { setFile(e.target.files?.[0] ?? null); setPre(null); setCols(null); }} />
          <label>Effective from <input type="date" className="input" value={eff} onChange={(e) => setEff(e.target.value)} /></label></div>
        {need && <div className="mb-2"><div className="mb-1 text-ink-3">Say which column is which (description and rate are needed):</div>
          <div className="grid grid-cols-2 gap-2">{need.canonical.map((k: string) => (<label key={k}><span className="label">{k.replace('_', ' ')}</span>
            <select className="input w-full" value={cols?.[k] || ''} onChange={(e) => setCols({ ...(cols || {}), [k]: e.target.value })}>
              <option value="">—</option>{need.columns.map((c: string) => <option key={c}>{c}</option>)}</select></label>))}</div></div>}
        <div className="flex gap-2"><button className="btn" disabled={!file} onClick={() => send(true)}>Check</button>
          <button className="btn btn-primary" disabled={!pre || pre.saved} onClick={() => send(false)}>Save</button></div>
        <Err msg={err} />
        {pre && <div className="mt-2"><div>{pre.items} items, {pre.packages} packages{pre.refused.length ? `, ${pre.refused.length} rows refused` : ''}.
          Matches {pre.bill_lines_matched} bill lines ({pre.lines_above_tariff} billed above the tariff){pre.saved ? `; priced ${pre.open_lines_priced} lines on open claims.` : '.'}</div>
          {pre.refused.slice(0, 5).map((r: string) => <div key={r} className="text-red-700">{r}</div>)}
          {pre.examples.map((x: any, i: number) => <div key={i} className="text-ink-3">{x.line} at {rs(x.billed)} → {x.tariff} {rs(x.rate)}</div>)}</div>}
      </div>
      <div><div className="mb-2 font-medium">Turnaround (from the MoU)</div>
        <p className="mb-2 text-ink-3">Blank uses IRDAI: pre-auth 60 min, final approval 180 min; filing window from the pack.</p>
        {[['preauth_minutes', 'Pre-auth, minutes'], ['final_minutes', 'Final approval, minutes'], ['claim_file_days', 'File claim within, days']].map(([k, l]) => (
          <label key={k} className="mb-1 flex items-center gap-2"><span className="w-44">{l}</span>
            <input className="input w-24" value={clk[k] ?? ''} onChange={(e) => setClk({ ...clk, [k]: e.target.value })} /></label>))}
        <button className="btn mt-1" onClick={saveClocks}>Save turnaround</button></div>
    </div>
  );
}

// ------------------------------------------------------------------ Models: regression and bake-off
function Models() {
  const { data, err, reload } = useLoad<any>(() => call('/bakeoff'), []);
  const imps = useLoad<any[]>(() => call('/imports'), []);
  const [sel, setSel] = useState<string[]>([]);
  const [imp, setImp] = useState('');
  const [purpose, setPurpose] = useState('extract_fields');
  const [e2, setE2] = useState('');
  async function start() {
    setE2('');
    try { await post('/bakeoff', { import_id: imp, models: sel, purpose, packets: 10 }); await runJobs(); reload(); } catch (e: any) { setE2(e.message); }
  }
  if (!data) return <Err msg={err} />;
  return (
    <div><h1 className="mb-3 font-serif text-[26px]">Models</h1>
      <Section title="Prompt regression" count={data.regressions.length} hint="Latest run per purpose. Run `python -m app.prompt_eval regress --live --record` with the model key after changing a prompt; CI replays the recordings.">
        {data.regressions.map((r: any) => (<div key={r.purpose + r.mode} className="flex gap-4 px-4 py-2 text-[13px]"><span className="w-52 font-mono text-[12px]">{r.purpose}</span>
          <span className="w-20">{r.prompt_version}</span><span className="w-20">{r.mode}</span><span className={r.passed === r.cases ? 'text-good' : 'text-red-700'}>{r.passed}/{r.cases}</span>
          <span className="text-ink-3">{r.model} · {day(r.created_at)}</span></div>))}
      </Section>
      <div className="mt-6 card p-4 text-[13px]"><div className="mb-2 font-medium">Bake-off</div>
        <p className="mb-2 text-ink-3">The same labelled packets through each model. Truth is what people labelled (fields) or the reconciled outcome (settlement letters).</p>
        <div className="flex flex-wrap items-center gap-3">
          <select className="input" value={imp} onChange={(e) => setImp(e.target.value)}><option value="">Import…</option>{(imps.data ?? []).map((i) => <option key={i.id} value={i.id}>{i.filename}</option>)}</select>
          <select className="input" value={purpose} onChange={(e) => setPurpose(e.target.value)}><option value="extract_fields">Field reading</option><option value="read_settlement_letter">Settlement letters</option></select>
          {data.models.map((m: string) => <label key={m}><input type="checkbox" className="mr-1" checked={sel.includes(m)} onChange={(e) => setSel(e.target.checked ? [...sel, m] : sel.filter((x) => x !== m))} />{m}</label>)}
          <button className="btn btn-primary" disabled={!imp || !sel.length} onClick={start}>Run on 10 packets</button></div>
        <Err msg={e2} />
      </div>
      {data.runs.map((r: any) => (
        <div key={r.id} className="card mt-3 overflow-x-auto p-4 text-[13px]"><div className="mb-2 text-ink-3">{r.purpose} · {r.packets} packets · {day(r.created_at)}</div>
          <table className="w-full"><thead className="text-left text-ink-3"><tr><th className="py-1 font-medium">Model</th><th className="font-medium">Accuracy</th><th className="font-medium">Failures</th><th className="font-medium">Cost</th><th className="font-medium">Avg ms</th><th className="font-medium">By field</th></tr></thead>
            <tbody>{Object.entries(r.results).map(([m, x]: any) => (<tr key={m} className="border-t"><td className="py-1 font-mono text-[12px]">{m}</td><td>{pct(x.accuracy)}{ci(x.accuracy_ci)}</td>
              <td>{x.failures}</td><td>{rs(x.cost_inr)}</td><td>{x.avg_latency_ms ?? '—'}</td>
              <td className="text-[12px] text-ink-3">{Object.entries(x.by_field).map(([k, v]: any) => `${k} ${v.right}/${v.of}`).join(' · ')}</td></tr>))}</tbody></table></div>))}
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
            <span className="flex-1" />
            {r.status === 'running' && <span className="w-48"><Bar done={r.claims_done} total={r.dev + r.holdout} label="claims" /></span>}
            {r.frozen ? <span className="rounded bg-good-soft px-2 py-0.5 text-good">frozen · holdout {pct(r.holdout_catch)}</span> : <Status s={r.status} />}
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
  // Deep links from the product UI: #import/<id> opens an import, #payers (or cost, knowledge, models) opens that page.
  const [view, setView] = useState<{ imp?: string; tab: string; page?: string }>(() => {
    const h = window.location.hash.replace(/^#/, '');
    if (h.startsWith('import/')) return { imp: h.slice(7), tab: 'claims' };
    return ['payers', 'cost', 'knowledge', 'models'].includes(h) ? { tab: 'claims', page: h } : { tab: 'claims' };
  });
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
      {!EMBED && <header className="flex items-center gap-4 bg-rail px-5 py-3 text-white">
        <span className="font-serif text-[18px]">Aeternix console</span>
        {me.grants?.length > 1 ? (
          <select className="rounded bg-white/10 px-2 py-1 text-[13px]" value={me.hospital.id}
            onChange={(e) => { HOSPITAL = e.target.value; localStorage.setItem('ax.console.hospital', HOSPITAL); setView({ tab: 'claims' }); loadMe(); }}>
            {me.grants.map((g: any) => <option key={g.id} value={g.id} className="text-black">{g.name}</option>)}</select>
        ) : <span className="text-[13px] opacity-80">{me.hospital?.name}</span>}
        <button className="text-[13px] opacity-80 hover:opacity-100" onClick={() => setView({ tab: 'claims' })}>Imports</button>
        {[['knowledge', 'Knowledge'], ['payers', 'Payers'], ['models', 'Models'], ['cost', 'AI cost']].map(([k, l]) => (
          <button key={k} className="text-[13px] opacity-80 hover:opacity-100" onClick={() => setView({ tab: 'claims', page: k })}>{l}</button>))}
        <span className="flex-1" /><span className="text-[13px] opacity-80">{me.name} · {me.staff_role || me.role}</span>
        <button className="text-[13px] underline opacity-80" onClick={() => supabase.auth.signOut()}>Sign out</button>
      </header>}
      <main className="mx-auto max-w-6xl px-5 py-6">
        {view.page === 'cost' ? <Cost back={() => setView({ tab: 'claims' })} /> : view.page === 'knowledge' ? <Knowledge />
          : view.page === 'payers' ? <Payers /> : view.page === 'models' ? <Models /> : view.imp ? <ImportView id={view.imp} back={() => setView({ tab: 'claims' })} tab={view.tab} setTab={(t) => setView({ ...view, tab: t })} />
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
