from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction, IntegrityError
from django.db.models import Exists, OuterRef, Q, Sum
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
from celery.result import AsyncResult
from field.access import mailer_users
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from .models import Contact, ContactList, Campaign, EmailTemplate, CampaignRecipient, CampaignAttachment, CampaignReply, Suppression
from .serializers import (ContactSerializer, ContactListSerializer, CampaignSerializer, EmailTemplateSerializer,
                          RecipientSerializer, ReplySerializer, ContactIDsSerializer, ScheduleSerializer, TestEmailSerializer)
from .services import (prepare_campaign, queue_campaign, schedule_campaign, cancel_campaign, import_contacts,
                       require_draft, unsubscribe_recipient, test_campaign, DeliveryError)
from .utils import render_content
from .permissions import IsEmailAdmin, SharedAudiencePermission, can_manage_audience
from .workspaces import workspace_for
from .drafting import TONES, draft_campaign_content

class SafeDestroyMixin:
    def perform_destroy(self, instance):
        try:
            instance.delete()
        except ProtectedError:
            raise ValidationError('This record has delivery history and cannot be deleted.')

class WorkspaceViewSet(SafeDestroyMixin, viewsets.ModelViewSet):
    @cached_property
    def workspace(self):
        return workspace_for(self.request)

    def get_queryset(self):
        return super().get_queryset().filter(workspace=self.workspace)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'workspace': self.workspace}

    def perform_create(self, serializer):
        serializer.save(workspace=self.workspace)


class SharedAudienceViewSet(WorkspaceViewSet):
    permission_classes = [IsAuthenticated, SharedAudiencePermission]
    workspace = ''


class ContactViewSet(SharedAudienceViewSet):
    queryset = Contact.objects.all()
    serializer_class = ContactSerializer
    search_fields = ['first_name', 'last_name', 'email', 'company', 'position']
    filterset_fields = ['status', 'company', 'contact_lists']
    ordering_fields = ['email', 'company', 'created_at', 'first_name', 'last_name']

    def get_queryset(self):
        queryset = super().get_queryset().filter(active_record=True)
        if self.action in ('update', 'partial_update'):
            queryset = queryset.select_for_update()
        return queryset.annotate(is_blacklisted=Exists(Suppression.objects.filter(
            email=OuterRef('email'), workspace__in=['', self.workspace],
        )))

    def save_contact(self, serializer, **kwargs):
        try:
            with transaction.atomic():
                serializer.save(**kwargs)
        except IntegrityError:
            raise ValidationError({'email': 'A contact with this email already exists.'})

    def perform_create(self, serializer):
        self.save_contact(serializer, workspace=self.workspace)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        self.save_contact(serializer)
        del serializer.instance.is_blacklisted

    @transaction.atomic
    def perform_destroy(self, instance):
        contact = get_object_or_404(Contact.objects.select_for_update(), pk=instance.pk, active_record=True)
        contact.active_record = None
        contact.save(update_fields=['active_record', 'updated_at'])
        contact.contact_lists.clear()

    @action(detail=False, methods=['post'], url_path='import')
    def import_csv(self, request):
        upload = request.FILES.get('file')
        if not upload:
            raise ValidationError('Provide a CSV in the file field (multipart/form-data).')
        return Response(import_contacts(upload, request.data.get('contact_list_id'), request.data.get('group_by', 'auto'), request.data.get('preview') == 'true', self.workspace))

class ContactListViewSet(SharedAudienceViewSet):
    queryset = ContactList.objects.all()
    serializer_class = ContactListSerializer
    search_fields = ['name']

    @action(detail=True, url_path='delete-impact')
    def delete_impact(self, request, pk=None):
        if not can_manage_audience(request.user):
            raise PermissionDenied(SharedAudiencePermission.message)
        target = self.get_object()
        return Response({'draft_count': Campaign.objects.filter(
            contact_lists=target, status='draft', archived=False,
        ).count()})

    def change_contacts(self, request, add):
        serializer = ContactIDsSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        target = self.get_object()
        method = target.contacts.add if add else target.contacts.remove
        method(*serializer.validated_data['contact_ids'])
        return Response(self.get_serializer(target).data)

    @action(detail=True, methods=['post'], url_path='add-contacts')
    def add_contacts(self, request, pk=None):
        return self.change_contacts(request, True)

    @action(detail=True, methods=['post'], url_path='remove-contacts')
    def remove_contacts(self, request, pk=None):
        return self.change_contacts(request, False)

class EmailTemplateViewSet(WorkspaceViewSet):
    queryset = EmailTemplate.objects.all()
    serializer_class = EmailTemplateSerializer
    search_fields = ['name', 'subject']

    def get_queryset(self):
        return self.queryset.filter(Q(workspace=self.workspace) | Q(shared=True))

    def get_object(self):
        template = super().get_object()
        if self.action in ('update', 'partial_update', 'destroy') and (
            template.workspace != self.workspace and not self.request.user.is_staff
        ):
            raise PermissionDenied('Only the template owner or an administrator can change it.')
        return template

    @action(detail=True, methods=['post'])
    def preview(self, request, pk=None):
        template = self.get_object()
        if not isinstance(request.data, dict):
            raise ValidationError('Provide a JSON object of sample variables.')
        return Response(render_content(template.subject, template.html_content, template.text_content, request.data))

class DraftRequestSerializer(serializers.Serializer):
    contact_lists = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=20)
    brief = serializers.CharField(min_length=10, max_length=4000)
    tone = serializers.ChoiceField(choices=TONES, default='professional')


class ClaudeDraftThrottle(UserRateThrottle):
    # Each draft is a paid API call, so cap how many one user can start.
    scope = 'claude_draft'

    def get_rate(self):
        return settings.CLAUDE_DRAFT_RATE


class CampaignViewSet(WorkspaceViewSet):
    queryset = Campaign.objects.all()
    serializer_class = CampaignSerializer
    search_fields = ['name', 'subject']
    filterset_fields = ['status']
    ordering_fields = ['created_at', 'scheduled_at', 'name']

    def get_queryset(self):
        return super().get_queryset().filter(archived=False)

    @action(detail=True, methods=['get', 'post'])
    @transaction.atomic
    def attachments(self, request, pk=None):
        campaign = Campaign.objects.select_for_update().get(pk=self.get_object().pk)
        if request.method == 'POST':
            require_draft(campaign)
            upload = request.FILES.get('file')
            if not upload or not 0 < upload.size <= 3 * 1024 * 1024:
                raise ValidationError('Choose a non-empty file up to 3 MB.')
            current = campaign.attachments.aggregate(total=Sum('size'))['total'] or 0
            if campaign.attachments.count() >= 5 or current + upload.size > 8 * 1024 * 1024:
                raise ValidationError('Use at most 5 attachments, totalling 8 MB.')
            filename = upload.name.replace('\\', '/').rsplit('/', 1)[-1].replace('\r', '').replace('\n', '')
            if not filename or len(filename) > 255:
                raise ValidationError('Use a filename of 1 to 255 characters.')
            CampaignAttachment.objects.create(campaign=campaign, filename=filename, size=upload.size, content=upload.read())
        return Response(list(campaign.attachments.values('id', 'filename', 'size')))

    @action(detail=True, methods=['delete'], url_path=r'attachments/(?P<attachment_id>[0-9]+)')
    @transaction.atomic
    def remove_attachment(self, request, pk=None, attachment_id=None):
        campaign = Campaign.objects.select_for_update().get(pk=self.get_object().pk)
        require_draft(campaign)
        get_object_or_404(CampaignAttachment, pk=attachment_id, campaign=campaign).delete()
        return Response(status=204)

    def filter_queryset(self, queryset):
        # Recipient filters belong to the nested recipient collection.
        if self.action == 'recipients':
            return queryset
        return super().filter_queryset(queryset)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        campaign = Campaign.objects.select_for_update().get(pk=self.get_object().pk)
        require_draft(campaign)
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        campaign = get_object_or_404(self.get_queryset().select_for_update(), pk=self.get_object().pk)
        campaign.archived = True
        if campaign.status in ('scheduled', 'queued', 'sending'):
            campaign.status = 'cancelled'
        campaign.save(update_fields=['archived', 'status', 'updated_at'])
        return Response(status=204)

    @action(detail=True, methods=['post'])
    def prepare(self, request, pk=None):
        return Response(prepare_campaign(self.get_object().pk))

    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        campaign = queue_campaign(self.get_object().pk)
        return Response({'campaign_id': campaign.pk, 'status': campaign.status, 'recipients': campaign.total_recipients}, status=202)

    @action(detail=True, methods=['post'])
    def schedule(self, request, pk=None):
        serializer = ScheduleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        campaign = schedule_campaign(self.get_object().pk, serializer.validated_data['scheduled_at'])
        return Response(self.get_serializer(campaign).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return Response(self.get_serializer(cancel_campaign(self.get_object().pk)).data)

    @action(detail=True, methods=['post'])
    def test(self, request, pk=None):
        serializer = TestEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        campaign = self.get_object()
        try:
            result = test_campaign(campaign, serializer.validated_data['email'])
        except DeliveryError as exc:
            return Response({'detail': str(exc)}, status=503 if exc.temporary else 400)
        return Response(result)

    @action(detail=True)
    def recipients(self, request, pk=None):
        recipients = self.get_object().recipients.select_related('unsubscribe')
        for field in ('status', 'email', 'company'):
            if request.query_params.get(field):
                recipients = recipients.filter(**{field: request.query_params[field]})
        engagement = request.query_params.get('engagement')
        engagement_filters = {'opened': {'opened_at__isnull': False}, 'clicked': {'clicked_at__isnull': False},
                              'unsubscribed': {'unsubscribe__isnull': False}, 'replied': {'replied_at__isnull': False}}
        if engagement:
            if engagement not in engagement_filters:
                raise ValidationError({'engagement': 'Use opened, clicked, replied or unsubscribed.'})
            recipients = recipients.filter(**engagement_filters[engagement])
        if request.query_params.get('search'):
            term = request.query_params['search']
            recipients = recipients.filter(Q(email__icontains=term) | Q(company__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term))
        return self.get_paginated_response(RecipientSerializer(self.paginate_queryset(recipients), many=True).data)

    @action(detail=True)
    def replies(self, request, pk=None):
        replies = CampaignReply.objects.filter(campaign_recipient__campaign=self.get_object()).select_related('campaign_recipient')
        if request.query_params.get('include_auto') != 'true':
            replies = replies.filter(auto_reply=False)
        return self.get_paginated_response(ReplySerializer(self.paginate_queryset(replies), many=True).data)

    @action(detail=False, methods=['post'], url_path='draft', throttle_classes=[ClaudeDraftThrottle])
    def start_draft(self, request):
        if not settings.ANTHROPIC_API_KEY:
            return Response({'detail': 'Drafting with Claude is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        fields = DraftRequestSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        data = fields.validated_data
        job = draft_campaign_content.delay(request.user.pk, sorted(set(data['contact_lists'])), data['brief'],
                                           data['tone'], self.workspace)
        return Response({'id': job.id, 'status': 'pending'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=False, url_path=r'draft/(?P<job_id>[0-9a-f-]{36})')
    def draft_result(self, request, job_id=None):
        job = AsyncResult(job_id)
        if not job.ready():
            return Response({'status': 'pending'})
        result = job.result if job.successful() else None
        # Only the user who started the draft may read it.
        if not isinstance(result, dict) or result.get('owner') != request.user.pk:
            return Response({'detail': 'Draft not found.'}, status=status.HTTP_404_NOT_FOUND)
        if 'error' in result:
            return Response({'status': 'failed', 'detail': result['error']})
        return Response({'status': 'done', 'draft': result['draft']})

    @action(detail=True)
    def analytics(self, request, pk=None):
        campaign = self.get_object()
        result = {name: getattr(campaign, name + '_count') for name in ('sent', 'delivered', 'bounced', 'failed', 'opened', 'clicked', 'unsubscribed', 'replied')}
        result['total'] = campaign.total_recipients
        for rate, numerator, denominator in [('delivery', 'delivered', 'sent'), ('bounce', 'bounced', 'sent'),
            ('open', 'opened', 'delivered'), ('click', 'clicked', 'delivered'), ('unsubscribe', 'unsubscribed', 'sent'),
            ('reply', 'replied', 'delivered')]:
            result[rate + '_rate'] = round(result[numerator] / result[denominator] * 100, 2) if result[denominator] else None
        return Response(result)

@api_view(['GET'])
def dashboard(request):
    workspace = workspace_for(request)
    contacts = Contact.objects.filter(workspace='', active_record=True)
    campaigns = Campaign.objects.filter(workspace=workspace, archived=False)
    result = {'total_contacts': contacts.count(), 'total_campaigns': campaigns.count()}
    for status in ('active', 'unsubscribed', 'bounced', 'suppressed'):
        result[status + '_contacts'] = contacts.filter(status=status).count()
    for status in ('draft', 'scheduled', 'completed'):
        result[status + '_campaigns'] = campaigns.filter(status=status).count()
    for name in ('sent', 'delivered', 'bounced', 'failed'):
        result['total_' + name] = campaigns.aggregate(value=Sum(name + '_count'))['value'] or 0
    result['recent_campaigns'] = CampaignSerializer(campaigns[:5], many=True).data
    return Response(result)

@api_view(['GET'])
def workspaces(request):
    access = {'can_manage_audience': can_manage_audience(request.user)}
    if not request.user.is_staff:
        return Response({**access, 'can_switch': False, 'users': []})
    users = mailer_users(get_user_model().objects.exclude(pk=request.user.pk)).order_by('username')
    return Response({**access, 'can_switch': True, 'users': list(users.values('id', 'username'))})


@api_view(['GET'])
@permission_classes([IsEmailAdmin])
def settings_status(request):
    return Response({'provider': 'resend', 'api_configured': bool(settings.RESEND_API_KEY),
        'from_email_configured': bool(settings.RESEND_FROM_EMAIL), 'reply_to_configured': bool(settings.RESEND_REPLY_TO),
        'webhook_secret_configured': bool(settings.RESEND_WEBHOOK_SECRET)})

@api_view(['GET', 'POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def unsubscribe(request, token):
    get_object_or_404(CampaignRecipient, unsubscribe_token=token)
    if request.method == 'GET' and 'text/html' in request.META.get('HTTP_ACCEPT', ''):
        from django.shortcuts import redirect
        from urllib.parse import quote
        return redirect(settings.FRONTEND_URL + '/unsubscribe/' + quote(token, safe=''))
    unsubscribe_recipient(token)
    return Response({'detail': 'You have been unsubscribed. You will receive no further marketing emails.'})
