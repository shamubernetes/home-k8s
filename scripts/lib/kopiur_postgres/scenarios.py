"""Fixture and PVC restore orchestration for Kopiur PostgreSQL drills."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from .bundle import validate_tree_members, verify_bundle
from .drill import DockerDrill, run
from .validators import (
    PAIRED_APPS,
    PG_IMAGE,
    ROOT,
    WHISPARR_CONSISTENCY,
    validate_bazarr_api,
    validate_radarr_api,
)

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import kopiur_radarr_recurring_drill


def fixture(app_name="radarr"):
    if app_name == "whisparr":
        run(
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            str(ROOT / "scripts/tests"),
            "-p",
            "test_kopiur_whisparr.py",
            "-v",
        )
    drill = DockerDrill(app_name, diagnostics=True)
    scratch = os.environ.get("TMPDIR") or None
    if scratch is not None:
        Path(scratch).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="k8s92-pg-", dir=scratch) as temporary:
        base = Path(temporary)
        try:
            config = drill.config_volume("source-config")
            source = drill.database("source-db", drill.databases)
            holder = drill.start(
                "source-config-holder",
                PG_IMAGE,
                user="568:568",
                mounts=[(config, "/config", "rw")],
                command=["sleep", "infinity"],
            )
            run("docker", "exec", "--user", "0", holder, "chown", "568:568", "/config")
            app = drill.app("source-app", source, config)
            drill.healthy(app)
            run("docker", "stop", "-t", "30", app)
            if app_name in PAIRED_APPS:
                run(
                    "docker",
                    "exec",
                    holder,
                    "sh",
                    "-ec",
                    "umask 077; printf native-private-proof > /config/k8s92-private-fixture.bin",
                )
            before = {}
            if app_name == "whisparr":
                drill.sql(
                    source,
                    '''INSERT INTO "MovieMetadata"
                    ("ForeignId", "MetadataSource", "Images", "Title", "OriginalLanguage",
                     "Status", "Runtime", "Recommendations", "ItemType", "Year", "Ratings")
                    VALUES ('native-fixture-identity', 0, '[]', 'Native fixture', 1, 0, 1, '[]', 0, 2026, '{}');
                    INSERT INTO "Movies" ("Path", "Monitored", "QualityProfileId", "MovieMetadataId")
                    SELECT '/media/native-fixture', false, (SELECT min("Id") FROM "QualityProfiles"), "Id"
                    FROM "MovieMetadata" WHERE "ForeignId"='native-fixture-identity';
                    ''',
                    drill.databases[0],
                    "app",
                )
            for database in drill.databases:
                # Require actual application migrations before adding synthetic markers.
                native = drill.counts(source, database)
                assert native, "application did not create PostgreSQL schema"
                drill.sql(
                    source,
                    "CREATE TABLE kopiur_fixture (id integer primary key, value text NOT NULL);"
                    " INSERT INTO kopiur_fixture VALUES (1, 'native-recovery-proof');",
                    database,
                    "app",
                )
                if app_name != "bazarr":
                    drill.provision_scoped_backup(source, database)
                else:
                    drill.provision_bazarr_backup(source)
                before[database] = drill.counts(source, database)
            held_app = None
            if app_name == "whisparr":
                drill.capture_state = drill.config_volume("capture-state")
                held_app = drill.app(
                    "capture-supervisor", source, config, recurring_state=drill.capture_state
                )
                drill.healthy(held_app)
            drill.capture(source, config, drill.databases, baseline=app_name == "whisparr")
            if app_name == "whisparr":
                before = drill.captured_counts
            helper = drill.containers[-1]
            bundle = base / "bundle"
            run("docker", "cp", helper + ":/config/.kopiur-postgres", str(bundle))
            assert verify_bundle(bundle) == drill.databases
            target = drill.database("restore-db", drill.databases)
            drill.restore(target, bundle, drill.databases)
            assert {db: drill.counts(target, db) for db in drill.databases} == before, (
                "table counts differ after restore"
            )
            restored = drill.config_volume("restored-config")
            holder = drill.start(
                "config-copy",
                PG_IMAGE,
                user="568:568",
                mounts=[(restored, "/config", "rw")],
                command=["sleep", "infinity"],
            )
            copied = base / "source-config"
            run("docker", "cp", helper + ":/config", str(copied))
            run("docker", "cp", str(copied) + "/.", holder + ":/config")
            run("docker", "exec", "--user", "0", holder, "chown", "-R", "568:568", "/config")
            restored_app = drill.app("restored-app", target, restored)
            drill.healthy(restored_app)
            for database in drill.databases:
                value = drill.sql(target, "SELECT value FROM kopiur_fixture WHERE id=1", database, "app")
                assert value == "native-recovery-proof"
            if app_name in PAIRED_APPS:
                drill.reject_filetree_race(source, config, helper)
                drill.capture(source, config, drill.databases)
            assert drill.capture(source, config, drill.databases, password="wrong-fixture-password", check=False) != 0
            assert run("docker", "exec", helper, "test", "-e", "/config/.kopiur-postgres/COMPLETE", check=False).returncode != 0
            drill.capture(source, config, drill.databases)
            assert drill.capture(source, config, drill.databases, user="postgres", password=drill.password, check=False) != 0
            assert run("docker", "exec", helper, "test", "-e", "/config/.kopiur-postgres/COMPLETE", check=False).returncode != 0
            # Missing one requested database must reject the entire multi-DB set.
            assert drill.capture(source, config, drill.databases + ["missing_database"], check=False) != 0
            assert run("docker", "exec", helper, "test", "-e", "/config/.kopiur-postgres/COMPLETE", check=False).returncode != 0
            drill.capture(source, config, drill.databases)
            drill.sql(source, f"REVOKE SELECT ON kopiur_fixture FROM {drill.capture_user}", drill.databases[0])
            assert drill.capture(source, config, drill.databases, check=False) != 0
            assert run("docker", "exec", helper, "test", "-e", "/config/.kopiur-postgres/COMPLETE", check=False).returncode != 0
            drill.sql(source, f"GRANT SELECT ON kopiur_fixture TO {drill.capture_user}", drill.databases[0])
            if app_name in PAIRED_APPS:
                # The later CSI view must not replace the paired state generation.
                (copied / "k8s92-private-fixture.bin").write_bytes(b"later-unpaired-state")
            recovered = restore_pvc(copied, app_name, config_mib=256, database_mib=512)
            assert recovered["native_restore"] and recovered["restored_app_ping"]
            if app_name == "whisparr":
                assert recovered["api"]["native_records_equal"] == 1
            recurring = None
            if app_name in ("radarr", "sonarr", "whisparr"):
                if app_name == "whisparr":
                    run("docker", "stop", "-t", "30", drill.prefix + "-capture-supervisor")
                recurring = kopiur_radarr_recurring_drill.qualify(
                    drill, source, config, run, PG_IMAGE, restore_pvc
                )
            print(
                json.dumps(
                    {
                        "fixture": app_name + "-native-pg-plus-config",
                        "status": "passed",
                        "databases": len(before),
                        "recurring_radarr": recurring if app_name == "radarr" else None,
                        "recurring_sonarr": recurring if app_name == "sonarr" else None,
                        "recurring_whisparr": recurring if app_name == "whisparr" else None,
                        "tables_equal": sum(len(tables) for tables in before.values()),
                        "rows_equal": sum(sum(tables.values()) for tables in before.values()),
                        "restored_app_ping": True,
                        "restored_fixture_read": True,
                        "stale_success_rejected": True,
                        "superuser_rejected": True,
                        "restore_pvc_drill": True,
                        "dedicated_grant_sql_exercised": True,
                        "bounded_radarr_pause_and_native_resume": held_app is not None,
                        "future_table_read_and_unrelated_data_write_denial": True,
                        "filetree_aba_rejected": app_name in PAIRED_APPS,
                        "paired_filetree_bytes_equal": recovered.get("paired_filetree_bytes_equal", 0),
                        "network": "none-shared-namespace",
                        "production_data": False,
                    },
                    sort_keys=True,
                )
            )
        finally:
            drill.close()


def restore_pvc(source, app_name, *, config_mib=1024, database_mib=4096, memory_mib=None, observe=None):
    """Read a recovered PVC. Write only new, isolated Docker resources."""
    observe = observe or (lambda stage: None)
    observe("bundle-validation")
    source = Path(source)
    if source.is_symlink() or not source.is_dir():
        raise ValueError("source must be a recovered PVC directory, not a symlink")
    bundle = source / ".kopiur-postgres"
    databases = verify_bundle(bundle)
    metadata = (bundle / "current/metadata").read_text().splitlines()
    accepted_contracts = (
        WHISPARR_CONSISTENCY
        if app_name == "whisparr"
        else ("consistency=single-db-stable-filetree",)
    )
    if app_name in PAIRED_APPS and not (
        "format=2" in metadata and any(contract in metadata for contract in accepted_contracts)
    ):
        raise ValueError(app_name + " requires the paired stable-filetree recovery contract")
    drill = DockerDrill(
        app_name, config_mib=config_mib, database_mib=database_mib, memory_mib=memory_mib
    )
    if databases != drill.databases:
        raise ValueError("archive database set does not match the selected application")
    # Reject links before streaming. Never follow restored links into host files.
    for path in source.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("recovered PVC contains links or special files")
    try:
        observe("database-import")
        target = drill.database("restore-db", databases)
        drill.restore(target, bundle, databases)
        observe("database-equality")
        counts = {db: drill.counts(target, db) for db in databases}
        fingerprints = {db: drill.fingerprints(target, db) for db in databases}
        if any(not tables for tables in counts.values()):
            raise ValueError("restored database schema is empty")
        # A valid log database can contain zero rows. Require main-app data only.
        if not sum(counts[databases[0]].values()):
            raise ValueError("restored main database is empty")
        observe("application-file-import")
        config = drill.config_volume("restored-config")
        holder = drill.start(
            "config-copy",
            PG_IMAGE,
            user="568:568",
            mounts=[(config, "/config", "rw")],
            command=["sleep", "infinity"],
        )
        # Do not copy prior dump generations into the running application's volume.
        process = subprocess.Popen(
            ["docker", "exec", "-i", holder, "tar", "--no-same-owner", "-xf", "-", "-C", "/config"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with tarfile.open(fileobj=process.stdin, mode="w|") as archive:
                paired = bundle / "current/application-state.tar"
                if paired.is_file():
                    with tarfile.open(paired, mode="r:") as original:
                        validate_tree_members(original, config_mib * 1024 * 1024)
                    with tarfile.open(paired, mode="r:") as original:
                        for member in original:
                            data_file = original.extractfile(member) if member.isfile() else None
                            try:
                                archive.addfile(member, data_file)
                            finally:
                                if data_file is not None:
                                    data_file.close()
                else:
                    for path in sorted(source.iterdir()):
                        if path.name != ".kopiur-postgres":
                            archive.add(path, arcname=path.name, recursive=True)
                # Prefer the config bytes paired with this DB export over later PVC bytes.
                data = drill.isolated_config((bundle / "current/application-config").read_bytes())
                member = tarfile.TarInfo(str(Path(drill.config_file).relative_to("/config")))
                member.size, member.mode, member.uid, member.gid = len(data), 0o600, 568, 568
                archive.addfile(member, io.BytesIO(data))
        finally:
            process.stdin.close()
            try:
                result = process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
        if result:
            raise RuntimeError("isolated config import failed; check --config-mib capacity")
        observe("application-file-equality")
        paired_count = 0
        if paired.is_file():
            expected_files = {}
            with tarfile.open(paired, mode="r:") as original:
                for member in original:
                    if member.isfile():
                        with original.extractfile(member) as data_file:
                            expected_files[str(Path(member.name))] = hashlib.file_digest(
                                data_file, "sha256"
                            ).hexdigest()
            expected_files[str(Path(drill.config_file).relative_to("/config"))] = hashlib.sha256(
                data
            ).hexdigest()
            observed = run(
                "docker",
                "exec",
                holder,
                "find",
                "/config",
                "-type",
                "f",
                "-exec",
                "sha256sum",
                "-z",
                "{}",
                "+",
            )
            observed_files = {}
            for record in observed.stdout.split(b"\0"):
                if record:
                    digest, name = record.split(b"  ", 1)
                    observed_files[str(Path(os.fsdecode(name)).relative_to("/config"))] = digest.decode(
                        "ascii"
                    )
            if observed_files != expected_files:
                raise ValueError("paired application file bytes differ after isolated restore")
            paired_count = len(expected_files)
        observe("native-application-boot")
        restored_app = drill.app("restored-app", target, config)
        drill.healthy(restored_app)
        observe("native-api-equality")
        api = {}
        if app_name in PAIRED_APPS:
            target_info = json.loads(run("docker", "inspect", target).stdout)[0]
            app_info = json.loads(run("docker", "inspect", restored_app).stdout)[0]
            if (
                target_info["HostConfig"]["NetworkMode"] != "none"
                or app_info["HostConfig"]["NetworkMode"] != "container:" + target_info["Id"]
                or target_info["HostConfig"].get("PortBindings")
                or app_info["HostConfig"].get("PortBindings")
            ):
                raise ValueError("restored application is not network isolated")
            endpoints = (
                (
                    ("series", "table_shows", "sonarrSeriesId"),
                    ("movies", "table_movies", "radarrId"),
                )
                if app_name == "bazarr"
                else ()
            )
            for endpoint, table, key in endpoints:
                response = json.loads(
                    run(
                        "docker",
                        "exec",
                        restored_app,
                        "curl",
                        "-fsS",
                        "-H",
                        "X-API-KEY: " + drill.api_key,
                        f"http://127.0.0.1:{drill.port}/api/{endpoint}?length=1",
                    ).stdout
                )
                expected = counts["bazarr"][table]
                api[endpoint] = validate_bazarr_api(
                    response,
                    expected,
                    table,
                    key,
                    lambda query: drill.sql(target, query, "bazarr"),
                )
        if app_name in ("radarr", "radarr-3d", "sonarr", "whisparr"):
            endpoint = "series" if app_name == "sonarr" else "movie"
            curl_config = (
                f'url = "http://127.0.0.1:{drill.port}/api/v3/{endpoint}"\n'
                f'header = "X-Api-Key: {drill.api_key}"\n'
            )
            response = json.loads(
                run(
                    "docker",
                    "exec",
                    "-i",
                    restored_app,
                    "curl",
                    "-fsS",
                    "--config",
                    "-",
                    stdin=curl_config.encode(),
                ).stdout
            )
            database = databases[0]
            table = "Series" if app_name == "sonarr" else "Movies"
            api = validate_radarr_api(
                response,
                counts[database][table],
                lambda query: drill.sql(target, query, database),
                app=app_name if app_name in ("sonarr", "whisparr") else "radarr",
            )
        return {
            "app": app_name,
            "native_restore": True,
            "restored_app_ping": True,
            "database_count": len(databases),
            "tables": sum(len(t) for t in counts.values()),
            "rows": sum(sum(t.values()) for t in counts.values()),
            "paired_filetree_bytes_equal": paired_count,
            "table_counts": counts,
            "table_fingerprints": fingerprints,
            "api": api,
            "network": "none-shared-namespace",
        }
    finally:
        try:
            observe("isolated-cleanup")
        finally:
            drill.close()
