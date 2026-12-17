const BASE = import.meta.env.VITE_BACKEND_URL ?? "/api";
const TOKEN_STORAGE_KEY = "alpacatrader_api_token";

type AuthListener = () => void;
const authListeners = new Set<AuthListener>();

export function getStoredToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setStoredToken(token: string): void {
  try {
    localStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
  } catch {
    // ignore storage errors in restricted environments
  }
}

export function clearStoredToken(): void {
  try {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // ignore
  }
}

export function onAuthRequired(listener: AuthListener): () => void {
  authListeners.add(listener);
  return () => authListeners.delete(listener);
}

function notifyAuthRequired(): void {
  for (const listener of authListeners) {
    listener();
  }
}

async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = getStoredToken();
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const res = await fetch(`${BASE}${path}`, { ...init, headers });
  if (res.status === 401) {
    notifyAuthRequired();
    throw new Error("Unauthorized (401)");
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = `${detail}: ${body.detail}`;
    } catch {
      // keep status text
    }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export async function fetchAuthStatus(): Promise<{ auth_required: boolean }> {
  const res = await fetch(`${BASE}/auth/status`);
  if (!res.ok) {
    return { auth_required: false };
  }
  return res.json();
}

export async function verifyAuthToken(token: string): Promise<boolean> {
  const res = await fetch(`${BASE}/auth/verify`, {
    headers: { Authorization: `Bearer ${token.trim()}` },
  });
  return res.ok;
}

export interface AccountInfo {
  equity: number;
  buying_power: number;
}

export interface Metrics {
  total_runs: number;
  current_equity: number;
  max_drawdown_pct: number;
  history: { date: string; equity: number }[];
}

export interface BanditArm {
  param_key: string;
  trials: number;
  total_reward: number;
  avg_reward: number;
}

export interface TradeHistoryItem {
  symbol: string;
  side: string;
  qty: number;
  entry_price: number | null;
  status: string;
  timestamp: string | null;
  run_id: string;
  params_used: Record<string, number> | null;
  reward: number | null;
}

export interface BotRunResult {
  run_id: string | null;
  status: string;
  reason?: string;
  params?: Record<string, number>;
  orders_count?: number;
}

export async function fetchAccount(): Promise<AccountInfo> {
  return apiFetch<AccountInfo>("/account");
}

export async function fetchMetrics(): Promise<Metrics> {
  return apiFetch<Metrics>("/bot/metrics");
}

export async function fetchBanditStats(): Promise<BanditArm[]> {
  return apiFetch<BanditArm[]>("/bot/bandit_stats");
}

export async function fetchTradeHistory(limit = 50): Promise<TradeHistoryItem[]> {
  return apiFetch<TradeHistoryItem[]>(`/bot/trade_history?limit=${limit}`);
}

export async function runBot(dryRun: boolean): Promise<BotRunResult> {
  return apiFetch<BotRunResult>("/bot/run_once", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ dry_run: dryRun }),
  });
}

export async function triggerBacktest(): Promise<{ status: string }> {
  return apiFetch<{ status: string }>("/bot/backtest", { method: "POST" });
}

export interface RiskStatus {
  vix: number | null;
  auto_regime: string;
  active_regime: string;
  override_active: boolean;
  trading_blocked: boolean;
  block_reason: string | null;
}

export async function fetchRiskStatus(): Promise<RiskStatus> {
  return apiFetch<RiskStatus>("/bot/risk_status");
}

export async function setRiskOverride(mode: string | null): Promise<{ risk_override: string | null }> {
  return apiFetch<{ risk_override: string | null }>("/bot/risk_override", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
}

export async function forceLiquidate(): Promise<{ status: string }> {
  return apiFetch<{ status: string }>("/bot/force_liquidate", { method: "POST" });
}
