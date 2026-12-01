from collections import Counter
from dataclasses import replace

from ..kit_check.kit import evaluate as evaluate_kit
from ..kit_check.kit import window_valid
from ..model import ContractError
from .contracts import PICKUP_CANNOT_HOLD, PickupPlan, max_lead_days, plan_item, tick_seconds


def build_plans(snapshot, request):
    """Resolve one pickup plan per lot visible to this request."""
    horizon = max_lead_days(snapshot.policy)
    tick = tick_seconds(snapshot.policy)
    return {key: plan_item(row, request.at, horizon, tick) for key, row in snapshot.rows.items()}


def recheck_at_pickup(row, request, plan, rules):
    """Re-run every time-bound gate against the effective pickup instant.

    Static gates (prohibited parts, required components, pairings, labels and
    piece caps) were already evaluated at order time; here the seed bag
    re-inspection and every component deadline are anchored on the pickup day.
    """
    pickup_request = replace(request, at=plan.pickup_at)
    deadline = window_valid(row, plan.pickup_at)
    if deadline:
        return deadline
    try:
        return evaluate_kit(row, pickup_request, rules, check_windows=False)
    except ContractError:
        return 'INVALID_ELIGIBILITY_DATA'


def settle(snapshot, request, visible, rules):
    """Combine opening-day scheduling with pickup-day re-inspection.

    Returns ``(settled_plans, plans, pending_counts, refusal_counts)``. Lots
    without an opening day stay pending and are never silently treated as
    collectable; lots that cannot hold until their opening are refused for
    re-scheduling.
    """
    plans = build_plans(snapshot, request)
    pending, refusals = Counter(), Counter()
    settled = {}
    for key in visible:
        plan = plans[key]
        if plan.state == 'pending':
            pending[plan.reason] += 1
            continue
        reason = recheck_at_pickup(snapshot.rows[key], request, plan, rules)
        if reason is None:
            settled[key] = plan
        else:
            plan = PickupPlan(plan.key, 'refused', PICKUP_CANNOT_HOLD, plan.order_day,
                              plan.pickup_day, plan.pickup_at, plan.postponed_days,
                              plan.slots_open, plan.slots_disabled, plan.slots_seen)
            plans[key] = plan
            refusals[PICKUP_CANNOT_HOLD] += 1
            refusals[f'{PICKUP_CANNOT_HOLD}:{reason}'] += 1
    return settled, plans, dict(sorted(pending.items())), dict(sorted(refusals.items()))
