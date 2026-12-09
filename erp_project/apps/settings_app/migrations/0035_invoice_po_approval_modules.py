from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('settings_app', '0034_companysettings_pdf_watermark'),
    ]

    operations = [
        migrations.AlterField(
            model_name='approvalconfiguration',
            name='module',
            field=models.CharField(
                choices=[
                    ('purchase_request', 'Purchase Request'),
                    ('inventory_request', 'Consumable / Inventory Request'),
                    ('inventory_item', 'Inventory Item Creation'),
                    ('inventory_adjustment', 'Inventory Stock Adjustment'),
                    ('service_request', 'Service Request'),
                    ('estimate', 'Sales Estimate'),
                    ('invoice', 'Tax Invoice'),
                    ('purchase_order', 'Purchase Order'),
                    ('project', 'Project'),
                    ('project_conversion', 'Project from estimate (draft)'),
                    ('project_operation_access', 'Project operation access (estimate)'),
                    ('leave', 'Leave Request'),
                ],
                max_length=50,
                unique=True,
            ),
        ),
    ]
