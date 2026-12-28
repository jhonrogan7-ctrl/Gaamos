from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone

from menu.models import Branch, Company, Table, MenuItem, Order, OrderItem, GuestSession
from menu.tenancy import set_current_company, reset_current_company
from menu.tests.base import TenantTestCase


class OrderModelTest(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')

    def test_number_is_per_company_sequential(self):
        a = Order.objects.create(branch=self.branch)
        b = Order.objects.create(branch=self.branch)
        self.assertEqual(a.number, 1)
        self.assertEqual(b.number, 2)

    def test_takeaway_when_no_table(self):
        o = Order.objects.create(branch=self.branch)
        self.assertIsNone(o.table)
        self.assertEqual(o.table_label, '')

    def test_line_total_and_items(self):
        o = Order.objects.create(branch=self.branch, total=300)
        OrderItem.objects.create(order=o, name='Latte', unit_price=150, qty=2)
        self.assertEqual(o.items.first().line_total, 300)

    def test_clean_rejects_foreign_company_table(self):
        other = Company.objects.create(name='Other', slug='other')
        tok = set_current_company(other)
        try:
            fbranch = Branch.objects.create(company=other, name='Far', slug='far')
            ftable = Table.objects.create(branch=fbranch, label='1')
        finally:
            reset_current_company(tok)
        o = Order(company=self.company, branch=self.branch, table=ftable)
        with self.assertRaises(ValidationError):
            o.clean()


import json


class PlaceOrderTest(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.item = MenuItem.objects.create(company=self.company, name='Latte', price=150)
        self.table = Table.objects.create(branch=self.branch, label='7', code='abc123')

    def _post(self, body):
        return self.client.post('/api/order/', data=json.dumps(body),
                                content_type='application/json')

    def test_creates_order_with_table_and_total(self):
        r = self._post({'branch': 'lake', 'table': 'abc123',
                        'items': [{'id': self.item.id, 'qty': 2}]})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data['ok'])
        o = Order.objects.get(number=data['number'])
        self.assertEqual(o.branch, self.branch)
        self.assertEqual(o.table, self.table)
        self.assertEqual(o.table_label, '7')
        self.assertEqual(o.total, 300)
        self.assertEqual(o.items.count(), 1)

    def test_takeaway_without_table(self):
        r = self._post({'branch': 'lake', 'items': [{'id': self.item.id, 'qty': 1}]})
        o = Order.objects.get(number=r.json()['number'])
        self.assertIsNone(o.table)
        self.assertEqual(o.table_label, '')

    def test_still_bumps_order_count(self):
        self._post({'branch': 'lake', 'items': [{'id': self.item.id, 'qty': 3}]})
        self.item.refresh_from_db()
        self.assertEqual(self.item.order_count, 3)

    def test_bad_body_400(self):
        r = self.client.post('/api/order/', data='not json', content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_empty_items_makes_no_order(self):
        r = self._post({'branch': 'lake', 'items': []})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)


class OrdersQueueTest(TenantTestCase):
    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('boss', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.order = Order.objects.create(branch=self.branch, table_label='7', total=300)
        OrderItem.objects.create(order=self.order, name='Latte', unit_price=150, qty=2)
        self.login_as(self.owner)

    def test_branch_queue_renders_real_order(self):
        body = self.client.get(f'/dashboard/branch/{self.branch.slug}/orders/queue/').content.decode()
        self.assertIn(f'#{self.order.number}', body)
        self.assertIn('Latte', body)
        self.assertIn('Rs 300', body)
        self.assertIn('Table 7', body)

    def test_global_queue_shows_branch_column(self):
        body = self.client.get('/dashboard/orders/queue/').content.decode()
        self.assertIn('Lake', body)  # branch name column
        self.assertIn(f'#{self.order.number}', body)

    def test_status_filter_new_excludes_served(self):
        served = Order.objects.create(branch=self.branch, status=Order.STATUS_SERVED, total=0)
        body = self.client.get('/dashboard/orders/queue/?status=new').content.decode()
        self.assertIn(f'#{self.order.number}', body)
        self.assertNotIn(f'#{served.number}', body)

    def test_queue_shows_a_line_note(self):
        OrderItem.objects.create(order=self.order, name='Momo', unit_price=180, qty=1,
                                 note='No chili please')
        body = self.client.get(
            f'/dashboard/branch/{self.branch.slug}/orders/queue/').content.decode()
        self.assertIn('No chili please', body)

    def test_queue_escapes_a_note(self):
        OrderItem.objects.create(order=self.order, name='Momo', unit_price=180, qty=1,
                                 note='<script>alert(1)</script>')
        body = self.client.get(
            f'/dashboard/branch/{self.branch.slug}/orders/queue/').content.decode()
        self.assertNotIn('<script>alert(1)</script>', body)
        self.assertIn('&lt;script&gt;', body)

    def test_queue_marks_the_dish_a_note_belongs_to(self):
        # Two lines, one note: staff must see WHICH dish the note is about, so
        # the note is rendered with its own item's name, not loose on the order.
        OrderItem.objects.create(order=self.order, name='Momo', unit_price=180, qty=3,
                                 note='No chili please')
        body = self.client.get(
            f'/dashboard/branch/{self.branch.slug}/orders/queue/').content.decode()
        note_at = body.index('No chili please')
        window = body[max(0, note_at - 260):note_at]
        self.assertIn('Momo', window)
        self.assertNotIn('Latte', window.rsplit('Momo', 1)[1])

    def test_queue_renders_no_note_markup_for_a_plain_order(self):
        # self.order's only line (Latte) carries no note.
        body = self.client.get(
            f'/dashboard/branch/{self.branch.slug}/orders/queue/').content.decode()
        self.assertNotIn('oc-note', body)

    def test_serve_action_marks_served(self):
        self.client.post(f'/dashboard/order/{self.order.pk}/serve/')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.STATUS_SERVED)

    def test_queue_shows_named_guest(self):
        gs = GuestSession.objects.create(branch=self.branch, token='t-named',
                                          label='Guest A', name='Bikash', contact='+977 98…')
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=90)
        body = self.client.get('/dashboard/orders/queue/').content.decode()
        self.assertIn(f'#{o.number}', body)
        self.assertIn('Bikash', body)

    def test_queue_shows_anonymous_guest_label(self):
        gs = GuestSession.objects.create(branch=self.branch, token='t-anon', label='Guest A')
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=90)
        body = self.client.get('/dashboard/orders/queue/').content.decode()
        self.assertIn(f'#{o.number}', body)
        self.assertIn('Guest A', body)

    def test_queue_shows_fallback_when_no_guest_session(self):
        body = self.client.get('/dashboard/orders/queue/').content.decode()
        # self.order (from setUp) has no guest_session attached. The queue endpoint
        # renders the bare _orders_queue.html partial (no page chrome), so the
        # 'Walk-in' fallback label is an unambiguous marker here.
        self.assertIn('Walk-in', body)
        self.assertNotIn('class="ph"', body)  # no phone line rendered without a guest

    def test_serve_forbidden_other_company(self):
        other = Company.objects.create(name='Other', slug='other')
        tok = set_current_company(other)
        try:
            fbranch = Branch.objects.create(company=other, name='Far', slug='far')
            forder = Order.objects.create(branch=fbranch, total=0)
        finally:
            reset_current_company(tok)
        r = self.client.post(f'/dashboard/order/{forder.pk}/serve/')
        # Another company's order is outside our tenant scope → 404 (hidden), not served.
        self.assertEqual(r.status_code, 404)


class OrderDetailTest(TenantTestCase):
    """Order detail screen — reachable from the flat list for ANY order (table,
    takeaway, or walk-in with no GuestSession at all), and still reachable once
    the guest session behind it has closed. Built purely from Order/OrderItem,
    with no table/session dependency (unlike the by-table screen)."""

    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('detailboss', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.order = Order.objects.create(branch=self.branch, table_label='7', total=300)
        OrderItem.objects.create(order=self.order, name='Latte', unit_price=150, qty=2,
                                 note='Extra hot')
        self.login_as(self.owner)

    def _get(self, order=None):
        return self.client.get(f'/dashboard/order/{(order or self.order).pk}/')

    def test_shows_number_items_note_total_table(self):
        body = self._get().content.decode()
        self.assertIn(f'#{self.order.number}', body)
        self.assertIn('Latte', body)
        self.assertIn('Extra hot', body)
        self.assertIn('Rs 300', body)
        self.assertIn('Table 7', body)

    def test_shows_takeaway_when_no_table(self):
        o = Order.objects.create(branch=self.branch, total=90)
        body = self._get(o).content.decode()
        self.assertIn('Takeaway', body)

    def test_shows_guest_name_and_phone(self):
        gs = GuestSession.objects.create(branch=self.branch, token='dg-1',
                                         label='Guest A', name='Bikash', contact='+977 98…')
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=90)
        body = self._get(o).content.decode()
        self.assertIn('Bikash', body)
        self.assertIn('+977 98…', body)

    def test_shows_walkin_when_no_guest_session(self):
        # self.order (setUp) has no guest_session at all — the case the flat
        # list could never open before this screen existed.
        body = self._get().content.decode()
        self.assertIn('Walk-in', body)

    def test_reachable_when_guest_session_is_closed(self):
        gs = GuestSession.objects.create(branch=self.branch, token='dg-2', label='Guest A',
                                         closed_at=timezone.now())
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=90)
        r = self._get(o)
        self.assertEqual(r.status_code, 200)

    def test_mark_served_button_for_new_order(self):
        body = self._get().content.decode()
        self.assertIn('Mark served', body)

    def test_no_mark_served_button_for_served_order(self):
        self.order.status = Order.STATUS_SERVED
        self.order.save()
        body = self._get().content.decode()
        self.assertNotIn('Mark served', body)

    def test_forbidden_other_company(self):
        other = Company.objects.create(name='Other', slug='other')
        tok = set_current_company(other)
        try:
            fbranch = Branch.objects.create(company=other, name='Far', slug='far')
            forder = Order.objects.create(branch=fbranch, total=0)
        finally:
            reset_current_company(tok)
        r = self._get(forder)
        self.assertEqual(r.status_code, 404)

    def test_forbidden_for_unassigned_manager(self):
        U = get_user_model()
        branch_b = Branch.objects.create(company=self.company, name='B', slug='b')
        order_b = Order.objects.create(branch=branch_b, total=0)
        manager = U.objects.create_user('detailmgr', password='pass')
        self.make_manager(manager, branches=[self.branch])
        self.client.logout()
        self.login_as(manager)
        r = self._get(order_b)
        self.assertEqual(r.status_code, 403)

    def test_flat_list_card_links_to_order_detail(self):
        body = self.client.get('/dashboard/orders/queue/').content.decode()
        self.assertIn(f'<a class="oc-body" href="/dashboard/order/{self.order.pk}/"', body)
        # The Mark served form must stay OUTSIDE the anchor (no nested <a><form>).
        self.assertIn('</a>', body)
        self.assertLess(body.index('oc-body'), body.index('oc-serve'))

    def test_has_back_link_to_orders(self):
        body = self._get().content.decode()
        # The sidebar/tab-bar always link to Orders too, so this checks the
        # dedicated in-page back control, not just any occurrence of the href.
        self.assertIn('<a class="btn ghost" href="/dashboard/orders/">', body)


class OrderStreamTest(TenantTestCase):
    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('boss', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.login_as(self.owner)

    def test_orders_payload_emits_new_order(self):
        from menu.dashboard.views import orders_payload
        o = Order.objects.create(branch=self.branch, total=0)
        events, max_id = orders_payload(self.company.id, None, 0)
        self.assertTrue(any(f'#{o.number}' in e for e in events))
        self.assertEqual(max_id, o.pk)

    def test_orders_payload_branch_scoped_and_cursor(self):
        from menu.dashboard.views import orders_payload
        o = Order.objects.create(branch=self.branch, total=0)
        # after_id at o.pk → nothing new
        events, _ = orders_payload(self.company.id, [self.branch.id], o.pk)
        self.assertEqual(events, [])

    def test_orders_payload_includes_named_guest_label(self):
        from menu.dashboard.views import orders_payload
        gs = GuestSession.objects.create(branch=self.branch, token='t-named2',
                                          label='Guest A', name='Bikash')
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=0)
        events, _ = orders_payload(self.company.id, None, 0)
        self.assertTrue(any('Bikash' in e for e in events))

    def test_orders_payload_includes_anonymous_guest_label(self):
        from menu.dashboard.views import orders_payload
        gs = GuestSession.objects.create(branch=self.branch, token='t-anon2', label='Guest A')
        o = Order.objects.create(branch=self.branch, guest_session=gs, total=0)
        events, _ = orders_payload(self.company.id, None, 0)
        self.assertTrue(any('Guest A' in e for e in events))

    def test_orders_payload_fallback_when_no_guest_session(self):
        from menu.dashboard.views import orders_payload
        o = Order.objects.create(branch=self.branch, total=0)
        events, _ = orders_payload(self.company.id, None, 0)
        self.assertTrue(any('—' in e for e in events))

    def test_latest_order_id_is_scoped_to_company_and_branches(self):
        from menu.dashboard.views import latest_order_id
        o = Order.objects.create(branch=self.branch, total=0)
        self.assertEqual(latest_order_id(self.company.id, None), o.pk)
        self.assertEqual(latest_order_id(self.company.id, [self.branch.pk]), o.pk)
        self.assertEqual(latest_order_id(self.company.id, []), 0)
        self.assertEqual(latest_order_id(self.company.id + 999, None), 0)

    def test_stream_content_type(self):
        r = self.client.get('/dashboard/orders/stream/?once=1')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'text/event-stream')

    def test_branch_stream_forbidden_other_company(self):
        other = Company.objects.create(name='Other', slug='other')
        tok = set_current_company(other)
        try:
            fbranch = Branch.objects.create(company=other, name='Far', slug='far')
        finally:
            reset_current_company(tok)
        r = self.client.get(f'/dashboard/branch/{fbranch.slug}/orders/stream/?once=1')
        # Foreign branch is outside our tenant scope → 404 (hidden), stream denied.
        self.assertEqual(r.status_code, 404)


class OrdersScreenTest(TenantTestCase):
    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('boss', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.order = Order.objects.create(branch=self.branch, table_label='7', total=300)
        OrderItem.objects.create(order=self.order, name='Latte', unit_price=150, qty=2)
        self.login_as(self.owner)

    def test_branch_orders_shows_real_order_and_stream(self):
        body = self.client.get(f'/dashboard/branch/{self.branch.slug}/orders/').content.decode()
        self.assertIn(f'#{self.order.number}', body)
        self.assertNotIn('#JC-2847', body)  # sample rows gone
        self.assertIn(f'/dashboard/branch/{self.branch.slug}/orders/stream/', body)

    def test_branch_orders_gate_copy(self):
        body = self.client.get(f'/dashboard/branch/{self.branch.slug}/orders/').content.decode()
        self.assertIn('Takeaway ordering active', body)  # no tables yet
        Table.objects.create(branch=self.branch, label='1')
        body2 = self.client.get(f'/dashboard/branch/{self.branch.slug}/orders/').content.decode()
        self.assertIn('Table ordering active', body2)

    def test_global_orders_shows_real_order_and_stream(self):
        body = self.client.get('/dashboard/orders/').content.decode()
        self.assertIn(f'#{self.order.number}', body)
        self.assertNotIn('#JC-2847', body)
        self.assertIn('/dashboard/orders/stream/', body)


class OrdersGroupByTableTest(TenantTestCase):
    """Task 3.2 — '?group=table' turns the flat queue into per-table cards."""

    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('boss2', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')

        self.table4 = Table.objects.create(branch=self.branch, label='4')
        self.table2 = Table.objects.create(branch=self.branch, label='2')

        # Table 4: two open guest sessions -> guests=2, total=200
        g1 = GuestSession.objects.create(branch=self.branch, table=self.table4,
                                          token='tok-g1', label='Guest A')
        g2 = GuestSession.objects.create(branch=self.branch, table=self.table4,
                                          token='tok-g2', label='Guest B')
        o1 = Order.objects.create(branch=self.branch, table=self.table4, guest_session=g1)
        OrderItem.objects.create(order=o1, name='Coffee', unit_price=100, qty=1)
        o2 = Order.objects.create(branch=self.branch, table=self.table4, guest_session=g2)
        OrderItem.objects.create(order=o2, name='Tea', unit_price=50, qty=2)

        # Table 2: one open guest session -> guests=1, total=300
        g3 = GuestSession.objects.create(branch=self.branch, table=self.table2,
                                          token='tok-g3', label='Guest A')
        o3 = Order.objects.create(branch=self.branch, table=self.table2, guest_session=g3)
        OrderItem.objects.create(order=o3, name='Juice', unit_price=150, qty=2)

        self.login_as(self.owner)

    def test_group_table_shows_per_table_cards_with_counts_and_totals(self):
        body = self.client.get('/dashboard/orders/?group=table').content.decode()
        self.assertIn('Table 4', body)
        self.assertIn('2 guests', body)
        self.assertIn('Rs 200', body)
        self.assertIn('Table 2', body)
        self.assertIn('1 guest', body)
        self.assertIn('Rs 300', body)

    def test_group_table_excludes_closed_sessions_from_counts(self):
        from django.utils import timezone
        g2 = GuestSession.objects.get(token='tok-g2')
        g2.closed_at = timezone.now()
        g2.save()
        body = self.client.get('/dashboard/orders/?group=table').content.decode()
        self.assertIn('1 guest', body)  # Table 4 now down to one open guest
        self.assertIn('Rs 100', body)   # Table 4 total now just Guest A's order

    def test_card_shows_guest_names_counts_and_bill_link(self):
        GuestSession.objects.filter(token="tok-g1").update(
            name="Bikash", contact="+977 9812 34567")
        body = self.client.get('/dashboard/orders/?group=table').content.decode()
        self.assertIn('Bikash', body)
        self.assertIn('+977 9812 34567', body)
        # Table 4's two orders both default to STATUS_NEW -> sub-line "2 new".
        # '2 new' is unambiguous: it appears nowhere in the page chrome and
        # 'new' alone is a substring of class names / other words.
        self.assertIn('2 new', body)
        self.assertIn(f'/dashboard/orders/table/{self.table4.pk}/bill/', body)

    def test_table_card_body_is_not_a_nested_anchor(self):
        body = self.client.get('/dashboard/orders/?group=table').content.decode()
        self.assertNotIn('<a class="tcard"', body)   # the old card WAS an anchor
        self.assertIn('<a class="tcard-body"', body)  # detail link lives inside a div
        self.assertIn('class="billbtn"', body)        # Bill is its own sibling link

    def test_group_flat_is_default_and_renders_order_cards(self):
        body = self.client.get('/dashboard/orders/').content.decode()
        self.assertIn('ocard', body)
        self.assertNotIn('class="tbl"', body)

    def test_group_flat_explicit_renders_order_cards(self):
        body = self.client.get('/dashboard/orders/?group=flat').content.decode()
        self.assertIn('ocard', body)
        self.assertNotIn('class="tbl"', body)


class OrderCardContentTest(TenantTestCase):
    """Task 5 — the flat queue renders one .ocard per order with the guest's
    name + phone, a smart date-time, item lines and total."""

    def setUp(self):
        super().setUp()
        U = get_user_model()
        self.owner = U.objects.create_user('cardboss', password='pass')
        self.make_owner(self.owner)
        self.branch = Branch.objects.create(company=self.company, name='Lake', slug='lake')
        self.gs = GuestSession.objects.create(branch=self.branch, table=None,
                                              token='card-gs', label='Guest A',
                                              name='Bikash', contact='+977 9812 34567')
        self.order = Order.objects.create(branch=self.branch, table_label='4',
                                          guest_session=self.gs, total=300,
                                          status=Order.STATUS_NEW)
        OrderItem.objects.create(order=self.order, name='Latte', unit_price=150, qty=2)
        self.login_as(self.owner)

    def _resp(self):
        return self.client.get('/dashboard/orders/')

    def test_card_shows_number_guest_phone_items_total(self):
        resp = self._resp()
        b = resp.content.decode()
        # '#<n>' == '#1' is a substring of the '#15171d' theme-color in base.html
        # page chrome, so read the rendered order set for presence instead.
        self.assertIn(self.order.number, {o.number for o in resp.context['orders']})
        self.assertIn('Bikash', b)             # guest_session.display_name; not in chrome
        self.assertIn('+977 9812 34567', b)    # guest_session.contact; not in chrome
        self.assertIn('Latte', b)              # OrderItem.name; not in chrome
        self.assertIn('Rs 300', b)             # o.total; 'Rs 300' not in chrome

    def test_card_shows_date_time_and_mark_served_for_new(self):
        b = self._resp().content.decode()
        self.assertIn('Today', b)              # smart_datetime(created_at); not in chrome
        self.assertIn('Mark served', b)        # only in _orders_queue.html serve form

    def test_served_order_shows_no_mark_served_button(self):
        self.order.status = Order.STATUS_SERVED
        self.order.save()
        b = self._resp().content.decode()
        self.assertNotIn('Mark served', b)

    def test_anonymous_order_has_no_phone_line(self):
        self.order.guest_session = None
        self.order.save()
        b = self._resp().content.decode()
        self.assertIn('Walk-in', b)            # anon branch of the card; not in chrome
        self.assertNotIn('+977', b)            # no phone line without a guest session

    def test_branch_name_shown_only_when_show_branch(self):
        from django.template.loader import render_to_string
        base = {'orders': [self.order], 'status_filter': 'all'}
        shown = render_to_string('dashboard/_orders_queue.html', {**base, 'show_branch': True})
        hidden = render_to_string('dashboard/_orders_queue.html', {**base, 'show_branch': False})
        # 'Lake' is the branch name; the sidebar/page chrome renders the *company*
        # ('Test Co'), so on this page 'Lake' can only reach the DOM via the
        # show_branch .oc-br span. Assert the partial actually gates on the flag.
        self.assertIn('oc-br', shown)
        self.assertIn('Lake', shown)
        self.assertNotIn('oc-br', hidden)
        self.assertNotIn('Lake', hidden)
