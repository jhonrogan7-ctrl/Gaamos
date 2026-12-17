import io
import os

import fitz
from django.conf import settings

from . import poster


def company_base_url(company, scheme='https'):
    """The canonical origin for a venue's QR codes: its own domain when one is
    mapped (CUSTOM_DOMAINS), else <slug>.<BASE_DOMAIN>."""
    from config.custom_domains import primary_domain_for
    domain = primary_domain_for(company.slug, getattr(settings, 'CUSTOM_DOMAINS', {}) or {})
    if domain:
        return f"https://{domain}"
    return f"{scheme}://{company.slug}.{settings.BASE_DOMAIN}"


def request_base_url(request):
    """Origin to encode in a QR made from the dashboard. A venue with its own
    domain always gets that domain — its tables must carry one address, the one
    already printed. Otherwise mirror the operator's host (e.g.
    https://testco.localhost:8005), which round-trips to the same tenant."""
    from config.custom_domains import primary_domain_for
    company = getattr(request, 'company', None)
    if company is not None:
        domain = primary_domain_for(company.slug, getattr(settings, 'CUSTOM_DOMAINS', {}) or {})
        if domain:
            return f"https://{domain}"
    return f"{request.scheme}://{request.get_host()}"


def general_qr_url(base_url, branch):
    return f"{base_url}/?branch={branch.slug}"


def table_qr_url(base_url, branch, table):
    return f"{base_url}/?branch={branch.slug}&t={table.code}"


def branch_poster_lines(branch):
    """Poster headings for a branch's general QR: the **branch name, alone**.

    The sheet used to print the company name as the big line and the branch
    name under it. That gave every venue two titles, because the ops signup
    form asks for the venue name and the first branch name separately and
    operators answer both with the restaurant's name — "Tranquility Inn" over
    "Tranquility Inn Restaurant".

    Suppressing the *overlap* was the wrong fix: it still left two headings,
    and it printed a fragment ("Restaurant") that is not the name of anything.
    A guest scans one branch, so one name is the true heading, and it is the
    branch's — hence the empty second line, kept so callers and the poster
    renderer's ``label`` argument keep their shape.
    """
    return branch.name.strip(), ''


def table_poster_lines(branch, table):
    """Poster headings for a table QR: the branch name, then the table label.

    Headed by the branch and not the company for the same reason as
    ``branch_poster_lines`` — a venue hangs both sheets in one room, so they
    must agree. The label prints **verbatim**: there is no "Table"/"Room"
    prefix, because nothing in the data model distinguishes a restaurant's
    tables from a hotel's rooms. A venue that wants "Room 101" types exactly
    that as the label.
    """
    return branch.name.strip(), table.label


def render_branch_poster_png(base_url, branch, page=poster.DEFAULT_PAGE):
    venue, label = branch_poster_lines(branch)
    return poster.poster_png(general_qr_url(base_url, branch), venue, label,
                             company=branch.company, page=page)


def render_branch_poster_preview_png(base_url, branch, page=poster.DEFAULT_PAGE):
    """The same sheet as the download, at screen resolution.

    Rendering costs ~30ms, so the QR screens draw the live sheet rather than a
    file written at Generate time — a stored preview goes stale the moment a
    name changes or the poster design moves on, and the operator then prints
    from a download that looks nothing like what they approved on screen.
    """
    venue, label = branch_poster_lines(branch)
    return poster.poster_png(general_qr_url(base_url, branch), venue, label,
                             company=branch.company, page=page,
                             dpi=poster.PREVIEW_DPI)


def render_branch_poster_pdf(base_url, branch, page=poster.DEFAULT_PAGE):
    venue, label = branch_poster_lines(branch)
    return poster.poster_pdf(
        [(general_qr_url(base_url, branch), venue, label, branch.company)],
        page=page)


def render_table_poster_png(base_url, branch, table, page=poster.DEFAULT_PAGE):
    venue, label = table_poster_lines(branch, table)
    return poster.poster_png(table_qr_url(base_url, branch, table), venue, label,
                             company=branch.company, page=page)


def render_table_qr_pdf(base_url, branch, tables, page=poster.DEFAULT_PAGE):
    """One poster page per table, in a single PDF — a venue prints the whole
    set at once. Rendered on demand; nothing is stored."""
    pages = []
    for t in tables:
        venue, label = table_poster_lines(branch, t)
        pages.append((table_qr_url(base_url, branch, t), venue, label, branch.company))
    return poster.poster_pdf(pages, page=page)


def generate_qr_for_branch(branch, base_url):
    """Render and store the branch's general QR poster. The stored file is both
    the dashboard preview and the PNG download, so it is written at print
    resolution rather than screen size."""
    png = render_branch_poster_png(base_url, branch)
    dest_dir = os.path.join(settings.MEDIA_ROOT, 'qr')
    os.makedirs(dest_dir, exist_ok=True)
    # Branch slugs are only unique per company — the filename must carry the
    # company too, or same-slug branches in different tenants share one file.
    filename = f"branch_{branch.company.slug}_{branch.slug}.png"
    path = os.path.join(dest_dir, filename)
    with open(path, 'wb') as f:
        f.write(png)

    branch.qr_image = f"qr/{filename}"
    branch.save(update_fields=['qr_image'])
    return path


def render_html_to_pdf(html, page_size='a4'):
    """Render an HTML+CSS string to PDF bytes (Task 3.4 bill-summary PDF).

    Uses PyMuPDF's ``Story`` layout engine rather than adding a WeasyPrint
    dependency: PyMuPDF is already a project dependency (it backs the QR
    poster PDFs above), and its Story class lays out arbitrary HTML/CSS onto
    PDF pages, flowing content onto additional pages automatically when it
    overflows one.
    """
    story = fitz.Story(html=html)
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    mediabox = fitz.paper_rect(page_size)
    where = mediabox + (36, 36, -36, -36)  # ~0.5in margins
    more = 1
    while more:
        device = writer.begin_page(mediabox)
        more, _filled = story.place(where)
        story.draw(device)
        writer.end_page()
    writer.close()
    return buf.getvalue()
