export type RegionCode = "US" | "IN" | "EU" | "UK" | "AE";

export const CURRENCY_EXPONENTS: Record<string, number> = {
  USD: 2,
  INR: 2,
  EUR: 2,
  GBP: 2,
  AED: 2,
  JPY: 0,
  KRW: 0,
  KWD: 3,
  BHD: 3,
};

export interface RegionCurrencyOption {
  regionCode: RegionCode;
  currencyCode: string;
  label: string;
}

export const REGION_CURRENCY_OPTIONS: ReadonlyArray<RegionCurrencyOption> = [
  { regionCode: "US", currencyCode: "USD", label: "US — USD ($)" },
  { regionCode: "IN", currencyCode: "INR", label: "IN — INR (\u20b9)" },
  { regionCode: "EU", currencyCode: "EUR", label: "EU — EUR (\u20ac)" },
  { regionCode: "UK", currencyCode: "GBP", label: "UK — GBP (\u00a3)" },
  { regionCode: "AE", currencyCode: "AED", label: "AE — AED" },
];

export function formatCurrency(
  amount: number | string,
  currencyCode: string = "USD",
): string {
  const numeric =
    typeof amount === "string" ? Number.parseFloat(amount) : Number(amount);
  const safeValue = Number.isFinite(numeric) ? numeric : 0;
  const code = (currencyCode || "USD").trim().toUpperCase() || "USD";
  const digits = CURRENCY_EXPONENTS[code] ?? 2;

  try {
    return new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: code,
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }).format(safeValue);
  } catch {
    const sign = safeValue < 0 ? "-" : "";
    return `${sign}${code} ${Math.abs(safeValue).toFixed(digits)}`;
  }
}
