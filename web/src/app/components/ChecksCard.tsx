import { useEffect, useState } from 'react';
import { engine, openDocument } from '../lib/api';
import { useSession } from '../lib/session';

export interface CheckResult {
  rule_id: string; level: 'red' | 'amber' | 'green'; title: string; detail: string; source: string; fix: string;
  clinical: boolean; cleared: boolean; clearance: { note: string; cleared_name: string; cleared_role: string } | null;
  family?: string; query_likelihood?: number; effect?: 'query' | 'cut' | 'denial'; route?: 'desk' | 'doctor'; rupees_at_risk?: number | null;
  evidence?: { document_id?: string; quote?: string }[];
}
export interface Summary {
  stage: string; status: 'red' | 'amber' | 'green'; red: number; amber_open: number; amber_cleared: number; green: number; blocked: boolean;
  results: CheckResult[]; query_risk?: number; query_risk_threshold?: number; rupees_at_risk?: number; expected_payable?: number | null;
  is_green?: boolean; rulebook?: string; priors?: string;
}
interface Signoff { version: number; signed_name: string; signed_role: string; created_at: string; query_risk: number; accepted_risk: string | null }
interface Plan {
  stage: string; summary: Summary; catalogue: Record<string, string>; signoff: Signoff | null; signoff_current: boolean;
  current_version: number | null; signoff_required: boolean;
}
interface Defence {
  run: { status: string; model: string; version: number | null; created_at: string; error: string | null;
    answers: { id: string; question: string; verdict: string; gap: string; dropped_quotes: number; evidence: { quote: string; document_id: string }[] }[] } | null;
  questions_version: string;
}

const STAGE: Record<string, string> = { preauth: 'pre-auth', discharge: 'final approval', claim: 'claim file' };
const DOT = { red: 'bg-crit', amber: 'bg-[var(--ring-warn)]', green: 'bg-good' };
const VERDICT: Record<string, string> = { supported: 'Supported', weak: 'Weak', not_supported: 'Not supported', not_applicable: 'Not applicable' };
const inr = (n: number) => '₹' + Math.round(n).toLocaleString('en-IN');
const pct = (n?: number) => (n == null ? '' : `${Math.round(n * 100)}%`);

function Item({ r, stage, caseId, fixLabel, onDone }: { r: CheckResult; stage: string; caseId: string; fixLabel?: string; onDone: () => void }) {
  const { profile } = useSession();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const canClear = r.level === 'amber' && !r.cleared && (!r.clinical || profile?.role === 'doctor' || profile?.role === 'admin');
  const canFix = !!fixLabel && !r.cleared && ['desk', 'admin', 'owner'].includes(profile?.role ?? '');
  async function act(fn: () => Promise<unknown>) {
    setBusy(true); setErr('');
    try { await fn(); setOpen(false); onDone(); } catch (e) { setErr((e as Error).message); }
    setBusy(false);
  }
  const clear = () => act(() => engine(`/cases/${caseId}/checks/${encodeURIComponent(r.rule_id)}/clear`, { method: 'POST', body: JSON.stringify({ stage, note }) }));
  const fix = () => act(() => engine(`/cases/${caseId}/resolve`, { method: 'POST', body: JSON.stringify({ stage, apply: [r.rule_id] }) }));
  return (
    <li className="py-2">
      <div className="flex gap-2">
        <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${r.cleared ? 'bg-line-strong' : DOT[r.level]}`} />
        <div className="min-w-0 flex-1">
          <div className={r.cleared ? 'text-ink-3 line-through' : ''}>{r.title}</div>
          {r.level !== 'green' && !r.cleared && (
            <div className="mt-0.5 flex flex-wrap gap-x-3 text-[11px] text-ink-3">
              {r.family && <span>{r.family}</span>}
              {r.rupees_at_risk ? <span className="text-crit">{inr(r.rupees_at_risk)} at stake</span> : null}
              {r.query_likelihood != null && <span title="Draft estimate until this payer's own outcomes replace it">{pct(r.query_likelihood)} chance of a {r.effect}</span>}
              {r.route && <span>{r.route === 'doctor' ? 'Treating doctor acts' : 'Desk acts'}</span>}
            </div>
          )}
          {r.detail && <div className="text-[12px] text-ink-3">{r.detail}</div>}
          {r.evidence?.filter((e) => e.document_id).slice(0, 2).map((e, i) => (
            <button key={i} className="block text-left text-[12px] text-accent hover:underline" onClick={() => openDocument(e.document_id!)}>
              {e.quote ? `“${e.quote.slice(0, 90)}”` : 'Open the document'}</button>
          ))}
          {r.cleared && r.clearance && <div className="text-[12px] text-ink-3">Cleared by {r.clearance.cleared_name} ({r.clearance.cleared_role}): {r.clearance.note}</div>}
          {!r.cleared && r.fix && <div className="text-[12px] text-ink-2">Fix: {r.fix}</div>}
          <div className="text-[11px] text-ink-3" title={r.source}>Source: {r.source.length > 70 ? r.source.slice(0, 70) + '…' : r.source}</div>
          <div className="mt-1 flex gap-3">
            {canFix && <button className="text-[12px] font-medium text-accent hover:underline" disabled={busy} onClick={fix}>{busy ? 'Fixing…' : fixLabel}</button>}
            {canClear && !open && <button className="text-[12px] text-accent hover:underline" onClick={() => setOpen(true)}>Clear with a note</button>}
          </div>
          {open && (
            <div className="mt-2 space-y-2">
              <textarea className="input h-16 text-[13px]" placeholder="Why this is acceptable (named, kept on record)" value={note} onChange={(e) => setNote(e.target.value)} />
              <div className="flex gap-2"><button className="btn-primary py-1" disabled={note.trim().length < 5 || busy} onClick={clear}>Clear</button>
                <button className="btn-ghost py-1" onClick={() => setOpen(false)}>Cancel</button></div>
            </div>
          )}
          {err && <div className="text-[12px] text-crit">{err}</div>}
        </div>
      </div>
    </li>
  );
}

function DefencePanel({ caseId, onDone }: { caseId: string; onDone: () => void }) {
  const [d, setD] = useState<Defence | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const load = () => engine<Defence>(`/cases/${caseId}/clinical-defence`).then(setD).catch(() => {});
  useEffect(() => { load(); }, [caseId]);
  async function run() {
    setBusy(true); setErr('');
    try { await engine(`/cases/${caseId}/clinical-defence`, { method: 'POST' }); await load(); onDone(); } catch (e) { setErr((e as Error).message); }
    setBusy(false);
  }
  const r = d?.run;
  return (
    <div className="mt-3 rounded-md border border-line p-3">
      <div className="flex items-center justify-between">
        <div className="text-[13px] font-medium">Clinical defence</div>
        <button className="text-[12px] text-accent hover:underline" disabled={busy} onClick={run}>{busy ? 'Reading the record…' : r ? 'Run again' : 'Run'}</button>
      </div>
      <div className="text-[11px] text-ink-3">Four questions a payer's medical officer asks, answered from the record with quotes. Quotes not found in the record are dropped.</div>
      {err && <div className="text-[12px] text-crit">{err}</div>}
      {r && r.answers.length > 0 && (
        <ul className="mt-2 space-y-1.5">
          {r.answers.map((a) => (
            <li key={a.id} className="text-[12px]">
              <span className={a.verdict === 'supported' ? 'text-good' : a.verdict === 'not_applicable' ? 'text-ink-3' : 'text-warn'}>{VERDICT[a.verdict] ?? a.verdict}</span>
              <span className="text-ink-2">: {a.question}</span>
              {a.gap && a.verdict !== 'supported' && <div className="text-ink-3">{a.gap}</div>}
              {a.dropped_quotes > 0 && <div className="text-ink-3">{a.dropped_quotes} quote(s) not in the record were dropped</div>}
            </li>
          ))}
        </ul>
      )}
      {r && <div className="mt-1 text-[11px] text-ink-3">{r.model}, on claim version {r.version ?? '?'} · {d?.questions_version}</div>}
    </div>
  );
}

function SignoffPanel({ p, caseId, onDone }: { p: Plan; caseId: string; onDone: () => void }) {
  const { profile } = useSession();
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const s = p.summary;
  const canSign = ['desk', 'admin', 'owner'].includes(profile?.role ?? '');
  const needsReason = !s.blocked && !s.is_green;
  async function sign() {
    setBusy(true); setErr('');
    try { await engine(`/cases/${caseId}/signoff`, { method: 'POST', body: JSON.stringify({ stage: p.stage, accept_risk: reason || null }) }); setReason(''); onDone(); }
    catch (e) { setErr((e as Error).message); }
    setBusy(false);
  }
  return (
    <div className="mt-3 rounded-md border border-line p-3">
      <div className="text-[13px] font-medium">Sign-off</div>
      {p.signoff && (
        <div className={`text-[12px] ${p.signoff_current ? 'text-good' : 'text-warn'}`}>
          {p.signoff.signed_name} signed off version {p.signoff.version}
          {p.signoff_current ? '. Nothing has changed since; ready to file.' : `. The claim has changed since (now version ${p.current_version}); sign off again.`}
          {p.signoff.accepted_risk && <div className="text-ink-3">Accepted risk: {p.signoff.accepted_risk}</div>}
        </div>
      )}
      {!p.signoff && <div className="text-[12px] text-ink-3">{p.signoff_required ? 'Filing needs a named sign-off on this exact version.' : 'Sign-off is optional on this setup.'}</div>}
      {canSign && !(p.signoff && p.signoff_current) && (
        <div className="mt-2 space-y-2">
          {needsReason && <textarea className="input h-14 text-[13px]" value={reason} onChange={(e) => setReason(e.target.value)}
            placeholder={`Query risk ${pct(s.query_risk)} is above this payer's ${pct(s.query_risk_threshold)}. Why file anyway?`} />}
          <button className="btn-primary py-1" disabled={busy || s.blocked || (needsReason && reason.trim().length < 10)} onClick={sign}>
            {s.blocked ? 'Clear the flags to sign off' : `Sign off version ${p.current_version ?? ''}`}</button>
        </div>
      )}
      {err && <div className="text-[12px] text-crit">{err}</div>}
    </div>
  );
}

/** Pre-flight for the next filing: red and green flags, safe fixes, clinical defence, and the named sign-off. */
export default function ChecksCard({ caseId, refreshKey }: { caseId: string; refreshKey: number; initial?: Summary | null }) {
  const [p, setP] = useState<Plan | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [showGreen, setShowGreen] = useState(false);

  async function load() {
    setBusy(true); setErr('');
    try { setP(await engine<Plan>(`/cases/${caseId}/resolution`)); } catch (e) { setErr((e as Error).message); }
    setBusy(false);
  }
  useEffect(() => { load(); }, [caseId, refreshKey]);

  const s = p?.summary;
  const tone = !s ? '' : s.status === 'red' ? 'bg-crit-soft text-crit' : s.is_green ? 'bg-good-soft text-good' : 'bg-warn-soft text-warn';
  const items = s?.results.filter((r) => showGreen || r.level !== 'green') ?? [];

  return (
    <div className="card p-4">
      <div className="flex items-center justify-between"><div className="label">Pre-flight check</div>
        <button className="text-[12px] text-accent hover:underline" disabled={busy} onClick={load}>{busy ? 'Checking…' : 'Run again'}</button></div>
      {err && <p className="text-crit">{err}</p>}
      {s && p && <>
        <div className={`mt-1 rounded-md px-3 py-2 ${tone}`}>
          {s.is_green ? `Green: ready to sign off the ${STAGE[s.stage]}`
            : s.blocked ? `${s.red ? `${s.red} to fix` : ''}${s.red && s.amber_open ? ', ' : ''}${s.amber_open ? `${s.amber_open} to review` : ''} before the ${STAGE[s.stage]} can go`
            : `Nothing blocks, but query risk is above this payer's ${pct(s.query_risk_threshold)}`}
        </div>
        <div className="mt-2 grid grid-cols-3 gap-2 text-center">
          <div><div className="text-[11px] text-ink-3">Query risk</div><div className="font-medium">{pct(s.query_risk)}</div></div>
          <div><div className="text-[11px] text-ink-3">At stake</div><div className="font-medium">{inr(s.rupees_at_risk ?? 0)}</div></div>
          <div><div className="text-[11px] text-ink-3">Expected payable</div><div className="font-medium">{s.expected_payable != null ? inr(s.expected_payable) : '-'}</div></div>
        </div>
        <ul className="mt-2 divide-y divide-line">{items.map((r) => <Item key={r.rule_id} r={r} stage={s.stage} caseId={caseId} fixLabel={p.catalogue[r.rule_id]} onDone={load} />)}</ul>
        {s.green > 0 && <button className="mt-1 text-[12px] text-ink-3 hover:text-ink" onClick={() => setShowGreen(!showGreen)}>
          {showGreen ? 'Hide' : 'Show'} {s.green} passed</button>}
        <DefencePanel caseId={caseId} onDone={load} />
        <SignoffPanel p={p} caseId={caseId} onDone={load} />
        <div className="mt-2 text-[11px] text-ink-3" title="Changes whenever a rule, the scrubber or this payer's rulebook changes">Rulebook {s.rulebook} · likelihoods are {s.priors}</div>
      </>}
    </div>
  );
}
