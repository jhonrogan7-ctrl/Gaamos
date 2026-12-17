"""A venue's own domain (e.g. thejuicerycafe.cafe) serves its tenant.

Stopgap for Phase 5: the mapping is explicit config (CUSTOM_DOMAINS env,
"host=slug,host=slug"), not self-serve. The printed QR codes of a migrated
venue encode its own domain, so that host must resolve to the tenant exactly
like <slug>.<BASE_DOMAIN> does.
"""
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings

from config.custom_domains import parse_custom_domains
from menu.middleware import TenantMiddleware
from menu.models import Company

DOMAINS = {'thejuicerycafe.cafe': 'juicery', 'www.thejuicerycafe.cafe': 'juicery'}


@override_settings(BASE_DOMAIN='gaamos.io', CUSTOM_DOMAINS=DOMAINS)
class CustomDomainResolveTest(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.mw = TenantMiddleware(lambda req: HttpResponse('ok'))
        self.juicery = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')

    def test_apex_custom_domain_resolves_tenant(self):
        req = self.rf.get('/?branch=main-branch', HTTP_HOST='thejuicerycafe.cafe')
        self.mw(req)
        self.assertEqual(req.company, self.juicery)

    def test_www_custom_domain_resolves_tenant(self):
        req = self.rf.get('/', HTTP_HOST='www.thejuicerycafe.cafe')
        self.mw(req)
        self.assertEqual(req.company, self.juicery)

    def test_custom_domain_is_case_and_port_insensitive(self):
        req = self.rf.get('/', HTTP_HOST='TheJuiceryCafe.cafe:443')
        self.mw(req)
        self.assertEqual(req.company, self.juicery)

    def test_subdomain_still_resolves(self):
        req = self.rf.get('/', HTTP_HOST='juicery.gaamos.io')
        self.mw(req)
        self.assertEqual(req.company, self.juicery)

    def test_unmapped_foreign_host_has_no_tenant(self):
        req = self.rf.get('/', HTTP_HOST='someone-else.cafe')
        self.mw(req)
        self.assertIsNone(req.company)

    def test_custom_domain_of_suspended_company_is_404(self):
        self.juicery.status = 'suspended'
        self.juicery.save(update_fields=['status'])
        resp = self.mw(self.rf.get('/', HTTP_HOST='thejuicerycafe.cafe'))
        self.assertEqual(resp.status_code, 404)


class ParseCustomDomainsTest(TestCase):
    def test_parses_pairs_lowercased_and_trimmed(self):
        self.assertEqual(
            parse_custom_domains(' TheJuiceryCafe.cafe = juicery , www.thejuicerycafe.cafe=juicery '),
            DOMAINS)

    def test_empty_and_malformed_entries_are_ignored(self):
        self.assertEqual(parse_custom_domains(''), {})
        self.assertEqual(parse_custom_domains('nohost, =juicery, a.cafe='), {})


class CustomDomainEndToEndTest(TestCase):
    """Through the real middleware stack + guest menu view."""

    def test_guest_menu_served_on_custom_domain(self):
        from menu.models import Branch
        company = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')
        Branch.all_objects.create(company=company, name='Main', slug='main-branch', address='Lakeside')
        with self.settings(CUSTOM_DOMAINS=DOMAINS, ALLOWED_HOSTS=['*']):
            resp = self.client.get('/?branch=main-branch', HTTP_HOST='thejuicerycafe.cafe',
                                   HTTP_X_FORWARDED_PROTO='https', secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'The Juicery Cafe')


class CustomDomainCsrfTest(TestCase):
    """A guest's POST (place order, identity) on the custom domain must pass CSRF."""

    def test_origins_built_for_every_custom_domain(self):
        from config.custom_domains import custom_domain_origins
        self.assertEqual(custom_domain_origins(DOMAINS),
                         ['https://thejuicerycafe.cafe', 'https://www.thejuicerycafe.cafe'])

    def test_order_post_with_custom_domain_origin_passes_csrf(self):
        from django.test import Client
        from menu.models import Branch
        company = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')
        Branch.all_objects.create(company=company, name='Main', slug='main-branch', address='Lakeside')
        c = Client(enforce_csrf_checks=True)
        with self.settings(CUSTOM_DOMAINS=DOMAINS, ALLOWED_HOSTS=['*'],
                           CSRF_TRUSTED_ORIGINS=['https://thejuicerycafe.cafe']):
            page = c.get('/?branch=main-branch', HTTP_HOST='thejuicerycafe.cafe', secure=True)
            token = page.cookies['csrftoken'].value
            resp = c.post('/api/order/', data='{"branch":"main-branch","items":[]}',
                          content_type='application/json', HTTP_HOST='thejuicerycafe.cafe',
                          HTTP_ORIGIN='https://thejuicerycafe.cafe', HTTP_X_CSRFTOKEN=token, secure=True)
        # 400 "no items" proves the request got past CSRF into the view (403 would not).
        self.assertEqual(resp.status_code, 400)


class DefaultMappingTest(TestCase):
    """Juicery's mapping ships in the repo, so prod needs no hand-edited .env."""

    def test_juicery_domains_are_mapped_by_default(self):
        from config.custom_domains import DEFAULT_CUSTOM_DOMAINS
        self.assertEqual(parse_custom_domains(DEFAULT_CUSTOM_DOMAINS), DOMAINS)


class CustomDomainAllowedHostsTest(TestCase):
    """Prod pins ALLOWED_HOSTS to .gaamos.io; a mapped domain must be added to it,
    or Django answers 400 (DisallowedHost) before the tenant is ever resolved."""

    def test_custom_domains_appended_to_a_pinned_list(self):
        from config.custom_domains import with_custom_hosts
        self.assertEqual(with_custom_hosts(['.gaamos.io', 'localhost'], DOMAINS),
                         ['.gaamos.io', 'localhost', 'thejuicerycafe.cafe', 'www.thejuicerycafe.cafe'])

    def test_wildcard_list_left_alone(self):
        from config.custom_domains import with_custom_hosts
        self.assertEqual(with_custom_hosts(['*'], DOMAINS), ['*'])

    def test_menu_served_with_prod_like_allowed_hosts(self):
        from config.custom_domains import with_custom_hosts
        from menu.models import Branch
        company = Company.objects.create(name='The Juicery Cafe', slug='juicery', status='active')
        Branch.all_objects.create(company=company, name='Main', slug='main-branch', address='Lakeside')
        hosts = with_custom_hosts(['.gaamos.io', 'localhost', '127.0.0.1'], DOMAINS)
        with self.settings(CUSTOM_DOMAINS=DOMAINS, ALLOWED_HOSTS=hosts):
            resp = self.client.get('/?branch=main-branch', HTTP_HOST='thejuicerycafe.cafe', secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'The Juicery Cafe')
