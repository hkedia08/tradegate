/* TradeGate Read-Only Cash-Equity Order Preflight Engine (100% In-Browser).
 * Zero network calls, zero persistent storage of financial data, zero broker access.
 */
(function (root) {
  "use strict";

  const CURRENCIES = {
    INR: { code: "INR", symbol: "₹", locale: "en-IN", label: "INR (₹)" },
    USD: { code: "USD", symbol: "$", locale: "en-US", label: "USD ($)" },
  };

  const HEADER_ALIASES = {
    symbol: ["symbol", "instrument", "ticker", "tradingsymbol", "trading_symbol", "stock"],
    quantity: ["quantity", "qty", "qty.", "shares", "netqty", "net_qty"],
    average_price: [
      "average_price",
      "avg_price",
      "avg. cost",
      "avg cost",
      "avgcost",
      "average cost",
      "buy avg",
      "buy_avg",
    ],
    last_price: [
      "last_price",
      "ltp",
      "last price",
      "last_traded_price",
      "close",
      "cmp",
      "market_price",
      "price",
    ],
  };

  // Detect common non-cash-equity derivatives/crypto instrument patterns
  const NON_EQUITY_RE =
    /(\d{2}[A-Z]{3}\d*(CE|PE|FUT)$|\b(FUT|PERP|SWAP)\b|-(USD|USDT|USDC|PERP)$|\d{6}[CP]\d{5,})/i;

  // Strict ASCII symbol validation BEFORE any case folding so Unicode lookalikes
  // (e.g. U+017F 'ſ' -> 'S', U+212A 'K' -> 'K', Cyrillic homoglyphs) are rejected.
  const ASCII_PRINTABLE_RE = /^[\x20-\x7E]+$/;
  const VALID_SYMBOL_RAW_RE = /^[A-Za-z0-9][A-Za-z0-9.&_-]{0,31}$/;

  function normalizeEquitySymbol(raw) {
    const trimmed = String(raw ?? "").trim();
    if (!trimmed) {
      return { ok: false, empty: true, symbol: "", error: "missing symbol / instrument name." };
    }
    if (!ASCII_PRINTABLE_RE.test(trimmed)) {
      return {
        ok: false,
        empty: false,
        symbol: "",
        error: `contains non-ASCII or lookalike characters (${JSON.stringify(trimmed)}). Only standard ASCII equity symbols are allowed.`,
      };
    }
    if (!VALID_SYMBOL_RAW_RE.test(trimmed)) {
      return {
        ok: false,
        empty: false,
        symbol: "",
        error: `invalid symbol format (${JSON.stringify(trimmed)}). Use standard ASCII ticker characters (A-Z, 0-9, ., -, &, _).`,
      };
    }
    return { ok: true, empty: false, symbol: trimmed.toUpperCase(), error: null };
  }

  function formatQty(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return "--";
    if (n === 0) return "0";
    if (Number.isInteger(n)) return n.toLocaleString("en-US");
    const fixed8 = n.toFixed(8).replace(/\.?0+$/, "");
    if (fixed8 !== "0" && fixed8 !== "-0") return fixed8;
    return n.toPrecision(4).replace(/\.?0+(?=e|$)/, "");
  }

  function roundDecimalHalfAway(value, decimals = 2) {
    const n = Number(value);
    if (!Number.isFinite(n)) return NaN;
    if (n === 0) return 0;
    const sign = n < 0 ? -1 : 1;
    const abs = Math.abs(n);
    const factor = 10 ** decimals;
    // Use 15-significant-digit decimal normalization to eliminate binary-float
    // representations like 16.004999999999999 for 3201/20000*100 = 16.005.
    const normalized = Number(abs.toPrecision(15));
    const [mantissa, expPart] = normalized.toExponential(14).split("e");
    const shifted = Number(`${mantissa}e${Number(expPart) + decimals}`);
    const rounded = Math.floor(shifted + 0.5 + 1e-12);
    return sign * (rounded / factor);
  }

  function formatPct(value, decimals = 2) {
    const r = roundDecimalHalfAway(value, decimals);
    if (!Number.isFinite(r)) return "--";
    const safe = Object.is(r, -0) ? 0 : r;
    return safe.toFixed(decimals) + "%";
  }

  function formatPctSigned(value, decimals = 2) {
    const r = roundDecimalHalfAway(value, decimals);
    if (!Number.isFinite(r)) return "--";
    const safe = Object.is(r, -0) ? 0 : r;
    return (safe >= 0 ? "+" : "") + safe.toFixed(decimals) + "%";
  }

  function formatBreachPct(actual, cap) {
    if (actual <= cap) return `above ${formatPct(cap)} (rounded)`;
    for (let decimals = 2; decimals <= 10; decimals += 2) {
      const displayed = formatPct(actual, decimals);
      if (displayed !== formatPct(cap, decimals)) return displayed;
    }
    return `${actual}%`;
  }

  function formatFixed(value, decimals = 2) {
    const r = roundDecimalHalfAway(value, decimals);
    if (!Number.isFinite(r)) return "--";
    const safe = Object.is(r, -0) ? 0 : r;
    return safe.toFixed(decimals);
  }

  function formatBreachAmount(actual, cap, currencyCode) {
    for (let decimals = 2; decimals <= 10; decimals += 2) {
      const displayed = formatFixed(actual, decimals);
      if (actual === cap || displayed !== formatFixed(cap, decimals)) {
        return currencyCode ? formatCurrency(actual, currencyCode, decimals) : displayed;
      }
    }
    const prefix = CURRENCIES[currencyCode]?.symbol || "";
    return (actual < 0 ? "-" : "") + prefix + Math.abs(actual);
  }

  function formatCashAmount(value, currencyCode, signed = false) {
    if (!Number.isFinite(value)) return "--";
    const normalized = Number(value.toPrecision(15));
    if (normalized && Math.abs(normalized) < 1e-10) {
      return (signed && normalized > 0 ? "+" : "") + formatBreachAmount(normalized, 0, currencyCode);
    }
    let decimals = 2;
    while (decimals < 12 && normalized !== roundDecimalHalfAway(normalized, decimals)) {
      decimals += 2;
    }
    const rounded = roundDecimalHalfAway(normalized, decimals);
    return (signed && rounded > 0 ? "+" : "") + formatCurrency(normalized, currencyCode, decimals);
  }

  // Formats an exact BigInt amount scaled by 10^100 without passing through Number, so large
  // balances never collapse distinct before/after values. Uses 2-12 decimals like formatCashAmount.
  const MONEY_SCALE = 100;
  function formatExactMoney(value, currencyCode, signed = false) {
    const negative = value < 0n;
    const abs = negative ? -value : value;
    let decimals = 2;
    while (decimals < 12 && abs % 10n ** BigInt(MONEY_SCALE - decimals) !== 0n) decimals += 2;
    const divisor = 10n ** BigInt(MONEY_SCALE - decimals);
    let scaled = abs / divisor;
    if ((abs % divisor) * 2n >= divisor) scaled += 1n;
    if (scaled === 0n && abs !== 0n) {
      return formatCashAmount(Number(`${value}e-${MONEY_SCALE}`), currencyCode, signed);
    }
    const digits = scaled.toString().padStart(decimals + 1, "0");
    const meta = CURRENCIES[currencyCode] || CURRENCIES.USD;
    const whole = BigInt(digits.slice(0, -decimals)).toLocaleString(meta.locale);
    const sign = scaled === 0n ? "" : negative ? "-" : signed ? "+" : "";
    return `${sign}${meta.symbol}${whole}.${digits.slice(-decimals)}`;
  }

  function normHeader(raw) {
    return String(raw ?? "")
      .replace(/^\uFEFF/, "")
      .trim()
      .toLowerCase()
      .replace(/\s+/g, " ");
  }

  function parseCsvRows(text) {
    const clean = String(text ?? "").replace(/^\uFEFF/, "");
    const rows = [];
    let row = [];
    let field = "";
    let inQuotes = false;
    let closedQuote = false;
    let malformedQuote = false;

    for (let i = 0; i < clean.length; i++) {
      const ch = clean[i];
      if (inQuotes) {
        if (ch === '"') {
          if (clean[i + 1] === '"') {
            field += '"';
            i++;
          } else {
            inQuotes = false;
            closedQuote = true;
          }
        } else {
          field += ch;
        }
      } else if (ch === '"') {
        if (closedQuote || field.trim()) malformedQuote = true;
        inQuotes = true;
      } else if (ch === ",") {
        closedQuote = false;
        row.push(field);
        field = "";
      } else if (ch === "\r") {
        closedQuote = false;
        if (clean[i + 1] === "\n") i++;
        row.push(field);
        rows.push(row);
        row = [];
        field = "";
      } else if (ch === "\n") {
        closedQuote = false;
        row.push(field);
        rows.push(row);
        row = [];
        field = "";
      } else {
        if (closedQuote && ch.trim()) malformedQuote = true;
        field += ch;
      }
    }
    if (field.length > 0 || row.length > 0) {
      row.push(field);
      rows.push(row);
    }
    return { rows, unclosedQuote: inQuotes, malformedQuote };
  }

  // Preserve entered digits for decisions. Number is only used for display and the public metrics.
  const UNIT = 10n ** 32n;
  function decimalText(text, currency) {
    if (text.includes(",")) {
      const [integer, fraction = ""] = text.split(".");
      const whole = integer.replace(/^[+-]/, "");
      const western = /^\d{1,3}(?:,\d{3})+$/.test(whole);
      const indian = currency !== "USD" && /^\d{1,2}(?:,\d{2})+,\d{3}$/.test(whole);
      if ((!western && !indian) || fraction.includes(",")) return null;
      text = text.replace(/,/g, "");
    }
    return /^[+-]?(?:\d{1,32}(?:\.\d{1,32})?|\.\d{1,32})$/.test(text) ? text : null;
  }

  function units(text) {
    const [whole, fraction = ""] = text.split(".");
    return BigInt(whole + fraction.padEnd(32, "0"));
  }

  function parseNumericCell(raw, expectedCurrency) {
    const original = String(raw ?? "").trim();
    if (!original) return { ok: false, empty: true, value: null, currencyConflict: null };

    let detectedCurrency = null;
    if (/₹|INR|Rs\.?/i.test(original)) detectedCurrency = "INR";
    if (/\$|USD/i.test(original)) {
      detectedCurrency = detectedCurrency ? "MIXED" : "USD";
    }

    let currencyConflict = null;
    if (detectedCurrency === "MIXED") {
      currencyConflict = `Mixed currency markers in value "${original}"`;
    } else if (expectedCurrency && detectedCurrency && detectedCurrency !== expectedCurrency) {
      currencyConflict = `Value "${original}" uses ${detectedCurrency} while snapshot currency is ${expectedCurrency}`;
    }

    const stripped = decimalText(
      original.replace(/^(?:₹|\$|INR|USD|Rs\.?)\s*|\s*(?:₹|\$|INR|USD|Rs\.?)$/i, ""),
      expectedCurrency || detectedCurrency
    );

    if (!stripped) {
      return { ok: false, empty: false, value: null, currencyConflict };
    }
    const num = Number(stripped);
    if (!Number.isFinite(num)) {
      return { ok: false, empty: false, value: null, currencyConflict };
    }
    return { ok: true, empty: false, value: num, text: stripped, currencyConflict };
  }

  function mapHeaders(headerRow) {
    const normalized = headerRow.map(normHeader);
    const colIndex = {};
    const matchedNames = {};

    for (const [canonical, aliases] of Object.entries(HEADER_ALIASES)) {
      const idx = normalized.findIndex((h) => aliases.includes(h));
      if (idx !== -1) {
        colIndex[canonical] = idx;
        matchedNames[canonical] = headerRow[idx].trim();
      }
    }

    let format = "custom";
    if (
      normalized.includes("symbol") &&
      normalized.includes("quantity") &&
      normalized.includes("average_price") &&
      normalized.includes("last_price")
    ) {
      format = "Trading Desk Canonical (symbol,quantity,average_price,last_price)";
    } else if (
      normalized.includes("instrument") &&
      (normalized.includes("qty.") || normalized.includes("qty")) &&
      (normalized.includes("avg. cost") || normalized.includes("avg cost")) &&
      normalized.includes("ltp")
    ) {
      format = "Zerodha Kite (Instrument,Qty.,Avg. cost,LTP)";
    }

    return { colIndex, matchedNames, format };
  }

  function parseHoldingsCsv(csvText, currency) {
    const errors = [];
    const warnings = [];
    const holdings = [];

    if (!csvText || !String(csvText).trim()) {
      return {
        ok: false,
        format: null,
        holdings: [],
        errors: ["No CSV data provided. Upload or paste a cash-equity holdings CSV."],
        warnings: [],
        duplicates: [],
        rowCount: 0,
      };
    }

    const { rows, unclosedQuote, malformedQuote } = parseCsvRows(csvText);
    if (unclosedQuote) {
      errors.push("Malformed CSV: unclosed quote detected.");
    }
    if (malformedQuote) errors.push("Malformed CSV: quotes must enclose a complete field.");

    const nonEmptyRows = [];
    rows.forEach((r, idx) => {
      if (r.some((cell) => String(cell).trim() !== "")) {
        nonEmptyRows.push({ line: idx + 1, cells: r });
      }
    });

    if (nonEmptyRows.length < 2) {
      return {
        ok: false,
        format: null,
        holdings: [],
        errors: [
          "CSV must contain a header row and at least one holding row (expected symbol,quantity,average_price,last_price or Instrument,Qty.,Avg. cost,LTP).",
        ],
        warnings,
        duplicates: [],
        rowCount: 0,
      };
    }

    const headerInfo = mapHeaders(nonEmptyRows[0].cells);
    const { colIndex, format } = headerInfo;
    const headers = nonEmptyRows[0].cells.map(normHeader);
    const rawHeaders = nonEmptyRows[0].cells.map((cell) => String(cell).trim());
    for (const [field, aliases] of Object.entries(HEADER_ALIASES)) {
      const matches = rawHeaders.filter((_, idx) => aliases.includes(headers[idx]));
      if (matches.length > 1) {
        const names = matches.map((name) => `"${name}"`).join(" and ");
        errors.push(
          `Ambiguous CSV: columns ${names} ${matches.length === 2 ? "both" : "all"} map to ${field}. Keep only one, then re-run.`
        );
      }
    }

    const requiredCols = ["symbol", "quantity", "last_price"];
    const missingRequired = requiredCols.filter((c) => colIndex[c] === undefined);
    if (missingRequired.length > 0) {
      return {
        ok: false,
        format: null,
        holdings: [],
        errors: [
          `Missing required CSV header(s): ${missingRequired.join(", ")}. Supported headers: Trading Desk (symbol,quantity,average_price,last_price) or Zerodha Kite (Instrument,Qty.,Avg. cost,LTP).`,
        ],
        warnings,
        duplicates: [],
        rowCount: 0,
      };
    }

    if (colIndex.average_price === undefined) {
      warnings.push("Optional column average_price / Avg. cost not found — unrealized P&L will be omitted.");
    }

    const seenSymbols = new Map();
    const duplicates = [];

    for (let i = 1; i < nonEmptyRows.length; i++) {
      const { line, cells } = nonEmptyRows[i];
      if (cells.length !== headers.length) {
        errors.push(
          `Row ${line}: expected ${headers.length} columns (${rawHeaders.join(", ")}), found ${cells.length}. Quote values containing commas, e.g. "1,234.50".`
        );
        continue;
      }
      const symRes = normalizeEquitySymbol(cells[colIndex.symbol]);
      if (!symRes.ok) {
        errors.push(`Row ${line}: ${symRes.error}`);
        continue;
      }
      const sym = symRes.symbol;

      // Track duplicate symbols (fail-closed: never silently overwrite or merge)
      if (seenSymbols.has(sym)) {
        const firstLine = seenSymbols.get(sym);
        duplicates.push({ symbol: sym, lines: [firstLine, line] });
        errors.push(
          `Row ${line} (${sym}): duplicate symbol also found on row ${firstLine}. Consolidate duplicate rows in your CSV before running preflight.`
        );
      } else {
        seenSymbols.set(sym, line);
      }

      if (NON_EQUITY_RE.test(sym)) {
        errors.push(
          `Row ${line} (${sym}): looks like a derivative/F&O/crypto instrument. This preflight is bounded to long-only cash equities.`
        );
      }

      const qtyRes = parseNumericCell(cells[colIndex.quantity], currency);
      if (qtyRes.currencyConflict) {
        errors.push(`Row ${line} (${sym}) quantity: ${qtyRes.currencyConflict}.`);
      }
      if (!qtyRes.ok) {
        errors.push(
          `Row ${line} (${sym}): invalid or missing quantity (${JSON.stringify(cells[colIndex.quantity] ?? "")}).`
        );
      } else if (qtyRes.value < 0) {
        errors.push(
          `Row ${line} (${sym}): negative quantity (${qtyRes.value}) indicates a short position. Bounded to long-only cash equities.`
        );
      } else if (qtyRes.value === 0) {
        warnings.push(`Row ${line} (${sym}): quantity is 0 (zero-share row included at 0 value).`);
      } else if (currency === "INR" && !Number.isInteger(qtyRes.value)) {
        warnings.push(
          `Row ${line} (${sym}): fractional quantity (${qtyRes.value}) in INR cash equity — verify broker export.`
        );
      }

      const ltpRes = parseNumericCell(cells[colIndex.last_price], currency);
      if (ltpRes.currencyConflict) {
        errors.push(`Row ${line} (${sym}) last_price: ${ltpRes.currencyConflict}.`);
      }
      if (!ltpRes.ok || ltpRes.value <= 0) {
        errors.push(
          `Row ${line} (${sym}): missing or non-positive last_price/LTP (${JSON.stringify(cells[colIndex.last_price] ?? "")}) — cannot value holding.`
        );
      }

      let avgPrice = null;
      if (colIndex.average_price !== undefined) {
        const avgRes = parseNumericCell(cells[colIndex.average_price], currency);
        if (avgRes.currencyConflict) {
          errors.push(`Row ${line} (${sym}) average_price: ${avgRes.currencyConflict}.`);
        }
        if (avgRes.empty) {
          warnings.push(`Row ${line} (${sym}): average_price is blank — unrealized P&L omitted for this row.`);
        } else if (!avgRes.ok || avgRes.value < 0) {
          warnings.push(
            `Row ${line} (${sym}): invalid average_price (${JSON.stringify(cells[colIndex.average_price] ?? "")}) — unrealized P&L omitted.`
          );
        } else {
          avgPrice = avgRes.value;
        }
      }

      if (qtyRes.ok && qtyRes.value >= 0 && ltpRes.ok && ltpRes.value > 0) {
        const marketValue = qtyRes.value * ltpRes.value;
        holdings.push({
          line,
          symbol: sym,
          quantity: qtyRes.value,
          quantityText: qtyRes.text,
          average_price: avgPrice,
          last_price: ltpRes.value,
          priceText: ltpRes.text,
          market_value: marketValue,
          unrealized_pnl: avgPrice !== null ? (ltpRes.value - avgPrice) * qtyRes.value : null,
        });
      }
    }

    return {
      ok: errors.length === 0 && holdings.length > 0,
      currency,
      format,
      matchedHeaders: headerInfo.matchedNames,
      holdings,
      errors,
      warnings,
      duplicates,
      rowCount: nonEmptyRows.length - 1,
    };
  }

  function parseOptionalNumber(raw, label, { allowZero = false, min = 0, max = Infinity } = {}) {
    const s = String(raw ?? "").trim();
    if (!s) return { provided: false, ok: true, value: null, error: null };
    const cleaned = decimalText(s);
    if (!cleaned) {
      return { provided: true, ok: false, value: null, error: `${label} must be a plain decimal with at most 32 digits on each side of the decimal point.` };
    }
    const n = Number(cleaned);
    if (!Number.isFinite(n)) {
      return { provided: true, ok: false, value: null, error: `${label} must be finite.` };
    }
    if (allowZero ? n < min : n <= min) {
      return {
        provided: true,
        ok: false,
        value: null,
        error: allowZero ? `${label} must be >= ${min}.` : `${label} must be > ${min}.`,
      };
    }
    if (n > max || (Number.isSafeInteger(max) && units(cleaned) > BigInt(max) * UNIT)) {
      return { provided: true, ok: false, value: null, error: `${label} must be <= ${max}.` };
    }
    return { provided: true, ok: true, value: n, text: cleaned, error: null };
  }

  function parseRiskGoal(text, currency, natural = false) {
    const error = "Use one holding cap and one cash minimum, e.g. “cap each holding at 35%, keep " +
      (currency === "USD" ? "$2,000" : "₹20,000") + " cash”. No other instructions are supported.";
    if (typeof text !== "string" || text.length > 160) return { error };
    if (currency !== "INR" && currency !== "USD") return { error: "Select the snapshot currency first." };
    const clauses = text.trim().replace(/\s+/g, " ").replace(/\.$/, "").split(/,(?!\d)|;| and /i);
    if (clauses.length !== 2) return { error };
    const cap = natural
      ? /^(?:cap each holding at|limit (?:each|every) (?:holding|position) to|no (?:position|holding) (?:above|over)) (\d{1,3}(?:\.\d{1,2})?) *(?:%|percent)$/i
      : /^cap each holding at (\d{1,3}(?:\.\d{1,2})?) *%$/i;
    const cash = natural
      ? /^(?:keep|retain|reserve|maintain) (?:at least )?(₹|\$|INR|USD) *([\d,]+(?:\.\d{1,2})?) (?:in )?cash$/i
      : /^keep (?:at least )?(₹|\$|INR|USD) *([\d,]+(?:\.\d{1,2})?) cash$/i;
    const position = clauses.map((s) => cap.exec(s.trim())).find(Boolean);
    const reserve = clauses.map((s) => cash.exec(s.trim())).find(Boolean);
    if (!position || !reserve) return { error };
    const unit = /^(₹|INR)$/i.test(reserve[1]) ? "INR" : "USD";
    if (unit !== currency) return { error: `Use ${currency} for the cash reserve. No currency conversion is available.` };
    const integer = reserve[2].split(".")[0];
    const grouped = currency === "INR" ? /^\d{1,2}(?:,\d{2})*,\d{3}$/ : /^\d{1,3}(?:,\d{3})+$/;
    if (!/^\d+$/.test(integer) && !grouped.test(integer)) return { error };
    const maxPositionWeightPct = Number(position[1]);
    const minCashReserve = Number(reserve[2].replace(/,/g, ""));
    if (!(maxPositionWeightPct > 0 && maxPositionWeightPct <= 100)) {
      return { error: "Use a holding cap from 0.01% to 100%." };
    }
    if (minCashReserve >= 1e13) return { error: "Use a cash reserve below 10 trillion." };
    return { maxPositionWeightPct, minCashReserve };
  }

  const promptOptions = {
    expectedInputs: [{ type: "text", languages: ["en"] }],
    expectedOutputs: [{ type: "text", languages: ["en"] }],
  };

  async function onDeviceAvailability(model = globalThis.LanguageModel) {
    if (typeof model?.availability !== "function" || typeof model.create !== "function") return "unavailable";
    return model.availability(promptOptions);
  }

  async function setupOnDevice(signal, onProgress) {
    let monitorTarget;
    const cleanup = () => monitorTarget?.removeEventListener("downloadprogress", onProgress);
    signal.throwIfAborted();
    signal.addEventListener("abort", cleanup, { once: true });
    try {
      const session = await globalThis.LanguageModel.create({
        ...promptOptions, signal,
        monitor(target) {
          if (signal.aborted) return;
          monitorTarget = target;
          target.addEventListener("downloadprogress", onProgress);
        },
      });
      session.destroy();
      signal.throwIfAborted();
    } finally {
      signal.removeEventListener("abort", cleanup);
      cleanup();
    }
  }

  async function draftOnDevice(text, currency, signal) {
    const grounded = parseRiskGoal(text, currency, true);
    if (grounded.error) return grounded;
    const model = globalThis.LanguageModel;
    const unavailable = { error: "On-device AI is not ready. No download started. Use Preview limits with the rules example." };
    const availability = await onDeviceAvailability(model);
    if (availability !== "available") return { ...unavailable, availability };
    signal.throwIfAborted();
    const session = await model.create({ ...promptOptions, signal });
    let destroyed = false;
    const destroy = () => {
      if (destroyed) return;
      destroyed = true;
      session.destroy();
    };
    try {
      signal.throwIfAborted();
      signal.addEventListener("abort", destroy, { once: true });
      const reply = await session.prompt(
        "Extract the holding percentage cap, minimum cash and ISO currency from this goal. " +
        "Return only a JSON array [percentage number, cash number, \"USD\" or \"INR\"]. " +
        "Use percentage points, not fractions. Do not infer missing values. Goal: " + text,
        { signal, responseConstraint: { type: "array", minItems: 3, maxItems: 3 } }
      );
      signal.throwIfAborted();
      const invalid = { error: "AI draft could not be verified against both amounts and currency. Use local rules instead." };
      if (typeof reply !== "string" || reply.length > 160) return invalid;
      let values;
      try {
        values = JSON.parse(reply);
      } catch (err) {
        if (err instanceof SyntaxError) return invalid;
        throw err;
      }
      if (!Array.isArray(values) || values.length !== 3 || values[0] !== grounded.maxPositionWeightPct ||
          values[1] !== grounded.minCashReserve || values[2] !== currency) return invalid;
      return { maxPositionWeightPct: values[0], minCashReserve: values[1] };
    } finally {
      signal.removeEventListener("abort", destroy);
      destroy();
    }
  }

  const profiles = {
    research: { name: "Research", sides: [], USD: 0, INR: 0, review: 0 },
    allocation: { name: "Allocation", sides: ["BUY", "SELL"], USD: 1000, INR: 100000, review: 0.25 },
    trim: { name: "Trim", sides: ["SELL"], USD: 500, INR: 50000, review: 0 },
  };

  function agentPolicy(id, currency, usedCents) {
    const profile = profiles[id];
    const budget = profile[currency];
    const threshold = budget * profile.review;
    const permission = profile.sides.length ? `${profile.sides.join("/")} proposals only` : "Research only; no proposals";
    const condition = !profile.sides.length ? "No exceptions."
      : threshold ? `Human review from ${formatCurrency(threshold, currency)} per proposal.` : "Every proposal needs human review.";
    const summary = `${profile.name} · ${permission}. ${condition} Session notional: ` +
      `${formatCurrency(usedCents / 100, currency)} used of ${formatCurrency(budget, currency)}.`;
    return { name: profile.name, sides: [...profile.sides], budget, threshold, summary };
  }

  function exactDebitCents(quantity, price) {
    let numerator = 100n;
    let denominator = 1n;
    for (const raw of [quantity, price]) {
      if (typeof raw !== "string" || raw.length > 32 || !/^\+?(?:\d+(?:\.\d+)?|\.\d+)$/.test(raw)) return null;
      const [whole, fraction = ""] = raw.replace(/^\+/, "").split(".");
      numerator *= BigInt(whole + fraction);
      denominator *= 10n ** BigInt(fraction.length);
    }
    const charge = (numerator + denominator - 1n) / denominator;
    return charge > 0n && charge <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(charge) : null;
  }

  function assessProposal(id, usedCents, result, trade) {
    const { currency, metrics } = result;
    const policy = agentPolicy(id, currency, usedCents);
    const reasons = [];
    const charge = exactDebitCents(trade.quantity, trade.price);
    const remaining = policy.budget * 100 - usedCents;
    if (!policy.sides.includes(metrics.side)) reasons.push("Profile does not permit this proposal side.");
    if (charge === null) reasons.push("Notional is outside the simulator's supported range. Use plain decimal quantity and price, at most 32 characters each.");
    else if (charge > remaining) reasons.push("Proposal exceeds remaining session budget.");
    if (result.status === "BREACH") reasons.push("Preflight breaches cannot be overridden.");
    const review = charge >= policy.threshold * 100;
    const status = reasons.length ? "BLOCKED" : review ? "HUMAN REVIEW" : "IN BUDGET";
    const proposal = charge === null ? "not budgeted" : formatCurrency(charge / 100, currency);
    const explanation = `${policy.summary} This proposal: ${proposal}; ` +
      `${formatCurrency(remaining / 100, currency)} available before recording. ${reasons.join(" ")}`;
    return { name: policy.name, status, explanation, reasons, debit: reasons.length ? 0 : charge };
  }

  // Calendar date the user entered, in their own time zone. A datetime-local value is read as written
  // ("2026-12-30T00:31" -> "2026-12-30") so it never rolls over through UTC.
  function snapshotLocalDate(raw, parsedMs) {
    const written = /^(\d{4}-\d{2}-\d{2})(?:[T ]|$)/.exec(raw);
    if (written && !/(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw)) return written[1];
    const d = new Date(parsedMs);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  function evaluateFreshness(snapshotTimestamp, nowMs, fileNameDate) {
    const raw = String(snapshotTimestamp ?? "").trim();
    const fileDate = /^\d{4}-\d{2}-\d{2}$/.test(String(fileNameDate ?? "")) ? fileNameDate : null;
    if (!raw) {
      return {
        status: "UNVERIFIED",
        ageMinutes: null,
        fileNameDate: fileDate,
        message: fileDate
          ? `Snapshot timestamp not provided. The file name suggests an export dated ${fileDate}, which is not proof and was not used. Enter when this file was exported to check freshness.`
          : "Snapshot timestamp not provided — holdings and LTP prices may be stale.",
      };
    }
    const parsed = Date.parse(raw);
    if (!Number.isFinite(parsed)) {
      return {
        status: "INVALID",
        ageMinutes: null,
        message: `Snapshot timestamp "${raw}" could not be parsed.`,
      };
    }
    const timestampDate = snapshotLocalDate(raw, parsed);
    if (fileDate && timestampDate !== fileDate) {
      return {
        status: "DATE_CONFLICT",
        ageMinutes: null,
        fileNameDate: fileDate,
        timestampDate,
        message: `Dates conflict: the file name says ${fileDate}, but the snapshot timestamp is ${timestampDate}. Freshness is not verified. Re-export current holdings from the Trading Desk, or set the timestamp to when this file was actually exported.`,
      };
    }
    const refNow = Number.isFinite(nowMs) ? nowMs : Date.now();
    const diffMs = refNow - parsed;
    const ageMin = diffMs / 60000;
    if (diffMs < -60000) {
      return {
        status: "FUTURE",
        ageMinutes: ageMin,
        message: "Snapshot timestamp is in the future — verify your clock or export timestamp.",
      };
    }
    if (ageMin > 1440) {
      const days = (ageMin / 1440).toFixed(1);
      return {
        status: "STALE",
        ageMinutes: ageMin,
        message: `Snapshot is ${days} days old — prices, holdings, and cash may have changed materially.`,
      };
    }
    if (ageMin > 15) {
      return {
        status: "AGING",
        ageMinutes: ageMin,
        message: `Snapshot is ${Math.round(ageMin)} minutes old — intraday prices and cash may have moved.`,
      };
    }
    return {
      status: "FRESH",
      ageMinutes: Math.max(0, ageMin),
      message: `Snapshot timestamp is ${Math.max(0, Math.round(ageMin))} min old.`,
    };
  }

  function evaluatePreflight(input) {
    const blockers = [];
    const warnings = [];
    const breaches = [];
    const checksPassed = [];
    const uncheckedLimits = [];

    const currency = input?.currency;
    if (currency !== "USD" && currency !== "INR") {
      blockers.push("Select an explicit snapshot currency (INR or USD). TradeGate will not guess currency.");
    }

    const cached = input?.csvResult;
    const csvResult = cached && cached.currency === currency ? cached : parseHoldingsCsv(input?.csvText || "", currency);
    if (csvResult.errors && csvResult.errors.length > 0) {
      for (const error of csvResult.errors) blockers.push(error);
    } else if (!csvResult.ok || !Array.isArray(csvResult.holdings) || !csvResult.holdings.length ||
               csvResult.holdings.some((h) => !h?.quantityText || !h.priceText)) {
      blockers.push("Load a valid holdings CSV for the selected currency.");
    }
    if (csvResult.warnings && csvResult.warnings.length > 0) {
      for (const warning of csvResult.warnings) warnings.push(warning);
    }

    const cashParsed = parseOptionalNumber(input?.availableCash, "Available cash", {
      allowZero: true,
      min: 0,
    });
    if (!cashParsed.provided) {
      blockers.push("Enter your available cash balance (0 or greater). TradeGate does not invent cash balances.");
    } else if (!cashParsed.ok) {
      blockers.push(cashParsed.error);
    }

    const feeBpsParsed = parseOptionalNumber(input?.feeBps, "Estimated fees/slippage (bps)", {
      allowZero: true,
      min: 0,
      max: 1000,
    });
    if (!feeBpsParsed.ok) blockers.push(feeBpsParsed.error);
    const feeBps = feeBpsParsed.provided && feeBpsParsed.ok ? feeBpsParsed.value : 0;

    // Proposed trade validation
    const side = String(input?.trade?.side ?? "").trim().toUpperCase();
    if (side !== "BUY" && side !== "SELL") {
      blockers.push("Select proposed trade side (BUY or SELL).");
    }

    const tradeSymRes = normalizeEquitySymbol(input?.trade?.symbol);
    let symbol = "";
    if (!tradeSymRes.ok) {
      blockers.push(
        tradeSymRes.empty ? "Enter a proposed trade symbol." : `Proposed symbol ${tradeSymRes.error}`
      );
    } else {
      symbol = tradeSymRes.symbol;
      if (NON_EQUITY_RE.test(symbol)) {
        blockers.push(
          `Proposed symbol "${symbol}" looks like a derivative/F&O/crypto instrument. Bounded to long-only cash equities.`
        );
      }
    }

    const qtyParsed = parseOptionalNumber(input?.trade?.quantity, "Proposed quantity", {
      allowZero: false,
      min: 0,
    });
    if (!qtyParsed.provided) {
      blockers.push("Enter a proposed trade quantity (> 0).");
    } else if (!qtyParsed.ok) {
      blockers.push(qtyParsed.error);
    } else if (currency === "INR" && !Number.isInteger(qtyParsed.value)) {
      warnings.push(`Proposed quantity (${qtyParsed.value}) is fractional for an INR cash-equity order.`);
    }

    const priceParsed = parseOptionalNumber(input?.trade?.price, "Proposed reference/limit price", {
      allowZero: false,
      min: 0,
    });
    if (!priceParsed.provided) {
      blockers.push("Enter a proposed reference/limit price (> 0). TradeGate does not fetch or invent market prices.");
    } else if (!priceParsed.ok) {
      blockers.push(priceParsed.error);
    }

    // User-supplied limits (all optional, never invented)
    const limPosPct = parseOptionalNumber(input?.limits?.maxPositionWeightPct, "Max single-position weight (%)", {
      allowZero: false,
      min: 0,
      max: 100,
    });
    const limOrdPct = parseOptionalNumber(input?.limits?.maxOrderPctEquity, "Max single-order % of equity", {
      allowZero: false,
      min: 0,
      max: 100,
    });
    const limOrdNotional = parseOptionalNumber(input?.limits?.maxOrderNotional, "Max single-order notional", {
      allowZero: false,
      min: 0,
    });
    const limGrossPct = parseOptionalNumber(input?.limits?.maxGrossExposurePct, "Max total equity invested (%)", {
      allowZero: false,
      min: 0,
      max: 100,
    });
    const limMinCash = parseOptionalNumber(input?.limits?.minCashReserve, "Min cash reserve", {
      allowZero: true,
      min: 0,
    });

    for (const lp of [limPosPct, limOrdPct, limOrdNotional, limGrossPct, limMinCash]) {
      if (!lp.ok) blockers.push(lp.error);
    }

    const freshness = evaluateFreshness(input?.snapshotTimestamp, input?.nowMs, input?.fileNameDate);
    if (freshness.status !== "FRESH") {
      warnings.push(freshness.message);
    }

    if (blockers.length > 0) {
      return {
        status: "CANNOT_EVALUATE",
        verdictLabel: "CANNOT EVALUATE — FIX INPUTS",
        currency: currency || null,
        freshness,
        blockers,
        warnings,
        breaches: [],
        checksPassed: [],
        uncheckedLimits: [],
        metrics: null,
        csvResult,
      };
    }

    // Quantity and price each have 32 decimal places. Include another 32 for fractional
    // fee bps and four for the basis-point divisor. Never round or apply tolerances to limits.
    const bpsUnit = 10000n * UNIT;
    const cashUnit = UNIT * bpsUnit;
    const moneyNumber = (value) => Number(`${value}e-100`);
    const exceedsPercent = (amount, total, limit) => amount * 100n * UNIT > total * limit;
    const holdings = csvResult.holdings;
    const values = new Map(holdings.map((h) => [h.symbol, units(h.quantityText) * units(h.priceText) * bpsUnit]));
    const heldBefore = holdings.reduce((acc, h) => acc + values.get(h.symbol), 0n);
    const balance = units(cashParsed.text) * cashUnit;
    const before = balance + heldBefore;
    const cashBefore = cashParsed.value;
    const holdingsValBefore = moneyNumber(heldBefore);
    const equityBefore = moneyNumber(before);

    if (equityBefore <= 0) {
      return {
        status: "CANNOT_EVALUATE",
        verdictLabel: "CANNOT EVALUATE — ZERO EQUITY",
        currency,
        freshness,
        blockers: ["Total portfolio equity (cash + holdings) is 0 — cannot compute percentage exposure."],
        warnings,
        breaches: [],
        checksPassed: [],
        uncheckedLimits: [],
        metrics: null,
        csvResult,
      };
    }

    const existing = holdings.find((h) => h.symbol === symbol) || null;
    const symQtyBefore = existing ? existing.quantity : 0;
    const symValBefore = existing ? existing.market_value : 0;
    const symWeightBeforePct = (symValBefore / equityBefore) * 100;
    const grossBeforePct = (holdingsValBefore / equityBefore) * 100;

    const tradeQty = qtyParsed.value;
    const tradePrice = priceParsed.value;
    const requested = units(qtyParsed.text);
    const owned = existing ? units(existing.quantityText) : 0n;
    const product = requested * units(priceParsed.text);
    const notional = product * bpsUnit;
    const fee = product * units(feeBpsParsed.text || "0");
    const orderNotional = moneyNumber(notional);
    const estimatedFee = moneyNumber(fee);
    const orderPctEquity = (orderNotional / equityBefore) * 100;

    if (existing && Math.abs(tradePrice - existing.last_price) / existing.last_price > 0.0001) {
      const diffPct = ((tradePrice - existing.last_price) / existing.last_price) * 100;
      warnings.push(
        `Proposed price (${tradePrice}) differs from CSV LTP (${existing.last_price}) by ${formatPctSigned(diffPct)}. Existing shares remain valued at CSV LTP (no phantom re-marking).`
      );
    }

    // Long-only SELL bound: fail closed before fabricating short-sale proceeds or post-trade passes.
    if (side === "SELL" && requested > owned) {
      breaches.push({
        code: "EXCEEDS_HELD_QUANTITY",
        symbol,
        classification: "NEW_BREACH",
        label: "Long-Only Sell Bound",
        reason: `Proposed SELL of ${qtyParsed.text} ${symbol} exceeds held quantity (${existing?.quantityText || "0"}). Short selling is outside supported long-only cash equities; post-trade exposure and cash impact are omitted.`,
      });
      return {
        status: "BREACH",
        verdictLabel: "LIMIT BREACH DETECTED (INFORMATIONAL)",
        currency,
        freshness,
        blockers: [],
        warnings,
        breaches,
        checksPassed: [],
        uncheckedLimits,
        customLimitCount: 0,
        feeAssumption:
          feeBps > 0
            ? `Estimated fees/slippage set at ${feeBps} bps (post-trade cash impact omitted because SELL exceeds held quantity).`
            : `${feeBpsParsed.provided ? "Fees/slippage set to 0 bps" : "No fee/slippage estimate entered"} (post-trade cash impact omitted because SELL exceeds held quantity).`,
        metrics: null,
        csvResult,
      };
    }

    const buying = side === "BUY";
    const cashChange = (buying ? -notional : notional) - fee;
    const balanceAfter = balance + cashChange;
    const bookChange = buying ? notional : -requested * units(existing.priceText) * bpsUnit;
    const heldAfter = heldBefore + bookChange;
    const after = balanceAfter + heldAfter;
    const symbolAfter = (values.get(symbol) || 0n) + bookChange;
    const cashAfter = moneyNumber(balanceAfter);
    const cashDelta = moneyNumber(cashChange);
    const symQtyAfter = Number(`${buying ? owned + requested : owned - requested}e-32`);
    const symValAfter = moneyNumber(symbolAfter);
    const holdingsValAfter = moneyNumber(heldAfter);
    const equityAfter = moneyNumber(after);
    if (!buying) {
      checksPassed.push({
        code: "LONG_ONLY_SELL_OK",
        label: "Long-Only Sell Bound",
        detail: `Selling ${formatQty(tradeQty)} of ${formatQty(symQtyBefore)} held ${symbol} (${formatQty(symQtyAfter)} remaining).`,
      });
    }

    const equityAfterValid = after > 0n;
    const symWeightAfterPct = equityAfterValid ? (symValAfter / equityAfter) * 100 : NaN;
    const grossAfterPct = equityAfterValid ? (holdingsValAfter / equityAfter) * 100 : NaN;

    if (!equityAfterValid) {
      breaches.push({
        code: "NON_POSITIVE_POST_TRADE_EQUITY",
        classification: "NEW_BREACH",
        label: "Post-Trade Equity",
        reason: `Estimated post-trade equity (${formatCurrency(equityAfter, currency)}) is <= 0 — percentage exposure limits cannot pass.`,
      });
    }

    // Cash sufficiency for BUY
    if (side === "BUY") {
      if (balanceAfter < 0n) {
        const costText = formatExactMoney(-cashChange, currency);
        const cashText = formatExactMoney(balance, currency);
        const shortfallText = formatExactMoney(-balanceAfter, currency);
        breaches.push({
          code: "INSUFFICIENT_CASH",
          classification: "NEW_BREACH",
          label: "Available Cash (Long-Only)",
          reason: `Order + est. fees (${costText}) exceeds available cash (${cashText}) by ${shortfallText}. Margin/leverage is not supported in cash-equity preflight.`,
        });
      } else {
        checksPassed.push({
          code: "CASH_SUFFICIENT",
          label: "Available Cash (Long-Only)",
          detail: `Remaining cash after trade: ${formatExactMoney(balanceAfter, currency)}.`,
        });
      }
    }

    // Build post-trade holdings table first so all limit checks use the exact same
    // post-trade valuation and equity as the displayed concentration table.
    const afterHoldings = holdings.map((h) => {
      if (h.symbol !== symbol) {
        return {
          symbol: h.symbol,
          qtyBefore: h.quantity,
          qtyAfter: h.quantity,
          valBefore: h.market_value,
          valAfter: h.market_value,
          weightBeforePct: (h.market_value / equityBefore) * 100,
          weightAfterPct: equityAfterValid ? (h.market_value / equityAfter) * 100 : NaN,
        };
      }
      return {
        symbol: h.symbol,
        qtyBefore: h.quantity,
        qtyAfter: symQtyAfter,
        valBefore: h.market_value,
        valAfter: symValAfter,
        weightBeforePct: symWeightBeforePct,
        weightAfterPct: symWeightAfterPct,
      };
    });

    if (!existing && side === "BUY") {
      afterHoldings.push({
        symbol,
        qtyBefore: 0,
        qtyAfter: symQtyAfter,
        valBefore: 0,
        valAfter: symValAfter,
        weightBeforePct: 0,
        weightAfterPct: symWeightAfterPct,
      });
    }

    afterHoldings.sort((a, b) => (b.weightAfterPct || 0) - (a.weightAfterPct || 0));

    // Evaluate user-supplied limits
    let customLimitCount = 0;

    if (limPosPct.provided) {
      customLimitCount++;
      if (!equityAfterValid) {
        // Already breached NON_POSITIVE_POST_TRADE_EQUITY; do not emit a false pass.
      } else {
        const cap = limPosPct.value;
        const capUnits = units(limPosPct.text);
        const remainingHoldings = afterHoldings.filter((h) => h.qtyAfter > 0);
        const posBreaches = [];
        const curedHoldings = [];

        for (const h of afterHoldings) {
          const oldValue = values.get(h.symbol) || 0n;
          const newValue = h.symbol === symbol ? symbolAfter : oldValue;
          const wasOver = exceedsPercent(oldValue, before, capUnits);
          const isRemaining = h.qtyAfter > 0;
          const isOverAfter = isRemaining && exceedsPercent(newValue, after, capUnits);

          if (isOverAfter) {
            const delta = newValue * before - oldValue * after;
            const isTraded = h.symbol === symbol;
            const beforeStr = formatPct(h.weightBeforePct);
            const afterStr = formatBreachPct(h.weightAfterPct, cap);
            const capStr = formatPct(cap);
            let classification;
            let label;
            let reason;

            if (!wasOver) {
              classification = "NEW_BREACH";
              label = "Max Single-Position Weight (New)";
              reason = isTraded
                ? `New breach caused by proposed trade: ${h.symbol} rises from ${beforeStr} to ${afterStr} vs your ${capStr} cap.`
                : `New breach on non-traded holding ${h.symbol}: rises from ${beforeStr} to ${afterStr} vs your ${capStr} cap due to lower post-trade equity.`;
            } else if (delta > 0n) {
              classification = "WORSENED_BREACH";
              label = "Max Single-Position Weight (Worsened)";
              reason = isTraded
                ? `Pre-existing breach worsened by proposed trade: ${h.symbol} increases from ${beforeStr} to ${afterStr} vs your ${capStr} cap.`
                : `Pre-existing breach on non-traded holding ${h.symbol} worsened from ${beforeStr} to ${afterStr} vs your ${capStr} cap due to lower post-trade equity.`;
            } else if (delta < 0n) {
              classification = "PRE_EXISTING_IMPROVING";
              label = "Max Single-Position Weight (Pre-Existing · Improving)";
              reason = isTraded
                ? `Pre-existing breach — improving but still over cap: proposed SELL reduces ${h.symbol} from ${beforeStr} to ${afterStr}, still above your ${capStr} cap (not caused by this reducing trade).`
                : `Pre-existing breach on non-traded holding ${h.symbol} — improving from ${beforeStr} to ${afterStr} but still above your ${capStr} cap (not caused by this trade).`;
            } else {
              classification = "PRE_EXISTING_UNCHANGED";
              label = "Max Single-Position Weight (Pre-Existing)";
              reason = `Pre-existing breach on ${h.symbol}: remains at ${afterStr} (unchanged from ${beforeStr}) vs your ${capStr} cap — not caused by this trade.`;
            }

            posBreaches.push({
              code: "MAX_POSITION_WEIGHT",
              symbol: h.symbol,
              displayWeight: afterStr,
              classification,
              label,
              reason,
            });
          } else if (wasOver) {
            const exitNote = !isRemaining
              ? `${h.symbol} (full exit: ${formatPct(h.weightBeforePct)} → 0.00%)`
              : `${h.symbol} (${formatPct(h.weightBeforePct)} → ${formatPct(h.weightAfterPct)})`;
            curedHoldings.push({ symbol: h.symbol, fullExit: !isRemaining, summary: exitNote });
          }
        }

        if (posBreaches.length > 0) {
          for (const breach of posBreaches) breaches.push(breach);
          if (curedHoldings.length > 0) {
            checksPassed.push({
              code: "MAX_POSITION_WEIGHT_CURED",
              label: "Max Single-Position Weight (Cured)",
              detail: `Cured pre-existing breach on ${curedHoldings.map((c) => c.summary).join(", ")}, but ${posBreaches.length} other holding${posBreaches.length === 1 ? "" : "s"} remain above ${formatPct(cap)}.`,
            });
          }
        } else {
          const topRem = remainingHoldings[0] || null;
          const largestText = topRem
            ? `largest remaining: ${topRem.symbol} ${formatPct(topRem.weightAfterPct)}`
            : "0 remaining holdings";
          const curedText =
            curedHoldings.length > 0
              ? ` — cured pre-existing breach on ${curedHoldings.map((c) => c.summary).join(", ")}`
              : "";
          checksPassed.push({
            code: "MAX_POSITION_WEIGHT",
            label: "Max Single-Position Weight",
            detail: `All ${remainingHoldings.length} remaining post-trade holding${remainingHoldings.length === 1 ? "" : "s"} <= ${formatPct(cap)} cap (${largestText})${curedText}.`,
          });
        }
      }
    } else {
      uncheckedLimits.push("Max single-position weight (%)");
    }

    if (limOrdPct.provided) {
      customLimitCount++;
      if (exceedsPercent(notional, before, units(limOrdPct.text))) {
        breaches.push({
          code: "MAX_ORDER_PCT_EQUITY",
          classification: "NEW_BREACH",
          label: "Max Single-Order % of Equity",
          reason: `Order notional is ${formatBreachPct(orderPctEquity, limOrdPct.value)} of pre-trade equity vs your ${formatPct(limOrdPct.value)} limit.`,
        });
      } else {
        checksPassed.push({
          code: "MAX_ORDER_PCT_EQUITY",
          label: "Max Single-Order % of Equity",
          detail: `Order notional ${formatPct(orderPctEquity)} <= ${formatPct(limOrdPct.value)} limit.`,
        });
      }
    } else {
      uncheckedLimits.push("Max single-order % of equity");
    }

    if (limOrdNotional.provided) {
      customLimitCount++;
      if (notional > units(limOrdNotional.text) * cashUnit) {
        const excess = moneyNumber(notional - units(limOrdNotional.text) * cashUnit);
        breaches.push({
          code: "MAX_ORDER_NOTIONAL",
          classification: "NEW_BREACH",
          label: "Max Single-Order Notional",
          reason: `Order notional (${formatBreachAmount(orderNotional, limOrdNotional.value, currency)}) exceeds your ${formatCashAmount(limOrdNotional.value, currency)} cap by ${formatCashAmount(excess, currency)}.`,
        });
      } else {
        checksPassed.push({
          code: "MAX_ORDER_NOTIONAL",
          label: "Max Single-Order Notional",
          detail: `Order notional ${formatCurrency(orderNotional, currency)} <= ${formatCurrency(limOrdNotional.value, currency)} cap.`,
        });
      }
    } else {
      uncheckedLimits.push("Max single-order notional");
    }

    if (limGrossPct.provided) {
      customLimitCount++;
      if (!equityAfterValid) {
        // Already breached NON_POSITIVE_POST_TRADE_EQUITY; do not emit a false pass.
      } else {
        const cap = limGrossPct.value;
        const capUnits = units(limGrossPct.text);
        const wasOver = exceedsPercent(heldBefore, before, capUnits);
        const isOverAfter = exceedsPercent(heldAfter, after, capUnits);
        if (isOverAfter) {
          const delta = heldAfter * before - heldBefore * after;
          const beforeStr = formatPct(grossBeforePct);
          const afterStr = formatBreachPct(grossAfterPct, cap);
          const capStr = formatPct(cap);
          let classification;
          let label;
          let reason;
          if (!wasOver) {
            classification = "NEW_BREACH";
            label = "Max Total Equity Invested (New)";
            reason = `New breach caused by proposed trade: invested exposure rises from ${beforeStr} to ${afterStr} vs your ${capStr} limit.`;
          } else if (delta > 0n) {
            classification = "WORSENED_BREACH";
            label = "Max Total Equity Invested (Worsened)";
            reason = `Pre-existing breach worsened by proposed trade: invested exposure increases from ${beforeStr} to ${afterStr} vs your ${capStr} limit.`;
          } else if (delta < 0n) {
            classification = "PRE_EXISTING_IMPROVING";
            label = "Max Total Equity Invested (Pre-Existing · Improving)";
            reason = `Pre-existing breach — improving but still over cap: invested exposure falls from ${beforeStr} to ${afterStr}, still above your ${capStr} limit (not caused by this reducing trade).`;
          } else {
            classification = "PRE_EXISTING_UNCHANGED";
            label = "Max Total Equity Invested (Pre-Existing)";
            reason = `Pre-existing breach: invested exposure remains at ${afterStr} vs your ${capStr} limit — not caused by this trade.`;
          }
          breaches.push({ code: "MAX_GROSS_EXPOSURE", classification, label, reason });
        } else {
          const curedNote = wasOver ? ` — cured pre-existing breach (${formatPct(grossBeforePct)} → ${formatPct(grossAfterPct)})` : "";
          checksPassed.push({
            code: "MAX_GROSS_EXPOSURE",
            label: "Max Total Equity Invested",
            detail: `Post-trade invested exposure ${formatPct(grossAfterPct)} <= ${formatPct(cap)} limit${curedNote}.`,
          });
        }
      }
    } else {
      uncheckedLimits.push("Max total equity invested (%)");
    }

    if (limMinCash.provided) {
      customLimitCount++;
      const reserve = units(limMinCash.text) * cashUnit;
      const wasBelow = balance < reserve;
      const isBelowAfter = balanceAfter < reserve;
      const beforeStr = formatExactMoney(balance, currency);
      const afterStr = formatExactMoney(balanceAfter, currency);
      const minStr = formatExactMoney(reserve, currency);
      if (isBelowAfter) {
        let classification;
        let label;
        let reason;
        if (!wasBelow) {
          classification = "NEW_BREACH";
          label = "Min Cash Reserve (New)";
          reason = `New breach caused by proposed trade: cash drops from ${beforeStr} to ${afterStr}, below your ${minStr} reserve.`;
        } else if (cashChange < 0n) {
          classification = "WORSENED_BREACH";
          label = "Min Cash Reserve (Worsened)";
          reason = `Pre-existing breach worsened by proposed trade: cash falls further from ${beforeStr} to ${afterStr} vs your ${minStr} reserve.`;
        } else if (cashChange > 0n) {
          classification = "PRE_EXISTING_IMPROVING";
          label = "Min Cash Reserve (Pre-Existing · Improving)";
          reason = `Pre-existing breach — improving but still below reserve: cash rises from ${beforeStr} to ${afterStr}, still below your ${minStr} reserve (not caused by this reducing trade).`;
        } else {
          classification = "PRE_EXISTING_UNCHANGED";
          label = "Min Cash Reserve (Pre-Existing)";
          reason = `Pre-existing breach: cash remains at ${afterStr}, below your ${minStr} reserve — not caused by this trade.`;
        }
        if (afterStr === minStr) reason += ` Exact shortfall: ${formatExactMoney(reserve - balanceAfter, currency)}.`;
        breaches.push({ code: "MIN_CASH_RESERVE", classification, label, reason });
      } else {
        const curedNote = wasBelow ? ` — cured pre-existing shortfall (${beforeStr} → ${afterStr})` : "";
        checksPassed.push({
          code: "MIN_CASH_RESERVE",
          label: "Min Cash Reserve",
          detail: `Post-trade cash ${afterStr} >= ${minStr} reserve${curedNote}.`,
        });
      }
    } else {
      uncheckedLimits.push("Min cash reserve");
    }

    let status;
    let verdictLabel;
    if (breaches.length > 0) {
      status = "BREACH";
      verdictLabel = "LIMIT BREACH DETECTED (INFORMATIONAL)";
    } else if (customLimitCount === 0) {
      status = "NO_LIMITS_SET";
      verdictLabel = "EXPOSURE COMPUTED — NO CUSTOM LIMITS SET (INFORMATIONAL)";
    } else {
      status = "WITHIN_LIMITS";
      verdictLabel =
        freshness.status === "DATE_CONFLICT"
          ? "WITHIN USER LIMITS — SNAPSHOT DATES CONFLICT (INFORMATIONAL)"
          : freshness.status === "STALE"
            ? "WITHIN USER LIMITS — STALE SNAPSHOT (INFORMATIONAL)"
            : "WITHIN USER LIMITS (INFORMATIONAL)";
    }

    const feeAssumption =
      feeBps > 0
        ? `Estimated fees/slippage applied at ${feeBps} bps (${formatBreachAmount(estimatedFee, 0, currency)}). Actual brokerage, STT/stamp duty, exchange/SEBI/SEC charges, and market impact may differ.`
        : `${feeBpsParsed.provided ? "Fees/slippage set to 0 bps" : "No fee/slippage estimate entered"} — brokerage, STT/stamp duty, exchange/SEBI/SEC fees, taxes, and bid-ask slippage are NOT deducted.`;

    return {
      status,
      verdictLabel,
      currency,
      freshness,
      blockers: [],
      warnings,
      breaches,
      checksPassed,
      uncheckedLimits,
      customLimitCount,
      feeAssumption,
      metrics: {
        symbol,
        side,
        tradeQty,
        tradePrice,
        orderNotional,
        feeBps,
        estimatedFee,
        orderPctEquity,
        cashBefore,
        cashDelta,
        cashAfter,
        holdingsValBefore,
        holdingsValAfter,
        equityBefore,
        equityAfter,
        grossBeforePct,
        grossAfterPct,
        symQtyBefore,
        symQtyAfter,
        symValBefore,
        symValAfter,
        symWeightBeforePct,
        symWeightAfterPct,
        topPositionAfter: afterHoldings[0] || null,
        afterHoldings,
        // Exact display strings from the BigInt ledger; Number fields above are approximate for large amounts.
        exact: {
          cashBefore: formatExactMoney(balance, currency),
          cashAfter: formatExactMoney(balanceAfter, currency),
          cashDelta: formatExactMoney(cashChange, currency, true),
          holdingsBefore: formatExactMoney(heldBefore, currency),
          holdingsAfter: formatExactMoney(heldAfter, currency),
          holdingsDelta: formatExactMoney(bookChange, currency, true),
          equityBefore: formatExactMoney(before, currency),
          equityAfter: formatExactMoney(after, currency),
          equityDelta: formatExactMoney(after - before, currency, true),
          symbolBefore: formatExactMoney(values.get(symbol) || 0n, currency),
          symbolAfter: formatExactMoney(symbolAfter, currency),
          symbolDelta: formatExactMoney(bookChange, currency, true),
        },
      },
      csvResult,
    };
  }

  function formatCurrency(value, currencyCode, decimals = 2) {
    const r = roundDecimalHalfAway(value, decimals);
    if (!Number.isFinite(r)) return "--";
    const safe = Object.is(r, -0) ? 0 : r;
    const meta = CURRENCIES[currencyCode] || CURRENCIES.USD;
    const absStr = Math.abs(safe).toLocaleString(meta.locale, {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
    return (safe < 0 ? "-" : "") + meta.symbol + absStr;
  }

  const api = {
    CURRENCIES,
    normalizeEquitySymbol,
    parseHoldingsCsv,
    parseOptionalNumber,
    parseRiskGoal,
    draftOnDevice,
    onDeviceAvailability,
    setupOnDevice,
    agentPolicy,
    assessProposal,
    evaluatePreflight,
    evaluateFreshness,
    formatCurrency,
    formatCashAmount,
    formatBreachAmount,
    formatBreachPct,
    formatPct,
    formatPctSigned,
    formatFixed,
    formatQty,
    roundDecimalHalfAway,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.TradeGatePreflight = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
