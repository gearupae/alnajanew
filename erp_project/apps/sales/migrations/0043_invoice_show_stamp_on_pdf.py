from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0042_invoice_terms_and_conditions'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice',
            name='show_stamp_on_pdf',
            field=models.BooleanField(
                default=True,
                help_text='If true, the company stamp from Settings is printed on the invoice PDF.',
            ),
        ),
    ]
