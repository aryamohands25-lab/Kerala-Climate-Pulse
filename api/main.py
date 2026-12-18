
"""FastAPI serving layer for Kerala Climate Pulse."""

from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from api.schemas import (
    Alert,
    Anomaly,
    District,
    Health,
    History,
    LatestReading,
    Ranking,
)
from ingestion.db import get_engine, init_schema

ALIASES = {
    "trivandrum": "thiruvananthapuram",
    "cochin": "ernakulam",
    "calicut": "kozhikode",
}


def create_app(engine: Engine | None = None, *, init_db: bool = True) -> FastAPI:

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if init_db:
            init_schema(app.state.engine)
        yield

    app = FastAPI(
        title="Kerala Climate Pulse API",
        version="1.0.0",
        description="Weather and air quality monitoring across Kerala's 14 districts.",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    app.state.engine = engine or get_engine()

    # Homepage
    @app.get("/", tags=["meta"])
    def home():
        return {
            "project": "Kerala Climate Pulse",
            "description": "Weather and air quality monitoring across Kerala's 14 districts.",
            "status": "running",
            "version": "1.0.0",
            "documentation": "/docs",
            "health_check": "/health",
            "available_endpoints": {
                "districts": "/districts",
                "latest_reading": "/district/{name}/latest",
                "historical_data": "/district/{name}/history",
                "heavy_rain_alerts": "/alerts/heavy-rain",
                "air_quality_alerts": "/alerts/air-quality",
                "aqi_rankings": "/rankings/aqi",
                "rainfall_rankings": "/rankings/rainfall",
                "anomalies": "/anomalies",
            },
        }

    def get_conn(request: Request):
        with request.app.state.engine.connect() as conn:
            yield conn

    Conn = Annotated[Connection, Depends(get_conn)]

    def resolve_district(conn: Connection, name: str) -> dict:
        key = ALIASES.get(name.strip().lower(), name.strip().lower())

        row = conn.execute(
            text(
                "SELECT district_id, district_name "
                "FROM dim_district WHERE LOWER(district_name) = :n"
            ),
            {"n": key},
        ).mappings().first()

        if not row:
            raise HTTPException(
                404,
                f"Unknown district '{name}'. See /districts for valid names.",
            )

        return dict(row)

    @app.get("/health", response_model=Health, tags=["meta"])
    def health(conn: Conn):
        try:
            latest = conn.execute(
                text(
                    "SELECT MAX(observed_at) FROM fact_weather "
                    "WHERE is_forecast = FALSE"
                )
            ).scalar()
        except Exception as exc:
            raise HTTPException(
                503,
                f"database unavailable: {type(exc).__name__}",
            ) from exc

        return Health(
            status="ok",
            database="up",
            latest_observation=latest,
        )

    @app.get("/districts", response_model=list[District], tags=["districts"])
    def districts(conn: Conn):
        rows = conn.execute(
            text(
                "SELECT district_id, district_name, region, latitude, longitude "
                "FROM dim_district ORDER BY district_id"
            )
        ).mappings().all()

        return [dict(row) for row in rows]

    @app.get(
        "/district/{name}/latest",
        response_model=LatestReading,
        tags=["districts"],
    )
    def district_latest(name: str, conn: Conn):
        district = resolve_district(conn, name)

        row = conn.execute(
            text(
                "SELECT * FROM vw_latest_reading "
                "WHERE district_id = :id"
            ),
            {"id": district["district_id"]},
        ).mappings().first()

        if not row:
            raise HTTPException(
                404,
                f"No observations loaded yet for {district['district_name']}.",
            )

        return dict(row)

    @app.get(
        "/district/{name}/history",
        response_model=History,
        tags=["districts"],
    )
    def district_history(
        name: str,
        conn: Conn,
        days: Annotated[int, Query(ge=1, le=30)] = 7,
    ):
        district = resolve_district(conn, name)

        rows = conn.execute(
            text(
                "SELECT * FROM ("
                "SELECT * FROM vw_rolling_rainfall "
                "WHERE district_id = :id "
                "ORDER BY full_date DESC LIMIT :days"
                ") t ORDER BY full_date"
            ),
            {"id": district["district_id"], "days": days},
        ).mappings().all()

        return {
            "district_name": district["district_name"],
            "days": days,
            "records": [dict(row) for row in rows],
        }

    def _alerts(conn: Connection, alert_type: str, days: int) -> list[dict]:
        latest = conn.execute(
            text("SELECT MAX(full_date) FROM vw_daily_district_summary")
        ).scalar()

        if latest is None:
            return []

        if isinstance(latest, str):
            latest = date.fromisoformat(latest)

        cutoff = latest - timedelta(days=days - 1)

        rows = conn.execute(
            text(
                "SELECT * FROM vw_alerts "
                "WHERE alert_type = :t AND full_date >= :cutoff "
                "ORDER BY full_date DESC, observed_value DESC"
            ),
            {"t": alert_type, "cutoff": cutoff},
        ).mappings().all()

        return [dict(row) for row in rows]

    @app.get(
        "/alerts/heavy-rain",
        response_model=list[Alert],
        tags=["alerts"],
    )
    def heavy_rain_alerts(
        conn: Conn,
        days: Annotated[int, Query(ge=1, le=7)] = 1,
    ):
        return _alerts(conn, "HEAVY_RAIN", days)

    @app.get(
        "/alerts/air-quality",
        response_model=list[Alert],
        tags=["alerts"],
    )
    def air_quality_alerts(
        conn: Conn,
        days: Annotated[int, Query(ge=1, le=7)] = 1,
    ):
        return _alerts(conn, "POOR_AIR_QUALITY", days)

    @app.get(
        "/rankings/aqi",
        response_model=list[Ranking],
        tags=["rankings"],
    )
    def aqi_rankings(conn: Conn):
        rows = conn.execute(
            text(
                "SELECT * FROM vw_district_rankings "
                "ORDER BY aqi_rank_worst_first, district_id"
            )
        ).mappings().all()

        return [dict(row) for row in rows]

    @app.get(
        "/rankings/rainfall",
        response_model=list[Ranking],
        tags=["rankings"],
    )
    def rainfall_rankings(conn: Conn):
        rows = conn.execute(
            text(
                "SELECT * FROM vw_district_rankings "
                "ORDER BY rain_rank_today, district_id"
            )
        ).mappings().all()

        return [dict(row) for row in rows]

    @app.get("/anomalies", response_model=list[Anomaly], tags=["ml"])
    def anomalies(
        conn: Conn,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ):
        rows = conn.execute(
            text(
                "SELECT a.district_id, d.district_name, "
                "a.observed_at, a.anomaly_score "
                "FROM gold_anomalies a "
                "JOIN dim_district d ON d.district_id = a.district_id "
                "WHERE a.is_anomaly = TRUE "
                "ORDER BY a.anomaly_score DESC LIMIT :limit"
            ),
            {"limit": limit},
        ).mappings().all()

        return [dict(row) for row in rows]

    return app


app = create_app()
