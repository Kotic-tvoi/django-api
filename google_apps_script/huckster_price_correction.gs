/**
 * Huckster price correction for Google Sheets.
 *
 * WB: internal article in K, price difference in I.
 * Ozon: internal article in D, price difference in F.
 *
 * Set spreadsheetId and sheetName below. Empty spreadsheetId means
 * the spreadsheet containing this script; empty sheetName means active sheet.
 * Store HUCSTER_API_KEY in Apps Script > Project Settings > Script properties.
 */

const HUCKSTER_CONFIG = {
  apiBaseUrl: "https://guzhva.online/hucster",
  threshold: 2,
  firstDataRow: 2,

  wb: {
    spreadsheetId: "",
    sheetName: "",
    articleColumn: 11,
    differenceColumn: 9
  },

  ozon: {
    spreadsheetId: "",
    sheetName: "",
    articleColumn: 4,
    differenceColumn: 6
  }
};


function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu("Huckster")
    .addItem("Скорректировать цены WB", "hucksterCorrectWB")
    .addItem("Скорректировать цены OZON", "hucksterCorrectOzon")
    .addSeparator()
    .addItem("Проверить подключение", "hucksterTestConnection")
    .addToUi();
}


function hucksterCorrectWB() {
  hucksterRunCorrection_("wb");
}


function hucksterCorrectOzon() {
  hucksterRunCorrection_("ozon");
}


function hucksterTestConnection() {
  const apiKey = hucksterGetApiKey_();
  const data = hucksterFetchJson_(
    HUCKSTER_CONFIG.apiBaseUrl + "/catalog/",
    apiKey,
    "get"
  );

  SpreadsheetApp.getUi().alert(
    "Подключение работает.\nПолучено товаров из Catalog_Get: " +
    (data.count || 0)
  );
}


function hucksterRunCorrection_(marketplace) {
  const lock = LockService.getScriptLock();

  if (!lock.tryLock(1000)) {
    SpreadsheetApp.getUi().alert(
      "Проверка уже выполняется. Дождитесь её завершения."
    );
    return;
  }

  try {
    const apiKey = hucksterGetApiKey_();
    const config = HUCKSTER_CONFIG[marketplace];

    if (!config) {
      throw new Error("Неизвестный маркетплейс: " + marketplace);
    }

    const spreadsheet = config.spreadsheetId
      ? SpreadsheetApp.openById(config.spreadsheetId)
      : SpreadsheetApp.getActiveSpreadsheet();

    const sheet = config.sheetName
      ? spreadsheet.getSheetByName(config.sheetName)
      : spreadsheet.getActiveSheet();

    if (!sheet) {
      throw new Error("Не найден лист. Проверьте sheetName в HUCKSTER_CONFIG.");
    }

    const lastRow = sheet.getLastRow();
    if (lastRow < HUCKSTER_CONFIG.firstDataRow) {
      SpreadsheetApp.getUi().alert("В таблице нет строк с товарами.");
      return;
    }

    const catalogResponse = hucksterFetchJson_(
      HUCKSTER_CONFIG.apiBaseUrl + "/catalog/",
      apiKey,
      "get"
    );

    const catalogItems = catalogResponse.items || [];
    const catalogMap = new Map();

    catalogItems.forEach(function(item) {
      const uid = hucksterNormalizeArticle_(item.uid || item.article);
      const article = hucksterNormalizeArticle_(item.article);

      if (uid) catalogMap.set(uid, item);
      if (article) catalogMap.set(article, item);
    });

    const lastColumn = Math.max(config.articleColumn, config.differenceColumn);
    const rows = sheet.getRange(
      HUCKSTER_CONFIG.firstDataRow,
      1,
      lastRow - HUCKSTER_CONFIG.firstDataRow + 1,
      lastColumn
    ).getValues();

    const candidates = [];
    const notFound = [];
    const uniqueIds = new Set();

    rows.forEach(function(row, index) {
      const article = hucksterNormalizeArticle_(
        row[config.articleColumn - 1]
      );
      const difference = hucksterParseDifference_(
        row[config.differenceColumn - 1]
      );

      if (!article || difference === null) return;
      if (difference <= HUCKSTER_CONFIG.threshold) return;

      const catalogItem = catalogMap.get(article);

      if (!catalogItem || !catalogItem.id || !catalogItem.uid) {
        notFound.push({
          row: HUCKSTER_CONFIG.firstDataRow + index,
          article: article
        });
        return;
      }

      const id = String(catalogItem.id).trim().toLowerCase();
      if (uniqueIds.has(id)) return;
      uniqueIds.add(id);

      candidates.push({
        uid: String(catalogItem.uid).trim(),
        article: String(catalogItem.article || catalogItem.uid).trim(),
        id: id
      });
    });

    if (candidates.length === 0) {
      SpreadsheetApp.getUi().alert(
        "Новых товаров для отправки нет.\nНе найдено соответствий в Huckster: " +
        notFound.length
      );
      return;
    }

    const result = hucksterFetchJson_(
      HUCKSTER_CONFIG.apiBaseUrl + "/send/",
      apiKey,
      "post",
      {
        mp: marketplace,
        items: candidates
      }
    );

    let message =
      "Маркетплейс: " + marketplace.toUpperCase() + "\n" +
      "Найдено товаров с разницей больше 2 ₽: " + candidates.length + "\n" +
      "Отправлено на проверку: " + (result.sent || 0) + "\n" +
      "Ранее отправлено, пропущено: " + (result.skipped || 0) + "\n" +
      "Ошибок: " + (result.failed || 0) + "\n" +
      "Не найдено в каталоге: " + notFound.length;

    if (notFound.length) {
      message += "\n\nНе найдены в Huckster (первые 15):\n" +
        notFound.slice(0, 15).map(function(item) {
          return "Строка " + item.row + ": " + item.article;
        }).join("\n");
    }

    if (result.failedItems && result.failedItems.length) {
      message += "\n\nОшибки (первые 10):\n" +
        result.failedItems.slice(0, 10).map(function(item) {
          return item.uid + ": " + item.message;
        }).join("\n");
    }

    SpreadsheetApp.getUi().alert(
      "Huckster",
      message,
      SpreadsheetApp.getUi().ButtonSet.OK
    );

  } catch (error) {
    SpreadsheetApp.getUi().alert(
      "Ошибка Huckster:\n" + (error.message || String(error))
    );
    throw error;
  } finally {
    lock.releaseLock();
  }
}


function hucksterFetchJson_(url, apiKey, method, payload) {
  const options = {
    method: method,
    headers: { "X-API-Key": apiKey },
    muteHttpExceptions: true
  };

  if (payload) {
    options.contentType = "application/json";
    options.payload = JSON.stringify(payload);
  }

  const response = UrlFetchApp.fetch(url, options);
  const code = response.getResponseCode();
  const text = response.getContentText();

  let data;
  try {
    data = JSON.parse(text);
  } catch (error) {
    throw new Error(
      "Django вернул не JSON (HTTP " + code + "): " + text.slice(0, 1000)
    );
  }

  if (code < 200 || code >= 300 || data.ok === false) {
    throw new Error(
      "Django API HTTP " + code + ": " +
      (data.error || data.detail || text.slice(0, 1000))
    );
  }

  return data;
}


function hucksterGetApiKey_() {
  const key = PropertiesService
    .getScriptProperties()
    .getProperty("HUCSTER_API_KEY");

  if (!key) {
    throw new Error(
      "Не задано свойство HUCSTER_API_KEY в настройках Apps Script."
    );
  }

  return key;
}


function hucksterNormalizeArticle_(value) {
  if (value === null || value === undefined) return "";

  return String(value)
    .trim()
    .replace(/\.0$/, "")
    .toLocaleLowerCase("ru-RU");
}


function hucksterParseDifference_(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;

  const normalized = String(value)
    .replace(/\s/g, "")
    .replace(",", ".")
    .replace(/[^\d.-]/g, "");

  if (!normalized || normalized === "-" || normalized === ".") return null;

  const number = Number(normalized);
  return Number.isFinite(number) ? number : null;
}
