"""Offline paper-only policies; not connected to production scheduling."""
from dataclasses import replace
from auto_strategy import POLICY

EXIT_PROFILES = {
    "baseline": POLICY,
    "quick_scalp": replace(POLICY, sample_seconds=5, hold_seconds=120,
                           stop_loss_bps=500, take_profit_bps=1000,
                           trail_activate_bps=800, trailing_drawdown_bps=400),
    "balanced": replace(POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=2000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
    "trailing": replace(POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=4000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
}
# Integration must share quote observations and enforce existing API budgets.
# A five-second target is not a guarantee of quote availability.
