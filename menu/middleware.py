from django.conf import settings
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.shortcuts import render

from .models import Company
from .tenancy import set_current_company, reset_current_company


class RateLimitMiddleware:
    """Lightweight per-IP throttle for guest menu reads (anti bulk-enumeration, spec §7).
    Cloudflare/WAF fronts this in production; this is the in-app backstop."""

    def __init__(self, get_response):
        self.get_response = get_response

    # Guest menu reads only — never throttle the authenticated tenant dashboard,
    # the authenticated staff platform (/platform/), the admin, or static assets
    # (a single dashboard page pulls many of these).
    EXEMPT_PREFIXES = ('/dashboard/', '/platform/', '/admin/', '/static/', '/media/')

    def __call__(self, request):
        path = request.path
        exempt = path.startswith(self.EXEMPT_PREFIXES)
        if path.startswith('/platform/login'):
            exempt = False   # keep staff login throttled (brute-force backstop)
        if exempt:
            return self.get_response(request)
        limit = getattr(settings, 'GUEST_RATE_LIMIT', 120)
        window = getattr(settings, 'GUEST_RATE_WINDOW', 60)
        ip = request.META.get('REMOTE_ADDR', '') or 'unknown'
        key = f'guest-rl:{ip}'
        cache.add(key, 0, window)   # atomic: set to 0 with TTL only if absent
        count = cache.incr(key)     # atomic increment; returns new stored value
        if count > limit:
            return HttpResponse('Too Many Requests', status=429)
        return self.get_response(request)


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            company = self.resolve(request)
        except Http404:
            return render(request, 'company_not_found.html', status=404)

        request.company = company
        token = set_current_company(company)
        try:
            return self.get_response(request)
        finally:
            reset_current_company(token)

    def resolve(self, request):
        host = request.get_host().split(':')[0].lower()  # strip port
        base = settings.BASE_DOMAIN.lower()
        reserved = settings.RESERVED_SUBDOMAINS

        label = None
        custom = getattr(settings, 'CUSTOM_DOMAINS', {}) or {}
        if host in custom:
            label = custom[host]           # a venue's own domain (QRs printed with it)
        elif host.endswith('.' + base):
            label = host[: -len('.' + base)].split('.')[0]
        elif host.endswith('.localhost'):
            label = host[: -len('.localhost')].split('.')[0]   # dev: <slug>.localhost

        # DEBUG-only override
        if settings.DEBUG and request.GET.get('company'):
            label = request.GET['company']

        if label and label not in reserved:
            company = Company.objects.filter(slug=label, status='active').first()
            if company is None:
                raise Http404('company not found')
            return company

        # reserved host / apex / bare localhost → no tenant → marketing landing.
        # (Tenants are reached via <slug>.<base> or an operator-mapped custom domain.)
        return None


class MembershipMiddleware:
    """Attaches request.membership (the Membership for request.user in request.company,
    or None). Runs after TenantMiddleware (needs request.company) and AuthenticationMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.membership = self._resolve(request)
        return self.get_response(request)

    def _resolve(self, request):
        user = getattr(request, 'user', None)
        company = getattr(request, 'company', None)
        if user is None or not user.is_authenticated or company is None:
            return None
        from .models import Membership
        return (Membership.objects
                .filter(user=user, company=company)
                .prefetch_related('branches')
                .first())
