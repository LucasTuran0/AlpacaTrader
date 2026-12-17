from datetime import datetime, timezone

from sqlalchemy.orm import Session

from backend.models import Decision, Order


class LoggingService:
    def __init__(self, db: Session):
        self.db = db

    def log_decision(
        self,
        run_id: str,
        params_used: dict,
        signals: dict,
        targets: dict,
        orders: list,
        reasoning: str = ""
    ):
        # Create Decision Record
        decision = Decision(
            run_id=run_id,
            params_used=params_used,
            signals=signals,
            targets=targets,
            reasoning=reasoning
        )
        self.db.add(decision)

        # Create Order Records
        for o in orders:
            order_rec = Order(
                run_id=run_id,
                symbol=o['symbol'],
                qty=float(o['qty']),
                side=o['side'],
                status="planned", # Initial status
                timestamp=datetime.now(timezone.utc)
            )
            self.db.add(order_rec)
            
        self.db.commit()
        return decision.id

    def update_order_status(self, run_id: str, symbol: str, status: str, alpaca_id: str = None):
        # Match the planned row for this run/symbol first
        order = self.db.query(Order).filter(
            Order.run_id == run_id, 
            Order.symbol == symbol
        ).order_by(Order.id.desc()).first()
        
        if order:
            order.status = status
            if alpaca_id:
                order.alpaca_id = alpaca_id
            self.db.commit()
        return order

    def get_recent_runs(self, limit: int = 10):
        return self.db.query(Decision).order_by(Decision.timestamp.desc()).limit(limit).all()
