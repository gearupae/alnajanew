from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('settings_app', '0031_invoice_terms_templates'),
    ]

    operations = [
        migrations.AddField(
            model_name='companysettings',
            name='invoice_stamp_image',
            field=models.ImageField(
                blank=True,
                help_text='Company stamp shown on invoice PDFs when the invoice has Show stamp on PDF enabled.',
                null=True,
                upload_to='company/invoice_stamp/',
            ),
        ),
    ]
