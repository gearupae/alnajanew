import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('purchase', '0034_expenseclaim_paid_from_card'),
    ]

    operations = [
        migrations.AddField(
            model_name='purchaseorder',
            name='approval_rejection_reason',
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='purchaseorder',
            name='approval_status',
            field=models.CharField(
                choices=[
                    ('none', 'Not submitted'),
                    ('pending', 'Pending Approval'),
                    ('approved', 'Approved'),
                    ('rejected', 'Rejected'),
                ],
                default='none',
                help_text='When purchase order approval is configured, draft POs must be approved before confirm or send.',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='purchaseorder',
            name='approval_submitted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='purchaseorder',
            name='approval_submitted_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='purchase_order_approval_submissions',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
