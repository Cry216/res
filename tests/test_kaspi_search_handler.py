import asyncio

from app.bot import handlers
from app.bot.product_search_state import clear_pending_product_search, get_pending_product_search
from app.domain.models import ProductCandidate, SearchResult
from app.schemas.product import KaspiProduct


class FakeUser:
    id = 42
    username = "seller"


class FakeChat:
    id = 420


class FakeTelegramFile:
    file_path = "photos/user-photo.jpg"


class FakeBot:
    async def get_file(self, file_id):
        return FakeTelegramFile()

    async def download_file(self, file_path, destination):
        destination.write_bytes(b"fake-image")


class FakePhoto:
    file_id = "photo-file-id"


class FakeMessage:
    def __init__(self, *, message_id: int = 1, with_photo: bool = False) -> None:
        self.from_user = FakeUser()
        self.chat = FakeChat()
        self.message_id = message_id
        self.answers = []
        self.bot = FakeBot()
        self.photo = [FakePhoto()] if with_photo else []

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})


class FakeCallback:
    def __init__(self, data: str, message: FakeMessage) -> None:
        self.data = data
        self.message = message
        self.from_user = FakeUser()
        self.answered = False

    async def answer(self, *args, **kwargs):
        self.answered = True


def _kaspi_product(*, image_url: str | None = "https://kaspi.example/product.jpg") -> KaspiProduct:
    return KaspiProduct(
        url="https://kaspi.kz/shop/p/rjukzak-231041270-tekstil-chernyi-122326000/",
        title="Black textile backpack",
        price_kzt=12000,
        image_url=image_url,
        category="Backpacks",
        product_code="122326000",
        availability="unknown",
        parse_status="ok",
        confidence=90,
    )


def _candidate() -> ProductCandidate:
    return ProductCandidate(
        source="1688 Image Search",
        title="Black textile backpack wholesale",
        translated_title=None,
        url="https://detail.1688.com/offer/1.html",
        image_url="https://example.com/1.jpg",
        price=18.0,
        currency="CNY",
        similarity_score=0.88,
        business_score=0.7,
        risk_flags=[],
    )


def _search_result() -> SearchResult:
    candidate = _candidate()
    return SearchResult(job_id=7, candidates=[candidate], top_candidates=[candidate], real_candidate_count=1)


def test_kaspi_link_creates_pending_search_session(monkeypatch) -> None:
    async def run():
        clear_pending_product_search(FakeUser.id)

        async def fake_parse(url):
            return _kaspi_product()

        monkeypatch.setattr("app.parsers.kaspi_parser.parse_kaspi_product", fake_parse)

        message = FakeMessage()
        await handlers._send_kaspi_product_search(message, _kaspi_product().url)

        pending = get_pending_product_search(FakeUser.id)
        assert pending is not None
        assert pending.product.title == "Black textile backpack"
        assert pending.query.detected_category == "backpack_bags"
        assert "Товар найден" in message.answers[-1]["text"]
        assert message.answers[-1]["reply_markup"] is not None

    asyncio.run(run())


def test_user_can_send_kaspi_link_then_photo(monkeypatch) -> None:
    async def run():
        clear_pending_product_search(FakeUser.id)

        async def fake_parse(url):
            return _kaspi_product()

        calls = []

        class FakeSearchService:
            async def search(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

            async def search_by_text(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

        monkeypatch.setattr("app.parsers.kaspi_parser.parse_kaspi_product", fake_parse)
        monkeypatch.setattr(handlers, "SearchService", FakeSearchService)

        link_message = FakeMessage(message_id=10)
        await handlers._send_kaspi_product_search(link_message, _kaspi_product().url)

        photo_message = FakeMessage(message_id=11, with_photo=True)
        await handlers.product_photo_handler(photo_message)

        assert calls
        assert calls[0]["input_type"] == "photo"
        assert calls[0]["image_file_path"]
        assert calls[0]["source_title"] == "Black textile backpack"
        assert calls[0]["source_category"] == "backpack_bags"

    asyncio.run(run())


def test_pressing_search_using_kaspi_photo_starts_search(monkeypatch) -> None:
    async def run():
        clear_pending_product_search(FakeUser.id)

        async def fake_parse(url):
            return _kaspi_product()

        calls = []

        class FakeSearchService:
            async def search(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

            async def search_by_text(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

        monkeypatch.setattr("app.parsers.kaspi_parser.parse_kaspi_product", fake_parse)
        monkeypatch.setattr(handlers, "SearchService", FakeSearchService)

        message = FakeMessage(message_id=20)
        await handlers._send_kaspi_product_search(message, _kaspi_product().url)
        callback = FakeCallback("pending_search:kaspiphoto", message)
        await handlers.pending_product_search_callback(callback)

        assert callback.answered
        assert calls
        assert calls[0]["image_url"] == "https://kaspi.example/product.jpg"
        assert calls[0]["source_category"] == "backpack_bags"

    asyncio.run(run())


def test_pressing_skip_photo_starts_text_fallback_when_no_kaspi_photo(monkeypatch) -> None:
    async def run():
        clear_pending_product_search(FakeUser.id)

        async def fake_parse(url):
            return _kaspi_product(image_url=None)

        calls = []

        class FakeSearchService:
            async def search(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

            async def search_by_text(self, **kwargs):
                calls.append(kwargs)
                return _search_result()

        monkeypatch.setattr("app.parsers.kaspi_parser.parse_kaspi_product", fake_parse)
        monkeypatch.setattr(handlers, "SearchService", FakeSearchService)

        message = FakeMessage(message_id=30)
        await handlers._send_kaspi_product_search(message, _kaspi_product(image_url=None).url)
        callback = FakeCallback("pending_search:skip", message)
        await handlers.pending_product_search_callback(callback)

        assert callback.answered
        assert calls
        assert calls[0]["query"]
        assert calls[0]["source_category"] == "backpack_bags"

    asyncio.run(run())
