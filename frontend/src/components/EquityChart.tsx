import { useEffect, useMemo, useState } from "react";
import {
  LineChart,
  Line,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  CartesianGrid,
  ReferenceLine,
} from "recharts";
import { fetchMetrics } from "../lib/api";

interface Point {
  date: string;
  equity: number;
}

export default function EquityChart() {
  const [data, setData] = useState<Point[]>([]);

  useEffect(() => {
    const load = () => {
      fetchMetrics()
        .then((m) => setData(m.history ?? []))
        .catch(() => {});
    };
    load();
    const id = setInterval(load, 30000);
    return () => clearInterval(id);
  }, []);

  const { yDomain, span, startEquity } = useMemo(() => {
    if (data.length === 0) {
      return { yDomain: ["auto", "auto"] as [string, string], span: 0, startEquity: null as number | null };
    }
    let min = data[0].equity;
    let max = data[0].equity;
    for (const p of data) {
      if (p.equity < min) min = p.equity;
      if (p.equity > max) max = p.equity;
    }
    const rawSpan = max - min;
    // Pad by 20% of the range (or at least 0.15% of equity when flat) so small moves are clearly visible
    const pad = Math.max(rawSpan * 0.2, max * 0.0015, 25);
    return {
      yDomain: [Math.floor(min - pad), Math.ceil(max + pad)] as [number, number],
      span: rawSpan + 2 * pad,
      startEquity: data[0].equity,
    };
  }, [data]);

  const formatYAxis = (v: number) => {
    if (span < 5000) {
      return `$${Math.round(v).toLocaleString()}`;
    }
    return `$${(v / 1000).toFixed(1)}k`;
  };

  return (
    <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-bg-card)] p-5">
      <h2 className="mb-4 text-lg font-semibold">Equity Curve</h2>
      {data.length === 0 ? (
        <p className="py-12 text-center text-[var(--color-text-muted)]">No live equity data yet. Run a bot cycle to record account equity.</p>
      ) : (
        <ResponsiveContainer width="100%" height={240}>
          <LineChart data={data} margin={{ top: 6, right: 12, bottom: 0, left: 4 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#334155" />
            <XAxis
              dataKey="date"
              tick={{ fill: "#94a3b8", fontSize: 11 }}
              tickLine={false}
              minTickGap={30}
            />
            <YAxis
              domain={yDomain}
              width={72}
              tick={{ fill: "#94a3b8", fontSize: 11 }}
              tickLine={false}
              tickFormatter={formatYAxis}
            />
            {startEquity !== null && (
              <ReferenceLine y={startEquity} stroke="#475569" strokeDasharray="4 4" />
            )}
            <Tooltip
              contentStyle={{ backgroundColor: "#1e293b", border: "1px solid #334155", borderRadius: 8 }}
              labelStyle={{ color: "#94a3b8" }}
              formatter={(value) => [`$${Number(value).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`, "Equity"]}
            />
            <Line type="monotone" dataKey="equity" stroke="#38bdf8" strokeWidth={2} dot={false} />
          </LineChart>
        </ResponsiveContainer>
      )}
    </div>
  );
}
