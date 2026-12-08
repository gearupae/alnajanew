from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('settings_app', '0033_companysettings_phone_max_length'),
    ]

    operations = [
        migrations.AddField(
            model_name='companysettings',
            name='show_pdf_watermark',
            field=models.BooleanField(
                default=False,
                help_text='If on, the company watermark is printed in the background of letterhead PDFs.',
            ),
        ),
        migrations.AddField(
            model_name='companysettings',
            name='pdf_watermark_image',
            field=models.ImageField(
                blank=True,
                help_text='Optional watermark image. If empty, the official Al Najah flame mark is used.',
                null=True,
                upload_to='company/pdf_watermark/',
            ),
        ),
    ]
