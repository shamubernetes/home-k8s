"""Per-app Kopiur PostgreSQL contracts and HTTP API validators."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.kopiur_app_image import resolve_app_image

CAPTURE = ROOT / "kubernetes/components/kopiur-postgres/capture.sh"
RADARR_RECURRING = ROOT / "kubernetes/apps/arrs/sonarr/app/recurring.sh"
PG_IMAGE = "postgres:17@sha256:67f41722b7a8cbdb868a44a4995c846eddfdc2973bccb291ce937dce88ad5675"
RADARR_IMAGE = resolve_app_image("radarr", repo_root=ROOT)
WHISPARR_CONSISTENCY = (
    "consistency=quiesced-whisparr-stable-filetree",
    "consistency=online-per-database-stable-filetree",
)
PAIRED_APPS = ("bazarr", "radarr", "radarr-3d", "sonarr", "whisparr")
CONTRACTS = {
    "radarr": (RADARR_IMAGE, ["radarr_main"], "RADARR", 7878, "/config/config.xml"),
    "radarr-3d": (
        resolve_app_image("radarr-3d", repo_root=ROOT),
        ["radarr_3d_main"],
        "RADARR",
        7878,
        "/config/config.xml",
    ),
    "sonarr": (
        resolve_app_image("sonarr", repo_root=ROOT),
        ["sonarr_main"],
        "SONARR",
        7878,
        "/config/config.xml",
    ),
    "whisparr": (
        resolve_app_image("whisparr", repo_root=ROOT),
        ["whisparrv3_main", "whisparrv3_logs"],
        "WHISPARR",
        7878,
        "/config/config.xml",
    ),
    "bazarr": (
        resolve_app_image("bazarr", repo_root=ROOT),
        ["bazarr"],
        "BAZARR",
        6767,
        "/config/config/config.yaml",
    ),
}


def validate_bazarr_api(response, expected, table, key, sql):
    if (table, key) not in (("table_shows", "sonarrSeriesId"), ("table_movies", "radarrId")):
        raise ValueError("unexpected Bazarr API contract")
    if response["total"] != expected or len(response["data"]) != min(1, expected):
        raise ValueError("restored API count differs from native data")
    if expected:
        record = response["data"][0]
        identity = record[key]
        if type(identity) is not int:
            raise ValueError("restored API record has an invalid identity")
        query = f'''SELECT json_build_object('title', "title", 'path', "path")
                    FROM public."{table}" WHERE "{key}"={identity}'''
        raw = sql(query)
        if not raw or json.loads(raw) != {field: record[field] for field in ("title", "path")}:
            raise ValueError("restored API record differs from native data")
    return {
        "total": expected,
        "representative_record_equal": bool(expected),
        "compared_fields": ["identity", "title", "path"] if expected else [],
    }


def validate_radarr_api(response, expected, sql, *, app="radarr"):
    if app not in ("radarr", "sonarr", "whisparr"):
        raise ValueError("unsupported native catalog application")
    id_key, count_key = (
        ("tvdbId", "series")
        if app == "sonarr"
        else ("foreignId", "movies")
        if app == "whisparr"
        else ("tmdbId", "movies")
    )
    id_type = str if app == "whisparr" else int
    if not isinstance(response, list) or len(response) != expected:
        raise ValueError("restored native application API count differs from native data")
    records = []
    for record in response:
        if type(record.get("id")) is not int or type(record.get(id_key)) is not id_type:
            raise ValueError("restored native API identity is invalid")
        records.append({key: record[key] for key in ("id", id_key, "title", "path")})
    query = '''SELECT coalesce(json_agg(json_build_object(
        'id', m."Id", 'tmdbId', mm."TmdbId", 'title', mm."Title", 'path', m."Path")), '[]'::json)
        FROM "Movies" m JOIN "MovieMetadata" mm ON mm."Id"=m."MovieMetadataId"'''
    if app == "sonarr":
        query = '''SELECT coalesce(json_agg(json_build_object(
            'id', "Id", 'tvdbId', "TvdbId", 'title', "Title", 'path', "Path")), '[]'::json)
            FROM "Series"'''
    if app == "whisparr":
        query = query.replace('\'tmdbId\', mm."TmdbId"', '\'foreignId\', mm."ForeignId"')
    original = json.loads(sql(query))
    if sorted(records, key=lambda row: row["id"]) != sorted(original, key=lambda row: row["id"]):
        raise ValueError("restored native application API records differ from native data")
    encoded = json.dumps(sorted(records, key=lambda row: row["id"]), sort_keys=True).encode()
    return {
        count_key: expected,
        "native_records_equal": len(records),
        "native_records_sha256": hashlib.sha256(encoded).hexdigest(),
    }
