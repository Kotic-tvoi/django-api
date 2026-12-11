import json
from unittest.mock import AsyncMock, patch

from django.test import AsyncRequestFactory, TransactionTestCase, SimpleTestCase

from .catalog import parse_catalog_response
from .models import HucksterSendRecord
from .views import catalog_api, send_to_hucster


def response_data(response):
    return json.loads(response.content.decode("utf-8"))


class CatalogResponseTests(SimpleTestCase):
    def test_extracts_uid_and_id_from_catalog_get(self):
        catalog_id = "4d3eea38f587af3c631c2f96c8ce1f6a"
        payload = {
            "errCode": 0,
            "retVal": {
                "settings": [{"allow_prices": True}],
                "catalog": [{
                    "id": catalog_id,
                    "uid": "маска_7Seconds",
                    "article": "маска_7Seconds",
                    "name": "Маска Elixir несмываемая маска-филлер для волос",
                    "barcode": "4640468910112",
                }],
            },
        }

        result = parse_catalog_response(payload)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], catalog_id)
        self.assertEqual(result[0]["uid"], "маска_7Seconds")
        self.assertEqual(result[0]["article"], "маска_7Seconds")


class HucsterApiTests(TransactionTestCase):
    def setUp(self):
        self.factory = AsyncRequestFactory()
        self.api_key = "test-hucster-api-key"

    def make_request(self, payload, api_key=None):
        request = self.factory.post(
            "/hucster/send/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        if api_key:
            request.META["HTTP_X_API_KEY"] = api_key
        return request

    async def test_rejects_request_without_api_key(self):
        request = self.make_request({
            "mp": "wb",
            "items": [{
                "uid": "маска_7Seconds",
                "id": "4d3eea38f587af3c631c2f96c8ce1f6a",
            }],
        })

        with patch("hucster_change.auth.ALLOWED_KEYS", set()):
            response = await send_to_hucster(request)

        self.assertEqual(response.status_code, 401)

    async def test_rejects_invalid_marketplace(self):
        request = self.make_request(
            {"mp": "ym", "keys": ["4d3eea38f587af3c631c2f96c8ce1f6a"]},
            self.api_key,
        )

        with patch("hucster_change.auth.ALLOWED_KEYS", {self.api_key}):
            response = await send_to_hucster(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn("mp", response_data(response)["error"])

    async def test_sends_dynamic_catalog_id_and_uid(self):
        catalog_id = "4d3eea38f587af3c631c2f96c8ce1f6a"
        request = self.make_request({
            "mp": "ozon",
            "items": [{"uid": "маска_7Seconds", "id": catalog_id}],
        }, self.api_key)

        with (
            patch("hucster_change.auth.ALLOWED_KEYS", {self.api_key}),
            patch(
                "hucster_change.views._run_many_keys",
                new_callable=AsyncMock,
            ) as runner,
        ):
            runner.return_value = [{
                "key": catalog_id,
                "article": catalog_id,
                "msg_text": "Запрос успешно отправлен",
            }]
            response = await send_to_hucster(request)

        data = response_data(response)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["sent"], 1)
        self.assertEqual(data["sentItems"][0]["uid"], "маска_7Seconds")
        runner.assert_awaited_once_with(
            [catalog_id],
            mp_key="ozon",
            concurrency=3,
            max_retries=15,
        )

    async def test_successfully_sent_item_is_not_sent_again(self):
        catalog_id = "4d3eea38f587af3c631c2f96c8ce1f6a"
        payload = {
            "mp": "wb",
            "items": [{"uid": "маска_7Seconds", "id": catalog_id}],
        }

        with (
            patch("hucster_change.auth.ALLOWED_KEYS", {self.api_key}),
            patch(
                "hucster_change.views._run_many_keys",
                new_callable=AsyncMock,
            ) as runner,
        ):
            runner.return_value = [{
                "key": catalog_id,
                "msg_text": "Запрос успешно отправлен",
            }]
            first_response = await send_to_hucster(self.make_request(payload, self.api_key))
            second_response = await send_to_hucster(self.make_request(payload, self.api_key))

        first_data = response_data(first_response)
        second_data = response_data(second_response)
        self.assertEqual(first_data["sent"], 1)
        self.assertEqual(second_data["sent"], 0)
        self.assertEqual(second_data["skipped"], 1)
        self.assertEqual(runner.await_count, 1)

        record = await HucksterSendRecord.objects.aget(
            marketplace="wb",
            uid="маска_7Seconds",
        )
        self.assertEqual(record.status, "sent")

    async def test_catalog_endpoint_returns_live_mapping(self):
        request = self.factory.get("/hucster/catalog/")
        request.META["HTTP_X_API_KEY"] = self.api_key

        expected = [{
            "id": "4d3eea38f587af3c631c2f96c8ce1f6a",
            "uid": "маска_7Seconds",
            "article": "маска_7Seconds",
            "name": "Маска",
            "barcode": "4640468910112",
        }]

        with (
            patch("hucster_change.auth.ALLOWED_KEYS", {self.api_key}),
            patch(
                "hucster_change.views.fetch_catalog_from_huckster",
                new_callable=AsyncMock,
                return_value=expected,
            ),
        ):
            response = await catalog_api(request)

        data = response_data(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["uid"], "маска_7Seconds")
