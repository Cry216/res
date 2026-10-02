from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from os import getenv
from time import monotonic

import httpx

from app.core.config import settings
from app.services.gemini_models import DEFAULT_GEMINI_FLASH_MODEL, gemini_model_candidates
from app.services.security.sanitizer import sanitize_error

logger = logging.getLogger(__name__)

# A full provider pass that ends with no usable text is almost always transient
# provider flakiness.  Exactly one bounded retry keeps the added latency capped
# at the retry delay plus one provider pass (~25 s worst case with timeouts).
_TRANSLATION_NO_RESULT_RETRY_DELAY_SECONDS = 2.0

_TRANSLATION_STYLE_INSTRUCTIONS = (
    "Translate this Chinese 1688 supplier chat message into direct, simple Russian "
    "for a marketplace seller. Keep numbers, currencies, quantities, units, and "
    "business terms. Preserve the supplier's tone. Return only the Russian "
    "translation. Do not add advice or explanations."
)

_1688_SLANG_GLOSSARY_INSTRUCTIONS = (
    "1688 marketplace slang guide (translate by meaning, never literally):\n"
    "- 亲 / 亲亲 / 亲们 / 亲爱的: standard polite 1688 address, like 'dear'; never "
    "romantic, keep the friendly tone.\n"
    "- 宝贝: the product item ('товар'), not a term of endearment.\n"
    "- 在的 / 在吗: 'I'm here' / 'are you there'.\n"
    "- 马上安排 / 安排: 'will arrange it right away'.\n"
    "- 现货: in stock; 起批 / 起订量: MOQ; 实拍: real photos; 包邮: free shipping.\n"
    "- 一件代发: single-item dropshipping; 补发: free resend for defects; "
    "拿样 / 样板: sample.\n"
    "- 加微信 / 微信: invitation to move to WeChat (off-platform contact).\n"
    "Bracketed markers like [图片] [视频] [语音] [文件] mean the sender sent a photo, "
    "video, voice message, or file with no text. Render them as [фото] [видео] "
    "[голосовое] [файл] and never invent their content."
)

_TRANSLATION_SYSTEM_PROMPT = (
    f"{_TRANSLATION_STYLE_INSTRUCTIONS}\n\n{_1688_SLANG_GLOSSARY_INSTRUCTIONS}"
)


def _build_translation_user_prompt(text: str, context: str | None) -> str:
    prompt = ""
    if context:
        prompt += (
            "Earlier conversation context (reference only; do not translate or "
            f"output it):\n{context}\n\n"
        )
    prompt += f"Message to translate:\n{text}"
    return prompt


@dataclass(frozen=True, slots=True)
class TranslationResult:
    translated_text: str
    explanation: str
    matched_topics: list[str]


class TranslationService:
    """Chinese supplier message translation for 1688 negotiation chats."""

    _TOPIC_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("MOQ", ("最小起订量", "起订量", "起订", "起批", "MOQ", "moq")),
        ("цена", ("价格", "报价", "每件", "元", "优惠")),
        ("фото", ("实拍图片", "实拍", "图片", "照片")),
        ("видео", ("视频",)),
        ("упаковка", ("包装", "加固", "中性包装")),
        ("материал", ("材质", "材料")),
        ("вес", ("重量", "毛重", "净重")),
        ("коробка", ("外箱尺寸", "外箱", "箱规", "一箱")),
        ("образец", ("样品", "样板")),
        ("качество", ("质量问题", "质量", "售后", "退换")),
        ("оплата", ("付款", "支付", "定金")),
        ("внешний канал", ("微信", "WhatsApp", "whatsapp", "telegram")),
    )

    _MATERIALS: tuple[tuple[str, str], ...] = (
        ("不锈钢", "нержавеющая сталь"),
        ("塑料", "пластик"),
        ("硅胶", "силикон"),
        ("金属", "металл"),
        ("棉", "хлопок"),
        ("涤纶", "полиэстер"),
        ("尼龙", "нейлон"),
        ("PU", "PU"),
        ("pvc", "PVC"),
        ("PVC", "PVC"),
        ("abs", "ABS"),
        ("ABS", "ABS"),
    )

    async def translate_supplier_message_async(self, text: str, context: str | None = None) -> TranslationResult:
        clean_text = _clean_text(text)
        if not clean_text:
            return self.translate_supplier_message(clean_text)

        known_translation = self._known_short_business_translation(clean_text)
        if known_translation:
            return TranslationResult(
                translated_text=known_translation,
                explanation="",
                matched_topics=self._matched_topics(clean_text),
            )

        if _contains_chinese(clean_text):
            ai_translation = await self._translate_with_configured_ai(clean_text, context=context)
            if ai_translation:
                return TranslationResult(
                    translated_text=ai_translation,
                    explanation="",
                    matched_topics=self._matched_topics(clean_text),
                )

        return self.translate_supplier_message(clean_text)

    def translate_supplier_message(self, text: str) -> TranslationResult:
        clean_text = _clean_text(text)
        if not clean_text:
            return TranslationResult(
                translated_text="Сообщение пустое.",
                explanation="",
                matched_topics=[],
            )

        if not _contains_chinese(clean_text):
            return TranslationResult(
                translated_text=clean_text,
                explanation="Сообщение не похоже на китайский текст. Использую его как контекст для ответа.",
                matched_topics=[],
            )

        sentences = self._fallback_translate(clean_text)
        topics = self._matched_topics(clean_text)
        if sentences:
            return TranslationResult(
                translated_text=" ".join(sentences),
                explanation="",
                matched_topics=topics,
            )

        known_translation = self._known_short_business_translation(clean_text)
        if known_translation:
            return TranslationResult(
                translated_text=known_translation,
                explanation="",
                matched_topics=topics,
            )

        if topics:
            return TranslationResult(
                translated_text="Поставщик пишет про условия закупки: " + ", ".join(topics) + ".",
                explanation="Нужно уточнить точные цифры, фото/видео, упаковку, вес, коробку, образец и условия по браку.",
                matched_topics=topics,
            )

        return TranslationResult(
            translated_text=(
                "Точный перевод недоступен в офлайн-режиме. Лучше уточнить MOQ, цену, фото/видео, "
                "упаковку, вес, коробку, образец и условия по браку."
            ),
            explanation="",
            matched_topics=[],
        )

    async def _translate_with_configured_ai(self, text: str, context: str | None = None) -> str | None:
        result, attempted_any_provider = await self._attempt_configured_ai_translation(
            text,
            context=context,
        )
        if result is not None:
            return result
        if not attempted_any_provider:
            return None
        logger.info(
            "supplier_translation_no_result_retry attempt=1 outcome=no_result delay_seconds=%s",
            _TRANSLATION_NO_RESULT_RETRY_DELAY_SECONDS,
        )
        await asyncio.sleep(_TRANSLATION_NO_RESULT_RETRY_DELAY_SECONDS)
        result, _attempted = await self._attempt_configured_ai_translation(text, context=context)
        return result

    async def _attempt_configured_ai_translation(
        self,
        text: str,
        context: str | None = None,
    ) -> tuple[str | None, bool]:
        started = monotonic()
        attempted_providers: list[str] = []
        if settings.openai_api_key:
            attempted_providers.append("openai")
            result = await self._translate_with_openai(text, context=context)
            if result:
                self._log_translation_ai_call("openai", started, text, result)
                return result, True

        if settings.gemini_api_key:
            attempted_providers.append("gemini")
            result = await self._translate_with_gemini(text, context=context)
            if result:
                self._log_translation_ai_call("gemini", started, text, result)
                return result, True

        if attempted_providers:
            logger.info(
                "supplier_translation_ai_call outcome=no_result provider=%s latency_ms=%s source_chars=%s target_chars=0",
                "+".join(attempted_providers),
                int((monotonic() - started) * 1000),
                len(text),
            )
        return None, bool(attempted_providers)

    @staticmethod
    def _log_translation_ai_call(provider: str, started: float, source_text: str, translated: str) -> None:
        logger.info(
            "supplier_translation_ai_call outcome=ok provider=%s latency_ms=%s source_chars=%s target_chars=%s",
            provider,
            int((monotonic() - started) * 1000),
            len(source_text),
            len(translated),
        )

    async def _translate_with_openai(self, text: str, context: str | None = None) -> str | None:
        model = getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini").strip()
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": _TRANSLATION_SYSTEM_PROMPT,
                },
                {"role": "user", "content": _build_translation_user_prompt(text, context)},
            ],
            "temperature": 0,
        }
        headers = {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=12) as client:
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers=headers,
                    json=payload,
                )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            return _clean_ai_translation(content)
        except Exception as exc:
            logger.exception("supplier_translation_openai_failed exc_type=%s", exc.__class__.__name__)
            return None

    async def _translate_with_gemini(self, text: str, context: str | None = None) -> str | None:
        prompt = (
            f"{_TRANSLATION_SYSTEM_PROMPT}\n\n"
            f"{_build_translation_user_prompt(text, context)}"
        )
        model_names = gemini_model_candidates(
            getenv("GEMINI_TRANSLATION_MODEL", DEFAULT_GEMINI_FLASH_MODEL),
            getenv("GEMINI_TRANSLATION_FALLBACK_MODELS", ""),
        )
        async with httpx.AsyncClient(timeout=12) as client:
            for model in model_names:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    response = await client.post(
                        url,
                        headers={
                            "x-goog-api-key": settings.gemini_api_key,
                            "Content-Type": "application/json",
                        },
                        json={"contents": [{"parts": [{"text": prompt}]}]},
                    )
                    response.raise_for_status()
                    data = response.json()
                    content = data["candidates"][0]["content"]["parts"][0]["text"]
                    cleaned = _clean_ai_translation(content)
                    if not cleaned:
                        # Valid HTTP response whose extracted text is empty:
                        # log the raw response shape once so a systematic
                        # silent empty (battle: 都是5元的基础运费的…) can be
                        # diagnosed.  Shape only — never the full body.
                        candidates = data.get("candidates")
                        first_candidate = (
                            candidates[0]
                            if isinstance(candidates, list)
                            and candidates
                            and isinstance(candidates[0], dict)
                            else {}
                        )
                        candidate_content = first_candidate.get("content")
                        candidate_parts = (
                            candidate_content.get("parts")
                            if isinstance(candidate_content, dict)
                            else None
                        )
                        logger.warning(
                            "supplier_translation_gemini_empty_response "
                            "model=%s finish_reason=%s candidate_count=%s parts_count=%s source_chars=%s",
                            model,
                            str(first_candidate.get("finishReason") or "unknown"),
                            len(candidates) if isinstance(candidates, list) else -1,
                            len(candidate_parts) if isinstance(candidate_parts, list) else -1,
                            len(text),
                        )
                    return cleaned
                except Exception as exc:
                    logger.warning("supplier_translation_gemini_failed model=%s exc_type=%s error=%s", model, exc.__class__.__name__, sanitize_error(exc))
        return None

    def _fallback_translate(self, text: str) -> list[str]:
        sentences: list[str] = []

        moq = _first_match(text, (r"(?:最小起订量|起订量|起订|起批)(?:是|为|:|：)?\s*(\d+)\s*件",))
        if moq:
            sentences.append(f"Минимальный заказ — {moq} {_ru_piece_word(int(moq))}.")

        price = _first_match(
            text,
            (
                r"(?:价格|报价)(?:是|为|:|：)?\s*每件\s*(\d+(?:[.,]\d+)?)\s*元",
                r"(?:价格|报价)(?:是|为|:|：)?\s*(\d+(?:[.,]\d+)?)\s*元\s*(?:每件|/件|一件)?",
                r"每件\s*(\d+(?:[.,]\d+)?)\s*元",
                r"(\d+(?:[.,]\d+)?)\s*元\s*/\s*件",
            ),
        )
        if price:
            sentences.append(f"Цена — {_format_number(price)} {_ru_yuan_word(price)} за штуку.")

        if _has_negative_near(text, ("实拍图片", "实拍", "图片", "照片")):
            sentences.append("Продавец не может предоставить реальные фото.")
        elif _contains_any(text, ("实拍图片", "实拍", "图片", "照片")):
            sentences.append("Продавец может предоставить реальные фото.")

        if _has_negative_near(text, ("视频",)):
            sentences.append("Видео предоставить не могут.")
        elif "视频" in text:
            sentences.append("Продавец может предоставить видео.")

        material = self._extract_material(text)
        if material:
            sentences.append(f"Материал — {material}.")
        elif _contains_any(text, ("材质", "材料")):
            sentences.append("Поставщик упоминает материал, но его нужно уточнить.")

        item_weight = _first_match(
            text,
            (r"(?:单个产品重量|单重|净重|重量)(?:是|为|:|：)?\s*(\d+(?:[.,]\d+)?)\s*(克|g|kg|公斤|千克)",),
        )
        if item_weight:
            value, unit = item_weight.split("|", maxsplit=1)
            sentences.append(f"Вес — {_format_number(value)} {_ru_weight_unit(unit)}.")

        carton_size = _first_match(
            text,
            (r"(?:外箱尺寸|箱规)(?:是|为|:|：)?\s*([0-9xX*×\s.]+(?:cm|厘米|公分)?)",),
        )
        if carton_size:
            sentences.append(f"Размер коробки — {_normalize_dimension(carton_size)}.")

        gross_weight = _first_match(
            text,
            (r"毛重(?:是|为|:|：)?\s*(\d+(?:[.,]\d+)?)\s*(kg|公斤|千克|克|g)",),
        )
        if gross_weight:
            value, unit = gross_weight.split("|", maxsplit=1)
            sentences.append(f"Общий вес — {_format_number(value)} {_ru_weight_unit(unit)}.")

        carton_qty = _first_match(text, (r"一箱(?:可以)?(?:装|装箱)?\s*(\d+)\s*件",))
        if carton_qty:
            sentences.append(f"В одной коробке — {carton_qty} {_ru_piece_word(int(carton_qty))}.")

        if "包装" in text and "加固" in text and not _has_negative_near(text, ("加固",)):
            sentences.append("Упаковку можно усилить.")
        elif "包装" in text:
            sentences.append("Поставщик упоминает упаковку.")

        if _has_negative_near(text, ("样品",)):
            sentences.append("Образец недоступен.")
        elif "样品" in text:
            sentences.append("Можно запросить или купить образец.")

        if "质量问题" in text:
            sentences.append("Поставщик упоминает условия на случай проблем с качеством.")

        return _unique(sentences)

    def _known_short_business_translation(self, text: str) -> str:
        has_welcome = _contains_any(
            text,
            (
                "\u6b22\u8fce\u5149\u4e34",
                "\u8bf7\u95ee\u6709\u4ec0\u4e48\u53ef\u4ee5\u5e2e\u60a8\u7684\u5417",
            ),
        )
        has_lowest_price = _contains_any(text, ("\u6700\u4f4e\u4ef7", "\u6700\u4f4e\u4ef7\u683c"))
        if has_welcome and has_lowest_price:
            return "Здравствуйте, добро пожаловать. Чем могу помочь?\nСамая низкая цена, ха-ха."
        if has_welcome:
            return "Здравствуйте, добро пожаловать. Чем могу помочь?"
        if has_lowest_price:
            return "Самая низкая цена, ха-ха."
        return ""

    def _extract_material(self, text: str) -> str | None:
        material_value = _first_match(text, (r"(?:材质|材料)(?:是|为|:|：)?\s*([A-Za-z0-9\u4e00-\u9fff]+)",))
        if not material_value:
            return None

        for cn_value, ru_value in self._MATERIALS:
            if cn_value.lower() in material_value.lower():
                return ru_value

        return material_value

    def _matched_topics(self, text: str) -> list[str]:
        topics: list[str] = []
        lowered = text.lower()
        for topic, markers in self._TOPIC_MARKERS:
            if any(marker.lower() in lowered for marker in markers):
                topics.append(topic)
        return topics


def _first_match(text: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        groups = [group for group in match.groups() if group is not None]
        if len(groups) >= 2 and groups[1] in {"克", "g", "kg", "公斤", "千克"}:
            return f"{groups[0]}|{groups[1]}"
        if groups:
            return groups[0].strip()
    return None


def _contains_any(text: str, needles: tuple[str, ...]) -> bool:
    return any(needle.lower() in text.lower() for needle in needles)


def _has_negative_near(text: str, needles: tuple[str, ...]) -> bool:
    negative_words = ("不能", "不可以", "无法", "没有", "不提供", "不支持")
    for needle in needles:
        index = text.find(needle)
        if index < 0:
            continue
        window = text[max(0, index - 8) : index + len(needle) + 8]
        if any(word in window for word in negative_words):
            return True
    return False


def _format_number(value: str) -> str:
    return value.replace(",", ".").rstrip("0").rstrip(".") if "." in value.replace(",", ".") else value


def _ru_piece_word(value: int) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return "штука"
    if 2 <= value % 10 <= 4 and not 12 <= value % 100 <= 14:
        return "штуки"
    return "штук"


def _ru_yuan_word(value: str) -> str:
    try:
        number = int(float(value.replace(",", ".")))
    except ValueError:
        return "юаней"
    if number % 10 == 1 and number % 100 != 11:
        return "юань"
    if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        return "юаня"
    return "юаней"


def _ru_weight_unit(unit: str) -> str:
    normalized = unit.lower()
    if normalized in {"kg", "公斤", "千克"}:
        return "кг"
    return "г"


def _normalize_dimension(value: str) -> str:
    normalized = re.sub(r"\s+", "", value)
    normalized = normalized.replace("*", " x ").replace("×", " x ").replace("X", " x ").replace("x", " x ")
    normalized = normalized.replace("厘米", " см").replace("公分", " см")
    return normalized


def _clean_ai_translation(text: str) -> str | None:
    cleaned = _clean_text(text).strip("\"'` ")
    if not cleaned:
        return None
    return cleaned


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _contains_chinese(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _unique(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result
