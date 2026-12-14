/**
 * Tedarikçi paket fiyatlarını birim fiyata çevirip yalnızca birebir tanımlayıcı ve
 * birebir birim eşleşmesinde kesin karşılaştırma üretir. Aksi halde insan incelemesi işaretlenir.
 */
// @ts-ignore -- Açık .ts uzantısı node --experimental-strip-types için gerekli.
import { asRecord, assertDecimalFormat, formatScaled, formatScaledTrimmed, MaliyetError, mulDivRound, parseCurrency, parseDecimal, parseMoney, QUANTITY_SCALE, requireString } from "./maliyet.js";
/**
 * unitPriceE4: bir birimin fiyatı, 1/10000 para birimi cinsinden tam sayı.
 * Paket fiyatı ile paket miktarı çarpımı BigInt üzerinden yapılır.
 */
export function comparePackPrices(raw, outputFormat = "tr-TR") {
    const record = asRecord(raw, "karsilastirma");
    rejectUnknownKeys(record, ["decimalFormat", "reference", "offers"], "karsilastirma");
    const format = assertDecimalFormat(record.decimalFormat, "decimalFormat");
    const referenceRecord = asRecord(record.reference, "reference");
    rejectUnknownKeys(referenceRecord, ["identifier", "unit", "currency"], "reference");
    const referenceIdentifier = parseIdentifier(referenceRecord.identifier, "reference.identifier");
    const referenceUnit = normalizeUnit(requireString(referenceRecord.unit, "reference.unit", 32), "reference.unit");
    const referenceCurrency = parseCurrency(referenceRecord.currency, "reference.currency");
    if (!Array.isArray(record.offers)) {
        throw new MaliyetError("INPUT", "offers", "Liste bekleniyor.");
    }
    const parsedOffers = record.offers.map((rawOffer, index) => parseOffer(rawOffer, index, format, outputFormat));
    const offers = parsedOffers.map((offer, index) => {
        const reasons = [];
        let status;
        let unitPriceE4 = null;
        const sameIdentifier = offer.identifier.type === referenceIdentifier.type &&
            offer.identifier.value === referenceIdentifier.value;
        if (!sameIdentifier) {
            status = "different-identifier";
            reasons.push(`Tanımlayıcı farklı: ${offer.identifier.type}=${offer.identifier.value}.`);
        }
        else if (offer.packPrice.currency !== referenceCurrency) {
            status = "review";
            reasons.push(`Para birimi uyuşmuyor: ${offer.packPrice.currency} ≠ ${referenceCurrency}; birim fiyat hesaplanmadı.`);
        }
        else if (offer.unit !== referenceUnit) {
            status = "review";
            reasons.push(`Birim uyuşmuyor: "${offer.unit}" ≠ "${referenceUnit}"; birim fiyat karşılaştırılamaz.`);
        }
        else {
            status = "definite";
            unitPriceE4 = mulDivRound(offer.packPrice.minor, 100 * 10 ** QUANTITY_SCALE, offer.packQuantityMilli, `offers[${index}].unitPrice`);
        }
        return {
            supplier: offer.supplier,
            identifier: offer.identifier,
            unit: offer.unit,
            packQuantity: offer.packQuantity,
            packPrice: `${formatScaled(offer.packPrice.minor, offer.packPrice.scale, outputFormat)} ${offer.packPrice.currency}`,
            status,
            unitPrice: unitPriceE4 === null
                ? null
                : `${formatScaled(unitPriceE4, 4, outputFormat)} ${referenceCurrency}`,
            unitPriceE4,
            reasons,
        };
    });
    const reviewReasons = [];
    for (const offer of offers) {
        if (offer.status === "review") {
            reviewReasons.push(`${offer.supplier}: ${offer.reasons.join(" ")}`);
        }
    }
    const definite = offers.filter((offer) => offer.status === "definite" && offer.unitPriceE4 !== null && offer.unitPrice !== null);
    let best = null;
    if (definite.length === 0) {
        reviewReasons.push("Birebir tanımlayıcı ve birim eşleşen teklif yok; insan incelemesi gerekli.");
    }
    else {
        const minimum = Math.min(...definite.map((offer) => offer.unitPriceE4));
        const winners = definite.filter((offer) => offer.unitPriceE4 === minimum);
        if (winners.length === 1) {
            const winner = winners.at(0);
            if (winner !== undefined) {
                best = {
                    supplier: winner.supplier,
                    identifier: winner.identifier,
                    unit: winner.unit,
                    unitPrice: winner.unitPrice,
                    unitPriceE4: winner.unitPriceE4,
                };
            }
        }
        else {
            reviewReasons.push("En düşük birim fiyat birden fazla teklifte eşit; kesin seçim için insan incelemesi gerekli.");
        }
    }
    return {
        reference: {
            identifier: referenceIdentifier,
            unit: referenceUnit,
            currency: referenceCurrency,
        },
        offers,
        definiteCount: definite.length,
        best,
        reviewRequired: reviewReasons.length > 0,
        reviewReasons,
    };
}
function parseOffer(raw, index, format, outputFormat) {
    const path = `offers[${index}]`;
    const record = asRecord(raw, path);
    rejectUnknownKeys(record, ["supplier", "identifier", "packQuantity", "unit", "packPrice"], path);
    const supplier = requireString(record.supplier, `${path}.supplier`, 120);
    const identifier = parseIdentifier(record.identifier, `${path}.identifier`);
    const packQuantityMilli = parseDecimal(record.packQuantity, format, QUANTITY_SCALE, `${path}.packQuantity`);
    if (packQuantityMilli <= 0) {
        throw new MaliyetError("PACK_QUANTITY", `${path}.packQuantity`, "Paket miktarı sıfırdan büyük olmalı.");
    }
    const unit = normalizeUnit(requireString(record.unit, `${path}.unit`, 32), `${path}.unit`);
    const packPrice = parseMoney(record.packPrice, format, `${path}.packPrice`);
    if (packPrice.minor < 0) {
        throw new MaliyetError("NEGATIVE", `${path}.packPrice.amount`, "Paket fiyatı negatif olamaz.");
    }
    return {
        supplier,
        identifier,
        unit,
        packQuantityMilli,
        packQuantity: formatScaledTrimmed(packQuantityMilli, QUANTITY_SCALE, outputFormat),
        packPrice,
    };
}
function parseIdentifier(value, path) {
    const record = asRecord(value, path);
    rejectUnknownKeys(record, ["type", "value"], path);
    const type = record.type;
    if (type !== "sku" && type !== "gtin" && type !== "mpn") {
        throw new MaliyetError("IDENTIFIER", `${path}.type`, 'Tanımlayıcı türü "sku", "gtin" veya "mpn" olmalı.');
    }
    const identifierValue = requireString(record.value, `${path}.value`, 64);
    return { type, value: identifierValue };
}
function normalizeUnit(value, path) {
    const text = value.normalize("NFC").trim();
    if (text.length === 0) {
        throw new MaliyetError("UNIT", path, "Birim boş olamaz.");
    }
    return text;
}
function rejectUnknownKeys(record, allowed, path) {
    const allowedSet = new Set(allowed);
    for (const key of Object.keys(record)) {
        if (!allowedSet.has(key)) {
            throw new MaliyetError("INPUT", `${path}.${key}`, "Bilinmeyen alan.");
        }
    }
}
