from __future__ import annotations

import logging
import math
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pymysql.err import IntegrityError

from ..auth_utils import get_current_user, require_admin
from ..connectors import get_db_connection
from ..schemas import (
    GoogleMapsLinkResolution,
    MapLinkResolution,
    PlaceDiscoveryResult,
    RegionRecommendationSnapshotResponse,
    ReverseAddressResponse,
    ResolveGoogleMapsLinkRequest,
    ResolveMapLinkRequest,
    TravelPlace,
    TravelPlaceCreateRequest,
    TravelPlaceUpdateRequest,
    TravelReview,
    TravelReviewCreateRequest,
)
from ..services.authorization import (
    are_friends,
    can_manage_place,
    can_review_place,
    can_view_place,
)
from ..services.media import (
    attach_media,
    cleanup_unreferenced_media,
    resolve_media_urls,
)
from ..services.place_links import (
    PlaceLinkError,
    PlaceLinkResult,
    detect_map_provider,
    resolve_place_link as resolve_supported_place_link,
)
from ..services.place_discovery import (
    PlaceDiscoveryRateLimitError,
    PlaceDiscoveryTimeoutError,
    PlaceDiscoveryUnavailableError,
    get_nol_place_discovery_service,
    get_place_discovery_service,
    normalize_region_anchors,
)
from ..services.region_recommendation_snapshots import (
    get_region_recommendation_snapshot_service,
)
from ..services.storage import is_managed_object_url
from ..utils import dump_json, generate_id, parse_json_list, to_mysql_datetime

router = APIRouter(prefix="/api/places", tags=["places"])
logger = logging.getLogger(__name__)

PLACE_COLUMNS = """
    id, name, category, latitude, longitude, address, description,
    opening_hours, special_notes, cover_image_url, photo_urls_json,
    cover_media_id, photo_media_ids_json, tags_json,
    owner_account_id, owner_login_id, owner_name, owner_email, visibility,
    expectation, source_provider, source_place_id, deleted_at, created_at, updated_at
"""
REVIEW_COLUMNS = """
    id, place_id, rating, headline, body, visited_at, photo_urls_json,
    photo_media_ids_json,
    author_account_id, author_login_id, author_name, author_email,
    created_at, updated_at
"""
SOURCE_IDENTITY_CONFLICT_DETAIL = (
    "An active place already uses this source identity for the owner"
)


def _validate_external_urls(urls: list[str | None]) -> None:
    if any(is_managed_object_url(url) for url in urls):
        raise HTTPException(
            status_code=400,
            detail="Managed uploads must be referenced by media ID, not by access URL",
        )


def _map_review(row: dict, cursor) -> TravelReview:
    media_ids = parse_json_list(row.get("photo_media_ids_json"))
    external_photo_urls = parse_json_list(row.get("photo_urls_json"))
    return TravelReview(
        id=row["id"],
        placeId=row["place_id"],
        rating=row["rating"],
        headline=row["headline"],
        body=row["body"],
        visitedAt=row["visited_at"].isoformat() if row["visited_at"] else None,
        photoUrls=(
            resolve_media_urls(cursor, media_ids) + external_photo_urls
        ),
        photoMediaIds=media_ids,
        externalPhotoUrls=external_photo_urls,
        createdAt=row["created_at"].isoformat(),
        updatedAt=row["updated_at"].isoformat(),
        authorAccountId=row["author_account_id"],
        authorLoginId=row["author_login_id"],
        authorName=row["author_name"],
        authorEmail=row.get("author_email"),
    )


def _map_place(
    row: dict,
    cursor,
    reviews: list[TravelReview] | None = None,
    review_media_ids: set[str] | None = None,
    review_count: int = 0,
) -> TravelPlace:
    cover_media_id = row.get("cover_media_id")
    excluded_media_ids = review_media_ids or set()
    photo_media_ids = [
        media_id
        for media_id in parse_json_list(row.get("photo_media_ids_json"))
        if media_id not in excluded_media_ids
    ]
    external_photo_urls = parse_json_list(row.get("photo_urls_json"))
    cover_media_urls = (
        resolve_media_urls(cursor, [cover_media_id]) if cover_media_id else []
    )
    return TravelPlace(
        id=row["id"],
        name=row["name"],
        category=row["category"],
        latitude=row["latitude"],
        longitude=row["longitude"],
        address=row["address"],
        description=row["description"],
        openingHours=row["opening_hours"],
        specialNotes=row["special_notes"],
        coverImageUrl=cover_media_urls[0] if cover_media_urls else row["cover_image_url"],
        photoUrls=(
            resolve_media_urls(cursor, photo_media_ids) + external_photo_urls
        ),
        coverMediaId=cover_media_id,
        photoMediaIds=photo_media_ids,
        tags=parse_json_list(row.get("tags_json")),
        visibility=row["visibility"],
        expectation=row.get("expectation") or "ordinary",
        sourceProvider=row.get("source_provider"),
        sourcePlaceId=row.get("source_place_id"),
        ownerAccountId=row["owner_account_id"],
        ownerLoginId=row["owner_login_id"],
        ownerName=row["owner_name"],
        ownerEmail=row.get("owner_email"),
        externalCoverImageUrl=row["cover_image_url"],
        externalPhotoUrls=external_photo_urls,
        reviewCount=review_count,
        deletedAt=(row["deleted_at"].isoformat() if row.get("deleted_at") else None),
        createdAt=row["created_at"].isoformat(),
        updatedAt=row["updated_at"].isoformat(),
        reviews=reviews or [],
    )


def _validate_source_identity(
    source_provider: str | None, source_place_id: str | None
) -> None:
    if (source_provider is None) != (source_place_id is None):
        raise HTTPException(
            status_code=422,
            detail=(
                "sourceProvider and sourcePlaceId must both be set or both be null"
            ),
        )


def _find_active_place_by_source(
    cursor,
    *,
    owner_account_id: str,
    source_provider: str | None,
    source_place_id: str | None,
    exclude_place_id: str | None = None,
    for_update: bool = False,
) -> dict | None:
    if source_provider is None or source_place_id is None:
        return None
    conditions = [
        "owner_account_id = %s",
        "source_provider = %s",
        "source_place_id = %s",
        "deleted_at IS NULL",
    ]
    values = [owner_account_id, source_provider, source_place_id]
    if exclude_place_id is not None:
        conditions.append("id <> %s")
        values.append(exclude_place_id)
    cursor.execute(
        f"SELECT {PLACE_COLUMNS} FROM travel_places "
        f"WHERE {' AND '.join(conditions)} LIMIT 1"
        + (" FOR UPDATE" if for_update else ""),
        values,
    )
    return cursor.fetchone()


def _map_create_response(row: dict, cursor) -> TravelPlace:
    review_media_ids, review_counts = _review_metadata_by_place(cursor, [row["id"]])
    return _map_place(
        row,
        cursor,
        review_media_ids=review_media_ids.get(row["id"], set()),
        review_count=review_counts.get(row["id"], 0),
    )


def _is_duplicate_key(error: IntegrityError) -> bool:
    return bool(error.args and error.args[0] == 1062)


def _review_metadata_by_place(
    cursor, place_ids: list[str]
) -> tuple[dict[str, set[str]], dict[str, int]]:
    if not place_ids:
        return {}, {}
    placeholders = ",".join(["%s"] * len(place_ids))
    cursor.execute(
        f"""
        SELECT place_id, photo_media_ids_json
        FROM travel_place_reviews
        WHERE place_id IN ({placeholders})
        """,
        tuple(place_ids),
    )
    media_ids_by_place: dict[str, set[str]] = {}
    review_counts: dict[str, int] = {}
    for review in cursor.fetchall():
        place_id = review["place_id"]
        media_ids_by_place.setdefault(place_id, set()).update(
            parse_json_list(review.get("photo_media_ids_json"))
        )
        review_counts[place_id] = review_counts.get(place_id, 0) + 1
    return media_ids_by_place, review_counts


def _fetch_place_row(cursor, place_id: str, user: dict) -> dict:
    cursor.execute(
        f"SELECT {PLACE_COLUMNS} FROM travel_places "
        "WHERE id = %s AND deleted_at IS NULL",
        (place_id,),
    )
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Place not found")
    friendship = are_friends(cursor, user["account_id"], row["owner_account_id"])
    if not can_view_place(user, row, friendship):
        raise HTTPException(status_code=404, detail="Place not found")
    return row


@router.get("", response_model=list[TravelPlace])
async def get_places(
    sw_lat: float | None = None,
    sw_lng: float | None = None,
    ne_lat: float | None = None,
    ne_lng: float | None = None,
    q: str | None = None,
    user: dict = Depends(get_current_user),
):
    conditions = ["p.deleted_at IS NULL"]
    values: list = []
    if user["permission"] != "superadmin":
        conditions.append(
            """
            (p.owner_account_id = %s OR (
                p.visibility = 'public' AND EXISTS (
                    SELECT 1 FROM travel_friendships f
                    WHERE (f.account_a_id = %s AND f.account_b_id = p.owner_account_id)
                       OR (f.account_b_id = %s AND f.account_a_id = p.owner_account_id)
                )
            ))
            """
        )
        values.extend([user["account_id"]] * 3)
    bounds = (sw_lat, sw_lng, ne_lat, ne_lng)
    if all(value is not None for value in bounds):
        conditions.extend(
            [
                "p.latitude BETWEEN %s AND %s",
                "p.longitude BETWEEN %s AND %s",
            ]
        )
        values.extend([sw_lat, ne_lat, sw_lng, ne_lng])
    search_term = (q or "").strip().lower()
    if search_term:
        conditions.append(
            """
            (
                LOWER(COALESCE(p.name, '')) LIKE %s OR
                LOWER(COALESCE(p.address, '')) LIKE %s OR
                LOWER(COALESCE(p.description, '')) LIKE %s OR
                LOWER(COALESCE(p.special_notes, '')) LIKE %s
            )
            """
        )
        pattern = f"%{search_term}%"
        values.extend([pattern] * 4)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT {PLACE_COLUMNS}
                FROM travel_places p
                {where_clause}
                ORDER BY p.updated_at DESC
                """,
                values,
            )
            rows = cursor.fetchall()
            review_media_ids, review_counts = _review_metadata_by_place(
                cursor, [row["id"] for row in rows]
            )
            return [
                _map_place(
                    row,
                    cursor,
                    review_media_ids=review_media_ids.get(row["id"], set()),
                    review_count=review_counts.get(row["id"], 0),
                )
                for row in rows
            ]


@router.get(
    "/discover",
    response_model=list[PlaceDiscoveryResult],
    response_model_exclude_unset=True,
)
async def discover_places(
    q: Annotated[str, Query(min_length=2, max_length=120)],
    lat: Annotated[float | None, Query(ge=-90, le=90)] = None,
    lng: Annotated[float | None, Query(ge=-180, le=180)] = None,
    provider: Annotated[Literal["photon", "nol"], Query()] = "photon",
    offset: Annotated[int, Query(ge=0)] = 0,
    user: dict = Depends(get_current_user),
):
    if any(ord(character) < 32 or ord(character) == 127 for character in q):
        raise HTTPException(status_code=422, detail="q contains unsupported characters")
    query = " ".join(q.split())
    if len(query) < 2:
        raise HTTPException(
            status_code=422,
            detail="q must contain at least 2 characters",
        )
    if (lat is None) != (lng is None):
        raise HTTPException(
            status_code=422,
            detail="lat and lng must be provided together",
        )
    if provider == "photon" and offset != 0:
        raise HTTPException(
            status_code=422,
            detail="offset is supported only when provider=nol",
        )
    try:
        if provider == "nol":
            return await get_nol_place_discovery_service().discover(
                query=query,
                requester_id=str(user["account_id"]),
                latitude=lat,
                longitude=lng,
                offset=offset,
            )
        return await get_place_discovery_service().discover(
            query=query,
            requester_id=str(user["account_id"]),
            latitude=lat,
            longitude=lng,
        )
    except PlaceDiscoveryRateLimitError as error:
        raise HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": "60"},
        ) from error
    except PlaceDiscoveryTimeoutError as error:
        raise HTTPException(status_code=504, detail=str(error)) from error
    except PlaceDiscoveryUnavailableError as error:
        logger.warning("place discovery failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="Place discovery is temporarily unavailable",
        ) from error


@router.get("/reverse-address", response_model=ReverseAddressResponse)
async def reverse_address(
    lat: Annotated[float, Query(ge=-90, le=90)],
    lng: Annotated[float, Query(ge=-180, le=180)],
    user: dict = Depends(get_current_user),
):
    try:
        address = await get_place_discovery_service().reverse_address(
            requester_id=str(user["account_id"]),
            latitude=lat,
            longitude=lng,
        )
        return ReverseAddressResponse(address=address)
    except PlaceDiscoveryRateLimitError as error:
        raise HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": "60"},
        ) from error
    except PlaceDiscoveryTimeoutError as error:
        raise HTTPException(status_code=504, detail=str(error)) from error
    except PlaceDiscoveryUnavailableError as error:
        logger.warning("reverse geocoding failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="Reverse address is temporarily unavailable",
        ) from error


@router.get(
    "/region-recommendations",
    response_model=list[PlaceDiscoveryResult],
    response_model_exclude_unset=True,
)
async def get_region_recommendations(
    lat: Annotated[float, Query(ge=-90, le=90)],
    lng: Annotated[float, Query(ge=-180, le=180)],
    radiusKm: Annotated[float, Query(gt=0, le=50)],
    areaName: Annotated[str | None, Query(min_length=2, max_length=80)] = None,
    point: Annotated[list[str] | None, Query(max_length=4)] = None,
    user: dict = Depends(get_current_user),
):
    snapshot = await _get_region_recommendation_snapshot(
        lat=lat,
        lng=lng,
        radius_km=radiusKm,
        area_name=areaName,
        point=point,
        user=user,
        force=False,
    )
    return [place.model_copy() for place in snapshot.places]


@router.get(
    "/region-recommendations/snapshot",
    response_model=RegionRecommendationSnapshotResponse,
    response_model_exclude_unset=True,
)
async def get_region_recommendation_snapshot(
    lat: Annotated[float, Query(ge=-90, le=90)],
    lng: Annotated[float, Query(ge=-180, le=180)],
    radiusKm: Annotated[float, Query(gt=0, le=50)],
    areaName: Annotated[str | None, Query(min_length=2, max_length=80)] = None,
    point: Annotated[list[str] | None, Query(max_length=4)] = None,
    user: dict = Depends(get_current_user),
):
    snapshot = await _get_region_recommendation_snapshot(
        lat=lat,
        lng=lng,
        radius_km=radiusKm,
        area_name=areaName,
        point=point,
        user=user,
        force=False,
    )
    return snapshot.response()


@router.post(
    "/region-recommendations/refresh",
    response_model=RegionRecommendationSnapshotResponse,
    response_model_exclude_unset=True,
)
async def refresh_region_recommendations(
    request: Request,
    lat: Annotated[float, Query(ge=-90, le=90)],
    lng: Annotated[float, Query(ge=-180, le=180)],
    radiusKm: Annotated[float, Query(gt=0, le=50)],
    areaName: Annotated[str | None, Query(min_length=2, max_length=80)] = None,
    point: Annotated[list[str] | None, Query(max_length=4)] = None,
    user: dict = Depends(get_current_user),
):
    if request.headers.get("x-travel-recommendations") != "1":
        raise HTTPException(
            status_code=403,
            detail="X-Travel-Recommendations: 1 is required",
        )
    snapshot = await _get_region_recommendation_snapshot(
        lat=lat,
        lng=lng,
        radius_km=radiusKm,
        area_name=areaName,
        point=point,
        user=user,
        force=True,
    )
    return snapshot.response()


async def _get_region_recommendation_snapshot(
    *,
    lat: float,
    lng: float,
    radius_km: float,
    area_name: str | None,
    point: list[str] | None,
    user: dict,
    force: bool,
):
    arguments = _normalize_region_recommendation_arguments(
        lat=lat,
        lng=lng,
        radius_km=radius_km,
        area_name=area_name,
        point=point,
    )
    arguments["requester_id"] = str(user["account_id"])
    arguments["force"] = force
    try:
        return await get_region_recommendation_snapshot_service().get_snapshot(
            **arguments
        )
    except PlaceDiscoveryRateLimitError as error:
        raise HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": "60"},
        ) from error
    except PlaceDiscoveryTimeoutError as error:
        raise HTTPException(status_code=504, detail=str(error)) from error
    except PlaceDiscoveryUnavailableError as error:
        logger.warning("NOL region recommendations failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="Region recommendations are temporarily unavailable",
        ) from error


def _normalize_region_recommendation_arguments(
    *,
    lat: float,
    lng: float,
    radius_km: float,
    area_name: str | None,
    point: list[str] | None,
) -> dict:
    raw_area_name = area_name
    if raw_area_name is not None:
        if any(
            ord(character) < 32 or ord(character) == 127
            for character in raw_area_name
        ):
            raise HTTPException(
                status_code=422,
                detail="areaName contains unsupported characters",
            )
        normalized_area_name = " ".join(raw_area_name.split())
        if len(normalized_area_name) < 2:
            raise HTTPException(
                status_code=422,
                detail="areaName must contain at least 2 characters",
            )
    else:
        normalized_area_name = None
    raw_points = point or []
    if len(raw_points) > 4:
        raise HTTPException(
            status_code=422,
            detail="at most 4 additional points are allowed",
        )
    parsed_points = []
    for value in raw_points:
        parts = value.split(",")
        if len(parts) != 2:
            raise HTTPException(
                status_code=422,
                detail="point must use the format lat,lng",
            )
        try:
            point_latitude, point_longitude = (
                float(part.strip()) for part in parts
            )
        except ValueError as error:
            raise HTTPException(
                status_code=422,
                detail="point must contain numeric lat,lng coordinates",
            ) from error
        if not math.isfinite(point_latitude) or not math.isfinite(point_longitude):
            raise HTTPException(
                status_code=422,
                detail="point coordinates must be finite",
            )
        parsed_points.append((point_latitude, point_longitude))
    try:
        anchors = normalize_region_anchors(lat, lng, tuple(parsed_points))
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    arguments = {
        "latitude": anchors[0][0],
        "longitude": anchors[0][1],
        "radius_km": radius_km,
        "area_name": normalized_area_name,
    }
    if len(anchors) > 1:
        arguments["points"] = anchors[1:]
    return arguments


@router.post("", response_model=TravelPlace, status_code=status.HTTP_201_CREATED)
async def create_place(
    data: TravelPlaceCreateRequest,
    user: dict = Depends(get_current_user),
):
    _validate_external_urls([data.coverImageUrl, *data.photoUrls])
    _validate_source_identity(data.sourceProvider, data.sourcePlaceId)
    place_id = generate_id("place")
    try:
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                existing = _find_active_place_by_source(
                    cursor,
                    owner_account_id=user["account_id"],
                    source_provider=data.sourceProvider,
                    source_place_id=data.sourcePlaceId,
                )
                if existing:
                    return _map_create_response(existing, cursor)

                photo_media_ids = attach_media(cursor, data.photoMediaIds, user)
                cover_media_id = data.coverMediaId
                if cover_media_id:
                    attach_media(cursor, [cover_media_id], user)
                cursor.execute(
                    """
                    INSERT INTO travel_places (
                        id, name, category, latitude, longitude, address, description,
                        opening_hours, special_notes, cover_image_url,
                        photo_urls_json, cover_media_id, photo_media_ids_json,
                        tags_json, visibility, expectation,
                        source_provider, source_place_id,
                        owner_account_id, owner_login_id, owner_name, owner_email
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                              %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                              %s, %s)
                    """,
                    (
                        place_id,
                        data.name,
                        data.category,
                        data.latitude,
                        data.longitude,
                        data.address,
                        data.description,
                        data.openingHours,
                        data.specialNotes,
                        data.coverImageUrl,
                        dump_json(data.photoUrls),
                        cover_media_id,
                        dump_json(photo_media_ids),
                        dump_json(data.tags),
                        data.visibility,
                        data.expectation,
                        data.sourceProvider,
                        data.sourcePlaceId,
                        user["account_id"],
                        user["login_id"],
                        user["name"],
                        user.get("email"),
                    ),
                )
                cursor.execute(
                    f"SELECT {PLACE_COLUMNS} FROM travel_places WHERE id = %s",
                    (place_id,),
                )
                return _map_place(cursor.fetchone(), cursor, review_count=0)
    except IntegrityError as error:
        if not _is_duplicate_key(error):
            raise
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                existing = _find_active_place_by_source(
                    cursor,
                    owner_account_id=user["account_id"],
                    source_provider=data.sourceProvider,
                    source_place_id=data.sourcePlaceId,
                )
                if existing:
                    return _map_create_response(existing, cursor)
        raise


async def _resolve_place_link(data_url: str, request: Request) -> PlaceLinkResult:
    try:
        return await resolve_supported_place_link(
            data_url,
            browser=getattr(request.app.state, "browser", None),
        )
    except PlaceLinkError as error:
        logger.warning("resolve-map-link failed: %s", error)
        raise HTTPException(
            status_code=400,
            detail=f"Failed to resolve map link: {error}",
        ) from error


@router.post("/resolve-map-link", response_model=MapLinkResolution)
async def resolve_map_link(
    data: ResolveMapLinkRequest,
    request: Request,
    user: dict = Depends(require_admin),
):
    _ = user
    result = await _resolve_place_link(data.url, request)
    return MapLinkResolution(
        provider=result.provider,
        resolvedUrl=result.resolved_url,
        sourcePlaceId=result.source_place_id,
        name=result.name,
        address=result.address,
        latitude=result.latitude,
        longitude=result.longitude,
        openingHours=result.opening_hours,
        primaryType=result.primary_type,
        coverImageUrl=result.cover_image_url,
    )


@router.post("/resolve-google-link", response_model=GoogleMapsLinkResolution)
async def resolve_google_link(
    data: ResolveGoogleMapsLinkRequest,
    request: Request,
    user: dict = Depends(require_admin),
):
    _ = user
    try:
        provider = detect_map_provider(data.url)
    except PlaceLinkError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if provider != "google":
        raise HTTPException(
            status_code=400,
            detail="This compatibility endpoint accepts Google Maps links only",
        )
    result = await _resolve_place_link(data.url, request)
    return GoogleMapsLinkResolution(
        resolvedUrl=result.resolved_url,
        googlePlaceId=result.source_place_id,
        googleMapsUri=result.resolved_url,
        name=result.name,
        address=result.address,
        latitude=result.latitude,
        longitude=result.longitude,
        openingHours=result.opening_hours,
        primaryType=result.primary_type,
    )


@router.get("/deleted", response_model=list[TravelPlace])
async def get_deleted_places(
    user: dict = Depends(get_current_user),
):
    conditions = ["p.deleted_at IS NOT NULL"]
    values: list = []
    if user["permission"] != "superadmin":
        conditions.append("p.owner_account_id = %s")
        values.append(user["account_id"])
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT {PLACE_COLUMNS}
                FROM travel_places p
                WHERE {" AND ".join(conditions)}
                ORDER BY p.deleted_at DESC
                """,
                values,
            )
            rows = cursor.fetchall()
            review_media_ids, review_counts = _review_metadata_by_place(
                cursor, [row["id"] for row in rows]
            )
            return [
                _map_place(
                    row,
                    cursor,
                    review_media_ids=review_media_ids.get(row["id"], set()),
                    review_count=review_counts.get(row["id"], 0),
                )
                for row in rows
            ]


@router.get("/{place_id}", response_model=TravelPlace)
async def get_place(
    place_id: str,
    user: dict = Depends(get_current_user),
):
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            row = _fetch_place_row(cursor, place_id, user)
            cursor.execute(
                f"""
                SELECT {REVIEW_COLUMNS}
                FROM travel_place_reviews
                WHERE place_id = %s
                ORDER BY created_at DESC
                """,
                (place_id,),
            )
            reviews = [_map_review(review, cursor) for review in cursor.fetchall()]
            review_media_ids = {
                media_id for review in reviews for media_id in review.photoMediaIds
            }
            return _map_place(
                row,
                cursor,
                reviews,
                review_media_ids=review_media_ids,
                review_count=len(reviews),
            )


@router.put("/{place_id}", response_model=TravelPlace)
async def update_place(
    place_id: str,
    data: TravelPlaceUpdateRequest,
    user: dict = Depends(get_current_user),
):
    update_fields = data.model_dump(exclude_unset=True)
    if not update_fields:
        return await get_place(place_id, user)
    _validate_external_urls(
        [
            update_fields.get("coverImageUrl"),
            *(update_fields.get("photoUrls") or []),
        ]
    )
    field_map = {
        "name": "name",
        "category": "category",
        "latitude": "latitude",
        "longitude": "longitude",
        "address": "address",
        "description": "description",
        "openingHours": "opening_hours",
        "specialNotes": "special_notes",
        "coverImageUrl": "cover_image_url",
        "photoUrls": "photo_urls_json",
        "coverMediaId": "cover_media_id",
        "photoMediaIds": "photo_media_ids_json",
        "tags": "tags_json",
        "visibility": "visibility",
        "expectation": "expectation",
        "sourceProvider": "source_provider",
        "sourcePlaceId": "source_place_id",
    }
    removed_media_ids: list[str] = []
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {PLACE_COLUMNS} FROM travel_places "
                "WHERE id = %s AND deleted_at IS NULL FOR UPDATE",
                (place_id,),
            )
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Place not found")
            if not can_manage_place(user, row):
                raise HTTPException(
                    status_code=403, detail="Place owner access required"
                )
            next_source_provider = update_fields.get(
                "sourceProvider", row.get("source_provider")
            )
            next_source_place_id = update_fields.get(
                "sourcePlaceId", row.get("source_place_id")
            )
            _validate_source_identity(next_source_provider, next_source_place_id)
            if {"sourceProvider", "sourcePlaceId"} & update_fields.keys():
                existing = _find_active_place_by_source(
                    cursor,
                    owner_account_id=row["owner_account_id"],
                    source_provider=next_source_provider,
                    source_place_id=next_source_place_id,
                    exclude_place_id=place_id,
                    for_update=True,
                )
                if existing:
                    raise HTTPException(
                        status_code=409,
                        detail=SOURCE_IDENTITY_CONFLICT_DETAIL,
                    )
            old_media_ids = {
                item
                for item in (
                    [row.get("cover_media_id")]
                    + parse_json_list(row.get("photo_media_ids_json"))
                )
                if item
            }
            if "photoMediaIds" in update_fields:
                update_fields["photoMediaIds"] = attach_media(
                    cursor, update_fields["photoMediaIds"] or [], user
                )
            if update_fields.get("coverMediaId"):
                attach_media(cursor, [update_fields["coverMediaId"]], user)
            clauses = []
            values = []
            for key, value in update_fields.items():
                clauses.append(f"{field_map[key]} = %s")
                values.append(
                    dump_json(value)
                    if key in {"photoUrls", "photoMediaIds", "tags"}
                    else value
                )
            values.append(place_id)
            try:
                cursor.execute(
                    f"UPDATE travel_places SET {', '.join(clauses)} "
                    "WHERE id = %s AND deleted_at IS NULL",
                    values,
                )
            except IntegrityError as error:
                if not _is_duplicate_key(error):
                    raise
                raise HTTPException(
                    status_code=409,
                    detail=SOURCE_IDENTITY_CONFLICT_DETAIL,
                ) from error
            next_cover = update_fields.get("coverMediaId", row.get("cover_media_id"))
            next_photos = update_fields.get(
                "photoMediaIds",
                parse_json_list(row.get("photo_media_ids_json")),
            )
            next_media_ids = {
                item for item in ([next_cover] + list(next_photos or [])) if item
            }
            removed_media_ids = list(old_media_ids - next_media_ids)
    cleanup_unreferenced_media(removed_media_ids)
    return await get_place(place_id, user)


@router.delete("/{place_id}")
async def delete_place(
    place_id: str,
    user: dict = Depends(get_current_user),
):
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {PLACE_COLUMNS} FROM travel_places WHERE id = %s FOR UPDATE",
                (place_id,),
            )
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Place not found")
            if not can_manage_place(user, row):
                raise HTTPException(
                    status_code=403, detail="Place owner access required"
                )
            if row.get("deleted_at"):
                return {"message": "Place deleted"}
            cursor.execute(
                "UPDATE travel_places SET deleted_at = CURRENT_TIMESTAMP "
                "WHERE id = %s AND deleted_at IS NULL",
                (place_id,),
            )
    return {"message": "Place deleted"}


@router.post("/{place_id}/restore", response_model=TravelPlace)
async def restore_place(
    place_id: str,
    user: dict = Depends(get_current_user),
):
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {PLACE_COLUMNS} FROM travel_places "
                "WHERE id = %s AND deleted_at IS NOT NULL FOR UPDATE",
                (place_id,),
            )
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Deleted place not found")
            if not can_manage_place(user, row):
                raise HTTPException(
                    status_code=403, detail="Place owner access required"
                )
            existing = _find_active_place_by_source(
                cursor,
                owner_account_id=row["owner_account_id"],
                source_provider=row.get("source_provider"),
                source_place_id=row.get("source_place_id"),
                exclude_place_id=place_id,
                for_update=True,
            )
            if existing:
                raise HTTPException(
                    status_code=409,
                    detail=SOURCE_IDENTITY_CONFLICT_DETAIL,
                )
            try:
                cursor.execute(
                    "UPDATE travel_places SET deleted_at = NULL "
                    "WHERE id = %s AND deleted_at IS NOT NULL",
                    (place_id,),
                )
            except IntegrityError as error:
                if not _is_duplicate_key(error):
                    raise
                raise HTTPException(
                    status_code=409,
                    detail=SOURCE_IDENTITY_CONFLICT_DETAIL,
                ) from error
    return await get_place(place_id, user)


@router.post(
    "/{place_id}/reviews",
    response_model=TravelReview,
    status_code=status.HTTP_201_CREATED,
)
async def create_review(
    place_id: str,
    data: TravelReviewCreateRequest,
    user: dict = Depends(get_current_user),
):
    _validate_external_urls(list(data.photoUrls))
    review_id = generate_id("review")
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {PLACE_COLUMNS} FROM travel_places "
                "WHERE id = %s AND deleted_at IS NULL FOR UPDATE",
                (place_id,),
            )
            place = cursor.fetchone()
            if not place:
                raise HTTPException(status_code=404, detail="Place not found")
            friendship = are_friends(
                cursor, user["account_id"], place["owner_account_id"]
            )
            if not can_review_place(user, place, friendship):
                raise HTTPException(
                    status_code=403, detail="Place review access denied"
                )
            photo_media_ids = attach_media(cursor, data.photoMediaIds, user)
            cursor.execute(
                """
                INSERT INTO travel_place_reviews (
                    id, place_id, rating, headline, body, visited_at, photo_urls_json,
                    photo_media_ids_json,
                    author_account_id, author_login_id, author_name, author_email
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    review_id,
                    place_id,
                    data.rating,
                    data.headline,
                    data.body,
                    to_mysql_datetime(data.visitedAt),
                    dump_json(data.photoUrls),
                    dump_json(photo_media_ids),
                    user["account_id"],
                    user["login_id"],
                    user["name"],
                    user.get("email"),
                ),
            )
            cursor.execute(
                f"SELECT {REVIEW_COLUMNS} FROM travel_place_reviews WHERE id = %s",
                (review_id,),
            )
            return _map_review(cursor.fetchone(), cursor)
