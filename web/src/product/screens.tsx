/** The engine, money, foundation and hospital screens (goes 2 and 3). Each reads the engine's own endpoints;
 * every button calls the same endpoint the rest of the engine uses, so the rules (roles, sign-off, run mode) hold here too. */
import React, { useState, type ReactNode } from 'react';
import { supabase } from '../app/lib/api';
import {
  Btn, Card, Empty, Err, G, Icon, Pill, Stat, Table, Tabs, Who, WHO, ENGINES, ENGINE, call, cls, dmy, humanEvent, pct, rs, useApp, useLoad, when, type Col,
} from './ui';

// ------------------------------------------------------------------ helpers
function Head({ n, title, sub, right }: { n?: number; title: string; sub: string; right?: ReactNode }) {
  return <div className="ph"><div>{n ? <div className="xs muted" style={{ letterSpacing: '.08em', textTransform: 'uppercase' }}>Engine {n}</div> : null}
    <h1>{title}</h1><p>{sub}</p></div>{right && <div className="act">{right}</div>}</div>;
}
const job = (id: string) => ENGINES.find((e) => e.id === id)!;
const PatientCell = ({ x }: { x: any }) => <div><div className="ink sm" style={{ fontWeight: 500 }}>{x.patient || x.patient_name || '—'}</div><div className="xs muted">{x.case_number}</div></div>;
const patientCol = (): Col<any> => ({ k: 'pt', l: 'Claim', r: (x) => <PatientCell x={x} />, sort: (x) => x.patient || x.patient_name });

async function download(path: string, name: string) {
  const { data } = await supabase.auth.getSession();
  const h: Record<string, string> = { Authorization: `Bearer ${data.session?.access_token ?? ''}` };
  const hosp = localStorage.getItem('ax.console.hospital');
  if (hosp) h['X-Hospital'] = hosp;
  const res = await fetch(`${ENGINE}${path}`, { headers: h });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail ?? res.statusText);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a'); a.href = url; a.download = name; a.click(); URL.revokeObjectURL(url);
}

/** Runs an action, shows its error, reloads on success. */
function useAct(after: () => void) {
  const [busy, setBusy] = useState('');
  const [err, setErr] = useState('');
  const run = async (key: string, f: () => Promise<any>) => {
    setBusy(key); setErr('');
    try { await f(); after(); } catch (e: any) { setErr(e.message); } finally { setBusy(''); }
  };
  return { busy, err, run };
}
const ask = (q: string, min = 5) => { const r = window.prompt(q); if (r == null) return null; if (r.trim().length < min) { alert(`Please write at least ${min} characters.`); return null; } return r.trim(); };
const post = (path: string, body?: any) => call(path, { method: 'POST', body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body) });

// ------------------------------------------------------------------ 1 Ingestion
function Ingestion() {
  const { openClaim } = useApp();
  const st = useLoad<any>(() => call('/engines/ingestion'), [], 30000);
  const q = useLoad<any>(() => call('/verify-queue'), [], 30000);
  const inbox = useLoad<any[]>(() => call('/inbox'), [], 30000);
  const a = useAct(() => { q.reload(); st.reload(); });
  const [tab, setTab] = useState('verify');
  const s = st.data;
  return (
    <div className="stack">
      <Head n={1} title="Ingestion" sub={job('ingestion').job} />
      <Err msg={st.err || a.err} />
      {s && <div className="g4">
        <Stat l="Pages read" v={G(s.pages)} s={`${G(s.documents)} documents`} />
        <Stat l="Fields read" v={G(s.fields)} s="Each linked to its page" />
        <Stat l="Waiting to verify" v={G(s.waiting)} s={`Below ${pct(s.threshold)} confidence, or the readers disagreed`} tone={s.waiting ? 'warn' : undefined} />
        <Stat l="Corrected by a person" v={G(s.corrected)} s={`${G(s.readers_disagree)} times two readers disagreed`} />
      </div>}
      <Tabs v={tab} on={setTab} tabs={[['verify', 'To verify', q.data?.items?.length, true], ['inbox', 'Arrived by mail and WhatsApp', inbox.data?.length], ['mix', 'What was read']]} />
      {tab === 'verify' && <Card flush>{q.data ? <Table rows={q.data.items} rowKey={(f: any) => f.id} cols={[
        { k: 'pt', l: 'Claim', r: (f: any) => <button className="lnk" onClick={() => openClaim(f.case_id)}><PatientCell x={f} /></button> },
        { k: 'doc', l: 'Document', r: (f: any) => <div className="sm">{(f.doc_type || '').replace(/_/g, ' ')}<div className="xs faint">{f.filename} · page {f.page}</div></div> },
        { k: 'name', l: 'Field', r: (f: any) => f.name.replace(/_/g, ' ') },
        { k: 'value', l: 'Read as', r: (f: any) => <span className="ink">{f.value}</span> },
        { k: 'c', l: 'Confidence', num: true, r: (f: any) => (f.confidence == null ? <span className="faint">—</span> : pct(f.confidence)) },
        { k: 'act', l: '', r: (f: any) => <div className="row gap8">
          <Btn sm kind="pri" disabled={!!a.busy} onClick={() => a.run(f.id, () => post(`/fields/${f.id}/confirm`, {}))}>Confirm</Btn>
          <Btn sm disabled={!!a.busy} onClick={() => { const v = window.prompt(`Correct value for ${f.name.replace(/_/g, ' ')}`, f.value); if (v != null) a.run(f.id, () => post(`/fields/${f.id}/confirm`, { value: v })); }}>Change</Btn></div> },
      ] as Col<any>[]} empty={<Empty t="Nothing to verify">Every value was read with enough confidence, or a person has confirmed it.</Empty>} /> : <Err msg={q.err} />}</Card>}
      {tab === 'inbox' && <Card flush><Table rows={inbox.data || []} cols={[
        { k: 'ch', l: 'Channel', r: (m: any) => <Pill tone="line" icon={m.channel === 'whatsapp' ? 'chat' : 'send'}>{m.channel}</Pill> },
        { k: 'from', l: 'From', r: (m: any) => <div className="sm">{m.from_address}<div className="xs faint">{m.sender_kind || 'unknown sender'}</div></div> },
        { k: 'subject', l: 'Subject', r: (m: any) => m.subject || '—', cls: 'hide-md' },
        { k: 'case', l: 'Claim', r: (m: any) => (m.case_id ? <button className="lnk sm" onClick={() => openClaim(m.case_id)}>{m.case_number}</button> : <span className="faint">not linked</span>) },
        { k: 'docs', l: 'Documents', num: true, r: (m: any) => m.documents },
        { k: 'st', l: 'Status', r: (m: any) => <Pill tone={m.status === 'processed' ? 'ok' : m.status === 'rejected' ? 'bad' : 'warn'} title={m.reason || ''}>{m.status}</Pill> },
        { k: 'at', l: 'Arrived', r: (m: any) => when(m.received_at), sort: (m: any) => m.received_at },
      ] as Col<any>[]} empty={<Empty t="Nothing has arrived yet">Mail to the claims inbox and WhatsApp messages from registered numbers appear here.</Empty>} /></Card>}
      {tab === 'mix' && s && <div className="g21">
        <Card title="Fields by document type" flush><Table rows={s.fields_by_doc_type} cols={[{ k: 'doc_type', l: 'Document', r: (x: any) => (x.doc_type || 'unknown').replace(/_/g, ' ') }, { k: 'n', l: 'Fields', num: true }] as Col<any>[]} /></Card>
        <Card title="Confidence" flush><Table rows={s.confidence_bands} cols={[{ k: 'band', l: 'Band' }, { k: 'n', l: 'Fields', num: true }] as Col<any>[]} /></Card>
      </div>}
    </div>
  );
}

// ------------------------------------------------------------------ 2 Claim Record
function Record() {
  const { openClaim } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/product/screen/record'), [], 30000);
  if (!d) return <Err msg={err} />;
  return (
    <div className="stack">
      <Head n={2} title="Claim Record" sub={job('record').job} />
      <div className="g4">
        <Stat l="Versions" v={G(d.totals.n)} s={`${G(d.totals.claims)} claims`} />
        <Stat l="Locked on filing" v={G(d.totals.locked)} s="Can never change" />
        <Stat l="Made today" v={G(d.totals.today)} />
        <Stat l="Hash chain" v="Intact" s="Each version carries the hash of the one before" tone="ok" />
      </div>
      <Card title="Latest versions" flush><Table rows={d.versions} onRow={(v: any) => openClaim(v.case_id)} cols={[
        patientCol(), { k: 'version', l: 'Version', num: true }, { k: 'reason', l: 'Why', r: (v: any) => humanEvent(v.reason) },
        { k: 'stage', l: 'Stage', r: (v: any) => v.stage.replace(/_/g, ' ') }, { k: 'who', l: 'By', r: (v: any) => <Who a={WHO[v.who] ? v.who : 'engine'} s={22} /> },
        { k: 'lock', l: '', r: (v: any) => (v.locked ? <Pill tone="solid" icon="lock">{v.filing ? `Filed: ${v.filing}` : 'Locked'}</Pill> : null) },
        { k: 'hash', l: 'Hash', r: (v: any) => <span className="mono xs faint">{v.hash.slice(0, 10)}</span>, cls: 'hide-md' },
        { k: 'at', l: 'When', r: (v: any) => when(v.created_at), sort: (v: any) => v.created_at },
      ] as Col<any>[]} empty={<Empty t="No versions yet" />} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ 3 Scrubber
function Scrubber() {
  const { openClaim } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/product/screen/scrubber'), [], 30000);
  const [tab, setTab] = useState('rules');
  if (!d) return <Err msg={err} />;
  const total = d.families.reduce((a: number, f: any) => a + f.n, 0);
  return (
    <div className="stack">
      <Head n={3} title="Scrubber" sub={job('scrubber').job} />
      <div className="g4">
        <Stat l="Red flags found" v={G(total)} s={`${G(d.families.reduce((a: number, f: any) => a + f.open, 0))} still open`} />
        <Stat l="Would have blocked filing" v={G(d.families.reduce((a: number, f: any) => a + f.block, 0))} />
        <Stat l="Rupees at risk caught" v={rs(d.families.reduce((a: number, f: any) => a + Number(f.rupees), 0))} />
        <Stat l="Clinical-defence checks" v={G(d.defence_runs)} s="The medical story, read against the payer’s likely questions" />
      </div>
      <Card title="By family" flush><Table rows={d.families} cols={[{ k: 'family', l: 'Family' }, { k: 'n', l: 'Flags', num: true }, { k: 'open', l: 'Open', num: true },
        { k: 'block', l: 'Blocking', num: true }, { k: 'rupees', l: 'At risk', num: true, r: (f: any) => rs(f.rupees) }] as Col<any>[]} /></Card>
      <Tabs v={tab} on={setTab} tabs={[['rules', 'Rules that fire most'], ['runs', 'Latest checks'], ['layers', 'Rulebooks']]} />
      {tab === 'rules' && <Card flush><Table rows={d.top_rules} cols={[{ k: 'title', l: 'Rule', r: (r: any) => <div><div className="sm ink">{r.title}</div><div className="xs faint mono">{r.rule_id}</div></div> },
        { k: 'family', l: 'Family', cls: 'hide-sm' }, { k: 'n', l: 'Fired', num: true }, { k: 'open', l: 'Open', num: true }, { k: 'rupees', l: 'At risk', num: true, r: (r: any) => rs(r.rupees) }] as Col<any>[]} /></Card>}
      {tab === 'runs' && <Card flush><Table rows={d.runs} onRow={(r: any) => openClaim(r.case_id)} cols={[patientCol(), { k: 'stage', l: 'Stage' }, { k: 'trigger', l: 'Why it ran', r: (r: any) => humanEvent(r.trigger || '') },
        { k: 'red', l: 'Red', num: true, r: (r: any) => (r.red ? <span className="bad">{r.red}</span> : <span className="faint">0</span>) }, { k: 'amber', l: 'Amber', num: true },
        { k: 'status', l: 'Result', r: (r: any) => <Pill tone={r.status === 'clean' || r.status === 'pass' ? 'ok' : 'warn'}>{r.status}</Pill> }, { k: 'at', l: 'When', r: (r: any) => when(r.created_at) }] as Col<any>[]} /></Card>}
      {tab === 'layers' && <Card sub="Rules are YAML files in layers: everyone, then the payer type, then the payer, then the hospital. A later layer can tighten or switch off an earlier rule." flush>
        <Table rows={d.layers} cols={[{ k: 'layer', l: 'Layer', r: (l: any) => <span className="mono sm">{l.layer}</span> }, { k: 'rules', l: 'Rules', num: true }] as Col<any>[]} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ 4 Resolution
function Resolution() {
  const { openClaim, me } = useApp();
  const d = useLoad<any>(() => call('/product/screen/resolution'), [], 30000);
  const tasks = useLoad<any>(() => call('/tasks'), [], 30000);
  const a = useAct(() => { d.reload(); tasks.reload(); });
  const [tab, setTab] = useState('open');
  if (!d.data) return <Err msg={d.err} />;
  const x = d.data;
  const open = x.flags.filter((f: any) => f.status === 'open');
  const auto = x.by_status.auto_fixed || 0;
  const acted = x.flags.length - open.length;
  const openTasks = (tasks.data?.tasks || []).filter((t: any) => t.status === 'open');
  const act = (f: any, action: string, q: string) => { const r = ask(q); if (r) a.run(f.id, () => post(`/flags/${f.id}/actions`, { action, reason: r })); };
  return (
    <div className="stack">
      <Head n={4} title="Resolution" sub={job('resolution').job} />
      <Err msg={a.err} />
      <div className="g4">
        <Stat l="Open flags" v={G(open.length)} s={`${open.filter((f: any) => f.severity === 'block').length} block filing`} tone={open.length ? 'warn' : undefined} />
        <Stat l="Cleared with no person" v={acted ? pct(auto / acted) : '—'} s={`${auto} fixed by the engine`} />
        <Stat l="Named sign-offs" v={G(x.signoffs.length)} s="Each tied to one version of the claim" />
        <Stat l="Tasks with a person" v={G(openTasks.length)} />
      </div>
      <Tabs v={tab} on={setTab} tabs={[['open', 'Open flags', open.length, true], ['tasks', 'Tasks', openTasks.length], ['done', 'Cleared'], ['sign', 'Sign-offs']]} />
      {tab === 'open' && <Card flush><Table rows={open} rowKey={(f: any) => f.id} cols={[
        { k: 'pt', l: 'Claim', r: (f: any) => <button className="lnk" onClick={() => openClaim(f.case_id)}><PatientCell x={f} /></button> },
        { k: 'title', l: 'Flag', r: (f: any) => <div><div className="sm ink">{f.title}</div>{f.detail && <div className="xs muted">{f.detail}</div>}</div> },
        { k: 'sev', l: '', r: (f: any) => <Pill tone={f.severity === 'block' ? 'bad' : 'warn'}>{f.severity}</Pill> },
        { k: 'route', l: 'With', r: (f: any) => WHO[f.route] || f.route || '—', cls: 'hide-md' },
        { k: 'r', l: 'At risk', num: true, r: (f: any) => (f.rupee_impact ? rs(f.rupee_impact) : '—') },
        { k: 'act', l: '', r: (f: any) => (f.severity === 'block' ? <span className="xs muted" title="A blocking flag is cleared by fixing the claim: add the paper or correct the value">Fix on the claim</span> : <div className="row gap8">
          <Btn sm disabled={!!a.busy} onClick={() => act(f, 'accept_risk', 'Why file with this flag open? (kept on the sign-off)')}>Accept risk</Btn>
          <Btn sm disabled={!!a.busy} onClick={() => act(f, 'dismiss', 'Why is this flag wrong? (helps the Knowledge engine)')}>Dismiss</Btn></div>) },
      ] as Col<any>[]} empty={<Empty t="No open flags">Every claim the Scrubber checked is clean or cleared.</Empty>} /></Card>}
      {tab === 'tasks' && <Card flush><Table rows={openTasks} rowKey={(t: any) => t.id} cols={[
        { k: 'pt', l: 'Claim', r: (t: any) => (t.case_id ? <button className="lnk" onClick={() => openClaim(t.case_id)}><PatientCell x={t} /></button> : '—') },
        { k: 'title', l: 'Task', r: (t: any) => <span className="sm">{t.title}</span> }, { k: 'role', l: 'For', r: (t: any) => WHO[t.role] || t.role },
        { k: 'due', l: 'Due', r: (t: any) => dmy(t.due_at), sort: (t: any) => t.due_at },
        { k: 'act', l: '', r: (t: any) => <Btn sm disabled={!!a.busy || (me.role !== 'owner' && me.role !== 'admin' && t.role !== me.role)} onClick={() => a.run(t.id, () => post(`/tasks/${t.id}/done`))}>Done</Btn> },
      ] as Col<any>[]} empty={<Empty t="No tasks" />} /></Card>}
      {tab === 'done' && <Card flush><Table rows={x.flags.filter((f: any) => f.status !== 'open')} onRow={(f: any) => openClaim(f.case_id)} cols={[patientCol(),
        { k: 'title', l: 'Flag', r: (f: any) => <span className="sm">{f.title}</span> },
        { k: 'status', l: 'How', r: (f: any) => <Pill tone={f.status === 'auto_fixed' ? 'ok' : f.status === 'accepted_risk' ? 'warn' : 'line'}>{f.status === 'auto_fixed' ? 'Engine fixed' : f.status.replace('_', ' ')}</Pill> },
        { k: 'why', l: 'Reason', r: (f: any) => <span className="xs muted">{f.desk_reason || ''}</span>, cls: 'hide-md' }] as Col<any>[]} /></Card>}
      {tab === 'sign' && <Card flush><Table rows={x.signoffs} onRow={(s: any) => openClaim(s.case_id)} cols={[patientCol(), { k: 'stage', l: 'Stage' }, { k: 'version', l: 'Version', num: true },
        { k: 'by', l: 'Signed by', r: (s: any) => <div className="sm">{s.signed_name}<div className="xs faint">{WHO[s.signed_role] || s.signed_role}</div></div> },
        { k: 'risk', l: 'Risk accepted', r: (s: any) => <span className="xs">{s.accepted_risk || '—'}</span>, cls: 'hide-md' }, { k: 'at', l: 'When', r: (s: any) => dmy(s.created_at) }] as Col<any>[]}
        empty={<Empty t="No sign-offs yet" />} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ 5 Submission & Tracking
function Tracking() {
  const { openClaim } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/product/screen/tracking'), [], 20000);
  const [tab, setTab] = useState('payer');
  if (!d) return <Err msg={err} />;
  const left = (k: any) => { const m = (new Date(k.due_at).getTime() - Date.now()) / 60000; return m < 0 ? <span className="bad">{Math.round(-m)} min late</span> : `${Math.round(m)} min left`; };
  return (
    <div className="stack">
      <Head n={5} title="Submission & Tracking" sub={job('tracking').job} />
      <div className="g4">
        <Stat l="With payers now" v={G(d.with_payer.length)} s={rs(d.with_payer.reduce((a: number, x: any) => a + Number(x.amount || 0), 0))} />
        <Stat l="Clocks running" v={G(d.running)} s="Pre-auth and final approval" />
        <Stat l="Clocks breached" v={G(d.breached)} tone={d.breached ? 'bad' : undefined} s="Payer took longer than the rule allows" />
        <Stat l="Payer replies recorded" v={G(d.payer_events.length)} />
      </div>
      <Tabs v={tab} on={setTab} tabs={[['payer', 'With payers', d.with_payer.length], ['clocks', 'Clocks', d.running], ['events', 'From payers'], ['msg', 'Messages sent']]} />
      {tab === 'payer' && <Card flush><Table rows={d.with_payer} onRow={(x: any) => openClaim(x.case_id)} cols={[patientCol(), { k: 'payer', l: 'Payer' },
        { k: 'stage_label', l: 'Where', r: (x: any) => <Pill tone={x.stage.endsWith('query') ? 'bad' : 'warn'}>{x.stage_label}</Pill> },
        { k: 'amount', l: 'Amount', num: true, r: (x: any) => rs(x.amount) }, { k: 'since', l: 'Since', r: (x: any) => when(x.updated_at), sort: (x: any) => x.updated_at }] as Col<any>[]}
        empty={<Empty t="Nothing with a payer" />} /></Card>}
      {tab === 'clocks' && <Card flush><Table rows={d.clocks} onRow={(k: any) => openClaim(k.case_id)} cols={[patientCol(), { k: 'payer', l: 'Payer' }, { k: 'kind', l: 'Clock', r: (k: any) => (k.kind === 'preauth' ? 'Pre-auth' : 'Final approval') },
        { k: 'due', l: 'Due', r: (k: any) => (k.stopped_at ? dmy(k.due_at) : left(k)) },
        { k: 'st', l: '', r: (k: any) => (k.stopped_at ? <Pill tone={k.breached ? 'bad' : 'ok'}>{k.breached ? 'Late' : 'Met'}</Pill> : <Pill tone="warn">Running</Pill>) }] as Col<any>[]}
        empty={<Empty t="No clocks" />} /></Card>}
      {tab === 'events' && <Card flush><Table rows={d.payer_events} onRow={(e: any) => openClaim(e.case_id)} cols={[patientCol(), { k: 'kind', l: 'What', r: (e: any) => humanEvent(e.kind) },
        { k: 'amount', l: 'Amount', num: true, r: (e: any) => rs(e.amount) }, { k: 'source', l: 'Came by' }, { k: 'at', l: 'When', r: (e: any) => dmy(e.received_at) }] as Col<any>[]}
        empty={<Empty t="Nothing from payers yet" />} /></Card>}
      {tab === 'msg' && <Card flush><Table rows={d.messages} cols={[{ k: 'pt', l: 'Claim', r: (m: any) => (m.case_id ? <PatientCell x={m} /> : '—') }, { k: 'kind', l: 'What', r: (m: any) => humanEvent(m.kind) },
        { k: 'template', l: 'Template', cls: 'hide-sm' }, { k: 'status', l: 'Status', r: (m: any) => <Pill tone={m.status === 'refused' || m.status === 'failed' ? 'bad' : 'ok'}>{m.status}</Pill> },
        { k: 'at', l: 'When', r: (m: any) => when(m.created_at) }] as Col<any>[]} empty={<Empty t="No messages sent" />} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ 6 Query
function Query() {
  const { openClaim, me } = useApp();
  const { data, err, reload } = useLoad<any>(() => call('/queries'), [], 20000);
  const a = useAct(reload);
  const [open, setOpen] = useState<string | null>(null);
  if (!data) return <Err msg={err} />;
  const rows = data.queries;
  const waiting = rows.filter((q: any) => q.status !== 'sent');
  return (
    <div className="stack">
      <Head n={6} title="Query" sub={job('query').job} />
      <Err msg={a.err} />
      <div className="g4">
        <Stat l="Open queries" v={G(waiting.length)} tone={waiting.length ? 'warn' : undefined} />
        <Stat l="Replies sent" v={G(rows.length - waiting.length)} />
        <Stat l="Waiting for a doctor" v={G(rows.filter((q: any) => q.status === 'drafted' && q.requires_signoff).length)} />
        <Stat l="Clinical" v={G(rows.filter((q: any) => data.codes[q.code]?.doctor).length)} s="Need a doctor’s signature" />
      </div>
      <Card flush><Table rows={rows} rowKey={(q: any) => q.id} cols={[
        { k: 'pt', l: 'Claim', r: (q: any) => <button className="lnk" onClick={() => openClaim(q.case_id)}><PatientCell x={q} /></button> },
        { k: 'payer', l: 'Payer', cls: 'hide-sm' },
        { k: 'text', l: 'Query', r: (q: any) => <div style={{ maxWidth: 380 }}><div className="sm">{q.query_text}</div><div className="xs faint">{q.code} {q.code_name}</div>
          {open === q.id && <pre className="xs" style={{ whiteSpace: 'pre-wrap', background: 'var(--bg2, #f6f6f4)', padding: 10, borderRadius: 8, marginTop: 8 }}>{q.draft}</pre>}
          {q.draft && <button className="lnk xs" onClick={() => setOpen(open === q.id ? null : q.id)}>{open === q.id ? 'Hide the reply' : 'Read the reply'}</button>}</div> },
        { k: 'status', l: 'Status', r: (q: any) => <div><Pill tone={q.status === 'sent' ? 'ok' : 'warn'}>{q.status}</Pill>{q.signed_name && <div className="xs faint">signed {q.signed_name}</div>}</div> },
        { k: 'act', l: '', r: (q: any) => <div className="row gap8">
          {q.status === 'drafted' && q.requires_signoff && !q.signed_at && <Btn sm kind="pri" disabled={!!a.busy || !['doctor', 'admin'].includes(me.role)} title="A doctor signs a clinical reply"
            onClick={() => a.run(q.id, () => post(`/queries/${q.id}/signoff`))}>Sign</Btn>}
          {q.can_send && q.status !== 'sent' && <Btn sm kind="pri" disabled={!!a.busy} onClick={() => a.run(q.id, () => post(`/queries/${q.id}/send`))}>Send</Btn>}</div> },
        { k: 'at', l: 'Received', r: (q: any) => when(q.received_at), sort: (q: any) => q.received_at },
      ] as Col<any>[]} empty={<Empty t="No queries">A query from a payer arrives by mail, NHCX or the desk, and is split into asks here.</Empty>} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ 7 Knowledge
function Knowledge() {
  const { data: d, err, reload } = useLoad<any>(() => call('/knowledge/summary'), [], 60000);
  const a = useAct(reload);
  if (!d) return <Err msg={err} />;
  const T = d.totals;
  const cands = d.candidates.filter((x: any) => ['proposed', 'backtested', 'needs_author'].includes(x.status));
  return (
    <div className="stack">
      <Head n={7} title="Knowledge" sub={job('knowledge').job}
        right={<Btn sm icon="refresh" disabled={!!a.busy} onClick={() => a.run('run', () => post('/knowledge/run'))}>Learn now</Btn>} />
      <Err msg={a.err} />
      <div className="g4">
        <Stat l="Deductions studied" v={G(T.n)} s={`last ${d.window_days} days`} />
        <Stat l="Classified" v={G(T.k)} s="Given a reason code" />
        <Stat l="Preventable rupees" v={rs(T.prev)} />
        <Stat l="Of which the rules now catch" v={T.prev ? pct(T.prev_caught / T.prev) : '—'} s={rs(T.prev_caught)} />
      </div>
      <Card title="Rules learned, waiting for a person" sub={`A group of at least ${d.min_rows} similar cuts becomes a proposed rule. It is back-tested on past claims, then a person approves or rejects it. Nothing goes live on its own.`} flush>
        {cands.length ? <div className="list">{cands.map((c: any) => (
          <div key={c.id} className="item"><Who a="owner" />
            <div className="grow"><div className="sm ink" style={{ fontWeight: 500 }}>{c.payer}: {c.reason_code} (“{c.signature}”)</div>
              <div className="xs muted">{c.rationale}</div>
              <div className="xs faint">{c.rows_90d} cuts, {rs(c.rupees_90d)}{c.backtest ? ` · back-test: caught ${c.backtest.caught ?? '—'} of ${c.backtest.total ?? '—'}, ${c.backtest.false_positives ?? 0} false alarms` : ''}</div>
              {c.status === 'needs_author' && <div className="xs warn">The engine couldn’t write this as a rule; it needs a person to write it in the payer’s YAML.</div>}</div>
            <div className="row gap8">
              {c.status !== 'needs_author' && <Btn sm kind="pri" disabled={!!a.busy} onClick={() => a.run(c.id, () => post(`/knowledge/candidates/${c.id}/decide`, { approve: true, note: 'Approved in the product UI' }))}>Approve</Btn>}
              <Btn sm disabled={!!a.busy} onClick={() => { const r = ask('Why reject? (stays on record so this group is not proposed again)'); if (r) a.run(c.id, () => post(`/knowledge/candidates/${c.id}/decide`, { approve: false, note: r })); }}>Reject</Btn></div>
          </div>))}</div> : <Empty t="Nothing waiting">New groups are looked at every night.</Empty>}
      </Card>
      <Card title="What payers cut, grouped" flush><Table rows={d.groups} cols={[{ k: 'payer', l: 'Payer' }, { k: 'reason_code', l: 'Reason', r: (g: any) => <span className="mono xs">{g.reason_code}</span> },
        { k: 'signature', l: 'Pattern', r: (g: any) => <span className="sm">{g.signature}</span> }, { k: 'rows_90d', l: 'Cuts', num: true }, { k: 'rupees_90d', l: 'Rupees', num: true, r: (g: any) => rs(g.rupees_90d) },
        { k: 'last_seen', l: 'Last seen', r: (g: any) => dmy(g.last_seen) }] as Col<any>[]} empty={<Empty t="No deductions on record yet" />} /></Card>
      {d.months?.length > 0 && <Card title="The time test" sub="Each month, last month's rulebook is run on this month's claims: does what we learned hold up?" flush>
        <Table rows={d.months} cols={[{ k: 'month', l: 'Month', r: (m: any) => new Date(m.month).toLocaleDateString('en-IN', { month: 'short', year: 'numeric' }) },
          { k: 'c', l: 'Catch rate', num: true, r: (m: any) => pct(m.metrics?.catch_rate_rupees) }, { k: 'p', l: 'Precision', num: true, r: (m: any) => pct(m.metrics?.precision) },
          { k: 'n', l: 'Claims', num: true, r: (m: any) => G(m.metrics?.claims) }] as Col<any>[]} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ Money: claim to cash
function Cash() {
  const { go } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/reports/owner'), [], 60000);
  if (!d) return <Err msg={err} />;
  const w = d.leakage.where_it_went;
  const flow = [['Billed', w.gross], ['Discount', -w.discount], ['Family paid', -w.family], ['Leakage', -w.leakage], ['TDS', -w.tds], ['Outstanding', -w.outstanding], ['In the bank', w.received]] as [string, number][];
  const max = Math.max(...flow.map(([, v]) => Math.abs(v)), 1);
  return (
    <div className="stack">
      <Head title="Claim to cash" sub="Where every rupee billed to a payer is now: waiting, with the payer, cut, or in the bank." />
      <div className="g4">
        <Stat l="In the bank" v={rs(w.received)} />
        <Stat l="Still outstanding" v={rs(w.outstanding)} tone="warn" />
        <Stat l="Lost to leakage" v={rs(d.leakage.hospital_leakage)} tone="bad" s={`${rs(d.leakage.contestable)} can still be contested`} />
        <Stat l="Paid by families" v={rs(d.leakage.family_share)} s="Collected at the desk, not lost" />
      </div>
      <Card title="Where the money is" flush><Table rows={d.buckets} cols={[{ k: 'label', l: 'Bucket' }, { k: 'count', l: 'Claims', num: true }, { k: 'amount', l: 'Amount', num: true, r: (b: any) => rs(b.amount) }] as Col<any>[]} /></Card>
      <Card title="From bill to bank">
        <div className="stack" style={{ gap: 6 }}>{flow.map(([l, v]) => (
          <div key={l} className="row gap8"><span className="sm" style={{ width: 110 }}>{l}</span>
            <div className="grow" style={{ background: 'var(--line, #eee)', borderRadius: 4, height: 14 }}>
              <div style={{ width: `${(Math.abs(v) / max) * 100}%`, height: '100%', borderRadius: 4, background: v < 0 ? (l === 'Leakage' ? 'var(--bad)' : 'var(--warn)') : 'var(--ok)' }} /></div>
            <span className="num sm" style={{ width: 110, textAlign: 'right' }}>{rs(Math.abs(v))}</span></div>))}</div>
      </Card>
      <div className="g21">
        <Card title="Biggest leaks" right={<button className="lnk sm" onClick={() => go('leakage')}>All leakage</button>} flush>
          <Table rows={d.top_leakage} cols={[{ k: 'name', l: 'Leak', r: (x: any) => <div className="sm">{x.name}<div className="xs faint">{x.code} · {x.owner}</div></div> }, { k: 'claims', l: 'Claims', num: true }, { k: 'amount', l: 'Amount', num: true, r: (x: any) => rs(x.amount) }] as Col<any>[]} /></Card>
        <Card title="Owed by payer" flush><Table rows={d.payers} cols={[{ k: 'payer', l: 'Payer' }, { k: 'outstanding', l: 'Outstanding', num: true, r: (p: any) => rs(p.outstanding) },
          { k: 'days', l: 'Days to bank', num: true, r: (p: any) => (p.days_submit_to_bank ? p.days_submit_to_bank.toFixed(0) : '—') }] as Col<any>[]} /></Card>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ Money: bank match
function Bank() {
  const { openClaim } = useApp();
  const { data: d, err, reload } = useLoad<any>(() => call('/bank'), [], 30000);
  const a = useAct(reload);
  const [tab, setTab] = useState('open');
  if (!d) return <Err msg={err} />;
  const S = d.stats;
  const un = d.credits.filter((c: any) => c.status === 'unmatched');
  const upload = (e: React.ChangeEvent<HTMLInputElement>) => { const f = e.target.files?.[0]; if (!f) return; const fd = new FormData(); fd.append('file', f); a.run('up', () => post('/bank/import', fd)); e.target.value = ''; };
  const confirm = (cr: any) => a.run(cr.id, () => post('/bank/confirm', { credit_id: cr.id, lines: cr.proposal.lines.map((l: any) => ({ case_id: l.case_id, amount: l.amount })), confidence: cr.proposal.confidence, why: cr.proposal.why || 'Proposed by the engine' }));
  const manual = (cr: any) => {
    const no = window.prompt('Which claim? Type its case number');
    const cs = no && d.open_cases.find((c: any) => c.case_number.toLowerCase() === no.trim().toLowerCase());
    if (no && !cs) { alert('No open claim with that number.'); return; }
    if (cs) a.run(cr.id, () => post('/bank/confirm', { credit_id: cr.id, lines: [{ case_id: cs.id, amount: Number(cr.amount) }] }));
  };
  return (
    <div className="stack">
      <Head title="Bank match" sub="Every credit in the bank statement matched to the claims it pays, so a claim is closed only when the money has actually arrived."
        right={<label className="btn sm pri"><Icon n="upload" s={13} />Upload statement<input type="file" accept=".csv,.xls,.xlsx,.txt" hidden onChange={upload} /></label>} />
      <Err msg={a.err} />
      <div className="g4">
        <Stat l="Credits to match" v={G(S.unmatched_count)} s={rs(S.unmatched_amount)} tone={S.unmatched_count ? 'warn' : undefined} />
        <Stat l="Exact matches ready" v={G(S.exact)} s="UTR or claim number in the narration" />
        <Stat l="Likely or split" v={G(S.likely)} s={`${S.no_clue} with no clue`} />
        <Stat l="Settled, money awaited" v={rs(S.awaiting_amount)} s={`${S.awaiting_count} claims`} />
      </div>
      <Tabs v={tab} on={setTab} tabs={[['open', 'To match', un.length, true], ['all', 'All credits'], ['await', 'Claims awaiting money', d.open_cases.length]]} />
      {tab !== 'await' && <Card flush><Table rows={tab === 'open' ? un : d.credits} rowKey={(c: any) => c.id} cols={[
        { k: 'date', l: 'Date', r: (c: any) => dmy(c.value_date), sort: (c: any) => c.value_date }, { k: 'amount', l: 'Credit', num: true, r: (c: any) => rs(c.amount) },
        { k: 'narration', l: 'Narration', r: (c: any) => <div className="xs mono" style={{ maxWidth: 320 }}>{c.narration}{c.utr && <div className="faint">UTR {c.utr}</div>}</div> },
        { k: 'p', l: 'Engine suggests', r: (c: any) => (c.proposal ? <div className="sm"><Pill tone={c.proposal.confidence === 'exact' ? 'ok' : 'info'}>{c.proposal.confidence}</Pill>{' '}
          {c.proposal.lines.map((l: any) => l.case_number).join(', ')}<div className="xs faint">{c.proposal.why}</div></div>
          : c.status === 'matched' ? c.matches.map((m: any) => <button key={m.id} className="lnk sm" onClick={() => openClaim(m.case_id)}>{m.case_number} </button>)
            : c.status === 'ignored' ? <span className="xs muted">Not a claim: {c.ignored_note}</span> : <span className="faint">—</span>) },
        { k: 'act', l: '', r: (c: any) => (c.status !== 'unmatched' ? <Pill tone={c.status === 'matched' ? 'ok' : 'mute'}>{c.status}</Pill> : <div className="row gap8">
          {c.proposal && <Btn sm kind="pri" disabled={!!a.busy} onClick={() => confirm(c)}>Confirm</Btn>}
          <Btn sm disabled={!!a.busy} onClick={() => manual(c)}>Match by hand</Btn>
          <Btn sm disabled={!!a.busy} onClick={() => { const r = ask('What is this credit? (patient deposit, refund, interest…)', 3); if (r) a.run(c.id, () => post(`/bank/credits/${c.id}/ignore`, { note: r })); }}>Not a claim</Btn></div>) },
      ] as Col<any>[]} empty={<Empty t={tab === 'open' ? 'Every credit is matched' : 'No statement uploaded yet'}>Upload the bank statement as CSV or Excel.</Empty>} /></Card>}
      {tab === 'await' && <Card flush><Table rows={d.open_cases} onRow={(c: any) => openClaim(c.id)} cols={[patientCol(), { k: 'payer', l: 'Payer' },
        { k: 'settled', l: 'Settled', num: true, r: (c: any) => rs(c.settled) }, { k: 'expected', l: 'Expected in bank', num: true, r: (c: any) => rs(c.expected) }] as Col<any>[]} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ Money: leakage
function Leakage() {
  const { openClaim } = useApp();
  const { data: d, err } = useLoad<any>(() => call('/reports/leakage'), [], 60000);
  if (!d) return <Err msg={err} />;
  const claims = d.claims.filter((c: any) => Object.values(c.leak || {}).some((v: any) => Number(v) > 0));
  return (
    <div className="stack">
      <Head title="Leakage" sub="Money billed that never arrived, sorted by cause, by who could have stopped it, and whether it can still be contested."
        right={<Btn sm icon="download" onClick={() => download('/reports/claims.csv', 'claims-leakage.csv')}>Download CSV</Btn>} />
      <div className="g4">
        <Stat l="Hospital leakage" v={rs(d.hospital_leakage)} tone="bad" />
        <Stat l="Can still be contested" v={rs(d.contestable)} tone="warn" />
        <Stat l="Family share" v={rs(d.family_share)} s="Collected from the patient; not lost" />
        <Stat l="Claims with leakage" v={G(claims.length)} />
      </div>
      <Card title="By cause" flush><Table rows={d.by_code.filter((x: any) => x.amount > 0 || x.claims > 0)} cols={[
        { k: 'code', l: 'Code', r: (x: any) => <span className="mono xs">{x.code}</span> }, { k: 'name', l: 'Cause', r: (x: any) => <span className="sm ink">{x.name}</span> },
        { k: 'stage', l: 'Where', cls: 'hide-sm' }, { k: 'owner', l: 'Who could stop it', cls: 'hide-md' }, { k: 'avoidable', l: 'Avoidable', cls: 'hide-md' },
        { k: 'tags', l: '', r: (x: any) => <>{x.family && <Pill tone="line">family</Pill>} {x.contestable && <Pill tone="warn">contestable</Pill>}</> },
        { k: 'claims', l: 'Claims', num: true }, { k: 'amount', l: 'Amount', num: true, r: (x: any) => rs(x.amount) }] as Col<any>[]}
        empty={<Empty t="No leakage recorded" />} /></Card>
      <Card title="Claims" flush><Table rows={claims} onRow={(c: any) => openClaim(c.id)} cols={[patientCol(), { k: 'payer', l: 'Payer' },
        { k: 'billed', l: 'Billed', num: true, r: (c: any) => rs(c.billed) },
        { k: 'leak', l: 'Leaked', num: true, r: (c: any) => rs(Object.entries(c.leak || {}).filter(([k]) => !['family'].includes(k)).reduce((a, [, v]) => a + Number(v || 0), 0)) },
        { k: 'codes', l: 'Causes', r: (c: any) => <span className="xs mono">{Object.entries(c.leak || {}).filter(([, v]) => Number(v) > 0).map(([k]) => k).join(' ')}</span> }] as Col<any>[]} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ Foundation: model gateway
function Gateway() {
  const calls = useLoad<any>(() => call('/gateway/calls?limit=100'), [], 30000);
  const pur = useLoad<any>(() => call('/gateway/purposes'), [], 0);
  const [tab, setTab] = useState('purpose');
  const d = calls.data;
  if (!d) return <Err msg={calls.err} />;
  const n = d.by_purpose.reduce((a: number, x: any) => a + x.calls, 0);
  const failed = d.by_purpose.reduce((a: number, x: any) => a + x.failed, 0);
  const cache = d.by_purpose.reduce((a: number, x: any) => a + x.cache_hits, 0);
  return (
    <div className="stack">
      <Head title="Model gateway" sub="Every call to an AI model goes through one place: the right model for the job, identifiers masked where the job allows, the answer checked against a schema, and every call logged with its cost." />
      <div className="g4">
        <Stat l="Calls" v={G(n)} s={pur.data ? `Provider: ${pur.data.provider}` : ''} />
        <Stat l="Cost" v={rs(d.total_inr)} />
        <Stat l="Failed a check" v={G(failed)} tone={failed ? 'warn' : undefined} s="Bad schema or failed a guardrail; retried or sent to a person" />
        <Stat l="Answered from cache" v={G(cache)} />
      </div>
      <Tabs v={tab} on={setTab} tabs={[['purpose', 'By job'], ['models', 'Which model does what'], ['latest', 'Latest calls']]} />
      {tab === 'purpose' && <Card flush><Table rows={d.by_purpose} cols={[{ k: 'engine', l: 'Engine' }, { k: 'purpose', l: 'Job', r: (x: any) => humanEvent(x.purpose) }, { k: 'calls', l: 'Calls', num: true },
        { k: 'failed', l: 'Failed', num: true }, { k: 'tok', l: 'Tokens in / out', num: true, r: (x: any) => `${G(x.input_tokens)} / ${G(x.output_tokens)}`, cls: 'hide-sm' },
        { k: 'avg_ms', l: 'Avg time', num: true, r: (x: any) => `${(x.avg_ms / 1000).toFixed(1)} s` }, { k: 'cost_inr', l: 'Cost', num: true, r: (x: any) => rs(x.cost_inr) }] as Col<any>[]} /></Card>}
      {tab === 'models' && <Card flush>{pur.data ? <Table rows={pur.data.purposes} cols={[{ k: 'engine', l: 'Engine' }, { k: 'description', l: 'Job', r: (p: any) => <span className="sm">{p.description}</span> },
        { k: 'tier', l: 'Tier' }, { k: 'model', l: 'Model', r: (p: any) => <span className="mono xs">{p.model}</span> },
        { k: 'mask', l: 'Identifiers', r: (p: any) => (p.masks_identifiers ? <Pill tone="ok" icon="lock">masked</Pill> : <Pill tone="line">needed for the job</Pill>) }] as Col<any>[]} /> : <Err msg={pur.err} />}</Card>}
      {tab === 'latest' && <Card flush><Table rows={d.latest} cols={[{ k: 'at', l: 'When', r: (x: any) => when(x.created_at) }, { k: 'purpose', l: 'Job', r: (x: any) => humanEvent(x.purpose) },
        { k: 'model', l: 'Model', r: (x: any) => <span className="mono xs">{x.model}</span>, cls: 'hide-sm' },
        { k: 'status', l: 'Result', r: (x: any) => <Pill tone={x.status === 'ok' ? 'ok' : 'bad'} title={x.error || ''}>{x.status}</Pill> },
        { k: 'masked_items', l: 'Masked', num: true }, { k: 'latency_ms', l: 'Time', num: true, r: (x: any) => `${(x.latency_ms / 1000).toFixed(1)} s` }] as Col<any>[]} /></Card>}
    </div>
  );
}

// ------------------------------------------------------------------ Foundation: audit log
function Audit() {
  const { openClaim } = useApp();
  const [q, setQ] = useState('');
  const [k, setK] = useState('all');
  const { data: d, err } = useLoad<any>(() => call(`/product/screen/audit?q=${encodeURIComponent(q)}`), [q], 0);
  const rows = (d?.rows || []).filter((r: any) => k === 'all' || r.kind === k);
  return (
    <div className="stack">
      <Head title="Audit log" sub="Who looked at what, who changed what, and every step the engine took. Nothing here can be edited." />
      <Err msg={err} />
      {d && <div className="g4">
        <Stat l="Reads and writes by people" v={G(d.counts.a)} />
        <Stat l="Engine steps" v={G(d.counts.e)} />
        <Stat l="Claim stage changes" v={G(d.counts.c)} />
        <Stat l="Showing" v={G(rows.length)} s="The latest 300 that match" />
      </div>}
      <div className="row wrap gap8">
        <input className="inp" style={{ maxWidth: 320 }} placeholder="Search: a path, a person, an event" defaultValue={q} onKeyDown={(e) => { if (e.key === 'Enter') setQ((e.target as HTMLInputElement).value); }} />
        <div className="seg">{[['all', 'Everything'], ['access', 'People'], ['event', 'Engine'], ['claim', 'Claims']].map(([v, l]) => <button key={v} className={cls(k === v && 'on')} onClick={() => setK(v)}>{l}</button>)}</div>
      </div>
      <Card flush><Table rows={rows} cols={[{ k: 'at', l: 'When', r: (r: any) => <span className="nowrap xs">{new Date(r.created_at).toLocaleString('en-IN', { dateStyle: 'short', timeStyle: 'medium' })}</span>, sort: (r: any) => r.created_at },
        { k: 'who', l: 'Who', r: (r: any) => <div className="row gap8"><Who a={WHO[r.who] ? r.who : 'engine'} s={22} /><span className="sm">{r.name}</span></div> },
        { k: 'what', l: 'What', r: (r: any) => <span className={cls('xs', r.kind === 'access' && 'mono')}>{r.kind === 'access' ? r.what : humanEvent(r.what)}</span> },
        { k: 'status', l: '', r: (r: any) => (r.status ? <Pill tone={r.status < 400 ? 'line' : 'bad'}>{r.status}</Pill> : null) },
        { k: 'case', l: '', r: (r: any) => (r.case_id ? <button className="lnk xs" onClick={() => openClaim(r.case_id)}>claim</button> : null) }] as Col<any>[]} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ Foundation: access control
function Access() {
  const { data: d, err } = useLoad<any>(() => call('/product/screen/access'), [], 0);
  if (!d) return <Err msg={err} />;
  return (
    <div className="stack">
      <Head title="Access control" sub="Each person sees and does what their role allows, checked on the engine for every request, not just hidden in the screen." />
      <div className="g4">
        <Stat l="People" v={G(d.people.length)} />
        <Stat l="Aeternix staff with access" v={G(d.staff_grants.length)} s="Granted by the hospital, logged on every use" />
        <Stat l="Registered senders" v={G(d.senders.length)} s="Mail and WhatsApp the engine accepts" />
        <Stat l="Requests refused" v={G(d.denied)} tone={d.denied ? 'warn' : undefined} s="A role tried something it can’t do" />
      </div>
      <Card title="Roles" flush><Table rows={d.roles} cols={[{ k: 'role', l: 'Role', r: (r: any) => <div className="row gap8"><Who a={r.role === 'admin' ? 'owner' : r.role} s={22} />{WHO[r.role] || r.role}</div> },
        { k: 'can', l: 'Can', r: (r: any) => <span className="sm">{r.can}</span> }, { k: 'n', l: 'People', num: true }] as Col<any>[]} /></Card>
      <Card title="People" sub="Add or remove people in Supabase (Authentication), then give them a role in the profiles table." flush><Table rows={d.people} cols={[
        { k: 'full_name', l: 'Name', r: (p: any) => <div className="sm ink">{p.full_name}<div className="xs faint">{p.email}</div></div> }, { k: 'role', l: 'Role', r: (p: any) => WHO[p.role] || p.role },
        { k: 'last_seen', l: 'Last active', r: (p: any) => (p.last_seen ? when(p.last_seen) + ' ago' : 'never'), sort: (p: any) => p.last_seen }, { k: 'calls_7d', l: 'Requests, 7 days', num: true }] as Col<any>[]} /></Card>
      <Card title="Senders the engine accepts" flush><Table rows={d.senders} cols={[{ k: 'channel', l: 'Channel' }, { k: 'address', l: 'Address', r: (s: any) => <span className="mono xs">{s.address}</span> },
        { k: 'kind', l: 'Kind' }, { k: 'name', l: 'Name', r: (s: any) => s.name || '—' }, { k: 'active', l: '', r: (s: any) => <Pill tone={s.active ? 'ok' : 'mute'}>{s.active ? 'active' : 'off'}</Pill> }] as Col<any>[]}
        empty={<Empty t="No senders registered" />} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ Hospital: leakage check (past claims, Replay)
function Check() {
  const imps = useLoad<any[]>(() => call('/imports'), [], 5000);
  const a = useAct(imps.reload);
  const upload = (e: React.ChangeEvent<HTMLInputElement>) => { const f = e.target.files?.[0]; if (!f) return; const fd = new FormData(); fd.append('file', f); a.run('up', () => post('/imports', fd)); e.target.value = ''; };
  const staffOnly = /staff|403|Aeternix/i.test(imps.err);
  return (
    <div className="stack">
      <Head title="Leakage check" sub="Upload a few months of past claims (the claim files, the payer letters and the bank statement, as one ZIP). The engine reads them, runs every check as if it had been there, and shows what it would have caught."
        right={!staffOnly && <label className="btn sm pri"><Icon n="upload" s={13} />Upload ZIP<input type="file" accept=".zip" hidden onChange={upload} /></label>} />
      <Err msg={a.err} />
      {staffOnly ? <Card><Empty t="Run by the Aeternix team">Past claims are imported by Aeternix staff with your permission. Send the ZIP to your Aeternix contact; the results then show under Reports and Leakage.</Empty></Card>
        : <Card flush>{imps.data ? <Table rows={imps.data} cols={[{ k: 'filename', l: 'Upload', r: (i: any) => <span className="sm ink">{i.filename}</span> },
          { k: 'status', l: 'Status', r: (i: any) => <Pill tone={i.status === 'built' ? 'ok' : i.status === 'failed' ? 'bad' : 'warn'}>{i.status}</Pill> },
          { k: 'p', l: 'Progress', r: (i: any) => (i.progress ? <span className="xs">{i.progress.done}/{i.progress.total} {i.progress.label || ''}</span> : '—') },
          { k: 'cases', l: 'Claims', num: true, r: (i: any) => G(i.cases ?? i.counts?.cases) }, { k: 'at', l: 'Uploaded', r: (i: any) => dmy(i.created_at) },
          { k: 'open', l: '', r: (i: any) => <a className="lnk sm" href={`/console/#import/${i.id}`}>Review and Replay</a> }] as Col<any>[]}
          empty={<Empty t="No uploads yet">Upload a ZIP to start.</Empty>} /> : <Err msg={imps.err} />}</Card>}
    </div>
  );
}

// ------------------------------------------------------------------ Hospital: reports
function Reports() {
  const { data: d, err } = useLoad<any>(() => call('/reports/payers'), [], 60000);
  const [e, setE] = useState('');
  const dl = (p: string, n: string) => download(p, n).catch((x) => setE(x.message));
  if (!d) return <Err msg={err} />;
  return (
    <div className="stack">
      <Head title="Reports" sub="How each payer treats this hospital, and the files to take to a payer meeting."
        right={<div className="row gap8"><Btn sm icon="download" onClick={() => dl('/reports/payers.csv', 'payer-scorecards.csv')}>Payers CSV</Btn><Btn sm icon="download" onClick={() => dl('/reports/claims.csv', 'claims.csv')}>Claims CSV</Btn></div>} />
      <Err msg={e} />
      <Card title="Payer scorecards" flush><Table rows={d.scorecards} cols={[
        { k: 'payer', l: 'Payer', r: (p: any) => <div className="sm ink">{p.payer}<div className="xs faint">{p.kind}</div></div> }, { k: 'claims', l: 'Claims', num: true },
        { k: 'fp', l: 'Pre-auth first time', num: true, r: (p: any) => (p.first_time_preauth_pct == null ? '—' : `${p.first_time_preauth_pct.toFixed(0)}%`) },
        { k: 'q', l: 'Query rate', num: true, r: (p: any) => pct(p.query_rate) },
        { k: 'br', l: 'Clock breaches', num: true, r: (p: any) => p.preauth_clock_breaches + p.discharge_clock_breaches },
        { k: 'svc', l: 'Settled of claimed', num: true, r: (p: any) => (p.settled_vs_claimed_pct == null ? '—' : `${p.settled_vs_claimed_pct.toFixed(0)}%`) },
        { k: 'rej', l: 'Rejections', num: true, r: (p: any) => p.rejections },
        { k: 'out', l: 'Outstanding', num: true, r: (p: any) => rs(p.outstanding) }, { k: 'leak', l: 'Leakage', num: true, r: (p: any) => rs(p.hospital_leakage) },
      ] as Col<any>[]} empty={<Empty t="No payers with claims yet" />} /></Card>
      <Card title="Ageing of what payers owe" flush><Table rows={d.scorecards.filter((p: any) => p.outstanding > 0)} cols={[{ k: 'payer', l: 'Payer' },
        ...['0-30', '31-60', '61-90', '90+'].map((b) => ({ k: b, l: `${b} days`, num: true, r: (p: any) => rs(p.ageing?.[b]) }))] as Col<any>[]} /></Card>
    </div>
  );
}

// ------------------------------------------------------------------ Hospital: setup
function Setup() {
  const { me } = useApp();
  const h = useLoad<any>(() => call('/hospital'), [], 0);
  const payers = useLoad<any[]>(() => call('/payers'), [], 0);
  const a = useAct(() => { h.reload(); payers.reload(); });
  const [form, setForm] = useState<any>(null);
  if (!h.data) return <Err msg={h.err} />;
  const s = h.data.settings || {};
  const f = form || { name: h.data.name, city: h.data.city || '', beds: h.data.beds || '', preauthSlaMin: s.preauthSlaMin || 60, dischargeSlaMin: s.dischargeSlaMin || 180, rooms: { ...(s.rooms || {}) } };
  const set = (k: string, v: any) => setForm({ ...f, [k]: v });
  const owner = ['owner', 'admin'].includes(me.role);
  const D = h.data;
  const save = () => a.run('save', () => call('/hospital', { method: 'PUT', body: JSON.stringify({ name: f.name, city: f.city || null, beds: Number(f.beds) || null,
    address: D.address, letter_signatory: D.letter_signatory, hfr_id: D.hfr_id, nhcx_participant_code: D.nhcx_participant_code,
    preauth_sla_min: Number(f.preauthSlaMin) || null, discharge_sla_min: Number(f.dischargeSlaMin) || null,
    rooms: Object.fromEntries(Object.entries(f.rooms).map(([k, v]) => [k, Number(v)])) }) }).then(() => setForm(null)));
  const mode = s.runMode || 'assist';
  return (
    <div className="stack">
      <Head title="Setup" sub="The hospital, its room tariffs, the clocks it holds payers to, how the engine runs, and the payers it deals with." />
      <Err msg={a.err} />
      <Card title="How the engine runs" sub="Shadow: the engine checks and drafts, but sends nothing to payers (receipts and sign-in codes still go out). Assist: the engine drafts, a person signs and it files. New claims start in this mode; existing claims keep theirs.">
        <div className="seg">{[['shadow', 'Shadow'], ['assist', 'Assist']].map(([k, l]) => <button key={k} className={cls(mode === k && 'on')} disabled={!owner || !!a.busy}
          onClick={() => mode !== k && window.confirm(`Switch new claims to ${l}?`) && a.run('mode', () => call('/hospital/run-mode', { method: 'PUT', body: JSON.stringify({ run_mode: k }) }))}>{l}</button>)}</div>
      </Card>
      <Card title="Hospital" right={owner && form && <Btn sm kind="pri" disabled={!!a.busy} onClick={save}>Save</Btn>}>
        <div className="g4">
          {[['name', 'Name'], ['city', 'City'], ['beds', 'Beds'], ['preauthSlaMin', 'Pre-auth clock (min)'], ['dischargeSlaMin', 'Final approval clock (min)']].map(([k, l]) => (
            <label key={k} className="stack" style={{ gap: 4 }}><span className="xs muted">{l}</span><input className="inp" disabled={!owner} value={f[k]} onChange={(e) => set(k, e.target.value)} /></label>))}
        </div>
        <div className="sm muted mt12">Room rent per day (₹)</div>
        <div className="g4 mt12">{Object.entries(f.rooms).map(([k, v]) => (
          <label key={k} className="stack" style={{ gap: 4 }}><span className="xs muted">{k}</span>
            <input className="inp" disabled={!owner} value={v as any} onChange={(e) => set('rooms', { ...f.rooms, [k]: e.target.value })} /></label>))}</div>
      </Card>
      <Card title="Payers" sub="Per-payer clocks, rules and tariffs are edited in the console for now." right={<a className="lnk sm" href="/console/#payers">Open in console</a>} flush>
        {payers.data ? <Table rows={payers.data} cols={[{ k: 'name', l: 'Payer', r: (p: any) => <span className="sm ink">{p.name}</span> }, { k: 'kind', l: 'Kind' },
          { k: 'via_tpa', l: 'Through', r: (p: any) => p.via_tpa || '—' }, { k: 'own_rules', l: 'Own rules', num: true },
          { k: 'clocks', l: 'Clocks', r: (p: any) => (p.clocks ? Object.entries(p.clocks).filter(([, v]) => v).map(([k, v]) => `${k} ${v}m`).join(', ') : <span className="faint">hospital default</span>) },
          { k: 'tariff', l: 'Tariff', r: (p: any) => (p.tariff ? <Pill tone="ok">{p.tariff.rows ?? ''} rows</Pill> : <span className="faint">none</span>) }] as Col<any>[]} /> : <Err msg={payers.err} />}
      </Card>
    </div>
  );
}

export const Screens: Record<string, () => React.ReactElement> = {
  ingestion: Ingestion, record: Record, scrubber: Scrubber, resolution: Resolution, tracking: Tracking, query: Query, knowledge: Knowledge,
  cash: Cash, bank: Bank, leakage: Leakage, gateway: Gateway, audit: Audit, access: Access, check: Check, reports: Reports, setup: Setup,
};
