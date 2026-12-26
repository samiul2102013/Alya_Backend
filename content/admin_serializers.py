import logging
import re

from rest_framework import serializers

from .enums import ShortCategory, Source
from .models import AboutContent, Category, Consultation, ContactContent, Emirate, FooterContent, HomepageContent, Initiative, MediaItem, NewsArticle, PagePresentation, Short
from .models import ABOUT_SECTION_KEYS, CONTACT_SECTION_KEYS, FOOTER_SECTION_KEYS, HOME_SECTION_KEYS, SHORTS_SECTION_KEYS, NEWS_SECTION_KEYS, INITIATIVES_SECTION_KEYS, CONSULTATION_SECTION_KEYS, EMIRATES_SECTION_KEYS, _canonical_visibility
from .translation import is_english_machine_generated, is_machine_generated
from .utils import unique_slug

logger = logging.getLogger(__name__)


def _snake(name: str) -> str:
    """camelCase -> snake_case, e.g. heroTitle -> hero_title."""
    return re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()


class AdminArMachineFlagMixin:
    """Exposes `<key>IsMachine` / `<key>ArIsMachine` flags on admin payloads.

    A flag of ``True`` means the value was produced by the machine translation
    engine; ``False`` means it was written/reviewed by a human (or is blank).

    Saving a record syncs the two languages: this platform is Arabic-first, so
    saving Arabic-only content generates and persists its English. Authored
    text is never overwritten here — a deliberate regeneration of existing text
    goes through ``POST /api/admin/retranslate``.
    """

    # Admin payload key -> model Arabic field, for keys that don't follow the
    # default `<snake(base)>_ar` convention.
    AR_FIELD_OVERRIDES = {}

    # Field whose (translated) English value seeds the URL slug on create.
    # Arabic titles slugify to nothing, so the slug is derived after the
    # English has been generated instead of falling back to "item".
    SLUG_SOURCE_FIELD: str | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._make_bilingual_fields_optional()

    def _make_bilingual_fields_optional(self) -> None:
        """Neither language is required on its own.

        Arabic-first editors leave the English side blank and expect the engine
        to fill it, so a translatable field must never be rejected as "This
        field is required" just because it was left blank.
        """
        from .models import TRANSLATABLE_FIELDS

        model_name = getattr(getattr(self, 'Meta', None), 'model', None)
        model_name = getattr(model_name, '__name__', '')
        pairs = TRANSLATABLE_FIELDS.get(model_name, [])
        if not pairs:
            return

        key_by_source: dict = {}
        for name, field in self.fields.items():
            source = getattr(field, 'source', None) or name
            key_by_source.setdefault(source, name)

        for en_field, ar_field in pairs:
            en_key = key_by_source.get(en_field)
            candidates = [en_key] if en_key else []
            if en_key:
                candidates.append(self._payload_key_for_field(en_key + 'Ar', ar_field))
            for key in candidates:
                field = self.fields.get(key)
                if field is None or field.read_only:
                    continue
                field.required = False
                if isinstance(field, serializers.CharField):
                    field.allow_blank = True

    def _sync_translations(self, instance) -> None:
        from .translation import sync_missing_translations

        try:
            sync_missing_translations(instance)
        except Exception:
            logger.warning('translation sync failed on save for %s',
                           type(instance).__name__, exc_info=True)

    def create(self, validated_data):
        instance = super().create(validated_data)
        self._sync_translations(instance)
        self._refresh_slug(instance)
        return instance

    def update(self, instance, validated_data):
        # Record which sides a human edited *before* saving: the machine flag
        # decides later whether the Arabic may regenerate the English, and a
        # stale flag would let the engine overwrite text a human just wrote.
        self._mark_human_edits(instance, validated_data)
        instance = super().update(instance, validated_data)
        self._sync_translations(instance)
        return instance

    def _mark_human_edits(self, instance, validated_data) -> None:
        from .models import TRANSLATABLE_FIELDS
        from .translation import MACHINE_FLAG_FIELD, _en_registry_key

        pairs = TRANSLATABLE_FIELDS.get(type(instance).__name__, [])
        if not pairs:
            return
        registry = dict(getattr(instance, MACHINE_FLAG_FIELD, None) or {})
        changed = False
        for en_field, ar_field in pairs:
            for field, flag in ((en_field, _en_registry_key(en_field)), (ar_field, ar_field)):
                if field not in validated_data:
                    continue
                incoming = str(validated_data.get(field) or "")
                current = str(getattr(instance, field, None) or "")
                if incoming == current:
                    continue  # unchanged round-trip, keep whatever produced it
                if registry.pop(flag, None) is not None:
                    changed = True
        if changed:
            setattr(instance, MACHINE_FLAG_FIELD, registry)
            if getattr(instance, 'pk', None):
                type(instance).objects.filter(pk=instance.pk).update(
                    **{MACHINE_FLAG_FIELD: registry})

    def _refresh_slug(self, instance) -> None:
        """Re-derive the URL slug from the translated English source.

        Arabic-first records are inserted before their English exists, so the
        initial slug falls back to "item" (Arabic does not slugify to ASCII).
        Once the English has been generated the slug becomes readable.
        """
        source_field = getattr(self, 'SLUG_SOURCE_FIELD', None)
        model = getattr(getattr(self, 'Meta', None), 'model', None)
        if not source_field or model is None or not hasattr(instance, 'slug'):
            return
        value = str(getattr(instance, source_field, '') or '').strip()
        if not value:
            return
        new_slug = unique_slug(model, value, instance_pk=instance.pk)
        if new_slug and new_slug != instance.slug:
            instance.slug = new_slug
            model.objects.filter(pk=instance.pk).update(slug=new_slug)

    def _payload_key_for_field(self, default_key: str, model_field: str) -> str:
        """The payload key that carries `model_field` (falls back to `default_key`)."""
        if self.AR_FIELD_OVERRIDES.get(default_key) == model_field:
            return default_key
        for name, field in self.fields.items():
            if getattr(field, 'source', None) == model_field:
                return name
        return default_key

    def to_representation(self, instance):
        from .models import TRANSLATABLE_FIELDS

        data = super().to_representation(instance)
        key_by_source: dict = {}
        for name, field in self.fields.items():
            source = getattr(field, 'source', None) or name
            key_by_source.setdefault(source, name)

        for en_field, ar_field in TRANSLATABLE_FIELDS.get(type(instance).__name__, []):
            en_key = key_by_source.get(en_field)
            if not en_key:
                continue
            ar_key = self._payload_key_for_field(en_key + 'Ar', ar_field)
            if ar_key not in data:
                continue
            data[en_key + 'IsMachine'] = is_english_machine_generated(instance, en_field)
            data[ar_key + 'IsMachine'] = is_machine_generated(instance, ar_field)

        return data


class ShortAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    SLUG_SOURCE_FIELD = 'video_title'
    id = serializers.UUIDField(source='pk', read_only=True)
    videoTitle = serializers.CharField(source='video_title', required=False, allow_blank=True)
    videoTitleAr = serializers.CharField(source='video_title_ar', required=False, allow_blank=True)
    maritalStage = serializers.CharField(source='marital_stage', required=False, allow_blank=True)
    coverImage = serializers.CharField(source='cover_image', required=False, allow_blank=True)
    publishedAt = serializers.DateTimeField(source='published_at', required=False, allow_null=True)
    videoUrl = serializers.CharField(source='video_url', required=False, allow_blank=True)
    keyTopics = serializers.JSONField(source='key_topics', required=False)
    shareUrl = serializers.CharField(source='share_url', required=False, allow_blank=True)
    showKeyTopics = serializers.BooleanField(source='show_key_topics', required=False)
    showResources = serializers.BooleanField(source='show_resources', required=False)
    showShare = serializers.BooleanField(source='show_share', required=False)
    showSpeaker = serializers.BooleanField(source='show_speaker', required=False)
    showViews = serializers.BooleanField(source='show_views', required=False)
    showRelated = serializers.BooleanField(source='show_related', required=False)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    speakerAr = serializers.CharField(source='speaker_ar', required=False, allow_blank=True)

    class Meta:
        model = Short
        fields = ['id', 'videoTitle', 'videoTitleAr', 'slug', 'category', 'organization', 'family',
                  'language', 'maritalStage', 'duration', 'publishedAt', 'coverImage', 'videoUrl',
                  'speaker', 'speakerAr', 'views', 'description', 'descriptionAr', 'keyTopics', 'resources', 'shareUrl',
                  'showKeyTopics', 'showResources', 'showShare', 'showSpeaker', 'showViews',
                  'showRelated', 'status']
        read_only_fields = ['id', 'slug']

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT. Inserting with an empty slug and
        # updating it afterwards leaves a slug='' row behind if the request dies
        # in between — which then collides on the unique constraint and turns
        # every future create into a 500.
        # Arabic-first content has a blank English title here, so fall back to
        # the Arabic one instead of the generic 'short' slug.
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                Short,
                validated_data.get('video_title')
                or validated_data.get('video_title_ar')
                or 'short',
            )
        # Translation sync happens in AdminArMachineFlagMixin.create.
        return super().create(validated_data)


class NewsAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    SLUG_SOURCE_FIELD = 'article_title'
    id = serializers.UUIDField(source='pk', read_only=True)
    articleTitle = serializers.CharField(source='article_title', required=False, allow_blank=True)
    articleTitleAr = serializers.CharField(source='article_title_ar', required=False, allow_blank=True)
    contentAr = serializers.CharField(source='content_ar', required=False, allow_blank=True)
    authorAr = serializers.CharField(source='author_ar', required=False, allow_blank=True)
    organizationAr = serializers.CharField(source='organization_ar', required=False, allow_blank=True)
    cityAr = serializers.CharField(source='city_ar', required=False, allow_blank=True)
    editorialTeam = serializers.CharField(source='editorial_team', required=False, allow_blank=True)
    coverImage = serializers.CharField(source='cover_image', required=False, allow_blank=True)
    emirate = serializers.CharField(source='emirates', required=False, allow_blank=True)
    publishedDate = serializers.DateField(source='published_date', required=False, allow_null=True)
    updatedDate = serializers.DateField(source='updated_date', required=False, allow_null=True)
    shareUrl = serializers.CharField(source='share_url', required=False, allow_blank=True)
    # The admin Source dropdown starts empty on a new article; treat blank as
    # the model default instead of rejecting it as an invalid choice.
    source = serializers.ChoiceField(choices=Source.choices, required=False, allow_blank=True, allow_null=True)
    showArticleInfo = serializers.BooleanField(source='show_article_info', required=False)
    showRelatedResources = serializers.BooleanField(source='show_related_resources', required=False)
    showShare = serializers.BooleanField(source='show_share', required=False)
    showRelatedStories = serializers.BooleanField(source='show_related_stories', required=False)

    class Meta:
        model = NewsArticle
        fields = ['id', 'slug', 'articleTitle', 'articleTitleAr', 'category', 'source', 'language',
                  'content', 'contentAr', 'coverImage', 'author', 'authorAr', 'editorialTeam', 'organization', 'organizationAr', 'moc', 'city', 'cityAr',
                  'emirate', 'publishedDate', 'updatedDate', 'resources', 'shareUrl', 'showArticleInfo',
                  'showRelatedResources', 'showShare', 'showRelatedStories', 'status']
        read_only_fields = ['id', 'slug']

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT (see ShortAdminSerializer.create).
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                NewsArticle,
                validated_data.get('article_title')
                or validated_data.get('article_title_ar')
                or 'news',
            )
        # Translation sync happens in AdminArMachineFlagMixin.create.
        return super().create(validated_data)

    def validate(self, attrs):
        # Dates are backend-managed, not admin-editable:
        # - published_date is stamped the first time an article is saved as
        #   Published (and left alone afterwards);
        # - updated_date is stamped on every save.
        from django.utils import timezone

        if 'source' in attrs and not attrs['source']:
            attrs['source'] = getattr(self.instance, 'source', None) or Source.GOVERNMENT
        if not self.instance and not attrs.get('source'):
            attrs['source'] = Source.GOVERNMENT

        status_value = attrs.get('status')
        if status_value and status_value.lower() == 'published':
            attrs.setdefault('published_date', None)  # ensure key exists for create
            if not (self.instance and self.instance.published_date):
                attrs['published_date'] = attrs.get('published_date') or timezone.now().date()
        attrs['updated_date'] = timezone.now().date()
        return attrs


class InitiativeAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    SLUG_SOURCE_FIELD = 'title'
    id = serializers.UUIDField(source='pk', read_only=True)
    titleAr = serializers.CharField(source='title_ar', required=False, allow_blank=True)
    subtitleAr = serializers.CharField(source='subtitle_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    purposeAr = serializers.CharField(source='purpose_ar', required=False, allow_blank=True)
    objectivesAr = serializers.JSONField(source='objectives_ar', required=False)
    badgeAr = serializers.CharField(source='badge_ar', required=False, allow_blank=True)
    benefitsAr = serializers.JSONField(source='benefits_ar', required=False)
    basicInformationAr = serializers.JSONField(source='basic_information_ar', required=False)
    contactAr = serializers.JSONField(source='contact_ar', required=False)
    startDate = serializers.DateField(source='start_date', required=False, allow_null=True)
    endDate = serializers.DateField(source='end_date', required=False, allow_null=True)
    coverImage = serializers.CharField(source='cover_image', required=False, allow_blank=True)
    officialWebsiteUrl = serializers.CharField(source='official_website_url', required=False, allow_blank=True)
    websiteButtonLabel = serializers.CharField(source='website_button_label', required=False, allow_blank=True)
    websiteButtonLabelAr = serializers.CharField(source='website_button_label_ar', required=False, allow_blank=True)
    shareUrl = serializers.CharField(source='share_url', required=False, allow_blank=True)
    supportOffered = serializers.JSONField(source='support_offered', required=False)
    basicInformation = serializers.JSONField(source='basic_information', required=False)
    isFeatured = serializers.BooleanField(source='is_featured', required=False)
    isListed = serializers.BooleanField(source='is_listed', required=False)
    showAbout = serializers.BooleanField(source='show_about', required=False)
    showSupportOffered = serializers.BooleanField(source='show_support_offered', required=False)
    showBenefits = serializers.BooleanField(source='show_benefits', required=False)
    showApplicationForm = serializers.BooleanField(source='show_application_form', required=False)

    class Meta:
        model = Initiative
        fields = ['id', 'slug', 'title', 'titleAr', 'subtitle', 'subtitleAr', 'category', 'emirates',
                  'description', 'descriptionAr', 'purpose', 'purposeAr', 'objectives', 'objectivesAr', 'basicInformation', 'basicInformationAr', 'supportOffered',
                  'benefits', 'benefitsAr', 'startDate', 'endDate', 'coverImage', 'badge', 'badgeAr', 'contact', 'contactAr',
                  'officialWebsiteUrl', 'websiteButtonLabel', 'websiteButtonLabelAr', 'shareUrl', 'isFeatured', 'isListed', 'stage',
                  'showAbout', 'showSupportOffered',
                  'showBenefits', 'showApplicationForm', 'status']
        read_only_fields = ['id', 'slug']

    def to_internal_value(self, data):
        # Empty date inputs from the admin form arrive as ""; treat them as null
        # instead of failing date-format validation.
        if hasattr(data, 'copy'):
            data = data.copy()
            for field in ('startDate', 'endDate'):
                if data.get(field) == '':
                    data[field] = None
        return super().to_internal_value(data)

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT (see ShortAdminSerializer.create).
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                Initiative,
                validated_data.get('title')
                or validated_data.get('title_ar')
                or 'initiative',
            )
        return super().create(validated_data)


class ConsultationAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    SLUG_SOURCE_FIELD = 'session_title'
    id = serializers.UUIDField(source='pk', read_only=True)
    sessionTitle = serializers.CharField(source='session_title', required=False, allow_blank=True)
    sessionTitleAr = serializers.CharField(source='session_title_ar', required=False, allow_blank=True)
    sessionType = serializers.CharField(source='session_type', required=False, allow_blank=True)
    maritalStage = serializers.CharField(source='marital_stage', required=False, allow_blank=True)
    startTime = serializers.CharField(source='start_time', required=False, allow_blank=True)
    endTime = serializers.CharField(source='end_time', required=False, allow_blank=True)
    isFree = serializers.BooleanField(source='is_free', required=False)
    seatsLeft = serializers.IntegerField(source='max_participants', required=False)
    coverImage = serializers.CharField(source='gallery', required=False, allow_blank=True)
    publishedDate = serializers.DateField(source='published_date', required=False, allow_null=True)
    timeZone = serializers.CharField(source='time_zone', required=False, allow_blank=True)
    meetingFormat = serializers.CharField(source='meeting_format', required=False, allow_blank=True)
    sessionLink = serializers.CharField(source='session_link', required=False, allow_blank=True)
    maxParticipants = serializers.IntegerField(source='max_participants', required=False)
    processingFee = serializers.DecimalField(source='processing_fee', max_digits=10, decimal_places=2, required=False)
    counselor = serializers.CharField(required=False, allow_blank=True)
    counselorAr = serializers.CharField(source='counselor_ar', required=False, allow_blank=True)
    counselorPhoto = serializers.CharField(source='counselor_photo', required=False, allow_blank=True)
    counselorTitle = serializers.CharField(source='counselor_title', required=False, allow_blank=True)
    counselorTitleAr = serializers.CharField(source='counselor_title_ar', required=False, allow_blank=True)
    counselorBio = serializers.CharField(source='counselor_bio', required=False, allow_blank=True)
    counselorBioAr = serializers.CharField(source='counselor_bio_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    objectivesAr = serializers.JSONField(source='objectives_ar', required=False)
    whatYouWillLearnAr = serializers.JSONField(source='what_you_will_learn_ar', required=False)
    whoShouldAttendAr = serializers.JSONField(source='who_should_attend_ar', required=False)
    bookingNoticeAr = serializers.CharField(source='booking_notice_ar', required=False, allow_blank=True)
    learnMore = serializers.JSONField(source='learn_more', required=False)
    whatYouWillLearn = serializers.JSONField(source='what_you_will_learn', required=False)
    whoShouldAttend = serializers.JSONField(source='who_should_attend', required=False)
    bookingNotice = serializers.CharField(source='booking_notice', required=False, allow_blank=True)
    showDoctor = serializers.BooleanField(source='show_doctor', required=False)
    showLearnMore = serializers.BooleanField(source='show_learn_more', required=False)
    showGallery = serializers.BooleanField(source='show_gallery', required=False)
    showSchedule = serializers.BooleanField(source='show_schedule', required=False)
    showBooking = serializers.BooleanField(source='show_booking', required=False)
    isBookable = serializers.BooleanField(source='is_bookable', required=False)

    class Meta:
        model = Consultation
        fields = ['id', 'slug', 'sessionTitle', 'sessionTitleAr', 'category', 'sessionType',
                  'emirates', 'maritalStage', 'language', 'date', 'startTime', 'endTime', 'duration',
                  'isFree', 'fee', 'seatsLeft', 'coverImage', 'publishedDate', 'timeZone',
                  'meetingFormat', 'sessionLink', 'maxParticipants', 'processingFee', 'discount',
                  'counselor', 'counselorAr', 'counselorPhoto', 'counselorTitle', 'counselorTitleAr', 'counselorBio', 'counselorBioAr', 'learnMore',
                  'gallery', 'description', 'descriptionAr', 'objectives', 'objectivesAr', 'whatYouWillLearn', 'whatYouWillLearnAr', 'whoShouldAttend', 'whoShouldAttendAr',
                  'schedule', 'bookingNotice', 'bookingNoticeAr', 'showDoctor', 'showLearnMore', 'showGallery',
                  'showSchedule', 'showBooking', 'isBookable', 'status']
        read_only_fields = ['id', 'slug']

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT (see ShortAdminSerializer.create).
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                Consultation,
                validated_data.get('session_title')
                or validated_data.get('session_title_ar')
                or 'consultation',
            )
        return super().create(validated_data)


class EmirateAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    SLUG_SOURCE_FIELD = 'emirates_name'
    id = serializers.UUIDField(source='pk', read_only=True)
    emiratesName = serializers.CharField(source='emirates_name', required=False, allow_blank=True)
    emiratesNameAr = serializers.CharField(source='emirates_name_ar', required=False, allow_blank=True)
    titleAr = serializers.CharField(source='title_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    centerCountAr = serializers.CharField(source='center_count_ar', required=False, allow_blank=True)
    dateTime = serializers.DateTimeField(source='date_time', required=False, allow_null=True)
    contactPhone = serializers.CharField(source='contact_phone', required=False, allow_blank=True)
    serviceCenters = serializers.IntegerField(source='service_centers', required=False)
    centerCount = serializers.CharField(source='center_count', required=False, allow_blank=True)
    websiteUrl = serializers.CharField(source='website_url', required=False, allow_blank=True)
    browseInitiativesUrl = serializers.CharField(source='browse_initiatives_url', required=False, allow_blank=True)
    showStatus = serializers.BooleanField(source='show_status', required=False)

    class Meta:
        model = Emirate
        fields = ['id', 'slug', 'emiratesName', 'emiratesNameAr', 'title', 'titleAr', 'description', 'descriptionAr', 'dateTime',
                  'contactPhone', 'serviceCenters', 'centerCount', 'centerCountAr', 'image', 'websiteUrl', 'browseInitiativesUrl', 'showStatus',
                  'status']
        read_only_fields = ['id', 'slug']

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT (see ShortAdminSerializer.create).
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                Emirate,
                validated_data.get('emirates_name')
                or validated_data.get('emirates_name_ar')
                or 'emirate',
            )
        return super().create(validated_data)


class CategoryAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    # The Arabic name is stored on `name_ar`, not the default `category_ar`.
    AR_FIELD_OVERRIDES = {'categoryAr': 'name_ar'}

    id = serializers.UUIDField(source='pk', read_only=True)
    category = serializers.CharField(source='name', required=False, allow_blank=True)
    categoryAr = serializers.CharField(source='name_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)

    class Meta:
        model = Category
        fields = ['id', 'category', 'categoryAr', 'description', 'descriptionAr', 'date', 'status']
        read_only_fields = ['id']


class PagePresentationAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)
    titleAr = serializers.CharField(source='title_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    heroImage = serializers.CharField(source='hero_image', required=False, allow_blank=True)
    topics = serializers.JSONField(source='shorts_topics', required=False)
    contributors = serializers.JSONField(source='shorts_contributors', required=False)
    faqs = serializers.JSONField(source='shorts_faqs', required=False)
    shortsCta = serializers.JSONField(source='shorts_cta', required=False)
    sectionVisibility = serializers.JSONField(source='shorts_section_visibility', required=False)
    initiativesTopics = serializers.JSONField(source='initiatives_topics', required=False)
    initiativesContributors = serializers.JSONField(source='initiatives_contributors', required=False)
    initiativesFaqs = serializers.JSONField(source='initiatives_faqs', required=False)
    initiativesSectionVisibility = serializers.JSONField(source='initiatives_section_visibility', required=False)
    consultationTopics = serializers.JSONField(source='consultation_topics', required=False)
    consultationContributors = serializers.JSONField(source='consultation_contributors', required=False)
    consultationFaqs = serializers.JSONField(source='consultation_faqs', required=False)
    consultationSectionVisibility = serializers.JSONField(source='consultation_section_visibility', required=False)
    emiratesTopics = serializers.JSONField(source='emirates_topics', required=False)
    emiratesContributors = serializers.JSONField(source='emirates_contributors', required=False)
    emiratesFaqs = serializers.JSONField(source='emirates_faqs', required=False)
    emiratesSectionVisibility = serializers.JSONField(source='emirates_section_visibility', required=False)
    newsTopics = serializers.JSONField(source='news_topics', required=False)
    newsContributors = serializers.JSONField(source='news_contributors', required=False)
    newsFaqs = serializers.JSONField(source='news_faqs', required=False)
    newsSectionVisibility = serializers.JSONField(source='news_section_visibility', required=False)

    class Meta:
        model = PagePresentation
        fields = ['id', 'key', 'title', 'titleAr', 'description', 'descriptionAr', 'badge',
                  'heroImage', 'published', 'topics', 'contributors', 'faqs', 'shortsCta', 'sectionVisibility',
                  'initiativesTopics', 'initiativesContributors', 'initiativesFaqs',
                  'initiativesSectionVisibility',
                  'consultationTopics', 'consultationContributors', 'consultationFaqs',
                  'consultationSectionVisibility',
                  'emiratesTopics', 'emiratesContributors', 'emiratesFaqs',
                  'emiratesSectionVisibility',
                  'newsTopics', 'newsContributors', 'newsFaqs',
                  'newsSectionVisibility']
        read_only_fields = ['id', 'key']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Always return complete canonical maps so admin sees stable defaults even before next save
        if data.get('sectionVisibility') is not None:
            data['sectionVisibility'] = _canonical_visibility(instance.shorts_section_visibility, SHORTS_SECTION_KEYS)
        if data.get('initiativesSectionVisibility') is not None:
            data['initiativesSectionVisibility'] = _canonical_visibility(instance.initiatives_section_visibility, INITIATIVES_SECTION_KEYS)
        if data.get('consultationSectionVisibility') is not None:
            data['consultationSectionVisibility'] = _canonical_visibility(instance.consultation_section_visibility, CONSULTATION_SECTION_KEYS)
        if data.get('emiratesSectionVisibility') is not None:
            data['emiratesSectionVisibility'] = _canonical_visibility(instance.emirates_section_visibility, EMIRATES_SECTION_KEYS)
        if data.get('newsSectionVisibility') is not None:
            data['newsSectionVisibility'] = _canonical_visibility(instance.news_section_visibility, NEWS_SECTION_KEYS)
        return data


class HomepageContentAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)

    # Hero
    heroEyebrow = serializers.CharField(source='hero_eyebrow', required=False, allow_blank=True)
    heroEyebrowAr = serializers.CharField(source='hero_eyebrow_ar', required=False, allow_blank=True)
    heroTitle = serializers.CharField(source='hero_title', required=False, allow_blank=True)
    heroTitleAr = serializers.CharField(source='hero_title_ar', required=False, allow_blank=True)
    heroSubtitle = serializers.CharField(source='hero_subtitle', required=False, allow_blank=True)
    heroSubtitleAr = serializers.CharField(source='hero_subtitle_ar', required=False, allow_blank=True)
    heroSearchPlaceholder = serializers.CharField(source='hero_search_placeholder', required=False, allow_blank=True)
    heroSearchPlaceholderAr = serializers.CharField(source='hero_search_placeholder_ar', required=False, allow_blank=True)
    heroSearchButton = serializers.CharField(source='hero_search_button', required=False, allow_blank=True)
    heroSearchButtonAr = serializers.CharField(source='hero_search_button_ar', required=False, allow_blank=True)
    heroPrimaryCtaLabel = serializers.CharField(source='hero_primary_cta_label', required=False, allow_blank=True)
    heroPrimaryCtaLabelAr = serializers.CharField(source='hero_primary_cta_label_ar', required=False, allow_blank=True)
    heroPrimaryCtaLink = serializers.CharField(source='hero_primary_cta_link', required=False, allow_blank=True)
    heroSecondaryCtaLabel = serializers.CharField(source='hero_secondary_cta_label', required=False, allow_blank=True)
    heroSecondaryCtaLabelAr = serializers.CharField(source='hero_secondary_cta_label_ar', required=False, allow_blank=True)
    heroSecondaryCtaLink = serializers.CharField(source='hero_secondary_cta_link', required=False, allow_blank=True)
    heroImage = serializers.CharField(source='hero_image', required=False, allow_blank=True)
    heroImageAlt = serializers.CharField(source='hero_image_alt', required=False, allow_blank=True)
    heroFloatingCards = serializers.JSONField(source='hero_floating_cards', required=False)

    # Stats
    stats = serializers.JSONField(required=False)

    # Shorts
    shortsTitle = serializers.CharField(source='shorts_title', required=False, allow_blank=True)
    shortsTitleAr = serializers.CharField(source='shorts_title_ar', required=False, allow_blank=True)
    shortsSubtitle = serializers.CharField(source='shorts_subtitle', required=False, allow_blank=True)
    shortsSubtitleAr = serializers.CharField(source='shorts_subtitle_ar', required=False, allow_blank=True)
    shortsCtaLabel = serializers.CharField(source='shorts_cta_label', required=False, allow_blank=True)
    shortsCtaLabelAr = serializers.CharField(source='shorts_cta_label_ar', required=False, allow_blank=True)
    shortsEmptyText = serializers.CharField(source='shorts_empty_text', required=False, allow_blank=True)
    shortsEmptyTextAr = serializers.CharField(source='shorts_empty_text_ar', required=False, allow_blank=True)

    # News
    newsTitle = serializers.CharField(source='news_title', required=False, allow_blank=True)
    newsTitleAr = serializers.CharField(source='news_title_ar', required=False, allow_blank=True)
    newsSubtitle = serializers.CharField(source='news_subtitle', required=False, allow_blank=True)
    newsSubtitleAr = serializers.CharField(source='news_subtitle_ar', required=False, allow_blank=True)
    newsCtaLabel = serializers.CharField(source='news_cta_label', required=False, allow_blank=True)
    newsCtaLabelAr = serializers.CharField(source='news_cta_label_ar', required=False, allow_blank=True)

    # Initiatives
    initiativesTitle = serializers.CharField(source='initiatives_title', required=False, allow_blank=True)
    initiativesTitleAr = serializers.CharField(source='initiatives_title_ar', required=False, allow_blank=True)
    initiativesSubtitle = serializers.CharField(source='initiatives_subtitle', required=False, allow_blank=True)
    initiativesSubtitleAr = serializers.CharField(source='initiatives_subtitle_ar', required=False, allow_blank=True)
    initiativesCtaLabel = serializers.CharField(source='initiatives_cta_label', required=False, allow_blank=True)
    initiativesCtaLabelAr = serializers.CharField(source='initiatives_cta_label_ar', required=False, allow_blank=True)
    initiativesSecondaryCtaLabel = serializers.CharField(source='initiatives_secondary_cta_label', required=False, allow_blank=True)
    initiativesSecondaryCtaLabelAr = serializers.CharField(source='initiatives_secondary_cta_label_ar', required=False, allow_blank=True)
    ongoingInitiativesTitle = serializers.CharField(source='ongoing_initiatives_title', required=False, allow_blank=True)
    ongoingInitiativesTitleAr = serializers.CharField(source='ongoing_initiatives_title_ar', required=False, allow_blank=True)
    ongoingInitiativesSubtitle = serializers.CharField(source='ongoing_initiatives_subtitle', required=False, allow_blank=True)
    ongoingInitiativesSubtitleAr = serializers.CharField(source='ongoing_initiatives_subtitle_ar', required=False, allow_blank=True)

    # Consultations
    consultationsTitle = serializers.CharField(source='consultations_title', required=False, allow_blank=True)
    consultationsTitleAr = serializers.CharField(source='consultations_title_ar', required=False, allow_blank=True)
    consultationsSubtitle = serializers.CharField(source='consultations_subtitle', required=False, allow_blank=True)
    consultationsSubtitleAr = serializers.CharField(source='consultations_subtitle_ar', required=False, allow_blank=True)
    consultationsCtaLabel = serializers.CharField(source='consultations_cta_label', required=False, allow_blank=True)
    consultationsCtaLabelAr = serializers.CharField(source='consultations_cta_label_ar', required=False, allow_blank=True)
    consultationsFreeTab = serializers.CharField(source='consultations_free_tab', required=False, allow_blank=True)
    consultationsFreeTabAr = serializers.CharField(source='consultations_free_tab_ar', required=False, allow_blank=True)
    consultationsPaidTab = serializers.CharField(source='consultations_paid_tab', required=False, allow_blank=True)
    consultationsPaidTabAr = serializers.CharField(source='consultations_paid_tab_ar', required=False, allow_blank=True)

    # Emirates
    emiratesTitle = serializers.CharField(source='emirates_title', required=False, allow_blank=True)
    emiratesTitleAr = serializers.CharField(source='emirates_title_ar', required=False, allow_blank=True)
    emiratesSubtitle = serializers.CharField(source='emirates_subtitle', required=False, allow_blank=True)
    emiratesSubtitleAr = serializers.CharField(source='emirates_subtitle_ar', required=False, allow_blank=True)
    emiratesCapitalLabel = serializers.CharField(source='emirates_capital_label', required=False, allow_blank=True)
    emiratesCapitalLabelAr = serializers.CharField(source='emirates_capital_label_ar', required=False, allow_blank=True)
    emiratesHeadquartersLabel = serializers.CharField(source='emirates_headquarters_label', required=False, allow_blank=True)
    emiratesHeadquartersLabelAr = serializers.CharField(source='emirates_headquarters_label_ar', required=False, allow_blank=True)
    emiratesCtaLabel = serializers.CharField(source='emirates_cta_label', required=False, allow_blank=True)
    emiratesCtaLabelAr = serializers.CharField(source='emirates_cta_label_ar', required=False, allow_blank=True)

    # CTA
    ctaTitle = serializers.CharField(source='cta_title', required=False, allow_blank=True)
    ctaTitleAr = serializers.CharField(source='cta_title_ar', required=False, allow_blank=True)
    ctaSubtitle = serializers.CharField(source='cta_subtitle', required=False, allow_blank=True)
    ctaSubtitleAr = serializers.CharField(source='cta_subtitle_ar', required=False, allow_blank=True)
    ctaPrimaryLabel = serializers.CharField(source='cta_primary_label', required=False, allow_blank=True)
    ctaPrimaryLabelAr = serializers.CharField(source='cta_primary_label_ar', required=False, allow_blank=True)
    ctaPrimaryLink = serializers.CharField(source='cta_primary_link', required=False, allow_blank=True)
    ctaSecondaryLabel = serializers.CharField(source='cta_secondary_label', required=False, allow_blank=True)
    ctaSecondaryLabelAr = serializers.CharField(source='cta_secondary_label_ar', required=False, allow_blank=True)
    ctaSecondaryLink = serializers.CharField(source='cta_secondary_link', required=False, allow_blank=True)

    sectionVisibility = serializers.JSONField(source='section_visibility', required=False)

    class Meta:
        model = HomepageContent
        fields = ['id',
                  'heroEyebrow', 'heroEyebrowAr', 'heroTitle', 'heroTitleAr',
                  'heroSubtitle', 'heroSubtitleAr', 'heroSearchPlaceholder', 'heroSearchPlaceholderAr',
                  'heroSearchButton', 'heroSearchButtonAr',
                  'heroPrimaryCtaLabel', 'heroPrimaryCtaLabelAr', 'heroPrimaryCtaLink',
                  'heroSecondaryCtaLabel', 'heroSecondaryCtaLabelAr', 'heroSecondaryCtaLink',
                  'heroImage', 'heroImageAlt', 'heroFloatingCards',
                  'stats',
                  'shortsTitle', 'shortsTitleAr', 'shortsSubtitle', 'shortsSubtitleAr',
                  'shortsCtaLabel', 'shortsCtaLabelAr', 'shortsEmptyText', 'shortsEmptyTextAr',
                  'newsTitle', 'newsTitleAr', 'newsSubtitle', 'newsSubtitleAr',
                  'newsCtaLabel', 'newsCtaLabelAr',
                  'initiativesTitle', 'initiativesTitleAr', 'initiativesSubtitle', 'initiativesSubtitleAr',
                  'initiativesCtaLabel', 'initiativesCtaLabelAr',
                  'initiativesSecondaryCtaLabel', 'initiativesSecondaryCtaLabelAr',
                  'ongoingInitiativesTitle', 'ongoingInitiativesTitleAr',
                  'ongoingInitiativesSubtitle', 'ongoingInitiativesSubtitleAr',
                  'consultationsTitle', 'consultationsTitleAr', 'consultationsSubtitle', 'consultationsSubtitleAr',
                  'consultationsCtaLabel', 'consultationsCtaLabelAr',
                  'consultationsFreeTab', 'consultationsFreeTabAr', 'consultationsPaidTab', 'consultationsPaidTabAr',
                  'emiratesTitle', 'emiratesTitleAr', 'emiratesSubtitle', 'emiratesSubtitleAr',
                  'emiratesCapitalLabel', 'emiratesCapitalLabelAr',
                  'emiratesHeadquartersLabel', 'emiratesHeadquartersLabelAr',
                  'emiratesCtaLabel', 'emiratesCtaLabelAr',
                  'ctaTitle', 'ctaTitleAr', 'ctaSubtitle', 'ctaSubtitleAr',
                  'ctaPrimaryLabel', 'ctaPrimaryLabelAr', 'ctaPrimaryLink',
                  'ctaSecondaryLabel', 'ctaSecondaryLabelAr', 'ctaSecondaryLink',
                  'sectionVisibility',
                  'published']
        read_only_fields = ['id']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('sectionVisibility') is not None:
            data['sectionVisibility'] = _canonical_visibility(instance.section_visibility, HOME_SECTION_KEYS)
        return data


class AboutContentAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)

    titleAr = serializers.CharField(source='title_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    browseSession = serializers.CharField(source='browse_session', required=False, allow_blank=True)
    browseSessionAr = serializers.CharField(source='browse_session_ar', required=False, allow_blank=True)
    contactSupport = serializers.CharField(source='contact_support', required=False, allow_blank=True)
    contactSupportAr = serializers.CharField(source='contact_support_ar', required=False, allow_blank=True)
    heroImage = serializers.CharField(source='hero_image', required=False, allow_blank=True)
    heroImageAlt = serializers.CharField(source='hero_image_alt', required=False, allow_blank=True)

    ourStory = serializers.CharField(source='our_story', required=False, allow_blank=True)
    ourStoryAr = serializers.CharField(source='our_story_ar', required=False, allow_blank=True)
    ourStoryText = serializers.CharField(source='our_story_text', required=False, allow_blank=True)
    ourStoryTextAr = serializers.CharField(source='our_story_text_ar', required=False, allow_blank=True)

    ourMission = serializers.CharField(source='our_mission', required=False, allow_blank=True)
    ourMissionAr = serializers.CharField(source='our_mission_ar', required=False, allow_blank=True)
    ourMissionText = serializers.CharField(source='our_mission_text', required=False, allow_blank=True)
    ourMissionTextAr = serializers.CharField(source='our_mission_text_ar', required=False, allow_blank=True)

    ourVision = serializers.CharField(source='our_vision', required=False, allow_blank=True)
    ourVisionAr = serializers.CharField(source='our_vision_ar', required=False, allow_blank=True)
    ourVisionText = serializers.CharField(source='our_vision_text', required=False, allow_blank=True)
    ourVisionTextAr = serializers.CharField(source='our_vision_text_ar', required=False, allow_blank=True)

    ourObjective = serializers.CharField(source='our_objective', required=False, allow_blank=True)
    ourObjectiveAr = serializers.CharField(source='our_objective_ar', required=False, allow_blank=True)
    ourObjectiveText = serializers.CharField(source='our_objective_text', required=False, allow_blank=True)
    ourObjectiveTextAr = serializers.CharField(source='our_objective_text_ar', required=False, allow_blank=True)
    objectives = serializers.JSONField(required=False)

    whatWeOffer = serializers.CharField(source='what_we_offer', required=False, allow_blank=True)
    whatWeOfferAr = serializers.CharField(source='what_we_offer_ar', required=False, allow_blank=True)
    whatWeOfferText = serializers.CharField(source='what_we_offer_text', required=False, allow_blank=True)
    whatWeOfferTextAr = serializers.CharField(source='what_we_offer_text_ar', required=False, allow_blank=True)
    offerings = serializers.JSONField(required=False)

    ourImpact = serializers.CharField(source='our_impact', required=False, allow_blank=True)
    ourImpactAr = serializers.CharField(source='our_impact_ar', required=False, allow_blank=True)
    ourImpactText = serializers.CharField(source='our_impact_text', required=False, allow_blank=True)
    ourImpactTextAr = serializers.CharField(source='our_impact_text_ar', required=False, allow_blank=True)
    impact = serializers.JSONField(required=False)

    whyChoose = serializers.CharField(source='why_choose', required=False, allow_blank=True)
    whyChooseAr = serializers.CharField(source='why_choose_ar', required=False, allow_blank=True)
    whyChooseText = serializers.CharField(source='why_choose_text', required=False, allow_blank=True)
    whyChooseTextAr = serializers.CharField(source='why_choose_text_ar', required=False, allow_blank=True)
    whyValues = serializers.JSONField(source='why_values', required=False)

    coreValues = serializers.CharField(source='core_values', required=False, allow_blank=True)
    coreValuesAr = serializers.CharField(source='core_values_ar', required=False, allow_blank=True)
    coreValuesText = serializers.CharField(source='core_values_text', required=False, allow_blank=True)
    coreValuesTextAr = serializers.CharField(source='core_values_text_ar', required=False, allow_blank=True)
    coreValueList = serializers.JSONField(source='core_value_list', required=False)
    sectionVisibility = serializers.JSONField(source='section_visibility', required=False)

    class Meta:
        model = AboutContent
        fields = ['id',
                  'title', 'titleAr', 'description', 'descriptionAr',
                  'browseSession', 'browseSessionAr', 'contactSupport', 'contactSupportAr',
                  'heroImage', 'heroImageAlt',
                  'ourStory', 'ourStoryAr', 'ourStoryText', 'ourStoryTextAr',
                  'ourMission', 'ourMissionAr', 'ourMissionText', 'ourMissionTextAr',
                  'ourVision', 'ourVisionAr', 'ourVisionText', 'ourVisionTextAr',
                  'ourObjective', 'ourObjectiveAr', 'ourObjectiveText', 'ourObjectiveTextAr', 'objectives',
                  'whatWeOffer', 'whatWeOfferAr', 'whatWeOfferText', 'whatWeOfferTextAr', 'offerings',
                  'ourImpact', 'ourImpactAr', 'ourImpactText', 'ourImpactTextAr', 'impact',
                  'whyChoose', 'whyChooseAr', 'whyChooseText', 'whyChooseTextAr', 'whyValues',
                  'coreValues', 'coreValuesAr', 'coreValuesText', 'coreValuesTextAr', 'coreValueList',
                  'published', 'sectionVisibility']
        read_only_fields = ['id']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('sectionVisibility') is not None:
            data['sectionVisibility'] = _canonical_visibility(instance.section_visibility, ABOUT_SECTION_KEYS)
        return data


class ContactContentAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)

    titleAr = serializers.CharField(source='title_ar', required=False, allow_blank=True)
    descriptionAr = serializers.CharField(source='description_ar', required=False, allow_blank=True)
    browseSession = serializers.CharField(source='browse_session', required=False, allow_blank=True)
    browseSessionAr = serializers.CharField(source='browse_session_ar', required=False, allow_blank=True)
    contactSupport = serializers.CharField(source='contact_support', required=False, allow_blank=True)
    contactSupportAr = serializers.CharField(source='contact_support_ar', required=False, allow_blank=True)

    sendMessage = serializers.CharField(source='send_message', required=False, allow_blank=True)
    sendMessageAr = serializers.CharField(source='send_message_ar', required=False, allow_blank=True)
    sendMessageSub = serializers.CharField(source='send_message_sub', required=False, allow_blank=True)
    sendMessageSubAr = serializers.CharField(source='send_message_sub_ar', required=False, allow_blank=True)
    fullName = serializers.CharField(source='full_name', required=False, allow_blank=True)
    fullNameAr = serializers.CharField(source='full_name_ar', required=False, allow_blank=True)
    fullNamePlaceholder = serializers.CharField(source='full_name_placeholder', required=False, allow_blank=True)
    fullNamePlaceholderAr = serializers.CharField(source='full_name_placeholder_ar', required=False, allow_blank=True)
    emailLabel = serializers.CharField(source='email_label', required=False, allow_blank=True)
    emailLabelAr = serializers.CharField(source='email_label_ar', required=False, allow_blank=True)
    emailPlaceholder = serializers.CharField(source='email_placeholder', required=False, allow_blank=True)
    emailPlaceholderAr = serializers.CharField(source='email_placeholder_ar', required=False, allow_blank=True)
    userType = serializers.CharField(source='user_type', required=False, allow_blank=True)
    userTypeAr = serializers.CharField(source='user_type_ar', required=False, allow_blank=True)
    selectUserType = serializers.CharField(source='select_user_type', required=False, allow_blank=True)
    selectUserTypeAr = serializers.CharField(source='select_user_type_ar', required=False, allow_blank=True)
    individual = serializers.CharField(required=False, allow_blank=True)
    individualAr = serializers.CharField(source='individual_ar', required=False, allow_blank=True)
    couple = serializers.CharField(required=False, allow_blank=True)
    coupleAr = serializers.CharField(source='couple_ar', required=False, allow_blank=True)
    organization = serializers.CharField(required=False, allow_blank=True)
    organizationAr = serializers.CharField(source='organization_ar', required=False, allow_blank=True)
    subjectLabel = serializers.CharField(source='subject_label', required=False, allow_blank=True)
    subjectLabelAr = serializers.CharField(source='subject_label_ar', required=False, allow_blank=True)
    subjectPlaceholder = serializers.CharField(source='subject_placeholder', required=False, allow_blank=True)
    subjectPlaceholderAr = serializers.CharField(source='subject_placeholder_ar', required=False, allow_blank=True)
    phoneLabel = serializers.CharField(source='phone_label', required=False, allow_blank=True)
    phoneLabelAr = serializers.CharField(source='phone_label_ar', required=False, allow_blank=True)
    phonePlaceholder = serializers.CharField(source='phone_placeholder', required=False, allow_blank=True)
    phonePlaceholderAr = serializers.CharField(source='phone_placeholder_ar', required=False, allow_blank=True)
    messageLabel = serializers.CharField(source='message_label', required=False, allow_blank=True)
    messageLabelAr = serializers.CharField(source='message_label_ar', required=False, allow_blank=True)
    messagePlaceholder = serializers.CharField(source='message_placeholder', required=False, allow_blank=True)
    messagePlaceholderAr = serializers.CharField(source='message_placeholder_ar', required=False, allow_blank=True)
    sendButton = serializers.CharField(source='send_button', required=False, allow_blank=True)
    sendButtonAr = serializers.CharField(source='send_button_ar', required=False, allow_blank=True)
    successMessage = serializers.CharField(source='success_message', required=False, allow_blank=True)
    successMessageAr = serializers.CharField(source='success_message_ar', required=False, allow_blank=True)
    sending = serializers.CharField(required=False, allow_blank=True)
    sendingAr = serializers.CharField(source='sending_ar', required=False, allow_blank=True)

    contactInfo = serializers.CharField(source='contact_info', required=False, allow_blank=True)
    contactInfoAr = serializers.CharField(source='contact_info_ar', required=False, allow_blank=True)
    officeAddress = serializers.CharField(source='office_address', required=False, allow_blank=True)
    officeAddressAr = serializers.CharField(source='office_address_ar', required=False, allow_blank=True)
    workingHours = serializers.CharField(source='working_hours', required=False, allow_blank=True)
    workingHoursAr = serializers.CharField(source='working_hours_ar', required=False, allow_blank=True)
    generalInquiries = serializers.CharField(source='general_inquiries', required=False, allow_blank=True)
    generalInquiriesAr = serializers.CharField(source='general_inquiries_ar', required=False, allow_blank=True)
    supportHeading = serializers.CharField(source='support_heading', required=False, allow_blank=True)
    supportHeadingAr = serializers.CharField(source='support_heading_ar', required=False, allow_blank=True)
    addressLines = serializers.JSONField(source='address_lines', required=False)
    addressLinesAr = serializers.JSONField(source='address_lines_ar', required=False)
    hoursLines = serializers.JSONField(source='hours_lines', required=False)
    hoursLinesAr = serializers.JSONField(source='hours_lines_ar', required=False)
    inquiriesLines = serializers.JSONField(source='inquiries_lines', required=False)
    inquiriesLinesAr = serializers.JSONField(source='inquiries_lines_ar', required=False)
    supportLines = serializers.JSONField(source='support_lines', required=False)
    supportLinesAr = serializers.JSONField(source='support_lines_ar', required=False)

    ourLocation = serializers.CharField(source='our_location', required=False, allow_blank=True)
    ourLocationAr = serializers.CharField(source='our_location_ar', required=False, allow_blank=True)
    ourLocationText = serializers.CharField(source='our_location_text', required=False, allow_blank=True)
    ourLocationTextAr = serializers.CharField(source='our_location_text_ar', required=False, allow_blank=True)
    mapTitle = serializers.CharField(source='map_title', required=False, allow_blank=True)
    mapTitleAr = serializers.CharField(source='map_title_ar', required=False, allow_blank=True)
    mapEmbedUrl = serializers.CharField(source='map_embed_url', required=False, allow_blank=True)
    latitude = serializers.CharField(required=False, allow_blank=True)
    longitude = serializers.CharField(required=False, allow_blank=True)
    sectionVisibility = serializers.JSONField(source='section_visibility', required=False)

    class Meta:
        model = ContactContent
        fields = ['id',
                  'title', 'titleAr', 'description', 'descriptionAr',
                  'browseSession', 'browseSessionAr', 'contactSupport', 'contactSupportAr',
                  'sendMessage', 'sendMessageAr', 'sendMessageSub', 'sendMessageSubAr',
                  'fullName', 'fullNameAr', 'fullNamePlaceholder', 'fullNamePlaceholderAr',
                  'emailLabel', 'emailLabelAr', 'emailPlaceholder', 'emailPlaceholderAr',
                  'userType', 'userTypeAr', 'selectUserType', 'selectUserTypeAr',
                  'individual', 'individualAr', 'couple', 'coupleAr',
                  'organization', 'organizationAr',
                  'subjectLabel', 'subjectLabelAr', 'subjectPlaceholder', 'subjectPlaceholderAr',
                  'phoneLabel', 'phoneLabelAr', 'phonePlaceholder', 'phonePlaceholderAr',
                  'messageLabel', 'messageLabelAr', 'messagePlaceholder', 'messagePlaceholderAr',
                  'sendButton', 'sendButtonAr', 'successMessage', 'successMessageAr',
                  'sending', 'sendingAr',
                  'contactInfo', 'contactInfoAr', 'officeAddress', 'officeAddressAr',
                  'workingHours', 'workingHoursAr', 'generalInquiries', 'generalInquiriesAr',
                  'supportHeading', 'supportHeadingAr',
                  'addressLines', 'addressLinesAr', 'hoursLines', 'hoursLinesAr',
                  'inquiriesLines', 'inquiriesLinesAr', 'supportLines', 'supportLinesAr',
                  'ourLocation', 'ourLocationAr', 'ourLocationText', 'ourLocationTextAr',
                  'mapTitle', 'mapTitleAr', 'mapEmbedUrl', 'latitude', 'longitude',
                  'published', 'sectionVisibility']
        read_only_fields = ['id']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('sectionVisibility') is not None:
            data['sectionVisibility'] = _canonical_visibility(instance.section_visibility, CONTACT_SECTION_KEYS)
        return data


class FooterLinkAdminSerializer(serializers.Serializer):
    """Writable footer link: {label, labelAr, href}."""

    label = serializers.CharField(required=False, allow_blank=True)
    labelAr = serializers.CharField(required=False, allow_blank=True)
    href = serializers.CharField(required=False, allow_blank=True)


class FooterContentAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)
    logoUrl = serializers.CharField(source='logo_url', required=False, allow_blank=True)
    brandText = serializers.CharField(source='brand_text', required=False, allow_blank=True)
    brandTextAr = serializers.CharField(source='brand_text_ar', required=False, allow_blank=True)
    governmentLabel = serializers.CharField(source='government_label', required=False, allow_blank=True)
    governmentLabelAr = serializers.CharField(source='government_label_ar', required=False, allow_blank=True)
    quickLinksHeading = serializers.CharField(source='quick_links_heading', required=False, allow_blank=True)
    quickLinksHeadingAr = serializers.CharField(source='quick_links_heading_ar', required=False, allow_blank=True)
    resourceLinksHeading = serializers.CharField(source='resource_links_heading', required=False, allow_blank=True)
    resourceLinksHeadingAr = serializers.CharField(source='resource_links_heading_ar', required=False, allow_blank=True)
    contactsHeading = serializers.CharField(source='contacts_heading', required=False, allow_blank=True)
    contactsHeadingAr = serializers.CharField(source='contacts_heading_ar', required=False, allow_blank=True)
    quickLinks = FooterLinkAdminSerializer(source='quick_links', many=True, required=False)
    resourceLinks = FooterLinkAdminSerializer(source='resource_links', many=True, required=False)
    addressAr = serializers.CharField(source='address_ar', required=False, allow_blank=True)
    copyrightText = serializers.CharField(source='copyright_text', required=False, allow_blank=True)
    copyrightTextAr = serializers.CharField(source='copyright_text_ar', required=False, allow_blank=True)
    builtForText = serializers.CharField(source='built_for_text', required=False, allow_blank=True)
    builtForTextAr = serializers.CharField(source='built_for_text_ar', required=False, allow_blank=True)
    sectionVisibility = serializers.JSONField(source='section_visibility', required=False)

    class Meta:
        model = FooterContent
        fields = ['id',
                  'logoUrl',
                  'brandText', 'brandTextAr', 'governmentLabel', 'governmentLabelAr',
                  'quickLinksHeading', 'quickLinksHeadingAr',
                  'resourceLinksHeading', 'resourceLinksHeadingAr',
                  'contactsHeading', 'contactsHeadingAr',
                  'quickLinks', 'resourceLinks',
                  'phone', 'email', 'address', 'addressAr',
                  'copyrightText', 'copyrightTextAr', 'builtForText', 'builtForTextAr',
                  'published', 'sectionVisibility']
        read_only_fields = ['id']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('sectionVisibility') is not None:
            data['sectionVisibility'] = _canonical_visibility(instance.section_visibility, FOOTER_SECTION_KEYS)
        return data


class MediaItemAdminSerializer(AdminArMachineFlagMixin, serializers.ModelSerializer):
    id = serializers.UUIDField(source='pk', read_only=True)
    fileUrl = serializers.URLField(source='file_url', required=False, allow_blank=True)
    altAr = serializers.CharField(source='alt_ar', required=False, allow_blank=True)
    captionAr = serializers.CharField(source='caption_ar', required=False, allow_blank=True)
    fileSize = serializers.IntegerField(source='file_size', required=False)

    class Meta:
        model = MediaItem
        fields = ['id', 'slug', 'fileUrl', 'filename', 'alt', 'altAr', 'caption', 'captionAr',
                  'category', 'fileSize', 'width', 'height', 'status']
        read_only_fields = ['id', 'slug']

    def create(self, validated_data):
        # Resolve the slug BEFORE the INSERT (see ShortAdminSerializer.create).
        if not validated_data.get('slug'):
            validated_data['slug'] = unique_slug(
                MediaItem, validated_data.get('filename') or 'media'
            )
        return super().create(validated_data)