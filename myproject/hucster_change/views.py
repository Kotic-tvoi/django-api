import json
import re
from asyncio import run
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .auth import require_api_key
from .catalog import fetch_catalog_from_huckster
from .constants import product_keys, MAX_RETRIES, CONCURRENCY
from .models import HucksterSendRecord


HUCKSTER_KEY_RE = re.compile(r"^[a-f0-9]{32}$", re.IGNORECASE)


async def _run_many_keys(keys, mp_key, concurrency, max_retries):
    from .runner import run_many_keys_with_back

    return await run_many_keys_with_back(
        keys,
        mp_key=mp_key,
        concurrency=concurrency,
        max_retries=max_retries,
    )


def hucster_page(request):
    recent_records = list(HucksterSendRecord.objects.all()[:30])
    counts = {
        "wb": HucksterSendRecord.objects.filter(marketplace="wb", status="sent").count(),
        "ozon": HucksterSendRecord.objects.filter(marketplace="ozon", status="sent").count(),
    }
    return render(
        request,
        "hucster_change/index.html",
        {"recent_records": recent_records, "sent_counts": counts},
    )


def run_all_ozon(request):
    keys = list(product_keys.keys())
    results = run(_run_many_keys(
        keys, mp_key="ozon", concurrency=CONCURRENCY, max_retries=MAX_RETRIES
    ))
    return JsonResponse(results, safe=False)


def run_all_wb(request):
    keys = list(product_keys.keys())
    results = run(_run_many_keys(
        keys, mp_key="wb", concurrency=CONCURRENCY, max_retries=MAX_RETRIES
    ))
    return JsonResponse(results, safe=False)


def _reserve_send_records(marketplace, items):
    """Атомарно резервирует отправки и блокирует повторную отправку товара."""
    reserved = []
    skipped = []
    stale_before = timezone.now() - timedelta(minutes=45)

    for item in items:
        with transaction.atomic():
            # get_or_create handles the unique-key race inside its own savepoint.
            record, created = HucksterSendRecord.objects.get_or_create(
                marketplace=marketplace,
                uid=item["uid"],
                defaults={
                    "catalog_id": item["id"],
                    "status": "processing",
                },
            )

            if created:
                reserved.append(record)
                continue

            record = HucksterSendRecord.objects.select_for_update().get(
                marketplace=marketplace,
                uid=item["uid"],
            )

            # Повтор допускается после ошибки либо если процесс завис более 45 минут.
            # Успешно отправленные товары не отправляются повторно.
            is_stale = (
                record.status == "processing"
                and record.updated_at < stale_before
            )

            if record.status == "failed" or is_stale:
                record.catalog_id = item["id"]
                record.status = "processing"
                record.message = ""
                record.sent_at = None
                record.save(
                    update_fields=[
                        "catalog_id", "status", "message",
                        "sent_at", "updated_at",
                    ]
                )
                reserved.append(record)
            else:
                skipped.append({
                    "uid": record.uid,
                    "status": record.status,
                })

    return reserved, skipped


def _finish_send_records(records, results):
    result_by_key = {
        str(item.get("key", "")).lower(): item
        for item in results
        if isinstance(item, dict)
    }

    sent = []
    failed = []

    for record in records:
        result = result_by_key.get(record.catalog_id.lower())
        message = ""
        if result:
            message = str(
                result.get("msg_text")
                or result.get("status")
                or ""
            ).strip()

        normalized_message = message.casefold()
        is_success = bool(result) and bool(message) and not (
            "ошибка" in normalized_message
            or "error" in normalized_message
            or "кнопка отключена" in normalized_message
            or "не удалось отправить запрос" in normalized_message
            or "timeout" in normalized_message
        )

        record.message = message[:4000]
        record.status = "sent" if is_success else "failed"
        record.sent_at = timezone.now() if is_success else None
        record.save(update_fields=["message", "status", "sent_at", "updated_at"])

        item_result = {
            "uid": record.uid,
            "id": record.catalog_id,
            "status": record.status,
            "message": record.message,
        }

        if is_success:
            sent.append(item_result)
        else:
            failed.append(item_result)

    return sent, failed


def _normalize_catalog_items(raw_items):
    if not isinstance(raw_items, list):
        return [], ["Поле items должно быть массивом"]

    normalized = []
    errors = []
    seen = set()

    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            errors.append(f"Элемент {index + 1} не является объектом")
            continue

        uid = str(item.get("uid") or item.get("article") or "").strip()
        catalog_id = str(item.get("id") or "").strip().lower()

        if not uid:
            errors.append(f"Элемент {index + 1}: отсутствует uid")
            continue
        if not HUCKSTER_KEY_RE.fullmatch(catalog_id):
            errors.append(f"Элемент {index + 1} ({uid}): некорректный id Huckster")
            continue

        if uid.casefold() in seen:
            continue
        seen.add(uid.casefold())

        normalized.append({"uid": uid, "id": catalog_id})

    return normalized, errors


async def _process_send_items(marketplace, items):
    reserved, skipped = await sync_to_async(
        _reserve_send_records,
        thread_sensitive=True,
    )(marketplace, items)

    if not reserved:
        return {
            "ok": True,
            "mp": marketplace,
            "requested": len(items),
            "sent": 0,
            "skipped": len(skipped),
            "failed": 0,
            "sentItems": [],
            "skippedItems": skipped,
            "failedItems": [],
            "results": [],
        }

    keys_to_run = [record.catalog_id for record in reserved]

    try:
        results = await _run_many_keys(
            keys_to_run,
            mp_key=marketplace,
            concurrency=CONCURRENCY,
            max_retries=MAX_RETRIES,
        )
    except Exception as exc:
        await sync_to_async(
            _finish_send_records,
            thread_sensitive=True,
        )(reserved, [])
        return {
            "ok": False,
            "mp": marketplace,
            "requested": len(items),
            "sent": 0,
            "skipped": len(skipped),
            "failed": len(reserved),
            "error": "Не удалось выполнить проверку Huckster",
            "details": str(exc),
            "sentItems": [],
            "skippedItems": skipped,
            "failedItems": [],
            "results": [],
        }

    sent, failed = await sync_to_async(
        _finish_send_records,
        thread_sensitive=True,
    )(reserved, results)

    return {
        "ok": True,
        "mp": marketplace,
        "requested": len(items),
        "sent": len(sent),
        "skipped": len(skipped),
        "failed": len(failed),
        "sentItems": sent,
        "skippedItems": skipped,
        "failedItems": failed,
        "results": results,
    }


@csrf_exempt
@require_api_key
async def catalog_api(request):
    """GET /hucster/catalog/ — актуальные uid/id из ответа Catalog_Get."""
    if request.method != "GET":
        return JsonResponse({"error": "Метод должен быть GET"}, status=405)

    try:
        items = await fetch_catalog_from_huckster()
    except Exception as exc:
        return JsonResponse({
            "ok": False,
            "error": "Не удалось получить каталог Huckster",
            "details": str(exc),
        }, status=502)

    return JsonResponse({"ok": True, "count": len(items), "items": items})


@csrf_exempt
@require_api_key
async def send_to_hucster(request):
    """
    POST /hucster/send/
    Headers: X-API-Key
    JSON: {"mp":"wb", "items":[{"uid":"маска_7Seconds","id":"<32-char-id>"}]}
    """
    if request.method != "POST":
        return JsonResponse({"error": "Метод должен быть POST"}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Ожидается корректный JSON"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"error": "JSON должен содержать объект"}, status=400)

    marketplace = str(payload.get("mp", "")).strip().lower()
    if marketplace not in {"wb", "ozon"}:
        return JsonResponse({"error": "mp должен быть wb или ozon"}, status=400)

    raw_items = payload.get("items")
    if raw_items is not None:
        items, errors = _normalize_catalog_items(raw_items)
        if errors:
            return JsonResponse({
                "error": "Некорректные элементы items",
                "details": errors,
            }, status=400)
    else:
        # Совместимость со старым форматом {mp, keys}.
        raw_values = payload.get("keys")
        if raw_values is None:
            raw_values = payload.get("key")
        if raw_values is None:
            raw_values = payload.get("articles")
        if raw_values is None:
            raw_values = payload.get("article")

        if isinstance(raw_values, str):
            raw_values = re.split(r"[\n,;]+", raw_values)
        if not isinstance(raw_values, list):
            return JsonResponse({"error": "Передайте keys массивом или строкой"}, status=400)

        article_to_key = {
            str(article).strip().casefold(): key
            for key, article in product_keys.items()
        }
        items = []
        unknown = []

        for value in raw_values:
            value = str(value).strip()
            if not value:
                continue
            if value in product_keys:
                key = value
            elif value.casefold() in article_to_key:
                key = article_to_key[value.casefold()]
            elif HUCKSTER_KEY_RE.fullmatch(value):
                key = value.lower()
            else:
                unknown.append(value)
                continue
            items.append({"uid": product_keys.get(key, key), "id": key})

        if unknown:
            return JsonResponse({
                "error": "Не удалось распознать часть uid или Huckster id",
                "unknown": unknown,
            }, status=400)

    if not items:
        return JsonResponse({"error": "Список товаров пуст"}, status=400)

    result = await _process_send_items(marketplace, items)
    return JsonResponse(result, status=200 if result.get("ok") else 502)


async def run_selected(request):
    """Ручной запуск по uid или id с учётом истории повторных отправок."""
    if request.method != "POST":
        return JsonResponse({"error": "Метод должен быть POST"}, status=405)

    marketplace = request.POST.get("mp", "").strip().lower()
    if marketplace not in {"wb", "ozon"}:
        return JsonResponse({"error": "mp должен быть wb или ozon"}, status=400)

    values = [
        value.strip()
        for value in request.POST.get("keys", "").splitlines()
        if value.strip()
    ]
    if not values:
        return JsonResponse({"error": "Список товаров пуст"}, status=400)

    try:
        catalog_items = await fetch_catalog_from_huckster()
    except Exception as exc:
        return JsonResponse({
            "error": "Не удалось получить каталог для поиска uid/id",
            "details": str(exc),
        }, status=502)

    by_uid = {
        str(item.get("uid", "")).casefold(): item
        for item in catalog_items
    }
    by_id = {
        str(item.get("id", "")).lower(): item
        for item in catalog_items
    }
    article_to_key = {
        str(article).strip().casefold(): key
        for key, article in product_keys.items()
    }

    items = []
    unknown = []
    seen = set()

    for value in values:
        normalized = value.casefold()
        catalog_item = by_uid.get(normalized)

        if catalog_item is None and HUCKSTER_KEY_RE.fullmatch(value):
            catalog_item = by_id.get(value.lower())

        if catalog_item is None:
            key = value if value in product_keys else article_to_key.get(normalized)
            if key:
                catalog_item = by_id.get(key.lower())
                if catalog_item is None:
                    catalog_item = {
                        "uid": product_keys[key],
                        "id": key,
                    }

        if catalog_item is None:
            unknown.append(value)
            continue

        uid = str(catalog_item.get("uid") or catalog_item.get("article") or "").strip()
        catalog_id = str(catalog_item.get("id") or "").strip().lower()

        if not uid or not HUCKSTER_KEY_RE.fullmatch(catalog_id):
            unknown.append(value)
            continue

        if uid.casefold() not in seen:
            seen.add(uid.casefold())
            items.append({"uid": uid, "id": catalog_id})

    if unknown:
        return JsonResponse({
            "error": "Не найдены товары в актуальном каталоге Huckster",
            "unknown": unknown,
        }, status=400)

    result = await _process_send_items(marketplace, items)
    return JsonResponse(result, status=200 if result.get("ok") else 502)
