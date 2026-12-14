/**
 * Sabit noktalı (fixed-point) para, miktar ve süre aritmetiği.
 * Tüm tutarlar en küçük para biriminde tam sayı olarak tutulur; float aritmetiği kullanılmaz.
 */
export const MONEY_SCALE = 2;
export const QUANTITY_SCALE = 3;
export const TIME_SCALE = 3;
const FORMAT_INFO = {
    "en-US": { group: ",", decimal: "." },
    "tr-TR": { group: ".", decimal: "," },
};
const MAX_SAFE = BigInt(Number.MAX_SAFE_INTEGER);
const MIN_SAFE = BigInt(Number.MIN_SAFE_INTEGER);
export class MaliyetError extends Error {
    code;
    path;
    constructor(code, path, message) {
        super(`${path}: ${message}`);
        this.name = "MaliyetError";
        this.code = code;
        this.path = path;
    }
}
export function isRecord(value) {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}
export function asRecord(value, path) {
    if (!isRecord(value)) {
        throw new MaliyetError("INPUT", path, "Nesne bekleniyor.");
    }
    return value;
}
export function requireString(value, path, maxLength = 500) {
    if (typeof value !== "string") {
        throw new MaliyetError("INPUT", path, "Metin bekleniyor.");
    }
    const text = value.trim();
    if (text.length === 0) {
        throw new MaliyetError("INPUT", path, "Boş metin kabul edilmez.");
    }
    if (text.length > maxLength) {
        throw new MaliyetError("INPUT", path, `Metin en fazla ${maxLength} karakter olabilir.`);
    }
    return text;
}
export function assertDecimalFormat(value, path = "decimalFormat") {
    if (value === "en-US" || value === "tr-TR") {
        return value;
    }
    throw new MaliyetError("FORMAT", path, 'Ondalık biçimi açıkça "en-US" veya "tr-TR" olarak belirtilmeli.');
}
export function parseCurrency(value, path) {
    if (typeof value !== "string" || !/^[A-Z]{3}$/.test(value)) {
        throw new MaliyetError("CURRENCY", path, "Para birimi üç büyük harfli ISO kodu olmalı (ör. TRY).");
    }
    return value;
}
export function assertSafeInteger(value, path) {
    if (!Number.isSafeInteger(value)) {
        throw new MaliyetError("OVERFLOW", path, "Değer güvenli tam sayı aralığının dışında.");
    }
}
export function fromBigInt(value, path) {
    if (value > MAX_SAFE || value < MIN_SAFE) {
        throw new MaliyetError("OVERFLOW", path, "Değer güvenli tam sayı aralığının dışında.");
    }
    return Number(value);
}
/**
 * Bildirilen yerel biçime göre ondalık metni tam sayıya çevirir.
 * Biçim açıkça verilmezse veya ayırıcılar birden fazla okumaya izin veriyorsa hata verir.
 */
export function parseDecimal(value, format, scale, path) {
    assertDecimalFormat(format, "decimalFormat");
    if (!Number.isInteger(scale) || scale < 0 || scale > 6) {
        throw new MaliyetError("SCALE", path, "Ondalık basamak sayısı 0..6 arasında tam sayı olmalı.");
    }
    if (typeof value !== "string") {
        throw new MaliyetError("AMOUNT", path, "Tutar metin olmalı; JSON sayısı kayan nokta hatası riski taşır.");
    }
    let text = value.trim();
    if (text.length === 0) {
        throw new MaliyetError("AMOUNT", path, "Tutar boş olamaz.");
    }
    if (/[\s]/.test(text)) {
        throw new MaliyetError("AMOUNT", path, "Tutar içinde boşluk olamaz.");
    }
    if (text.startsWith("+")) {
        throw new MaliyetError("AMOUNT", path, "Artı işareti kullanılamaz.");
    }
    let negative = false;
    if (text.startsWith("-")) {
        negative = true;
        text = text.slice(1);
    }
    if (text.length === 0) {
        throw new MaliyetError("AMOUNT", path, "İşaretten sonra rakam gerekli.");
    }
    const info = FORMAT_INFO[format];
    const decimalCount = countChar(text, info.decimal);
    if (decimalCount > 1) {
        throw new MaliyetError("AMBIGUOUS", path, "Birden fazla ondalık ayırıcı var.");
    }
    if (hasWrongSeparatorOrder(text, info.decimal, info.group)) {
        throw new MaliyetError("AMBIGUOUS", path, `Ayırıcı sırası ${format} biçimiyle belirsiz.`);
    }
    let integerText = text;
    let fractionText = "";
    if (decimalCount === 1) {
        const index = text.indexOf(info.decimal);
        integerText = text.slice(0, index);
        fractionText = text.slice(index + 1);
        if (scale === 0) {
            throw new MaliyetError("SCALE", path, "Bu alan ondalık kabul etmez.");
        }
        if (!/^\d+$/.test(fractionText)) {
            throw new MaliyetError("AMOUNT", path, "Ondalık kısım yalnızca rakamlardan oluşmalı.");
        }
        if (fractionText.length > scale) {
            throw new MaliyetError("SCALE", path, `En fazla ${scale} ondalık basamak desteklenir; yuvarlama yapılmaz.`);
        }
    }
    if (integerText.length === 0) {
        throw new MaliyetError("AMOUNT", path, "Tam sayı kısmı eksik.");
    }
    let digits;
    if (integerText.includes(info.group)) {
        const groups = integerText.split(info.group);
        const head = groups[0] ?? "";
        if (!/^[1-9]\d{0,2}$/.test(head)) {
            throw new MaliyetError("AMBIGUOUS", path, "Binlik gruplama geçersiz veya belirsiz.");
        }
        for (let index = 1; index < groups.length; index += 1) {
            if (!/^\d{3}$/.test(groups[index] ?? "")) {
                throw new MaliyetError("AMBIGUOUS", path, "Binlik gruplama geçersiz veya belirsiz.");
            }
        }
        digits = groups.join("");
    }
    else {
        if (!/^(?:0|[1-9]\d*)$/.test(integerText)) {
            throw new MaliyetError("AMOUNT", path, "Sayı biçimi geçersiz.");
        }
        digits = integerText;
    }
    const fractionDigits = scale === 0 ? "0" : fractionText.length === 0 ? "0" : fractionText.padEnd(scale, "0");
    let total = BigInt(digits) * 10n ** BigInt(scale) + BigInt(fractionDigits);
    if (negative) {
        total = -total;
    }
    return fromBigInt(total, path);
}
function countChar(text, character) {
    return text.split(character).length - 1;
}
function hasWrongSeparatorOrder(text, decimal, group) {
    const decimalIndex = text.indexOf(decimal);
    const groupIndex = text.indexOf(group);
    if (decimalIndex === -1 || groupIndex === -1) {
        return false;
    }
    return groupIndex > decimalIndex;
}
export function parseMoney(value, format, path) {
    const record = asRecord(value, path);
    const currency = parseCurrency(record.currency, `${path}.currency`);
    if (!Object.prototype.hasOwnProperty.call(record, "amount")) {
        throw new MaliyetError("AMOUNT", `${path}.amount`, "Tutar alanı eksik.");
    }
    const minor = parseDecimal(record.amount, format, MONEY_SCALE, `${path}.amount`);
    return { currency, minor, scale: MONEY_SCALE };
}
export function toMoney(minor, currency, path = "money") {
    assertSafeInteger(minor, path);
    return { currency: parseCurrency(currency, path), minor, scale: MONEY_SCALE };
}
export function assertNonNegative(value, path) {
    assertSafeInteger(value, path);
    if (value < 0) {
        throw new MaliyetError("NEGATIVE", path, "Negatif değer kabul edilmez.");
    }
}
export function sumMinor(values, currency, path) {
    let total = 0n;
    for (const value of values) {
        if (value.currency !== currency) {
            throw new MaliyetError("MISMATCH", path, `Para birimi uyuşmuyor: ${currency} bekleniyor, ${value.currency} geldi.`);
        }
        total += BigInt(value.minor);
    }
    return fromBigInt(total, path);
}
export function sumIntegers(values, path) {
    let total = 0n;
    for (const value of values) {
        assertSafeInteger(value, path);
        total += BigInt(value);
    }
    return fromBigInt(total, path);
}
export function subtractSafe(left, right, path) {
    assertSafeInteger(left, path);
    assertSafeInteger(right, path);
    return fromBigInt(BigInt(left) - BigInt(right), path);
}
/** value * multiplier / divisor, yarım yukarı yuvarlanır; tüm ara adımlar BigInt'tir. */
export function mulDivRound(value, multiplier, divisor, path) {
    assertSafeInteger(value, path);
    assertSafeInteger(multiplier, path);
    assertSafeInteger(divisor, path);
    if (divisor <= 0) {
        throw new MaliyetError("DIVISOR", path, "Bölen sıfırdan büyük olmalı.");
    }
    const numerator = BigInt(value) * BigInt(multiplier);
    const denominator = BigInt(divisor);
    const negative = numerator < 0n;
    const absolute = negative ? -numerator : numerator;
    const rounded = (absolute + denominator / 2n) / denominator;
    return fromBigInt(negative ? -rounded : rounded, path);
}
export function formatScaled(value, scale, format = "tr-TR") {
    assertSafeInteger(value, "value");
    if (!Number.isInteger(scale) || scale < 0 || scale > 6) {
        throw new MaliyetError("SCALE", "scale", "Ondalık basamak sayısı 0..6 arasında tam sayı olmalı.");
    }
    const info = FORMAT_INFO[format];
    const negative = value < 0;
    const digits = Math.abs(value).toString().padStart(scale + 1, "0");
    const integerDigits = scale === 0 ? digits : digits.slice(0, digits.length - scale);
    const fractionDigits = scale === 0 ? "" : digits.slice(digits.length - scale);
    const grouped = integerDigits.replace(/\B(?=(\d{3})+(?!\d))/g, info.group);
    return `${negative ? "-" : ""}${grouped}${scale === 0 ? "" : info.decimal + fractionDigits}`;
}
export function formatScaledTrimmed(value, scale, format = "tr-TR") {
    const text = formatScaled(value, scale, format);
    if (scale === 0) {
        return text;
    }
    const decimal = FORMAT_INFO[format].decimal;
    const separatorIndex = text.lastIndexOf(decimal);
    if (separatorIndex === -1) {
        return text;
    }
    let end = text.length;
    while (end > separatorIndex + 1 && text[end - 1] === "0") {
        end -= 1;
    }
    if (end === separatorIndex + 1) {
        end = separatorIndex;
    }
    return text.slice(0, end);
}
export function formatMoney(money, format = "tr-TR") {
    return `${formatScaled(money.minor, money.scale, format)} ${money.currency}`;
}
