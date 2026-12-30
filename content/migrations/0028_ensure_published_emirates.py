from django.db import migrations
from django.db.models import Q


EMIRATES = [
    {
        'slug': 'abu-dhabi',
        'emirates_name': 'Abu Dhabi',
        'emirates_name_ar': 'أبوظبي',
        'title': 'Abu Dhabi - Marriage Support & Family Programs',
        'description': 'Abu Dhabi, the capital of the UAE, offers the widest range of government-backed marriage funds, family development programs, and expert pre-marital counseling across the emirate.',
        'center_count': '18 centers',
        'service_centers': 18,
        'contact_phone': '800 22 33',
        'website_url': 'https://www.visitabudhabi.ae',
        'image': 'https://images.unsplash.com/photo-1512453979798-5ea266f8880c?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'dubai',
        'emirates_name': 'Dubai',
        'emirates_name_ar': 'دبي',
        'title': 'Dubai - Modern Family & Counseling Hub',
        'description': 'Dubai combines a modern global community with developed authorities and a wide network of private counseling centers devoted to family well-being.',
        'center_count': '22 centers',
        'service_centers': 22,
        'contact_phone': '800 44 55',
        'website_url': 'https://www.visitdubai.com',
        'image': 'https://images.unsplash.com/photo-1518684079-3c830dcef090?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'sharjah',
        'emirates_name': 'Sharjah',
        'emirates_name_ar': 'الشارقة',
        'title': 'Sharjah - Heritage & Family Well-being',
        'description': 'Sharjah, the cultural capital, is home to heritage-focused family initiatives, educational programs, and social cohesion projects that strengthen marriage bonds.',
        'center_count': '14 centers',
        'service_centers': 14,
        'contact_phone': '800 66 77',
        'website_url': 'https://www.sharjah.gov.ae',
        'image': 'https://images.unsplash.com/photo-1584551246679-0daf3d275d0f?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'ajman',
        'emirates_name': 'Ajman',
        'emirates_name_ar': 'عجمان',
        'title': 'Ajman - Growing Community Support',
        'description': 'Ajman, a close-knit and fast-growing emirate, provides accessible marriage support programs, counseling services, and helpful community development initiatives.',
        'center_count': '8 centers',
        'service_centers': 8,
        'contact_phone': '800 88 99',
        'website_url': 'https://www.ajman.ae',
        'image': 'https://images.unsplash.com/photo-1465414829459-d228b58caf6e?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'umm-al-quwain',
        'emirates_name': 'Umm Al-Quwain',
        'emirates_name_ar': 'أم القيوين',
        'title': 'Umm Al Quwain - Personalized Family Guidance',
        'description': 'Umm Al Quwain, a peaceful emirate, offers personalized family guidance, emerging marriage support programs, and carefully tailored community resources for local families.',
        'center_count': '5 centers',
        'service_centers': 5,
        'contact_phone': '800 11 22',
        'website_url': 'https://www.moec.gov.ae',
        'image': 'https://images.unsplash.com/photo-1528702748617-c64d49f918af?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'ras-al-khaimah',
        'emirates_name': 'Ras Al Khaimah',
        'emirates_name_ar': 'رأس الخيمة',
        'title': 'Ras Al Khaimah - Northern Family Programs',
        'description': 'Ras Al Khaimah offers strong community development programs, dedicated family guidance services, and reliable local marriage support within a scenic northern setting.',
        'center_count': '9 centers',
        'service_centers': 9,
        'contact_phone': '800 33 44',
        'website_url': 'https://www.rak.ae',
        'image': 'https://images.unsplash.com/photo-1571896349842-33c89424de2d?q=80&w=900&auto=format&fit=crop',
    },
    {
        'slug': 'fujairah',
        'emirates_name': 'Fujairah',
        'emirates_name_ar': 'الفجيرة',
        'title': 'Fujairah - Coastal Family Services',
        'description': 'Fujairah, a scenic coastal emirate, provides family support services, community resources, and personalized counseling programs that promote healthy, lasting relationships.',
        'center_count': '6 centers',
        'service_centers': 6,
        'contact_phone': '800 55 66',
        'website_url': 'https://www.fujairah.ae',
        'image': 'https://images.unsplash.com/photo-1587474260584-136574528ed5?q=80&w=900&auto=format&fit=crop',
    },
]


def ensure_published_emirates(apps, schema_editor):
    Emirate = apps.get_model('content', 'Emirate')

    for data in EMIRATES:
        existing = (
            Emirate.objects.filter(
                Q(slug=data['slug']) | Q(emirates_name__iexact=data['emirates_name'])
            )
            .order_by('created_at')
            .first()
        )

        if existing is None:
            Emirate.objects.create(**data, status='Published')
            continue

        changed = []
        if existing.status != 'Published':
            existing.status = 'Published'
            changed.append('status')

        if existing.slug != data['slug'] and not Emirate.objects.filter(slug=data['slug']).exclude(pk=existing.pk).exists():
            existing.slug = data['slug']
            changed.append('slug')

        # Fill in blank content only; never overwrite what the client authored.
        for field in (
            'emirates_name_ar', 'title', 'description', 'center_count',
            'service_centers', 'contact_phone', 'website_url', 'image',
        ):
            if not getattr(existing, field):
                setattr(existing, field, data[field])
                changed.append(field)

        if changed:
            existing.save(update_fields=changed)


class Migration(migrations.Migration):

    dependencies = [
        ('content', '0027_all_emirates_initiative_stage_ongoing_home'),
    ]

    operations = [
        migrations.RunPython(ensure_published_emirates, migrations.RunPython.noop),
    ]
