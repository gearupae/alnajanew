from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('settings_app', '0032_invoice_stamp_image'),
    ]

    operations = [
        migrations.AlterField(
            model_name='companysettings',
            name='phone',
            field=models.CharField(
                blank=True,
                help_text='One or more numbers, separated by commas (e.g. 054 224 3600, 054 224 3601).',
                max_length=80,
            ),
        ),
    ]
