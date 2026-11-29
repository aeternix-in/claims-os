import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { engine, openDocument } from '../lib/api';
import { Confidence, FLAG } from '../components/DocumentsPanel';

interface Item {
  id: string; name: string; value: string; page: number; confidence: number | null; quote: string | null; flags: string[];
  sources: { method: string; value: string; confidence: number }[];
  document_id: string; filename: string; doc_type: string; case_id: string; case_number: string; stage: string; patient_name: string;
}
interface Stats {
  threshold: number; documents: number; pages: number; fields: number; sent_to_verify: number; waiting: number;
  corrected: number; wrong_but_confident: number; readers_disagree: number; ai_read: number; ai_failed: number;
  confidence_bands: { band: string; n: number }[];
}
const LABEL: Record<string, string> = {
  patient_name: 'Patient name', uhid: 'UHID', admission_date: 'Admission date', discharge_date: 'Discharge date', diagnosis: 'Diagnosis',
  icd10: 'ICD-10', policy_number: 'Policy number', total_amount: 'Bill total', treating_doctor: 'Treating doctor', age: 'Age', sex: 'Sex',
  procedure: 'Procedure', member_id: 'Member ID', room_category: 'Room category',
};
const BANDS = ['under 60%', '60-70%', '70-80%', '80-90%', '90-99%', '99%+'];

function Row({ it, onDone }: { it: Item; onDone: () => void }) {
  const [v, setV] = useState(it.value);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  async function save() {
    setBusy(true); setErr('');
    try { await engine(`/fields/${it.id}/confirm`, { method: 'POST', body: JSON.stringify(v !== it.value ? { value: v } : {}) }); onDone(); }
    catch (e) { setErr((e as Error).message); setBusy(false); }
  }
  return (
    <tr className="border-b border-line align-top last:border-0">
      <td className="px-3 py-2">
        <Link className="font-medium hover:underline" to={`/case/${it.case_id}`}>{it.patient_name}</Link>
        <div className="text-[12px] text-ink-3">{it.case_number}</div>
      </td>
      <td className="px-3 py-2">{LABEL[it.name] ?? it.name}<Confidence c={it.confidence} flags={it.flags} />
        {it.flags.length > 0 && <div className="text-[12px] text-crit">{it.flags.map((x) => FLAG[x] ?? x).join(' · ')}</div>}
      </td>
      <td className="px-3 py-2">
        <input className="input py-1" value={v} onChange={(e) => setV(e.target.value)} aria-label={LABEL[it.name] ?? it.name} />
        {it.flags.includes('readers_disagree') && <div className="mt-1 text-[12px] text-ink-3">Readers saw {it.sources.map((s) => `“${s.value}”`).join(' and ')}</div>}
        {err && <div className="text-[12px] text-crit">{err}</div>}
      </td>
      <td className="px-3 py-2 text-[12px] text-ink-2">
        <button className="text-left hover:underline" onClick={() => openDocument(it.document_id)} title="Open the original">
          {it.filename}, p.{it.page}</button>
        {it.quote && <div className="mt-1 max-w-[260px] truncate text-ink-3" title={it.quote}>“{it.quote}”</div>}
      </td>
      <td className="px-3 py-2 text-right">
        <button className="btn-ghost py-1" disabled={busy} onClick={save}>{v !== it.value ? 'Correct' : 'Confirm'}</button>
      </td>
    </tr>
  );
}

/** Engine 1: every value read with low confidence, or that failed a check, waits here for a person to check it against its page. */
export default function VerifyQueue() {
  const [items, setItems] = useState<Item[] | null>(null);
  const [s, setS] = useState<Stats | null>(null);
  const [err, setErr] = useState('');
  const load = () => {
    engine<{ items: Item[] }>('/verify-queue').then((r) => setItems(r.items)).catch((e) => setErr(e.message));
    engine<Stats>('/engines/ingestion').then(setS).catch(() => {});
  };
  useEffect(() => { load(); }, []);
  const band = (b: string) => s?.confidence_bands.find((x) => x.band === b)?.n ?? 0;
  const maxBand = Math.max(1, ...BANDS.map(band));

  return (
    <div className="space-y-5">
      <div>
        <h1 className="font-serif text-[28px]">Verify queue</h1>
        <p className="text-ink-3">Values read with less than {Math.round((s?.threshold ?? 0.8) * 100)}% confidence, or that failed a check. Check each against its page before the claim is built.</p>
      </div>
      {s && (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
          {[['Pages read', s.pages, `${s.documents} documents`], ['Fields read', s.fields, `${s.ai_read} documents read by AI`],
            ['Sent to verify', s.sent_to_verify, `${s.waiting} waiting now`], ['Corrected by a person', s.corrected, `${s.readers_disagree} where readers disagreed`],
            ['Wrong but confident', s.wrong_but_confident, 'corrected despite high confidence']].map(([l, n, sub]) => (
            <div key={l as string} className="card p-3"><div className="text-[12px] text-ink-3">{l}</div>
              <div className="text-[22px] font-medium">{(n as number).toLocaleString('en-IN')}</div><div className="text-[12px] text-ink-3">{sub}</div></div>
          ))}
        </div>
      )}
      {s && s.fields > 0 && (
        <div className="card p-4">
          <div className="mb-2 text-[13px] font-medium">How sure the reading was</div>
          <div className="flex h-24 items-end gap-2">
            {BANDS.map((b, i) => (
              <div key={b} className="flex flex-1 flex-col items-center gap-1">
                <div className="text-[11px] text-ink-3">{band(b)}</div>
                <div className={`w-full rounded-t ${i < 3 ? 'bg-warn' : 'bg-good'}`} style={{ height: `${(band(b) / maxBand) * 64}px`, minHeight: band(b) ? 2 : 0 }} />
                <div className="text-[11px] text-ink-3">{b}</div>
              </div>
            ))}
          </div>
        </div>
      )}
      {err && <p className="text-crit">{err}</p>}
      {items && items.length === 0 && <div className="card p-6 text-center text-ink-3">Nothing to check. Every value read so far was confident and passed its checks.</div>}
      {items && items.length > 0 && (
        <div className="card overflow-x-auto">
          <table className="w-full text-[14px]">
            <thead><tr className="border-b border-line text-left text-[12px] text-ink-3">
              <th className="px-3 py-2">Patient</th><th className="px-3 py-2">Field</th><th className="px-3 py-2">Value</th>
              <th className="px-3 py-2">Read from</th><th className="px-3 py-2" /></tr></thead>
            <tbody>{items.map((it) => <Row key={it.id} it={it} onDone={load} />)}</tbody>
          </table>
        </div>
      )}
    </div>
  );
}
