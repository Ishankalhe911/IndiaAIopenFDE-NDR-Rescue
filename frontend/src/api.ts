export interface ChatMessage {
  id: number;
  sender: 'ai' | 'customer' | 'ops' | 'system';
  text: string;
  masked_text?: string;
  intent?: string | null;
  created_at: string | null;
}

export interface ChatState {
  conversation_id: string;
  awb: string;
  brand: string;
  reason_code: string;
  attempt_no: number;
  cod_amount: number;
  payment_mode: string;
  items: { sku?: string; name?: string; qty?: number }[];
  orig_city: string;
  current_city: string;
  current_pincode: string;
  status: string;
  outcome_action: string | null;
  tms_status: string;
  ndr_status: string;
  payment_link: string | null;
  human_takeover: boolean;
  language: string;
  messages: ChatMessage[];
}

export interface OpsMetrics {
  total_conversations: number;
  active_count: number;
  resolved_count: number;
  rescued_count: number;
  rescued_rate_pct: number;
  rto_count: number;
  opt_out_count: number;
  needs_human_count: number;
  human_takeover_count: number;
  median_ttr_seconds: number;
  total_cost_inr: number;
  avg_cost_per_rescued_inr: number;
  cost_cap_inr: number;
}

export interface OpsConversationRow {
  conversation_id: string;
  awb: string;
  brand: string;
  customer_masked_label: string;
  reason_code: string;
  attempt_no: number;
  cod_amount: number;
  payment_mode: string;
  language: string;
  status: string;
  outcome_action: string | null;
  rescued: boolean;
  tms_status: string;
  ndr_status: string;
  needs_human: boolean;
  human_takeover: boolean;
  escalation_reason: string | null;
  est_cost_inr: number;
  updated_at: string | null;
}

export interface TimelineEventItem {
  id: number;
  event_type: string;
  detail: Record<string, unknown>;
  created_at: string | null;
}

export interface OpsConversationDetail {
  conversation_id: string;
  awb: string;
  language: string;
  status: string;
  outcome_action: string | null;
  rescued: boolean;
  needs_human: boolean;
  human_takeover: boolean;
  escalation_reason: string | null;
  total_tokens_in: number;
  total_tokens_out: number;
  est_cost_inr: number;
  first_contacted_at: string | null;
  reminder_sent_at: string | null;
  voice_call_triggered_at: string | null;
  resolved_at: string | null;
  shipment: {
    awb: string;
    brand: string;
    customer_masked_label: string;
    reason_code: string;
    courier_remark: string | null;
    attempt_no: number;
    payment_mode: string;
    cod_amount: number;
    items: { sku?: string; name?: string; qty?: number }[];
    orig_city: string;
    orig_pincode: string;
    current_city: string;
    current_pincode: string;
    tms_status: string;
    ndr_status: string;
    opted_out: boolean;
    payment_link: string | null;
    next_attempt: { date?: string; slot?: string } | null;
  };
  brand_policy: {
    display_name: string;
    tone: string;
    allowed_actions: string[];
    max_reattempt_days: number;
    ops_contact: string;
  };
  messages: ChatMessage[];
  timeline_events: TimelineEventItem[];
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (typeof data?.detail === 'string') message = data.detail;
      else if (data?.detail?.message) message = `${data.detail.code || ''}: ${data.detail.message}`;
    } catch {
      // keep status message
    }
    throw new Error(message);
  }
  return res.json() as Promise<T>;
}

export function formatIstTime(iso: string | null | undefined, withSeconds = false): string {
  if (!iso) return '';
  const hasTz = /[zZ]|[+-]\d{2}:?\d{2}$/.test(iso);
  const d = new Date(hasTz ? iso : `${iso}Z`);
  if (Number.isNaN(d.getTime())) return '';
  const formatted = d.toLocaleTimeString('en-IN', {
    timeZone: 'Asia/Kolkata',
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' } : {}),
    hour12: true,
  });
  return `${formatted} IST`;
}

export const api = {
  createSandboxChat: (body: {
    reason_code: string;
    language: string;
    customer_name: string;
    tms_api_key?: string;
  }) =>
    req<{ conversation_id: string; awb: string; chat_url: string; messages: { text: string }[] }>(
      '/api/chat/sandbox',
      { method: 'POST', body: JSON.stringify(body) },
    ),

  getChat: (id: string) => req<ChatState>(`/api/chat/${id}`),

  sendCustomerMessage: (id: string, text: string) =>
    req<{
      messages: { text: string }[];
      status: string;
      outcome_action: string | null;
      payment_link: string | null;
    }>(`/api/chat/${id}/messages`, { method: 'POST', body: JSON.stringify({ text }) }),

  getOpsMetrics: () => req<OpsMetrics>('/api/ops/metrics'),

  listOpsConversations: (params: Record<string, string>) => {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== '' && v !== 'all'),
    ).toString();
    return req<OpsConversationRow[]>(`/api/ops/conversations${qs ? `?${qs}` : ''}`);
  },

  getOpsDetail: (id: string) => req<OpsConversationDetail>(`/api/ops/conversations/${id}`),

  setTakeover: (id: string, takeover: boolean) =>
    req<{ conversation_id: string; human_takeover: boolean }>(`/api/ops/conversations/${id}/takeover`, {
      method: 'POST',
      body: JSON.stringify({ takeover }),
    }),

  sendOpsReply: (id: string, text: string) =>
    req<ChatMessage & { human_takeover: boolean }>(`/api/ops/conversations/${id}/reply`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),

  resolveOps: (id: string, body: Record<string, string>) =>
    req<{ status: string; outcome_action: string; rescued: boolean }>(
      `/api/ops/conversations/${id}/resolve`,
      { method: 'POST', body: JSON.stringify(body) },
    ),

  sweepReminders: (fast = false) =>
    req<{ reminders_sent: number; escalated: number; voice_calls_triggered: number }>(
      '/api/ops/sweep-reminders',
      {
        method: 'POST',
        body: JSON.stringify(fast ? { reminder_delay_seconds: 0, escalation_delay_seconds: 0 } : {}),
      },
    ),

  pollNow: (maxStart = 5) =>
    req<{ fetched: number; newly_ingested: number; conversations_started: number }>(
      `/api/ops/poll-now?max_start=${encodeURIComponent(String(maxStart))}`,
      { method: 'POST' },
    ),
};
