import re

from django.db.models import Q
from django.utils.text import slugify


EMIRATE_FILTER_ALIASES = {
    'abudhabi': 'abudhabi',
    'dubai': 'dubai',
    'sharjah': 'sharjah',
    'ajman': 'ajman',
    'rasalkhaimah': 'rasalkhaimah',
    'fujairah': 'fujairah',
    'ummalquwain': 'ummAlquwain',
}


def emirate_filter_q(value):
    """Match any stored emirate representation for a slug/name.

    Initiatives store emirate values like ``abudhabi`` while emirate CMS slugs
    look like ``abu-dhabi``. Normalising both sides makes filtering by either
    work. Federal ``all`` initiatives are included for every emirate.
    """
    raw = str(value or '').strip()
    key = re.sub(r'[^a-z0-9]', '', raw.lower())
    if key == 'all':
        return Q(emirates__iexact='all')

    q = Q(emirates__iexact='all')
    canonical = EMIRATE_FILTER_ALIASES.get(key)
    if canonical:
        q |= Q(emirates__iexact=canonical)
    elif raw:
        q |= Q(emirates__iexact=raw)
    return q


def unique_slug(model, value, instance_pk=None):
    slug = slugify(value) or 'item'
    base = slug
    counter = 1
    qs = model.objects.filter(slug=slug)
    if instance_pk:
        qs = qs.exclude(pk=instance_pk)
    while qs.exists():
        slug = f'{base}-{counter}'
        counter += 1
        qs = model.objects.filter(slug=slug)
        if instance_pk:
            qs = qs.exclude(pk=instance_pk)
    return slug