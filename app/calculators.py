"""Pure calculators: EMI, solar savings and PM Surya Ghar subsidy. All figures the agent quotes come from here."""
import math


def emi(principal: float, annual_rate_pct: float, tenure_months: int) -> float:
    if principal <= 0 or tenure_months <= 0:
        raise ValueError("principal and tenure must be positive")
    r = annual_rate_pct / 12 / 100
    if r == 0:
        return round(principal / tenure_months, 2)
    f = (1 + r) ** tenure_months
    return round(principal * r * f / (f - 1), 2)


DEFAULT_SOLAR = {
    "tariff_per_unit": 8.0,          # ₹ per kWh
    "units_per_kw_per_month": 120,   # generation
    "cost_per_kw": 60000,            # ₹ installed cost per kW before subsidy
    "sqft_per_kw": 100,              # shadow-free roof area per kW
    "min_kw": 1.0,
    "max_kw": 10.0,
    # PM Surya Ghar Muft Bijli Yojana (residential): ₹30,000/kW for first 2 kW, ₹18,000 for 3rd kW, cap ₹78,000
    "subsidy_slabs": [[2, 30000], [1, 18000]],
    "subsidy_cap": 78000,
}


def solar_subsidy(kw: float, cfg: dict | None = None, residential: bool = True) -> float:
    if not residential:
        return 0.0
    cfg = {**DEFAULT_SOLAR, **(cfg or {})}
    remaining, total = kw, 0.0
    for size, per_kw in cfg["subsidy_slabs"]:
        take = min(remaining, size)
        if take <= 0:
            break
        total += take * per_kw
        remaining -= take
    return float(min(total, cfg["subsidy_cap"]))


def solar_savings(monthly_bill: float, roof_sqft: float | None = None, cfg: dict | None = None,
                  residential: bool = True, owns_property: bool = True) -> dict:
    cfg = {**DEFAULT_SOLAR, **(cfg or {})}
    if monthly_bill <= 0:
        raise ValueError("monthly_bill must be positive")
    monthly_units = monthly_bill / cfg["tariff_per_unit"]
    kw_needed = monthly_units / cfg["units_per_kw_per_month"]
    kw = kw_needed
    roof_limited = False
    if roof_sqft:
        roof_kw = roof_sqft / cfg["sqft_per_kw"]
        if roof_kw < kw:
            kw, roof_limited = roof_kw, True
    kw = max(cfg["min_kw"], min(cfg["max_kw"], math.floor(kw * 2) / 2 or cfg["min_kw"]))  # round down to 0.5 kW
    gross = kw * cfg["cost_per_kw"]
    subsidy = solar_subsidy(kw, cfg, residential and owns_property)
    net = gross - subsidy
    monthly_saving = min(monthly_bill, kw * cfg["units_per_kw_per_month"] * cfg["tariff_per_unit"])
    payback_years = net / (monthly_saving * 12) if monthly_saving else None
    return {
        "system_kw": kw,
        "roof_limited": roof_limited,
        "monthly_units_used": round(monthly_units),
        "gross_cost": round(gross),
        "subsidy": round(subsidy),
        "net_cost": round(net),
        "monthly_saving": round(monthly_saving),
        "yearly_saving": round(monthly_saving * 12),
        "payback_years": round(payback_years, 1) if payback_years else None,
        "subsidy_eligible": bool(subsidy),
        "subsidy_note": "PM Surya Ghar subsidy applies to residential rooftop systems on owned property."
                        if subsidy else "Not eligible for residential subsidy (non-residential or not owner).",
    }
