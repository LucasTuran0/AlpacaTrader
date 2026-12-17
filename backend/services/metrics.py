from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models import DailyEquity, Decision


class MetricsService:
    def __init__(self, db: Session):
        self.db = db

    def record_daily_equity(self, equity: float):
        live_q = self.db.query(DailyEquity).filter(DailyEquity.source == "live")
        high_water_mark = live_q.with_entities(func.max(DailyEquity.equity)).scalar() or equity
        high_water_mark = max(high_water_mark, equity)
        drawdown_pct = 0.0
        if high_water_mark > 0:
            drawdown_pct = (high_water_mark - equity) / high_water_mark * 100

        rec = DailyEquity(
            equity=equity,
            drawdown_pct=drawdown_pct,
            source="live"
        )
        self.db.add(rec)
        self.db.commit()

    def get_metrics(self, max_points: int = 250):
        # 1. Total live runs (exclude backtest sim_ rows)
        total_runs = (
            self.db.query(Decision)
            .filter(~Decision.run_id.like("sim_%"))
            .count()
        )

        # 2. Equity Curve — lightweight column query (live Alpaca rows only)
        rows = (
            self.db.query(DailyEquity.date, DailyEquity.equity)
            .filter(DailyEquity.source == "live")
            .order_by(DailyEquity.date.asc())
            .all()
        )
        if not rows:
            return {
                "total_runs": total_runs,
                "current_equity": 0.0,
                "max_drawdown_pct": 0.0,
                "history": [],
            }

        current_equity = float(rows[-1][1])

        # Exact max drawdown across all recorded points
        high_water_mark = -1.0
        max_drawdown = 0.0
        for _, eq in rows:
            if eq > high_water_mark:
                high_water_mark = eq
            if high_water_mark > 0:
                dd = (high_water_mark - eq) / high_water_mark
                if dd > max_drawdown:
                    max_drawdown = dd

        # Downsample chart payload to at most max_points while always preserving endpoints
        n = len(rows)
        if max_points > 2 and n > max_points:
            step = (n - 1) / (max_points - 1)
            indices = sorted({int(round(i * step)) for i in range(max_points)})
            sampled = [rows[idx] for idx in indices]
        else:
            sampled = rows

        return {
            "total_runs": total_runs,
            "current_equity": current_equity,
            "max_drawdown_pct": max_drawdown * 100,
            "history": [
                {"date": dt.strftime("%Y-%m-%d %H:%M"), "equity": round(float(eq), 2)}
                for dt, eq in sampled
            ],
        }
