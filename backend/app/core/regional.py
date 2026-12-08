"""ISO 4217 currency quantization, FX snapshots, and regional compliance profiles."""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CurrencyExponent = Literal[0, 2, 3]
DateOrder = Literal["MDY", "DMY"]
RegionCode = Literal["US", "IN", "EU", "UK", "AE"]
TaxIdLabel = Literal["EIN", "GSTIN", "VAT", "TRN"]

CURRENCY_EXPONENTS: dict[str, int] = {
    "USD": 2,
    "INR": 2,
    "EUR": 2,
    "GBP": 2,
    "AED": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "BHD": 3,
}

_CURRENCY_PREFIXES: dict[str, str] = {
    "USD": "$",
    "INR": "INR ",
    "EUR": "EUR ",
    "GBP": "GBP ",
    "AED": "AED ",
    "JPY": "JPY ",
    "KRW": "KRW ",
    "KWD": "KWD ",
    "BHD": "BHD ",
}


class RegionProfile(BaseModel):
    """Regional formatting, tax identifier, and compliance disclaimer configuration."""

    model_config = ConfigDict(frozen=True)

    region_code: RegionCode
    default_currency: str = Field(min_length=3, max_length=3)
    date_order: DateOrder
    tax_id_label: TaxIdLabel
    compliance_disclaimer: str


REGION_PROFILES: dict[str, RegionProfile] = {
    "US": RegionProfile(
        region_code="US",
        default_currency="USD",
        date_order="MDY",
        tax_id_label="EIN",
        compliance_disclaimer=(
            "US Region (EIN): Outputs are decision-support recommendations for licensed human "
            "adjusters and do not constitute an autonomous coverage determination."
        ),
    ),
    "IN": RegionProfile(
        region_code="IN",
        default_currency="INR",
        date_order="DMY",
        tax_id_label="GSTIN",
        compliance_disclaimer=(
            "India Region (GSTIN): Automated signals and payout calculations are decision-support "
            "aids subject to licensed surveyor/adjuster sign-off."
        ),
    ),
    "EU": RegionProfile(
        region_code="EU",
        default_currency="EUR",
        date_order="DMY",
        tax_id_label="VAT",
        compliance_disclaimer=(
            "EU Region (VAT / GDPR Art. 22): Claims assessment includes human-in-the-loop "
            "oversight; no sole automated settlement decision is executed without adjuster review."
        ),
    ),
    "UK": RegionProfile(
        region_code="UK",
        default_currency="GBP",
        date_order="DMY",
        tax_id_label="VAT",
        compliance_disclaimer=(
            "UK Region (VAT / FCA): Decision-support assessment prepared for authorized claims "
            "handler review."
        ),
    ),
    "AE": RegionProfile(
        region_code="AE",
        default_currency="AED",
        date_order="DMY",
        tax_id_label="TRN",
        compliance_disclaimer=(
            "UAE Region (TRN): Assessment metrics and proposed settlement math require authorized "
            "adjuster verification prior to disbursement."
        ),
    ),
}


class FXConversionSnapshot(BaseModel):
    """Point-in-time foreign exchange conversion metadata attached to a claim or fact bundle."""

    model_config = ConfigDict(frozen=True)

    from_currency: str = Field(min_length=3, max_length=3)
    to_currency: str = Field(min_length=3, max_length=3)
    rate: Decimal = Field(gt=Decimal(0))
    converted_amount: Decimal = Field(ge=Decimal(0))
    source: str = Field(default="static_fx_snapshot", min_length=1, max_length=128)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("from_currency", "to_currency", mode="before")
    @classmethod
    def _normalize_iso_currency(cls, value: object) -> str:
        text = str(value).strip().upper()
        if len(text) != 3 or not text.isalpha():
            raise ValueError(f"Expected 3-letter ISO 4217 currency code, got {value!r}")
        return text


def normalize_currency_code(currency_code: str | None) -> str:
    """Normalize an ISO 4217 currency code, defaulting to USD when empty."""
    if not currency_code or not currency_code.strip():
        return "USD"
    return currency_code.strip().upper()


def get_currency_exponent(currency_code: str | None) -> int:
    """Return ISO 4217 minor-unit exponent (0, 2, or 3) for a currency code."""
    normalized = normalize_currency_code(currency_code)
    return CURRENCY_EXPONENTS.get(normalized, 2)


def quantize_currency(
    amount: Decimal | float | str,
    currency_code: str = "USD",
) -> Decimal:
    """Quantize a monetary amount using ISO 4217 minor-unit exponent and ROUND_HALF_UP."""
    exponent = get_currency_exponent(currency_code)
    unit = Decimal(1) if exponent == 0 else Decimal(10) ** -exponent
    raw = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    return raw.quantize(unit, rounding=ROUND_HALF_UP)


def format_currency_amount(
    amount: Decimal | float,
    currency_code: str = "USD",
    *,
    signed: bool = False,
) -> str:
    """Format a monetary value in ASCII-safe ISO currency notation with proper decimals."""
    normalized = normalize_currency_code(currency_code)
    exponent = get_currency_exponent(normalized)
    quantized = quantize_currency(amount, normalized)
    prefix = _CURRENCY_PREFIXES.get(normalized, f"{normalized} ")
    sign = ""
    if quantized < 0:
        sign = "-"
        quantized = abs(quantized)
    elif quantized == 0:
        quantized = abs(quantized)
    elif signed and quantized > 0:
        sign = "+"
    return f"{sign}{prefix}{quantized:,.{exponent}f}"


def get_region_profile(region_code: str | None) -> RegionProfile:
    """Return the RegionProfile for a region code, defaulting to US."""
    normalized = (region_code or "US").strip().upper()
    return REGION_PROFILES.get(normalized, REGION_PROFILES["US"])


def build_fx_conversion_snapshot(
    amount: Decimal | float | str,
    *,
    from_currency: str,
    to_currency: str,
    rate: Decimal | float | str,
    source: str = "static_fx_snapshot",
    observed_at: datetime | None = None,
) -> FXConversionSnapshot:
    """Create a quantized FXConversionSnapshot from a base amount and exchange rate."""
    src_currency = normalize_currency_code(from_currency)
    dst_currency = normalize_currency_code(to_currency)
    rate_dec = rate if isinstance(rate, Decimal) else Decimal(str(rate))
    amount_dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    converted = quantize_currency(amount_dec * rate_dec, dst_currency)
    return FXConversionSnapshot(
        from_currency=src_currency,
        to_currency=dst_currency,
        rate=rate_dec,
        converted_amount=converted,
        source=source,
        observed_at=observed_at or datetime.now(UTC),
    )
