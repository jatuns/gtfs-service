"""
Query Router için Pydantic Response Modelleri
---------------------------------------------
Her endpoint'in dönüş şeması burada tanımlı.

Faydası:
  1. FastAPI cevabı bu şemaya göre serileştirir → tip uyumsuzluğu
     erken yakalanır (örn yanlışlıkla None döndürdüğümüz alan).
  2. Swagger UI'da her endpoint için tam JSON şeması, örnek cevap,
     alan açıklaması görünür → API'yi kullanan kişi belge okumadan
     anlıyor.
  3. OpenAPI şemasından otomatik TypeScript/Dart vs. istemci kodu
     üretilebilir.

Tasarım kararları:
  - Ortak nested tipler (StopBrief, ArrivalEntry, ...) tekrar
    yazılmasın diye en üstte.
  - Esnek tipler (Optional[int], Optional[str]) çünkü Burulas
    verisi her zaman dolu değil (örn wheelchair_boarding null olur).
  - Field(..., description="...") ile her alana açıklama → Swagger
    bunu doğrudan UI'da gösterir.
"""

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


# ─────────────────────────────────────────
# ORTAK NESTED TİPLER
# ─────────────────────────────────────────

class StopBrief(BaseModel):
    """Bir durağın özet bilgisi — listelerde tekrar tekrar kullanılır."""
    stop_id: str
    stop_name: Optional[str] = None
    stop_lat: Optional[float] = None
    stop_lon: Optional[float] = None


class StopWithDistance(StopBrief):
    """StopBrief + mesafe (nearby endpoint için)."""
    distance_m: float = Field(..., description="Sorgu noktasına metre cinsinden mesafe")


class StopWithDisabledInfo(StopBrief):
    """StopBrief + wheelchair_boarding (search endpoint için)."""
    wheelchair_boarding: Optional[int] = Field(
        None, description="0=bilgi yok, 1=erişilebilir, 2=erişilemez"
    )


class RouteBrief(BaseModel):
    """Bir hattın özet bilgisi."""
    route_id: str
    route_short_name: Optional[str] = None
    route_long_name: Optional[str] = None
    agency_id: Optional[str] = None
    route_type: Optional[int] = Field(None, description="GTFS route_type (3=otobüs)")


class TripBrief(BaseModel):
    """Bir seferin liste görünümü (route trips için)."""
    trip_id: str
    service_id: Optional[str] = None
    direction_id: Optional[int] = Field(None, description="0=gidiş, 1=dönüş")
    shape_id: Optional[str] = None
    trip_headsign: Optional[str] = None
    start_time: Optional[str] = Field(None, description="İlk durağın departure_time'ı (HH:MM:SS)")


class RouteStopEntry(BaseModel):
    """Bir hattın stop dizisindeki bir durak (sequence + saat)."""
    sequence: int
    stop_id: str
    stop_name: Optional[str] = None
    stop_lat: Optional[float] = None
    stop_lon: Optional[float] = None
    arrival_time: Optional[str] = None
    departure_time: Optional[str] = None


class TripStopEntry(RouteStopEntry):
    """Trip detayındaki durak — RouteStopEntry + pickup/drop_off + mesafe."""
    pickup_type: Optional[int] = None
    drop_off_type: Optional[int] = None
    shape_dist_traveled: Optional[float] = None


class ArrivalEntry(BaseModel):
    """Bir durağa varış bilgisi — /arrivals ve /next için ortak."""
    arrival_time: str
    departure_time: Optional[str] = None
    trip_id: str
    route_id: str
    direction_id: Optional[int] = None
    trip_headsign: Optional[str] = None
    service_id: Optional[str] = None
    stop_sequence: Optional[int] = Field(
        None, description="Bu durak o sefer için kaçıncı durak"
    )


# ─────────────────────────────────────────
# ENVELOPE — TÜM CEVAPLARDA ORTAK ALANLAR
# ─────────────────────────────────────────

class TenantEnvelope(BaseModel):
    """tenant_id + snapshot_id — her cevapta var."""
    tenant_id: str
    snapshot_id: int


# ─────────────────────────────────────────
# /routes/{route_id}/stops
# ─────────────────────────────────────────

class RouteStopsResponse(TenantEnvelope):
    route_id: str
    direction_id: Optional[int] = None
    sample_trip_id: str = Field(..., description="Stop dizisi bu trip'ten örneklendi")
    stop_count: int
    stops: list[RouteStopEntry]


# ─────────────────────────────────────────
# /routes/{route_id}/trips
# ─────────────────────────────────────────

class RouteTripsResponse(TenantEnvelope):
    route_id: str
    direction_id: Optional[int] = None
    service_id: Optional[str] = None
    date: Optional[str] = Field(None, description="Filtre tarihi (YYYY-MM-DD), verilmemişse null")
    trip_count: int
    trips: list[TripBrief]


# ─────────────────────────────────────────
# /stops/{stop_id}/arrivals
# ─────────────────────────────────────────

class ArrivalFilters(BaseModel):
    from_time: Optional[str] = None
    to_time: Optional[str] = None
    date: Optional[str] = None
    route_id: Optional[str] = None
    limit: int


class StopArrivalsResponse(TenantEnvelope):
    stop_id: str
    stop_name: Optional[str] = None
    stop_lat: Optional[float] = None
    stop_lon: Optional[float] = None
    filters: ArrivalFilters
    arrival_count: int
    arrivals: list[ArrivalEntry]

    model_config = ConfigDict(json_schema_extra={
        "example": {
            "tenant_id": "burulas",
            "snapshot_id": 1,
            "stop_id": "D0052",
            "stop_name": "ULUCAMI",
            "stop_lat": 40.18351,
            "stop_lon": 29.06127,
            "filters": {
                "from_time": "08:00:00",
                "to_time": "09:00:00",
                "date": "2026-04-15",
                "route_id": None,
                "limit": 100,
            },
            "arrival_count": 2,
            "arrivals": [
                {
                    "arrival_time": "08:00:40",
                    "departure_time": "08:00:40",
                    "trip_id": "4A-2-63-07:30:00-1119",
                    "route_id": "4A",
                    "direction_id": 0,
                    "trip_headsign": "4A - Uludag Yolu - Ring",
                    "service_id": "63",
                    "stop_sequence": 34,
                },
                {
                    "arrival_time": "08:05:13",
                    "departure_time": "08:05:13",
                    "trip_id": "B38-0-31-07:47:00-1173",
                    "route_id": "B38",
                    "direction_id": 0,
                    "trip_headsign": "B38 - Acemler istasyonu -Teferruc",
                    "service_id": "31",
                    "stop_sequence": 16,
                },
            ],
        }
    })


# ─────────────────────────────────────────
# /stops/{stop_id}/next
# ─────────────────────────────────────────

class StopNextResponse(TenantEnvelope):
    stop_id: str
    stop_name: Optional[str] = None
    stop_lat: Optional[float] = None
    stop_lon: Optional[float] = None
    now_local: str = Field(..., description="ISO 8601 yerel zaman (Europe/Istanbul)")
    date: str
    weekday: Optional[str] = Field(None, description="monday..sunday")
    active_service_count: Optional[int] = Field(
        None,
        description="Bugün için aktif servis sayısı; 0 ise note alanı dolar",
    )
    arrival_count: int
    arrivals: list[ArrivalEntry]
    note: Optional[str] = Field(
        None, description="Aktif servis yoksa açıklama mesajı"
    )


# ─────────────────────────────────────────
# /stops/nearby
# ─────────────────────────────────────────

class NearbyQuery(BaseModel):
    lat: float
    lon: float
    radius_m: int
    limit: int


class StopsNearbyResponse(TenantEnvelope):
    query: NearbyQuery
    stop_count: int
    stops: list[StopWithDistance]


# ─────────────────────────────────────────
# /routes
# ─────────────────────────────────────────

class RoutesListResponse(TenantEnvelope):
    route_count: int
    routes: list[RouteBrief]


# ─────────────────────────────────────────
# /routes/search
# ─────────────────────────────────────────

class SearchQuery(BaseModel):
    q: str
    limit: int


class RouteSearchResponse(TenantEnvelope):
    query: SearchQuery
    result_count: int
    routes: list[RouteBrief]


# ─────────────────────────────────────────
# /stops/search
# ─────────────────────────────────────────

class StopSearchResponse(TenantEnvelope):
    query: SearchQuery
    result_count: int
    stops: list[StopWithDisabledInfo]


# ─────────────────────────────────────────
# /trips/{trip_id}
# ─────────────────────────────────────────

class TripDetailResponse(TenantEnvelope):
    trip_id: str
    route_id: str
    route_short_name: Optional[str] = None
    route_long_name: Optional[str] = None
    service_id: Optional[str] = None
    direction_id: Optional[int] = None
    shape_id: Optional[str] = None
    trip_headsign: Optional[str] = None
    wheelchair_accessible: Optional[int] = None
    bikes_allowed: Optional[int] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    stop_count: int
    stops: list[TripStopEntry]


# ─────────────────────────────────────────
# /journey — Yolculuk planlama
# ─────────────────────────────────────────

class JourneyLeg(BaseModel):
    """Tek seferli (aktarmasız) bir yolculuk etabı."""
    trip_id: str
    route_id: str
    route_short_name: Optional[str] = None
    trip_headsign: Optional[str] = None

    from_stop_id: str
    from_stop_name: Optional[str] = None
    from_stop_sequence: int
    departure_time: str = Field(..., description="HH:MM:SS")

    to_stop_id: str
    to_stop_name: Optional[str] = None
    to_stop_sequence: int
    arrival_time: str = Field(..., description="HH:MM:SS")

    intermediate_stop_count: int = Field(
        ..., description="Biniş ile iniş arası kaç durak geçilecek"
    )
    duration_seconds: int = Field(
        ..., description="Yolculuk süresi (saniye)"
    )


class Journey(BaseModel):
    """1 veya daha fazla etap içeren tam yolculuk."""
    transfer_count: int = Field(..., description="Aktarma sayısı: 0 = direct, 1+ = aktarmalı")
    departure_time: str
    arrival_time: str
    total_duration_seconds: int
    legs: list[JourneyLeg]


class JourneyQuery(BaseModel):
    from_stop: str
    to_stop: str
    from_time: str
    date: str
    max_transfers: int
    min_transfer_seconds: int
    limit: int


class JourneyResponse(TenantEnvelope):
    query: JourneyQuery
    weekday: str = Field(..., description="monday..sunday")
    active_service_count: int
    journey_count: int
    journeys: list[Journey] = Field(
        default_factory=list,
        description="Direct + (opsiyonel) 1-transfer yolculuklar; "
                    "arrival_time → transfer_count → duration sıralı",
    )
    note: Optional[str] = None

    model_config = ConfigDict(json_schema_extra={
        "example": {
            "tenant_id": "burulas",
            "snapshot_id": 1,
            "query": {
                "from_stop": "D1402",
                "to_stop": "D0052",
                "from_time": "08:00:00",
                "date": "2026-04-15",
                "max_transfers": 1,
                "min_transfer_seconds": 120,
                "limit": 5,
            },
            "weekday": "wednesday",
            "active_service_count": 12,
            "journey_count": 1,
            "journeys": [
                {
                    "transfer_count": 0,
                    "departure_time": "08:00:00",
                    "arrival_time": "08:25:00",
                    "total_duration_seconds": 1500,
                    "legs": [
                        {
                            "trip_id": "15-0-WEEKDAY-08:00-1001",
                            "route_id": "15",
                            "route_short_name": "15",
                            "trip_headsign": "15 - Armutkoy Mh. - Ring",
                            "from_stop_id": "D1402",
                            "from_stop_name": "ARMUTKOY MEYDANI 1",
                            "from_stop_sequence": 1,
                            "departure_time": "08:00:00",
                            "to_stop_id": "D0052",
                            "to_stop_name": "ULUCAMI",
                            "to_stop_sequence": 5,
                            "arrival_time": "08:25:00",
                            "intermediate_stop_count": 3,
                            "duration_seconds": 1500,
                        }
                    ],
                }
            ],
            "note": None,
        }
    })
