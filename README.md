# travel-api-fastapi

Account-scoped FastAPI backend for travel places and courses. It owns the
`auth-api-nest` OIDC session, friend relationships, friend-only public-place
sharing, S3 media uploads, and static Google/Kakao/Naver map-link resolution.

- Lifecycle: `DEPLOY`
- Port: `8010`
- Auth service key: `travel`
- Public production API: `https://map.lafamila.xyz/api/*`

## Local setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
brew install exiftool
cp .env.example .env
uvicorn src.__main__:app --port 8010
```

Run the resumable photo-import worker separately from the same checkout/image:

```bash
python -m src.import_worker
```

`exiftool` is mandatory for worker metadata extraction. `ffmpeg` is required
for bounded JPEG thumbnails, including first-frame video thumbnails, and
`heif-convert` is the HEIC fallback (macOS: `brew install libheif ffmpeg`). The
Docker image contains all three tools.

Map links are parsed without a browser by default. Kakao uses Open Graph
metadata, Naver uses its server-rendered place state, and Google uses the
resolved place URL. Set `TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK=true` and run
`playwright install chromium` only when Google address/opening-hours enrichment
is required.

The auth service must have the `travel` confidential OIDC client and service
credential described in `CLAUDE.md`. The browser stores only the opaque
`teddy_travel_session` HttpOnly cookie; access tokens, refresh tokens, the OIDC
client secret, and service credentials remain in this API process.

## Administrative-region Todo memos

Each Auth account can bind one ordinary Todo memo to one administrative region.
The binding is personal to that account and is never inherited by friends or
other Travel users. Region keys use
`ISO3:ADM0|ADM1|ADM2:code`, for example `JPN:ADM2:39212345`; `code` accepts only
`[A-Za-z0-9._-]`. Travel redeems the Todo link as resource
`region:<region_key>`, capped at Todo's 255-character resource ID limit.

The browser-facing contract is:

```text
GET    /api/regions/{region_key}/todo-memo/binding
POST   /api/regions/{region_key}/todo-memo/binding  {"key":"tmlk_..."}
DELETE /api/regions/{region_key}/todo-memo/binding?linkId={linkId}
GET    /api/regions/{region_key}/todo-memo?linkId={linkId}
PUT    /api/regions/{region_key}/todo-memo?linkId={linkId}  {"content":"...","baseRevision":"..."}
GET    /api/regions/{region_key}/todo-memo/images/{attachmentId}?linkId={linkId}
```

Binding GET/POST returns `{"connected":boolean,"linkId":string|null}`. Memo
GET/PUT returns Todo's `{id,title,content,revision}` contract. POST, PUT, and
DELETE require `X-Travel-Memo: 1` and an exact `Origin` listed in
`TRAVEL_TODO_MEMO_TRUSTED_ORIGINS`. All responses are private/no-store and
`nosniff`; image proxying permits only Todo's documented PNG, JPEG, WebP, and
GIF content types. Content, image, and detach calls must echo the non-secret
UUID `linkId` returned by binding GET. A changed binding returns `409` rather than
switching a stale editor to the replacement memo. POST also returns `409` while
any binding exists; detach the exact current link before redeeming another key.

Travel uses the current server-held session access token on every Todo call.
The deployed Auth identity is exactly service key `travel`, audience
`service:travel`, and OIDC scope `openid profile email service.permission`;
`map` is only the production domain and is not an Auth service key. Todo checks
that signed service/account identity and current Todo editor authority on every
read, write, and image request. Neither `AUTH_SERVICE_KEY_ID` nor a separate
Todo service credential participates in this flow.

For local development, run the canonical Todo dev-prod API at
`http://127.0.0.1:20024`, keep the UI on `http://localhost:3043` (or the
configured `127.0.0.1` origin), and have the dev-only Next rewrite forward its
same-origin `/api/regions/...` request to FastAPI `:8010`. Production uses
`TRAVEL_TODO_MEMO_ORIGIN=https://todo.lafamila.xyz` and trusted browser origin
`https://map.lafamila.xyz`; clients still call same-origin `/api` through the
Travel gateway.

Generate one persistent Fernet key per deployment and place it only in the API
`.env`/secret store:

```bash
.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Set the result as `TRAVEL_TODO_MEMO_ENCRYPTION_KEY`. The API starts and all
existing Travel routes remain operable while this value is blank; creating or
opening memo bindings then fails closed with `503`. Do not rotate or remove a
configured key until existing encrypted bindings have been migrated or detached.

`DELETE` removes only the exact matching local encrypted binding in Travel. It
does not revoke the authoritative Todo link. To prevent the credential from
working and release the Todo resource binding, revoke the link in Todo. A lost
redeem response or local storage failure likewise requires Todo-side revoke and
a newly minted key.

At startup the schema is extended idempotently. If legacy places, reviews, or
courses have no account metadata, the API searches auth for the exact
`TRAVEL_LEGACY_OWNER_LOGIN_ID` (default `lafamila`) and migrates those rows. A
missing or non-unique exact account match fails startup instead of assigning
legacy data to the wrong owner.

## Stored place source identity

Place create, read, and update payloads include nullable `sourceProvider` and
`sourcePlaceId` fields. Supported providers are `google`, `kakao`, `naver`,
`nol`, and `photon`. Supply both fields together, or leave both `null`:

```json
{
  "name": "Saved place",
  "latitude": 37.5,
  "longitude": 127.0,
  "sourceProvider": "naver",
  "sourcePlaceId": "2061355349"
}
```

Source identity is scoped to the owning Auth account. Repeating a create for
the same active `(owner, sourceProvider, sourcePlaceId)` returns the existing
canonical place without applying the retry payload or attaching its media.
Another owner may save the same provider place independently. Updates that
omit the two fields preserve the stored identity; clearing identity requires
setting both fields to `null`.

Soft deletion releases the active identity, so a later create makes a new
active row rather than silently restoring deleted history. Restoring or
updating a row to an identity already held by another active place for that
owner returns `409`. Places without source identity remain distinct even when
their coordinates or addresses match; this API never deduplicates by proximity
and never invents or backfills provider IDs. Legacy rows and photo-import
creates default to `sourceProvider=null` and `sourcePlaceId=null`, while import
merges leave any existing stored identity unchanged.

## Place discovery

All discovery routes require an authenticated Travel session. Photon remains
the default provider:

```text
GET /api/places/discover?q=...&provider=photon&lat=...&lng=...
```

`provider` defaults to `photon`, and `lat`/`lng` may be supplied together to
bias Photon ranking without restricting results to that area. Photon keeps the
configured `TRAVEL_PLACE_DISCOVERY_RESULT_LIMIT` (default 6).

NOL keyword search is explicit:

```text
GET /api/places/discover?provider=nol&q=...&offset=0
```

NOL uses the anonymous, read-only `SearchPois` operation. `offset` is NOL-only,
must be nonnegative, and is sent as the upstream `from` value. Every NOL keyword
request has a fixed page size of 20, matching the captured `0`, `20`, `40`
pagination workflow, and returns up to 20 results. Clients should offer "load
more" only when the returned page has 20 items. NOL keyword results are
score-ranked; optional `lat`/`lng` are accepted
for request-shape compatibility but do not change NOL keyword ranking.

Regional candidates use:

```text
GET /api/places/region-recommendations?lat=...&lng=...&radiusKm=...&areaName=...
```

This legacy route keeps its array response, but its NOL candidates now use a
shared durable snapshot. The envelope routes accept the same query parameters
and authentication:

```text
GET  /api/places/region-recommendations/snapshot
POST /api/places/region-recommendations/refresh
```

Both return `{places: PlaceDiscoveryResult[], fetchedAt: ISO-UTC, stale:
boolean}`. Refresh requires `X-Travel-Recommendations: 1`. The server derives a
canonical key from normalized primary/additional anchors, radius, area name,
and its NOL provider version; clients do not choose cache IDs. Snapshots are
public/shared across Travel accounts and remain fresh for 30 days, including a
successful empty list.

Missing or expired GETs refresh through the existing NOL user/upstream limits
while bypassing the short process cache. Fresh DB reads spend neither budget.
Identical refreshes share a DB lease across API workers and replace the full
candidate array atomically. A failed or partial upstream attempt preserves the
last successful list and `fetchedAt`; that attempt returns `stale: true`.
Expired data observes a short failure cooldown before an automatic retry, while
an explicit refresh may retry immediately and still obeys normal rate limits.
A failed forced refresh does not make a less-than-30-day snapshot ineligible
for later normal GETs.

The compatible multi-anchor form repeats `point=lat,lng`:

```text
GET /api/places/region-recommendations?lat=...&lng=...&radiusKm=...&point=...,...&point=...,...&areaName=...
```

`lat`/`lng` remain the required primary anchor. Up to four `point` values may be
added, for at most five anchors total. Coordinates accept signed decimal values,
must be finite, and use latitude `[-90, 90]` and longitude `[-180, 180]` bounds.
The API rejects malformed values and more than four repeated values. It
normalizes coordinates to seven decimal places, removes duplicates including
the primary anchor, and canonicalizes additional-point order for stable caching.

`radiusKm` is required, must be greater than 0, and has an API maximum of 50 km.
The NOL upstream does not document a maximum; 50 km is this API's fair-use and
result-quality bound. Each anchor requests a 20-item NOL pool, then the API
verifies every returned coordinate is within `radiusKm` of that anchor. Results
from all anchors are merged and deduplicated by NOL ID. Live anonymous
validation on 2026-11-30 confirmed that `lat`/`lon`/`distance` works with
`sortBy=distance`; the same distance request with `sortBy=score` returned an
upstream GraphQL error, so score ranking is reserved for text searches.

`areaName` is optional (2-80 characters). The web client includes an eligible
area name when a user explicitly selects a region and when it reuses that whole
small-region query after a pan because the region still fits in view. Focused
pan/viewport queries omit it and let their anchors and radius define the scope.
When a name is supplied, the API adds one bounded 20-item score-ranked text
search for the whole request, merges and deduplicates it with nearby candidates,
and intentionally does not discard area-name matches outside the search circles.
The frontend must apply exact point-in-polygon containment before display;
`areaName` search may contain text matches outside the selected polygon.

Single-anchor ordering remains review score, distance, then ID. Multi-anchor
ordering assigns every candidate to its nearest anchor, sorts each anchor bucket
by the same review score/distance/ID rule, and round-robins the buckets. This
keeps all candidates while allowing the first page to represent different
anchors even when the highest-scoring station has several nearby results.

Cold multi-anchor requests run at most three NOL calls concurrently. Every
actual upstream call consumes the upstream fair-use budget. A worst-case request
is bounded to five nearby searches, one optional area-name search, and four
review calls: review resources are split into batches of at most 30. A durable
refresh is successful only when all requested anchors and optional area/review
calls complete; partial results never replace a previous good snapshot. Any
upstream or local 429 remains subject to the existing rate-limit contract.
Normalized queries also retain the short process TTL/LRU cache and in-flight
coalescing beneath the 30-day DB snapshot; forced/expired durable refreshes
bypass that short cache. Reordered additional points share a key, while
genuinely different point sets do not collide.

Both NOL branches use the same result shape:

```json
{
  "id": "nol:...",
  "name": "...",
  "address": null,
  "areaName": "...",
  "thumbnailUrl": null,
  "coverImageUrl": null,
  "primaryType": "food|coffee|bar|culture|nature|shopping|stay|other",
  "latitude": 0,
  "longitude": 0,
  "rating": 4.6,
  "reviewCount": 7
}
```

For places with a NOL photo, `thumbnailUrl` and `coverImageUrl` contain HTTPS
CDN links for the square preview and larger photo. Both fields are nullable.

NOL search does not provide a street address, so `address` remains `null`;
`areaName` is display metadata and must not be promoted to an address. Rating
and review count are optional. Region refreshes make bounded public review
summary lookups and use them to rank reviewed candidates. If that enrichment
fails, the refresh keeps the prior durable snapshot instead of publishing a
new partial list.

The anonymous, user-facing search/detail flow was checked again on 2026-12-01.
`SearchPois("호시노 커피")` returned POI ID
`2265a78f-383f-47c8-aed2-fce410fc22ed`, which exactly matches the public Triple
restaurant detail URL. That detail page visibly contains a real street address,
while the observed `SearchPois` selection still has no address. The current page
redirects to a challenged `tour.yanolja.com` route before an ordinary anonymous
detail-data request can be captured, so there is no observed stable detail API
contract to call from this service. It does not guess GraphQL fields/endpoints,
scrape challenged HTML, or replay credentials. If a stable public detail request
is observed later, its directly associated address should take precedence over
reverse geocoding.

After a user selects one place, the authenticated registration flow can resolve
that coordinate separately:

```text
GET /api/places/reverse-address?lat=...&lng=...
```

The response is always `{"address": string|null}`. The endpoint calls the
`/reverse` sibling of `TRAVEL_PLACE_DISCOVERY_URL` (the default is Photon's
worldwide public `/reverse` endpoint), uses a separately configurable bounded
timeout plus the same per-account and upstream-miss rate limits, in-flight
request coalescing, and TTL/LRU cache settings as place discovery. It accepts
one coordinate pair only and is intended for an explicit place click, not
autocomplete, map sweeps, or bulk enrichment. A valid upstream response with no
usable address returns `null`; timeout, rate-limit, and upstream failures remain
distinct HTTP errors.

The default `TRAVEL_PLACE_DISCOVERY_URL=https://photon.komoot.io/api` uses
Photon's public demo service. Its operator permits reasonable project use but
does not guarantee availability and may throttle extensive traffic. The API
therefore applies a short timeout, a bounded in-memory TTL cache, a per-account
request limit, and an application-wide upstream-miss limit. Configure a private
Photon-compatible endpoint before higher-volume or availability-sensitive use;
all discovery settings are listed in `.env.example`. The reverse endpoint uses
its own bounded timeout; it and the NOL provider reuse the discovery cache,
result-miss, and per-account fair-use settings and never accept an upstream URL
or GraphQL body from clients.

The observed NOL Day 1 recommendation and trip-plan operations require a trip
ID from a logged-in personalized flow. No documented, legitimately public
shared-trip API was found, so this service does not expose a trip/day endpoint
or attempt arbitrary trip IDs. Travel authentication alone does not grant NOL
trip access. A separate endpoint requires a verified public-share contract from
NOL before it can be implemented without NOL credentials.

## Authorization model

- `visitor`: session and access-application endpoints only.
- `user`: own places/courses; friends' public places and reviews.
- `admin`: `user` access plus Google/Kakao/Naver map-link crawling.
- `admin` and `superadmin`: all `/api/imports` photo-import operations.
- `superadmin`: unrestricted travel data management and crawling.
- Public places are visible only to accepted friends, not to arbitrary users.
- Courses remain private to their owner; stops may reference own places or an
  accepted friend's public places.
- Region Todo memo bindings are private to the current account and are never
  shared through place friendship or visibility.
- Place deletion is soft: reviews, media, and course stop references remain
  intact. Owners can list/restore their deleted places; superadmins can manage
  all deleted places.

## Photo import playground API

Import batches and jobs are persisted in MariaDB; originals and browser-ready
HEIC previews are staged in S3. The API process only enqueues work. Exactly one
worker claims jobs atomically and holds a MariaDB advisory lock while it runs.
Local imports are disabled unless `TRAVEL_IMPORT_LOCAL_ROOT` and
`TRAVEL_IMPORT_OUTPUT_ROOT` are configured; requests use paths relative to the
allowlisted root and originals are copied, never moved.

All routes below require `admin` or `superadmin`:

- `GET/POST /api/imports`
- `POST /api/imports/{id}/files` (multipart `files`, individual files or ZIP)
- `POST /api/imports/{id}/process`, `GET/DELETE /api/imports/{id}`
- `GET /api/imports/{id}/manifest`
- `GET /api/imports/{id}/assets/{assetId}/preview`
- `GET /api/imports/{id}/assets/{assetId}/thumbnail`
- `PATCH /api/imports/{id}/assets/{assetId}`
- `POST /api/imports/{id}/assets/unassign`
- `POST /api/imports/{id}/clusters`
- `PATCH /api/imports/{id}/clusters/{clusterId}`
- `POST /api/imports/{id}/clusters/{clusterId}/reviews`
- `PATCH/DELETE /api/imports/{id}/reviews/{reviewId}`
- `POST /api/imports/{id}/clusters/{clusterId}/assets/assign`
- `POST /api/imports/{id}/clusters/merge`
- `POST /api/imports/{id}/clusters/split`
- `POST /api/imports/{id}/validate`
- `POST /api/imports/{id}/publish`

Batch detail and manifests expose cluster review drafts in the top-level
`reviewDrafts` array. A cluster may have multiple drafts, and each draft may
link multiple assets from that same cluster.

Session helpers are `POST /api/session/import-access-application` (requests the
`admin` permission with a Korean rationale), `GET` on the same path for status,
and `POST /api/session/refresh` to force OIDC token refresh. The existing
`POST /api/session/service-application` continues to request `user`.

Publishing is off by default. Development uses LocalStack with
`STORAGE_BACKEND=localstack`; production uses the pre-created private R2 bucket
with `STORAGE_BACKEND=r2`. Persistent rows store `travel_media` IDs and object
keys, while API responses resolve them to short-lived read URLs. Set
`TRAVEL_IMPORT_PUBLISH_ENABLED=true` only in production after final storage and
database configuration is verified. Incomplete
review drafts are validation warnings and are omitted from review publishing;
their photos remain attached to the place. The importer never generates rating
or review text.

## Test

```bash
python -m unittest discover -s tests
```

## Docker

The canonical Synology build, remove, run, and Nginx gateway commands are in
[`docs/synology-deployment.md`](docs/synology-deployment.md).

```bash
docker build -t travel-api-fastapi .
docker run --rm --env-file .env -p 8010:8010 travel-api-fastapi
docker run --rm --env-file .env travel-api-fastapi python -m src.import_worker
```

The image includes Playwright Chromium for the optional Google fallback and
uses `GET /docs` for its liveness check. MySQL/MariaDB and LocalStack/R2 remain
external dependencies configured through `.env.example`.
