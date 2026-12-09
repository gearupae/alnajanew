import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('sales', '0044_quotation_number_quot_series'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice',
            name='approval_rejection_reason',
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='invoice',
            name='approval_status',
            field=models.CharField(
                choices=[
                    ('none', 'Not submitted'),
                    ('pending', 'Pending Approval'),
                    ('approved', 'Approved'),
                    ('rejected', 'Rejected'),
                ],
                default='none',
                help_text='When tax invoice approval is configured, draft invoices must be approved before posting.',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='invoice',
            name='approval_submitted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='invoice',
            name='approval_submitted_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='invoice_approval_submissions',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
