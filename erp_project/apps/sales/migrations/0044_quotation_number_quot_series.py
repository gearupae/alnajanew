from django.db import migrations


def remap_quotation_numbers(apps, schema_editor):
    from apps.sales.estimate_numbering import reformat_existing_estimate_numbers

    reformat_existing_estimate_numbers(dry_run=False)

    NumberSeries = apps.get_model('settings_app', 'NumberSeries')
    NumberSeries.objects.filter(document_type='ESTIMATE').update(
        prefix='QUOT',
        next_number=1900,
        padding=4,
    )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0043_invoice_show_stamp_on_pdf'),
        ('settings_app', '0034_companysettings_pdf_watermark'),
    ]

    operations = [
        migrations.RunPython(remap_quotation_numbers, noop_reverse),
    ]
