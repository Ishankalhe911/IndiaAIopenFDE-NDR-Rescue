import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Activity,
  AlertTriangle,
  BellRing,
  CheckCircle2,
  Clock,
  ExternalLink,
  IndianRupee,
  Plus,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  UserCheck,
  X,
} from 'lucide-react';
import {
  api,
  formatIstTime,
  type OpsConversationDetail,
  type OpsConversationRow,
  type OpsMetrics,
} from '../api';

const STATUS_TABS = [
  { key: 'all', label: 'All' },
  { key: 'needs_human', label: 'Needs Human' },
  { key: 'active', label: 'Active' },
  { key: 'resolved', label: 'Resolved' },
  { key: 'no_reply', label: 'No Reply' },
  { key: 'opted_out', label: 'Opted Out' },
];

const REASON_OPTIONS = [
  'CUSTOMER_NOT_REACHABLE',
  'ADDRESS_ISSUE',
  'COD_NOT_READY',
  'CUSTOMER_REFUSED',
  'FUTURE_DELIVERY_REQUESTED',
];

const PILOT_BRANDS = [
  'Bewakoof',
  'Bombay Shaving Co',
  'Lenskart Lite',
  'Mamaearth',
  'Plum',
  'Snitch',
  'Sugar Cosmetics',
  'The Souled Store',
  'Wakefit',
  'boAt',
];

const QUEUE_PAGE_STEP = 150;

function getNextValidWorkingDateIst(): string {
  // Compute today's calendar date in Asia/Kolkata (UTC+05:30) and advance past Sunday.
  const nowIst = new Date(Date.now() + 5.5 * 60 * 60 * 1000);
  if (nowIst.getUTCDay() === 0) {
    nowIst.setUTCDate(nowIst.getUTCDate() + 1);
  }
  return nowIst.toISOString().slice(0, 10);
}

function formatTtr(seconds: number): string {
  if (!seconds || seconds <= 0) return '—';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

function eventColor(evType: string): string {
  if (evType.includes('OK') || evType === 'NDR_INGESTED') return 'bg-emerald-500';
  if (evType.includes('FAILED') || evType.includes('4XX') || evType.includes('BLOCKED')) return 'bg-rose-500';
  if (evType.includes('ESCALATED') || evType.includes('TAKEOVER')) return 'bg-amber-500';
  if (evType.includes('VOICE') || evType.includes('REMINDER')) return 'bg-indigo-500';
  return 'bg-slate-400';
}

export default function OpsConsole() {
  const [metrics, setMetrics] = useState<OpsMetrics | null>(null);
  const [rows, setRows] = useState<OpsConversationRow[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<OpsConversationDetail | null>(null);

  const [tab, setTab] = useState('all');
  const [brandFilter, setBrandFilter] = useState('all');
  const [reasonFilter, setReasonFilter] = useState('all');
  const [search, setSearch] = useState('');
  const [listLimit, setListLimit] = useState(QUEUE_PAGE_STEP);

  const [opsReply, setOpsReply] = useState('');
  const [toast, setToast] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  // Manual resolution form state
  const [resolveAction, setResolveAction] = useState('reattempt');
  const [resDate, setResDate] = useState(getNextValidWorkingDateIst);
  const [resSlot, setResSlot] = useState('morning');
  const [resNote, setResNote] = useState('');
  const [resLine1, setResLine1] = useState('');
  const [resLandmark, setResLandmark] = useState('');
  const [resCity, setResCity] = useState('');
  const [resPincode, setResPincode] = useState('');
  const [resReason, setResReason] = useState('customer_refused');

  // Sandbox NDR modal
  const [showSandbox, setShowSandbox] = useState(false);
  const [sbReason, setSbReason] = useState('unreachable');
  const [sbLang, setSbLang] = useState('hinglish');
  const [sbName, setSbName] = useState('Riya Verma');
  const [sbKey, setSbKey] = useState('');

  function flash(kind: 'ok' | 'err', text: string) {
    setToast({ kind, text });
    setTimeout(() => setToast((cur) => (cur?.text === text ? null : cur)), 4000);
  }

  const loadList = useCallback(async () => {
    try {
      const params: Record<string, string> = { limit: String(listLimit) };
      if (tab === 'needs_human') params.needs_human = 'true';
      else if (tab !== 'all') params.status = tab;
      if (brandFilter !== 'all') params.brand = brandFilter;
      if (reasonFilter !== 'all') params.reason_code = reasonFilter;
      if (search.trim()) params.search = search.trim();

      const [m, list] = await Promise.all([
        api.getOpsMetrics(),
        api.listOpsConversations(params),
      ]);
      setMetrics(m);
      setRows(list);
      if (!selectedId && list.length > 0) setSelectedId(list[0].conversation_id);
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to load ops data');
    }
  }, [tab, brandFilter, reasonFilter, search, listLimit, selectedId]);

  const loadDetail = useCallback(async (id: string) => {
    try {
      const d = await api.getOpsDetail(id);
      setDetail(d);
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to load conversation');
    }
  }, []);

  useEffect(() => {
    loadList();
    const timer = setInterval(loadList, 5000);
    return () => clearInterval(timer);
  }, [loadList]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    loadDetail(selectedId);
    const timer = setInterval(() => loadDetail(selectedId), 5000);
    return () => clearInterval(timer);
  }, [selectedId, loadDetail]);

  const brandOptions = useMemo(
    () => Array.from(new Set([...PILOT_BRANDS, ...rows.map((r) => r.brand)])).sort(),
    [rows],
  );

  async function handleTakeover(next: boolean) {
    if (!detail) return;
    setBusy(true);
    try {
      await api.setTakeover(detail.conversation_id, next);
      await loadDetail(detail.conversation_id);
      await loadList();
      flash('ok', next ? 'Human takeover enabled — AI paused.' : 'Released back to AI.');
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Takeover toggle failed');
    } finally {
      setBusy(false);
    }
  }

  async function handleSendOpsReply(e: React.FormEvent) {
    e.preventDefault();
    if (!detail || !opsReply.trim()) return;
    setBusy(true);
    try {
      await api.sendOpsReply(detail.conversation_id, opsReply.trim());
      setOpsReply('');
      await loadDetail(detail.conversation_id);
      await loadList();
      flash('ok', 'Ops reply sent to customer chat.');
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Failed to send reply');
    } finally {
      setBusy(false);
    }
  }

  async function handleManualResolve(e: React.FormEvent) {
    e.preventDefault();
    if (!detail) return;
    setBusy(true);
    try {
      const payload: Record<string, string> = { action: resolveAction };
      if (resolveAction === 'reattempt') {
        payload.date = resDate;
        payload.slot = resSlot;
        payload.note = resNote;
      } else if (resolveAction === 'address_update') {
        payload.line1 = resLine1;
        payload.landmark = resLandmark;
        payload.city = resCity || detail.shipment.orig_city;
        payload.pincode = resPincode;
      } else if (resolveAction === 'rto') {
        payload.reason = resReason;
      }
      await api.resolveOps(detail.conversation_id, payload);
      await loadDetail(detail.conversation_id);
      await loadList();
      flash('ok', `TMS action "${resolveAction}" completed.`);
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Manual resolution failed');
    } finally {
      setBusy(false);
    }
  }

  async function handlePollNow() {
    setBusy(true);
    try {
      const res = await api.pollNow(5);
      await loadList();
      flash('ok', `Polled ${res.fetched} NDRs · ${res.newly_ingested} new · ${res.conversations_started} chats started`);
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Poll failed');
    } finally {
      setBusy(false);
    }
  }

  async function handleSweep(fast: boolean) {
    setBusy(true);
    try {
      const res = await api.sweepReminders(fast);
      await loadList();
      if (selectedId) await loadDetail(selectedId);
      flash(
        'ok',
        `Sweep done: ${res.reminders_sent} reminders · ${res.escalated} escalated · ${res.voice_calls_triggered} voice calls`,
      );
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Sweep failed');
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateSandbox(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const res = await api.createSandboxChat({
        reason_code: sbReason,
        language: sbLang,
        customer_name: sbName,
        ...(sbKey.trim() ? { tms_api_key: sbKey.trim() } : {}),
      });
      setShowSandbox(false);
      setSelectedId(res.conversation_id);
      await loadList();
      await loadDetail(res.conversation_id);
      flash('ok', `Created sandbox NDR ${res.awb}`);
    } catch (err) {
      flash('err', err instanceof Error ? err.message : 'Sandbox creation failed');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="min-h-screen lg:h-screen flex flex-col bg-slate-50 text-slate-900 lg:overflow-hidden">
      {/* Header + Toolbar */}
      <header className="bg-slate-900 text-white px-5 py-3 flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-3">
          <div className="h-8 w-8 rounded-lg bg-emerald-500 flex items-center justify-center font-bold text-sm">
            D
          </div>
          <div>
            <h1 className="text-sm font-semibold leading-tight">Dellivery NDR Ops Console</h1>
            <p className="text-[11px] text-slate-400">Live Rescue Control Room · Auto-refresh 5s</p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => setShowSandbox(true)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 px-3 py-1.5 text-xs font-medium"
          >
            <Plus className="h-3.5 w-3.5" /> New Sandbox NDR
          </button>
          <button
            onClick={handlePollNow}
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-700 hover:bg-slate-600 px-3 py-1.5 text-xs font-medium disabled:opacity-60"
          >
            <RefreshCw className="h-3.5 w-3.5" /> Poll Next 5 NDRs
          </button>
          <button
            onClick={() => handleSweep(false)}
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-700 hover:bg-slate-600 px-3 py-1.5 text-xs font-medium disabled:opacity-60"
          >
            <BellRing className="h-3.5 w-3.5" /> Sweep Reminders
          </button>
          <button
            onClick={() => handleSweep(true)}
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 px-3 py-1.5 text-xs font-medium disabled:opacity-60"
          >
            Demo Fast Sweep (0s)
          </button>
          <Link
            to="/chat"
            className="inline-flex items-center gap-1 rounded-lg border border-slate-600 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
          >
            Chat Launcher <ExternalLink className="h-3 w-3" />
          </Link>
        </div>
      </header>

      {/* Toast */}
      {toast && (
        <div
          className={`px-5 py-2 text-xs font-medium flex items-center justify-between shrink-0 ${
            toast.kind === 'ok'
              ? 'bg-emerald-50 text-emerald-800 border-b border-emerald-200'
              : 'bg-rose-50 text-rose-800 border-b border-rose-200'
          }`}
        >
          <span>{toast.text}</span>
          <button onClick={() => setToast(null)}>
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* KPI Strip */}
      <section className="grid grid-cols-2 md:grid-cols-6 gap-3 px-5 py-3 bg-white border-b border-slate-200 shrink-0">
        <KpiCard
          icon={<Activity className="h-4 w-4 text-slate-500" />}
          label="Contacted"
          value={String(metrics?.total_conversations ?? 0)}
        />
        <KpiCard
          icon={<ShieldAlert className="h-4 w-4 text-slate-500" />}
          label="Resolved"
          value={String(metrics?.resolved_count ?? 0)}
          subLabel={`RTO: ${metrics?.rto_count ?? 0}`}
        />
        <KpiCard
          icon={<CheckCircle2 className="h-4 w-4 text-emerald-600" />}
          label="Rescued %"
          value={`${metrics?.rescued_rate_pct.toFixed(1) ?? '0.0'}%`}
          subLabel={`${metrics?.rescued_count ?? 0} rescued`}
          badge="target >70%"
          badgeCls="bg-emerald-100 text-emerald-700"
        />
        <KpiCard
          icon={<AlertTriangle className="h-4 w-4 text-rose-600" />}
          label="Needs Human"
          value={String(metrics?.needs_human_count ?? 0)}
          badge={metrics && metrics.needs_human_count > 0 ? 'attention' : undefined}
          badgeCls="bg-rose-100 text-rose-700"
        />
        <KpiCard icon={<Clock className="h-4 w-4 text-indigo-600" />} label="Median TTR" value={formatTtr(metrics?.median_ttr_seconds ?? 0)} />
        <KpiCard
          icon={<IndianRupee className="h-4 w-4 text-emerald-600" />}
          label="Cost / Rescued"
          value={`₹${(metrics?.avg_cost_per_rescued_inr ?? 0).toFixed(2)} / ₹${(metrics?.cost_cap_inr ?? 10).toFixed(2)}`}
          badge={(metrics?.avg_cost_per_rescued_inr ?? 0) <= 10 ? 'under cap' : 'over cap'}
          badgeCls={
            (metrics?.avg_cost_per_rescued_inr ?? 0) <= 10
              ? 'bg-emerald-100 text-emerald-700'
              : 'bg-rose-100 text-rose-700'
          }
        />
      </section>

      {/* Main 3-column workspace */}
      <main className="flex-1 grid grid-cols-1 lg:grid-cols-12 min-h-0 overflow-hidden">
        {/* Left Queue */}
        <aside className="lg:col-span-3 border-r border-slate-200 bg-white flex flex-col min-h-[420px] lg:min-h-0 lg:h-full overflow-hidden">
          <div className="p-3 border-b border-slate-100 space-y-2 shrink-0">
            <div className="flex flex-wrap gap-1">
              {STATUS_TABS.map((t) => (
                <button
                  key={t.key}
                  onClick={() => setTab(t.key)}
                  className={`text-[11px] px-2.5 py-1 rounded-full font-medium transition ${
                    tab === t.key
                      ? 'bg-slate-900 text-white'
                      : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  {t.label}
                </button>
              ))}
            </div>
            <div className="relative">
              <Search className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2.5" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search AWB or brand..."
                className="w-full pl-8 pr-3 py-1.5 text-xs border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-emerald-600"
              />
            </div>
            <div className="grid grid-cols-2 gap-1.5">
              <select
                value={brandFilter}
                onChange={(e) => setBrandFilter(e.target.value)}
                className="text-[11px] border border-slate-200 rounded-md px-2 py-1"
              >
                <option value="all">All Brands</option>
                {brandOptions.map((b) => (
                  <option key={b} value={b}>{b}</option>
                ))}
              </select>
              <select
                value={reasonFilter}
                onChange={(e) => setReasonFilter(e.target.value)}
                className="text-[11px] border border-slate-200 rounded-md px-2 py-1"
              >
                <option value="all">All Reasons</option>
                {REASON_OPTIONS.map((r) => (
                  <option key={r} value={r}>{r}</option>
                ))}
              </select>
            </div>
          </div>

          <div className="flex-1 min-h-0 overflow-y-auto divide-y divide-slate-100">
            {rows.length === 0 && (
              <div className="p-6 text-center text-xs text-slate-400">
                No conversations yet. Click &ldquo;New Sandbox NDR&rdquo; or &ldquo;Poll TMS Now&rdquo;.
              </div>
            )}
            {rows.map((r) => (
              <button
                key={r.conversation_id}
                onClick={() => setSelectedId(r.conversation_id)}
                className={`w-full text-left px-3.5 py-3 hover:bg-slate-50 transition ${
                  selectedId === r.conversation_id ? 'bg-emerald-50/70 border-l-4 border-emerald-600' : ''
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold font-mono text-slate-800 truncate">{r.awb}</span>
                  <div className="flex items-center gap-1 shrink-0">
                    {r.needs_human && (
                      <span className="text-[10px] px-1.5 py-0.5 rounded bg-rose-100 text-rose-700 font-medium">
                        HUMAN
                      </span>
                    )}
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 uppercase">
                      {r.language}
                    </span>
                  </div>
                </div>
                <div className="text-[11px] text-slate-600 mt-0.5 truncate">
                  {r.brand} · {r.customer_masked_label}
                </div>
                <div className="flex items-center justify-between mt-1.5 text-[10px] text-slate-500">
                  <span className="truncate">
                    #{r.attempt_no} · {r.status}{r.outcome_action ? ` (${r.outcome_action})` : ''}
                  </span>
                  <span className="font-mono">₹{r.est_cost_inr.toFixed(2)}</span>
                </div>
              </button>
            ))}
          </div>
          {rows.length > 0 && (
            <div className="px-3.5 py-2 border-t border-slate-100 bg-slate-50 flex items-center justify-between text-[10px] text-slate-500 shrink-0">
              <span>
                Showing {rows.length}
                {metrics ? ` of ${metrics.total_conversations}` : ''}
              </span>
              {rows.length >= listLimit && listLimit < 500 && (
                <button
                  onClick={() => setListLimit((cur) => Math.min(500, cur + QUEUE_PAGE_STEP))}
                  className="text-emerald-700 hover:underline font-medium"
                >
                  Load more
                </button>
              )}
            </div>
          )}
        </aside>

        {/* Center Thread */}
        <section className="lg:col-span-5 flex flex-col border-r border-slate-200 bg-slate-50 min-h-[420px] lg:min-h-0 lg:h-full overflow-hidden">
          {!detail ? (
            <div className="flex-1 flex items-center justify-center text-sm text-slate-400">
              Select a conversation from the queue.
            </div>
          ) : (
            <>
              <div className="bg-white px-4 py-3 border-b border-slate-200 flex flex-wrap items-center justify-between gap-2 shrink-0">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-semibold font-mono">{detail.awb}</span>
                    <span className="text-xs text-slate-500">{detail.shipment.brand}</span>
                    <span className="text-[11px] px-2 py-0.5 rounded-full bg-slate-100 text-slate-700">
                      TMS: {detail.shipment.tms_status} · NDR: {detail.shipment.ndr_status}
                    </span>
                  </div>
                  <p className="text-[11px] text-slate-500 mt-0.5">
                    {detail.shipment.customer_masked_label} · {detail.shipment.reason_code} · COD ₹{detail.shipment.cod_amount}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => handleTakeover(!detail.human_takeover)}
                    disabled={busy}
                    className={`inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                      detail.human_takeover
                        ? 'bg-emerald-600 hover:bg-emerald-500 text-white'
                        : 'bg-amber-500 hover:bg-amber-400 text-white'
                    }`}
                  >
                    <UserCheck className="h-3.5 w-3.5" />
                    {detail.human_takeover ? 'Release to AI' : 'Take Over'}
                  </button>
                  <Link
                    to={`/chat/${detail.conversation_id}`}
                    target="_blank"
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white hover:bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-700"
                  >
                    Open Customer Chat <ExternalLink className="h-3 w-3" />
                  </Link>
                </div>
              </div>

              <div className="flex-1 min-h-0 overflow-y-auto p-4 space-y-2.5">
                {detail.messages.map((m) => {
                  const isCust = m.sender === 'customer';
                  const isOps = m.sender === 'ops';
                  return (
                    <div key={m.id} className={`flex ${isCust ? 'justify-start' : 'justify-end'}`}>
                      <div
                        className={`max-w-[85%] rounded-xl px-3.5 py-2 text-xs leading-relaxed shadow-sm border ${
                          isCust
                            ? 'bg-white border-slate-200 text-slate-800'
                            : isOps
                              ? 'bg-amber-50 border-amber-200 text-slate-900'
                              : 'bg-emerald-50 border-emerald-200 text-slate-900'
                        }`}
                      >
                        <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 mb-0.5">
                          {m.sender === 'ai' ? 'AI Agent' : m.sender === 'ops' ? 'Human Ops' : 'Customer'}
                          {m.intent ? ` · ${m.intent}` : ''}
                        </div>
                        <p className="whitespace-pre-wrap">{m.text}</p>
                      </div>
                    </div>
                  );
                })}
              </div>

              <form
                onSubmit={handleSendOpsReply}
                className="bg-white border-t border-slate-200 px-3 py-2.5 flex gap-2 shrink-0"
              >
                <input
                  value={opsReply}
                  onChange={(e) => setOpsReply(e.target.value)}
                  placeholder="Send manual Ops reply (auto-enables takeover)..."
                  className="flex-1 rounded-lg border border-slate-300 px-3 py-2 text-xs focus:outline-none focus:ring-2 focus:ring-amber-500"
                />
                <button
                  type="submit"
                  disabled={busy || !opsReply.trim()}
                  className="inline-flex items-center gap-1 rounded-lg bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white px-3 py-2 text-xs font-medium"
                >
                  <Send className="h-3.5 w-3.5" /> Send
                </button>
              </form>
            </>
          )}
        </section>

        {/* Right Panel: Manual Resolution + M4 Timeline */}
        <aside className="lg:col-span-4 bg-white min-h-0 lg:h-full overflow-y-auto p-4 space-y-5">
          {/* Manual TMS Resolution */}
          <div className="rounded-xl border border-slate-200 p-4 space-y-3">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-slate-600">
              Manual TMS Resolution
            </h2>
            {!detail ? (
              <p className="text-xs text-slate-400">Select a conversation to execute TMS actions.</p>
            ) : (
              <form onSubmit={handleManualResolve} className="space-y-2.5">
                <select
                  value={resolveAction}
                  onChange={(e) => setResolveAction(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-1.5 text-xs"
                >
                  <option value="reattempt">Reattempt</option>
                  <option value="address_update">Address Update</option>
                  <option value="prepaid">Switch to Prepaid</option>
                  <option value="rto">Confirm RTO</option>
                  <option value="opt_out">Opt Out</option>
                </select>

                {resolveAction === 'reattempt' && (
                  <div className="space-y-2">
                    <div className="grid grid-cols-2 gap-2">
                      <input
                        type="date"
                        value={resDate}
                        onChange={(e) => setResDate(e.target.value)}
                        className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                        required
                      />
                      <select
                        value={resSlot}
                        onChange={(e) => setResSlot(e.target.value)}
                        className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                      >
                        <option value="morning">morning</option>
                        <option value="afternoon">afternoon</option>
                        <option value="evening">evening</option>
                      </select>
                    </div>
                    <input
                      value={resNote}
                      onChange={(e) => setResNote(e.target.value)}
                      placeholder="Optional note (e.g. leave with guard)"
                      className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                    />
                  </div>
                )}

                {resolveAction === 'address_update' && (
                  <div className="space-y-2">
                    <input
                      value={resLine1}
                      onChange={(e) => setResLine1(e.target.value)}
                      placeholder="Address line 1"
                      className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                      required
                    />
                    <input
                      value={resLandmark}
                      onChange={(e) => setResLandmark(e.target.value)}
                      placeholder="Landmark"
                      className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                    />
                    <div className="grid grid-cols-2 gap-2">
                      <input
                        value={resCity}
                        onChange={(e) => setResCity(e.target.value)}
                        placeholder={detail.shipment.orig_city || 'City'}
                        className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                      />
                      <input
                        value={resPincode}
                        onChange={(e) => setResPincode(e.target.value)}
                        placeholder="6-digit pincode"
                        className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                        required
                      />
                    </div>
                  </div>
                )}

                {resolveAction === 'rto' && (
                  <input
                    value={resReason}
                    onChange={(e) => setResReason(e.target.value)}
                    placeholder="RTO reason"
                    className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs"
                  />
                )}

                <button
                  type="submit"
                  disabled={busy}
                  className="w-full rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white py-2 text-xs font-medium"
                >
                  Execute Idempotent TMS Write
                </button>
              </form>
            )}
          </div>

          {/* M4 Audit Timeline */}
          <div className="space-y-3">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-slate-600">
              M4 Audit Timeline (PII-Free)
            </h2>
            {!detail || detail.timeline_events.length === 0 ? (
              <p className="text-xs text-slate-400">No events recorded yet.</p>
            ) : (
              <ol className="relative border-l border-slate-200 ml-2 space-y-3.5">
                {detail.timeline_events.map((ev) => (
                  <li key={ev.id} className="ml-4">
                    <span className={`absolute -left-1.5 mt-1 h-3 w-3 rounded-full ring-2 ring-white ${eventColor(ev.event_type)}`} />
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-semibold font-mono text-slate-800">{ev.event_type}</span>
                      <span className="text-[10px] text-slate-400 whitespace-nowrap">
                        {formatIstTime(ev.created_at, true)}
                      </span>
                    </div>
                    {Object.keys(ev.detail || {}).length > 0 && (
                      <div className="flex flex-wrap gap-1 mt-1">
                        {Object.entries(ev.detail).map(([k, v]) => (
                          <span
                            key={k}
                            className="text-[10px] bg-slate-100 text-slate-600 rounded px-1.5 py-0.5 font-mono"
                          >
                            {k}={String(v)}
                          </span>
                        ))}
                      </div>
                    )}
                  </li>
                ))}
              </ol>
            )}
          </div>
        </aside>
      </main>

      {/* New Sandbox NDR Modal */}
      {showSandbox && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center p-4 z-50">
          <div className="bg-white rounded-xl shadow-xl w-full max-w-sm overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-200 flex items-center justify-between">
              <h3 className="text-sm font-semibold">Create Live Sandbox NDR</h3>
              <button onClick={() => setShowSandbox(false)}>
                <X className="h-4 w-4 text-slate-500" />
              </button>
            </div>
            <form onSubmit={handleCreateSandbox} className="p-4 space-y-3">
              <select
                value={sbReason}
                onChange={(e) => setSbReason(e.target.value)}
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs"
              >
                <option value="unreachable">unreachable</option>
                <option value="wrong_address">wrong_address</option>
                <option value="cod_not_ready">cod_not_ready</option>
                <option value="refused">refused</option>
                <option value="future_delivery">future_delivery</option>
              </select>
              <select
                value={sbLang}
                onChange={(e) => setSbLang(e.target.value)}
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs"
              >
                <option value="en">en</option>
                <option value="hinglish">hinglish</option>
                <option value="hi">hi</option>
                <option value="ta">ta</option>
              </select>
              <input
                value={sbName}
                onChange={(e) => setSbName(e.target.value)}
                placeholder="Customer name"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs"
                required
              />
              <input
                value={sbKey}
                onChange={(e) => setSbKey(e.target.value)}
                placeholder="Optional TMS API Key (tms_...)"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs font-mono"
              />
              <button
                type="submit"
                disabled={busy}
                className="w-full rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white py-2 text-xs font-medium disabled:opacity-50"
              >
                {busy ? 'Creating...' : 'Create & Open'}
              </button>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}

function KpiCard({
  icon,
  label,
  value,
  subLabel,
  badge,
  badgeCls,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
  subLabel?: string;
  badge?: string;
  badgeCls?: string;
}) {
  return (
    <div className="rounded-lg border border-slate-200 bg-slate-50/70 px-3 py-2">
      <div className="flex items-center justify-between text-[11px] text-slate-500">
        <span className="inline-flex items-center gap-1">{icon}{label}</span>
        {badge && <span className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium ${badgeCls}`}>{badge}</span>}
      </div>
      <div className="flex items-baseline justify-between gap-2 mt-0.5">
        <div className="text-base font-bold text-slate-900 truncate">{value}</div>
        {subLabel && <div className="text-[10px] text-slate-500 whitespace-nowrap">{subLabel}</div>}
      </div>
    </div>
  );
}
