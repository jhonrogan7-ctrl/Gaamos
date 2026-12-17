"""Every QR gaamos prints for a venue with its own domain must encode that domain.

The Juicery's existing printed QRs say https://thejuicerycafe.cafe/?branch=...;
a QR downloaded later from the dashboard (or made by ops / regenerate_qr) must
say the same, not juicery.gaamos.io — one venue, one address on its tables.
"""
from django.test import RequestFactory, TestCase, override_settings

from config.custom_domains import primary_domain_for
from menu.dashboard.utils import company_base_url, request_base_url, table_qr_url
from menu.models import Branch, Company, Table

DOMAINS = {'www.thejuicerycafe.cafe': 'juicery', 'thejuicerycafe.cafe': 'juicery'}


class PrimaryDomainTest(TestCase):
    def test_apex_preferred_over_www_whatever_the_order(self):
        self.assertEqual(primary_domain_for('juicery', DOMAINS), 'thejuicerycafe.cafe')

    def test_www_only_mapping_is_used(self):
        self.assertEqual(primary_domain_for('x', {'www.x.cafe': 'x'}), 'www.x.cafe')

    def test_no_mapping_is_none(self):
        self.assertIsNone(primary_domain_for('other', DOMAINS))


@override_settings(BASE_DOMAIN='gaamos.io', CUSTOM_DOMAINS=DOMAINS)
class QrBaseUrlTest(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.juicery = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')
        self.other = Company.objects.create(name='Other', slug='other', status='active')

    def _req(self, host, company):
        req = self.rf.get('/dashboard/qr/', HTTP_HOST=host, secure=True)
        req.company = company
        return req

    def test_dashboard_on_subdomain_encodes_the_custom_domain(self):
        self.assertEqual(request_base_url(self._req('juicery.gaamos.io', self.juicery)),
                         'https://thejuicerycafe.cafe')

    def test_venue_without_custom_domain_keeps_its_host(self):
        self.assertEqual(request_base_url(self._req('other.gaamos.io', self.other)),
                         'https://other.gaamos.io')

    def test_company_base_url_prefers_custom_domain(self):
        self.assertEqual(company_base_url(self.juicery), 'https://thejuicerycafe.cafe')
        self.assertEqual(company_base_url(self.other), 'https://other.gaamos.io')

    def test_table_qr_on_custom_domain(self):
        branch = Branch.all_objects.create(company=self.juicery, name='Main', slug='main-branch', address='x')
        table = Table.all_objects.create(company=self.juicery, branch=branch, label='T1')
        url = table_qr_url(request_base_url(self._req('juicery.gaamos.io', self.juicery)), branch, table)
        self.assertEqual(url, f'https://thejuicerycafe.cafe/?branch=main-branch&t={table.code}')


@override_settings(BASE_DOMAIN='gaamos.io', CUSTOM_DOMAINS=DOMAINS)
class RegenerateQrCommandTest(TestCase):
    def test_regenerate_qr_encodes_custom_domain(self):
        import io
        from django.core.management import call_command
        company = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')
        Branch.all_objects.create(company=company, name='Main', slug='main-branch', address='x')
        out = io.StringIO()
        call_command('regenerate_qr', dry_run=True, stdout=out)
        self.assertIn('https://thejuicerycafe.cafe/?branch=main-branch', out.getvalue())
        self.assertNotIn('juicery.gaamos.io', out.getvalue())
