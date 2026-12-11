# Generated for the Huckster send history.
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="HucksterSendRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("marketplace", models.CharField(choices=[("wb", "Wildberries"), ("ozon", "Ozon")], max_length=8)),
                ("uid", models.CharField(max_length=255)),
                ("catalog_id", models.CharField(max_length=32)),
                ("status", models.CharField(choices=[("processing", "В обработке"), ("sent", "Отправлен"), ("failed", "Ошибка")], default="processing", max_length=16)),
                ("message", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("sent_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "ordering": ("-updated_at",),
                "indexes": [
                    models.Index(fields=["marketplace", "status"], name="huckster_ch_market_8a1f45_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(fields=("marketplace", "uid"), name="uniq_huckster_marketplace_uid"),
                ],
            },
        ),
    ]
