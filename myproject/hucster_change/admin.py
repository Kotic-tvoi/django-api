from django.contrib import admin

from .models import HucksterSendRecord


@admin.register(HucksterSendRecord)
class HucksterSendRecordAdmin(admin.ModelAdmin):
    list_display = ("marketplace", "uid", "catalog_id", "status", "sent_at", "updated_at")
    list_filter = ("marketplace", "status")
    search_fields = ("uid", "catalog_id", "message")
    readonly_fields = ("created_at", "updated_at", "sent_at")
