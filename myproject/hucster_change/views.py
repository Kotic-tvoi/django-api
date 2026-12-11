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
    # Playwright загружается только при включённом модуле Huckster.
    from .runner import run_many_keys_with_back

    return await run_many_keys_with_back(
        keys,
        mp_key=mp_key,
        concurrency=concurrency,
        max_retries=max_retries,
    )


def hucster_page(request):
    """Панель ручной отправки товаров на проверку Huckster."""
    return render(request, "hucster_change/index.html")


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


def _resolve_requested_keys(raw_values):
    """Принимает uid из constants.py, готовые 32-символьные id или массив."""
    if isinstance(raw_values, str):
        values = re.split(r"[\n,;]+", raw_values)
    elif isinstance(raw_values, list):
        values = raw_values
    else:
        return [], [], ["Передайте key/keys строкой или массивом"]

    article_to_key = {
        str(article).strip().casefold(): key
        for key, article in product_keys.items()
    }

    resolved = []
    unknown = []

    for value in values:
        if value is None:
            continue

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

        if key not in resolved:
            resolved.append(key)

    return resolved, unknown, []


def _reserve_send_records(marketplace, items):
    """Атомарно резервирует отправки и не допускает повторной отправки товара."""
    reserved = []
    skipped = []
    stale_before = timezone.now() - timedelta(minutes=45)

    for item in items:
        with transaction.atomic():
            try:
                record = HucksterSendRecord.objects.create(
                    marketplace=marketplace,
                    uid=item["uid"],
                    catalog_id=item["id"],
                    status="processing",
                )
                reserved.append(record)
                continue
            except IntegrityError:
                record = HucksterSendRecord.objects.select_for_update().get(
                    marketplace=marketplace,
                    uid=item["uid"],
                )

            # Повтор разрешён только после неудачной попытки либо зависшей
            # обработки старше 45 минут. Успешно отправленные товары не повторяем.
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


def _finish_send_records(marketplace, records, results):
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

        normalized.append({
            "uid": uid,
            "id": catalog_id,
        })

    return normalized, errors


@csrf_exempt
@require_api_key
async def catalog_api(request):
    """GET /hucster/catalog/ — актуальные uid/id из Catalog_Get."""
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

    return JsonResponse({
        "ok": True,
        "count": len(items),
        "items": items,
    })


@csrf_exempt
@require_api_key
async def send_to_hucster(request):
    """
    POST /hucster/send/
    Headers: X-API-Key

    Основной формат:
      {"mp":"wb", "items":[{"uid":"маска_7Seconds","id":"<32-char-id>"}]}

    Совместимость:
      {"mp":"wb", "keys":["<32-char-id>"]}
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
            return JsonResponse({"error": "Некорректные элементы items", "details": errors}, status=400)
    else:
        raw_values = payload.get("keys")
        if raw_values is None:
            raw_values = payload.get("key")
        if raw_values is None:
            raw_values = payload.get("articles")
        if raw_values is None:
            raw_values = payload.get("article")

        keys, unknown, errors = _resolve_requested_keys(raw_values)
        if errors:
            return JsonResponse({"error": errors[0]}, status=400)
        if unknown:
            return JsonResponse({
                "error": "Не удалось распознать часть uid или Huckster id",
                "unknown": unknown,
            }, status=400)

        items = [
            {
                "uid": product_keys.get(key, key),
                "id": key,
            }
            for key in keys
        ]

    if not items:
        return JsonResponse({"error": "Список товаров пуст"}, status=400)

    reserved, skipped = await sync_to_async(
        _reserve_send_records,
        thread_sensitive=True,
    )(marketplace, items)

    if not reserved:
        return JsonResponse({
            "ok": True,
            "mp": marketplace,
            "requested": len(items),
            "sent": 0,
            "skipped": len(skipped),
            "failed": 0,
            "skippedItems": skipped,
            "failedItems": [],
            "results": [],
        })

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
        )(marketplace, reserved, [])
        return JsonResponse({
            "ok": False,
            "error": "Не удалось выполнить проверку Huckster",
            "details": str(exc),
        }, status=502)

    sent, failed = await sync_to_async(
        _finish_send_records,
        thread_sensitive=True,
    )(marketplace, reserved, results)

    return JsonResponse({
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
    })
