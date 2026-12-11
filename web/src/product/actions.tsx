/** The desk's work inside the product UI: admit, upload, edit the bill, move a claim, check and sign off,
 * sign and send query replies, manage people, and the Aeternix team's console screens. Every action calls the engine's
 * own endpoint, so its rules (roles, sign-off before filing, run mode, locked versions) apply unchanged. */
import React, { useEffect, useState, type ReactNode } from 'react';
import { Btn, Card, Empty, Err, Pill, Table, Who, WHO, call, cls, pct, rs, useApp, useLoad, when, type Col } from './ui';

const post = (path: string, body?: any, method = 'POST') =>
  call(path, { method, body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body) });

// ------------------------------------------------------------------ modal and fields
export function Modal({ title, sub, onClose, children, foot, wide }: { title: string; sub?: ReactNode; onClose: () => void; children: ReactNode; foot?: ReactNode; wide?: boolean }) {
  useEffect(() => { const f = (e: KeyboardEvent) => e.key === 'Escape' && onClose(); window.addEventListener('keydown', f); return () => window.removeEventListener('keydown', f); }, [onClose]);
  return (
    <div className="mdl-bg" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={cls('mdl', wide && 'wide')} role="dialog" aria-label={title}>
        <div className="mdl-h"><div className="grow"><h3>{title}</h3>{sub && <div className="sub">{sub}</div>}</div><button className="lnk" onClick={onClose} aria-label="Close">✕</button></div>
        <div className="mdl-b">{children}</div>
        {foot && <div className="mdl-f">{foot}</div>}
      </div>
    </div>
  );
}
function Field({ l, children, hint }: { l: string; children: ReactNode; hint?: string }) {
  return <label className="fld"><span className="xs muted">{l}</span>{children}{hint && <span className="xs faint">{hint}</span>}</label>;
}
const Inp = (p: React.InputHTMLAttributes<HTMLInputElement>) => <input className="inp" style={{ width: '100%' }} {...p} />;

function useBusy() {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const run = async (f: () => Promise<any>) => { setBusy(true); setErr(''); try { return await f(); } catch (e: any) { setErr(e.message); } finally { setBusy(false); } };
  return { busy, err, run, setErr };
}

// ------------------------------------------------------------------ new admission
export function NewAdmission({ onClose }: { onClose: () => void }) {
  const { openClaim } = useApp();
  const payers = useLoad<any[]>(() => call('/payers'), [], 0);
  const b = useBusy();
  const [f, setF] = useState<any>({ patient_name: '', sex: '', dob: '', payer_id: '', policy_number: '', sum_insured: '', room_category: 'general', treating_doctor: '', provisional_dx: '', icd10: '', procedure_id: '' });
  const set = (k: string) => (e: any) => setF({ ...f, [k]: e.target.value });
  const save = () => b.run(async () => {
    const body: any = Object.fromEntries(Object.entries(f).filter(([, v]) => v !== ''));
    if (body.sum_insured) body.sum_insured = Number(body.sum_insured);
    const c = await post('/cases', body);
    onClose(); openClaim(c.id);
  });
  return (
    <Modal title="New admission" sub="Starts a cashless claim. The engine creates version 1 of the claim record." onClose={onClose}
      foot={<><Err msg={b.err} /><span className="grow" /><Btn onClick={onClose}>Cancel</Btn><Btn kind="pri" disabled={b.busy || !f.patient_name || !f.payer_id || !f.policy_number} onClick={save}>Admit</Btn></>}>
      <div className="fgrid">
        <Field l="Patient name"><Inp value={f.patient_name} onChange={set('patient_name')} autoFocus /></Field>
        <Field l="Sex"><select className="inp" value={f.sex} onChange={set('sex')}><option value="">—</option><option value="F">Female</option><option value="M">Male</option><option value="O">Other</option></select></Field>
        <Field l="Date of birth"><Inp type="date" value={f.dob} onChange={set('dob')} /></Field>
        <Field l="Payer"><select className="inp" value={f.payer_id} onChange={set('payer_id')}><option value="">Choose…</option>{(payers.data || []).map((p) => <option key={p.id} value={p.id}>{p.name}{p.via_tpa ? ` (via ${p.via_tpa})` : ''}</option>)}</select></Field>
        <Field l="Policy or card number"><Inp value={f.policy_number} onChange={set('policy_number')} /></Field>
        <Field l="Sum insured (₹)"><Inp inputMode="numeric" value={f.sum_insured} onChange={set('sum_insured')} /></Field>
        <Field l="Room"><select className="inp" value={f.room_category} onChange={set('room_category')}>{['general', 'twin', 'single', 'deluxe', 'icu'].map((r) => <option key={r}>{r}</option>)}</select></Field>
        <Field l="Treating doctor"><Inp value={f.treating_doctor} onChange={set('treating_doctor')} /></Field>
        <Field l="Provisional diagnosis"><Inp value={f.provisional_dx} onChange={set('provisional_dx')} /></Field>
        <Field l="ICD-10 (if known)"><Inp value={f.icd10} onChange={set('icd10')} /></Field>
        <Field l="Procedure code (if known)" hint="Package or procedure id the payer uses"><Inp value={f.procedure_id} onChange={set('procedure_id')} /></Field>
      </div>
    </Modal>
  );
}

// ------------------------------------------------------------------ moving a claim
/** What each move asks for. Fields match the engine's state machine guards. */
const MOVES: Record<string, { l: string; hint?: string; fields?: [string, string, 'num' | 'text' | 'long'][]; tone?: string; files?: boolean }> = {
  start_preauth: { l: 'Start pre-auth' },
  submit_preauth: { l: 'File pre-auth', files: true, hint: 'Needs a named sign-off on this version first.', fields: [['estimate', 'Estimate (₹)', 'num'], ['provisional_dx', 'Provisional diagnosis', 'text'], ['icd10', 'ICD-10', 'text']] },
  preauth_query: { l: 'Payer sent a query', tone: 'warn', fields: [['query_text', 'The query, as the payer wrote it', 'long']] },
  answer_preauth_query: { l: 'Reply sent to the query', fields: [['reply_text', 'What was sent', 'long']] },
  preauth_approved: { l: 'Pre-auth approved', tone: 'ok', fields: [['approved_amount', 'Approved amount (₹)', 'num']] },
  preauth_denied: { l: 'Pre-auth denied', tone: 'bad', fields: [['reason', 'Reason given', 'long']] },
  enhancement_approved: { l: 'Enhancement approved', fields: [['approved_amount', 'New approved total (₹)', 'num']] },
  advise_discharge: { l: 'Discharge advised' },
  request_final_auth: { l: 'Request final approval', files: true, hint: 'Needs a named sign-off on this version first.', fields: [['billed_amount', 'Final bill (₹)', 'num']] },
  discharge_query: { l: 'Payer sent a query', tone: 'warn', fields: [['query_text', 'The query', 'long']] },
  answer_discharge_query: { l: 'Reply sent to the query', fields: [['reply_text', 'What was sent', 'long']] },
  final_auth_approved: { l: 'Final approval received', tone: 'ok', fields: [['approved_amount', 'Final approved amount (₹)', 'num']] },
  prepare_claim: { l: 'Prepare the claim file' },
  submit_claim: { l: 'Submit the claim', files: true, hint: 'Needs a named sign-off on this version first.' },
  claim_query: { l: 'Payer sent a query', tone: 'warn', fields: [['query_text', 'The query', 'long']] },
  answer_claim_query: { l: 'Reply sent to the query', fields: [['reply_text', 'What was sent', 'long']] },
  settlement_letter: { l: 'Settlement letter received', tone: 'ok', fields: [['settled_amount', 'Settled amount (₹)', 'num'], ['payer_ref', 'Payer reference', 'text']] },
  claim_rejected: { l: 'Claim rejected', tone: 'bad', fields: [['reason', 'Reason given', 'long']] },
  bank_credit_matched: { l: 'Money received', tone: 'ok', hint: 'Usually done from Bank match.', fields: [['received_amount', 'Amount credited (₹)', 'num'], ['utr', 'UTR', 'text']] },
  close: { l: 'Close the claim' },
  reopen_for_appeal: { l: 'Reopen for appeal', fields: [['reason', 'Why', 'long']] },
};

export function Move({ c, ev, onClose, done }: { c: any; ev: string; onClose: () => void; done: () => void }) {
  const m = MOVES[ev] || { l: ev };
  const [p, setP] = useState<any>(() => Object.fromEntries((m.fields || []).map(([k]) => [k, c[k] ?? ''])));
  const b = useBusy();
  const go = () => b.run(async () => {
    const payload = Object.fromEntries(Object.entries(p).filter(([, v]) => v !== '' && v != null).map(([k, v]) => [k, (m.fields || []).find((f) => f[0] === k)?.[2] === 'num' ? Number(v) : v]));
    await post(`/cases/${c.id}/events`, { event: ev, payload });
    onClose(); done();
  });
  return (
    <Modal title={m.l} sub={m.hint} onClose={onClose}
      foot={<><Err msg={b.err} /><span className="grow" /><Btn onClick={onClose}>Cancel</Btn><Btn kind="pri" disabled={b.busy} onClick={go}>{m.l}</Btn></>}>
      {(m.fields || []).length ? <div className="stack" style={{ gap: 10 }}>{(m.fields || []).map(([k, l, t]) => (
        <Field key={k} l={l}>{t === 'long' ? <textarea className="inp" rows={4} style={{ width: '100%' }} value={p[k]} onChange={(e) => setP({ ...p, [k]: e.target.value })} />
          : <Inp inputMode={t === 'num' ? 'decimal' : undefined} value={p[k]} onChange={(e) => setP({ ...p, [k]: e.target.value })} />}</Field>))}</div>
        : <div className="sm">Move {c.patient}’s claim on to the next stage?</div>}
    </Modal>
  );
}

// ------------------------------------------------------------------ upload
export function Upload({ c, onClose, done }: { c: any; onClose: () => void; done: () => void }) {
  const [files, setFiles] = useState<File[]>([]);
  const [type, setType] = useState('');
  const b = useBusy();
  const [n, setN] = useState(0);
  const go = () => b.run(async () => {
    for (const f of files) { const fd = new FormData(); fd.append('file', f); if (type) fd.append('doc_type', type); await post(`/cases/${c.id}/documents`, fd); setN((x) => x + 1); }
    onClose(); done();
  });
  return (
    <Modal title="Add documents" sub="PDF, PNG, JPEG or TIFF, up to 20 MB each. The Ingestion engine sorts the pages and reads them." onClose={onClose}
      foot={<><Err msg={b.err} /><span className="grow" />{b.busy && <span className="xs muted">{n} of {files.length} sent…</span>}<Btn onClick={onClose}>Cancel</Btn><Btn kind="pri" disabled={b.busy || !files.length} onClick={go}>Upload</Btn></>}>
      <div className="stack" style={{ gap: 10 }}>
        <Field l="Files"><input type="file" multiple accept=".pdf,.png,.jpg,.jpeg,.tif,.tiff" onChange={(e) => setFiles([...(e.target.files || [])])} /></Field>
        <Field l="What is it?" hint="Leave as ‘Let the engine sort it’ for a mixed packet"><select className="inp" value={type} onChange={(e) => setType(e.target.value)}>
          <option value="">Let the engine sort it</option>{Object.entries(c.doc_types || {}).map(([k, v]) => <option key={k} value={k}>{v as string}</option>)}</select></Field>
      </div>
    </Modal>
  );
}

// ------------------------------------------------------------------ check and sign off
export function SignOff({ c, onClose, done }: { c: any; onClose: () => void; done: () => void }) {
  const { data: r, err, reload } = useLoad<any>(() => call(`/cases/${c.id}/resolution`), [c.id], 0);
  const [flags, setFlags] = useState<any[]>([]);
  useEffect(() => { if (r) call(`/product/claims/${c.id}`).then((x) => setFlags(x.flags)).catch(() => {}); }, [r, c.id]);
  const flagOf = (x: any) => flags.find((g: any) => g.rule_id === x.rule_id && g.status === 'open');
  const accept = (x: any) => { const g = flagOf(x); const why = window.prompt(`Why file with this warning open?\n${x.title}`); if (g && why && why.trim().length >= 5) b.run(async () => { await post(`/flags/${g.id}/actions`, { action: 'accept_risk', reason: why.trim() }); reload(); done(); }); };
  const [pick, setPick] = useState<string[]>([]);
  const [risk, setRisk] = useState('');
  const b = useBusy();
  const s = r?.summary;
  const fix = () => b.run(async () => { await post(`/cases/${c.id}/resolve`, { stage: r.stage, apply: pick }); setPick([]); reload(); done(); });
  const sign = () => b.run(async () => { await post(`/cases/${c.id}/signoff`, { stage: r.stage, accept_risk: risk || null }); onClose(); done(); });
  const Item = ({ x, who, children }: { x: any; who: string; children?: ReactNode }) => (
    <div className="item"><Pill tone={x.level === 'red' ? 'bad' : 'warn'}>{x.level === 'red' ? 'Block' : 'Warn'}</Pill>
      <div className="grow"><div className="sm ink">{x.title}</div>{x.fix && <div className="xs muted">Fix: {x.fix}</div>}<div className="xs faint">{who}</div></div>
      {x.rupees_at_risk ? <span className="num sm">{rs(x.rupees_at_risk)}</span> : null}{children}
      {x.level !== 'red' && flagOf(x) && <Btn sm disabled={b.busy} onClick={() => accept(x)}>Accept risk</Btn>}</div>);
  return (
    <Modal wide title={`Check and sign off: ${({ preauth: "pre-auth", discharge: "final approval", claim: "claim file" } as any)[r?.stage] || ""}`} onClose={onClose}
      sub="The Scrubber checks this exact version. Safe fixes change no fact; everything else needs the person named. Sign-off is tied to this version: any change after it needs a new one."
      foot={<><Err msg={b.err || err} /><span className="grow" />
        {r?.plan.fixable.length > 0 && <Btn disabled={b.busy || !pick.length} onClick={fix}>Apply {pick.length || ''} fix{pick.length === 1 ? '' : 'es'}</Btn>}
        <Btn kind="pri" disabled={b.busy || !s || s.blocked || (!s.is_green && risk.trim().length < 10)} onClick={sign}>Sign off as {c.me_name}</Btn></>}>
      {!r ? <div className="muted sm">Running the checks…</div> : <div className="stack" style={{ gap: 12 }}>
        <div className="g4">
          <div className="stat"><div className="l">Result</div><div className="v" style={{ fontSize: 20 }}>{s.red ? 'Blocked' : s.blocked ? 'Warnings open' : s.is_green ? 'Clean' : 'Risky'}</div></div>
          <div className="stat"><div className="l">Red</div><div className="v num">{s.red}</div></div>
          <div className="stat"><div className="l">Query risk</div><div className="v num">{pct(s.query_risk)}</div><div className="s">Payer’s limit {pct(s.query_risk_threshold)}</div></div>
          <div className="stat"><div className="l">Signed off</div><div className="v" style={{ fontSize: 20 }}>{r.signoff_current ? 'This version' : r.signoff ? 'An older version' : 'Not yet'}</div></div>
        </div>
        {r.plan.fixable.length > 0 && <Card title="Safe fixes the engine can apply" flush><div className="list">{r.plan.fixable.map((x: any) => (
          <Item key={x.rule_id} x={x} who={x.fix_label}><input type="checkbox" checked={pick.includes(x.rule_id)} onChange={(e) => setPick(e.target.checked ? [...pick, x.rule_id] : pick.filter((p) => p !== x.rule_id))} /></Item>))}</div></Card>}
        {r.plan.desk.length > 0 && <Card title="For the desk" sub="Add the missing paper (Add documents) or correct the value, then check again. A warning can be accepted with a reason." flush><div className="list">{r.plan.desk.map((x: any) => <Item key={x.rule_id} x={x} who="Insurance desk" />)}</div></Card>}
        {r.plan.doctor.length > 0 && <Card title="For the doctor" flush><div className="list">{r.plan.doctor.map((x: any) => <Item key={x.rule_id} x={x} who="Treating doctor" />)}</div></Card>}
        {!r.plan.fixable.length && !r.plan.desk.length && !r.plan.doctor.length && <Empty t="Nothing open">The claim is clean on this version.</Empty>}
        {!s.blocked && !s.is_green && <Field l="Reason to file above the payer’s query-risk limit (kept with the sign-off)">
          <textarea className="inp" rows={2} value={risk} onChange={(e) => setRisk(e.target.value)} /></Field>}
      </div>}
    </Modal>
  );
}

// ------------------------------------------------------------------ the claim's action panel
export function ClaimActions({ c, reload }: { c: any; reload: () => void }) {
  const { me } = useApp();
  const [open, setOpen] = useState<string | null>(null);
  const prep = ['preauth', 'discharge', 'claim'].includes(c.stage) || ['preauth_query', 'discharge_query', 'claim_query'].includes(c.stage);
  const canSign = ['desk', 'admin', 'owner'].includes(me.role) && c.run_mode === 'assist';
  const canUpload = ['desk', 'doctor', 'accounts', 'admin'].includes(me.role);
  const ev = (c.allowed_events || []) as string[];
  const signed = !!c.signed_current || c.status === 'Ready';
  const mod = open === 'upload' ? <Upload c={c} onClose={() => setOpen(null)} done={reload} />
    : open === 'details' ? <EditDetails c={c} onClose={() => setOpen(null)} done={reload} />
    : open === 'sign' ? <SignOff c={{ ...c, me_name: me.name }} onClose={() => setOpen(null)} done={reload} />
      : open ? <Move c={c} ev={open} onClose={() => setOpen(null)} done={reload} /> : null;
  if (!ev.length && !canUpload && !canSign) return null;
  return (
    <Card title="Act on this claim" sub={c.run_mode !== 'assist' ? `This claim is in ${c.run_mode} mode: the engine checks and drafts, but nothing is signed off or filed from here.` : undefined}>
      <div className="stack" style={{ gap: 8 }}>
        {canSign && prep && <Btn kind={signed ? undefined : 'pri'} icon="check" onClick={() => setOpen('sign')}>{signed ? 'Signed off · check again' : 'Check and sign off'}</Btn>}
        {ev.map((e) => <Btn key={e} kind={MOVES[e]?.files && signed ? 'pri' : undefined} onClick={() => setOpen(e)}>{MOVES[e]?.l || e}</Btn>)}
        {canUpload && <Btn icon="upload" onClick={() => setOpen('upload')}>Add documents</Btn>}
        {canUpload && me.role !== 'doctor' && <Btn icon="pen" onClick={() => setOpen('details')}>Edit claim details</Btn>}
      </div>
      {mod}
    </Card>
  );
}

// ------------------------------------------------------------------ the bill
const CATS_FALLBACK = ['room', 'icu', 'nursing', 'doctor', 'ot', 'pharmacy', 'consumables', 'investigation', 'implant', 'nonpayable', 'other'];
export function BillTab({ c, reload }: { c: any; reload: () => void }) {
  const { data, err, reload: again } = useLoad<any>(() => call(`/cases/${c.id}/bill`), [c.id], 0);
  const [lines, setLines] = useState<any[] | null>(null);
  const b = useBusy();
  if (!data) return <Err msg={err} />;
  const L = lines ?? data.lines.map((l: any) => ({ category: l.category, description: l.description, qty: Number(l.qty), rate: Number(l.rate), mou_rate: l.mou_rate == null ? '' : Number(l.mou_rate), to_payer: l.to_payer }));
  const set = (i: number, k: string, v: any) => setLines(L.map((x: any, j: number) => (j === i ? { ...x, [k]: v } : x)));
  const cats: { id: string; label: string }[] = data.categories?.length ? data.categories : CATS_FALLBACK.map((id) => ({ id, label: id }));
  const save = () => b.run(async () => {
    await call(`/cases/${c.id}/bill`, { method: 'PUT', body: JSON.stringify({ lines: L.filter((l: any) => l.description).map((l: any) => ({ ...l, qty: Number(l.qty), rate: Number(l.rate), mou_rate: l.mou_rate === '' ? null : Number(l.mou_rate) })) }) });
    setLines(null); again(); reload();
  });
  const a = data.audit || {};
  const total = L.reduce((s: number, l: any) => s + Number(l.qty || 0) * Number(l.rate || 0), 0);
  const ed = data.editable;
  return (
    <div className="stack">
      <div className="g4">
        <div className="stat"><div className="l">Bill</div><div className="v num">{rs(total)}</div></div>
        <div className="stat"><div className="l">The payer should pay</div><div className="v num">{rs(a.expected_payable)}</div><div className="s">After the policy, the payer’s rules and the room rent</div></div>
        <div className="stat"><div className="l">Non-payable to payer</div><div className="v num" style={{ color: a.nonpayable_to_payer ? 'var(--warn)' : undefined }}>{rs(a.nonpayable_to_payer)}</div><div className="s">Collect from the family, or it will be cut</div></div>
        <div className="stat"><div className="l">Proportionate cut</div><div className="v num">{rs(a.pd)}</div><div className="s">{a.room_rule_label}</div></div>
      </div>
      {a.room_advice?.advice && <div className="note">{a.room_advice.advice}</div>}
      <Card title="Bill lines" sub={data.locked ? 'The bill is locked at this stage.' : !ed ? 'Only the desk or accounts edits the bill.' : 'Changes make a new version of the claim.'}
        right={ed && <div className="row gap8"><Btn sm onClick={() => setLines([...L, { category: 'other', description: '', qty: 1, rate: 0, mou_rate: '', to_payer: true }])}>Add line</Btn>
          {lines && <Btn sm kind="pri" disabled={b.busy} onClick={save}>Save bill</Btn>}</div>} flush>
        <Err msg={b.err} />
        {L.length ? <div className="tblw"><table className="tbl"><thead><tr><th>Category</th><th>Description</th><th className="r">Qty</th><th className="r">Rate</th><th className="r hide-sm">MoU rate</th><th>To payer</th><th className="r">Amount</th>{ed && <th />}</tr></thead>
          <tbody>{L.map((l: any, i: number) => <tr key={i}>
            <td>{ed ? <select className="inp" value={l.category} onChange={(e) => set(i, 'category', e.target.value)}>{cats.map((x) => <option key={x.id} value={x.id}>{x.label}</option>)}</select> : l.category}</td>
            <td>{ed ? <input className="inp" style={{ width: '100%' }} value={l.description} onChange={(e) => set(i, 'description', e.target.value)} /> : l.description}</td>
            <td className="r">{ed ? <input className="inp num" style={{ width: 60 }} value={l.qty} onChange={(e) => set(i, 'qty', e.target.value)} /> : l.qty}</td>
            <td className="r">{ed ? <input className="inp num" style={{ width: 90 }} value={l.rate} onChange={(e) => set(i, 'rate', e.target.value)} /> : rs(l.rate)}</td>
            <td className="r hide-sm">{ed ? <input className="inp num" style={{ width: 90 }} value={l.mou_rate} onChange={(e) => set(i, 'mou_rate', e.target.value)} /> : (l.mou_rate === '' ? '—' : rs(l.mou_rate))}</td>
            <td><input type="checkbox" disabled={!ed} checked={l.to_payer} onChange={(e) => set(i, 'to_payer', e.target.checked)} /></td>
            <td className="r num">{rs(Number(l.qty || 0) * Number(l.rate || 0))}</td>
            {ed && <td><button className="lnk xs" onClick={() => setLines(L.filter((_: any, j: number) => j !== i))}>Remove</button></td>}</tr>)}</tbody></table></div>
          : <Empty t="No bill lines yet">{ed ? 'Add the lines from the hospital bill.' : ''}</Empty>}
      </Card>
    </div>
  );
}

// ------------------------------------------------------------------ replies drafted by the Query engine
export function Replies({ c, reload }: { c: any; reload: () => void }) {
  const { me } = useApp();
  const b = useBusy();
  const [read, setRead] = useState<string | null>(null);
  if (!c.replies.length) return null;
  const canSign = (r: any) => (r.signoff_role === 'doctor' ? ['doctor', 'admin'] : ['desk', 'doctor', 'admin', 'owner']).includes(me.role);
  return (
    <Card title="Replies drafted by the engine" sub="Every sentence cites the page it came from. A person reads it, signs it, and records that it went." flush>
      <Err msg={b.err} />
      <div className="list">{c.replies.map((r: any) => (
        <div key={r.id} className="item" style={{ alignItems: 'flex-start' }}>
          <Who a={r.signoff_role === 'doctor' ? 'doctor' : 'desk'} />
          <div className="grow"><div className="sm ink" style={{ fontWeight: 500 }}>{r.subject || 'Reply'} <span className="xs faint">round {r.round_no}, draft {r.draft_version}</span></div>
            <div className="xs muted">{r.sent_at ? `Sent ${when(r.sent_at)} ago` : r.signed_at ? `Signed by ${r.signed_name}` : `Waiting for ${WHO[r.signoff_role] || 'the desk'}`}{r.outcome ? ` · ${r.outcome}` : ''}</div>
            {read === r.id && <pre className="xs" style={{ whiteSpace: 'pre-wrap', background: 'var(--bg2, #f6f6f4)', padding: 10, borderRadius: 8, marginTop: 8 }}>{r.body}</pre>}
            <button className="lnk xs" onClick={() => setRead(read === r.id ? null : r.id)}>{read === r.id ? 'Hide' : 'Read the reply'}</button></div>
          <div className="row gap8">
            {!r.signed_at && !r.sent_at && <Btn sm kind="pri" disabled={b.busy || !canSign(r)} title={canSign(r) ? '' : 'A doctor signs this reply'}
              onClick={() => b.run(async () => { await post(`/query-replies/${r.id}/signoff`); reload(); })}>Sign</Btn>}
            {r.signed_at && !r.sent_at && <Btn sm kind="pri" disabled={b.busy} onClick={() => b.run(async () => { await post(`/query-replies/${r.id}/sent`, {}); reload(); })}>Mark as sent</Btn>}
          </div>
        </div>))}</div>
    </Card>
  );
}

// ------------------------------------------------------------------ people
export function People({ people, reload }: { people: any[]; reload: () => void }) {
  const { me } = useApp();
  const [adding, setAdding] = useState(false);
  const [f, setF] = useState({ email: '', full_name: '', role: 'desk' });
  const [made, setMade] = useState<any>(null);
  const b = useBusy();
  const owner = ['owner', 'admin'].includes(me.role);
  const roles = ['desk', 'doctor', 'accounts', 'owner', ...(me.role === 'admin' ? ['admin'] : [])];
  const add = () => b.run(async () => { const r = await post('/people', f); setMade(r); setF({ email: '', full_name: '', role: 'desk' }); reload(); if (!r.temporary_password) setAdding(false); });
  const cols: Col<any>[] = [
    { k: 'full_name', l: 'Name', r: (p) => <div className="sm ink">{p.full_name}<div className="xs faint">{p.email}</div></div> },
    { k: 'role', l: 'Role', r: (p) => (owner && p.user_id !== me.id ? <select className="inp" value={p.role} disabled={b.busy}
      onChange={(e) => b.run(async () => { await post(`/people/${p.user_id}`, { role: e.target.value }, 'PATCH'); reload(); })}>
      {[...new Set([...roles, p.role])].map((r) => <option key={r} value={r}>{WHO[r] || r}</option>)}</select> : WHO[p.role] || p.role) },
    { k: 'last_seen', l: 'Last active', r: (p) => (p.last_seen ? when(p.last_seen) + ' ago' : 'never'), sort: (p) => p.last_seen },
    { k: 'calls_7d', l: 'Requests, 7 days', num: true },
    { k: 'x', l: '', r: (p) => (owner && p.user_id !== me.id ? <button className="lnk xs" disabled={b.busy}
      onClick={() => window.confirm(`Remove ${p.full_name}'s access to this hospital? Their past work stays on record.`) && b.run(async () => { await call(`/people/${p.user_id}`, { method: 'DELETE' }); reload(); })}>Remove</button> : null) },
  ];
  return (
    <Card title="People" right={owner && <Btn sm kind="pri" icon="plus" onClick={() => { setAdding(true); setMade(null); }}>Add a person</Btn>} flush>
      <Err msg={b.err} />
      <Table rows={people} cols={cols} rowKey={(p: any) => p.user_id} />
      {adding && <Modal title="Add a person" sub="If they already have an Aeternix login they are added straight away. If not, a login is made with a one-time password for you to pass on." onClose={() => setAdding(false)}
        foot={<><Err msg={b.err} /><span className="grow" /><Btn onClick={() => setAdding(false)}>{made ? 'Done' : 'Cancel'}</Btn>
          {!made && <Btn kind="pri" disabled={b.busy || !f.email || f.full_name.length < 2} onClick={add}>Add</Btn>}</>}>
        {made ? <div className="stack" style={{ gap: 8 }}><div className="sm">{made.email} can now sign in as {WHO[made.role] || made.role}.</div>
          {made.temporary_password && <div className="note">One-time password: <b className="mono">{made.temporary_password}</b><br /><span className="xs">It is shown only now. Send it to them privately; they should change it after signing in.</span></div>}</div>
          : <div className="stack" style={{ gap: 10 }}>
            <Field l="Email"><Inp type="email" value={f.email} onChange={(e) => setF({ ...f, email: e.target.value })} autoFocus /></Field>
            <Field l="Name"><Inp value={f.full_name} onChange={(e) => setF({ ...f, full_name: e.target.value })} /></Field>
            <Field l="Role"><select className="inp" value={f.role} onChange={(e) => setF({ ...f, role: e.target.value })}>{roles.map((r) => <option key={r} value={r}>{WHO[r] || r}</option>)}</select></Field>
          </div>}
      </Modal>}
    </Card>
  );
}

// ------------------------------------------------------------------ the Aeternix team's console screens, inside the product
const TEAM: Record<string, [string, string, string]> = {
  replay: ['Imports and Replay', 'Past-claims imports, the review queue, labelling, and Replay runs with their scores.', 'claims'],
  payeradmin: ['Payer clocks and tariffs', 'Each payer’s turnaround clocks (from its MoU), its own rules and its tariff file.', 'payers'],
  models: ['Model bake-off', 'Try candidate models on the same packets before switching a job to one.', 'models'],
  cost: ['Model cost', 'Every model call, by job and by day, with its cost.', 'cost'],
};
export const TEAM_NAV: [string, string, string][] = [['replay', 'Imports and Replay', 'upload'], ['payeradmin', 'Payer clocks and tariffs', 'payer'], ['models', 'Model bake-off', 'spark'], ['cost', 'Model cost', 'cash']];
export function Team({ route }: { route: string }) {
  const [t, sub, page] = TEAM[route];
  return (
    <div className="stack">
      <div className="ph"><div><div className="xs muted" style={{ letterSpacing: '.08em', textTransform: 'uppercase' }}>Aeternix team</div><h1>{t}</h1><p>{sub}</p></div>
        <div className="act"><a className="lnk sm" href={`/console/#${page === 'claims' ? '' : page}`} target="_blank" rel="noreferrer">Open full screen</a></div></div>
      <iframe title={t} src={`/console/?embed=1#${page === 'claims' ? '' : page}`} className="teamframe" />
    </div>
  );
}
export const isTeamRoute = (r: string) => r in TEAM;

// ------------------------------------------------------------------ claim details
const DETAILS: [string, string, string?][] = [['treating_doctor', 'Treating doctor'], ['doctor_hpr_id', 'Doctor’s HPR id'], ['provisional_dx', 'Provisional diagnosis'],
  ['icd10', 'ICD-10'], ['patient_dob', 'Date of birth', 'date'], ['patient_sex', 'Sex'], ['patient_abha', 'ABHA id'], ['product_code', 'Policy product code'],
  ['member_id', 'Member id'], ['relationship', 'Relationship to the policyholder'], ['policy_valid_to', 'Policy valid to', 'date']];
export function EditDetails({ c, onClose, done }: { c: any; onClose: () => void; done: () => void }) {
  const { data } = useLoad<any>(() => call(`/cases/${c.id}/details`), [c.id], 0);
  const [f, setF] = useState<any>(null);
  const b = useBusy();
  const v = f || data || {};
  const save = () => b.run(async () => {
    const changed = Object.fromEntries(Object.entries(f || {}).filter(([k, x]) => x !== (data || {})[k]).map(([k, x]) => [k, x === '' ? null : x]));
    await call(`/cases/${c.id}/details`, { method: 'PATCH', body: JSON.stringify(changed) }); onClose(); done();
  });
  return (
    <Modal title="Claim details" sub="Each change makes a new version of the claim; a sign-off made before it no longer counts." onClose={onClose}
      foot={<><Err msg={b.err} /><span className="grow" /><Btn onClick={onClose}>Cancel</Btn><Btn kind="pri" disabled={b.busy || !f} onClick={save}>Save</Btn></>}>
      {!data ? <div className="muted sm">Loading…</div> : <div className="fgrid">{DETAILS.map(([k, l, t]) => (
        <Field key={k} l={l}>{k === 'relationship' ? <select className="inp" value={v[k] || ''} onChange={(e) => setF({ ...v, [k]: e.target.value })}>
          <option value="">—</option>{['self', 'spouse', 'child', 'parent', 'other'].map((r) => <option key={r}>{r}</option>)}</select>
          : k === 'patient_sex' ? <select className="inp" value={v[k] || ''} onChange={(e) => setF({ ...v, [k]: e.target.value })}><option value="">—</option><option value="F">Female</option><option value="M">Male</option><option value="O">Other</option></select>
            : <Inp type={t || 'text'} value={v[k] ? String(v[k]).slice(0, t === 'date' ? 10 : undefined) : ''} onChange={(e) => setF({ ...v, [k]: e.target.value })} />}</Field>))}</div>}
    </Modal>
  );
}

/** Confirm a value as read, or correct it (the claim's Ingestion tab). */
export function FieldActions({ f, done }: { f: any; done: () => void }) {
  const b = useBusy();
  if (f.confirmed) return <Pill tone="ok">Confirmed</Pill>;
  return <div className="row gap8">{f.needs_review && <Pill tone="warn">To verify</Pill>}
    <Btn sm disabled={b.busy} title={b.err} onClick={() => b.run(async () => { await post(`/fields/${f.id}/confirm`, {}); done(); })}>Confirm</Btn>
    <Btn sm disabled={b.busy} title={b.err} onClick={() => { const x = window.prompt(`Correct value for ${f.name.replace(/_/g, ' ')}`, f.value); if (x != null) b.run(async () => { await post(`/fields/${f.id}/confirm`, { value: x }); done(); }); }}>Change</Btn>
    {b.err && <span className="xs bad">{b.err}</span>}</div>;
}

// ------------------------------------------------------------------ registered senders (mail and WhatsApp)
export function Senders({ senders, reload }: { senders: any[]; reload: () => void }) {
  const { me } = useApp();
  const owner = ['owner', 'admin'].includes(me.role);
  const ch = useLoad<any>(() => call('/channels'), [], 0);
  const [adding, setAdding] = useState(false);
  const [f, setF] = useState<any>({ channel: 'email', address: '', kind: 'staff', name: '', user_email: '', require_dkim: true, receives_digest: false });
  const b = useBusy();
  const add = () => b.run(async () => { await post('/senders', { ...f, name: f.name || null, user_email: f.user_email || null }); setAdding(false); reload(); });
  return (
    <Card title="Senders the engine accepts" sub={ch.data?.email ? <>The claims inbox is <b className="mono">{ch.data.email}</b>. Mail or WhatsApp from anyone not listed here is held, not read.</> : undefined}
      right={owner && <Btn sm kind="pri" icon="plus" onClick={() => setAdding(true)}>Add a sender</Btn>} flush>
      <Err msg={b.err} />
      <Table rows={senders} rowKey={(s: any) => s.id} cols={[{ k: 'channel', l: 'Channel' }, { k: 'address', l: 'Address', r: (s: any) => <span className="mono xs">{s.address}</span> },
        { k: 'kind', l: 'Kind' }, { k: 'name', l: 'Name', r: (s: any) => s.name || '—' }, { k: 'active', l: '', r: (s: any) => <Pill tone={s.active ? 'ok' : 'mute'}>{s.active ? 'active' : 'off'}</Pill> },
        { k: 'x', l: '', r: (s: any) => (owner && s.active ? <button className="lnk xs" onClick={() => window.confirm(`Stop accepting ${s.address}?`) && b.run(async () => { await call(`/senders/${s.id}`, { method: 'DELETE' }); reload(); })}>Remove</button> : null) }] as Col<any>[]}
        empty={<Empty t="No senders registered">Add the desk’s mail address, the scanner, payers’ domains and staff WhatsApp numbers.</Empty>} />
      {adding && <Modal title="Add a sender" onClose={() => setAdding(false)}
        foot={<><Err msg={b.err} /><span className="grow" /><Btn onClick={() => setAdding(false)}>Cancel</Btn><Btn kind="pri" disabled={b.busy || !f.address} onClick={add}>Add</Btn></>}>
        <div className="fgrid">
          <Field l="Channel"><select className="inp" value={f.channel} onChange={(e) => setF({ ...f, channel: e.target.value })}><option value="email">Email</option><option value="whatsapp">WhatsApp</option></select></Field>
          <Field l="Kind"><select className="inp" value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value })}><option value="staff">Hospital staff</option><option value="scanner">Scanner</option><option value="payer">Payer or TPA</option></select></Field>
          <Field l={f.channel === 'email' ? 'Address (or @domain.in for a whole domain)' : 'Phone with country code'}><Inp value={f.address} placeholder={f.channel === 'email' ? 'desk@hospital.in' : '+919812345678'} onChange={(e) => setF({ ...f, address: e.target.value })} /></Field>
          <Field l="Name"><Inp value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} /></Field>
          {f.kind === 'staff' && <Field l="Their Aeternix login (optional)" hint="So WhatsApp card actions are done in their name"><Inp value={f.user_email} onChange={(e) => setF({ ...f, user_email: e.target.value })} /></Field>}
          {f.channel === 'email' && <label className="row gap8 sm"><input type="checkbox" checked={f.require_dkim} onChange={(e) => setF({ ...f, require_dkim: e.target.checked })} />Require a DKIM signature</label>}
          {f.kind === 'staff' && <label className="row gap8 sm"><input type="checkbox" checked={f.receives_digest} onChange={(e) => setF({ ...f, receives_digest: e.target.checked })} />Gets the 7 pm digest</label>}
        </div>
      </Modal>}
    </Card>
  );
}

// ------------------------------------------------------------------ drop a claim: the papers fill the claim
const DROP_FIELDS: [string, string, string?][] = [['patient_name', 'Patient name'], ['policy_number', 'Policy number'], ['member_id', 'Member id'],
  ['sum_insured', 'Sum insured (₹)', 'num'], ['provisional_dx', 'Diagnosis'], ['icd10', 'ICD-10'], ['treating_doctor', 'Treating doctor'],
  ['room_category', 'Room'], ['dob', 'Date of birth', 'date'], ['bill_total', 'Bill total (₹)', 'num']];
export function DropClaim({ initial, onClose }: { initial: File[]; onClose: () => void }) {
  const { openClaim } = useApp();
  const payers = useLoad<any[]>(() => call('/payers'), [], 0);
  const [files, setFiles] = useState<File[]>(initial);
  const [r, setR] = useState<any>(null);
  const [f, setF] = useState<any>({});
  const [stage, setStage] = useState('preauth');
  const [step, setStep] = useState('');
  const [over, setOver] = useState(false);
  const b = useBusy();
  const read = (fs: File[]) => b.run(async () => {
    const pdfs = fs.filter((x) => /\.(pdf|png|jpe?g|tiff?)$/i.test(x.name));
    if (!pdfs.length) throw new Error('Drop the papers as PDFs or photos (JPEG, PNG): the discharge summary, the itemised bill and the policy.');
    setFiles(pdfs); setStep('Reading the papers…');
    const fd = new FormData(); pdfs.forEach((x) => fd.append('files', x));
    const out = await post('/product/drop/read', fd);
    setR(out); setF({ ...out.prefill }); setStage(out.suggested_stage === 'discharge' && out.demo ? 'discharge' : 'preauth'); setStep('');
  });
  useEffect(() => { if (initial.length) read(initial); }, []); // eslint-disable-line
  const start = () => b.run(async () => {
    setStep('Making the claim…');
    const body: any = { ...f, stage, conflicts_seen: (r.conflicts || []).filter((x: any) => x.severity === 'red').map((x: any) => x.label) };
    ['dob_from_age', 'uhid'].forEach((k) => delete body[k]);
    Object.keys(body).forEach((k) => (body[k] === '' || body[k] == null) && delete body[k]);
    ['sum_insured', 'bill_total', 'approved_preauth'].forEach((k) => body[k] != null && (body[k] = Number(body[k])));
    const c = await post('/product/drop/start', body);
    for (let i = 0; i < files.length; i++) {
      setStep(`Adding paper ${i + 1} of ${files.length}…`);
      const fd = new FormData(); fd.append('file', files[i]); await post(`/cases/${c.id}/documents`, fd);
    }
    setStep('Confirming what the papers agree on…');
    await post(`/product/drop/${c.id}/confirm-agreed`);
    onClose(); openClaim(c.id + '~check');
  });
  const reds = (r?.conflicts || []).filter((x: any) => x.severity === 'red');
  const dups = r?.duplicates || [];
  const ready = r && f.patient_name && f.payer_id && f.policy_number && !dups.length;
  const drop = (e: React.DragEvent) => { e.preventDefault(); setOver(false); read([...e.dataTransfer.files]); };
  return (
    <Modal wide title="Drop a claim" sub="Drop the discharge summary, the itemised bill and the policy, as PDFs, scans or phone photos. The engine fills in the claim from what they say; check it, then start."
      onClose={onClose}
      foot={<><Err msg={b.err} /><span className="grow" />{step && <span className="xs muted">{step}</span>}<Btn onClick={onClose}>Cancel</Btn>
        {r && <Btn kind="pri" disabled={b.busy || !ready} onClick={start}>{reds.length ? 'Start anyway, with the conflicts flagged' : 'Start the claim'}</Btn>}</>}>
      <div className="stack" style={{ gap: 14 }}>
        <label className={cls('dropzone', over && 'over')} onDragOver={(e) => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)} onDrop={drop}>
          <input type="file" multiple accept=".pdf,.png,.jpg,.jpeg,.tif,.tiff,image/*" hidden onChange={(e) => read([...(e.target.files || [])])} />
          <b>{files.length ? `${files.length} paper${files.length > 1 ? 's' : ''}: ${files.map((x) => x.name).join(', ')}` : 'Drop the PDFs or photos here'}</b>
          <span className="xs muted">{files.length ? 'Drop again to replace them' : 'or click to choose'}</span>
        </label>
        {r && <>
          <div className="row wrap gap8">{r.papers.map((p: any) => <Pill key={p.filename} tone={p.fields ? 'ok' : 'warn'} title={`${p.filename}${p.ai_status ? ' · AI: ' + p.ai_status : ''}`}>{p.doc_label} · {p.fields} values · read by {p.read_by}</Pill>)}</div>
          {dups.length > 0 && <div className="note bad"><b>Already on another claim.</b> The same paper can't start a second claim.
            {dups.map((x: any) => <div key={x.file} className="xs mt12">{x.file} is on {x.patient}’s claim {x.case_number}. <button className="lnk xs" onClick={() => { onClose(); openClaim(x.case_id); }}>Open that claim</button></div>)}
            <div className="xs mt12">Remove that paper, or open the existing claim instead.</div></div>}
          {reds.length > 0 && <div className="note bad"><b>The papers disagree.</b> Check before starting: this usually means a paper of another patient or a wrong policy.
            {reds.map((x: any) => <div key={x.field} className="mt12"><b>{x.label}</b>{x.readings.map((g: any, i: number) => <div key={i} className="xs">“{g.value}” on the {g.doc.toLowerCase()} ({g.file}, page {g.page})</div>)}</div>)}</div>}
          {(r.conflicts || []).filter((x: any) => x.severity !== 'red').map((x: any) => <div key={x.field + x.label} className="note"><b>{x.label}:</b> {x.readings.map((g: any) => `“${g.value}” (${g.doc})`).join(' vs ')}</div>)}
          {f.bill_lines?.length > 0 && <div className="xs muted">{f.bill_lines.length} bill lines read from the itemised bill ({rs(f.bill_lines.reduce((a: number, l: any) => a + l.qty * l.rate, 0))}); they go into the claim’s Bill tab.</div>}
          {f.room_rule && <div className="xs muted">Room rent limit read from the policy: {f.room_rule.roomPct}% of the sum insured per day.</div>}
          <div className="fgrid">
            <Field l="Payer" hint={r.payer ? `Matched from the papers: ${r.payer.name}${r.payer.via_tpa ? ` via ${r.payer.via_tpa}` : ''}` : 'Not found in the papers: choose'}>
              <select className={cls('inp', !f.payer_id && 'need')} value={f.payer_id || ''} onChange={(e) => setF({ ...f, payer_id: e.target.value })}>
                <option value="">Choose…</option>{(payers.data || []).map((p) => <option key={p.id} value={p.id}>{p.name}{p.via_tpa ? ` (via ${p.via_tpa})` : ''}</option>)}</select></Field>
            <Field l="Sex"><select className="inp" value={f.sex || ''} onChange={(e) => setF({ ...f, sex: e.target.value })}><option value="">—</option><option value="F">Female</option><option value="M">Male</option><option value="O">Other</option></select></Field>
            {DROP_FIELDS.map(([k, l, t]) => {
              const src = r.fields[k === 'provisional_dx' ? 'diagnosis' : k === 'bill_total' ? 'total_amount' : k];
              const bad = reds.some((x: any) => x.field === k);
              return <Field key={k} l={l} hint={src ? `From the ${src.doc.toLowerCase()}, page ${src.page}` : k === 'dob' && f.dob_from_age ? 'Worked out from the age' : 'Not in the papers'}>
                <Inp type={t === 'date' ? 'date' : 'text'} className={cls('inp', bad && 'bad-inp', !f[k] && ['patient_name', 'policy_number'].includes(k) && 'need')} value={f[k] ?? ''} onChange={(e) => setF({ ...f, [k]: e.target.value })} /></Field>;
            })}
          </div>
          <Field l="Where is the patient?">
            <div className="seg">{[['preauth', 'Being admitted: start at pre-auth'], ...(r.demo ? [['discharge', 'Going home: start at final approval (demo)']] : [])].map(([k, l]) => (
              <button key={k} className={cls(stage === k && 'on')} onClick={() => setStage(k)}>{l}</button>))}</div></Field>
          {stage === 'discharge' && <Field l="Pre-auth amount already approved (₹, optional)"><Inp inputMode="numeric" value={f.approved_preauth ?? ''} onChange={(e) => setF({ ...f, approved_preauth: e.target.value })} /></Field>}
        </>}
      </div>
    </Modal>
  );
}
