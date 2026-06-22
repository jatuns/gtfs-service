"""
Query Router
------------
GTFS sorgu endpoint'leri.

Tüm endpoint'ler tenant_id ile filtrelenir ve o tenant'ın
aktif (is_active=True) snapshot'ını kullanır. Böylece eski
import'lar DB'de durur ama sorgular hep güncel veriden döner.

Endpoint'ler:
  GET /routes/{route_id}/stops      → hattın sıralı durakları
  GET /routes/{route_id}/trips      → hattın seferleri (date filtresi opsiyonel)
  GET /stops/{stop_id}/arrivals     → durağa varış saatleri (date filtresi opsiyonel)
  GET /stops/{stop_id}/next         → şu andan sonraki ilk N varış (kısa yol)
  GET /stops/nearby                 → koordinata yakın duraklar (Haversine)
  GET /routes/search                → hat adı/numarası ile arama (ILIKE)
  GET /stops/search                 → durak adı ile arama (ILIKE)
  GET /trips/{trip_id}              → tek seferin tam detayı (route + stops + saatler)
  GET /journey                      → X→Y yolculuk planı (v1: doğrudan seferler)
"""

from datetime import date as date_cls, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from geoalchemy2 import Geography
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.gtfs import (
    Calendar, CalendarDate, GtfsSnapshot, Route, Stop, Trip, StopTime
)
from app.schemas.query import (
    JourneyResponse,
    RouteSearchResponse,
    RouteStopsResponse,
    RouteTripsResponse,
    RoutesListResponse,
    StopArrivalsResponse,
    StopNextResponse,
    StopSearchResponse,
    StopsNearbyResponse,
    TripDetailResponse,
)
from app.services.journey_planner import plan_journeys

router = APIRouter(tags=["Query"])

# GTFS calendars.txt → weekday kolon sırası (Pazartesi=0 ile uyumlu)
# datetime.weekday() Pazartesi=0, Pazar=6 döner.
_WEEKDAY_COLUMNS = [
    "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday",
]

# Burulas saat dilimi. İleride agency_timezone'dan dinamik okuyabiliriz.
_LOCAL_TZ = ZoneInfo("Europe/Istanbul")


# ─────────────────────────────────────────
# YARDIMCI — aktif snapshot'ı getir
# ─────────────────────────────────────────
def _get_active_snapshot(db: Session, tenant_id: str) -> GtfsSnapshot:
    """
    Verilen tenant için is_active=True olan snapshot'ı döndürür.
    Yoksa 404 atar.
    """
    snap = (
        db.query(GtfsSnapshot)
        .filter(GtfsSnapshot.tenant_id == tenant_id)
        .filter(GtfsSnapshot.is_active == True)  # noqa: E712
        .order_by(GtfsSnapshot.id.desc())
        .first()
    )
    if not snap:
        raise HTTPException(
            status_code=404,
            detail=f"'{tenant_id}' için aktif snapshot bulunamadı",
        )
    return snap


# ─────────────────────────────────────────
# YARDIMCI — bir tarihte çalışan service_id'leri bul
# ─────────────────────────────────────────
def _parse_date(s: str) -> date_cls:
    """
    'YYYY-MM-DD' → date.
    Geçersizse 400 atar.
    """
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            400, f"Geçersiz tarih formatı: '{s}'. Beklenen format: YYYY-MM-DD"
        )


def _active_service_ids(
    db: Session, snapshot_id: int, target_date: date_cls
) -> list[str]:
    """
    Belirtilen tarihte aktif olan service_id listesini döndürür.

    İki kaynak birleştirilir:
      1) calendars (haftalık tarife)
         - Servis start_date..end_date aralığında olmalı
         - O tarihin haftanın günü kolonu (örn: monday) 1 olmalı
      2) calendar_dates (istisna günler) — opsiyonel tablo
         - exception_type=1 → eklenen servis (calendar'da olmasa bile)
         - exception_type=2 → çıkarılan servis (calendar'da olsa bile)

    Algoritma:
      base = {calendar'dan gelen service_id'ler}
      added = {calendar_dates'te o tarih için type=1 olanlar}
      removed = {calendar_dates'te o tarih için type=2 olanlar}
      sonuç = (base ∪ added) − removed

    Tarihler DB'de 'YYYYMMDD' formatında (Burulas verisi öyle gönderiyor).
    Bu format string olarak da doğru sıralanır (lexicographic ordering).
    """
    weekday_col_name = _WEEKDAY_COLUMNS[target_date.weekday()]
    weekday_col = getattr(Calendar, weekday_col_name)
    date_str = target_date.strftime("%Y%m%d")  # "20260604"

    # 1) calendar tabanı
    base_rows = (
        db.query(Calendar.service_id)
        .filter(Calendar.snapshot_id == snapshot_id)
        .filter(weekday_col == 1)
        .filter(Calendar.start_date <= date_str)
        .filter(Calendar.end_date >= date_str)
        .all()
    )
    base = {r[0] for r in base_rows}

    # 2) istisnalar
    exception_rows = (
        db.query(CalendarDate.service_id, CalendarDate.exception_type)
        .filter(CalendarDate.snapshot_id == snapshot_id)
        .filter(CalendarDate.date == date_str)
        .all()
    )
    added = {sid for sid, t in exception_rows if t == 1}
    removed = {sid for sid, t in exception_rows if t == 2}

    return list((base | added) - removed)


def _now_local() -> datetime:
    """Yerel saat (Europe/Istanbul). Test edilebilirlik için ayrı fonksiyon."""
    return datetime.now(_LOCAL_TZ)


# ─────────────────────────────────────────
# GET /routes
# Tüm hatları listele
# ─────────────────────────────────────────
@router.get(
    "/routes",
    response_model=RoutesListResponse,
    summary="Tüm hatları listele",
)
def list_routes(
    limit: int = Query(50, ge=1, le=500),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Aktif snapshot'taki tüm hatları döndürür.
    route_short_name'e göre alfabetik sıralıdır.
    """
    snap = _get_active_snapshot(db, tenant_id)

    rows = (
        db.query(
            Route.route_id,
            Route.route_short_name,
            Route.route_long_name,
            Route.agency_id,
            Route.route_type,
        )
        .filter(Route.snapshot_id == snap.id)
        .order_by(Route.route_short_name.asc())
        .limit(limit)
        .all()
    )

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "route_count": len(rows),
        "routes": [
            {
                "route_id": r.route_id,
                "route_short_name": r.route_short_name,
                "route_long_name": r.route_long_name,
                "agency_id": r.agency_id,
                "route_type": r.route_type,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /routes/{route_id}/stops
# ─────────────────────────────────────────
@router.get(
    "/routes/{route_id}/stops",
    response_model=RouteStopsResponse,
    summary="Hattın sıralı durakları",
    responses={
        404: {"description": "Belirtilen route_id bulunamadı"},
    },
)
def get_route_stops(
    route_id: str,
    direction_id: int | None = Query(
        None, description="0=gidiş, 1=dönüş. Belirtilmezse tüm yönler."
    ),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Bir hattın duraklarını sıralı olarak döndürür.

    Mantık:
      1. route_id'ye ait bir trip seç (örnek olarak ilk trip yeterli,
         çünkü aynı route + direction için stop dizisi aynıdır)
      2. O trip'in stop_times kayıtlarını stop_sequence'a göre sırala
      3. Her stop_id için Stop tablosundan ad/koord bilgisini join et
    """
    snap = _get_active_snapshot(db, tenant_id)

    # 1. Hattın varlığını doğrula
    route_exists = (
        db.query(Route.id)
        .filter(Route.snapshot_id == snap.id)
        .filter(Route.route_id == route_id)
        .first()
    )
    if not route_exists:
        raise HTTPException(404, f"route_id={route_id} bulunamadı")

    # 2. Örnek bir trip seç
    trip_q = (
        db.query(Trip.trip_id)
        .filter(Trip.snapshot_id == snap.id)
        .filter(Trip.route_id == route_id)
    )
    if direction_id is not None:
        trip_q = trip_q.filter(Trip.direction_id == direction_id)

    trip_row = trip_q.first()
    if not trip_row:
        raise HTTPException(
            404,
            f"route_id={route_id} için sefer bulunamadı"
            + (f" (direction_id={direction_id})" if direction_id is not None else ""),
        )
    sample_trip_id = trip_row[0]

    # 3. O trip'in stop_times'larını Stop ile join'le, sequence'a göre sırala
    rows = (
        db.query(
            StopTime.stop_sequence,
            StopTime.arrival_time,
            StopTime.departure_time,
            Stop.stop_id,
            Stop.stop_name,
            Stop.stop_lat,
            Stop.stop_lon,
        )
        .join(
            Stop,
            (Stop.stop_id == StopTime.stop_id)
            & (Stop.snapshot_id == StopTime.snapshot_id),
        )
        .filter(StopTime.snapshot_id == snap.id)
        .filter(StopTime.trip_id == sample_trip_id)
        .order_by(StopTime.stop_sequence.asc())
        .all()
    )

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "route_id": route_id,
        "direction_id": direction_id,
        "sample_trip_id": sample_trip_id,
        "stop_count": len(rows),
        "stops": [
            {
                "sequence": r.stop_sequence,
                "stop_id": r.stop_id,
                "stop_name": r.stop_name,
                "stop_lat": r.stop_lat,
                "stop_lon": r.stop_lon,
                "arrival_time": r.arrival_time,
                "departure_time": r.departure_time,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /routes/{route_id}/trips
# ─────────────────────────────────────────
@router.get(
    "/routes/{route_id}/trips",
    response_model=RouteTripsResponse,
    summary="Hattın seferleri (kalkış saatine göre)",
    responses={
        400: {"description": "Geçersiz date formatı (YYYY-MM-DD bekleniyor)"},
    },
)
def get_route_trips(
    route_id: str,
    direction_id: int | None = Query(None, description="0=gidiş, 1=dönüş"),
    service_id: str | None = Query(None, description="Belirli bir servis (gün) için filtre"),
    date: str | None = Query(
        None,
        description="YYYY-MM-DD. Verilirse o tarihte çalışan seferler döner.",
    ),
    limit: int = Query(200, ge=1, le=2000),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Bir hatta ait seferleri listeler.

    Her trip için ilk durağın kalkış saatini (start_time) ekliyoruz,
    çünkü saat sırasına göre göstermek istiyoruz.

    date verilirse: o tarihin haftanın gününe göre çalışan service_id'ler
    bulunur ve sefer listesi onlara filtrelenir. service_id ile birlikte
    verilebilir — ikisi de uygulanır (AND).
    """
    snap = _get_active_snapshot(db, tenant_id)

    # date verildiyse o gün çalışan service_id'leri çek
    active_services: list[str] | None = None
    if date is not None:
        target = _parse_date(date)
        active_services = _active_service_ids(db, snap.id, target)
        if not active_services:
            # O gün hiç servis yok → boş cevap, sorgu yapmaya gerek yok
            return {
                "tenant_id": tenant_id,
                "snapshot_id": snap.id,
                "route_id": route_id,
                "direction_id": direction_id,
                "service_id": service_id,
                "date": date,
                "trip_count": 0,
                "trips": [],
            }

    # İlk durağın departure_time'ı = sefer başlangıç saati
    # stop_sequence en küçük olan stop_time
    # Burada subquery ile MIN(stop_sequence)'ı buluyoruz
    first_stop_sq = (
        db.query(
            StopTime.trip_id.label("trip_id"),
            func.min(StopTime.stop_sequence).label("min_seq"),
        )
        .filter(StopTime.snapshot_id == snap.id)
        .group_by(StopTime.trip_id)
        .subquery()
    )

    q = (
        db.query(
            Trip.trip_id,
            Trip.service_id,
            Trip.direction_id,
            Trip.shape_id,
            Trip.trip_headsign,
            StopTime.departure_time.label("start_time"),
        )
        .join(first_stop_sq, first_stop_sq.c.trip_id == Trip.trip_id)
        .join(
            StopTime,
            (StopTime.trip_id == Trip.trip_id)
            & (StopTime.snapshot_id == Trip.snapshot_id)
            & (StopTime.stop_sequence == first_stop_sq.c.min_seq),
        )
        .filter(Trip.snapshot_id == snap.id)
        .filter(Trip.route_id == route_id)
    )

    if direction_id is not None:
        q = q.filter(Trip.direction_id == direction_id)
    if service_id is not None:
        q = q.filter(Trip.service_id == service_id)
    if active_services is not None:
        q = q.filter(Trip.service_id.in_(active_services))

    rows = q.order_by(StopTime.departure_time.asc()).limit(limit).all()

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "route_id": route_id,
        "direction_id": direction_id,
        "service_id": service_id,
        "date": date,
        "trip_count": len(rows),
        "trips": [
            {
                "trip_id": r.trip_id,
                "service_id": r.service_id,
                "direction_id": r.direction_id,
                "shape_id": r.shape_id,
                "trip_headsign": r.trip_headsign,
                "start_time": r.start_time,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /stops/{stop_id}/arrivals
# ─────────────────────────────────────────
@router.get(
    "/stops/{stop_id}/arrivals",
    response_model=StopArrivalsResponse,
    summary="Bir durağa varış saatleri",
    responses={
        404: {"description": "Belirtilen stop_id bulunamadı"},
        400: {"description": "Geçersiz date formatı"},
    },
)
def get_stop_arrivals(
    stop_id: str,
    from_time: str | None = Query(
        None, description="HH:MM:SS — bu saatten itibaren (dahil)"
    ),
    to_time: str | None = Query(
        None, description="HH:MM:SS — bu saate kadar (dahil)"
    ),
    date: str | None = Query(
        None,
        description="YYYY-MM-DD. Verilirse sadece o gün çalışan seferler döner.",
    ),
    route_id: str | None = Query(None, description="Belirli hat için filtre"),
    limit: int = Query(100, ge=1, le=1000),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Bir durağa varış saatlerini döndürür.

    Her satır = bir sefer × bu durak.
    Saat aralığı verilirse o aralıkta filtrelenir.

    date verilirse: o tarihin haftanın gününe uyan service_id'ler bulunur
    ve sadece o servislere ait varışlar döner. Pazartesi/Pazar farkını
    böyle ayırırız.
    """
    snap = _get_active_snapshot(db, tenant_id)

    # date verildiyse o gün çalışan service_id'leri çek
    active_services: list[str] | None = None
    if date is not None:
        target = _parse_date(date)
        active_services = _active_service_ids(db, snap.id, target)
        if not active_services:
            # O gün hiç servis yok → boş cevap
            stop_empty = (
                db.query(Stop)
                .filter(Stop.snapshot_id == snap.id)
                .filter(Stop.stop_id == stop_id)
                .first()
            )
            if not stop_empty:
                raise HTTPException(404, f"stop_id={stop_id} bulunamadı")
            return {
                "tenant_id": tenant_id,
                "snapshot_id": snap.id,
                "stop_id": stop_id,
                "stop_name": stop_empty.stop_name,
                "stop_lat": stop_empty.stop_lat,
                "stop_lon": stop_empty.stop_lon,
                "filters": {
                    "from_time": from_time,
                    "to_time": to_time,
                    "date": date,
                    "route_id": route_id,
                    "limit": limit,
                },
                "arrival_count": 0,
                "arrivals": [],
            }

    # Durağın varlığını ve adını al
    stop = (
        db.query(Stop)
        .filter(Stop.snapshot_id == snap.id)
        .filter(Stop.stop_id == stop_id)
        .first()
    )
    if not stop:
        raise HTTPException(404, f"stop_id={stop_id} bulunamadı")

    # stop_times → trips join ile hat bilgisini de getir
    q = (
        db.query(
            StopTime.arrival_time,
            StopTime.departure_time,
            StopTime.stop_sequence,
            Trip.trip_id,
            Trip.route_id,
            Trip.direction_id,
            Trip.trip_headsign,
            Trip.service_id,
        )
        .join(
            Trip,
            (Trip.trip_id == StopTime.trip_id)
            & (Trip.snapshot_id == StopTime.snapshot_id),
        )
        .filter(StopTime.snapshot_id == snap.id)
        .filter(StopTime.stop_id == stop_id)
    )

    if from_time is not None:
        q = q.filter(StopTime.arrival_time >= from_time)
    if to_time is not None:
        q = q.filter(StopTime.arrival_time <= to_time)
    if route_id is not None:
        q = q.filter(Trip.route_id == route_id)
    if active_services is not None:
        q = q.filter(Trip.service_id.in_(active_services))

    rows = q.order_by(StopTime.arrival_time.asc()).limit(limit).all()

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "stop_id": stop_id,
        "stop_name": stop.stop_name,
        "stop_lat": stop.stop_lat,
        "stop_lon": stop.stop_lon,
        "filters": {
            "from_time": from_time,
            "to_time": to_time,
            "date": date,
            "route_id": route_id,
            "limit": limit,
        },
        "arrival_count": len(rows),
        "arrivals": [
            {
                "arrival_time": r.arrival_time,
                "departure_time": r.departure_time,
                "trip_id": r.trip_id,
                "route_id": r.route_id,
                "direction_id": r.direction_id,
                "trip_headsign": r.trip_headsign,
                "service_id": r.service_id,
                "stop_sequence": r.stop_sequence,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /stops/{stop_id}/next
# Pratik kısa yol: "şu andan itibaren ilk N varış, bugün"
# ─────────────────────────────────────────
@router.get(
    "/stops/{stop_id}/next",
    response_model=StopNextResponse,
    summary="Şu andan sonraki ilk N varış",
    responses={
        404: {"description": "Belirtilen stop_id bulunamadı"},
    },
)
def get_stop_next_arrivals(
    stop_id: str,
    count: int = Query(10, ge=1, le=50, description="Kaç tane sonraki varış"),
    route_id: str | None = Query(None, description="Belirli hat için filtre"),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Şu andan (Europe/Istanbul) itibaren bu durağa gelecek ilk N varış.

    'Bir sonraki otobüs ne zaman?' sorusunun cevabı.

    Mantık:
      1. Yerel saati al → tarih + saat
      2. O tarihte çalışan service_id'leri bul (calendars)
      3. stop_times'ı: snapshot + stop + service + arrival_time >= now ile filtrele
      4. arrival_time'a göre sırala, count kadar al

    Not: GTFS arrival_time 24:00:00'ı geçebilir ("25:30:00" = ertesi gün 01:30).
    Şu an gece 01:00 olduğunda dünün servisinden gelen "25:00:00" varışları
    da görmek isteyebiliriz — şimdilik bu uç durumu atlıyoruz, basit tutuyoruz.
    """
    snap = _get_active_snapshot(db, tenant_id)

    # Durağı al
    stop = (
        db.query(Stop)
        .filter(Stop.snapshot_id == snap.id)
        .filter(Stop.stop_id == stop_id)
        .first()
    )
    if not stop:
        raise HTTPException(404, f"stop_id={stop_id} bulunamadı")

    now = _now_local()
    today = now.date()
    now_hhmmss = now.strftime("%H:%M:%S")

    active_services = _active_service_ids(db, snap.id, today)
    if not active_services:
        return {
            "tenant_id": tenant_id,
            "snapshot_id": snap.id,
            "stop_id": stop_id,
            "stop_name": stop.stop_name,
            "now_local": now.isoformat(),
            "date": today.isoformat(),
            "arrival_count": 0,
            "arrivals": [],
            "note": "Bugün için aktif servis bulunamadı (tarih takvim dışı olabilir).",
        }

    q = (
        db.query(
            StopTime.arrival_time,
            StopTime.departure_time,
            StopTime.stop_sequence,
            Trip.trip_id,
            Trip.route_id,
            Trip.direction_id,
            Trip.trip_headsign,
            Trip.service_id,
        )
        .join(
            Trip,
            (Trip.trip_id == StopTime.trip_id)
            & (Trip.snapshot_id == StopTime.snapshot_id),
        )
        .filter(StopTime.snapshot_id == snap.id)
        .filter(StopTime.stop_id == stop_id)
        .filter(Trip.service_id.in_(active_services))
        .filter(StopTime.arrival_time >= now_hhmmss)
    )
    if route_id is not None:
        q = q.filter(Trip.route_id == route_id)

    rows = q.order_by(StopTime.arrival_time.asc()).limit(count).all()

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "stop_id": stop_id,
        "stop_name": stop.stop_name,
        "stop_lat": stop.stop_lat,
        "stop_lon": stop.stop_lon,
        "now_local": now.isoformat(),
        "date": today.isoformat(),
        "weekday": _WEEKDAY_COLUMNS[today.weekday()],
        "active_service_count": len(active_services),
        "arrival_count": len(rows),
        "arrivals": [
            {
                "arrival_time": r.arrival_time,
                "departure_time": r.departure_time,
                "trip_id": r.trip_id,
                "route_id": r.route_id,
                "direction_id": r.direction_id,
                "trip_headsign": r.trip_headsign,
                "service_id": r.service_id,
                "stop_sequence": r.stop_sequence,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /stops/nearby
# Bir noktaya yakın durakları, mesafeyle birlikte döner.
# ─────────────────────────────────────────
@router.get(
    "/stops/nearby",
    response_model=StopsNearbyResponse,
    summary="Koordinata yakın duraklar (PostGIS ST_DWithin)",
    responses={
        422: {"description": "Geçersiz lat/lon/radius_m değeri"},
    },
)
def get_stops_nearby(
    lat: float = Query(..., ge=-90, le=90, description="Enlem (derece)"),
    lon: float = Query(..., ge=-180, le=180, description="Boylam (derece)"),
    radius_m: int = Query(
        500, ge=1, le=10_000,
        description="Arama yarıçapı (metre). Maks 10 km.",
    ),
    limit: int = Query(20, ge=1, le=200),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Verilen (lat, lon) noktasına `radius_m` metreden yakın durakları,
    en yakından uzağa sıralı olarak döndürür.

    PostGIS sürümü (eskiden Haversine SQL'di):
      - Stop.geom → geography(Point, 4326), GiST index'li
      - ST_DWithin(geom, nokta, metre) → index'le aday kümeyi daraltır;
        tüm tabloyu taramaz, sadece bounding-box içindekilere bakar
      - ST_Distance(geom, nokta) → metre cinsinden gerçek geodesic mesafe
        (Haversine'ın küre yaklaşımından daha doğru — spheroid hesabı)

    ST_MakePoint(x, y) sırası: x=BOYLAM, y=ENLEM. Klasik tuzak.
    """
    snap = _get_active_snapshot(db, tenant_id)

    # Sorgu noktası — geography tipine cast ediyoruz ki ST_DWithin
    # metre cinsinden çalışsın ve GiST index'i kullanabilsin.
    point = func.ST_SetSRID(
        func.ST_MakePoint(lon, lat), 4326
    ).cast(Geography)

    distance_m_expr = func.ST_Distance(Stop.geom, point).label("distance_m")

    rows = (
        db.query(
            Stop.stop_id,
            Stop.stop_name,
            Stop.stop_lat,
            Stop.stop_lon,
            distance_m_expr,
        )
        .filter(Stop.snapshot_id == snap.id)
        .filter(Stop.geom.isnot(None))
        .filter(func.ST_DWithin(Stop.geom, point, radius_m))
        .order_by(distance_m_expr.asc())
        .limit(limit)
        .all()
    )

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "query": {
            "lat": lat,
            "lon": lon,
            "radius_m": radius_m,
            "limit": limit,
        },
        "stop_count": len(rows),
        "stops": [
            {
                "stop_id": r.stop_id,
                "stop_name": r.stop_name,
                "stop_lat": r.stop_lat,
                "stop_lon": r.stop_lon,
                "distance_m": round(float(r.distance_m), 1),
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /routes/search
# Hat adı / numarası ile arama (ILIKE %q%).
# ─────────────────────────────────────────
@router.get(
    "/routes/search",
    response_model=RouteSearchResponse,
    summary="Hat adı/numarası ile arama (ILIKE)",
)
def search_routes(
    q: str = Query(..., min_length=1, max_length=64, description="Arama metni"),
    limit: int = Query(20, ge=1, le=100),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Hat numarası veya uzun adında geçen metni arar.

    ILIKE = büyük/küçük harf duyarsız LIKE (PostgreSQL). Türkçe karakter
    duyarlılığı PostgreSQL'in collation'ına bağlı; default 'en_US.UTF-8'
    için 'i' ↔ 'I', 'a' ↔ 'A' eşleşir, ama 'ı' ↔ 'I' eşleşmeyebilir.
    Gerçek bir prodüksiyon servisinde unaccent extension veya icu collation
    kullanırdık — şimdilik yeterli.

    Sıralama: önce route_short_name'e göre — '101' önce '1010'dan gelir
    çünkü PostgreSQL string sıralaması lexicographic ('1', '10', '101'...).
    """
    snap = _get_active_snapshot(db, tenant_id)

    pattern = f"%{q}%"
    rows = (
        db.query(
            Route.route_id,
            Route.route_short_name,
            Route.route_long_name,
            Route.agency_id,
            Route.route_type,
        )
        .filter(Route.snapshot_id == snap.id)
        .filter(
            or_(
                Route.route_short_name.ilike(pattern),
                Route.route_long_name.ilike(pattern),
                Route.route_id.ilike(pattern),
            )
        )
        .order_by(Route.route_short_name.asc())
        .limit(limit)
        .all()
    )

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "query": {"q": q, "limit": limit},
        "result_count": len(rows),
        "routes": [
            {
                "route_id": r.route_id,
                "route_short_name": r.route_short_name,
                "route_long_name": r.route_long_name,
                "agency_id": r.agency_id,
                "route_type": r.route_type,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /stops/search
# Durak adı ile arama.
# ─────────────────────────────────────────
@router.get(
    "/stops/search",
    response_model=StopSearchResponse,
    summary="Durak adı/stop_id ile arama (ILIKE)",
)
def search_stops(
    q: str = Query(..., min_length=1, max_length=64, description="Arama metni"),
    limit: int = Query(20, ge=1, le=100),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Durak adında veya stop_id'sinde geçen metni arar.

    Kullanıcı "fsm", "armutköy", "D13-136" gibi şeyler arayabilir —
    hem stop_name'e hem stop_id'ye ILIKE ile bakıyoruz.
    """
    snap = _get_active_snapshot(db, tenant_id)

    pattern = f"%{q}%"
    rows = (
        db.query(
            Stop.stop_id,
            Stop.stop_name,
            Stop.stop_lat,
            Stop.stop_lon,
            Stop.wheelchair_boarding,
        )
        .filter(Stop.snapshot_id == snap.id)
        .filter(
            or_(
                Stop.stop_name.ilike(pattern),
                Stop.stop_id.ilike(pattern),
            )
        )
        .order_by(Stop.stop_name.asc())
        .limit(limit)
        .all()
    )

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "query": {"q": q, "limit": limit},
        "result_count": len(rows),
        "stops": [
            {
                "stop_id": r.stop_id,
                "stop_name": r.stop_name,
                "stop_lat": r.stop_lat,
                "stop_lon": r.stop_lon,
                "wheelchair_boarding": r.wheelchair_boarding,
            }
            for r in rows
        ],
    }


# ─────────────────────────────────────────
# GET /trips/{trip_id}
# Tek seferin tam detayı: trip + route + sıralı duraklar + saatler
# ─────────────────────────────────────────
@router.get(
    "/trips/{trip_id}",
    response_model=TripDetailResponse,
    summary="Bir seferin tam detayı (route + sıralı duraklar + saatler)",
    responses={
        404: {"description": "Belirtilen trip_id bulunamadı"},
    },
)
def get_trip_detail(
    trip_id: str,
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Bir seferin tam detayını döndürür:
      - Trip meta verisi (route_id, service_id, direction, headsign)
      - Hat bilgisi (route_short_name, route_long_name)
      - Sıralı durak listesi (her durakta arrival/departure_time)
      - Türetilen alanlar:
          * start_time = ilk durağın departure_time'ı
          * end_time   = son durağın arrival_time'ı
          * stop_count = toplam durak sayısı

    'Saat 08:15 kalkışlı 101 seferi nereden nereye gidiyor, hangi
    duraklardan geçiyor, kaç dakika sürüyor?' sorusunun cevabı.
    """
    snap = _get_active_snapshot(db, tenant_id)

    # 1. Trip + Route join — tek sorguda meta + hat bilgisi
    trip_row = (
        db.query(
            Trip.trip_id,
            Trip.route_id,
            Trip.service_id,
            Trip.direction_id,
            Trip.shape_id,
            Trip.trip_headsign,
            Trip.wheelchair_accessible,
            Trip.bikes_allowed,
            Route.route_short_name,
            Route.route_long_name,
        )
        .outerjoin(
            Route,
            (Route.route_id == Trip.route_id)
            & (Route.snapshot_id == Trip.snapshot_id),
        )
        .filter(Trip.snapshot_id == snap.id)
        .filter(Trip.trip_id == trip_id)
        .first()
    )
    if not trip_row:
        raise HTTPException(404, f"trip_id={trip_id} bulunamadı")

    # 2. Stop_times + Stop join, sequence sırasıyla
    stop_rows = (
        db.query(
            StopTime.stop_sequence,
            StopTime.arrival_time,
            StopTime.departure_time,
            StopTime.pickup_type,
            StopTime.drop_off_type,
            StopTime.shape_dist_traveled,
            Stop.stop_id,
            Stop.stop_name,
            Stop.stop_lat,
            Stop.stop_lon,
        )
        .join(
            Stop,
            (Stop.stop_id == StopTime.stop_id)
            & (Stop.snapshot_id == StopTime.snapshot_id),
        )
        .filter(StopTime.snapshot_id == snap.id)
        .filter(StopTime.trip_id == trip_id)
        .order_by(StopTime.stop_sequence.asc())
        .all()
    )

    # 3. Türetilen alanlar
    start_time = stop_rows[0].departure_time if stop_rows else None
    end_time = stop_rows[-1].arrival_time if stop_rows else None

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "trip_id": trip_row.trip_id,
        "route_id": trip_row.route_id,
        "route_short_name": trip_row.route_short_name,
        "route_long_name": trip_row.route_long_name,
        "service_id": trip_row.service_id,
        "direction_id": trip_row.direction_id,
        "shape_id": trip_row.shape_id,
        "trip_headsign": trip_row.trip_headsign,
        "wheelchair_accessible": trip_row.wheelchair_accessible,
        "bikes_allowed": trip_row.bikes_allowed,
        "start_time": start_time,
        "end_time": end_time,
        "stop_count": len(stop_rows),
        "stops": [
            {
                "sequence": r.stop_sequence,
                "stop_id": r.stop_id,
                "stop_name": r.stop_name,
                "stop_lat": r.stop_lat,
                "stop_lon": r.stop_lon,
                "arrival_time": r.arrival_time,
                "departure_time": r.departure_time,
                "pickup_type": r.pickup_type,
                "drop_off_type": r.drop_off_type,
                "shape_dist_traveled": r.shape_dist_traveled,
            }
            for r in stop_rows
        ],
    }


# ─────────────────────────────────────────
# GET /journey
# v2: Doğrudan + 1 aktarmalı yolculuk planlama
# ─────────────────────────────────────────
@router.get(
    "/journey",
    response_model=JourneyResponse,
    summary="Yolculuk planı (X → Y, direct + 1-aktarmalı)",
    responses={
        400: {"description": "Geçersiz date formatı"},
    },
)
def plan_journey(
    from_stop: str = Query(..., description="Biniş durağı stop_id"),
    to_stop: str = Query(..., description="İniş durağı stop_id"),
    from_time: str = Query(
        ..., description="En erken kalkış saati (HH:MM:SS)"
    ),
    date: str = Query(
        ..., description="Yolculuk tarihi (YYYY-MM-DD) — servis günü belirler"
    ),
    max_transfers: int = Query(
        1, ge=0, le=1,
        description="0 = sadece direct, 1 = direct + 1-aktarmalı (default)",
    ),
    min_transfer_seconds: int = Query(
        120, ge=0, le=900,
        description="Aktarma için minimum bekleme süresi (saniye, default 120 = 2 dk)",
    ),
    limit: int = Query(5, ge=1, le=20),
    tenant_id: str = Query("burulas"),
    db: Session = Depends(get_db),
):
    """
    Verilen tarih ve saatte from_stop'tan to_stop'a yolculuk önerileri.

    v2 kapsamı:
      - Doğrudan seferler (aynı trip X'i ve Y'yi sırayla ziyaret eder)
      - 1 aktarmalı seferler (aynı durakta otobüs değiştirme, min_transfer_seconds)

    Sıralama: arrival_time → transfer_count → duration.
    Aynı (trip1[, trip2]) imzası tekrar etmez.

    v3 planı (ileride): 2+ aktarma, yürüme transferleri.
    """
    snap = _get_active_snapshot(db, tenant_id)
    target = _parse_date(date)

    active = _active_service_ids(db, snap.id, target)
    weekday = _WEEKDAY_COLUMNS[target.weekday()]

    query_echo = {
        "from_stop": from_stop,
        "to_stop": to_stop,
        "from_time": from_time,
        "date": date,
        "max_transfers": max_transfers,
        "min_transfer_seconds": min_transfer_seconds,
        "limit": limit,
    }

    if not active:
        return {
            "tenant_id": tenant_id,
            "snapshot_id": snap.id,
            "query": query_echo,
            "weekday": weekday,
            "active_service_count": 0,
            "journey_count": 0,
            "journeys": [],
            "note": f"{date} tarihinde aktif servis yok.",
        }

    journeys = plan_journeys(
        db=db,
        snapshot_id=snap.id,
        from_stop=from_stop,
        to_stop=to_stop,
        from_time=from_time,
        active_service_ids=active,
        max_transfers=max_transfers,
        min_transfer_seconds=min_transfer_seconds,
        limit=limit,
    )

    def _leg_dict(leg):
        return {
            "trip_id": leg.trip_id,
            "route_id": leg.route_id,
            "route_short_name": leg.route_short_name,
            "trip_headsign": leg.trip_headsign,
            "from_stop_id": leg.from_stop_id,
            "from_stop_name": leg.from_stop_name,
            "from_stop_sequence": leg.from_stop_sequence,
            "departure_time": leg.departure_time,
            "to_stop_id": leg.to_stop_id,
            "to_stop_name": leg.to_stop_name,
            "to_stop_sequence": leg.to_stop_sequence,
            "arrival_time": leg.arrival_time,
            "intermediate_stop_count": leg.intermediate_stop_count,
            "duration_seconds": leg.duration_seconds,
        }

    return {
        "tenant_id": tenant_id,
        "snapshot_id": snap.id,
        "query": query_echo,
        "weekday": weekday,
        "active_service_count": len(active),
        "journey_count": len(journeys),
        "journeys": [
            {
                "transfer_count": j.transfer_count,
                "departure_time": j.departure_time,
                "arrival_time": j.arrival_time,
                "total_duration_seconds": j.total_duration_seconds,
                "legs": [_leg_dict(leg) for leg in j.legs],
            }
            for j in journeys
        ],
        "note": (
            "Yolculuk bulunamadı (doğrudan ya da aktarmalı)."
            if not journeys else None
        ),
    }
