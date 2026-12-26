from django.db import migrations, models


def normalize_customer_emails_and_clear_empty(apps, schema_editor):
    Customer = apps.get_model('customers', 'Customer')
    seen_emails = set()

    for customer in Customer.objects.order_by('created_at', 'id'):
        raw_email = (customer.email or '').strip().lower()
        if not raw_email or raw_email in seen_emails:
            customer.email = None
            customer.save(update_fields=['email'])
        else:
            seen_emails.add(raw_email)
            if customer.email != raw_email:
                customer.email = raw_email
                customer.save(update_fields=['email'])


class Migration(migrations.Migration):

    dependencies = [
        ('customers', '0001_initial'),
    ]

    operations = [
        migrations.AlterField(
            model_name='customer',
            name='mobile_number',
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=15,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name='customer',
            name='email',
            field=models.EmailField(
                blank=True,
                max_length=254,
                null=True,
            ),
        ),
        migrations.RunPython(
            normalize_customer_emails_and_clear_empty,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name='customer',
            name='email',
            field=models.EmailField(
                blank=True,
                db_index=True,
                max_length=254,
                null=True,
                unique=True,
            ),
        ),
        migrations.CreateModel(
            name='EmailOTP',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('email', models.EmailField(db_index=True, max_length=254)),
                ('otp_hash', models.CharField(max_length=255)),
                ('expires_at', models.DateTimeField()),
                ('attempt_count', models.PositiveSmallIntegerField(default=0)),
                ('max_attempts', models.PositiveSmallIntegerField(default=5)),
                ('is_used', models.BooleanField(default=False)),
                ('is_invalidated', models.BooleanField(default=False)),
                ('used_at', models.DateTimeField(blank=True, null=True)),
                ('requested_ip', models.GenericIPAddressField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [
                    models.Index(
                        fields=['email', '-created_at'],
                        name='cust_emailotp_email_created',
                    ),
                ],
            },
        ),
    ]
