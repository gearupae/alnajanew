from django.db import migrations, models


def sync_invoice_status_from_approval(apps, schema_editor):
    Invoice = apps.get_model('sales', 'Invoice')
    Invoice.objects.filter(status='draft', approval_status='pending').update(status='pending_approval')
    Invoice.objects.filter(status='draft', approval_status='approved').update(status='approved')
    Invoice.objects.filter(status='draft', approval_status='rejected').update(status='rejected')


def noop_reverse(apps, schema_editor):
    Invoice = apps.get_model('sales', 'Invoice')
    Invoice.objects.filter(
        status__in=['pending_approval', 'approved', 'rejected']
    ).update(status='draft')


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0045_invoice_approval_status'),
    ]

    operations = [
        migrations.AlterField(
            model_name='invoice',
            name='status',
            field=models.CharField(
                choices=[
                    ('draft', 'Draft'),
                    ('pending_approval', 'Pending Approval'),
                    ('approved', 'Approved'),
                    ('rejected', 'Rejected'),
                    ('posted', 'Posted'),
                    ('sent', 'Sent'),
                    ('paid', 'Paid'),
                    ('partial', 'Partially Paid'),
                    ('overdue', 'Overdue'),
                    ('cancelled', 'Cancelled'),
                ],
                default='draft',
                max_length=20,
            ),
        ),
        migrations.RunPython(sync_invoice_status_from_approval, noop_reverse),
    ]
