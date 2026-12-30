from django.db import migrations, models


def set_working_days_to_30(apps, schema_editor):
    PayrollSettings = apps.get_model('hr', 'PayrollSettings')
    PayrollSettings.objects.filter(pk=1).update(working_days_in_month=30)


class Migration(migrations.Migration):

    dependencies = [
        ('hr', '0035_employee_advance_direct_repayment'),
    ]

    operations = [
        migrations.AlterField(
            model_name='payrollsettings',
            name='working_days_in_month',
            field=models.PositiveIntegerField(
                default=30,
                help_text='Hourly salary = monthly salary / this value / 8 hours.',
            ),
        ),
        migrations.RunPython(set_working_days_to_30, migrations.RunPython.noop),
    ]
