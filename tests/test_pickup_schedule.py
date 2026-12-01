from dataclasses import replace

from seedround.kit_check.service import validate as compile_gate
from seedround.model import Request, record
from seedround.pickup_schedule.contracts import (
    PENDING_NO_OPEN_SLOT, PENDING_UNSCHEDULED, PICKUP_CANNOT_HOLD, plan_item)
from seedround.pickup_schedule.service import settle
from tests.fixture import Base, QUERY, REGISTRY, SAMPLE


def lot(key, *, ends=20000, components=None, calendar=None, starts=0):
    attributes = dict(SAMPLE['attributes'])
    # Default parts stay valid across every pickup instant used by these cases.
    attributes['components'] = components or [
        {'kind': 'base', 'quantity': 1, 'window': [0, 2**31]},
        {'kind': 'guide', 'quantity': 1, 'window': [0, 2**31]},
    ]
    row = record(SAMPLE) | {'key': key, 'starts': starts, 'ends': ends, 'attributes': attributes}
    if calendar is not None:
        row['attributes']['pickup_calendar'] = calendar
    else:
        row['attributes'].pop('pickup_calendar', None)
    return row


class TestPickupPlanning(Base):
    def setUp(self):
        super().setUp()
        self.request = Request.parse(QUERY)  # at=12000, tick policy defaults to 86400 here

    def test_no_calendar_stays_pending_never_collectable(self):
        row = lot('loose', calendar=None)
        plan = plan_item(row, self.request.at, 30)
        self.assertEqual(plan.state, 'pending')
        self.assertEqual(plan.reason, PENDING_UNSCHEDULED)
        self.assertIsNone(plan.pickup_at)

    def test_disabled_opening_postpones_to_next_open_day(self):
        row = lot('shifted', calendar=[{'day': 0, 'disabled': True}, {'day': 1}, {'day': 2}])
        plan = plan_item(row, self.request.at, 30)
        self.assertEqual(plan.state, 'ready')
        self.assertEqual(plan.pickup_day, 1)
        self.assertEqual(plan.postponed_days, 1)
        self.assertEqual(plan.pickup_at, 12000 + 86400)
        self.assertEqual(plan.slots_disabled, 1)

    def test_only_disabled_days_leave_no_open_slot(self):
        row = lot('closed', calendar=[{'day': 1, 'disabled': True}])
        plan = plan_item(row, self.request.at, 30)
        self.assertEqual((plan.state, plan.reason), ('pending', PENDING_NO_OPEN_SLOT))

    def test_openings_before_order_day_are_over(self):
        row = lot('late', calendar=[{'day': 0, 'disabled': True}])
        plan = plan_item(row, self.request.at, 30)
        self.assertEqual(plan.reason, PENDING_NO_OPEN_SLOT)

    def test_horizon_caps_far_openings(self):
        row = lot('far', calendar=[{'day': 40}])
        plan = plan_item(row, self.request.at, 30)
        self.assertEqual(plan.reason, PENDING_NO_OPEN_SLOT)


class TestPickupSettlement(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.request = Request.parse(QUERY)
        self.rules = compile_gate(self.snapshot.policy)

    def settle(self, rows, request=None):
        # Unit-level cases use the standard day tick; order day 12000 -> day 0.
        policy = dict(self.snapshot.policy)
        policy['operation'] = {}
        snapshot = replace(self.snapshot, rows=rows, policy=policy)
        rules = compile_gate(policy)
        return settle(snapshot, request or self.request, tuple(rows), rules)

    def test_lot_holding_until_opening_is_settled(self):
        row = lot('good', ends=100000, calendar=[{'day': 0, 'disabled': True}, {'day': 1}])
        settled, plans, pending, refusals = self.settle({'good': row})
        self.assertIn('good', settled)
        self.assertEqual(plans['good'].pickup_day, 1)
        self.assertEqual(pending, {})
        self.assertEqual(refusals, {})

    def test_unscheduled_lot_is_pending_not_refused_or_offered(self):
        row = lot('loose', calendar=None)
        settled, plans, pending, refusals = self.settle({'loose': row})
        self.assertEqual(settled, {})
        self.assertEqual(pending, {PENDING_UNSCHEDULED: 1})
        self.assertEqual(refusals, {})
        self.assertEqual(plans['loose'].state, 'pending')

    def test_expired_component_after_postponement(self):
        # The listing itself stays open; only the component dies on day 1
        # while the first reachable opening is day 2.
        row = lot('perishable', ends=2**31,
                  components=[{'kind': 'base', 'quantity': 1, 'window': [0, 12000 + 86400]},
                              {'kind': 'guide', 'quantity': 1, 'window': [0, 2**31]}],
                  calendar=[{'day': 2}])
        settled, plans, pending, refusals = self.settle({'perishable': row})
        self.assertEqual(settled, {})
        self.assertEqual(plans['perishable'].state, 'refused')
        self.assertEqual(refusals[PICKUP_CANNOT_HOLD], 1)
        self.assertIn(f'{PICKUP_CANNOT_HOLD}:COMPONENT_EXPIRED', refusals)

    def test_listing_validity_ending_before_opening_is_refused(self):
        row = lot('short', ends=12000 + 86400 - 1, calendar=[{'day': 1}])
        settled, plans, _, refusals = self.settle({'short': row})
        self.assertEqual(settled, {})
        self.assertIn(f'{PICKUP_CANNOT_HOLD}:OUTSIDE_VALIDITY', refusals)

    def test_order_day_expiry_does_not_enter_basket_when_pickup_later(self):
        # Expired at submission but valid on the next opening must still be refused:
        # only the pickup clock decides, and here it cannot be revived.
        row = lot('gone', ends=11999, calendar=[{'day': 1}])
        settled, _, _, refusals = self.settle({'gone': row})
        self.assertEqual(settled, {})
        self.assertIn(f'{PICKUP_CANNOT_HOLD}:OUTSIDE_VALIDITY', refusals)


class TestDeskPickupFlow(Base):
    def registry_with(self, calendars):
        data = REGISTRY
        records = []
        for entry in data['records']:
            record = dict(entry)
            if record['key'] in calendars:
                record['attributes'] = dict(record['attributes'], pickup_calendar=calendars[record['key']])
            records.append(record)
        return data | {'records': records, 'expected_epoch': 0}

    def test_end_to_end_pending_and_refusal_and_postponed_offer(self):
        calendars = {
            # first: closed on the order day, survives to the next opening.
            'first': [{'day': 12, 'disabled': True}, {'day': 13}],
            # backup: first opening (day 16) is beyond its validity (ends 15700).
            'backup': [{'day': 16}],
        }
        registry = self.registry_with(calendars)
        # Strip unrelated's calendar so an unscheduled lot is held pending.
        for entry in registry['records']:
            if entry['key'] == 'unrelated':
                entry['attributes'].pop('pickup_calendar', None)
        self.desk.catalog.promote(registry)
        decision = self.desk.find(QUERY)
        offered = {item['key']: item['pickup'] for item in decision['items']}
        self.assertIn('first', offered)
        self.assertEqual(offered['first']['postponed_days'], 1)
        self.assertNotIn('unrelated', offered)
        pending_keys = {plan['key'] for plan in decision['pending']}
        self.assertIn('unrelated', pending_keys)
        refused = {plan['key'] for plan in decision['pickup_plans'] if plan['state'] == 'refused'}
        self.assertIn('backup', refused)
        self.assertGreaterEqual(decision['pickup_refusals'], 1)

    def test_same_request_id_replays_identical_decision(self):
        self.desk.catalog.promote(self.registry_with({'first': [{'day': 13}]}))
        first = self.desk.find(QUERY)
        second = self.desk.find(QUERY)
        self.assertEqual(first, second)

    def test_rule_change_invalidates_old_generation_decision(self):
        self.desk.catalog.promote(self.registry_with({'first': [{'day': 13}]}))
        first = self.desk.find(QUERY)
        self.assertEqual(first['epoch'], 1)
        # A new activation generation must force re-evaluation, never reuse the stale plan.
        self.desk.catalog.promote({'expected_epoch': 1,
                                   'policy': {'operation': {'pickup_max_lead_days': 1}}})
        renewed = self.desk.find(QUERY)
        self.assertNotEqual(renewed['epoch'], first['epoch'])
        self.assertEqual(renewed['version'], 2)
        # The only reachable opening (day 13) now sits outside the one-day horizon.
        self.assertTrue(any(plan['key'] == 'first' and plan['state'] == 'pending'
                            for plan in renewed['pickup_plans']))
