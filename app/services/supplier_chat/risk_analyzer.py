from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RiskResult:
    level: str
    notes: list[str]


class SupplierRiskAnalyzer:
    def analyze(self, supplier_message: str, translated_text: str | None = None) -> RiskResult:
        text = f"{supplier_message or ''} {translated_text or ''}".lower()
        notes: list[str] = []
        high_signals = 0

        if _contains_any(text, ("看情况", "差不多", "应该可以", "不清楚", "不知道", "later", "depends")):
            notes.append("ответ расплывчатый, нужны точные цифры")

        if _contains_any(text, ("没有图片", "没有照片", "没有视频", "不能拍", "不提供图片", "no photo", "no video")):
            notes.append("поставщик не дает фото или видео")
            high_signals += 1

        if _contains_any(text, ("包装不清楚", "普通包装", "不保证包装", "no packaging", "упаковк")):
            notes.append("неясна безопасная упаковка для международной доставки")

        if _contains_any(text, ("不知道重量", "没有重量", "没有箱规", "没有外箱", "no weight", "no carton")):
            notes.append("нет веса, размера коробки или количества в коробке")

        if _contains_any(text, ("马上付款", "先付款", "立即付款", "打款", "定金", "全款", "rush payment")):
            notes.append("поставщик торопит с оплатой")
            high_signals += 1

        if _contains_any(text, ("微信", "whatsapp", "telegram", "outside platform", "вне платформ")):
            notes.append("слишком рано предлагает внешний канал связи")
            high_signals += 1

        if _contains_any(text, ("不支持样品", "不能买样品", "不卖样品", "no sample")):
            notes.append("поставщик отказывается от образца")
            high_signals += 1

        if _contains_any(text, ("不退不换", "售后不管", "质量问题不负责", "no return", "no refund")):
            notes.append("плохие условия по браку или возврату")
            high_signals += 1

        if _looks_too_cheap(text):
            notes.append("цена выглядит слишком низкой, нужна проверка комплектации и качества")
            high_signals += 1

        if _has_inconsistent_moq(text):
            notes.append("MOQ выглядит противоречиво, нужно уточнить минимальный заказ")

        if high_signals:
            level = "HIGH"
        elif len(notes) >= 2:
            level = "MEDIUM"
        else:
            level = "LOW"

        if not notes:
            notes.append("критичных сигналов не видно, но нужно подтвердить фото, упаковку и логистику")

        return RiskResult(level=level, notes=notes[:5])


def _contains_any(text: str, needles: tuple[str, ...]) -> bool:
    return any(needle.lower() in text for needle in needles)


def _looks_too_cheap(text: str) -> bool:
    for match in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(?:元|rmb|cny|¥)", text, flags=re.IGNORECASE):
        try:
            value = float(match.group(1).replace(",", "."))
        except ValueError:
            continue
        if 0 < value <= 2:
            return True
    return False


def _has_inconsistent_moq(text: str) -> bool:
    values = {int(value) for value in re.findall(r"(\d+)\s*(?:件|pcs|个)\s*(?:起订|起批|moq)?", text)}
    return len(values) >= 3 and max(values) >= min(values) * 10
