from itertools import groupby

from django.db import migrations


REASON_PRIORITY = {
    'manual': 1, 'invalid': 2, 'hard_bounce': 3,
    'unsubscribe': 4, 'complaint': 5,
}
STATUS_REASON = {
    'suppressed': 'manual', 'bounced': 'hard_bounce', 'unsubscribed': 'unsubscribe',
}
REASON_STATUS = {
    'hard_bounce': 'bounced', 'unsubscribe': 'unsubscribed',
}


def merge_library(apps, schema_editor):
    db = schema_editor.connection.alias
    contacts = apps.get_model('mailing', 'Contact').objects.using(db)
    lists = apps.get_model('mailing', 'ContactList')
    memberships = lists.contacts.through.objects.using(db)
    suppressions = apps.get_model('mailing', 'Suppression').objects.using(db)
    templates = apps.get_model('mailing', 'EmailTemplate').objects.using(db)
    campaigns = apps.get_model('mailing', 'Campaign').objects.using(db)

    # Merge active duplicates while keeping the original recipient/contact links.
    rows = contacts.filter(active_record=True).order_by('email', 'workspace', 'pk')
    for email, group in groupby(rows.iterator(), key=lambda contact: contact.email):
        canonical, *duplicates = group
        reasons = [STATUS_REASON[c.status] for c in [canonical, *duplicates] if c.status in STATUS_REASON]
        reasons.extend(suppressions.filter(email=email).values_list('reason', flat=True))
        if reasons:
            reason = max(reasons, key=lambda value: REASON_PRIORITY.get(value, 0))
            canonical.status = REASON_STATUS.get(reason, 'suppressed')
        canonical.workspace = ''
        canonical.save(using=db, update_fields=['workspace', 'status'])
        for duplicate in duplicates:
            for list_id in memberships.filter(contact_id=duplicate.pk).values_list('contactlist_id', flat=True).iterator():
                memberships.get_or_create(contactlist_id=list_id, contact_id=canonical.pk)
            memberships.filter(contact_id=duplicate.pk).delete()
            contacts.filter(pk=duplicate.pk).update(active_record=None, merged_into_id=canonical.pk)
        if reasons:
            suppressions.update_or_create(
                email=email, workspace='', defaults={'contact_id': canonical.pk, 'reason': reason},
            )

    # Suppressions also exist for addresses without an active contact.
    rows = suppressions.exclude(workspace='').order_by('email', 'pk')
    for email, group in groupby(rows.iterator(), key=lambda entry: entry.email):
        best = max(group, key=lambda entry: REASON_PRIORITY.get(entry.reason, 0))
        current, created = suppressions.get_or_create(
            email=email, workspace='', defaults={'contact_id': best.contact_id, 'reason': best.reason},
        )
        if not created and REASON_PRIORITY.get(best.reason, 0) > REASON_PRIORITY.get(current.reason, 0):
            current.reason = best.reason
            current.save(using=db, update_fields=['reason'])

    lists.objects.using(db).update(workspace='')
    templates.filter(workspace='').update(shared=True)
    content_fields = ('subject', 'html_content', 'text_content')
    for campaign in campaigns.filter(status='draft', template__isnull=False).select_related('template').iterator():
        if campaign.template.shared or campaign.template.workspace == campaign.workspace:
            for field in content_fields:
                if not getattr(campaign, field):
                    setattr(campaign, field, getattr(campaign.template, field))
            campaign.template_copied = True
            campaign.save(using=db, update_fields=[*content_fields, 'template_copied'])


class Migration(migrations.Migration):
    dependencies = [('mailing', '0004_shared_library')]
    operations = [migrations.RunPython(merge_library)]
