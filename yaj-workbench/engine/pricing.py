# -*- coding: utf-8 -*-
"""定价引擎：填成本价，自动推算 裸价(供货价) / 吊牌价(市场价) / 活动价 / 净利。

口径与唯品会模板「商品资料」表里的公式完全一致（系数全部可在「设置」里改）：
    唯品价(裸价/供货价) = 成本价 × 2                        ← O = M*2
    活动价              = 唯品价 × 0.79                     ← P = O*0.79
    净利                = 活动价 × 0.7 - 成本价             ← Q = P*0.7-M（平台扣点 30%，故 ×0.7）
    市场价(吊牌价)      = ROUND(唯品价 ÷ 0.6, 0)             ← R = ROUND(O/0.6,0)

注意：吊牌价是「裸价÷0.6 再四舍五入」，所以实际折扣会在 6 折上下摆动
（如成本 52 → 裸价 104 → 吊牌价 173 → 实际 6.01 折）。若要求绝对不超 6 折，
把设置里的 market_rounding 改成 "ceil"（吊牌价向上取整）即可。
"""
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING

CENT = Decimal("0.01")
ONE = Decimal("1")


def _dec(v, default="0"):
    try:
        return Decimal(str(v))
    except Exception:
        return Decimal(default)


def compute(cost, settings, category=None):
    """成本价 → 各档价格。全部用 Decimal，避免 0.79 之类的浮点误差。"""
    cost_d = _dec(cost)
    mult = _dec(settings.get("supply_multiplier", 2), "2")
    disc = _dec(settings.get("supply_discount", 0.6), "0.6")
    rate = _dec(settings.get("activity_rate", 0.79), "0.79")
    net = _dec(settings.get("net_rate", 0.7), "0.7")

    # 1) 裸价（供货价）= 成本 × 2
    supply_d = (cost_d * mult).quantize(CENT, ROUND_HALF_UP)

    # 2) 吊牌价（市场价）= ROUND(裸价 ÷ 0.6, 0)
    if disc <= 0:
        disc = Decimal("0.6")
    raw = supply_d / disc
    if str(settings.get("market_rounding") or "round").lower() == "ceil":
        market = int(raw.to_integral_value(rounding=ROUND_CEILING))
    else:
        market = int(raw.quantize(ONE, ROUND_HALF_UP))

    # 3) 活动价 = 裸价 × 0.79，两位小数
    activity_d = (supply_d * rate).quantize(CENT, ROUND_HALF_UP)

    # 4) 净利 = 活动价 × 0.7 - 成本（含税折算，与模板 Q 列公式一致）
    profit_d = (activity_d * net - cost_d).quantize(CENT, ROUND_HALF_UP)

    supply = float(supply_d)
    activity = float(activity_d)
    profit = float(profit_d)

    return {
        "market": market,       # 吊牌价 / 市场价
        "supply": supply,       # 裸价 / 供货价
        "activity": activity,   # 活动价
        "profit": profit,       # 单件净利（活动价 × 0.7 - 成本）
        "margin": round(profit / activity * 100, 1) if activity else 0,
        "discount": round(supply / market, 4) if market else 0,   # 实际折扣，如 0.6012
    }
