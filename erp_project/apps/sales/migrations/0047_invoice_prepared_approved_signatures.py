from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0046_invoice_approval_document_status'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice',
            name='approved_by_name',
            field=models.CharField(
                blank=True,
                help_text='Name printed under Approved by on the invoice PDF.',
                max_length=200,
            ),
        ),
        migrations.AddField(
            model_name='invoice',
            name='approved_by_signature',
            field=models.ImageField(
                blank=True,
                help_text='Approved-by signature image.',
                null=True,
                upload_to='invoice_signatures/',
            ),
        ),
        migrations.AddField(
            model_name='invoice',
            name='prepared_by',
            field=models.CharField(
                blank=True,
                help_text='Name printed under Prepared by on the invoice PDF.',
                max_length=200,
            ),
        ),
        migrations.AddField(
            model_name='invoice',
            name='prepared_by_signature',
            field=models.ImageField(
                blank=True,
                help_text='Prepared-by signature image.',
                null=True,
                upload_to='invoice_signatures/',
            ),
        ),
    ]
