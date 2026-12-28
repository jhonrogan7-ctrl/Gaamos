import asyncio
import json
import logging
import os
import time
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.http import Http404, JsonResponse, StreamingHttpResponse
from django.views.decorators.http import require_POST
from django.conf import settings as django_settings
from django.utils import timezone

from django.db import models
from django.db.models import Count, Sum, Max, Q
from django.db.models.functions import TruncDate
from menu.models import (
    Company, Branch, Category, SubCategory, MenuItem, BranchMenuItem,
    BranchCategory, BranchSubCategory, BranchItemPlacement, Membership, Table, Order,
    BranchAd, BranchVisit, OrderItem, GuestSession,
)
from menu.dashboard.billing import table_sessions, table_total, session_subtotal, session_lines
from menu.permissions import (
    require_membership, require_owner, ensure_can_manage_branch, forbidden,
    visible_branches,
)
from menu.imaging import compute_focal_point
from menu.impersonation import resolve_token
from menu.themes import THEMES

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def save_item_image(item, upload):
    """Persist an uploaded image for ``item`` and auto-compute its focal point.

    Returns the public media URL on success, or None if the upload was rejected
    (bad extension / too large). Used by both the full item-edit form and the
    inline image-upload endpoint so the storage + saliency logic lives once.
    """
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS or upload.size > MAX_IMAGE_BYTES:
        return None
    dest_dir = os.path.join(django_settings.MEDIA_ROOT, 'items')
    os.makedirs(dest_dir, exist_ok=True)
    filename = f"item_{item.pk}{ext}"
    path = os.path.join(dest_dir, filename)
    with open(path, 'wb') as f:
        for chunk in upload.chunks():
            f.write(chunk)
    item.image_url = f"{django_settings.MEDIA_URL}items/{filename}"
    item.focal_x, item.focal_y = compute_focal_point(path)
    item.save(update_fields=['image_url', 'focal_x', 'focal_y'])
    return item.image_url


AD_UPLOAD_ERROR = 'Image must be JPG, PNG or WEBP and under 5 MB.'


def save_ad_image(ad, upload):
    """Persist an uploaded promo image for ``ad``. Returns the public media URL,
    or None if the upload was rejected (bad extension / too large). Same
    validation as item images; no focal point — the ad is shown uncropped."""
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS or upload.size > MAX_IMAGE_BYTES:
        return None
    dest_dir = os.path.join(django_settings.MEDIA_ROOT, 'ads')
    os.makedirs(dest_dir, exist_ok=True)
    filename = f"ad_{ad.pk}{ext}"
    path = os.path.join(dest_dir, filename)
    with open(path, 'wb') as f:
        for chunk in upload.chunks():
            f.write(chunk)
    ad.image_url = f"{django_settings.MEDIA_URL}ads/{filename}"
    ad.save(update_fields=['image_url', 'updated_at'])
    return ad.image_url


LOGO_UPLOAD_ERROR = 'Logo must be JPG, PNG or WEBP and under 5 MB.'


def save_logo_image(company, upload):
    """Persist an uploaded company logo. Returns the stored public URL (with a
    cache-busting ?v= so replacing a same-extension logo refreshes browsers),
    or None if the upload was rejected (bad extension / too large). Same
    validation as item/ad images; shown uncropped in small tiles, no focal point."""
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS or upload.size > MAX_IMAGE_BYTES:
        return None
    dest_dir = os.path.join(django_settings.MEDIA_ROOT, 'logos')
    os.makedirs(dest_dir, exist_ok=True)
    filename = f"logo_{company.pk}{ext}"
    path = os.path.join(dest_dir, filename)
    with open(path, 'wb') as f:
        for chunk in upload.chunks():
            f.write(chunk)
    company.logo_url = f"{django_settings.MEDIA_URL}logos/{filename}?v={int(time.time())}"
    company.save(update_fields=['logo_url'])
    return company.logo_url


def login_view(request):
    error = ''
    if request.method == 'POST':
        username = request.POST.get('username', '')
        password = request.POST.get('password', '')
        user = authenticate(request, username=username, password=password)
        if user is None:
            error = 'Access denied'
        elif user.is_superuser or Membership.objects.filter(
                user=user, company=request.company).exists():
            login(request, user)
            return redirect('dashboard:home')
        else:
            error = 'Access denied'
    return render(request, 'dashboard/login.html', {'error': error})


@require_POST
def logout_view(request):
    logout(request)
    return redirect('dashboard:login')


def impersonate(request):
    """Platform-admin handoff landing. Unauthenticated by design — the signed
    single-use token (menu.impersonation) IS the credential. Fail-closed 404
    on any problem; no CSRF concern (GET, state change is session creation)."""
    user = resolve_token(request.GET.get('token', ''), request.company)
    if user is None:
        raise Http404
    login(request, user)   # rotates the session key (no fixation)
    logger.info('impersonation: admin=%s(%s) company=%s',
                user.pk, user.username, request.company.slug)
    return redirect('dashboard:home')


@require_POST
def impersonate_exit(request):
    """Banner Exit — drop the tenant-host session, return to the apex ops
    panel. Requires an authenticated user; superuser not required (logout is
    harmless and the ops panel re-gates on arrival)."""
    if not request.user.is_authenticated:
        raise Http404
    logout(request)
    host = request.get_host()
    port = f":{host.split(':', 1)[1]}" if ':' in host else ''
    return redirect(f'{request.scheme}://{django_settings.BASE_DOMAIN}{port}'
                    f'/platform/tenants')


def _delta(today_val, yesterday_val):
    """Percent change today vs yesterday for a stat tile, as
    ``{'pct': int|None, 'dir': 'up'|'down'|'flat'}``. ``pct`` is None whenever
    no percentage can honestly be stated — both days zero (nothing happened) or
    yesterday zero (nothing to divide by) — and the template writes words
    instead. ``dir`` picks the arrow and colour."""
    if today_val == 0 and yesterday_val == 0:
        return {'pct': None, 'dir': 'flat'}
    if yesterday_val == 0:
        return {'pct': None, 'dir': 'up'}
    pct = round((today_val - yesterday_val) / yesterday_val * 100)
    if pct > 0:
        return {'pct': abs(pct), 'dir': 'up'}
    if pct < 0:
        return {'pct': abs(pct), 'dir': 'down'}
    return {'pct': 0, 'dir': 'flat'}


@require_membership
def overview(request):
    branches = list(visible_branches(request))
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)

    visits = BranchVisit.objects.filter(branch__in=branches)
    scans_today = visits.filter(created_at__date=today).count()
    scans_yesterday = visits.filter(created_at__date=yesterday).count()

    orders_qs = Order.objects.filter(branch__in=branches)
    orders_today_qs = orders_qs.filter(created_at__date=today)
    orders_yesterday_qs = orders_qs.filter(created_at__date=yesterday)
    orders_today = orders_today_qs.count()
    orders_yesterday = orders_yesterday_qs.count()
    revenue_today = orders_today_qs.aggregate(s=Sum('total'))['s'] or 0
    revenue_yesterday = orders_yesterday_qs.aggregate(s=Sum('total'))['s'] or 0

    total_items = MenuItem.objects.count()
    active_items = (BranchItemPlacement.objects
                    .filter(branch__in=branches)
                    .values('menu_item').distinct().count())

    week_start = today - timedelta(days=6)
    daily_counts = {
        row['day']: row['n']
        for row in (visits.filter(created_at__date__gte=week_start)
                    .annotate(day=TruncDate('created_at'))
                    .values('day').annotate(n=Count('id')))
    }
    peak = max(daily_counts.values(), default=0)
    chart_days = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        count = daily_counts.get(day, 0)
        chart_days.append({
            'label': day.strftime('%a'),
            'count': count,
            'pct': round(count / peak * 100) if peak else 0,
            'is_peak': peak > 0 and count == peak,
        })
    if len(branches) == 1:
        chart_branch_label = branches[0].name
    elif branches:
        chart_branch_label = 'All branches'
    else:
        chart_branch_label = ''

    # Ranked from the order lines themselves, not MenuItem.order_count: that
    # counter is company-wide, so a branch-scoped manager would be ranking by
    # orders placed at branches they cannot see.
    top_counts = {
        row['menu_item']: row['n']
        for row in (OrderItem.objects
                    .filter(order__branch__in=branches, menu_item__isnull=False)
                    .values('menu_item').annotate(n=Sum('qty'))
                    .order_by('-n')[:3])
    }
    top_items_data = []
    if top_counts:
        visible_placements = (BranchItemPlacement.objects
                              .filter(branch__in=branches)
                              .select_related('category'))
        items_by_id = {
            item.pk: item
            for item in MenuItem.objects.filter(pk__in=top_counts).prefetch_related(
                models.Prefetch('placements', queryset=visible_placements))
        }
        for item_id, count in sorted(top_counts.items(), key=lambda kv: -kv[1]):
            item = items_by_id.get(item_id)
            if item is None:      # deleted since it was ordered
                continue
            placement = next(iter(item.placements.all()), None)
            top_items_data.append({
                'name': item.name,
                'category': placement.category.name if placement else '',
                'count': count,
            })

    live_orders = list(orders_qs.select_related('branch', 'table')
                       .prefetch_related('items')[:4])
    active_orders = orders_qs.filter(status=Order.STATUS_NEW).count()

    return render(request, 'dashboard/overview.html', {
        'active_tab': 'overview',
        'scans_today': scans_today,
        'scans_delta': _delta(scans_today, scans_yesterday),
        'orders_today': orders_today,
        'orders_delta': _delta(orders_today, orders_yesterday),
        'revenue_today': revenue_today,
        'revenue_delta': _delta(revenue_today, revenue_yesterday),
        'items_live': active_items,
        'items_hidden': total_items - active_items,
        'chart_days': chart_days,
        'chart_branch_label': chart_branch_label,
        'top_items': top_items_data,
        'live_orders': live_orders,
        'active_orders': active_orders,
    })


def _orders_shell_context(request, branches):
    """Shared shell context for the orders queue — the all-branches page and the
    per-branch tab render the same segment / table-filter / chip controls. Both
    queue modes ('flat' + 'table') are resolved here so the template only picks
    which panel to show. ``branches`` is the scope: every visible branch, or
    ``[branch]`` for the per-branch tab."""
    status = request.GET.get('status', 'all')
    group = request.GET.get('group', 'flat')
    if group not in ('flat', 'table'):
        group = 'flat'
    table_ids, want_takeaway = _parse_table_filter(request)
    takeaway_available = GuestSession.objects.filter(
        branch__in=branches, table__isnull=True, closed_at__isnull=True).exists()
    context = {
        'status_filter': status, 'group': group,
        # Empty when push isn't configured — the toggle then renders nothing.
        'vapid_public_key': django_settings.VAPID_PUBLIC_KEY,
        'table_filter_options': _open_table_options(request, branches),
        'selected_table_ids': table_ids,
        'selected_takeaway': want_takeaway,
        'takeaway_available': takeaway_available,
        'active_filter_count': len(table_ids) + (1 if want_takeaway else 0),
        'takeaway_toggle_url': _toggle_takeaway_url(request),
        'clear_filter_url': _replace_params(request, tables=None),
        'status_urls': {
            'all': _replace_params(request, status=None),
            'new': _replace_params(request, status='new'),
            'served': _replace_params(request, status='served'),
        },
        'group_urls': {
            'flat': _replace_params(request, group=None),
            'table': _replace_params(request, group='table'),
        },
    }
    return context, status, group, table_ids, want_takeaway


@require_membership
def orders(request):
    branches = visible_branches(request)
    context, status, group, table_ids, want_takeaway = _orders_shell_context(request, branches)
    context.update({'active_tab': 'orders', 'show_branch': True})
    if group == 'table':
        cards, takeaway = _filtered_table_groups(branches, table_ids, want_takeaway)
        context['table_cards'], context['takeaway_card'] = cards, takeaway
    else:
        context['orders'] = _orders_for(
            Order.objects.filter(branch__in=branches), status, table_ids, want_takeaway)
    return render(request, 'dashboard/orders.html', context)


@require_membership
def branches(request):
    m = request.membership
    qs = visible_branches(request)
    return render(request, 'dashboard/branches.html', {
        'active_tab': 'branches', 'branches': qs,
        'can_manage': request.user.is_superuser or (m and m.is_owner),
        'theme_choices': Company.MENU_THEME_CHOICES,
    })


@require_membership
def home(request):
    restaurant = request.company
    total_count = MenuItem.objects.count()
    branches = visible_branches(request)
    branches_data = []
    for branch in branches:
        active_count = (BranchItemPlacement.objects
                        .filter(branch=branch).values('menu_item').distinct().count())
        pct = round(active_count / total_count * 100) if total_count else 0
        branches_data.append({
            'obj': branch,
            'active_count': active_count,
            'total_count': total_count,
            'pct': pct,
        })
    return render(request, 'dashboard/home.html', {
        'active_tab': 'home',
        'restaurant': restaurant,
        'branches_data': branches_data,
    })


# value -> (label, order_by).
ITEM_SORTS = {
    '':           ('Name A–Z',          'name'),
    'name_desc':  ('Name Z–A',          '-name'),
    'price_asc':  ('Price: low → high', 'price'),
    'price_desc': ('Price: high → low', '-price'),
    'orders':     ('Most ordered',      '-order_count'),
}


@require_owner
def items_list(request):
    search = request.GET.get('q', '')
    diet_filter = request.GET.get('diet', '')
    flag_filter = request.GET.get('flag', '')
    price_min_raw = request.GET.get('price_min', '')
    price_max_raw = request.GET.get('price_max', '')
    sort = request.GET.get('sort', '')
    if sort not in ITEM_SORTS:
        sort = ''

    items = MenuItem.objects.all()

    if search:
        items = items.filter(name__icontains=search)
    if flag_filter == 'popular':
        items = items.filter(is_popular=True)
    elif flag_filter == 'featured':
        items = items.filter(is_featured=True)

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    price_min, price_max = _to_int(price_min_raw), _to_int(price_max_raw)
    if price_min is not None:
        items = items.filter(price__gte=price_min)
    if price_max is not None:
        items = items.filter(price__lte=price_max)

    items = items.order_by(ITEM_SORTS[sort][1], 'name')

    items = list(items)
    # JSONField __contains isn't supported on SQLite, so filter dietary tags in Python.
    if diet_filter:
        items = [m for m in items if diet_filter in (m.dietary_tags or [])]

    # Distinct dietary tags actually present, for the filter pills.
    diet_options = sorted({t for m in MenuItem.objects.values_list('dietary_tags', flat=True)
                           for t in (m or [])})

    active_filter_count = sum([
        bool(diet_filter), bool(flag_filter), bool(price_min_raw or price_max_raw),
    ])

    # Real categories shown as builder structure. Item→category placement is
    # per-branch (BranchItemPlacement); the company dashboard has no branch context,
    # so categories render as structure and items as a flat re-usable library.
    categories = Category.objects.prefetch_related('subcategories').order_by('display_order')

    return render(request, 'dashboard/items/list.html', {
        'active_tab': 'items',
        'items': items,
        'categories': categories,
        'diet_options': diet_options,
        'sort_options': [(val, label) for val, (label, _) in ITEM_SORTS.items()],
        'result_count': len(items),
        'search': search,
        'diet_filter': diet_filter,
        'flag_filter': flag_filter,
        'price_min_raw': price_min_raw,
        'price_max_raw': price_max_raw,
        'sort': sort,
        'active_filter_count': active_filter_count,
    })


@require_owner
def item_edit(request, pk=None):
    from .forms import MenuItemForm
    item = get_object_or_404(MenuItem, pk=pk) if pk else None
    if request.method == 'POST':
        form = MenuItemForm(request.POST, instance=item)
        if form.is_valid():
            saved = form.save()
            # Handle file upload — takes priority over URL field. This also
            # auto-computes a focal point from the new image.
            upload = request.FILES.get('image_file')
            if upload:
                save_item_image(saved, upload)
            # Manual focal-point override from the dashboard picker. Applied
            # after upload so a deliberate nudge wins over the auto guess.
            fx, fy = request.POST.get('focal_x'), request.POST.get('focal_y')
            if fx and fy:
                try:
                    saved.focal_x = max(0, min(100, int(fx)))
                    saved.focal_y = max(0, min(100, int(fy)))
                    saved.save(update_fields=['focal_x', 'focal_y'])
                except (TypeError, ValueError):
                    pass
            return redirect('dashboard:items_list')
    else:
        form = MenuItemForm(instance=item)

    return render(request, 'dashboard/items/edit.html', {
        'active_tab': 'items',
        'form': form,
        'item': item,
        'dietary_choices': ['VEG', 'VEGAN', 'HALAL', 'GF', 'SPICY'],
    })


@require_owner
@require_POST
def item_delete(request, pk):
    item = get_object_or_404(MenuItem, pk=pk)
    item.delete()
    return redirect('dashboard:items_list')


@require_owner
@require_POST
def item_image_upload(request, pk):
    item = get_object_or_404(MenuItem, pk=pk)
    upload = request.FILES.get('image')
    if not upload:
        return JsonResponse({'error': 'No file'}, status=400)
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return JsonResponse({'error': 'Invalid file type'}, status=400)
    if upload.size > MAX_IMAGE_BYTES:
        return JsonResponse({'error': 'File too large (max 5 MB)'}, status=400)
    url = save_item_image(item, upload)
    return JsonResponse({'url': url, 'focal_x': item.focal_x, 'focal_y': item.focal_y})


# The dashboard icon picker's options. Every key here must exist in
# `static/js/icons.js` — a key with no SVG renders as its own literal text.
# Guarded by menu/tests/test_icons_js.py.
CATEGORY_ICON_CHOICES = [
    'brunch', 'bowl', 'special', 'juice', 'dinner', 'bar', 'hookah', 'dessert',
    'coffee', 'smoothie', 'snack', 'pizza', 'noodles', 'cake', 'meat', 'rice',
    'momo', 'thali', 'cereal', 'paneer', 'potato',
]

SUB_ICON_CHOICES = [
    # food
    'subAll', 'subEggs', 'subToast', 'subPoke', 'subSalad', 'subBurger',
    'subSandwich', 'subWrap', 'subPasta', 'subPizza', 'subSoup', 'subMains',
    'subNoodle', 'subEntree',
    # drinks
    'subCoffee', 'subTea', 'subKombucha', 'subSmoothie', 'subJuice', 'subBucket',
    'subFrappe', 'subBubbleTea', 'subMocktail', 'subSoda', 'subShot',
    # bar
    'subCocktail', 'subWarm', 'subBeer', 'subTapBeer', 'subSpirits', 'subWine',
    'subSparkle',
]


@require_owner
def categories_index(request):
    categories = Category.objects.prefetch_related('subcategories').order_by('display_order')
    cats_data = []
    for cat in categories:
        subs_data = [{'obj': sub} for sub in cat.subcategories.all()]
        cats_data.append({'obj': cat, 'subs': subs_data})
    return render(request, 'dashboard/categories/index.html', {
        'active_tab': 'categories',
        'cats_data': cats_data,
        'icon_choices': CATEGORY_ICON_CHOICES + SUB_ICON_CHOICES,
    })


@require_owner
@require_POST
def category_save(request, pk=None):
    from django.utils.text import slugify
    cat = get_object_or_404(Category, pk=pk) if pk else None
    name = request.POST.get('name', '').strip()
    icon_key = request.POST.get('icon_key', '').strip()
    hours_note = request.POST.get('hours_note', '').strip()
    if not name:
        return redirect('dashboard:categories')
    if cat:
        cat.name = name
        cat.icon_key = icon_key
        cat.hours_note = hours_note
        cat.save()
    else:
        base = slugify(name)
        slug = base
        counter = 1
        while Category.objects.filter(slug=slug).exists():
            slug = f"{base}-{counter}"
            counter += 1
        Category.objects.create(name=name, slug=slug, icon_key=icon_key,
                                hours_note=hours_note, display_order=Category.objects.count())
    return redirect('dashboard:categories')


@require_owner
@require_POST
def category_delete(request, pk):
    cat = get_object_or_404(Category, pk=pk)
    if BranchItemPlacement.objects.filter(category=cat).exists():
        return JsonResponse({'ok': False, 'error': 'In use by a branch menu. Remove it there first.'})
    cat.delete()
    return JsonResponse({'ok': True})


@require_owner
@require_POST
def subcategory_save(request, pk=None):
    sub = get_object_or_404(SubCategory, pk=pk) if pk else None
    name = request.POST.get('name', '').strip()
    icon_key = request.POST.get('icon_key', 'subAll').strip()
    cat_id = request.POST.get('category')
    if not name:
        return redirect('dashboard:categories')
    if sub:
        sub.name = name
        sub.icon_key = icon_key
        sub.save()
    else:
        cat = get_object_or_404(Category, pk=cat_id)
        SubCategory.objects.create(
            category=cat, name=name, icon_key=icon_key,
            display_order=SubCategory.objects.filter(category=cat).count()
        )
    return redirect('dashboard:categories')


@require_owner
@require_POST
def subcategory_delete(request, pk):
    sub = get_object_or_404(SubCategory, pk=pk)
    if BranchItemPlacement.objects.filter(sub_category=sub).exists():
        return JsonResponse({'ok': False, 'error': 'In use by a branch menu. Remove it there first.'})
    sub.delete()
    return JsonResponse({'ok': True})


@require_membership
def qr_index(request):
    from django.db.models import Count
    branches = visible_branches(request).annotate(table_count=Count('tables'))
    return render(request, 'dashboard/qr/index.html', {
        'active_tab': 'qr',
        'branches': branches,
    })


@require_membership
def qr_preview_image(request, branch_id):
    """The branch sheet as shown on the QR screens — rendered per request.

    Deliberately not ``/media/<branch.qr_image>``: that file was only rewritten
    when someone pressed Generate, so a renamed branch (or a change to the
    poster itself) left the screen showing one sheet while the Download button
    handed back another. A venue printed the stale one. Rendering here costs
    ~30ms, which is why the Generate/Regenerate step could go entirely — every
    branch now has a sheet from the moment it exists.
    """
    from django.http import HttpResponse
    from .utils import render_branch_poster_preview_png, request_base_url
    branch = get_object_or_404(Branch, pk=branch_id)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    png = render_branch_poster_preview_png(request_base_url(request), branch)
    response = HttpResponse(png, content_type='image/png')
    # Inline, and never cached: the whole point is that it can't go stale.
    response['Content-Disposition'] = f'inline; filename="qr-{branch.slug}.png"'
    response['Cache-Control'] = 'no-store, private'
    return response


@require_membership
def qr_download(request, branch_id):
    from django.http import HttpResponse
    from .utils import (render_branch_poster_pdf, render_branch_poster_png,
                        request_base_url)
    branch = get_object_or_404(Branch, pk=branch_id)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    # Rendered fresh, never served from a stored file: serving one handed back
    # whatever design was current when it was written, so every branch created
    # before the poster existed kept downloading the old plain QR. There is no
    # longer any "not generated yet" state to refuse — a branch is enough.
    base_url = request_base_url(request)
    fmt = request.GET.get('format', 'png')
    if fmt == 'pdf':
        response = HttpResponse(render_branch_poster_pdf(base_url, branch),
                                content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="qr-{branch.slug}.pdf"'
    else:
        response = HttpResponse(render_branch_poster_png(base_url, branch),
                                content_type='image/png')
        response['Content-Disposition'] = f'attachment; filename="qr-{branch.slug}.png"'
    return response


def _render_settings(request, **extra):
    ctx = {
        'active_tab': 'settings',
        'restaurant': request.company,
        'branches': Branch.objects.all(),
        'members': (Membership.objects.filter(company=request.company)
                    .select_related('user').prefetch_related('branches')),
    }
    ctx.update(extra)
    return render(request, 'dashboard/settings/index.html', ctx)


@require_owner
def settings_index(request):
    return _render_settings(request)


@require_owner
@require_POST
def settings_restaurant(request):
    restaurant = request.company
    restaurant.name = request.POST.get('name', '').strip()
    restaurant.tagline = request.POST.get('tagline', '').strip()
    restaurant.phone = request.POST.get('phone', '').strip()
    restaurant.email = request.POST.get('email', '').strip()
    restaurant.instagram = request.POST.get('instagram', '').strip()
    restaurant.facebook = request.POST.get('facebook', '').strip()
    restaurant.tiktok = request.POST.get('tiktok', '').strip()
    restaurant.save()
    return redirect('dashboard:settings')


@require_owner
@require_POST
def settings_theme(request):
    theme = request.POST.get('menu_theme', '')
    if theme in THEMES:
        request.company.menu_theme = theme
        request.company.save(update_fields=['menu_theme'])
    return redirect('dashboard:settings')


@require_owner
@require_POST
def settings_logo(request):
    upload = request.FILES.get('logo')
    if upload is None or save_logo_image(request.company, upload) is None:
        return _render_settings(request, logo_error=LOGO_UPLOAD_ERROR)
    return redirect('dashboard:settings')


@require_owner
@require_POST
def settings_logo_delete(request):
    request.company.logo_url = ''
    request.company.save(update_fields=['logo_url'])
    return redirect('dashboard:settings')


@require_owner
@require_POST
def branch_save(request, pk=None):
    from django.utils.text import slugify
    branch = get_object_or_404(Branch, pk=pk) if pk else None
    name = request.POST.get('name', '').strip()
    address = request.POST.get('address', '').strip()
    tag = request.POST.get('tag', '').strip()
    if not name:
        return redirect('dashboard:branches')
    if branch:
        branch.name = name
        branch.address = address
        branch.tag = tag
        branch.save()
    else:
        base = slugify(name)
        slug = base
        counter = 1
        while Branch.objects.filter(slug=slug).exists():
            slug = f"{base}-{counter}"
            counter += 1
        Branch.objects.create(company=request.company, name=name, slug=slug,
                              address=address, tag=tag)
    return redirect('dashboard:branches')


@require_owner
@require_POST
def branch_delete(request, pk):
    branch = get_object_or_404(Branch, pk=pk)
    if Branch.objects.count() <= 1:
        return JsonResponse({'ok': False, 'error': 'Cannot delete the only branch.'})
    branch.delete()
    return JsonResponse({'ok': True})


@require_owner
@require_POST
def member_save(request, pk=None):
    from django.contrib.auth.models import User as DjangoUser
    role = request.POST.get('role', Membership.ROLE_MANAGER)
    role = role if role in (Membership.ROLE_OWNER, Membership.ROLE_MANAGER) else Membership.ROLE_MANAGER
    branch_ids = request.POST.getlist('branches')
    if pk:
        membership = get_object_or_404(Membership, pk=pk, company=request.company)
        # last-owner guard: block demoting the only owner
        if membership.is_owner and role != Membership.ROLE_OWNER and _is_last_owner(membership):
            return redirect('dashboard:settings')
        user = membership.user
        user.email = request.POST.get('email', user.email).strip()
        password = request.POST.get('password', '').strip()
        if password:
            user.set_password(password)
        user.save()
        membership.role = role
        membership.save()
    else:
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '').strip()
        if not (username and password):
            return redirect('dashboard:settings')
        if DjangoUser.objects.filter(username=username).exists():
            # Refuse: username is global; resetting/attaching a pre-existing account
            # here would be a cross-tenant takeover vector. (Shared-user invites = later phase.)
            return redirect('dashboard:settings')
        user = DjangoUser.objects.create_user(username=username, email=email, password=password)
        membership = Membership.objects.create(user=user, company=request.company, role=role)
    membership.branches.set(
        Branch.objects.filter(pk__in=branch_ids) if role == Membership.ROLE_MANAGER else [])
    return redirect('dashboard:settings')


@require_owner
@require_POST
def member_delete(request, pk):
    membership = get_object_or_404(Membership, pk=pk, company=request.company)
    if membership.is_owner and _is_last_owner(membership):
        return JsonResponse({'ok': False, 'error': 'Cannot remove the last owner.'})
    membership.delete()
    return JsonResponse({'ok': True})


def _is_last_owner(membership):
    return not (Membership.objects
                .filter(company=membership.company, role=Membership.ROLE_OWNER)
                .exclude(pk=membership.pk)
                .exists())


@require_membership
def api_subcategories(request):
    cat_id = request.GET.get('cat')
    subs = list(SubCategory.objects.filter(category_id=cat_id).values('id', 'name'))
    return JsonResponse({'subcategories': subs})


def _build_composition(branch):
    """Tree of categories → sub-category groups → item placements for a branch.
    Shared by the builder page (initial render) and the composition endpoint
    (re-fetched after each mutation so the UI updates without a page reload)."""
    price_map = {bmi.menu_item_id: bmi.price_override for bmi in branch.branch_items.all()}
    placement_counts = {}
    for pl in branch.placements.all():
        placement_counts[pl.menu_item_id] = placement_counts.get(pl.menu_item_id, 0) + 1

    bc = list(branch.branch_categories.select_related('category').order_by('display_order'))
    bsc = list(branch.branch_subcategories.select_related('sub_category').order_by('display_order'))
    placements = list(branch.placements.select_related('menu_item').order_by('display_order'))

    subs_by_cat = {}
    for s in bsc:
        subs_by_cat.setdefault(s.sub_category.category_id, []).append(
            {'bsc_id': s.pk, 'sub_id': s.sub_category_id, 'name': s.sub_category.name})

    def placements_for(cat_id, sub_id):
        out = []
        for pl in placements:
            if pl.category_id == cat_id and pl.sub_category_id == sub_id:
                ov = price_map.get(pl.menu_item_id)
                out.append({
                    'pl_id': pl.pk, 'item_id': pl.menu_item_id, 'name': pl.menu_item.name,
                    'image_url': pl.menu_item.image_url,
                    'price': ov if ov is not None else pl.menu_item.price,
                    'template_price': pl.menu_item.price,
                    'override': ov is not None,
                    'also_in': placement_counts.get(pl.menu_item_id, 1) - 1,
                })
        return out

    composition = []
    for c in bc:
        groups = [{'bsc_id': g['bsc_id'], 'sub_id': g['sub_id'], 'name': g['name'],
                   'items': placements_for(c.category_id, g['sub_id'])}
                  for g in subs_by_cat.get(c.category_id, [])]
        direct = placements_for(c.category_id, None)
        composition.append({'bc_id': c.pk, 'cat_id': c.category_id, 'slug': c.category.slug,
                            'name': c.category.name, 'direct': direct, 'groups': groups})
    return composition


@require_membership
def branch_composition(request, slug):
    """JSON snapshot of the branch's composition tree, re-fetched by the builder
    after each mutation to refresh in place (no full page reload)."""
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    return JsonResponse(_build_composition(branch), safe=False)


@require_membership
def branch_items(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    composition = _build_composition(branch)

    library = [{'id': m.id, 'name': m.name, 'price': m.price, 'image_url': m.image_url,
                'tags': m.dietary_tags or []} for m in MenuItem.objects.order_by('name')]
    catalog = [{'id': c.id, 'name': c.name,
                'subs': [{'id': s.id, 'name': s.name} for s in c.subcategories.all()]}
               for c in Category.objects.prefetch_related('subcategories').order_by('display_order')]

    return render(request, 'dashboard/branch/items.html', {
        'active_tab': 'branches', 'branch_tab': 'menu', 'branch': branch,
        'composition_json': json.dumps(composition),
        'library_json': json.dumps(library),
        'catalog_json': json.dumps(catalog),
        'branches_json': json.dumps(
            [{'slug': b.slug, 'name': b.name} for b in Branch.objects.exclude(pk=branch.pk)]),
    })


@require_membership
def branch_qr(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    return render(request, 'dashboard/branch/qr.html', {
        'active_tab': 'branches', 'branch_tab': 'qr', 'branch': branch,
        'tables': branch.tables.all(),
    })


@require_membership
def branch_orders(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    branches = [branch]
    context, status, group, table_ids, want_takeaway = _orders_shell_context(request, branches)
    context.update({
        'active_tab': 'branches', 'branch_tab': 'orders', 'branch': branch,
        'has_tables': branch.tables.exists(), 'show_branch': False,
    })
    if group == 'table':
        cards, takeaway = _filtered_table_groups(branches, table_ids, want_takeaway)
        context['table_cards'], context['takeaway_card'] = cards, takeaway
    else:
        context['orders'] = _orders_for(branch.orders.all(), status, table_ids, want_takeaway)
    return render(request, 'dashboard/branch/orders.html', context)


@require_membership
def branch_promotion(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    return render(request, 'dashboard/branch/promotion.html', {
        'active_tab': 'branches', 'branch_tab': 'promotion', 'branch': branch,
        'ad': BranchAd.objects.filter(branch=branch).first(),
    })


@require_membership
@require_POST
def branch_promotion_save(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    upload = request.FILES.get('image_file')
    error = ''
    if upload is None:
        error = 'Choose an image to upload.'
    else:
        ad, created = BranchAd.objects.get_or_create(branch=branch)
        if save_ad_image(ad, upload) is None:
            if created:
                ad.delete()
            error = AD_UPLOAD_ERROR
        elif not ad.is_active:
            # Uploading a promotion is the act of promoting it. Leaving it off
            # meant an owner uploaded a poster, saw "Off", and found nothing on
            # the menu — an upload that never appears reads as a broken upload.
            # Pausing is still available: that is what Deactivate is for.
            ad.is_active = True
            ad.save(update_fields=['is_active'])
    if error:
        return render(request, 'dashboard/branch/promotion.html', {
            'active_tab': 'branches', 'branch_tab': 'promotion', 'branch': branch,
            'ad': BranchAd.objects.filter(branch=branch).first(), 'error': error,
        })
    return redirect('dashboard:branch_promotion', slug=branch.slug)


@require_membership
@require_POST
def branch_promotion_toggle(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    ad = get_object_or_404(BranchAd, branch=branch)
    ad.is_active = not ad.is_active
    ad.save(update_fields=['is_active'])  # deliberately not updated_at: pausing is not a new version
    return redirect('dashboard:branch_promotion', slug=branch.slug)


@require_membership
@require_POST
def branch_promotion_delete(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    BranchAd.objects.filter(branch=branch).delete()
    return redirect('dashboard:branch_promotion', slug=branch.slug)


@require_membership
def branch_theme(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    return render(request, 'dashboard/branch/theme.html', {
        'active_tab': 'branches', 'branch_tab': 'theme', 'branch': branch,
    })


@require_membership
@require_POST
def branch_theme_save(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    theme = request.POST.get('menu_theme', '')
    if theme not in THEMES:
        theme = ''                                    # '' = inherit company default
    branch.menu_theme = theme
    branch.save(update_fields=['menu_theme'])
    return redirect('dashboard:branch_theme', slug=branch.slug)


# Postgres ``integer`` column ceiling — a ``?tables=`` token above this would
# reach the DB as an out-of-range value (DataError), so it is dropped at parse
# time exactly like non-numeric junk.
_PG_INT_MAX = 2147483647


def _parse_table_filter(request):
    """Read ``?tables=`` — a comma-joined list of ``Table.pk`` ints plus the
    literal token ``takeaway``. Junk tokens are ignored; an empty/absent param
    means no filter, returned as ``([], False)``.

    Hostile input never raises: ``str.isdigit()`` is True for exotic Unicode
    digits (e.g. ``'²'``) that ``int()`` rejects, so tokens are also required to
    be ASCII, and anything past the Postgres integer ceiling is discarded."""
    raw = request.GET.get('tables', '')
    tokens = [t.strip() for t in raw.split(',') if t.strip()]
    want_takeaway = 'takeaway' in tokens
    table_ids = []
    for t in tokens:
        if t.isascii() and t.isdigit():
            val = int(t)
            if 0 < val <= _PG_INT_MAX:
                table_ids.append(val)
    return table_ids, want_takeaway


def _apply_table_filter(qs, table_ids, want_takeaway):
    """Restrict an Order queryset to the selected tables and/or the tableless
    (Takeaway) pool. No selection ⇒ queryset returned untouched."""
    if not table_ids and not want_takeaway:
        return qs
    cond = Q()
    if table_ids:
        cond |= Q(table_id__in=table_ids)
    if want_takeaway:
        cond |= Q(table_id__isnull=True)
    return qs.filter(cond)


def _tables_url(request, table_ids, want_takeaway):
    """A URL for the current page with ``?tables=`` set to this filter state and
    every OTHER query param on the request preserved (so the by-table view and
    the status filter survive a chip click). Sorted int ids then the literal
    ``takeaway`` token, comma-joined; an empty token list drops ``tables``
    entirely — a bare path when nothing else is set.

    Built in Python because Django's ``{% querystring %}`` REPLACES a param and
    cannot append to a comma list."""
    tokens = [str(i) for i in sorted(table_ids)]
    if want_takeaway:
        tokens.append('takeaway')
    params = request.GET.copy()
    if tokens:
        params['tables'] = ','.join(tokens)
    else:
        params.pop('tables', None)
    query = params.urlencode(safe=',')
    return f'{request.path}?{query}' if query else request.path


def _replace_params(request, **changes):
    """Current URL with the given single-value query params replaced (a value of
    ``None`` drops that param) and every OTHER param on the request preserved.

    The status segment and the flat/by-table toggle use this so switching one
    never drops the table filter (or vice versa). Django's ``{% querystring %}``
    can't stand in here: when the param it clears is the only one on the request
    it renders an empty ``href=""`` — a dead "All" / "Flat list" link."""
    params = request.GET.copy()
    for key, value in changes.items():
        if value is None:
            params.pop(key, None)
        else:
            params[key] = value
    query = params.urlencode(safe=',')
    return f'{request.path}?{query}' if query else request.path


def _toggle_table_url(request, pk):
    """Current filter with this table's pk flipped in/out of ``?tables=``."""
    table_ids, want_takeaway = _parse_table_filter(request)
    ids = set(table_ids) ^ {pk}
    return _tables_url(request, ids, want_takeaway)


def _toggle_takeaway_url(request):
    """Current filter with the ``takeaway`` token flipped, selected ids kept."""
    table_ids, want_takeaway = _parse_table_filter(request)
    return _tables_url(request, table_ids, not want_takeaway)


def _open_table_options(request, branches):
    """Open tables as filter rows, each with a toggle URL that adds or
    removes that table from ?tables=."""
    branches = list(branches)
    selected, _ = _parse_table_filter(request)
    selected = set(selected)
    open_table_ids = (
        GuestSession.objects
        .filter(branch__in=branches, table__isnull=False, closed_at__isnull=True)
        .values_list('table', flat=True).distinct()
    )
    tables = (
        Table.objects.filter(pk__in=open_table_ids).select_related('branch')
        .order_by('branch__name', 'display_order', 'created_at')
    )
    return [{
        'table': t,
        'guests': len(table_sessions(t.branch, t)),
        'total': table_total(t.branch, t),
        'selected': t.pk in selected,
        'toggle_url': _toggle_table_url(request, t.pk),
    } for t in tables]


def _orders_for(qs, status, table_ids=None, want_takeaway=False):
    qs = qs.select_related('branch', 'table', 'guest_session').prefetch_related('items')
    if status in (Order.STATUS_NEW, Order.STATUS_SERVED):
        qs = qs.filter(status=status)
    qs = _apply_table_filter(qs, table_ids or [], want_takeaway)
    return list(qs)


def _annotate_table_card(sessions):
    """Shared card fields for a set of open GuestSessions (a table's, or
    the takeaway pool's): status counts, guest names, lead contact, timing."""
    session_ids = [s.pk for s in sessions]
    orders = Order.objects.filter(guest_session_id__in=session_ids)
    stats = orders.aggregate(
        new_count=Count("pk", filter=Q(status=Order.STATUS_NEW)),
        served_count=Count("pk", filter=Q(status=Order.STATUS_SERVED)),
        last_order_at=Max("created_at"),
    )
    return {
        "new_count": stats["new_count"],
        "served_count": stats["served_count"],
        "guest_names": [s.display_name for s in sessions],
        "lead_contact": sessions[0].contact if sessions else "",
        "opened_at": min((s.created_at for s in sessions), default=None),
        "last_order_at": stats["last_order_at"],
    }


def _table_card_groups(branches):
    """Group open guest sessions into per-table cards for the orders queue's
    '?group=table' view (Task 3.2), plus a Takeaway card for sessions with no
    table when at least one exists. Guest counts + running totals reuse the
    Task 3.1 billing helpers (table_sessions / table_total).
    """
    branches = list(branches)
    table_ids = (
        GuestSession.objects
        .filter(branch__in=branches, table__isnull=False, closed_at__isnull=True)
        .values_list('table', flat=True).distinct()
    )
    tables = (
        Table.objects.filter(pk__in=table_ids).select_related('branch')
        .order_by('branch__name', 'display_order', 'created_at')
    )
    cards = []
    for table in tables:
        sessions = table_sessions(table.branch, table)
        cards.append({
            "table": table,
            "branch": table.branch,
            "guests": len(sessions),
            "total": table_total(table.branch, table),
            **_annotate_table_card(sessions),
        })

    takeaway_sessions = list(
        GuestSession.objects
        .filter(branch__in=branches, table__isnull=True, closed_at__isnull=True)
        .order_by('created_at')
    )
    takeaway = None
    if takeaway_sessions:
        takeaway = {
            "guests": len(takeaway_sessions),
            "total": sum(session_subtotal(s) for s in takeaway_sessions),
            **_annotate_table_card(takeaway_sessions),
        }
    return cards, takeaway


def _filtered_table_groups(branches, table_ids, want_takeaway):
    """`_table_card_groups` narrowed to the current ?tables= selection.
    With no selection active, everything is returned unchanged — the
    takeaway card is only dropped when a filter IS active and does not
    include the takeaway token."""
    cards, takeaway = _table_card_groups(branches)
    if table_ids or want_takeaway:
        cards = [c for c in cards if c["table"].pk in table_ids]
        if not want_takeaway:
            takeaway = None
    return cards, takeaway


def _takeaway_sessions(branches):
    """Open guest sessions with no table (Takeaway), oldest first — the same
    filter _table_card_groups uses for its Takeaway card, since table_sessions
    (Task 3.1) takes a single branch+table and doesn't cover this case."""
    return list(
        GuestSession.objects
        .filter(branch__in=branches, table__isnull=True, closed_at__isnull=True)
        .order_by('created_at')
    )


def _bill_mode(request):
    mode = request.GET.get('mode', 'split')
    return mode if mode in ('split', 'combine') else 'split'


def _merge_session_lines(sessions):
    """Combine-mode display helper: merge every session's session_lines() into
    one itemised list, summing qty/line_total for items that share a name
    across guests. Presentation-only aggregation on top of the Task 3.1
    helpers — table_total (not this) remains the source of truth for the total.
    """
    merged = {}
    order = []
    for session in sessions:
        for name, qty, line_total in session_lines(session):
            if name not in merged:
                merged[name] = [0, 0]
                order.append(name)
            merged[name][0] += qty
            merged[name][1] += line_total
    return [(name, merged[name][0], merged[name][1]) for name in order]


def _guest_rows(sessions):
    return [{
        'session': s,
        'lines': session_lines(s),
        'subtotal': session_subtotal(s),
    } for s in sessions]


@require_membership
def orders_table(request, table_id):
    """Task 3.3 / B2 — a table's open guest sessions with their items."""
    table = get_object_or_404(Table, pk=table_id, branch__in=visible_branches(request))
    sessions = table_sessions(table.branch, table)
    guests = _guest_rows(sessions)
    return render(request, 'dashboard/orders_table.html', {
        'active_tab': 'orders',
        'table': table,
        'branch': table.branch,
        'is_takeaway': False,
        'guests': guests,
        'table_total': sum(g["subtotal"] for g in guests),
    })


@require_membership
def orders_table_takeaway(request):
    """Task 3.3 / B2 — the Takeaway "table": open guest sessions with no table."""
    sessions = _takeaway_sessions(visible_branches(request))
    guests = _guest_rows(sessions)
    return render(request, 'dashboard/orders_table.html', {
        'active_tab': 'orders',
        'table': None,
        'branch': None,
        'is_takeaway': True,
        'guests': guests,
        'table_total': sum(g["subtotal"] for g in guests),
    })


def _bill_context(request, table, sessions):
    """Shared context for the Split/Combine bill preview. `close_url` posts to
    Task 3.5's table_close/table_close_takeaway; `print_url` is Task 3.4's PDF
    export. Both routes exist now — these are plain hrefs (not {% url %}) so
    this page keeps working unchanged if either path is ever renamed."""
    mode = _bill_mode(request)
    table_path = f'table/{table.pk}' if table else 'table/takeaway'
    close_url = f'/dashboard/orders/{table_path}/close/'
    print_base_url = f'/dashboard/orders/{table_path}/bill/print/'
    context = {
        'active_tab': 'orders',
        'table': table,
        'branch': table.branch if table else None,
        'is_takeaway': table is None,
        'mode': mode,
        'close_url': close_url,
        'preview_url': print_base_url,
    }
    if mode == 'combine':
        context['combined_lines'] = _merge_session_lines(sessions)
        context['combined_total'] = (
            table_total(table.branch, table) if table
            else sum(session_subtotal(s) for s in sessions)
        )
    else:
        guests = _guest_rows(sessions)
        for row in guests:
            row['print_url'] = f'{print_base_url}{row["session"].pk}/'
        context['guests'] = guests
    return context


@require_membership
def orders_table_bill(request, table_id):
    """Task 3.3 / B3-B4 — Split/Combine bill preview for one table.

    Non-POS boundary: this only computes and previews a summary. No payment,
    no receipt storage, no order/session mutation happens here.
    """
    table = get_object_or_404(Table, pk=table_id, branch__in=visible_branches(request))
    sessions = table_sessions(table.branch, table)
    return render(request, 'dashboard/orders_bill.html', _bill_context(request, table, sessions))


@require_membership
def orders_table_bill_takeaway(request):
    """Task 3.3 / B3-B4 — Split/Combine bill preview for Takeaway."""
    sessions = _takeaway_sessions(visible_branches(request))
    return render(request, 'dashboard/orders_bill.html', _bill_context(request, None, sessions))


def _bill_pdf_context(table, sessions, mode, session_id=None):
    """Pure (request-free) context builder for the bill-summary PDF template
    (Task 3.4). Mirrors ``_bill_context``'s combine/split shapes so the PDF
    matches the on-screen preview, plus a ``single_guest`` shape for printing
    one guest's bill — Task 3.3's per-guest Print button links to
    ``<print_base_url><session.pk>/`` (a path segment, not a query param; see
    ``_bill_context``), so ``session_id`` here is resolved against this
    table's/takeaway's own already-scoped ``sessions`` list. That list is
    always produced by ``table_sessions``/``_takeaway_sessions``, which are
    themselves filtered to ``visible_branches`` by the caller — so a session
    id from another table or another company simply isn't in ``sessions``
    and this returns None (the view turns that into a 404), keeping the
    fail-closed tenancy boundary without a second lookup here.

    Returns None when ``session_id`` doesn't match any session in scope.
    """
    context = {
        'table': table,
        'branch': table.branch if table else None,
        'is_takeaway': table is None,
    }
    if session_id is not None:
        session = next((s for s in sessions if s.pk == session_id), None)
        if session is None:
            return None
        context['mode'] = 'split'
        context['single_guest'] = True
        context['guests'] = [{
            'session': session,
            'lines': session_lines(session),
            'subtotal': session_subtotal(session),
        }]
        if table is None:
            context['branch'] = session.branch
        return context

    context['mode'] = mode
    context['single_guest'] = False
    if mode == 'combine':
        context['combined_lines'] = _merge_session_lines(sessions)
        context['combined_total'] = (
            table_total(table.branch, table) if table
            else sum(session_subtotal(s) for s in sessions)
        )
    else:
        context['guests'] = _guest_rows(sessions)
    return context


def _bill_pdf_response(request, table, sessions, session_id):
    """Task 3.4 — render the bill-summary PDF and return it.

    Non-POS boundary: this only renders and returns a PDF from the same
    read-only billing helpers as the on-screen preview. No payment is taken,
    nothing is mutated, and no receipt is stored anywhere.
    """
    from django.http import HttpResponse
    from django.template.loader import render_to_string
    from .utils import render_html_to_pdf

    mode = _bill_mode(request)
    context = _bill_pdf_context(table, sessions, mode, session_id)
    if context is None:
        raise Http404('Guest session not found for this table.')
    context['venue_name'] = request.company.name
    context['generated_at'] = timezone.now()

    html = render_to_string('dashboard/bill_summary_pdf.html', context)
    pdf = render_html_to_pdf(html)
    resp = HttpResponse(pdf, content_type='application/pdf')
    label = table.label if table else 'takeaway'
    resp['Content-Disposition'] = f'inline; filename="bill-{label}.pdf"'
    return resp


@require_membership
def orders_table_bill_pdf(request, table_id, session_id=None):
    """Task 3.4 / B3-B4 print — read-only bill-summary PDF for one table."""
    table = get_object_or_404(Table, pk=table_id, branch__in=visible_branches(request))
    sessions = table_sessions(table.branch, table)
    return _bill_pdf_response(request, table, sessions, session_id)


@require_membership
def orders_table_bill_pdf_takeaway(request, session_id=None):
    """Task 3.4 print — read-only bill-summary PDF for Takeaway."""
    sessions = _takeaway_sessions(visible_branches(request))
    return _bill_pdf_response(request, None, sessions, session_id)


def _close_sessions(sessions):
    """Task 3.5 — close a table: sets closed_at on its open guest sessions.

    Non-POS boundary: this only closes sessions (frees the table + resets the
    label pool for the next guest). No payment, no receipt, and no Order row
    is created, deleted, or mutated here.
    """
    ids = [s.pk for s in sessions]
    if ids:
        GuestSession.objects.filter(pk__in=ids).update(closed_at=timezone.now())


@require_membership
@require_POST
def table_close(request, table_id):
    """Task 3.5 / B4 — "Close table": ends every open guest session at this
    table. Fail-closed: the table is resolved only within visible_branches,
    so a foreign-company table 404s rather than leaking existence."""
    table = get_object_or_404(Table, pk=table_id, branch__in=visible_branches(request))
    _close_sessions(table_sessions(table.branch, table))
    return redirect('dashboard:orders')


@require_membership
@require_POST
def table_close_takeaway(request):
    """Task 3.5 — "Close table" for the Takeaway group (table IS NULL)."""
    _close_sessions(_takeaway_sessions(visible_branches(request)))
    return redirect('dashboard:orders')


@require_membership
def orders_queue(request):
    status = request.GET.get('status', 'all')
    table_ids, want_takeaway = _parse_table_filter(request)
    return render(request, 'dashboard/_orders_queue.html', {
        'orders': _orders_for(
            Order.objects.filter(branch__in=visible_branches(request)),
            status, table_ids, want_takeaway),
        'show_branch': True, 'status_filter': status,
    })


@require_membership
def branch_orders_queue(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    status = request.GET.get('status', 'all')
    table_ids, want_takeaway = _parse_table_filter(request)
    return render(request, 'dashboard/_orders_queue.html', {
        'orders': _orders_for(branch.orders.all(), status, table_ids, want_takeaway),
        'show_branch': False, 'status_filter': status, 'branch': branch,
    })


@require_membership
def orders_table_groups(request):
    """Partial-render endpoint for by-table card groups. Honours ?tables= only."""
    branches = visible_branches(request)
    table_ids, want_takeaway = _parse_table_filter(request)
    cards, takeaway = _filtered_table_groups(branches, table_ids, want_takeaway)
    return render(request, "dashboard/_orders_table_groups.html", {
        "table_cards": cards, "takeaway_card": takeaway,
    })


@require_membership
def branch_orders_table_groups(request, slug):
    """Partial-render endpoint for by-table card groups on a specific branch. Honours ?tables= only."""
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    table_ids, want_takeaway = _parse_table_filter(request)
    cards, takeaway = _filtered_table_groups([branch], table_ids, want_takeaway)
    return render(request, "dashboard/_orders_table_groups.html", {
        "table_cards": cards, "takeaway_card": takeaway,
    })


def orders_payload(company_id, branch_ids, after_id):
    """Sync, async-safe: explicit company filter (no contextvar reliance)."""
    qs = Order.all_objects.filter(company_id=company_id, pk__gt=after_id).select_related('guest_session')
    if branch_ids is not None:
        qs = qs.filter(branch_id__in=branch_ids)
    qs = qs.order_by('pk')
    events, max_id = [], after_id
    for o in qs:
        guest_label = o.guest_session.display_name if o.guest_session else '—'
        events.append(f"data: #{o.number} {o.status} {guest_label}\n\n")
        max_id = o.pk
    return events, max_id


def latest_order_id(company_id, branch_ids):
    """Newest order id in scope, 0 if none. Async-safe like orders_payload."""
    qs = Order.all_objects.filter(company_id=company_id)
    if branch_ids is not None:
        qs = qs.filter(branch_id__in=branch_ids)
    return qs.order_by('-pk').values_list('pk', flat=True).first() or 0


async def _order_event_stream(company_id, branch_ids, once):
    # The page re-fetches its whole list on every message, so past orders are
    # not replayed: that sent hundreds of requests at once and used up the
    # database connections. One "sync" on connect covers whatever arrived
    # between the page render (or a dropped connection) and now.
    after_id = 0
    if not once:
        after_id = await sync_to_async(latest_order_id)(company_id, branch_ids)
        yield b'data: sync\n\n'
    while True:
        events, after_id = await sync_to_async(orders_payload)(company_id, branch_ids, after_id)
        for e in events:
            yield e.encode()
        if once:
            return
        await asyncio.sleep(2)


@require_membership
def orders_stream(request):
    once = request.GET.get('once') == '1'
    m = request.membership
    if request.user.is_superuser or (m and m.is_owner):
        branch_ids = None
    else:
        branch_ids = list(visible_branches(request).values_list('pk', flat=True))
    return StreamingHttpResponse(
        _order_event_stream(request.company.id, branch_ids, once),
        content_type='text/event-stream')


@require_membership
def branch_orders_stream(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    once = request.GET.get('once') == '1'
    return StreamingHttpResponse(
        _order_event_stream(request.company.id, [branch.id], once),
        content_type='text/event-stream')


@require_membership
def order_detail(request, pk):
    """Single-order detail — reachable from any flat-list card. Built purely
    from Order/OrderItem: unlike the by-table screen, it needs no table or
    GuestSession, so it opens a walk-in order and a takeaway order whose
    guest session has since closed just as well as a live one."""
    order = get_object_or_404(Order, pk=pk)
    if not ensure_can_manage_branch(request, order.branch):
        return forbidden(request)
    return render(request, 'dashboard/order_detail.html', {
        'active_tab': 'orders',
        'order': order,
        'branch': order.branch,
    })


@require_membership
def order_bill_pdf(request, pk):
    """Printable bill for a SINGLE order — Janak asked for this on the order
    detail screen, for every kind of order. Fully additive: built straight
    from Order/OrderItem, so it needs no GuestSession or Table and never
    touches the existing table/takeaway split-or-combine bill (_bill_context /
    _bill_pdf_context / _bill_pdf_response / bill_summary_pdf.html) — that
    flow is unchanged for every existing client.
    """
    from django.http import HttpResponse
    from django.template.loader import render_to_string
    from .utils import render_html_to_pdf

    order = get_object_or_404(Order, pk=pk)
    if not ensure_can_manage_branch(request, order.branch):
        return forbidden(request)
    html = render_to_string('dashboard/order_bill_pdf.html', {
        'order': order,
        'branch': order.branch,
        'venue_name': request.company.name,
        'generated_at': timezone.now(),
    })
    pdf = render_html_to_pdf(html)
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'inline; filename="bill-order-{order.number}.pdf"'
    return resp


@require_membership
@require_POST
def order_serve(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if not ensure_can_manage_branch(request, order.branch):
        return forbidden(request)
    if order.status == Order.STATUS_NEW:
        order.status = Order.STATUS_SERVED
        order.save(update_fields=['status', 'updated_at'])
    return redirect(request.META.get('HTTP_REFERER') or 'dashboard:orders')


@require_membership
@require_POST
def tables_add(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    label = request.POST.get('label', '').strip()
    if label:
        Table.objects.create(branch=branch, label=label)
    return redirect('dashboard:branch_qr', slug=branch.slug)


@require_membership
@require_POST
def tables_bulk(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    try:
        start = int(request.POST.get('start', ''))
        end = int(request.POST.get('end', ''))
    except ValueError:
        return redirect('dashboard:branch_qr', slug=branch.slug)
    if start <= end and (end - start + 1) <= 200:
        existing = set(Table.objects.filter(branch=branch).values_list('label', flat=True))
        for n in range(start, end + 1):
            if str(n) not in existing:
                Table.objects.create(branch=branch, label=str(n), display_order=n)
    return redirect('dashboard:branch_qr', slug=branch.slug)


@require_membership
@require_POST
def table_edit(request, slug, code):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    table = get_object_or_404(Table, code=code, branch=branch)
    label = request.POST.get('label', '').strip()
    if label:
        table.label = label
        table.save(update_fields=['label'])
    return redirect('dashboard:branch_qr', slug=branch.slug)


@require_membership
@require_POST
def table_delete(request, slug, code):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    get_object_or_404(Table, code=code, branch=branch).delete()
    return redirect('dashboard:branch_qr', slug=branch.slug)


@require_membership
def table_qr(request, slug, code):
    from django.http import HttpResponse
    from .utils import (render_table_poster_png, render_table_qr_pdf,
                        request_base_url, table_qr_url)
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    table = get_object_or_404(Table, code=code, branch=branch)
    base_url = request_base_url(request)
    fmt = request.GET.get('format', '')
    if fmt == 'pdf':
        pdf = render_table_qr_pdf(base_url, branch, [table])
        resp = HttpResponse(pdf, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="qr-{branch.slug}-table-{table.code}.pdf"'
        return resp
    if fmt == 'png':
        png = render_table_poster_png(base_url, branch, table)
        resp = HttpResponse(png, content_type='image/png')
        resp['Content-Disposition'] = f'attachment; filename="qr-{branch.slug}-table-{table.code}.png"'
        return resp
    # No format: a real page with dashboard chrome. Returning the bare image
    # here replaced the whole dashboard with an untitled picture and left the
    # operator with nothing but the browser back button.
    return render(request, 'dashboard/qr/preview.html', {
        'active_tab': 'branches', 'branch_tab': 'qr', 'branch': branch,
        'table': table,
        'title': table.label,
        'image_url': f"{request.path}?format=png",
        'png_url': f"{request.path}?format=png",
        'pdf_url': f"{request.path}?format=pdf",
        'menu_url': table_qr_url(base_url, branch, table),
    })


@require_membership
def tables_qr_pdf(request, slug):
    from django.http import HttpResponse
    from .utils import render_table_qr_pdf, request_base_url
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    pdf = render_table_qr_pdf(request_base_url(request), branch, list(branch.tables.all()))
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="qr-{branch.slug}-tables.pdf"'
    return resp


def _next_order(qs):
    return (qs.aggregate(models.Max('display_order'))['display_order__max'] or -1) + 1


@require_membership
@require_POST
def branch_category_add(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    cat = get_object_or_404(Category, pk=request.POST.get('category_id'))
    bc, created = BranchCategory.objects.get_or_create(
        branch=branch, category=cat,
        defaults={'display_order': _next_order(branch.branch_categories)})
    return JsonResponse({'id': bc.pk, 'category_id': cat.pk, 'created': created})


@require_membership
@require_POST
def branch_category_remove(request, slug, pk):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    bc = get_object_or_404(BranchCategory, pk=pk, branch=branch)
    cat_id = bc.category_id
    BranchItemPlacement.objects.filter(branch=branch, category_id=cat_id).delete()
    BranchSubCategory.objects.filter(
        branch=branch, sub_category__category_id=cat_id).delete()
    bc.delete()
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def branch_subcategory_add(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    sub = get_object_or_404(SubCategory, pk=request.POST.get('sub_category_id'))
    BranchCategory.objects.get_or_create(
        branch=branch, category=sub.category,
        defaults={'display_order': _next_order(branch.branch_categories)})
    bsc, created = BranchSubCategory.objects.get_or_create(
        branch=branch, sub_category=sub,
        defaults={'display_order': _next_order(branch.branch_subcategories)})
    return JsonResponse({'id': bsc.pk, 'sub_category_id': sub.pk, 'created': created})


@require_membership
@require_POST
def branch_subcategory_remove(request, slug, pk):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    bsc = get_object_or_404(BranchSubCategory, pk=pk, branch=branch)
    BranchItemPlacement.objects.filter(
        branch=branch, sub_category_id=bsc.sub_category_id).delete()
    bsc.delete()
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def branch_placements_add(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    cat = get_object_or_404(Category, pk=request.POST.get('category_id'))
    sub_id = request.POST.get('sub_category_id') or None
    sub = get_object_or_404(SubCategory, pk=sub_id) if sub_id else None
    BranchCategory.objects.get_or_create(
        branch=branch, category=cat,
        defaults={'display_order': _next_order(branch.branch_categories)})
    if sub:
        BranchSubCategory.objects.get_or_create(
            branch=branch, sub_category=sub,
            defaults={'display_order': _next_order(branch.branch_subcategories)})
    created = []
    for raw in request.POST.getlist('item_ids'):
        try:
            item = MenuItem.objects.get(pk=int(raw))
        except (ValueError, MenuItem.DoesNotExist):
            continue
        pl, was_new = BranchItemPlacement.objects.get_or_create(
            branch=branch, menu_item=item, category=cat, sub_category=sub,
            defaults={'display_order': _next_order(branch.placements)})
        if was_new:
            created.append(pl.pk)
    return JsonResponse({'created': created})


@require_membership
@require_POST
def branch_placement_remove(request, slug, pk):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    get_object_or_404(BranchItemPlacement, pk=pk, branch=branch).delete()
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def branch_reorder(request, slug):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    level = request.POST.get('level')
    model = {'category': BranchCategory, 'subcategory': BranchSubCategory,
             'placement': BranchItemPlacement}.get(level)
    if model is None:
        return JsonResponse({'error': 'bad level'}, status=400)
    ids = [int(x) for x in request.POST.get('ids', '').split(',') if x.strip().isdigit()]
    for order, pk in enumerate(ids):
        model.objects.filter(pk=pk, branch=branch).update(display_order=order)
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def branch_clone(request, slug):
    target = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, target):
        return forbidden(request)
    source = get_object_or_404(Branch, slug=request.POST.get('source'))
    if not ensure_can_manage_branch(request, source):
        return forbidden(request)
    raw = request.POST.get('category_ids', '').strip()
    cat_ids = [int(x) for x in raw.split(',') if x.strip().isdigit()] if raw else None

    def keep_cat(cid):
        return cat_ids is None or cid in cat_ids

    # Wipe overlapping target categories first so clone is a clean copy of the scope.
    src_cats = [bc for bc in source.branch_categories.all() if keep_cat(bc.category_id)]
    cids = [bc.category_id for bc in src_cats]
    BranchItemPlacement.objects.filter(branch=target, category_id__in=cids).delete()
    BranchSubCategory.objects.filter(branch=target, sub_category__category_id__in=cids).delete()
    BranchCategory.objects.filter(branch=target, category_id__in=cids).delete()

    for bc in src_cats:
        BranchCategory.objects.create(branch=target, category_id=bc.category_id,
                                      display_order=bc.display_order)
    for bsc in source.branch_subcategories.select_related('sub_category'):
        if keep_cat(bsc.sub_category.category_id):
            BranchSubCategory.objects.create(branch=target, sub_category_id=bsc.sub_category_id,
                                             display_order=bsc.display_order)
    item_ids = set()
    for pl in source.placements.all():
        if keep_cat(pl.category_id):
            BranchItemPlacement.objects.create(
                branch=target, menu_item_id=pl.menu_item_id, category_id=pl.category_id,
                sub_category_id=pl.sub_category_id, display_order=pl.display_order)
            item_ids.add(pl.menu_item_id)
    for bmi in source.branch_items.filter(menu_item_id__in=item_ids):
        BranchMenuItem.objects.update_or_create(
            branch=target, menu_item_id=bmi.menu_item_id,
            defaults={'price_override': bmi.price_override})
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def branch_item_price(request, slug, pk):
    branch = get_object_or_404(Branch, slug=slug)
    if not ensure_can_manage_branch(request, branch):
        return forbidden(request)
    item = get_object_or_404(MenuItem, pk=pk)
    bmi, _ = BranchMenuItem.objects.get_or_create(branch=branch, menu_item=item)
    price_str = request.POST.get('price', '').strip()
    if price_str:
        try:
            val = int(price_str)
        except ValueError:
            return JsonResponse({'error': 'Invalid price'}, status=400)
        if val <= 0:
            return JsonResponse({'error': 'Price must be a positive integer'}, status=400)
        bmi.price_override = val
    else:
        bmi.price_override = None
    bmi.save(update_fields=['price_override'])
    return JsonResponse({'price_override': bmi.price_override})


# --- Web Push subscription management -------------------------------------
# Opt-in is per device: each browser registers its own endpoint, so enabling
# notifications on a phone does not enable them on the till.

@require_membership
@require_POST
def push_subscribe(request):
    from menu.models import PushSubscription
    try:
        body = json.loads(request.body or '{}')
        endpoint = body['endpoint']
        keys = body['keys']
        p256dh, auth = keys['p256dh'], keys['auth']
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({'error': 'invalid subscription'}, status=400)

    # The endpoint is globally unique, so re-subscribing the same browser must
    # update the existing row — otherwise a user who toggles off and on again
    # collects duplicate rows and gets notified twice per order.
    PushSubscription.all_objects.update_or_create(
        endpoint=endpoint,
        defaults={'company': request.company, 'user': request.user,
                  'p256dh': p256dh, 'auth': auth},
    )
    return JsonResponse({'ok': True})


@require_membership
@require_POST
def push_unsubscribe(request):
    from menu.models import PushSubscription
    try:
        endpoint = json.loads(request.body or '{}')['endpoint']
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({'error': 'invalid subscription'}, status=400)
    # Scoped to the caller: an endpoint is unguessable, but a subscription is
    # still only ever the owning user's to remove.
    PushSubscription.all_objects.filter(
        endpoint=endpoint, user=request.user, company=request.company).delete()
    return JsonResponse({'ok': True})


@require_membership
def push_key(request):
    """Current VAPID public key, for the service worker.

    The SW has no template context, so it cannot be handed the key at render
    time — it fetches it here when the browser rotates a subscription behind
    our back (`pushsubscriptionchange`).
    """
    return JsonResponse({'key': django_settings.VAPID_PUBLIC_KEY})
