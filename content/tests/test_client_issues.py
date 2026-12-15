"""Regression tests for the client's Dec 14 support report (issues 1-6)."""
from unittest import mock

from django.test import TestCase

from content.admin_serializers import HomepageContentAdminSerializer, NewsAdminSerializer
from content.models import HomepageContent, Initiative, NewsArticle
from content.public_serializers import HomepageContentSerializer
from content.translation import sync_missing_translations


@mock.patch(
    'content.translation._translate_batch_google',
    new=lambda texts, source, target: {},
)
class NewsPublishTests(TestCase):
    def test_blank_source_is_accepted_and_defaults_to_government(self):
        serializer = NewsAdminSerializer(data={
            'articleTitle': 'Only a title',
            'articleTitleAr': '',
            'category': '',
            'source': '',
            'language': 'en',
            'status': 'Published',
        })
        with mock.patch('content.translation._call_providers', return_value=None):
            self.assertTrue(serializer.is_valid(), serializer.errors)
            article = serializer.save()
        self.assertEqual(article.source, 'government')
        self.assertEqual(article.status, 'Published')
        self.assertTrue(NewsArticle.objects.filter(pk=article.pk).exists())


@mock.patch(
    'content.translation._translate_batch_google',
    new=lambda texts, source, target: {},
)
class HomepageSecondaryCtaTests(TestCase):
    def test_secondary_cta_is_editable_and_exposed_publicly(self):
        homepage = HomepageContent.objects.create(
            initiatives_secondary_cta_label='See all initiatives',
            initiatives_secondary_cta_label_ar='كل المبادرات',
        )
        public = HomepageContentSerializer(homepage).data
        self.assertEqual(public['initiativesSecondaryCtaLabel'], 'See all initiatives')
        self.assertEqual(public['initiativesSecondaryCtaLabelAr'], 'كل المبادرات')

        admin = HomepageContentAdminSerializer(
            homepage,
            data={'initiativesSecondaryCtaLabel': 'Updated label'},
            partial=True,
        )
        self.assertTrue(admin.is_valid(), admin.errors)
        admin.save()
        homepage.refresh_from_db()
        self.assertEqual(homepage.initiatives_secondary_cta_label, 'Updated label')


class BlankJsonPlaceholderTests(TestCase):
    def test_placeholder_blank_english_list_is_filled_from_arabic(self):
        initiative = Initiative.objects.create(
            slug='blank-list-placeholder',
            title='Already titled',
            title_ar='عنوان موجود',
            basic_information=[''],
            basic_information_ar=['السطر الأول\nالسطر الثاني'],
        )
        with mock.patch(
            'content.translation._translate_batch_google',
            side_effect=lambda texts, source, target: {
                text: 'First line\nSecond line' for text in texts
            },
        ), mock.patch('content.translation._call_providers', return_value=None):
            sync_missing_translations(initiative)
        initiative.refresh_from_db()
        self.assertEqual(initiative.basic_information, ['First line\nSecond line'])
