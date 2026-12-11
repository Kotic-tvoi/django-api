from django.db import models


class HucksterSendRecord(models.Model):
    MARKETPLACE_CHOICES = (
        ("wb", "Wildberries"),
        ("ozon", "Ozon"),
    )
    STATUS_CHOICES = (
        ("processing", "В обработке"),
        ("sent", "Отправлен"),
        ("failed", "Ошибка"),
    )

    marketplace = models.CharField(max_length=8, choices=MARKETPLACE_CHOICES)
    uid = models.CharField(max_length=255)
    catalog_id = models.CharField(max_length=32)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="processing")
    message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-updated_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("marketplace", "uid"),
                name="uniq_huckster_marketplace_uid",
            )
        ]
        indexes = [
            models.Index(
                fields=("marketplace", "status"),
                name="huckster_ch_market_8a1f45_idx",
            ),
        ]

    def __str__(self):
        return f"{self.marketplace}: {self.uid} ({self.status})"
