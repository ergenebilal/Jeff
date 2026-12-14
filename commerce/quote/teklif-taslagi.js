/**
 * Onaylı bir teklif talebinden, hiçbir kanaldan gönderilmemiş, Türkçe ve kişisel veri içermeyen
 * taslak üretir. Aynı girdi aynı taslak kimliğini ve aynı metni üretir (idempotent).
 */
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
// @ts-ignore -- Açık .ts uzantısı node --experimental-strip-types için gerekli.
import { asRecord, assertDecimalFormat, formatMoney, formatScaledTrimmed, MaliyetError, MONEY_SCALE, mulDivRound, parseCurrency, parseDecimal, parseMoney, QUANTITY_SCALE, requireString, sumIntegers, TIME_SCALE } from "./maliyet.js";
// @ts-ignore -- Açık .ts uzantısı node --experimental-strip-types için gerekli.
import { contributionMinor, hourlyMinor, summarizeRealized } from "./katki.js";
const REQUEST_KEYS = [
    "requestId",
    "customerLabel",
    "currency",
    "decimalFormat",
    "approval",
    "scope",
    "exclusions",
    "unknowns",
    "questions",
    "risks",
    "items",
    "realized",
];
const ITEM_KEYS = [
    "id",
    "description",
    "quantity",
    "unit",
    "timeHours",
    "unitCost",
    "authorizedPrice",
];
const PII_PATTERNS = [
    { label: "e-posta", pattern: /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/ },
    { label: "IBAN", pattern: /\bTR\d{24}\b/i },
    {
        label: "telefon",
        pattern: /(?:\+?90[\s.-]?)?0?5\d{2}[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}\b/,
    },
];
export function buildDraft(raw) {
    const request = parseQuoteRequest(raw);
    const lines = request.items.map((item, index) => buildLine(item, index, request.decimalFormat, request.currency));
    const totalTimeMilli = sumIntegers(lines.map((line) => line.timeMilliHours), "totals.timeHours");
    const costMinor = sumIfComplete(lines.map((line) => line.lineCostMinor), "totals.cost");
    const authorizedMinor = sumIfComplete(lines.map((line) => line.authorizedMinor), "totals.authorizedPrice");
    const expectedMinor = costMinor !== null && authorizedMinor !== null
        ? contributionMinor(authorizedMinor, costMinor, "totals.expectedContribution")
        : null;
    const expectedHourlyMinor = expectedMinor !== null
        ? hourlyMinor(expectedMinor, totalTimeMilli, "totals.expectedHourly")
        : null;
    const realized = summarizeRealized(request.realized, request.decimalFormat, request.currency, "realized");
    const realizedHourlyMinor = realized.netMinor !== null
        ? hourlyMinor(realized.netMinor, totalTimeMilli, "totals.realizedHourly")
        : null;
    const reviewReasons = [];
    for (const line of lines) {
        for (const issue of line.issues) {
            reviewReasons.push(`${line.id}: ${issue}`);
        }
    }
    if (costMinor === null) {
        reviewReasons.push("Toplam maliyet, eksik veya uyumsuz kalemler nedeniyle hesaplanamadı.");
    }
    if (authorizedMinor === null) {
        reviewReasons.push("Toplam yetkili fiyat, eksik kalemler nedeniyle hesaplanamadı.");
    }
    if (expectedMinor !== null && expectedMinor < 0) {
        reviewReasons.push("Toplam beklenen katkı negatif.");
    }
    for (const issue of realized.issues) {
        reviewReasons.push(`Gerçekleşen nakit: ${issue}`);
    }
    const uniqueReviewReasons = [...new Set(reviewReasons)];
    const draftId = makeDraftId(request);
    const totals = {
        timeMilliHours: totalTimeMilli,
        timeHours: formatScaledTrimmed(totalTimeMilli, TIME_SCALE),
        costMinor,
        cost: moneyText(costMinor, request.currency),
        authorizedMinor,
        authorized: moneyText(authorizedMinor, request.currency),
        expectedContributionMinor: expectedMinor,
        expectedContribution: moneyText(expectedMinor, request.currency),
        expectedHourlyMinor,
        expectedHourly: hourlyText(expectedHourlyMinor, request.currency),
        realizedMinor: realized.netMinor,
        realized: moneyText(realized.netMinor, request.currency),
        realizedHourlyMinor,
        realizedHourly: hourlyText(realizedHourlyMinor, request.currency),
    };
    return {
        draftId,
        requestId: request.requestId,
        customerLabel: request.customerLabel,
        currency: request.currency,
        status: "TASLAK_GONDERILMEDI",
        approvalReference: request.approvalReference,
        scope: request.scope,
        exclusions: request.exclusions,
        unknowns: request.unknowns,
        questions: request.questions,
        risks: request.risks,
        lines,
        totals,
        realized,
        reviewRequired: uniqueReviewReasons.length > 0,
        reviewReasons: uniqueReviewReasons,
    };
}
function buildLine(item, index, format, currency) {
    const path = `items[${index}]`;
    const quantityMilli = parseDecimal(item.quantity, format, QUANTITY_SCALE, `${path}.quantity`);
    if (quantityMilli <= 0) {
        throw new MaliyetError("QUANTITY", `${path}.quantity`, "Miktar sıfırdan büyük olmalı.");
    }
    const timeMilliHours = parseDecimal(item.timeHours, format, TIME_SCALE, `${path}.timeHours`);
    if (timeMilliHours < 0) {
        throw new MaliyetError("NEGATIVE", `${path}.timeHours`, "Süre negatif olamaz.");
    }
    const issues = [];
    let unitCostMinor = null;
    let lineCostMinor = null;
    if (item.unitCost === undefined || item.unitCost === null) {
        issues.push("Birim maliyet eksik; kalem maliyeti hesaplanamadı.");
    }
    else {
        const unitCost = parseMoney(item.unitCost, format, `${path}.unitCost`);
        if (unitCost.minor < 0) {
            throw new MaliyetError("NEGATIVE", `${path}.unitCost.amount`, "Birim maliyet negatif olamaz.");
        }
        if (unitCost.currency !== currency) {
            issues.push(`Birim maliyet para birimi ${unitCost.currency}, teklif para birimi ${currency}; maliyet sıfır sayılmadı.`);
        }
        else {
            unitCostMinor = unitCost.minor;
            lineCostMinor = mulDivRound(unitCost.minor, quantityMilli, 10 ** QUANTITY_SCALE, `${path}.lineCost`);
        }
    }
    let authorizedMinor = null;
    if (item.authorizedPrice === undefined || item.authorizedPrice === null) {
        issues.push("Yetkili fiyat girilmedi; beklenen katkı hesaplanamadı.");
    }
    else {
        const authorized = parseMoney(item.authorizedPrice, format, `${path}.authorizedPrice`);
        if (authorized.minor < 0) {
            throw new MaliyetError("NEGATIVE", `${path}.authorizedPrice.amount`, "Yetkili fiyat negatif olamaz.");
        }
        if (authorized.currency !== currency) {
            issues.push(`Yetkili fiyat para birimi ${authorized.currency}, teklif para birimi ${currency}; fiyat sıfır sayılmadı.`);
        }
        else {
            authorizedMinor = authorized.minor;
        }
    }
    const expectedMinor = authorizedMinor !== null && lineCostMinor !== null
        ? contributionMinor(authorizedMinor, lineCostMinor, `${path}.expectedContribution`)
        : null;
    if (expectedMinor !== null && expectedMinor < 0) {
        issues.push("Beklenen katkı negatif.");
    }
    if (expectedMinor !== null && timeMilliHours === 0) {
        issues.push("Süre sıfır; saatlik katkı hesaplanamadı.");
    }
    const expectedHourlyMinor = expectedMinor !== null
        ? hourlyMinor(expectedMinor, timeMilliHours, `${path}.expectedHourly`)
        : null;
    const unitCostMoney = unitCostMinor === null ? null : { currency, minor: unitCostMinor, scale: MONEY_SCALE };
    return {
        id: item.id,
        description: item.description,
        unit: item.unit,
        quantityMilli,
        quantity: formatScaledTrimmed(quantityMilli, QUANTITY_SCALE),
        timeMilliHours,
        timeHours: formatScaledTrimmed(timeMilliHours, TIME_SCALE),
        unitCostMinor,
        unitCost: unitCostMoney === null ? null : formatMoney(unitCostMoney),
        lineCostMinor,
        lineCost: moneyText(lineCostMinor, currency),
        authorizedMinor,
        authorizedPrice: moneyText(authorizedMinor, currency),
        expectedContributionMinor: expectedMinor,
        expectedContribution: moneyText(expectedMinor, currency),
        expectedHourlyMinor,
        expectedHourly: hourlyText(expectedHourlyMinor, currency),
        issues,
    };
}
function parseQuoteRequest(raw) {
    const record = asRecord(raw, "talep");
    rejectUnknownKeys(record, REQUEST_KEYS, "talep");
    const requestId = requireString(record.requestId, "requestId", 64);
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(requestId)) {
        throw new MaliyetError("INPUT", "requestId", "Talep kimliği harf/rakam ile başlamalı; yalnızca harf, rakam, nokta, alt çizgi ve tire içermelidir.");
    }
    const customerLabel = requireString(record.customerLabel, "customerLabel", 120);
    assertNoPii(customerLabel, "customerLabel");
    const currency = parseCurrency(record.currency, "currency");
    const decimalFormat = assertDecimalFormat(record.decimalFormat, "decimalFormat");
    const approval = asRecord(record.approval, "approval");
    rejectUnknownKeys(approval, ["approved", "reference"], "approval");
    if (approval.approved !== true) {
        throw new MaliyetError("APPROVAL", "approval.approved", "Yalnızca onaylı talepler işlenir; onay bayrağı true olmalı.");
    }
    const approvalReference = requireString(approval.reference, "approval.reference", 80);
    if (!/^[A-Za-z0-9._-]+$/.test(approvalReference)) {
        throw new MaliyetError("INPUT", "approval.reference", "Onay referansı yalnızca harf, rakam, nokta, alt çizgi ve tire içermelidir.");
    }
    assertNoPii(approvalReference, "approval.reference");
    if (!Array.isArray(record.items) || record.items.length === 0) {
        throw new MaliyetError("INPUT", "items", "En az bir kalem gerekli.");
    }
    const items = record.items.map((item, index) => parseItem(item, index));
    return {
        requestId,
        customerLabel,
        currency,
        decimalFormat,
        approvalReference,
        scope: stringList(record.scope, "scope"),
        exclusions: stringList(record.exclusions, "exclusions"),
        unknowns: stringList(record.unknowns, "unknowns"),
        questions: stringList(record.questions, "questions"),
        risks: stringList(record.risks, "risks"),
        items,
        realized: record.realized,
    };
}
function parseItem(raw, index) {
    const path = `items[${index}]`;
    const record = asRecord(raw, path);
    rejectUnknownKeys(record, ITEM_KEYS, path);
    const id = requireString(record.id, `${path}.id`, 64);
    if (!/^[A-Za-z0-9._-]+$/.test(id)) {
        throw new MaliyetError("INPUT", `${path}.id`, "Kalem kimliği yalnızca harf, rakam, nokta, alt çizgi ve tire içermelidir.");
    }
    const description = requireString(record.description, `${path}.description`, 500);
    assertNoPii(description, `${path}.description`);
    return {
        id,
        description,
        quantity: requireString(record.quantity, `${path}.quantity`, 32),
        unit: requireString(record.unit, `${path}.unit`, 32),
        timeHours: requireString(record.timeHours, `${path}.timeHours`, 32),
        unitCost: record.unitCost,
        authorizedPrice: record.authorizedPrice,
    };
}
function stringList(value, path) {
    if (value === undefined) {
        return [];
    }
    if (!Array.isArray(value)) {
        throw new MaliyetError("INPUT", path, "Metin listesi bekleniyor.");
    }
    return value.map((entry, index) => {
        const entryPath = `${path}[${index}]`;
        const text = requireString(entry, entryPath, 500);
        assertNoPii(text, entryPath);
        return text;
    });
}
function assertNoPii(text, path) {
    for (const check of PII_PATTERNS) {
        if (check.pattern.test(text)) {
            throw new MaliyetError("PII", path, `Kişisel veri benzeri içerik (${check.label}) kabul edilmez; yalnızca sentetik etiket kullanın.`);
        }
    }
}
export function draftFileName(draft) {
    return `${draft.draftId}.md`;
}
export function draftToMarkdown(draft) {
    const lines = [];
    lines.push(`# Teklif Taslağı — ${draft.requestId}`, "");
    lines.push("**Durum:** TASLAK — GÖNDERİLMEDİ (yalnızca yerel dosya)");
    lines.push(`**Müşteri:** ${draft.customerLabel}`);
    lines.push(`**Para birimi:** ${draft.currency}`);
    lines.push(`**Onay referansı:** ${draft.approvalReference}`);
    lines.push(`**Taslak kimliği:** ${draft.draftId}`);
    lines.push("");
    lines.push(...listSection("Kapsam", draft.scope));
    lines.push(...listSection("Kapsam Dışı", draft.exclusions));
    lines.push(...listSection("Bilinmeyenler", draft.unknowns));
    lines.push(...listSection("Sorular", draft.questions));
    lines.push("## Kalemler", "");
    lines.push("| Kalem | Açıklama | Miktar | Süre | Birim maliyet | Kalem maliyeti | Yetkili fiyat | Beklenen katkı | Saatlik |");
    lines.push("|---|---|---:|---:|---:|---:|---:|---:|---:|");
    for (const line of draft.lines) {
        lines.push(`| ${cell(line.id)} | ${cell(line.description)} | ${cell(`${line.quantity} ${line.unit}`)} | ${cell(`${line.timeHours} saat`)} | ${cell(line.unitCost ?? "—")} | ${cell(line.lineCost ?? "Hesaplanamaz")} | ${cell(line.authorizedPrice ?? "Girilmedi")} | ${cell(line.expectedContribution ?? "Hesaplanamaz")} | ${cell(line.expectedHourly ?? "—")} |`);
    }
    lines.push("");
    lines.push("## Toplamlar", "");
    lines.push(`- Toplam süre: ${draft.totals.timeHours} saat`);
    lines.push(`- Toplam maliyet: ${draft.totals.cost ?? "Hesaplanamaz (eksik veya uyumsuz maliyet)"}`);
    lines.push(`- Toplam yetkili fiyat: ${draft.totals.authorized ?? "Hesaplanamaz (eksik yetkili fiyat)"}`);
    lines.push(`- Beklenen katkı: ${draft.totals.expectedContribution ?? "Hesaplanamaz (eksik veri)"}`);
    lines.push(`- Beklenen saatlik katkı: ${draft.totals.expectedHourly ?? "Hesaplanamaz (eksik veri veya sıfır süre)"}`);
    lines.push("");
    lines.push("## Gerçekleşen Nakit (Beklenen Katkıdan Ayrı)", "");
    if (!draft.realized.present) {
        lines.push("Gerçekleşen nakit verisi girilmedi; sıfır varsayılmadı.", "");
    }
    else {
        lines.push(`- Tahsilat: ${moneyOrDash(draft.realized.paymentsMinor, draft.currency)}`);
        lines.push(`- İadeler: ${moneyOrDash(draft.realized.refundsMinor, draft.currency)}`);
        lines.push(`- Doğrudan maliyetler: ${moneyOrDash(draft.realized.directCostsMinor, draft.currency)}`);
        lines.push(`- Net nakit (tahsilat - iadeler - doğrudan maliyetler): ${draft.totals.realized ?? "Hesaplanamaz (uyumsuz veri)"}`);
        lines.push(`- Gerçekleşen saatlik: ${draft.totals.realizedHourly ?? "Hesaplanamaz (eksik veri veya sıfır süre)"}`);
        if (draft.realized.issues.length > 0) {
            lines.push("");
            lines.push("Gerçekleşen nakit uyarıları:");
            for (const issue of draft.realized.issues) {
                lines.push(`- ${issue}`);
            }
        }
        lines.push("");
    }
    lines.push(...listSection("Riskler", draft.risks));
    lines.push(...listSection("İnceleme Notları", draft.reviewReasons, "İnceleme gerekmiyor."));
    lines.push("_Bu taslak hiçbir kanaldan gönderilmemiştir._", "");
    return lines.join("\n");
}
function listSection(title, items, emptyText = "Belirtilmedi.") {
    const output = [`## ${title}`, ""];
    if (items.length === 0) {
        output.push(`- ${emptyText}`);
    }
    else {
        for (const item of items) {
            output.push(`- ${item}`);
        }
    }
    output.push("");
    return output;
}
function cell(value) {
    return value.replace(/\|/g, "\\|").replace(/\s+/g, " ").trim();
}
function moneyText(minor, currency) {
    return minor === null ? null : formatMoney({ currency, minor, scale: MONEY_SCALE });
}
function moneyOrDash(minor, currency) {
    return moneyText(minor, currency) ?? "—";
}
function hourlyText(minor, currency) {
    const money = moneyText(minor, currency);
    return money === null ? null : `${money}/saat`;
}
function sumIfComplete(values, path) {
    if (values.some((value) => value === null)) {
        return null;
    }
    return sumIntegers(values, path);
}
function makeDraftId(request) {
    const canonical = {
        engine: "teklif-taslagi/1",
        requestId: request.requestId,
        customerLabel: request.customerLabel,
        currency: request.currency,
        decimalFormat: request.decimalFormat,
        approvalReference: request.approvalReference,
        scope: request.scope,
        exclusions: request.exclusions,
        unknowns: request.unknowns,
        questions: request.questions,
        risks: request.risks,
        items: request.items.map((item) => ({
            id: item.id,
            description: item.description,
            quantity: item.quantity,
            unit: item.unit,
            timeHours: item.timeHours,
            unitCost: item.unitCost ?? null,
            authorizedPrice: item.authorizedPrice ?? null,
        })),
        realized: request.realized ?? null,
    };
    const hash = createHash("sha256").update(stableStringify(canonical)).digest("hex");
    return `TASLAK-${request.requestId}-${hash.slice(0, 12)}`;
}
function stableStringify(value) {
    if (value === null || typeof value === "boolean" || typeof value === "string") {
        return JSON.stringify(value) ?? "null";
    }
    if (typeof value === "number") {
        if (!Number.isFinite(value)) {
            throw new MaliyetError("INPUT", "value", "Sonlu olmayan sayı JSON'a yazılamaz.");
        }
        return JSON.stringify(value) ?? "null";
    }
    if (Array.isArray(value)) {
        return `[${value.map((entry) => stableStringify(entry)).join(",")}]`;
    }
    if (typeof value === "object") {
        const record = value;
        const keys = Object.keys(record)
            .filter((key) => record[key] !== undefined)
            .sort();
        const parts = keys.map((key) => `${JSON.stringify(key)}:${stableStringify(record[key])}`);
        return `{${parts.join(",")}}`;
    }
    throw new MaliyetError("INPUT", "value", "JSON'a yazılamayan değer.");
}
function rejectUnknownKeys(record, allowed, path) {
    const allowedSet = new Set(allowed);
    for (const key of Object.keys(record)) {
        if (!allowedSet.has(key)) {
            throw new MaliyetError("INPUT", `${path}.${key}`, "Bilinmeyen alan.");
        }
    }
}
function printUsage() {
    console.log("Kullanım: node src/teklif-taslagi.ts --input <onayli-talep.json> --out <dizin> [nightly]");
    console.log("Yalnızca approval.approved === true olan JSON talepleri okunur; gönderim yapılmaz.");
}
function main(argv) {
    let input;
    let out;
    let nightly = false;
    for (let index = 0; index < argv.length; index += 1) {
        const argument = argv[index];
        if (argument === "--input") {
            input = argv[index + 1];
            index += 1;
        }
        else if (argument === "--out") {
            out = argv[index + 1];
            index += 1;
        }
        else if (argument === "nightly") {
            nightly = true;
        }
        else if (argument === "--help" || argument === "-h") {
            printUsage();
            return 0;
        }
        else {
            console.error(`Bilinmeyen argüman: ${argument ?? ""}`);
            printUsage();
            return 2;
        }
    }
    if (input === undefined || input.length === 0 || out === undefined || out.length === 0) {
        console.error("--input ve --out zorunludur.");
        printUsage();
        return 2;
    }
    try {
        const inputPath = resolve(input);
        const stats = statSync(inputPath);
        if (!stats.isFile()) {
            throw new MaliyetError("INPUT", "input", "Girdi bir dosya olmalı.");
        }
        if (stats.size > 5_000_000) {
            throw new MaliyetError("INPUT", "input", "Girdi dosyası 5 MB sınırını aşıyor.");
        }
        let parsed;
        try {
            parsed = JSON.parse(readFileSync(inputPath, "utf8"));
        }
        catch {
            throw new MaliyetError("INPUT", "input", "Girdi geçerli JSON değil.");
        }
        const draft = buildDraft(parsed);
        const content = draftToMarkdown(draft);
        const outputDirectory = resolve(out);
        mkdirSync(outputDirectory, { recursive: true });
        const filePath = join(outputDirectory, draftFileName(draft));
        if (existsSync(filePath)) {
            const existing = readFileSync(filePath, "utf8");
            if (existing !== content) {
                throw new MaliyetError("CONFLICT", "out", `Aynı taslak kimliğiyle farklı içerik zaten var: ${filePath}`);
            }
            console.log(`Değişiklik yok: ${filePath}`);
        }
        else {
            try {
                writeFileSync(filePath, content, { encoding: "utf8", mode: 0o600, flag: "wx" });
            }
            catch (error) {
                const code = errorCode(error);
                if (code !== "EEXIST") {
                    throw error;
                }
                if (readFileSync(filePath, "utf8") !== content) {
                    throw new MaliyetError("CONFLICT", "out", `Aynı taslak kimliğiyle farklı içerik zaten var: ${filePath}`);
                }
            }
            console.log(`Taslak yazıldı: ${filePath}`);
        }
        console.log(nightly
            ? "Gece çalışması tamamlandı; gönderim yapılmadı."
            : "Gönderim yapılmadı; yalnızca yerel taslak.");
        return 0;
    }
    catch (error) {
        if (error instanceof MaliyetError) {
            const known = error;
            console.error(`Hata [${known.code}]: ${known.message}`);
            return 3;
        }
        const message = error instanceof Error ? error.message : String(error);
        console.error(`Beklenmeyen hata: ${message}`);
        return 1;
    }
}
function errorCode(error) {
    if (typeof error === "object" && error !== null && "code" in error) {
        const code = error.code;
        return typeof code === "string" ? code : undefined;
    }
    return undefined;
}
const entryPoint = process.argv[1];
if (entryPoint !== undefined) {
    let isEntry = false;
    try {
        isEntry = import.meta.url === pathToFileURL(entryPoint).href;
    }
    catch {
        isEntry = false;
    }
    if (isEntry) {
        process.exitCode = main(process.argv.slice(2));
    }
}
