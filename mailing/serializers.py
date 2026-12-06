from django.db.models import Q
from rest_framework import serializers
from .models import Contact, ContactList, EmailTemplate, Campaign, CampaignRecipient, CampaignReply

from .services import blocked


class WorkspaceSerializer(serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        fields.pop('workspace', None)
        fields.pop('active_record', None)
        fields.pop('archived', None)
        fields.pop('merged_into', None)
        fields.pop('template_copied', None)
        fields.pop('sender_signature', None)
        workspace = self.context.get('workspace', '')
        for name in ('contacts', 'contact_lists', 'template'):
            if name in fields:
                field = fields[name]
                relation = field.child_relation if hasattr(field, 'child_relation') else field
                if name == 'template':
                    visible = Q(workspace=workspace) | Q(shared=True)
                    if isinstance(self.instance, Campaign):
                        visible |= Q(pk=self.instance.template_id)
                    relation.queryset = relation.queryset.filter(visible)
                else:
                    relation.queryset = relation.queryset.filter(workspace='')
                if name == 'contacts':
                    relation.queryset = relation.queryset.filter(active_record=True)
        return fields


class ContactSerializer(WorkspaceSerializer):
    blacklisted = serializers.SerializerMethodField()

    def get_blacklisted(self, contact):
        if hasattr(contact, 'is_blacklisted'):
            return contact.is_blacklisted or contact.status != 'active'
        return blocked(contact.email, contact)

    email = serializers.EmailField()
    class Meta:
        model = Contact
        fields = '__all__'
        read_only_fields = ['created_at', 'updated_at', 'last_email_sent_at', 'last_email_opened_at', 'unsubscribed_at', 'bounced_at']

    def validate_email(self, value):
        value = value.strip().lower()
        existing = Contact.objects.filter(
            email=value, workspace=self.context.get('workspace', ''), active_record=True,
        )
        if self.instance:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise serializers.ValidationError('A contact with this email already exists.')
        return value

class ContactListSerializer(WorkspaceSerializer):
    class Meta:
        model = ContactList
        fields = '__all__'

class EmailTemplateSerializer(WorkspaceSerializer):
    can_edit = serializers.SerializerMethodField()

    def get_can_edit(self, template):
        request = self.context.get('request')
        return bool(request and (request.user.is_staff or
                                 template.workspace == self.context['workspace']))

    class Meta:
        model = EmailTemplate
        fields = '__all__'

class CampaignSerializer(WorkspaceSerializer):
    excluded_emails = serializers.ListField(
        child=serializers.EmailField(max_length=254), max_length=1000, required=False,
    )

    def validate_excluded_emails(self, values):
        return list(dict.fromkeys(email.lower() for email in values))

    def copy_template(self, values, previous=None):
        template = values.get('template')
        if template and (previous is None or template.pk != previous.template_id):
            for field in ('subject', 'html_content', 'text_content'):
                current = getattr(previous, field, '')
                values[field] = values.get(field, current) or getattr(template, field)
            values['template_copied'] = True

    def create(self, validated_data):
        self.copy_template(validated_data)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        self.copy_template(validated_data, instance)
        return super().update(instance, validated_data)

    class Meta:
        model = Campaign
        fields = '__all__'
        read_only_fields = ['status', 'scheduled_at', 'started_at', 'completed_at', 'total_recipients',
            'sent_count', 'delivered_count', 'bounced_count', 'failed_count', 'opened_count',
            'clicked_count', 'unsubscribed_count', 'replied_count', 'created_at', 'updated_at']

    def validate(self, attrs):
        for field in ('subject', 'from_name'):
            if '\n' in attrs.get(field, '') or '\r' in attrs.get(field, ''):
                raise serializers.ValidationError({field: 'Line breaks are not allowed.'})
        return attrs

class RecipientSerializer(serializers.ModelSerializer):
    unsubscribed_at = serializers.SerializerMethodField()

    def get_unsubscribed_at(self, recipient):
        unsubscribe = getattr(recipient, 'unsubscribe', None)
        return serializers.DateTimeField().to_representation(unsubscribe.created_at) if unsubscribe else None

    class Meta:
        model = CampaignRecipient
        exclude = ['delivery_payload', 'unsubscribe_token']

class ReplySerializer(serializers.ModelSerializer):
    recipient_email = serializers.CharField(source='campaign_recipient.email', read_only=True)
    recipient_name = serializers.SerializerMethodField()
    recipient_company = serializers.CharField(source='campaign_recipient.company', read_only=True)

    def get_recipient_name(self, reply):
        recipient = reply.campaign_recipient
        return f'{recipient.first_name} {recipient.last_name}'.strip()

    class Meta:
        model = CampaignReply
        fields = ['id', 'campaign_recipient', 'recipient_email', 'recipient_name', 'recipient_company', 'from_email',
                  'subject', 'text_content', 'auto_reply', 'received_at', 'forwarded_at']
        read_only_fields = fields

class ContactIDsSerializer(serializers.Serializer):
    contact_ids = serializers.PrimaryKeyRelatedField(queryset=Contact.objects.all(), many=True, allow_empty=False)

    def get_fields(self):
        fields = super().get_fields()
        fields['contact_ids'].child_relation.queryset = Contact.objects.filter(
            workspace=self.context['workspace'], active_record=True,
        )
        return fields

class ScheduleSerializer(serializers.Serializer):
    scheduled_at = serializers.DateTimeField()

class TestEmailSerializer(serializers.Serializer):
    email = serializers.EmailField()
