"""Parse the CUSTOM_DOMAINS setting: a venue's own domain -> its tenant slug.

Format (env): "thejuicerycafe.cafe=juicery,www.thejuicerycafe.cafe=juicery".
Kept free of Django imports so settings.py can use it. This is the explicit,
operator-managed stopgap until Phase 5's self-serve custom domains.
"""


# Venues whose printed QR codes carry their own domain. CUSTOM_DOMAINS (env)
# overrides this entirely when set.
DEFAULT_CUSTOM_DOMAINS = 'thejuicerycafe.cafe=juicery,www.thejuicerycafe.cafe=juicery'


def parse_custom_domains(raw):
    domains = {}
    for entry in (raw or '').split(','):
        host, sep, slug = entry.partition('=')
        host, slug = host.strip().lower(), slug.strip().lower()
        if sep and host and slug:
            domains[host] = slug
    return domains


def custom_domain_origins(domains):
    """CSRF trusted origins for the mapped domains (a guest POSTs from them)."""
    return [f'https://{host}' for host in domains]


def with_custom_hosts(allowed_hosts, domains):
    """ALLOWED_HOSTS plus the mapped domains. Prod pins the list to .gaamos.io;
    without this a mapped domain is rejected (400) before tenant resolution."""
    hosts = list(allowed_hosts)
    if '*' in hosts:
        return hosts
    return hosts + [h for h in domains if h not in hosts]


def primary_domain_for(slug, domains):
    """The domain to print on a venue's QR codes: its apex mapping if it has
    one, else its first mapped host; None when the venue has no own domain."""
    hosts = sorted(h for h, s in domains.items() if s == slug)
    if not hosts:
        return None
    apex = [h for h in hosts if not h.startswith('www.')]
    return (apex or hosts)[0]
