from django.db import migrations


def initialize_existing_variants(apps, schema_editor):
    ProductVariant = apps.get_model('catalogue', 'ProductVariant')
    Inventory = apps.get_model('inventory', 'Inventory')

    for variant in ProductVariant.objects.all().iterator():
        Inventory.objects.get_or_create(
            variant_id=variant.id,
            defaults={
                'on_hand_stock': 0,
                'reserved_stock': 0,
                'low_stock_threshold': 5,
                'is_configured': False,
            },
        )


def remove_unconfigured_zero_inventory(apps, schema_editor):
    Inventory = apps.get_model('inventory', 'Inventory')
    Inventory.objects.filter(
        is_configured=False,
        on_hand_stock=0,
        reserved_stock=0,
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(
            initialize_existing_variants,
            reverse_code=remove_unconfigured_zero_inventory,
        ),
    ]
