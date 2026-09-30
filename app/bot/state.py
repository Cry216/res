from __future__ import annotations

from app.schemas.analysis import AnalysisResult
from app.schemas.product import CandidateProduct, ChinaSearchQueries


_last_photo_by_chat_id: dict[int, str] = {}
_last_photo_reply_message_id_by_chat_id: dict[int, int] = {}
_last_search_queries_by_chat_id: dict[int, ChinaSearchQueries] = {}
_last_analysis_by_telegram_id: dict[int, AnalysisResult] = {}
_last_candidate_results_by_telegram_id: dict[int, list[CandidateProduct]] = {}


def remember_photo(chat_id: int, file_id: str) -> None:
    _last_photo_by_chat_id[chat_id] = file_id


def remember_photo_reply_message(chat_id: int, message_id: int) -> bool:
    if _last_photo_reply_message_id_by_chat_id.get(chat_id) == message_id:
        return False

    _last_photo_reply_message_id_by_chat_id[chat_id] = message_id
    return True


def remember_search_queries(chat_id: int, search_queries: ChinaSearchQueries) -> None:
    _last_search_queries_by_chat_id[chat_id] = search_queries


def get_last_search_queries(chat_id: int) -> ChinaSearchQueries | None:
    return _last_search_queries_by_chat_id.get(chat_id)


def remember_analysis(telegram_id: int, result: AnalysisResult) -> None:
    _last_analysis_by_telegram_id[telegram_id] = result


def get_last_analysis(telegram_id: int) -> AnalysisResult | None:
    return _last_analysis_by_telegram_id.get(telegram_id)


def remember_candidate_results(telegram_id: int, candidates: list[CandidateProduct]) -> None:
    _last_candidate_results_by_telegram_id[telegram_id] = candidates


def get_last_candidate_results(telegram_id: int) -> list[CandidateProduct]:
    return _last_candidate_results_by_telegram_id.get(telegram_id, [])
