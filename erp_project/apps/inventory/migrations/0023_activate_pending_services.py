from django.db import migrations


def activate_pending_services(apps, schema_editor):
    """Make existing services usable without touching products or other fields."""
    Item = apps.get_model('inventory', 'Item')
    Item.objects.filter(item_type='service', status='pending_approval').update(status='active')


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0022_alter_item_options'),
    ]

    operations = [
        migrations.RunPython(activate_pending_services, migrations.RunPython.noop),
    ]
