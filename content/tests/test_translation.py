"""
Tests for the bilingual translation engine (content/translation.py) and its
wiring in models, public serializers and the admin retranslate endpoint.

Covers the confirmed production bugs and the required behaviors:
- human Arabic is never overwritten (unless force_human is explicit)
- missing Arabic is translated and persisted exactly once
- successful translations are cached and the provider is not re-called
- failed provider results are NOT retained as long-lived successes
- cache TTL comes from TRANSLATION_CACHE_TTL
- changing English invalidates the translation cache
- retry works; force/force_human semantics are explicit
- English API mode stays correct
"""
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from content.models import (AboutContent, Category, ContactContent, FooterContent, HomepageContent, Initiative, NewsArticle, PagePresentation, Short)
from content.translation import (
    clear_provider_down_marker,
    clear_failure_marker,
    clear_translation_cache,
    get_translated,
    is_english_machine_generated,
    is_machine_generated,
    persist_translation,
    retranslate_object,
    translate_text,
    _cache_key,
)

FAKE_ARABIC = 'نص عربي تجريبي'
FAKE_ARABIC_2 = 'نص عربي آخر'


# The engine translates in one batched request first and only falls back to the
# per-text provider for misses. These tests exercise the per-text contract, so
# the batch path is disabled here; BatchTranslationTests covers it directly.
no_batch = mock.patch(
    'content.translation._translate_batch_google',
    new=lambda texts, source, target: {},
)


def _fake_provider_result(text, source='en', target='ar'):
    return FAKE_ARABIC


@no_batch
class TranslationServiceTests(TestCase):
    """Core engine behaviors (translate_text / persist_translation)."""

    def setUp(self):
        cache.clear()

    def test_failure_is_not_cached_as_success(self):
        """A failed provider call returns English but caches no success entry."""
        with mock.patch(
            'content.translation._call_providers', return_value=None
        ) as provider:
            result = translate_text('Hello world')

        self.assertEqual(result, 'Hello world')
        provider.assert_called_once()
        self.assertIsNone(cache.get(_cache_key('Hello world', 'en', 'ar')))

    def test_failed_result_retries_after_failure_marker_expires(self):
        """The failure marker is short-lived; a later attempt calls the provider."""
        with mock.patch(
            'content.translation._call_providers', return_value=None
        ) as provider:
            first = translate_text('Hello world')
            second = translate_text('Hello world')  # failure marker active
            self.assertEqual(first, 'Hello world')
            self.assertEqual(second, 'Hello world')

        # Clear the short-lived failure marker -> engine may call provider again.
        clear_failure_marker('Hello world')
        clear_provider_down_marker()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            self.assertEqual(translate_text('Hello world'), FAKE_ARABIC)

    def test_success_is_cached_with_settings_ttl(self):
        """Successful results are cached once with the configured TTL."""
        with override_settings(TRANSLATION_CACHE_TTL=123):
            with mock.patch(
                'content.translation._call_providers', return_value=FAKE_ARABIC
            ) as provider:
                with mock.patch('content.translation.cache.set') as cache_set:
                    self.assertEqual(translate_text('Hello world'), FAKE_ARABIC)
        provider.assert_called_once()
        args, kwargs = cache_set.call_args
        self.assertEqual(args[0], _cache_key('Hello world', 'en', 'ar'))
        self.assertEqual(args[1], FAKE_ARABIC)
        self.assertEqual(args[2], 123)

    def test_cached_success_does_not_call_provider_again(self):
        """A cached successful translation short-circuits the provider call."""
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            translate_text('Hello world')

        with mock.patch(
            'content.translation._call_providers'
        ) as provider:
            self.assertEqual(translate_text('Hello world'), FAKE_ARABIC)
            provider.assert_not_called()

    def test_clear_translation_cache_forces_provider_recall(self):
        cache.set(_cache_key('Hello world', 'en', 'ar'), FAKE_ARABIC, 300)
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC_2
        ) as provider:
            clear_translation_cache('Hello world')
            self.assertEqual(translate_text('Hello world'), FAKE_ARABIC_2)
            provider.assert_called_once()

    def test_get_translated_english_mode_translates_missing_english(self):
        """target=en generates English from Arabic when English is missing.

        Arabic is the canonical source on this platform, so English mode must
        translate rather than fall back to showing Arabic.
        """
        with mock.patch(
            'content.translation._call_providers', return_value='English'
        ) as provider:
            self.assertEqual(get_translated('عربي', 'English', 'en'), 'English')
            self.assertEqual(get_translated('عربي', '', 'en'), 'English')
        provider.assert_called_once()

    def test_get_translated_arabic_mode_falls_back_to_engine(self):
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            self.assertEqual(get_translated('', 'English', 'ar'), FAKE_ARABIC)


@no_batch
class PersistTranslationTests(TestCase):
    """translate-once-and-persist behaviors on real models."""

    def setUp(self):
        cache.clear()

    def _make_short(self, **kwargs):
        return Short.objects.create(
            video_title='A great video',
            slug='a-great-video',
            status='Published',
            **kwargs,
        )

    def test_missing_arabic_is_translated_and_persisted_once(self):
        short = self._make_short()
        self.assertEqual(short.video_title_ar, '')

        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            value = persist_translation(short, 'video_title', 'video_title_ar')

        self.assertEqual(value, FAKE_ARABIC)
        provider.assert_called_once()

        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, FAKE_ARABIC)
        self.assertTrue(is_machine_generated(short, 'video_title_ar'))

        # Second read: no provider call, value comes from the stored field.
        with mock.patch(
            'content.translation._call_providers'
        ) as provider_again:
            value_again = persist_translation(short, 'video_title', 'video_title_ar')
        self.assertEqual(value_again, FAKE_ARABIC)
        provider_again.assert_not_called()

    def test_human_arabic_is_never_overwritten(self):
        short = self._make_short(video_title_ar='كتبها الإنسان')
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            value = persist_translation(short, 'video_title', 'video_title_ar')
        self.assertEqual(value, 'كتبها الإنسان')
        provider.assert_not_called()
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, 'كتبها الإنسان')
        self.assertFalse(is_machine_generated(short, 'video_title_ar'))

    def test_machine_arabic_kept_without_force(self):
        short = self._make_short(video_title_ar=FAKE_ARABIC)
        # Field already machine-generated; non-force call keeps it.
        short.ar_is_machine = {'video_title_ar': True}
        with mock.patch('content.translation._call_providers') as provider:
            value = persist_translation(short, 'video_title', 'video_title_ar')
        self.assertEqual(value, FAKE_ARABIC)
        provider.assert_not_called()

    def test_force_regenerates_machine_arabic(self):
        short = self._make_short(video_title_ar=FAKE_ARABIC)
        short.ar_is_machine = {'video_title_ar': True}
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC_2
        ) as provider:
            retranslate_object(short, force=True)
        provider.assert_called()
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, FAKE_ARABIC_2)

    def test_force_does_not_touch_human_arabic(self):
        short = self._make_short(video_title_ar='كتبها الإنسان')
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            retranslate_object(short, force=True)
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, 'كتبها الإنسان')

    def test_force_human_overwrites_human_arabic_explicitly(self):
        short = self._make_short(video_title_ar='كتبها الإنسان')
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            retranslate_object(short, force_human=True)
        provider.assert_called()
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, FAKE_ARABIC)
        self.assertTrue(is_machine_generated(short, 'video_title_ar'))

    def test_failed_translation_not_persisted(self):
        short = self._make_short()
        with mock.patch(
            'content.translation._call_providers', return_value=None
        ) as provider:
            value = persist_translation(short, 'video_title', 'video_title_ar')
        self.assertEqual(value, 'A great video')  # English fallback, not stored
        provider.assert_called_once()
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, '')
        self.assertEqual(short.ar_is_machine, {})

    def test_changing_english_invalidates_cache(self):
        """Saving a record with changed English drops stale translation entries."""
        short = self._make_short()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            persist_translation(short, 'video_title', 'video_title_ar')
        self.assertIsNotNone(cache.get(_cache_key('A great video', 'en', 'ar')))

        short.video_title = 'A renamed video'
        short.save()
        self.assertIsNone(cache.get(_cache_key('A great video', 'en', 'ar')))

        # New English is translated fresh on the next read.
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC_2
        ) as provider:
            persist_translation(short, 'video_title', 'video_title_ar')
        provider.assert_called_once()
        short.refresh_from_db()
        self.assertEqual(short.video_title_ar, FAKE_ARABIC_2)
        self.assertTrue(is_machine_generated(short, 'video_title_ar'))


@no_batch
class AdminRetranslateEndpointTests(TestCase):
    """POST /api/admin/retranslate (JWT-protected)."""

    def setUp(self):
        cache.clear()
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.user = User.objects.create_user(
            email='admin@example.com', password='secret-pass-123'
        )
        self.article = NewsArticle.objects.create(
            slug='news-1', article_title='A news title', status='Published'
        )

    def _login(self):
        """Return an authenticated APIClient.

        Uses force_authenticate directly: Django 5.0's debug-page rendering
        crashes under Python 3.14, so any failed JWT login attempt inside the
        test client would blow up before assertions run.
        """
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.user)
        return client

    def test_retry_translates_blank_fields(self):
        client = self._login()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            clear_provider_down_marker()
            res = client.post(
                '/api/admin/retranslate',
                {'model': 'news', 'id': str(self.article.pk)},
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        provider.assert_called()
        self.article.refresh_from_db()
        self.assertEqual(self.article.article_title_ar, FAKE_ARABIC)

    def test_retry_without_force_keeps_human_arabic(self):
        self.article.article_title_ar = 'كتبها المحرر'
        self.article.save()
        with mock.patch('content.translation._call_providers') as provider:
            client = self._login()
            res = client.post(
                '/api/admin/retranslate',
                {'model': 'news', 'id': str(self.article.pk), 'force': True},
                format='json',
            )
        provider.assert_not_called()
        self.article.refresh_from_db()
        self.assertEqual(self.article.article_title_ar, 'كتبها المحرر')

    def test_force_human_is_explicit_and_overwrites(self):
        self.article.article_title_ar = 'كتبها المحرر'
        self.article.save()
        client = self._login()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ):
            res = client.post(
                '/api/admin/retranslate',
                {'model': 'news', 'id': str(self.article.pk), 'force_human': True},
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        self.article.refresh_from_db()
        self.assertEqual(self.article.article_title_ar, FAKE_ARABIC)
        self.assertTrue(is_machine_generated(self.article, 'article_title_ar'))

    def test_unknown_model_returns_400(self):
        client = self._login()
        res = client.post(
            '/api/admin/retranslate', {'model': 'nope'}, format='json'
        )
        self.assertEqual(res.status_code, 400)

    def test_retry_clears_provider_down_marker(self):
        """The endpoint resets the circuit breaker so a retry really retries."""
        from content.translation import _provider_down_key

        cache.set(_provider_down_key(), True, 60)
        client = self._login()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            res = client.post(
                '/api/admin/retranslate',
                {'model': 'news', 'id': str(self.article.pk)},
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        provider.assert_called()


@no_batch
class AdminSerializerMachineFlagTests(TestCase):
    """The admin serializers expose read-only `<key>IsMachine` flags.

    These flags power the dashboard's Human/Machine/Missing translation status
    and must never trigger translation or persistence on their own.
    """

    def setUp(self):
        cache.clear()

    def test_machine_arabic_reported_true(self):
        from content.admin_serializers import ShortAdminSerializer

        short = Short.objects.create(
            video_title='A great video',
            slug='a-great-video',
            status='Published',
            video_title_ar=FAKE_ARABIC,
            ar_is_machine={'video_title_ar': True},
        )
        data = ShortAdminSerializer(short).data
        self.assertEqual(data['videoTitleAr'], FAKE_ARABIC)
        self.assertTrue(data['videoTitleArIsMachine'])

    def test_human_arabic_reported_false(self):
        from content.admin_serializers import ShortAdminSerializer

        short = Short.objects.create(
            video_title='A great video',
            slug='a-great-video',
            status='Published',
            video_title_ar='كتبها الإنسان',
        )
        data = ShortAdminSerializer(short).data
        self.assertFalse(data['videoTitleArIsMachine'])

    def test_blank_arabic_reported_false_and_not_persisted(self):
        from content.admin_serializers import ShortAdminSerializer

        short = Short.objects.create(
            video_title='A great video', slug='a-great-video', status='Published'
        )
        with mock.patch('content.translation._call_providers') as provider:
            data = ShortAdminSerializer(short).data
        provider.assert_not_called()
        self.assertFalse(data['videoTitleArIsMachine'])
        self.assertEqual(data['videoTitleAr'], '')

    def test_category_ar_field_override(self):
        from content.admin_serializers import CategoryAdminSerializer

        category = Category.objects.create(
            name='Health',
            name_ar=FAKE_ARABIC,
            ar_is_machine={'name_ar': True},
        )
        data = CategoryAdminSerializer(category).data
        self.assertEqual(data['categoryAr'], FAKE_ARABIC)
        self.assertTrue(data['categoryArIsMachine'])


@no_batch
class SingletonPageContentTests(TestCase):
    """PERSIST_BLANK_AR behavior on AboutContent via the serializer flag layer."""

    def setUp(self):
        cache.clear()
        AboutContent.objects.create(
            title='About Alia', description='We help families.'
        )

    def test_blank_arabic_persisted_on_first_serialization(self):
        from content.public_serializers import AboutContentSerializer

        obj = AboutContent.objects.first()
        with mock.patch(
            'content.translation._call_providers', return_value=FAKE_ARABIC
        ) as provider:
            data = AboutContentSerializer(obj).data
        self.assertEqual(data['titleAr'], FAKE_ARABIC)
        self.assertTrue(data['titleArIsMachine'])
        provider.assert_called()

        obj.refresh_from_db()
        self.assertEqual(obj.title_ar, FAKE_ARABIC)
        self.assertTrue(is_machine_generated(obj, 'title_ar'))


@no_batch
class ArabicFirstContentTests(TestCase):
    """Arabic-only admin input must produce readable English everywhere.

    The platform is authored in Arabic: the admin types Arabic and expects the
    English site to render generated English, not the untranslated Arabic
    fallback.
    """

    def setUp(self):
        cache.clear()

    def _fake_en(self, text, source='ar', target='en'):
        return f'EN[{text[:20]}]'

    def _fake_ar(self, text, source='en', target='ar'):
        return f'AR[{text[:20]}]'

    def test_public_homepage_fills_missing_english(self):
        from content.public_serializers import HomepageContentSerializer

        homepage = HomepageContent.objects.create(
            hero_title_ar=FAKE_ARABIC,
            hero_subtitle_ar=FAKE_ARABIC_2,
            cta_title_ar=FAKE_ARABIC,
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = HomepageContentSerializer(homepage).data

        self.assertTrue(data['heroTitle'].startswith('EN['))
        self.assertTrue(data['heroSubtitle'].startswith('EN['))
        self.assertTrue(data['ctaTitle'].startswith('EN['))
        self.assertTrue(data['heroTitleIsMachine'])

        homepage.refresh_from_db()
        self.assertTrue(homepage.hero_title.startswith('EN['))
        self.assertTrue(is_english_machine_generated(homepage, 'hero_title'))
        # The Arabic source is untouched.
        self.assertEqual(homepage.hero_title_ar, FAKE_ARABIC)

    def test_public_footer_fills_missing_english(self):
        from content.public_serializers import FooterContentSerializer

        footer = FooterContent.objects.create(
            brand_text_ar=FAKE_ARABIC,
            copyright_text_ar=FAKE_ARABIC_2,
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = FooterContentSerializer(footer).data

        self.assertTrue(data['brandText'].startswith('EN['))
        self.assertTrue(data['copyrightText'].startswith('EN['))

    def test_public_content_fills_every_missing_english_field(self):
        """Not just the first field: every pair, for every content type."""
        from content import public_serializers as P

        short = Short.objects.create(
            video_title_ar=FAKE_ARABIC,
            description_ar=FAKE_ARABIC_2,
            speaker_ar='متحدث',
            slug='arabic-first-short',
            status='Published',
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = P.ShortDetailSerializer(short).data

        for key in ('videoTitle', 'description', 'speaker'):
            self.assertTrue(data[key].startswith('EN['), f'{key} was not translated')
            self.assertEqual(data[key + 'IsMachine'], True)

    def test_admin_save_generates_english_from_arabic(self):
        """Saving Arabic-only content from the dashboard persists English."""
        from content.admin_serializers import InitiativeAdminSerializer

        with mock.patch(
            'content.translation._call_providers',
            side_effect=lambda text, source='ar', target='en': 'Marriage Support Program',
        ):
            serializer = InitiativeAdminSerializer(data={
                'titleAr': FAKE_ARABIC,
                'subtitleAr': FAKE_ARABIC_2,
                'status': 'Published',
            })
            serializer.is_valid(raise_exception=True)
            serializer.save()

        initiative = serializer.instance
        self.assertTrue(initiative.title.startswith('Marriage Support Program'))
        self.assertTrue(initiative.subtitle.startswith('Marriage Support Program'))
        self.assertEqual(initiative.title_ar, FAKE_ARABIC)
        # The slug is derived from the generated English, not the "item" fallback.
        self.assertEqual(initiative.slug, 'marriage-support-program')

    def test_human_english_is_never_overwritten(self):
        from content.public_serializers import HomepageContentSerializer

        homepage = HomepageContent.objects.create(
            hero_title='Human English title',
            hero_title_ar=FAKE_ARABIC,
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ) as provider:
            data = HomepageContentSerializer(homepage).data

        self.assertEqual(data['heroTitle'], 'Human English title')
        provider.assert_not_called()

    def test_ar_to_en_direction_never_touches_arabic(self):
        from content.translation import retranslate_object

        initiative = Initiative.objects.create(
            title_ar=FAKE_ARABIC,
            title='Old machine English',
            slug='ar-to-en',
            ar_is_machine={'title_is_machine': True},
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            retranslate_object(initiative, force=True, direction='ar_to_en')

        initiative.refresh_from_db()
        self.assertEqual(initiative.title_ar, FAKE_ARABIC)
        self.assertTrue(initiative.title.startswith('EN['))

    def test_ar_to_en_force_keeps_human_english(self):
        """`force` regenerates machine output only; human English needs force_human."""
        from content.translation import retranslate_object

        initiative = Initiative.objects.create(
            title_ar=FAKE_ARABIC,
            title='English written by a human',
            slug='ar-to-en-human',
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            retranslate_object(initiative, force=True, direction='ar_to_en')

        initiative.refresh_from_db()
        self.assertEqual(initiative.title, 'English written by a human')

        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            retranslate_object(initiative, force=True, force_human=True, direction='ar_to_en')

        initiative.refresh_from_db()
        self.assertTrue(initiative.title.startswith('EN['))
        self.assertEqual(initiative.title_ar, FAKE_ARABIC)

    def test_inline_bilingual_json_is_mirrored(self):
        """Nested bilingual JSON (floating cards) gets English filled too."""
        from content.public_serializers import HomepageContentSerializer

        homepage = HomepageContent.objects.create(
            hero_floating_cards=[
                {'label': '', 'labelAr': FAKE_ARABIC, 'sublabel': '', 'sublabelAr': FAKE_ARABIC_2},
            ]
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = HomepageContentSerializer(homepage).data

        card = data['heroFloatingCards'][0]
        self.assertTrue(card['label'].startswith('EN['))
        self.assertTrue(card['sublabel'].startswith('EN['))
        self.assertEqual(card['labelAr'], FAKE_ARABIC)

    def test_about_single_column_lists_get_english(self):
        """About objectives/core values have no Arabic column: English on read."""
        from content.public_serializers import AboutContentSerializer

        about = AboutContent.objects.create(
            objectives=[FAKE_ARABIC, FAKE_ARABIC_2],
            why_values=[FAKE_ARABIC],
            core_value_list=[FAKE_ARABIC_2],
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = AboutContentSerializer(about).data

        self.assertTrue(data['objectives'][0].startswith('EN['))
        self.assertTrue(data['whyValues'][0].startswith('EN['))
        self.assertTrue(data['coreValueList'][0].startswith('EN['))

        # The authored Arabic list is preserved in the database.
        about.refresh_from_db()
        self.assertEqual(about.objectives, [FAKE_ARABIC, FAKE_ARABIC_2])

    def test_about_bilingual_dicts_get_english(self):
        from content.public_serializers import AboutContentSerializer

        about = AboutContent.objects.create(
            offerings=[{'title': '', 'titleAr': FAKE_ARABIC, 'desc': '', 'descAr': FAKE_ARABIC_2}],
            impact=[{'label': '', 'labelAr': FAKE_ARABIC, 'value': '', 'valueAr': FAKE_ARABIC_2}],
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = AboutContentSerializer(about).data

        self.assertTrue(data['offerings'][0]['title'].startswith('EN['))
        self.assertTrue(data['offerings'][0]['desc'].startswith('EN['))
        self.assertTrue(data['impact'][0]['label'].startswith('EN['))
        self.assertEqual(data['offerings'][0]['titleAr'], FAKE_ARABIC)

    def test_footer_links_get_english(self):
        from content.public_serializers import FooterContentSerializer

        footer = FooterContent.objects.create(
            quick_links=[{'label': '', 'labelAr': FAKE_ARABIC, 'href': '/news'}],
            resource_links=[{'label': '', 'labelAr': FAKE_ARABIC_2, 'href': '/about'}],
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = FooterContentSerializer(footer).data

        self.assertTrue(data['quickLinks'][0]['label'].startswith('EN['))
        self.assertTrue(data['resourceLinks'][0]['label'].startswith('EN['))
        self.assertEqual(data['quickLinks'][0]['href'], '/news')

    def test_contact_line_columns_get_english(self):
        from content.public_serializers import ContactContentSerializer

        contact = ContactContent.objects.create(
            address_lines=[],
            address_lines_ar=[FAKE_ARABIC, FAKE_ARABIC_2],
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = ContactContentSerializer(contact).data

        self.assertTrue(data['addressLines'][0].startswith('EN['))
        contact.refresh_from_db()
        self.assertEqual(contact.address_lines_ar, [FAKE_ARABIC, FAKE_ARABIC_2])

    def test_page_topics_and_faqs_get_english(self):
        from content.public_serializers import PagePresentationSerializer

        page = PagePresentation.objects.create(
            key='shorts',
            shorts_topics=[{'title': FAKE_ARABIC}],
            shorts_faqs=[{'question': FAKE_ARABIC, 'answer': FAKE_ARABIC_2}],
            shorts_contributors=[FAKE_ARABIC],
        )
        with mock.patch(
            'content.translation._call_providers', side_effect=self._fake_en
        ):
            data = PagePresentationSerializer(page).data

        self.assertTrue(data['topics'][0]['title'].startswith('EN['))
        self.assertTrue(data['faqs'][0]['question'].startswith('EN['))
        self.assertTrue(data['faqs'][0]['answer'].startswith('EN['))
        self.assertTrue(data['contributors'][0].startswith('EN['))


class BatchTranslationTests(TestCase):
    """A full page of content must not make one provider request per field."""

    def setUp(self):
        cache.clear()

    def test_whole_page_is_translated_in_one_batch(self):
        from content.public_serializers import HomepageContentSerializer
        from content.translation import translate_many  # noqa: F401

        homepage = HomepageContent.objects.create(
            hero_title_ar='عنوان عربي أول',
            hero_subtitle_ar='عنوان عربي ثاني',
            hero_eyebrow_ar='عنوان عربي ثالث',
            news_title_ar='عنوان عربي رابع',
            cta_title_ar='عنوان عربي خامس',
        )

        calls = []

        def fake_batch(texts, source, target):
            calls.append(list(texts))
            return {t: f'EN[{t[:10]}]' for t in texts}

        with mock.patch('content.translation._translate_batch_google', side_effect=fake_batch), \
             mock.patch('content.translation._call_providers') as per_text:
            data = HomepageContentSerializer(homepage).data

        self.assertEqual(len(calls), 1, f'expected one batched request, got {len(calls)}')
        self.assertEqual(len(calls[0]), 5)
        per_text.assert_not_called()
        self.assertTrue(data['heroTitle'].startswith('EN['))
        self.assertTrue(data['ctaTitle'].startswith('EN['))

    def test_batch_miss_falls_back_to_single_text_provider(self):
        from content.translation import translate_many

        with mock.patch('content.translation._translate_batch_google', return_value={}), \
             mock.patch('content.translation._call_providers', return_value='English result') as per_text:
            out = translate_many(['نص عربي واحد'], 'ar', 'en')

        self.assertEqual(out['نص عربي واحد'], 'English result')
        per_text.assert_called_once()

    def test_batch_result_is_cached(self):
        from content.translation import translate_many

        with mock.patch(
            'content.translation._translate_batch_google',
            return_value={'نص عربي مخزن': 'Cached English'},
        ) as batch:
            translate_many(['نص عربي مخزن'], 'ar', 'en')
            translate_many(['نص عربي مخزن'], 'ar', 'en')

        self.assertEqual(batch.call_count, 1)

    def test_human_english_survives_a_later_arabic_edit(self):
        """Typing English by hand clears its machine flag, so an Arabic edit
        cannot later wipe it."""
        from content.admin_serializers import InitiativeAdminSerializer

        def human(text, source='ar', target='en'):
            return 'Generated English'

        with mock.patch('content.translation._call_providers', side_effect=human):
            created = InitiativeAdminSerializer(data={
                'titleAr': FAKE_ARABIC, 'status': 'Draft',
            })
            created.is_valid(raise_exception=True)
            created.save()
        initiative = created.instance
        self.assertTrue(is_english_machine_generated(initiative, 'title'))

        # A human replaces the generated English.
        with mock.patch('content.translation._call_providers', side_effect=human):
            edited = InitiativeAdminSerializer(
                initiative,
                data={'title': 'Written by a human'},
                partial=True,
            )
            edited.is_valid(raise_exception=True)
            edited.save()
        initiative.refresh_from_db()
        self.assertEqual(initiative.title, 'Written by a human')
        self.assertFalse(is_english_machine_generated(initiative, 'title'))

        # Later Arabic edit must not regenerate over the human English.
        with mock.patch('content.translation._call_providers', side_effect=human):
            later = InitiativeAdminSerializer(
                initiative,
                data={'titleAr': FAKE_ARABIC_2},
                partial=True,
            )
            later.is_valid(raise_exception=True)
            later.save()
        initiative.refresh_from_db()
        self.assertEqual(initiative.title, 'Written by a human')
        self.assertEqual(initiative.title_ar, FAKE_ARABIC_2)
