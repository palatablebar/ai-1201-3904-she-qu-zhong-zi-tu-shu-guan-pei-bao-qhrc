from dataclasses import dataclass

from ..model import integer, mapping, sequence


# The item has no opening-day calendar published: it may only stay pending.
PENDING_UNSCHEDULED = 'PICKUP_UNSCHEDULED'
# A calendar exists but every opening is disabled or outside the booking horizon.
PENDING_NO_OPEN_SLOT = 'NO_OPEN_SLOT'
# The item cannot survive until its next opening day and must be re-scheduled.
PICKUP_CANNOT_HOLD = 'CANNOT_HOLD_UNTIL_PICKUP'

DAY_SECONDS = 86400
DEFAULT_MAX_LEAD_DAYS = 30
DEFAULT_TICK_SECONDS = DAY_SECONDS


@dataclass(frozen=True)
class PickupPlan:
    key: str
    state: str                      # ready | pending | refused
    reason: str = ''
    order_day: int = 0
    pickup_day: int | None = None
    pickup_at: int | None = None
    postponed_days: int = 0
    slots_open: int = 0
    slots_disabled: int = 0
    slots_seen: int = 0

    def report(self):
        body = {'key': self.key, 'state': self.state, 'order_day': self.order_day,
                'slots_seen': self.slots_seen, 'slots_open': self.slots_open,
                'slots_disabled': self.slots_disabled}
        if self.reason:
            body['reason'] = self.reason
        if self.pickup_day is not None:
            body['pickup_day'] = self.pickup_day
            body['pickup_at'] = self.pickup_at
            body['postponed_days'] = self.postponed_days
        return body


def max_lead_days(policy):
    operation = mapping(policy.get('operation', {}), 'operation')
    return integer(operation.get('pickup_max_lead_days', DEFAULT_MAX_LEAD_DAYS),
                   'pickup horizon days', 1, 365)


def tick_seconds(policy):
    """Seconds represented by one opening-day index on this deployment's clock."""
    operation = mapping(policy.get('operation', {}), 'operation')
    return integer(operation.get('pickup_day_seconds', DEFAULT_TICK_SECONDS),
                   'pickup day seconds', 1, DAY_SECONDS)


def parse_slots(raw):
    """Return (open_days, disabled_count, total_seen) for a pickup_calendar."""
    open_days, disabled, seen = [], 0, 0
    for value in sequence(raw or [], 'pickup calendar', 60):
        slot = mapping(value, 'opening slot')
        day = integer(slot.get('day'), 'opening day', 0, 2**31 - 1)
        seen += 1
        if slot.get('disabled') is True:
            disabled += 1
            continue
        open_days.append(day)
    return sorted(set(open_days)), disabled, seen


def plan_item(row, order_at, horizon_days, tick_seconds=DEFAULT_TICK_SECONDS):
    """Resolve the effective pickup instant for one lot.

    Open days before the order day are over and cannot be booked. The first
    open day at or after the order day wins; disabled days are closure days and
    simply postpone the pickup to the following opening. Calendar ``day`` values
    are whole-day indices; ``pickup_day_seconds`` maps one index to the clock
    scale of the deployment, so the pickup instant is the order instant plus
    the postponement expressed in that scale.
    """
    key = row['key']
    order_day = order_at // tick_seconds
    calendar = row['attributes'].get('pickup_calendar')
    if not calendar:
        return PickupPlan(key, 'pending', PENDING_UNSCHEDULED, order_day)
    open_days, disabled, seen = parse_slots(calendar)
    reachable = [day for day in open_days if order_day <= day < order_day + horizon_days]
    if not reachable:
        return PickupPlan(key, 'pending', PENDING_NO_OPEN_SLOT, order_day,
                          slots_open=len(open_days), slots_disabled=disabled, slots_seen=seen)
    pickup_day = reachable[0]
    postponed = pickup_day - order_day
    return PickupPlan(key, 'ready', order_day=order_day, pickup_day=pickup_day,
                      pickup_at=order_at + postponed * tick_seconds, postponed_days=postponed,
                      slots_open=len(open_days), slots_disabled=disabled, slots_seen=seen)
