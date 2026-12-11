from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .services.course_contract import OUTPUT_FORMAT_VERSION

TravelPlaceCategory = Literal[
    "food",
    "coffee",
    "bar",
    "culture",
    "nature",
    "shopping",
    "stay",
    "other",
]
TravelPlaceVisibility = Literal["public", "private"]
TravelPlaceExpectation = Literal["ordinary", "confident"]
TravelPlaceSourceProvider = Literal["google", "kakao", "naver", "nol", "photon"]


class TravelReview(BaseModel):
    id: str
    placeId: str
    rating: int = Field(ge=1, le=5)
    headline: str | None = None
    body: str
    visitedAt: str | None = None
    photoUrls: list[str] = Field(default_factory=list)
    photoMediaIds: list[str] = Field(default_factory=list)
    externalPhotoUrls: list[str] = Field(default_factory=list)
    createdAt: str
    updatedAt: str
    authorAccountId: str
    authorLoginId: str
    authorName: str
    authorEmail: str | None = None


class TravelReviewCreateRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    headline: str | None = None
    body: str
    visitedAt: str | None = None
    photoUrls: list[str] = Field(default_factory=list)
    photoMediaIds: list[str] = Field(default_factory=list)


class TravelPlaceBase(BaseModel):
    name: str
    category: TravelPlaceCategory = "other"
    latitude: float
    longitude: float
    address: str | None = None
    description: str | None = None
    openingHours: str | None = None
    specialNotes: str | None = None
    coverImageUrl: str | None = None
    photoUrls: list[str] = Field(default_factory=list)
    coverMediaId: str | None = None
    photoMediaIds: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    visibility: TravelPlaceVisibility = "public"
    expectation: TravelPlaceExpectation = "ordinary"
    sourceProvider: TravelPlaceSourceProvider | None = None
    sourcePlaceId: str | None = Field(default=None, max_length=255)

    @field_validator("sourcePlaceId")
    @classmethod
    def normalize_source_place_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def validate_source_identity(self):
        if (self.sourceProvider is None) != (self.sourcePlaceId is None):
            raise ValueError(
                "sourceProvider and sourcePlaceId must both be set or both be null"
            )
        return self


class TravelPlaceCreateRequest(TravelPlaceBase):
    pass


class ResolveMapLinkRequest(BaseModel):
    url: str


class ResolveGoogleMapsLinkRequest(ResolveMapLinkRequest):
    pass


class TravelPlaceUpdateRequest(BaseModel):
    name: str | None = None
    category: TravelPlaceCategory | None = None
    latitude: float | None = None
    longitude: float | None = None
    address: str | None = None
    description: str | None = None
    openingHours: str | None = None
    specialNotes: str | None = None
    coverImageUrl: str | None = None
    photoUrls: list[str] | None = None
    coverMediaId: str | None = None
    photoMediaIds: list[str] | None = None
    tags: list[str] | None = None
    visibility: TravelPlaceVisibility | None = None
    expectation: TravelPlaceExpectation | None = None
    sourceProvider: TravelPlaceSourceProvider | None = None
    sourcePlaceId: str | None = Field(default=None, max_length=255)

    @field_validator("sourcePlaceId")
    @classmethod
    def normalize_source_place_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class TravelPlace(TravelPlaceBase):
    id: str
    reviewCount: int = Field(ge=0)
    deletedAt: str | None
    createdAt: str
    updatedAt: str
    reviews: list[TravelReview] = Field(default_factory=list)
    ownerAccountId: str
    ownerLoginId: str
    ownerName: str
    ownerEmail: str | None = None
    externalCoverImageUrl: str | None = None
    externalPhotoUrls: list[str] = Field(default_factory=list)


class MapLinkResolution(BaseModel):
    provider: Literal["google", "kakao", "naver"]
    resolvedUrl: str
    sourcePlaceId: str | None = None
    name: str
    address: str | None = None
    latitude: float
    longitude: float
    openingHours: str | None = None
    primaryType: str | None = None
    coverImageUrl: str | None = None


class GoogleMapsLinkResolution(BaseModel):
    resolvedUrl: str
    googlePlaceId: str | None = None
    googleMapsUri: str | None = None
    name: str
    address: str | None = None
    latitude: float
    longitude: float
    openingHours: str | None = None
    primaryType: str | None = None


class PlaceDiscoveryResult(BaseModel):
    id: str
    name: str
    address: str | None
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    primaryType: str | None = None
    areaName: str | None = None
    thumbnailUrl: str | None = None
    coverImageUrl: str | None = None
    rating: float | None = Field(default=None, ge=0, le=5)
    reviewCount: int | None = Field(default=None, ge=0)


class RegionRecommendationSnapshotResponse(BaseModel):
    places: list[PlaceDiscoveryResult]
    fetchedAt: str
    stale: bool


class ReverseAddressResponse(BaseModel):
    address: str | None


class TripWindow(BaseModel):
    startAt: str
    endAt: str


class CourseStart(BaseModel):
    label: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class SelectedPlace(BaseModel):
    placeId: str
    name: str
    latitude: float
    longitude: float
    address: str | None = None
    openingHours: str | None = None
    specialNotes: str | None = None
    coverImageUrl: str | None = None
    reviewSummary: list[str] = Field(default_factory=list)


class CourseExportRequest(BaseModel):
    tripWindow: TripWindow
    courseStart: CourseStart
    selectedPlaces: list[SelectedPlace]
    selectionContext: dict[str, Any] = Field(default_factory=dict)


class CourseExportResponse(BaseModel):
    outputFormatVersion: str = OUTPUT_FORMAT_VERSION
    payload: dict[str, Any]
    promptText: str


class TravelCourseStop(BaseModel):
    placeId: str
    placeName: str
    order: int
    scheduledAt: str | None = None
    note: str | None = None
    reasoningText: str | None = None
    transitHint: str | None = None


class TravelCourse(BaseModel):
    id: str
    title: str
    startLocation: str | None = None
    tripStartAt: str | None = None
    tripEndAt: str | None = None
    transportMode: str | None = None
    summary: str | None = None
    promptText: str | None = None
    outputFormatVersion: str = OUTPUT_FORMAT_VERSION
    stops: list[TravelCourseStop] = Field(default_factory=list)
    createdAt: str
    updatedAt: str
    ownerAccountId: str
    ownerLoginId: str
    ownerName: str
    ownerEmail: str | None = None


class TravelCourseCreateRequest(BaseModel):
    title: str
    startLocation: str | None = None
    tripStartAt: str | None = None
    tripEndAt: str | None = None
    transportMode: str | None = None
    summary: str | None = None
    promptText: str | None = None
    outputFormatVersion: str = OUTPUT_FORMAT_VERSION
    stops: list[TravelCourseStop]


class CourseImportPayload(BaseModel):
    outputFormatVersion: str = OUTPUT_FORMAT_VERSION
    course: dict[str, Any]
    validation: dict[str, Any] = Field(default_factory=dict)

    @field_validator("outputFormatVersion")
    @classmethod
    def validate_version(cls, value: str) -> str:
        if value != OUTPUT_FORMAT_VERSION:
            raise ValueError("Unsupported outputFormatVersion")
        return value


class SessionOidcStartRequest(BaseModel):
    returnTo: str | None = None


class ServiceApplicationRequest(BaseModel):
    message: str | None = ""


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegionTodoMemoBindingRequest(_StrictRequest):
    key: str = Field(min_length=16, max_length=256)


class RegionTodoMemoUpdateRequest(_StrictRequest):
    content: str
    baseRevision: str = Field(pattern=r"^[0-9a-f]{64}$")


class RegionTodoMemoBindingResponse(BaseModel):
    connected: bool
    linkId: str | None = None


class RegionTodoMemoResponse(BaseModel):
    id: str
    title: str
    content: str
    revision: str


class FriendRequestCreateRequest(BaseModel):
    accountId: str = Field(min_length=1)
    loginId: str = Field(min_length=1)


class FriendAccount(BaseModel):
    accountId: str
    loginId: str
    name: str
    email: str | None = None


class FriendSearchResult(FriendAccount):
    permission: str
    isSuperAdmin: bool = False


class FriendRequestView(BaseModel):
    id: str
    status: str
    requester: FriendAccount
    addressee: FriendAccount
    createdAt: str
    respondedAt: str | None = None


class FriendshipView(BaseModel):
    friend: FriendAccount
    createdAt: str
