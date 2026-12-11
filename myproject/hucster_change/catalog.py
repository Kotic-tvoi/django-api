"""Получение актуального каталога Huckster через авторизованную веб-сессию.

Контракт Catalog_Get не дублируется вручную: открываем страницу каталога
обычным браузером Playwright и перехватываем фактический POST-ответ.
"""
import asyncio
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

from . import runner


CATALOG_GET_PATH = "/v2/Catalog_Get"
CATALOG_RESPONSE_TIMEOUT = 60_000


def parse_catalog_response(payload):
    if not isinstance(payload, dict):
        raise ValueError("Catalog_Get вернул ответ не в формате JSON-объекта")

    error_code = payload.get("errCode", 0)
    if error_code not in (0, "0", None):
        raise ValueError(
            f"Catalog_Get вернул errCode={error_code}: {payload.get('errMsg', '')}"
        )

    ret_val = payload.get("retVal") or payload.get("RetVal") or {}
    catalog_items = ret_val.get("catalog") or ret_val.get("Catalog") or []

    if not isinstance(catalog_items, list):
        raise ValueError("В ответе Catalog_Get отсутствует массив retVal.catalog")

    result = []
    seen = set()

    for item in catalog_items:
        if not isinstance(item, dict):
            continue

        catalog_id = str(item.get("id") or "").strip().lower()
        uid = str(item.get("uid") or item.get("article") or "").strip()

        if len(catalog_id) != 32 or not uid:
            continue

        identity = (uid.casefold(), catalog_id)
        if identity in seen:
            continue
        seen.add(identity)

        result.append({
            "id": catalog_id,
            "uid": uid,
            "article": str(item.get("article") or uid).strip(),
            "name": str(item.get("name") or "").strip(),
            "barcode": str(item.get("barcode") or "").strip(),
        })

    if not result:
        raise ValueError("Catalog_Get вернул пустой каталог или нераспознанные поля id/uid")

    return result


async def fetch_catalog_from_huckster():
    state_file = runner.STATE_FILE

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=runner.HEADLESS)
        context = None

        try:
            context_kwargs = {"locale": "ru-RU"}
            if state_file.exists():
                context_kwargs["storage_state"] = str(state_file)

            context = await browser.new_context(**context_kwargs)
            page = await context.new_page()

            await page.goto(runner.BASE_URL, wait_until="domcontentloaded")

            # Если сессия закончилась, обновляем её обычным входом в веб-интерфейс.
            try:
                await page.locator(runner.EMAIL_SEL).wait_for(
                    state="visible",
                    timeout=2500,
                )
            except PlaywrightTimeoutError:
                pass
            else:
                if not runner.LOGIN or not runner.PASSWORD:
                    raise RuntimeError(
                        "Сессия Huckster завершилась. Не заданы ETP_LOGIN и ETP_PASSWORD."
                    )

                await page.fill(runner.EMAIL_SEL, runner.LOGIN)
                await page.fill(runner.PASS_SEL, runner.PASSWORD)
                await page.click(runner.SUBMIT_BTN)
                await page.locator(runner.EMAIL_SEL).wait_for(
                    state="detached",
                    timeout=20000,
                )
                state_file.parent.mkdir(parents=True, exist_ok=True)
                await context.storage_state(path=str(state_file))

            loop = asyncio.get_running_loop()
            response_future = loop.create_future()

            def capture_catalog_response(response):
                try:
                    request_path = urlsplit(response.url).path
                    if (
                        request_path.endswith(CATALOG_GET_PATH)
                        and response.request.method.upper() == "POST"
                        and not response_future.done()
                    ):
                        response_future.set_result(response)
                except Exception:
                    return

            page.on("response", capture_catalog_response)

            # Перезагрузка нужна, чтобы гарантированно перехватить запрос каталога.
            await page.goto(runner.BASE_URL, wait_until="domcontentloaded")

            try:
                response = await asyncio.wait_for(
                    response_future,
                    timeout=CATALOG_RESPONSE_TIMEOUT / 1000,
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    "Не удалось перехватить POST /v2/Catalog_Get. "
                    "Проверьте действительность сессии Huckster и загрузку страницы каталога."
                ) from exc

            if response.status != 200:
                body = (await response.text())[:1000]
                raise RuntimeError(f"Catalog_Get вернул HTTP {response.status}: {body}")

            try:
                payload = await response.json()
            except Exception as exc:
                body = (await response.text())[:1000]
                raise RuntimeError(
                    f"Ответ Catalog_Get не удалось разобрать как JSON: {body}"
                ) from exc

            return parse_catalog_response(payload)

        finally:
            if context is not None:
                await context.close()
            await browser.close()


def fetch_catalog():
    return asyncio.run(fetch_catalog_from_huckster())
