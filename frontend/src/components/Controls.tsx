import { useEffect, useState, type FormEvent } from "react";
import {
  Play,
  FlaskConical,
  Zap,
  OctagonX,
  ShieldOff,
  ShieldCheck,
  Lock,
  Unlock,
} from "lucide-react";
import {
  runBot,
  triggerBacktest,
  fetchRiskStatus,
  setRiskOverride,
  forceLiquidate,
  fetchAuthStatus,
  getStoredToken,
  setStoredToken,
  clearStoredToken,
  verifyAuthToken,
  onAuthRequired,
} from "../lib/api";

export default function Controls() {
  const [loading, setLoading] = useState<string | null>(null);
  const [lastResult, setLastResult] = useState<string>("");
  const [halted, setHalted] = useState<boolean>(false);
  const [activeRegime, setActiveRegime] = useState<string>("");

  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [unlocked, setUnlocked] = useState<boolean>(true);
  const [showUnlockForm, setShowUnlockForm] = useState<boolean>(false);
  const [tokenInput, setTokenInput] = useState<string>("");
  const [authError, setAuthError] = useState<string>("");
  const [verifying, setVerifying] = useState<boolean>(false);

  const refreshRisk = async () => {
    try {
      const s = await fetchRiskStatus();
      setHalted(s.override_active && s.active_regime === "CRISIS");
      setActiveRegime(s.active_regime);
    } catch {
      // ignore — backend may be momentarily unavailable
    }
  };

  useEffect(() => {
    refreshRisk();
    const id = setInterval(refreshRisk, 5000);
    return () => clearInterval(id);
  }, []);

  useEffect(() => {
    let mounted = true;
    const checkAuth = async () => {
      try {
        const status = await fetchAuthStatus();
        if (!mounted) return;
        setAuthRequired(status.auth_required);
        if (!status.auth_required) {
          setUnlocked(true);
          return;
        }
        const existing = getStoredToken();
        if (existing && (await verifyAuthToken(existing))) {
          if (mounted) setUnlocked(true);
        } else {
          if (mounted) setUnlocked(false);
        }
      } catch {
        // leave default until backend responds
      }
    };
    checkAuth();
    const unsub = onAuthRequired(() => {
      setAuthRequired(true);
      setUnlocked(false);
      setShowUnlockForm(true);
    });
    return () => {
      mounted = false;
      unsub();
    };
  }, []);

  const handleUnlock = async (e: FormEvent) => {
    e.preventDefault();
    if (!tokenInput.trim()) return;
    setVerifying(true);
    setAuthError("");
    try {
      const ok = await verifyAuthToken(tokenInput);
      if (ok) {
        setStoredToken(tokenInput);
        setTokenInput("");
        setUnlocked(true);
        setShowUnlockForm(false);
      } else {
        setAuthError("Invalid admin token.");
      }
    } catch {
      setAuthError("Could not reach backend to verify token.");
    } finally {
      setVerifying(false);
    }
  };

  const handleLock = () => {
    clearStoredToken();
    setUnlocked(false);
    setShowUnlockForm(false);
  };

  const handle = async (action: string, fn: () => Promise<unknown>) => {
    setLoading(action);
    setLastResult("");
    try {
      const result = await fn();
      setLastResult(`${action}: ${JSON.stringify(result)}`);
    } catch (e) {
      setLastResult(`${action} failed: ${e}`);
    } finally {
      setLoading(null);
    }
  };

  const handleToggleHalt = async () => {
    const next = halted ? null : "CRISIS";
    await handle(halted ? "Resume Trading" : "Halt Trading", () => setRiskOverride(next));
    refreshRisk();
  };

  const handleLiquidate = async () => {
    const ok = window.confirm(
      "Close ALL open positions immediately?\n\nThis cannot be undone — every position will be market-sold at the current price."
    );
    if (!ok) return;
    await handle("Force Liquidate", () => forceLiquidate());
  };

  const actionsLocked = authRequired && !unlocked;
  const lockedTitle = "Read-only demo mode — click Admin Unlock to run trading actions";

  const btn =
    "flex items-center gap-2 rounded-lg px-4 py-2.5 text-sm font-medium transition-colors disabled:opacity-50";

  return (
    <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-bg-card)] p-5">
      <div className="mb-4 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h2 className="text-lg font-semibold">Controls</h2>
          {actionsLocked && (
            <span className="rounded-full bg-slate-800 px-2.5 py-0.5 text-xs font-medium text-slate-300">
              Demo (Read-Only)
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {activeRegime && (
            <span
              className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${
                halted
                  ? "bg-rose-900/40 text-rose-300"
                  : activeRegime === "SHIELD_ACTIVE"
                  ? "bg-amber-900/40 text-amber-300"
                  : "bg-emerald-900/40 text-emerald-300"
              }`}
            >
              {halted ? "HALTED" : activeRegime}
            </span>
          )}
          {authRequired && (
            <button
              type="button"
              onClick={unlocked ? handleLock : () => setShowUnlockForm((v) => !v)}
              className="flex items-center gap-1 rounded-md border border-[var(--color-border)] px-2.5 py-1 text-xs text-[var(--color-text-muted)] transition-colors hover:text-[var(--color-text)]"
              title={unlocked ? "Lock admin controls" : "Unlock admin controls with API_AUTH_TOKEN"}
            >
              {unlocked ? <Unlock size={13} /> : <Lock size={13} />}
              {unlocked ? "Lock" : "Admin Unlock"}
            </button>
          )}
        </div>
      </div>

      {showUnlockForm && actionsLocked && (
        <form
          onSubmit={handleUnlock}
          className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-[var(--color-border)] bg-[var(--color-bg-primary)] p-3"
        >
          <input
            type="password"
            value={tokenInput}
            onChange={(e) => setTokenInput(e.target.value)}
            placeholder="Enter admin token..."
            autoFocus
            className="min-w-0 flex-1 rounded border border-[var(--color-border)] bg-[var(--color-bg-card)] px-2.5 py-1.5 text-xs focus:border-sky-500 focus:outline-none"
          />
          <button
            type="submit"
            disabled={verifying || !tokenInput.trim()}
            className="rounded bg-sky-600 px-3 py-1.5 text-xs font-medium hover:bg-sky-500 disabled:opacity-50"
          >
            {verifying ? "Checking..." : "Unlock"}
          </button>
          {authError && <p className="w-full text-xs text-rose-400">{authError}</p>}
        </form>
      )}

      <div className="flex flex-wrap gap-3">
        <button
          className={`${btn} bg-sky-600 hover:bg-sky-500`}
          disabled={loading !== null || actionsLocked}
          onClick={() => handle("Dry Run", () => runBot(true))}
          title={actionsLocked ? lockedTitle : ""}
        >
          <Play size={16} /> Dry Run
        </button>
        <button
          className={`${btn} bg-emerald-600 hover:bg-emerald-500`}
          disabled={loading !== null || halted || actionsLocked}
          onClick={() => handle("Live Run", () => runBot(false))}
          title={
            actionsLocked
              ? lockedTitle
              : halted
              ? "Resume trading first to enable live runs"
              : ""
          }
        >
          <Zap size={16} /> Live Run
        </button>
        <button
          className={`${btn} bg-violet-600 hover:bg-violet-500`}
          disabled={loading !== null || actionsLocked}
          onClick={() => handle("Backtest", () => triggerBacktest())}
          title={actionsLocked ? lockedTitle : ""}
        >
          <FlaskConical size={16} /> Run Backtest
        </button>
        <button
          className={`${btn} ${
            halted
              ? "bg-emerald-700 hover:bg-emerald-600"
              : "bg-amber-600 hover:bg-amber-500"
          }`}
          disabled={loading !== null || actionsLocked}
          onClick={handleToggleHalt}
          title={
            actionsLocked
              ? lockedTitle
              : halted
              ? "Clear risk override and resume normal trading"
              : "Force CRISIS regime — blocks all new entries (existing positions stay open)"
          }
        >
          {halted ? <ShieldCheck size={16} /> : <ShieldOff size={16} />}
          {halted ? "Resume Trading" : "Halt Trading"}
        </button>
        <button
          className={`${btn} bg-rose-700 hover:bg-rose-600`}
          disabled={loading !== null || actionsLocked}
          onClick={handleLiquidate}
          title={actionsLocked ? lockedTitle : "Close all open positions immediately (irreversible)"}
        >
          <OctagonX size={16} /> Close All Positions
        </button>
      </div>
      {loading && (
        <p className="mt-3 text-xs text-[var(--color-text-muted)]">Running {loading}...</p>
      )}
      {lastResult && (
        <p className="mt-3 rounded bg-[var(--color-bg-primary)] p-2 font-mono text-xs">
          {lastResult}
        </p>
      )}
    </div>
  );
}
