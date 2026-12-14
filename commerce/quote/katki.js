/**
 * Beklenen katkı ile gerçekleşen nakit ayrı hesaplanır.
 * Gerçekleşen nakit = tahsilat - iadeler - doğrudan maliyetler.
 * Eksik veya uyumsuz veri sıfır kabul edilmez; sonuç null döner.
 */
// @ts-ignore -- Açık .ts uzantısı node --experimental-strip-types için gerekli.
import { fromBigInt, MaliyetError, mulDivRound, parseMoney, subtractSafe } from "./maliyet.js";
const REALIZED_KEYS = ["payments", "refunds", "directCosts"];
export function contributionMinor(authorizedMinor, costMinor, path) {
    return subtractSafe(authorizedMinor, costMinor, path);
}
/** Saatlik tutar; süre sıfır veya tutar bilinmiyorsa null. */
export function hourlyMinor(amountMinor, hoursMilli, path) {
    if (amountMinor === null || hoursMilli <= 0) {
        return null;
    }
    return mulDivRound(amountMinor, 1000, hoursMilli, path);
}
export function summarizeRealized(raw, format, currency, path = "realized") {
    if (raw === undefined || raw === null) {
        return {
            present: false,
            paymentsMinor: null,
            refundsMinor: null,
            directCostsMinor: null,
            netMinor: null,
            issues: [],
        };
    }
    const record = typeof raw === "object" ? raw : null;
    if (record === null || Array.isArray(record)) {
        throw new MaliyetError("INPUT", path, "Gerçekleşen nakit nesnesi bekleniyor.");
    }
    for (const key of Object.keys(record)) {
        if (!REALIZED_KEYS.includes(key)) {
            throw new MaliyetError("INPUT", `${path}.${key}`, "Bilinmeyen alan.");
        }
    }
    const issues = [];
    const paymentsMinor = sumEntries(record.payments, `${path}.payments`, format, currency, issues);
    const refundsMinor = sumEntries(record.refunds, `${path}.refunds`, format, currency, issues);
    const directCostsMinor = sumEntries(record.directCosts, `${path}.directCosts`, format, currency, issues);
    let netMinor = null;
    if (paymentsMinor !== null && refundsMinor !== null && directCostsMinor !== null) {
        netMinor = subtractSafe(subtractSafe(paymentsMinor, refundsMinor, `${path}.net`), directCostsMinor, `${path}.net`);
        if (netMinor < 0) {
            issues.push("Net nakit negatif; insan incelemesi gerekli.");
        }
    }
    return {
        present: true,
        paymentsMinor,
        refundsMinor,
        directCostsMinor,
        netMinor,
        issues,
    };
}
function sumEntries(value, path, format, currency, issues) {
    if (value === undefined) {
        return 0;
    }
    if (!Array.isArray(value)) {
        throw new MaliyetError("INPUT", path, "Liste bekleniyor.");
    }
    let total = 0n;
    let compatible = true;
    value.forEach((entry, index) => {
        const entryPath = `${path}[${index}]`;
        const money = parseMoney(entry, format, entryPath);
        if (money.minor < 0) {
            throw new MaliyetError("NEGATIVE", `${entryPath}.amount`, "Negatif tutar kabul edilmez.");
        }
        if (money.currency !== currency) {
            compatible = false;
            issues.push(`${entryPath}: para birimi ${money.currency}, ${currency} bekleniyor; tutar sıfır sayılmadı.`);
            return;
        }
        total += BigInt(money.minor);
    });
    if (!compatible) {
        return null;
    }
    return fromBigInt(total, path);
}
