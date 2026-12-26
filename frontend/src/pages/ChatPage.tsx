import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  ArrowLeft,
  ExternalLink,
  MessageSquare,
  Package,
  Send,
  ShieldCheck,
  UserCheck,
} from 'lucide-react';
import { api, type ChatState } from '../api';

const QUICK_CHIPS = [
  'Deliver tomorrow morning',
  'Send UPI link',
  'STOP',
  'Yes, correct',
];

function extractUrls(text: string): string[] {
  return text.match(/https?:\/\/[^\s]+/g) || [];
}

function statusBadge(state: ChatState): { label: string; cls: string } {
  if (state.human_takeover) {
    return { label: 'Human Agent Active', cls: 'bg-amber-400/20 text-amber-100 border-amber-300/40' };
  }
  if (state.status === 'opted_out') {
    return { label: 'Opted Out', cls: 'bg-rose-400/20 text-rose-100 border-rose-300/40' };
  }
  if (state.status === 'resolved') {
    return { label: `Resolved · ${state.outcome_action || ''}`, cls: 'bg-emerald-300/20 text-emerald-50 border-emerald-200/40' };
  }
  if (state.status === 'closed_abusive') {
    return { label: 'Closed', cls: 'bg-slate-400/20 text-slate-100 border-slate-300/40' };
  }
  if (state.status === 'needs_human') {
    return { label: 'Needs Human', cls: 'bg-red-400/25 text-red-100 border-red-300/40' };
  }
  return { label: 'Active', cls: 'bg-white/15 text-emerald-50 border-white/25' };
}

function SandboxLauncher() {
  const navigate = useNavigate();
  const [reasonCode, setReasonCode] = useState('unreachable');
  const [language, setLanguage] = useState('en');
  const [customerName, setCustomerName] = useState('Aarav Sharma');
  const [tmsApiKey, setTmsApiKey] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleLaunch(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError(null);
    try {
      const res = await api.createSandboxChat({
        reason_code: reasonCode,
        language,
        customer_name: customerName,
        ...(tmsApiKey.trim() ? { tms_api_key: tmsApiKey.trim() } : {}),
      });
      navigate(`/chat/${res.conversation_id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to start sandbox chat');
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen bg-slate-100 flex items-center justify-center p-4">
      <div className="w-full max-w-md bg-white rounded-2xl shadow-lg border border-slate-200 overflow-hidden">
        <div className="bg-[#075e54] px-6 py-5 text-white flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className="h-10 w-10 rounded-full bg-emerald-400/20 flex items-center justify-center">
              <MessageSquare className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-lg font-semibold leading-tight">Sandbox NDR Chat</h1>
              <p className="text-xs text-emerald-100">Dellivery WhatsApp Simulator</p>
            </div>
          </div>
          <Link to="/ops" className="text-xs text-emerald-100 hover:text-white underline">
            Ops Console
          </Link>
        </div>

        <form onSubmit={handleLaunch} className="p-6 space-y-4">
          {error && (
            <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-sm text-red-700">
              {error}
            </div>
          )}

          <div>
            <label className="block text-xs font-medium text-slate-600 mb-1">NDR Reason Code</label>
            <select
              value={reasonCode}
              onChange={(e) => setReasonCode(e.target.value)}
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-600"
            >
              <option value="unreachable">CUSTOMER_NOT_REACHABLE (unreachable)</option>
              <option value="wrong_address">ADDRESS_ISSUE (wrong_address)</option>
              <option value="cod_not_ready">COD_NOT_READY (cod_not_ready)</option>
              <option value="refused">CUSTOMER_REFUSED (refused)</option>
              <option value="future_delivery">FUTURE_DELIVERY_REQUESTED</option>
            </select>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">Language</label>
              <select
                value={language}
                onChange={(e) => setLanguage(e.target.value)}
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-600"
              >
                <option value="en">English (en)</option>
                <option value="hinglish">Hinglish</option>
                <option value="hi">Hindi (hi)</option>
                <option value="ta">Tamil (ta)</option>
              </select>
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">Customer Name</label>
              <input
                value={customerName}
                onChange={(e) => setCustomerName(e.target.value)}
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-600"
                required
              />
            </div>
          </div>

          <div>
            <label className="block text-xs font-medium text-slate-600 mb-1">
              TMS API Key <span className="text-slate-400">(optional if server default set)</span>
            </label>
            <input
              value={tmsApiKey}
              onChange={(e) => setTmsApiKey(e.target.value)}
              placeholder="tms_..."
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-emerald-600"
            />
          </div>

          <button
            type="submit"
            disabled={loading}
            className="w-full rounded-lg bg-[#075e54] hover:bg-[#064e46] disabled:opacity-60 text-white font-medium py-2.5 text-sm transition"
          >
            {loading ? 'Creating Sandbox NDR...' : 'Start WhatsApp Chat'}
          </button>
        </form>
      </div>
    </div>
  );
}

export default function ChatPage() {
  const { id } = useParams<{ id: string }>();
  const [chat, setChat] = useState<ChatState | null>(null);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!id) return;
    let cancelled = false;

    async function load() {
      try {
        const data = await api.getChat(id!);
        if (!cancelled) {
          setChat(data);
          setError(null);
        }
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Unable to load chat');
      }
    }

    load();
    const timer = setInterval(load, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [id]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [chat?.messages.length]);

  if (!id) return <SandboxLauncher />;

  async function sendText(text: string) {
    const trimmed = text.trim();
    if (!trimmed || sending || !id) return;
    setSending(true);
    setInput('');
    try {
      await api.sendCustomerMessage(id, trimmed);
      const updated = await api.getChat(id);
      setChat(updated);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to send message');
    } finally {
      setSending(false);
    }
  }

  const badge = chat ? statusBadge(chat) : null;

  return (
    <div className="min-h-screen bg-slate-200 flex items-center justify-center p-0 sm:p-4">
      <div className="w-full max-w-2xl h-screen sm:h-[90vh] flex flex-col bg-white sm:rounded-2xl shadow-xl overflow-hidden border border-slate-300">
        {/* WhatsApp Header */}
        <header className="bg-[#075e54] text-white px-4 py-3 flex items-center justify-between shrink-0">
          <div className="flex items-center gap-3 min-w-0">
            <Link to="/ops" className="p-1.5 rounded-full hover:bg-white/10" title="Back to Ops Console">
              <ArrowLeft className="h-5 w-5" />
            </Link>
            <div className="h-9 w-9 rounded-full bg-[#128c7e] flex items-center justify-center shrink-0">
              <Package className="h-4 w-4" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="font-semibold text-sm truncate">
                  {chat ? chat.brand : 'Dellivery Support'}
                </h1>
                {badge && (
                  <span className={`text-[10px] px-2 py-0.5 rounded-full border ${badge.cls} whitespace-nowrap`}>
                    {badge.label}
                  </span>
                )}
              </div>
              {chat && (
                <p className="text-[11px] text-emerald-100 truncate">
                  {chat.awb} · COD ₹{chat.cod_amount} · Attempt #{chat.attempt_no} · {chat.current_city} {chat.current_pincode}
                </p>
              )}
            </div>
          </div>
          <Link
            to="/chat"
            className="text-xs bg-white/15 hover:bg-white/25 px-2.5 py-1 rounded-md whitespace-nowrap"
          >
            New Chat
          </Link>
        </header>

        {error && (
          <div className="bg-red-50 border-b border-red-200 px-4 py-2 text-xs text-red-700">{error}</div>
        )}

        {/* Messages Area */}
        <div className="flex-1 overflow-y-auto wa-bg px-4 py-4 space-y-2.5">
          {chat?.messages.map((m) => {
            const isCustomer = m.sender === 'customer';
            const isOps = m.sender === 'ops';
            const urls = extractUrls(m.text);

            return (
              <div key={m.id} className={`flex ${isCustomer ? 'justify-end' : 'justify-start'}`}>
                <div
                  className={`max-w-[82%] rounded-xl px-3.5 py-2 shadow-sm text-sm leading-relaxed whitespace-pre-wrap ${
                    isCustomer
                      ? 'bg-[#d9fdd3] text-slate-900 rounded-tr-sm'
                      : 'bg-white text-slate-900 rounded-tl-sm border border-slate-100'
                  }`}
                >
                  {isOps && (
                    <div className="inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-amber-700 bg-amber-100 px-1.5 py-0.5 rounded mb-1">
                      <UserCheck className="h-3 w-3" />
                      Human Ops
                    </div>
                  )}
                  <p>{m.text}</p>
                  {urls.map((u) => (
                    <a
                      key={u}
                      href={u}
                      target="_blank"
                      rel="noreferrer"
                      className="mt-2 flex items-center justify-between gap-2 rounded-lg bg-emerald-50 border border-emerald-200 px-3 py-2 text-xs font-medium text-emerald-800 hover:bg-emerald-100"
                    >
                      <span className="inline-flex items-center gap-1.5 truncate">
                        <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-600" />
                        <span className="truncate">{u}</span>
                      </span>
                      <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                    </a>
                  ))}
                  {m.created_at && (
                    <div className="text-[10px] text-slate-400 text-right mt-1">
                      {new Date(m.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                    </div>
                  )}
                </div>
              </div>
            );
          })}
          {chat?.payment_link && !chat.messages.some((m) => m.text.includes(chat.payment_link!)) && (
            <div className="flex justify-start">
              <a
                href={chat.payment_link}
                target="_blank"
                rel="noreferrer"
                className="flex items-center gap-2 rounded-xl bg-white border border-emerald-300 px-4 py-2.5 text-xs font-medium text-emerald-800 shadow-sm hover:bg-emerald-50"
              >
                <ShieldCheck className="h-4 w-4 text-emerald-600" />
                Complete Prepaid Payment
                <ExternalLink className="h-3.5 w-3.5" />
              </a>
            </div>
          )}
          <div ref={endRef} />
        </div>

        {/* Quick-action chips */}
        <div className="bg-[#f0f2f5] px-3 pt-2 flex gap-1.5 overflow-x-auto shrink-0">
          {QUICK_CHIPS.map((chip) => (
            <button
              key={chip}
              type="button"
              disabled={sending}
              onClick={() => sendText(chip)}
              className="text-xs bg-white hover:bg-emerald-50 border border-slate-200 text-slate-700 rounded-full px-3 py-1 whitespace-nowrap transition disabled:opacity-50"
            >
              {chip}
            </button>
          ))}
        </div>

        {/* Composer */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            sendText(input);
          }}
          className="bg-[#f0f2f5] px-3 py-2.5 flex items-center gap-2 shrink-0"
        >
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder={sending ? 'Sending...' : 'Type a message...'}
            className="flex-1 rounded-full bg-white border border-slate-200 px-4 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-600"
          />
          <button
            type="submit"
            disabled={sending || !input.trim()}
            className="h-10 w-10 rounded-full bg-[#075e54] hover:bg-[#064e46] disabled:opacity-50 text-white flex items-center justify-center shrink-0"
            aria-label="Send"
          >
            <Send className="h-4 w-4" />
          </button>
        </form>
      </div>
    </div>
  );
}
