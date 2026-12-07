from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0041_invoice_due_date_optional'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice',
            name='terms_and_conditions',
            field=models.TextField(
                blank=True,
                help_text='Terms and conditions printed on the invoice PDF.',
            ),
        ),
    ]
