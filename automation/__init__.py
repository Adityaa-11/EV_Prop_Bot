"""Deterministic paper-trading automation."""

from .paper import (
    PaperPolicy,
    build_paper_entries,
    compute_paper_capacity,
    player_names_from_entries,
)
from .delivery import deliver_paper_entry, deliver_ops_alert, deliver_live_status, format_paper_slip
from .settlement import (
    TIMEOUT_VOID_PROVENANCES,
    evaluate_leg,
    settle_mlb_entries,
    settle_open_entries,
    void_stale_open_entries,
)
from .scheduler import PaperScheduler
from .ops_health import (
    dry_spell_should_alert,
    platform_play_counts,
    should_send_alert,
)
from .tennis_both_overs import (
    TennisBothOversPolicy,
    build_tennis_both_overs_entries,
)

__all__ = [
    "PaperPolicy",
    "PaperScheduler",
    "TennisBothOversPolicy",
    "build_paper_entries",
    "build_tennis_both_overs_entries",
    "compute_paper_capacity",
    "player_names_from_entries",
    "deliver_paper_entry",
    "deliver_ops_alert",
    "deliver_live_status",
    "format_paper_slip",
    "TIMEOUT_VOID_PROVENANCES",
    "evaluate_leg",
    "settle_mlb_entries",
    "settle_open_entries",
    "void_stale_open_entries",
    "dry_spell_should_alert",
    "platform_play_counts",
    "should_send_alert",
]
