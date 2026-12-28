"""Opening the Orders page must not replay the whole order history.

The page re-fetches the full list for every message on the stream. A venue with
350 orders therefore sent 350 list requests at once and used up every database
connection, which broke all venues for a while (production, 2026-12-28).
"""
import asyncio
import re
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from menu.dashboard import views


class OrdersStreamBurstTest(SimpleTestCase):
    def _first(self, count, new_after_open=()):
        """The first ``count`` messages for a venue whose newest order is 350."""
        def payload(company_id, branch_ids, after_id):
            pks = [p for p in [*range(1, 351), *new_after_open] if p > after_id]
            return [f'data: #{p} new Guest\n\n' for p in pks], max(pks, default=after_id)

        async def no_wait(_seconds):
            return None

        async def read():
            gen = views._order_event_stream(1, None, False)
            out = []
            async for chunk in gen:
                out.append(chunk.decode())
                if len(out) == count:
                    break
            await gen.aclose()
            return out

        with patch.object(views, 'orders_payload', payload), \
                patch.object(views, 'latest_order_id', lambda c, b: 350), \
                patch.object(views.asyncio, 'sleep', no_wait):
            return asyncio.run(asyncio.wait_for(read(), 5))

    def test_opening_sends_one_message_then_only_new_orders(self):
        out = self._first(2, new_after_open=[351])
        self.assertEqual(out[0], 'data: sync\n\n')
        self.assertEqual(out[1], 'data: #351 new Guest\n\n')


class PinnedBrokerLibraryTest(SimpleTestCase):
    def test_kombu_is_pinned(self):
        # Unpinned, a rebuild took kombu 5.7.0, which refuses redis 5.0.8:
        # the worker could not start and no job could be queued.
        text = (Path(settings.BASE_DIR) / 'requirements.txt').read_text()
        self.assertRegex(text, re.compile(r'^kombu==5\.6\.2$', re.M))
