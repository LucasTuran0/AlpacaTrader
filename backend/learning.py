import random

from sqlalchemy.orm import Session

from .models import BanditState


class EpsilonGreedyBandit:
    def __init__(self, db: Session, epsilon: float = 0.2):
        self.db = db
        self.epsilon = epsilon
        # Default arms tuned for 5-minute intraday momentum (lower churn than 1m scalping)
        self.arms = [
            {"fast": 12, "slow": 36, "vol_target": 0.20, "threshold": 0.0025},  # 1h / 3h EMA momentum
            {"fast": 20, "slow": 60, "vol_target": 0.15, "threshold": 0.0030},  # Standard swing-intraday
            {"fast": 30, "slow": 90, "vol_target": 0.15, "threshold": 0.0035},  # Patient trend-following
            {"fast": 10, "slow": 30, "vol_target": 0.25, "threshold": 0.0020},  # Active momentum
        ]
        self._load_arms_from_db()

    def _load_arms_from_db(self):
        """Loads all parameter keys from BanditState and adds them to possible arms."""
        states = self.db.query(BanditState).all()
        for s in states:
            try:
                parts = s.param_key.split("_")
                arm = {"fast": int(parts[0]), "slow": int(parts[1]), "vol_target": float(parts[2])}
                if len(parts) >= 6:
                    arm["sl_pct"] = float(parts[3])
                    arm["tp_pct"] = float(parts[4])
                    arm["threshold"] = float(parts[5])
                if arm not in self.arms:
                    self.arms.append(arm)
            except (ValueError, IndexError):
                continue

    def set_arms(self, arms_list: list[dict]):
        """Injects a massive set of arms for deep optimization."""
        self.arms = arms_list

    def _get_arm_key(self, params: dict) -> str:
        base = f"{params['fast']}_{params['slow']}_{params['vol_target']}"
        if 'sl_pct' in params or 'tp_pct' in params or 'threshold' in params:
            base += f"_{params.get('sl_pct', 0.02)}_{params.get('tp_pct', 0.05)}_{params.get('threshold', 0.0005)}"
        return base

    def get_best_arm(self) -> dict:
        # 1. Query DB for all arm stats
        states = self.db.query(BanditState).all()
        state_map = {s.param_key: s for s in states}
        
        best_arm = self.arms[1] # Default to standard
        best_reward = -float('inf')
        
        for arm in self.arms:
            key = self._get_arm_key(arm)
            if key in state_map:
                avg = state_map[key].avg_reward
                if avg > best_reward:
                    best_reward = avg
                    best_arm = arm
            else:
                # If arm never tried, treat as neutral (0.0) or optimistic
                if 0.0 > best_reward:
                    best_reward = 0.0
                    best_arm = arm
                    
        return best_arm

    def choose_arm(self) -> dict:
        """Selects parameters using Epsilon-Greedy strategy."""
        if random.random() < self.epsilon:
            # Explore: Random arm
            return random.choice(self.arms)
        else:
            # Exploit: Best historical arm
            return self.get_best_arm()

    def get_state(self) -> list:
        """Returns all BanditState records."""
        return self.db.query(BanditState).all()

    def update_arm(self, params: dict, reward: float):
        """Updates the running stats for the chosen arm."""
        if params not in self.arms:
            self.arms.append(params)
        key = self._get_arm_key(params)
        
        state = self.db.query(BanditState).filter(BanditState.param_key == key).first()
        if not state:
            state = BanditState(param_key=key, trials=0, total_reward=0.0, avg_reward=0.0)
            self.db.add(state)
        
        state.trials += 1
        state.total_reward += reward
        state.avg_reward = state.total_reward / state.trials
        
        self.db.commit()
