# ShopZen AI

ShopZen is an AI-assisted shopping discovery app built with **FastAPI, Python, a single-page HTML/CSS/JavaScript frontend, and Groq's OpenAI-compatible API**.

## What it does

- Conversational product discovery and preference clarification
- Product-category and garment relevance filtering
- Retailer product-page discovery for supported Indian shopping sites
- Verified price extraction from product metadata and embedded product JSON
- Retailer-owned search links when an exact product page or price cannot be verified
- Daily price observations collected only from verified retailer prices
- Login, wishlist, conversation history, image search and group shopping features

## Reliability and upstream safety

- Retailer/search HTTP responses are limited to 8 MB and cross-domain redirects are rejected.
- Live retailer result caching is bounded to 200 product queries per process.
- Fashion price confidence is calculated from the verified retailer product-page title rather than a shortened search snippet.
- Regression tests cover upstream redirect handling, response-size limits, bounded caching, and exact fashion product-page matching.

## Live price availability

Retailer pages may block automated requests, require JavaScript, or omit structured price metadata. In those cases ShopZen returns an unavailable price and a retailer-owned search link. This is intentional: a missing price is preferable to an invented or mismatched price. Official retailer API integrations require valid credentials, supported API scopes, and compliance with each retailer's terms.

## Account and security basics

- New accounts require a password of at least 8 characters (maximum 256).
- Login does not create accounts automatically; use the Sign Up tab to register.
- Configure a stable, random `SHOPZEN_APP_SECRET` in Render so signed sessions remain valid across restarts.
- Retailer price lookups are rate-limited per signed-in user to protect the service and upstream retailers.

## Price-trust rules

ShopZen deliberately separates three outcomes:

1. **Price verified** — a retailer-owned product URL, a sufficiently strong exact-title/variant match, and a positive numeric INR price were all validated.
2. **Product found, price unavailable** — an exact matching product page was found, but no reliable price was exposed.
3. **Search link only** — ShopZen could not verify a matching product page.

Search-result prices are never borrowed from neighbouring products. AI-generated estimates and static catalogue values are not presented as current prices. Price history contains observed retailer prices only; predictions are not fabricated.

Retailers can block automated requests, require JavaScript or session cookies, or change their page structure. Therefore, a price is not guaranteed for every retailer or every product. A retailer search link is provided when price extraction is unavailable.

## Run locally

Python 3.10+ is recommended.

```bash
git clone https://github.com/venkychichula/shopzen.git
cd shopzen
python -m pip install -r requirements.txt
```

Set the Groq API key:

**Windows PowerShell**
```powershell
$env:GROQ_API_KEY="your_groq_api_key"
python index.html.py
```

**macOS / Linux**
```bash
export GROQ_API_KEY="your_groq_api_key"
python index.html.py
```

The app starts Uvicorn and prints the local URL. The default local port is 8080; the `PORT` environment variable is honoured for hosted deployments.

## Render deployment

Configure the Render service with:

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `python index.html.py`

Required environment variable:

- `GROQ_API_KEY`

Recommended environment variables:

- `SHOPZEN_APP_SECRET` — a long, random secret used to sign login tokens
- `SHOPZEN_STORE_FILE` — path to the JSON data file

For durable user data and price observations across Render restarts, attach a persistent disk and set `SHOPZEN_STORE_FILE` to a path on that disk (for example, `/var/data/agent_store.json` when the disk is mounted at `/var/data`). Without persistent storage, local JSON data can be lost when the service restarts or redeploys.

## Tests

Run the backend regression tests:

```bash
python -m py_compile index.html.py
python -m unittest discover -s tests -v
```

GitHub Actions runs these checks on pushes and pull requests to `main`.

## Current limitations

- Retailer price availability depends on what each retailer exposes to automated requests.
- Some product pages render price only in browser-side JavaScript or require an authenticated session.
- Price history builds over time from repeated verified checks; it is not retroactively reconstructed.
- Do not treat a retailer search link as a verified product page or price quote.


## Modular AI engine (initial release)

The first modular AI engine foundation lives in `shopzen_engine/`. It adds deterministic request classification, task-plan primitives, a cloud/local OpenAI-compatible model gateway, an autonomy permission policy, and non-secret diagnostics at `/engine/status`.

- Existing Groq remains the default cloud provider.
- Optional local inference is enabled only by setting `SHOPZEN_LOCAL_BASE_URL` (for example, an Ollama OpenAI-compatible endpoint). Render will not attempt localhost unless explicitly configured.
- Configure `SHOPZEN_LOCAL_MODEL` (default `qwen3:4b-instruct`), `SHOPZEN_LOCAL_API_KEY` (default `ollama`), and `SHOPZEN_LOCAL_TIMEOUT` (default 20 seconds) when using a local endpoint.
- `SHOPZEN_CLOUD_MODELS` can override the comma-separated cloud model fallback list.
- `SHOPZEN_AGENT_AUTONOMY` accepts `assisted`, `controlled`, or `autonomous`. Autonomous execution is limited by policy: purchases, payments, account changes and destructive/consequential actions require explicit approval.

See [docs/AI_ENGINE_BLUEPRINT.md](docs/AI_ENGINE_BLUEPRINT.md) for the staged architecture and acceptance criteria. This initial release does not yet execute autonomous agents or add vector storage; those are later phases.
