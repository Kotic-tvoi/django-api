import os
import time
import re
import asyncio
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError
from dotenv import load_dotenv

from .constants import product_keys


load_dotenv()

TAB_TEXT = "Удержание РЦ"
RUN_TEXT = "Отправить на проверку"
MP_HEADERS = {"ozon": "OZON (Ozon FBO)", "wb": "WB (WB FBS-FBW)"}

EMAIL_SEL = 'input[formcontrolname="email"]#email'
PASS_SEL = 'input[formcontrolname="password"][type="password"]'
SUBMIT_BTN = 'button:has(span.p-button-label:has-text("ВОЙТИ"))'

KEY_RX = re.compile(r"^[a-f0-9]{32}$", re.IGNORECASE)

LOGIN = os.getenv("ETP_LOGIN")
PASSWORD = os.getenv("ETP_PASSWORD")
HEADLESS = os.getenv("HEADLESS", "true").lower() == "true"

BASE_URL = os.getenv(
    "HUCSTER_BASE_URL",
    "https://market.e-teleport.ru/catalog/",
).rstrip("/") + "/"

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = Path(os.getenv("HUCSTER_STATE_FILE", str(BASE_DIR / "state.json")))


def print_result_json(results: list[dict]):
    import json
    print(json.dumps(results, indent=4, ensure_ascii=False))


def build_url_from_key(key: str) -> str:
    return BASE_URL.rstrip("/") + "/" + key


def is_valid_key(key: str) -> bool:
    return bool(KEY_RX.fullmatch(key or ""))


async def first_time_login(context):
    """Проверяет сессию, при необходимости выполняет вход и сохраняет state.json."""
    page = await context.new_page()
    try:
        await page.goto(BASE_URL, wait_until="domcontentloaded")

        try:
            await page.locator(EMAIL_SEL).wait_for(state="visible", timeout=2500)
        except PWTimeoutError:
            # Авторизованная сессия уже действует.
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(STATE_FILE))
            return

        if not LOGIN or not PASSWORD:
            raise RuntimeError(
                "Требуется авторизация Huckster: задайте ETP_LOGIN и ETP_PASSWORD в .env."
            )

        await page.fill(EMAIL_SEL, LOGIN)
        await page.fill(PASS_SEL, PASSWORD)
        await page.click(SUBMIT_BTN)
        await page.locator(EMAIL_SEL).wait_for(state="detached", timeout=20000)

        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(STATE_FILE))
    finally:
        await page.close()


async def click_and_read_modal(page, header):
    """Читает результат проверки в модальном окне."""
    modal = page.locator("div.p-dialog").filter(has_text=header).first
    await modal.wait_for(state="visible", timeout=80000)

    msg = modal.locator("div.p-dialog-content span.ng-star-inserted").first
    await msg.wait_for(state="visible", timeout=80000)

    text = (await msg.inner_text()).strip()

    try:
        await modal.locator('button:has-text("Закрыть")').click()
    except Exception:
        pass

    return text


async def run_once_key(browser, key: str, mp_key: str) -> dict:
    start = time.time()
    url = build_url_from_key(key)
    article = product_keys.get(key, key)

    context_kwargs = {"locale": "ru-RU"}
    if STATE_FILE.exists():
        context_kwargs["storage_state"] = str(STATE_FILE)

    context = await browser.new_context(**context_kwargs)
    page = await context.new_page()

    try:
        await page.goto(url, wait_until="domcontentloaded")

        tab = page.locator(f'span.p-tabview-title:has-text("{TAB_TEXT}")').first
        await tab.wait_for(state="visible", timeout=20000)
        await tab.click()

        header = MP_HEADERS[mp_key]
        title = page.locator(f"text={header}").first
        await title.wait_for(state="visible", timeout=20000)

        acc = title.locator("xpath=ancestor::p-accordiontab[1]")
        link = acc.locator("a.p-accordion-header-link").first
        if (await link.get_attribute("aria-expanded")) != "true":
            await link.click()

        btn = acc.locator(f'button:has-text("{RUN_TEXT}")').first
        await btn.wait_for(state="visible", timeout=80000)

        disabled = await btn.evaluate(
            'el => el.disabled || el.getAttribute("aria-disabled") === "true"'
        )
        if disabled:
            return {
                "key": key,
                "article": article,
                "status": f"{header}: кнопка отключена",
                "elapsed": round(time.time() - start, 2),
            }

        await btn.click()
        msg_text = await click_and_read_modal(page, header)

        return {
            "key": key,
            "article": article,
            "msg_text": msg_text,
            "elapsed": round(time.time() - start, 2),
        }

    except Exception as exc:
        return {
            "key": key,
            "article": article,
            "status": f"Ошибка: {exc!r}",
            "msg_text": f"{exc!r}",
            "elapsed": round(time.time() - start, 2),
        }

    finally:
        await context.close()


async def run_many_keys_with_back(keys, mp_key, concurrency, max_retries):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=HEADLESS)

        try:
            context_kwargs = {"locale": "ru-RU"}
            if STATE_FILE.exists():
                context_kwargs["storage_state"] = str(STATE_FILE)

            login_context = await browser.new_context(**context_kwargs)
            try:
                await first_time_login(login_context)
            finally:
                await login_context.close()

            semaphore = asyncio.Semaphore(concurrency)

            async def run_key(key):
                async with semaphore:
                    return await run_once_key(browser, key, mp_key)

            queue = list(dict.fromkeys(keys))
            results = []
            attempts = {key: 0 for key in queue}
            cycle_number = 1

            while queue:
                cycle_started = time.time()
                print(f"[BATCH] Запускаем пакет: {len(queue)} ключей", flush=True)

                batch = queue
                queue = []
                batch_results = await asyncio.gather(*(run_key(key) for key in batch))

                for key, result in zip(batch, batch_results):
                    attempts[key] += 1
                    message = result.get("msg_text", "").lower()

                    is_timeout = "timeouterror" in message
                    is_failed_send = "не удалось отправить запрос" in message

                    if (is_failed_send or is_timeout) and attempts[key] <= max_retries:
                        queue.append(key)
                    else:
                        results.append(result)

                elapsed = time.time() - cycle_started
                print(f"{cycle_number} цикл шёл: {elapsed:.2f} секунд", flush=True)
                cycle_number += 1

            return results
        finally:
            await browser.close()
