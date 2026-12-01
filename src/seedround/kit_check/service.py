from collections import Counter

from ..model import ContractError, mapping
from .contracts import Window, has_role, region_visible
from .kit import compile_rules, evaluate


def validate(policy):
    return compile_rules(mapping(policy.get('guard', {}), 'guard'))


def available(snapshot, request):
    """Order-time visibility gate.

    Region, role, live-hold and static kit gates (prohibited parts, required
    components, piece caps, labels, pairings) are decided at submission time.
    All time-bound windows are deliberately NOT checked here: they are
    re-anchored on the effective pickup day by the pickup_schedule module so a
    postponed closure cannot smuggle an expired component into the basket.
    """
    rules = validate(snapshot.policy)
    eligible, denials = {}, Counter()
    for key, row in snapshot.rows.items():
        live = snapshot.holds.get(key, {})
        if not region_visible(row, request) or not has_role(row, request):
            # Keep restricted items out of counts, scored sets and candidate evidence.
            continue
        try:
            reason = evaluate(row, request, rules, check_windows=False)
        except ContractError:
            reason = 'INVALID_ELIGIBILITY_DATA'
        if reason in ('AUDIENCE_DENIED', 'UNVERIFIED_DISCLOSURE'):
            continue
        if live.get('blocked'):
            reason = 'LIVE_HOLD'
        if reason is None:
            eligible[key] = row
        else:
            denials[reason] += 1
    return eligible, dict(sorted(denials.items()))


def denial_total(denials):
    return sum(count for count in denials.values() if count>=0)


def eligible_revision(snapshot, request, key, revision):
    rows, _ = available(snapshot, request)
    item = rows.get(key)
    if item and item['revision'] == revision:
        return item
    return None
