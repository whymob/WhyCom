import React, { useCallback, useEffect, useState } from "react";
import { api, formatApiErrorDetail } from "@/lib/api";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";

export function ClarificationBadge({ value }) {
  return value ? <span className="inline-flex rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-900">Pedido de esclarecimento</span> : null;
}

export function ClarificationField({ value, onChange, disabled = false }) {
  return <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={Boolean(value)} onChange={(event) => onChange(event.target.checked)} disabled={disabled} className="h-4 w-4 accent-[#002FA7]" />Pedido de esclarecimento <span className="text-xs text-slate-500">{value ? "Sim" : "Não"}</span></label>;
}

export function LeadActivityFields({ form, onChange }) {
  return <div className="space-y-4">
    <label className="block text-sm">Data do próximo follow-up<input type="date" value={(form.next_follow_up_date || "").slice(0, 10)} onChange={(event) => onChange({ ...form, next_follow_up_date: event.target.value || null })} data-testid="lead-follow-up-date" className="mt-1 block h-10 w-full border border-neutral-300 bg-white px-3 text-sm" /></label>
    <label className="block text-sm">Tipo de ação<select value={form.next_follow_up_type || "follow_up"} onChange={(event) => onChange({ ...form, next_follow_up_type: event.target.value })} className="mt-1 block h-10 w-full border border-neutral-300 bg-white px-3 text-sm"><option value="follow_up">Follow-up</option><option value="entrega">Entrega</option></select></label>
    <label className="block text-sm">Notas gerais<Textarea rows={3} maxLength={10000} value={form.notes || ""} onChange={(event) => onChange({ ...form, notes: event.target.value })} data-testid="lead-notes" className="mt-1" /></label>
    <ClarificationField value={form.clarification_requested} onChange={(value) => onChange({ ...form, clarification_requested: value })} />
  </div>;
}

const timestamp = (value) => value ? new Date(value).toLocaleString("pt-PT") : "Data não disponível";
const actionLabel = (action) => ({ note: "Nota", clarification_changed: "Pedido de esclarecimento", completed: "Ação concluída", scheduled: "Ação agendada", rescheduled: "Ação reagendada" }[action] || "Ação");

export function CommercialNotesPanel({ kind, recordId, revision, showClarification = false, onChanged }) {
  const [data, setData] = useState(null);
  const [page, setPage] = useState(1);
  const [text, setText] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [updatingFlag, setUpdatingFlag] = useState(false);
  const load = useCallback(async (nextPage, signal) => {
    setLoading(true); setError("");
    try {
      const response = await api.get(`/commercial/${kind}/${recordId}/notes`, { params: { page: nextPage }, signal });
      setData(response.data); setPage(nextPage);
    } catch (failure) {
      if (signal?.aborted) return;
      setError(formatApiErrorDetail(failure.response?.data?.detail) || "Não foi possível carregar o histórico.");
    } finally { if (!signal?.aborted) setLoading(false); }
  }, [kind, recordId]);

  useEffect(() => {
    const controller = new AbortController();
    setData(null); setPage(1);
    load(1, controller.signal);
    return () => controller.abort();
  }, [load, revision]);
  useEffect(() => { setText(""); }, [kind, recordId]);

  const addNote = async () => {
    if (!text.trim() || saving) return;
    setSaving(true);
    try {
      await api.post(`/commercial/${kind}/${recordId}/notes`, { text: text.trim() });
      setText(""); await load(1); onChanged?.(); toast.success("Registo adicionado ao histórico.");
    } catch (failure) { toast.error(formatApiErrorDetail(failure.response?.data?.detail)); }
    finally { setSaving(false); }
  };

  const changeFlag = async (value) => {
    const previous = data.clarification_requested;
    setData((current) => ({ ...current, clarification_requested: value }));
    setUpdatingFlag(true);
    try {
      await api.patch(`/commercial/${kind}/${recordId}/clarification`, { clarification_requested: value });
      await load(1);
      onChanged?.({ clarification_requested: value }); toast.success("Pedido de esclarecimento atualizado.");
    } catch (failure) {
      setData((current) => ({ ...current, clarification_requested: previous }));
      toast.error(formatApiErrorDetail(failure.response?.data?.detail));
    }
    finally { setUpdatingFlag(false); }
  };

  return <section className="space-y-4 rounded-xl border border-neutral-200 bg-white p-4" aria-label="Notas e histórico">
    <h3 className="text-sm font-semibold">Notas e histórico</h3>
    {error && <div role="alert" className="text-sm text-red-700">{error}<Button variant="outline" size="sm" className="ml-2" onClick={() => load(page)}>Tentar novamente</Button></div>}
    {loading && <p className="text-sm text-slate-500">A carregar histórico…</p>}
    {data && <>
      {showClarification && <ClarificationField value={data.clarification_requested} onChange={changeFlag} disabled={updatingFlag || !data.can_write} />}
      {data.contexts?.length > 0 && <details><summary className="cursor-pointer text-xs font-medium text-slate-600">Notas gerais dos documentos ({data.contexts.length})</summary><div className="mt-2 space-y-3">{data.contexts.map((context, index) => <div key={index} className="rounded-lg bg-slate-50 p-3"><div className="text-xs text-slate-500">{context.source}</div><p className="mt-1 whitespace-pre-wrap break-words text-sm">{context.text}</p></div>)}</div></details>}
      {data.can_write && <div className="space-y-2"><label className="block text-sm" htmlFor={`note-${kind}-${recordId}`}>Novo registo</label><Textarea id={`note-${kind}-${recordId}`} rows={3} maxLength={10000} value={text} onChange={(event) => setText(event.target.value)} disabled={saving} placeholder="Registe o contacto, resultado ou informação relevante" /><Button type="button" size="sm" onClick={addNote} disabled={saving || !text.trim()}>{saving ? "A guardar…" : "Adicionar registo"}</Button></div>}
      {!data.can_write && <p className="text-xs text-slate-500">Histórico disponível para consulta. Este documento já não está ativo.</p>}
      {!loading && !data.items.length && <p className="text-sm text-slate-500">Sem registos no histórico.</p>}
      <div className="divide-y divide-neutral-100">{data.items.map((entry) => <article key={entry.id} className="py-3"><div className="text-xs font-semibold">{actionLabel(entry.action)}</div><div className="mt-1 text-xs text-slate-500">{timestamp(entry.created_at)} · {entry.author_name}</div><div className="mt-1 text-xs text-slate-500">{entry.source}</div>{(entry.due_date || entry.next_due_date) && <div className="mt-1 text-xs text-slate-500">{entry.due_date || "Sem data"}{entry.next_due_date ? ` → ${entry.next_due_date}` : ""}</div>}{entry.text && <p className="mt-2 whitespace-pre-wrap break-words text-sm">{entry.text}</p>}</article>)}</div>
      {data.total > data.page_size && <div className="flex items-center justify-between gap-2 text-xs"><Button type="button" variant="outline" size="sm" disabled={loading || page === 1} onClick={() => load(page - 1)}>Anterior</Button><span>Página {page} de {Math.ceil(data.total / data.page_size)}</span><Button type="button" variant="outline" size="sm" disabled={loading || page * data.page_size >= data.total} onClick={() => load(page + 1)}>Seguinte</Button></div>}
    </>}
  </section>;
}

export function CommercialNotesDialog({ item, onClose, onChanged }) {
  return <Dialog open={Boolean(item)} onOpenChange={(open) => !open && onClose()}><DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto"><DialogHeader><DialogTitle>{item?.title || "Notas e histórico"}</DialogTitle></DialogHeader>{item && <CommercialNotesPanel kind={item.kind} recordId={item.id} showClarification onChanged={onChanged} />}</DialogContent></Dialog>;
}
