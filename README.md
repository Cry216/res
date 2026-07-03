# Kaspi China Product Finder AI

SaaS-ready backend foundation for a Telegram-first product research tool for Kaspi sellers.

The system accepts one public Kaspi product link, parses public product data, builds a product fingerprint, searches for China product candidates, estimates similarity and preliminary margin, saves history, and returns a seller-focused verdict in Russian.

## Boundaries

- Public pages only.
- No Kaspi login, password, SMS, cookies, or private account data.
- No captcha bypass, proxy rotation, or account automation.
- Candidate matching is a preliminary estimate, not a guaranteed exact match.
- If automatic search is blocked, the bot keeps a safe manual candidate-link comparison flow.
- Catalog and search URLs are manual fallback links, not product candidates.
- Telegram candidate results show only validated direct product URLs from AliExpress, Alibaba, or 1688.

## Main Parts

- Telegram bot: `app/bot`
- FastAPI API: `app/api`
- DB/history/export: `app/db`, `app/services/export_service.py`
- SaaS product search use-case: `app/services/search_service.py`
- Category-aware search query builder: `app/services/search_query_builder.py`
- Product search domain logic: `app/domain`
- Product search providers: `app/providers`
- Kaspi public parser: `app/parsers/kaspi_parser.py`
- Product fingerprinting: `app/services/search/product_fingerprint.py`
- Search providers: `app/services/providers`
- Direct public collectors: `app/services/aliexpress_collector.py`, `app/services/alibaba_collector.py`, `app/services/collector_1688.py`
- Matching/image similarity: `app/services/matching_service.py`, `app/services/image_similarity.py`, `app/services/image_similarity_service.py`
- Margin/risk/scoring: `app/services/margin_calculator.py`, `app/services/risk_service.py`, `app/services/scoring_service.py`

## Product Search Pipeline

The newer product-search flow accepts a Telegram photo, generic product link, image URL, or product text. The aiogram handler only prepares Telegram input and delegates to `SearchService`.

For best results, send a Kaspi link first and then a close-up product photo. The bot stores a short pending search session, shows the parsed product summary, and lets the user either send their own photo, use the parsed Kaspi photo, skip the extra photo, or cancel.

Pipeline:

1. Check the user's daily limit with `UsageService`.
2. Create a `search_jobs` record.
3. Prepare the image when the input is a Telegram photo.
4. Call configured providers:
   - `SerpApiGoogleLensClient` for Google Lens results.
   - `Provider1688ImageSearchClient` for an adaptable third-party 1688 image/text search API.
5. Continue if one provider fails and the other returns results.
6. Normalize all provider responses into `ProductCandidate`.
7. Validate direct product URLs and reject catalog/search/manual fallback URLs.
8. Deduplicate in `app/domain/deduplication.py`.
9. Optionally rerank candidate images with CLIP through `ImageSimilarityService`.
10. Score similarity/business value in `app/domain/scoring.py`.
11. Save results, API usage, and feedback.
12. Return Telegram cards with Open product, Show more, and Bad match buttons.

`SearchQueryBuilder` creates category-aware marketplace queries from title, URL, category, brand, color, and attributes. It currently handles shoes, backpacks/bags, clothing, electronics, home/kitchen, and toys. Unknown categories use the cleaned title and mark `unknown_category`; they are not forced into a wrong generic category.

SerpAPI Google Lens requires an image URL. Telegram photo searches pass a temporary Telegram file URL to SerpAPI and a downloaded local file to the 1688 client. Do not log these URLs because Telegram file URLs contain the bot token.

## Required Environment Variables

Core:

- `BOT_TOKEN`
- `DATABASE_URL`
- `REDIS_URL`
- `DEFAULT_DAILY_SEARCH_LIMIT`
- `SEARCH_TIMEOUT_SECONDS`
- `MAX_RESULTS_PER_PROVIDER`
- `ENVIRONMENT`
- `ENABLE_CLIP_RERANKING`
- `CLIP_MODEL_NAME`
- `CLIP_PRETRAINED`
- `IMAGE_DOWNLOAD_TIMEOUT_SECONDS`
- `IMAGE_DOWNLOAD_MAX_BYTES`

Provider credentials:

- `SERPAPI_API_KEY` for SerpAPI Google Lens. `SERPAPI_KEY` is still accepted for backward compatibility.
- `API_1688_BASE_URL` for the third-party 1688 provider endpoint.
- `API_1688_KEY` for the third-party 1688 provider key.

Existing Kaspi/China-search settings are still supported:

- `CHINA_SEARCH_PROVIDER`
- `USE_DIRECT_SCRAPING_FALLBACK`
- `APIFY_TOKEN`
- `APIFY_ALIEXPRESS_ACTOR`
- `APIFY_ALIBABA_ACTOR`
- `APIFY_1688_ACTOR`
- `USD_TO_KZT`
- `CNY_TO_KZT`

If provider keys are missing, the bot returns empty provider results gracefully instead of crashing.

## Optional CLIP Visual Reranking

CLIP reranking is disabled by default:

```env
ENABLE_CLIP_RERANKING=false
CLIP_MODEL_NAME=ViT-B-32
CLIP_PRETRAINED=laion2b_s34b_b79k
IMAGE_DOWNLOAD_TIMEOUT_SECONDS=10
IMAGE_DOWNLOAD_MAX_BYTES=5000000
```

When disabled, the bot does not import `torch` or `open_clip`, and the normal provider, URL filtering, parsing, deduplication, and scoring pipeline keeps working.

To enable visual reranking later, install the optional heavy dependencies separately:

```powershell
pip install torch torchvision open_clip_torch
```

Then set:

```env
ENABLE_CLIP_RERANKING=true
```

`ImageSimilarityService` downloads the original product image and candidate image with timeouts, byte limits, public-network URL checks, image content-type checks, redirect validation, and Pillow image validation. If CLIP dependencies are missing, the model cannot load, or an image cannot be downloaded safely, the search continues with the existing conservative scoring and logs `clip_failed_fallback_used=true`.

Keep `ENABLE_CLIP_RERANKING=false` for most local development and small deployments unless you have enough CPU/RAM for model inference. CUDA is used only when available; CPU fallback is supported.

Tests do not require a real CLIP model. SearchService tests inject mocked image similarity services to verify reranking behavior without installing heavy ML packages.

## Database Tables

The app uses SQLAlchemy async models and calls `Base.metadata.create_all()` on bot startup through `init_db()`. This creates the product-search tables for local development:

- `users`
- `search_jobs`
- `search_results`
- `api_usage`
- `feedback`

Production deployments should add Alembic migrations before managing existing live schemas.

## Adding A New Product Search Provider

Add a client under `app/providers` that implements the `ProductSearchProvider` protocol:

- `search_by_image(image_url: str)`
- `search_by_image_file(file_path: str)`
- `search_by_text(query: str)`

Normalize every result into `app.domain.models.ProductCandidate`, keep request construction separate from response parsing, and let `SearchService` handle scoring, deduplication, usage tracking, and graceful degradation.

## Current Limitations

- SerpAPI Google Lens needs a reachable image URL.
- Product text search depends on a configured 1688 provider that supports keyword search.
- The 1688 client supports common response shapes, but each real provider may need small parser/request adjustments.
- Business score is intentionally `None` when there is not enough price, supplier, MOQ, or margin data.
- CLIP visual reranking is optional and best-effort. If disabled or unavailable, fallback scoring is conservative and does not fake high visual similarity.
- Redis is optional. If Redis is unavailable, the cache falls back to in-memory development storage.

## Search Modes

`CHINA_SEARCH_PROVIDER=mock`

Local development mode. Returns non-clickable demo candidates without network calls. Mock mode is for local checks only and does not return real China product links.

`CHINA_SEARCH_PROVIDER=direct`

Best-effort public discovery through the existing collectors. Direct mode opens public marketplace search pages, scans visible product-card anchors, scans all page anchors, and falls back to HTML/embedded-link extraction. AliExpress, Alibaba, and 1688 can show protection pages or require login; the code reports blocked/empty/login statuses and does not bypass them. Direct mode only shows candidates when a real direct product URL is extracted and validated.

`CHINA_SEARCH_PROVIDER=apify` or `CHINA_SEARCH_PROVIDER=serpapi`

Skeleton provider modes for later stable SaaS automatic product discovery. They are not required for local runs. If not configured and `USE_DIRECT_SCRAPING_FALLBACK=true`, the app can fall back to direct public collectors.

## Candidate URL Rules

Candidate links must be direct product pages:

- AliExpress: `https://www.aliexpress.com/item/<numeric_id>.html`
- Alibaba: `https://www.alibaba.com/product-detail/...`
- 1688: `https://detail.1688.com/offer/<numeric_id>.html`

The bot rejects search/catalog pages, mock/demo/test/fake/placeholder URLs, and obvious placeholder IDs. Search URLs are still generated, but they are shown only under `Ссылки для ручного поиска`.

Automatic extraction is intentionally best-effort. If public cards are not visible, or a marketplace returns a protection/login/empty page, the bot falls back to manual search links instead of fabricating product candidates. For stable SaaS production, add provider-first data sources such as Apify actors, SerpAPI, or dedicated marketplace data providers, then keep this direct mode as a safe fallback.

## Local Setup

```powershell
cd C:\Users\khami\Research_Products
.\.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m compileall app run_bot.py
```

Create `.env.local` from `.env.example` and set only your local values.

### 1688 Browser Session

By default, the 1688 chat automation opens Chrome with a local per-Telegram-user profile under `browser_profiles/client_<telegram_id>`. After manual login, run `/supplier_1688_status`; the bot snapshots cookies into that profile so later `/negotiate_1688` runs can reuse the session.

To use an already logged-in Brave profile, close all Brave windows first and set:

```env
SUPPLIER_1688_BROWSER=brave
SUPPLIER_1688_BROWSER_EXECUTABLE_PATH=C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe
SUPPLIER_1688_USER_DATA_DIR=C:\Users\<you>\AppData\Local\BraveSoftware\Brave-Browser\User Data
SUPPLIER_1688_PROFILE_DIRECTORY=Default
```

Only use `SUPPLIER_1688_USER_DATA_DIR` with a browser profile you control. If Brave is already open, Chromium will usually report the profile as locked.
When the existing Brave profile is locked, `SUPPLIER_1688_FALLBACK_MANAGED_PROFILE_ON_LOCK=true` lets the bot open its own managed profile instead of failing immediately. That fallback profile may still need a one-time 1688 login.

## Run Telegram Bot

```powershell
python run_bot.py
```

To test the product-search integration locally:

1. Set `BOT_TOKEN`.
2. Set `SERPAPI_API_KEY` for Google Lens searches.
3. Optionally set `API_1688_BASE_URL` and `API_1688_KEY`.
4. Keep `ENABLE_CLIP_RERANKING=false` unless you installed optional CLIP dependencies.
5. Start the bot and send a Kaspi product link.
6. Send a clear close-up photo, or press Search using Kaspi photo / Skip photo and search now.
7. Verify that cards include Open product, Show more, and Bad match buttons.

## Run API

```powershell
uvicorn app.api.main:app --reload
```

Health check:

```powershell
curl http://127.0.0.1:8000/health
```

Run 1688 auth-link placeholder server:

```powershell
.\.venv\Scripts\python.exe -B run_auth_server.py
```

Open a generated link:

```powershell
http://localhost:8000/auth/1688/<token>
```

Create analysis:

```powershell
curl -X POST http://127.0.0.1:8000/analyses `
  -H "Content-Type: application/json" `
  -d "{\"telegram_id\":123,\"username\":\"seller\",\"kaspi_url\":\"https://kaspi.kz/shop/p/...\"}"
```

History:

```powershell
curl http://127.0.0.1:8000/analyses/123
```

## Debug

```powershell
python scripts/debug_collectors.py
python scripts/debug_candidate_detail.py
python scripts/debug_url_validator.py
python scripts/debug_provider_search.py
```

## Tests

```powershell
python -m pytest
```

The minimal suite covers product-search scoring, deduplication, SerpAPI response normalization, SearchService provider degradation, URL filtering, and mocked CLIP reranking behavior. It runs with CLIP disabled and does not require `torch` or `open_clip`.

## Git

```powershell
git status
git add .
git commit -m "Improve direct product link extraction for China candidates"
git push
```
