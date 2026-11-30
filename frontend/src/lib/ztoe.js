/*
 * Клієнтський резервний парсер графіка з сайту Житомиробленерго.
 * Використовується, коли API-сервер недоступний: тягнемо публічну сторінку
 * через CORS-проксі, розбираємо таблицю для ВСІХ черг одразу та запам'ятовуємо
 * результат у localStorage.
 */

export const queueOptions = ["11", "12", "21", "22", "31", "32", "41", "42", "51", "52", "61", "62"];

const ZTOE_URL = "https://www.ztoe.com.ua/unhooking-search.php";
const CACHE_KEY = "ztoeScheduleCache";
const SLOTS_PER_DAY = 48;
const KYIV_TZ = "Europe/Kyiv";

const LABEL_RE = /^\s*([1-6])\.([12])\s*$/;
const DATE_RE = /(\d{2})\.(\d{2})\.(\d{4})/;
const EXACT_DATE_RE = /^(\d{2})\.(\d{2})\.(\d{4})$/;

const WHITE_COLORS = new Set([
  "",
  "#ffffff",
  "#fff",
  "white",
  "none",
  "transparent",
  "rgb(255, 255, 255)",
  "rgb(255,255,255)",
]);

// Проксі пробуємо по черзі: сайт ЖОЕ не віддає CORS-заголовки.
// r.jina.ai з X-Return-Format віддає сирий HTML (зі стилями) вже в UTF-8,
// allorigins пропускає байти як є — тобто windows-1251.
const corsProxies = [
  {
    url: (target) => `https://r.jina.ai/${target}`,
    headers: { "X-Return-Format": "html" },
    encoding: "utf-8",
  },
  {
    url: (target) => `https://api.allorigins.win/raw?url=${encodeURIComponent(target)}`,
    headers: {},
    encoding: "windows-1251",
  },
  {
    url: (target) => `https://api.codetabs.com/v1/proxy?quest=${encodeURIComponent(target)}`,
    headers: {},
    encoding: "windows-1251",
  },
];

// ── Date helpers (Europe/Kyiv) ───────────────────────────────────────────────

function getKyivDateParts(now = new Date()) {
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: KYIV_TZ,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(now);

    const year = Number(parts.find((p) => p.type === "year")?.value);
    const month = Number(parts.find((p) => p.type === "month")?.value);
    const day = Number(parts.find((p) => p.type === "day")?.value);
    if (Number.isFinite(year) && Number.isFinite(month) && Number.isFinite(day)) {
      return { year, month, day };
    }
  } catch {
    /* fallback to local clock */
  }
  return {
    year: now.getFullYear(),
    month: now.getMonth() + 1,
    day: now.getDate(),
  };
}

function formatDdMmYyyy(year, month, day) {
  return `${String(day).padStart(2, "0")}.${String(month).padStart(2, "0")}.${year}`;
}

export function getTodayDateStr(now = new Date()) {
  const { year, month, day } = getKyivDateParts(now);
  return formatDdMmYyyy(year, month, day);
}

export function addOneDayDdMmYyyy(dateStr) {
  const match = EXACT_DATE_RE.exec(String(dateStr ?? "").trim());
  if (!match) return null;

  const day = Number(match[1]);
  const month = Number(match[2]);
  const year = Number(match[3]);
  const base = new Date(Date.UTC(year, month - 1, day));
  if (
    base.getUTCFullYear() !== year ||
    base.getUTCMonth() !== month - 1 ||
    base.getUTCDate() !== day
  ) {
    return null;
  }

  const next = new Date(Date.UTC(year, month - 1, day + 1));
  return formatDdMmYyyy(next.getUTCFullYear(), next.getUTCMonth() + 1, next.getUTCDate());
}

export function getTomorrowDateStr(now = new Date()) {
  return addOneDayDdMmYyyy(getTodayDateStr(now));
}

export function formatShortDate(dateStr) {
  const match = EXACT_DATE_RE.exec(String(dateStr ?? "").trim());
  if (!match) return "";
  return `${match[1]}.${match[2]}`;
}

function todayKey(now = new Date()) {
  const { year, month, day } = getKyivDateParts(now);
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

function isValidSlotArray(slots) {
  return Array.isArray(slots) && slots.length === SLOTS_PER_DAY;
}

function hasAllValidQueues(queuesMap) {
  if (!queuesMap || typeof queuesMap !== "object") return false;
  return queueOptions.every((q) => isValidSlotArray(queuesMap[q]));
}

// ── Network + HTML parsing ───────────────────────────────────────────────────

function decodeHtml(buffer, encoding) {
  try {
    return new TextDecoder(encoding).decode(buffer);
  } catch {
    // Стилі та розмітка — чистий ASCII, тож для парсингу вистачить і utf-8.
    return new TextDecoder("utf-8", { fatal: false }).decode(buffer);
  }
}

async function fetchZtoeHtml(timeoutMs = 10000) {
  let lastError = null;

  for (const proxy of corsProxies) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(proxy.url(`${ZTOE_URL}?t=${Date.now()}`), {
        headers: { Accept: "text/html", ...proxy.headers },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Проксі відповів ${response.status}`);

      const html = decodeHtml(await response.arrayBuffer(), proxy.encoding);
      if (html.includes("unhooking-search")) return html;
      throw new Error("Неочікуваний вміст сторінки");
    } catch (error) {
      lastError = error;
    } finally {
      clearTimeout(timer);
    }
  }

  throw lastError ?? new Error("Не вдалося завантажити сторінку ЖОЕ");
}

function directCells(row) {
  const direct = Array.from(row.children).filter((el) => el.tagName === "TD");
  return direct.length > 0 ? direct : Array.from(row.querySelectorAll("td"));
}

function isSlotCell(cell) {
  return (cell.getAttribute("style") ?? "").toLowerCase().includes("background");
}

function cellIsOff(cell) {
  const style = cell.getAttribute("style") ?? "";
  const background = style
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.toLowerCase().startsWith("background"));

  if (!background) return false;

  const rawValue = background.split(":").slice(1).join(":").trim().toLowerCase();
  const color = rawValue.split("!")[0].trim();
  return !WHITE_COLORS.has(color);
}

function findScheduleTable(doc) {
  const countLabelledRows = (table) => {
    let count = 0;
    for (const row of table.querySelectorAll("tr")) {
      if (directCells(row).some((td) => LABEL_RE.test((td.textContent ?? "").trim()))) {
        count += 1;
      }
    }
    return count;
  };

  const candidates = Array.from(doc.querySelectorAll("table")).filter(
    (table) => countLabelledRows(table) >= queueOptions.length
  );

  const innermost = candidates.find(
    (candidate) =>
      !Array.from(candidate.querySelectorAll("table")).some(
        (inner) => countLabelledRows(inner) >= queueOptions.length
      )
  );
  return innermost ?? candidates[0] ?? null;
}

/**
 * Розбирає HTML сторінки ЖОЕ у мапу днів за реальними датами:
 *   { "30.11.2026": { "11": [48 boolean], ..., "62": [48 boolean] }, ... }
 * День додається лише якщо присутні всі 12 черг по рівно 48 слотів.
 */
export function parseScheduleDays(html) {
  if (!html) return {};

  const doc = new DOMParser().parseFromString(html, "text/html");
  const table = findScheduleTable(doc);
  if (!table) return {};

  const rows = Array.from(table.querySelectorAll("tr"));

  // Збираємо дати та colspan з рядків заголовка до першого рядка черги.
  const dateBlocks = [];
  for (const row of rows) {
    const cells = directCells(row);
    if (cells.some((td) => LABEL_RE.test((td.textContent ?? "").trim()))) {
      break;
    }
    for (const td of cells) {
      const match = DATE_RE.exec((td.textContent ?? "").trim());
      if (match) {
        const colspan = Number.parseInt(td.getAttribute("colspan") ?? "0", 10) || 0;
        dateBlocks.push({ date: match[0], colspan });
      }
    }
  }

  if (dateBlocks.length === 0) return {};

  const rawByDate = {};
  for (const { date } of dateBlocks) {
    rawByDate[date] = {};
  }

  for (const row of rows) {
    const cells = directCells(row);
    let labelPos = -1;
    let queueCode = null;

    for (let i = 0; i < cells.length; i += 1) {
      const match = LABEL_RE.exec((cells[i].textContent ?? "").trim());
      if (match) {
        labelPos = i;
        queueCode = `${match[1]}${match[2]}`;
      }
    }
    if (labelPos === -1 || !queueCode) continue;

    const slotCells = cells.slice(labelPos + 1).filter(isSlotCell);
    const numDays = dateBlocks.length;

    let offset = 0;
    for (let dayIdx = 0; dayIdx < numDays; dayIdx += 1) {
      const { date, colspan } = dateBlocks[dayIdx];
      let perDay = SLOTS_PER_DAY;
      if (colspan === 24 || (colspan === 0 && slotCells.length === 24 * numDays)) {
        perDay = 24;
      }

      const dayCells = slotCells.slice(offset, offset + perDay);
      offset += perDay;
      if (dayCells.length !== perDay) continue;

      let parsed = dayCells.map(cellIsOff);
      if (perDay === 24) {
        parsed = parsed.flatMap((v) => [v, v]);
      }

      if (parsed.length === SLOTS_PER_DAY) {
        rawByDate[date][queueCode] = parsed;
      }
    }
  }

  const validDays = {};
  for (const { date } of dateBlocks) {
    if (hasAllValidQueues(rawByDate[date])) {
      validDays[date] = rawByDate[date];
    }
  }

  return validDays;
}

/** Розбирає HTML сторінки ЖОЕ у мапу { "11": [48 boolean], ... } лише для сьогодні. */
export function parseAllQueues(html) {
  const days = parseScheduleDays(html);
  const todayStr = getTodayDateStr();
  if (days[todayStr]) {
    return days[todayStr];
  }
  throw new Error("На сторінці ЖОЕ немає валідного графіка на сьогодні");
}

// ── localStorage cache (backward-compatible) ─────────────────────────────────

export function readCache() {
  if (typeof window === "undefined") return null;
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    return parsed.queues || parsed.days ? parsed : null;
  } catch {
    return null;
  }
}

function writeCache(todayQueues, daysByDate) {
  if (typeof window === "undefined") return;
  try {
    const payload = {
      date: todayKey(),
      todayDate: getTodayDateStr(),
      fetchedAt: Date.now(),
      queues: todayQueues ?? null,
      days: daysByDate && Object.keys(daysByDate).length > 0 ? daysByDate : undefined,
    };
    localStorage.setItem(CACHE_KEY, JSON.stringify(payload));
  } catch {
    /* сховище може бути переповнене або вимкнене */
  }
}

function extractTodayTomorrowForQueue(daysByDate, queue, now = new Date()) {
  const todayStr = getTodayDateStr(now);
  const tomorrowStr = getTomorrowDateStr(now);

  const todaySlots = daysByDate?.[todayStr]?.[queue];
  const tomorrowSlots = daysByDate?.[tomorrowStr]?.[queue];

  const today = isValidSlotArray(todaySlots)
    ? { date: todayStr, isToday: true, slots: todaySlots.map(Boolean) }
    : null;
  const tomorrow = isValidSlotArray(tomorrowSlots)
    ? { date: tomorrowStr, isToday: false, slots: tomorrowSlots.map(Boolean) }
    : null;

  const days = [];
  if (today) days.push(today);
  if (tomorrow) days.push(tomorrow);

  return { today, tomorrow, days };
}

/** Тягне сторінку ЖОЕ, парсить усі дні, зберігає валідні (сьогодні + завтра) та повертає графік черги. */
export async function fetchScheduleFromZtoe(queue) {
  const parsedDays = parseScheduleDays(await fetchZtoeHtml());
  const todayStr = getTodayDateStr();
  const tomorrowStr = getTomorrowDateStr();

  const safeDays = {};
  if (parsedDays[todayStr]) safeDays[todayStr] = parsedDays[todayStr];
  if (tomorrowStr && parsedDays[tomorrowStr]) safeDays[tomorrowStr] = parsedDays[tomorrowStr];

  if (Object.keys(safeDays).length === 0) {
    throw new Error("На сторінці ЖОЕ немає актуального графіка");
  }

  writeCache(safeDays[todayStr] ?? null, safeDays);
  return extractTodayTomorrowForQueue(safeDays, queue);
}

/** Тягне сторінку ЖОЕ, парсить усі черги, зберігає та повертає статуси однієї (лише сьогодні). */
export async function fetchStatusFromZtoe(queue) {
  const { today } = await fetchScheduleFromZtoe(queue);
  return today?.slots ?? null;
}

/** Останній збережений графік (сьогодні та, за наявності, завтра), сумісний зі старим кешем. */
export function readCachedSchedule(queue, now = new Date()) {
  const cache = readCache();
  if (!cache) return { today: null, tomorrow: null, days: [] };

  const todayStr = getTodayDateStr(now);
  const tomorrowStr = getTomorrowDateStr(now);

  let today = null;
  let tomorrow = null;

  if (cache.days && typeof cache.days === "object") {
    const fromDays = extractTodayTomorrowForQueue(cache.days, queue, now);
    today = fromDays.today;
    tomorrow = fromDays.tomorrow;
  }

  // Підтримка старого формату кешу { date: "YYYY-MM-DD", queues: { "31": [48] } }
  if (!today && cache.date === todayKey(now) && isValidSlotArray(cache.queues?.[queue])) {
    today = { date: todayStr, isToday: true, slots: cache.queues[queue].map(Boolean) };
  }

  // Ніколи не повертаємо чужу дату як завтра
  if (tomorrow && tomorrow.date !== tomorrowStr) {
    tomorrow = null;
  }

  const days = [];
  if (today) days.push(today);
  if (tomorrow) days.push(tomorrow);

  return { today, tomorrow, days };
}

/** Останній збережений графік для черги, якщо він ще за сьогодні. */
export function readCachedStatus(queue) {
  const { today } = readCachedSchedule(queue);
  return today?.slots ?? null;
}
