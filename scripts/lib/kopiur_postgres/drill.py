"""Isolated Docker, PostgreSQL provisioning, capture, restore, and race harness."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import threading
import uuid
import xml.etree.ElementTree as ET

from .. import kopiur_docker
from .bundle import verify_bundle
from .validators import CAPTURE, CONTRACTS, PAIRED_APPS, PG_IMAGE, RADARR_RECURRING, ROOT

DRILL_LABEL_KEY = "home-k8s.kopiur-postgres-drill"
DRILL_LABEL_VALUE = "true"


def run(*args, stdin=None, check=True, timeout=180, env=None):
    def _on_error(result):
        # Commands/env and database output may contain private data. Never echo them.
        raise RuntimeError(f"{args[0]} operation failed with exit {result.returncode}")

    return kopiur_docker.run_command(
        args,
        stdin=stdin,
        check=check,
        timeout=timeout,
        env=env,
        on_error=_on_error,
        runner=subprocess.run,
    )


def _docker(*args, check=True, timeout=180, env=None, stdin=None):
    return run("docker", *args, stdin=stdin, check=check, timeout=timeout, env=env)


class DockerDrill:
    def __init__(self, app="radarr", diagnostics=False, config_mib=256, database_mib=512, memory_mib=None):
        self.app_name = app
        self.image, self.databases, self.env_prefix, self.port, self.config_file = CONTRACTS[app]
        self.diagnostics = diagnostics
        self.config_mib, self.database_mib = config_mib, database_mib
        self.memory_mib = memory_mib
        self.prefix = "k8s92-pg-" + uuid.uuid4().hex[:10]
        self.containers = []
        self.volumes = []
        self.password = secrets.token_hex(24)
        self.backup_password = secrets.token_hex(32)
        self.capture_user = "kopiur_" + app.replace("-", "_")
        self.api_key = secrets.token_hex(16)

    def start(self, name, image, *, network="none", env=None, mounts=(), command=(), user=None, entrypoint=None):
        name = self.prefix + "-" + name
        args = [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--network",
            network,
            "--label",
            f"{DRILL_LABEL_KEY}={DRILL_LABEL_VALUE}",
            "--tmpfs",
            "/tmp:rw,size=268435456",
        ]
        if self.memory_mib is not None:
            args += ["--memory", f"{self.memory_mib}m"]
        if image == PG_IMAGE:
            # Disposable databases need no Docker VM disk allocation or persistence.
            args += ["--tmpfs", f"/var/lib/postgresql/data:rw,size={self.database_mib}m"]
        if image != PG_IMAGE:
            args += ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        if image == CONTRACTS["whisparr"][0]:
            args += ["--platform", "linux/amd64"]
        if user:
            args += ["--user", user]
        if entrypoint:
            args += ["--entrypoint", entrypoint]
        process_env = os.environ.copy()
        for key, value in (env or {}).items():
            process_env[key] = value
            args += ["-e", key]
        for source, target, mode in mounts:
            if str(source).startswith(self.prefix):
                args += [
                    "--mount",
                    f"type=volume,src={source},dst={target},volume-nocopy"
                    + (",readonly" if mode == "ro" else ""),
                ]
            else:
                args += ["-v", f"{source}:{target}:{mode}"]
        self.containers.append(name)
        result = run(*args, image, *command, env=process_env, check=False)
        if result.returncode:
            # Report actionable daemon capacity failures without echoing commands,
            # credentials, or application logs from a recovered production PVC.
            error = result.stderr.decode(errors="replace").lower()
            reason = next(
                (
                    message
                    for message in (
                        "no space left on device",
                        "cannot allocate memory",
                        "no such image",
                    )
                    if message in error
                ),
                "daemon rejected container creation",
            )
            raise RuntimeError(f"isolated container start failed: {reason} (exit {result.returncode})")
        return name

    def sql(self, container, sql, database="postgres", user="postgres", check=True):
        return (
            run(
                "docker",
                "exec",
                "-i",
                container,
                "psql",
                "-X",
                "-A",
                "-t",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                user,
                "-d",
                database,
                stdin=sql.encode(),
                check=check,
            )
            .stdout.decode()
            .strip()
        )

    def database(self, name, databases):
        container = self.start(
            name,
            PG_IMAGE,
            env={
                "POSTGRES_PASSWORD": self.password,
                "POSTGRES_INITDB_ARGS": "--auth-host=scram-sha-256",
            },
        )
        # The entrypoint's temporary init server is socket-only; wait for final TCP startup.
        try:
            kopiur_docker.wait(
                lambda: run(
                    "docker",
                    "exec",
                    container,
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                    check=False,
                ).returncode
                == 0,
                seconds=90,
                interval=1,
                error_message="isolated PostgreSQL startup timed out",
                timeout_exc=TimeoutError,
            )
        except TimeoutError:
            logs = run("docker", "logs", "--tail", "80", container, check=False)
            text = (logs.stdout + logs.stderr).decode(errors="replace").replace(self.password, "[redacted]")
            raise RuntimeError("isolated PostgreSQL startup timed out: " + text) from None
        self.sql(
            container,
            f"CREATE ROLE app LOGIN PASSWORD '{self.password}';\n"
            f"CREATE ROLE backup LOGIN PASSWORD '{self.backup_password}';",
        )
        for database in databases:
            self.sql(container, f'CREATE DATABASE "{database}" OWNER app;')
        return container

    def app(self, name, database, config, *, recurring_state=None):
        prefix = self.env_prefix
        env = {
            f"{prefix}__POSTGRES__HOST": "127.0.0.1",
            f"{prefix}__POSTGRES__PORT": "5432",
            f"{prefix}__POSTGRES__USER": "app",
            f"{prefix}__POSTGRES__PASSWORD": self.password,
            f"{prefix}__POSTGRES__MAINDB": self.databases[0],
            f"{prefix}__LOG__DBENABLED": "False",
            f"{prefix}__SERVER__PORT": str(self.port),
            f"{prefix}__AUTH__APIKEY": self.api_key,
            f"{prefix}__AUTH__METHOD": "External",
            f"{prefix}__AUTH__REQUIRED": "DisabledForLocalAddresses",
        }
        if self.app_name == "whisparr":
            env = {
                "WHISPARR__POSTGRES_HOST": "127.0.0.1",
                "WHISPARR__POSTGRES_PORT": "5432",
                "WHISPARR__POSTGRES_USER": "app",
                "WHISPARR__POSTGRES_PASSWORD": self.password,
                "WHISPARR__POSTGRES_MAIN_DB": self.databases[0],
                "WHISPARR__POSTGRES_LOG_DB": self.databases[1],
                "WHISPARR__PORT": str(self.port),
                "WHISPARR__API_KEY": self.api_key,
                "WHISPARR__AUTHENTICATION_METHOD": "External",
                "WHISPARR__AUTHENTICATION_REQUIRED": "DisabledForLocalAddresses",
            }
        elif self.app_name == "bazarr":
            env = {
                "POSTGRES_ENABLED": "true",
                "POSTGRES_DATABASE": self.databases[0],
                "POSTGRES_HOST": "127.0.0.1",
                "POSTGRES_PORT": "5432",
                "POSTGRES_USERNAME": "app",
                "POSTGRES_PASSWORD": self.password,
                "BAZARR__API_KEY": self.api_key,
            }
        quiescence = {}
        mounts = [(config, "/config", "rw")]
        if recurring_state is not None:
            if self.app_name not in ("radarr", "sonarr", "whisparr"):
                raise ValueError("recurring hold is not qualified for this application")
            entrypoint = json.loads(
                run("docker", "image", "inspect", "--format", "{{json .Config.Entrypoint}}", self.image).stdout
            )
            if entrypoint != ["/usr/bin/catatonit", "--", "/entrypoint.sh"]:
                raise ValueError("Radarr native entrypoint differs from reviewed image")
            env["QUIESCENCE_STATE_DIR"] = "/kopiur-quiescence"
            mounts.append((recurring_state, "/kopiur-quiescence", "rw"))
            quiescence = {
                "entrypoint": entrypoint[0],
                "command": [
                    "--",
                    "sh",
                    "-c",
                    RADARR_RECURRING.read_text(),
                    "kopiur-recurring",
                    "supervise",
                    entrypoint[-1],
                ],
            }
        return self.start(
            name,
            self.image,
            network="container:" + database,
            user="568:568",
            env=env,
            mounts=mounts,
            **quiescence,
        )

    def isolated_config(self, data):
        """Rewrite only a working copy. Never expose source DB/API credentials."""
        if self.app_name == "bazarr":
            env = os.environ.copy()
            env.update(
                DRILL_DB=self.databases[0],
                DRILL_PASSWORD=self.password,
                DRILL_API_KEY=self.api_key,
            )
            expression = (
                '.postgresql = {"enabled": true, "host": "127.0.0.1", "port": 5432, '
                '"database": strenv(DRILL_DB), "username": "app", '
                '"password": strenv(DRILL_PASSWORD), "url": ""} | '
                ".auth.apikey = strenv(DRILL_API_KEY)"
            )
            return run("yq", expression, "-", stdin=data, env=env).stdout
        text = data.decode("utf-8")
        # Native ARR config is small UTF-8 XML. Reject DTD/entity declarations
        # before stdlib parsing rather than allowing archive-controlled expansion.
        if len(data) > 2 * 1024 * 1024 or any(token in text.upper() for token in ("<!DOCTYPE", "<!ENTITY")):
            raise ValueError("unsafe native XML config")
        tree = ET.fromstring(text)
        if tree.tag != "Config":
            raise ValueError("unexpected native XML config root")
        replacements = {
            "PostgresHost": "127.0.0.1",
            "PostgresPort": "5432",
            "PostgresUser": "app",
            "PostgresPassword": self.password,
            "PostgresMainDb": self.databases[0],
            "ApiKey": self.api_key,
            "Port": str(self.port),
            "AuthenticationMethod": "External",
            "AuthenticationRequired": "DisabledForLocalAddresses",
        }
        if len(self.databases) > 1:
            replacements["PostgresLogDb"] = self.databases[1]
        for key, value in replacements.items():
            # Drop duplicate nodes rather than leaving an ambiguous source endpoint.
            for existing in tree.findall(key):
                tree.remove(existing)
            ET.SubElement(tree, key).text = value
        return ET.tostring(tree, encoding="utf-8", xml_declaration=True)

    def healthy(self, container):
        def _ready():
            probe = run(
                "docker",
                "exec",
                container,
                "curl",
                "-fsS",
                f"http://127.0.0.1:{self.port}/ping",
                check=False,
            )
            if probe.returncode == 0:
                return True
            state = run("docker", "inspect", "-f", "{{.State.Running}}", container).stdout.strip()
            if state != b"true":
                if not self.diagnostics:
                    raise RuntimeError("isolated application exited before readiness; logs withheld")
                logs = run("docker", "logs", "--tail", "80", container, check=False)
                text = (logs.stdout + logs.stderr).decode(errors="replace")
                for secret in (self.password, self.backup_password, self.api_key):
                    text = text.replace(secret, "[redacted]")
                raise RuntimeError("isolated fixture app exited before readiness: " + text)
            return False

        kopiur_docker.wait(
            _ready,
            seconds=120,
            interval=1,
            error_message="isolated app startup timed out",
        )

    def config_volume(self, name):
        return kopiur_docker.volume(
            self.prefix + "-" + name,
            label_key=DRILL_LABEL_KEY,
            label_value=DRILL_LABEL_VALUE,
            driver="local",
            opts=(
                "type=tmpfs",
                "device=tmpfs",
                f"o=size={self.config_mib}m,uid=568,gid=568,mode=0700",
            ),
            tracker=self.volumes,
            docker_fn=_docker,
        )

    def provision_bazarr_backup(self, database):
        """Keep the Bazarr entrypoint, exercising the same shared denial proof."""
        self.provision_scoped_backup(database, "bazarr")

    def provision_scoped_backup(self, container, database):
        """Exercise the shipped SQL with native schemas and deny probes."""
        script = ROOT / (
            "kubernetes/apps/arrs/kopiur-backup-identities/app/bazarr.sql"
            if self.app_name == "bazarr"
            else "kubernetes/apps/arrs/kopiur-backup-identities/app/provision.sql"
        )
        role = self.capture_user
        env = os.environ.copy()
        env.update(
            BACKUP_USER=role,
            BACKUP_PASSWORD=self.backup_password,
            APPLICATION_OWNER="app",
            APPLICATION_NAME=self.app_name,
        )
        command = (
            "docker",
            "exec",
            "-i",
            "-e",
            "BACKUP_USER",
            "-e",
            "BACKUP_PASSWORD",
            "-e",
            "APPLICATION_OWNER",
            "-e",
            "APPLICATION_NAME",
            container,
            "psql",
            "-X",
            "-q",
            "-U",
            "postgres",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
        )
        if database == self.databases[0]:
            self.sql(container, f"CREATE ROLE {role} LOGIN")
            collision = run(*command, stdin=script.read_bytes(), env=env, check=False)
            assert collision.returncode, "provisioner claimed an unowned identity"
            self.sql(container, f"DROP ROLE {role}")
        for _ in range(2):
            result = run(*command, stdin=script.read_bytes(), env=env, check=False)
            if result.returncode:
                error = result.stderr.decode(errors="replace")
                for secret in (self.password, self.backup_password, self.api_key):
                    error = error.replace(secret, "[redacted]")
                raise RuntimeError("synthetic scoped grant SQL failed: " + error[:2000])
            assert not result.stdout.strip(), "provisioner printed credential-bearing settings"
        self.sql(container, "CREATE SEQUENCE kopiur_permission_sequence", database, "app")
        for acquire, revoke in (
            (f"ALTER ROLE {role} CREATEDB", f"ALTER ROLE {role} NOCREATEDB"),
            (f"GRANT app TO {role}", f"REVOKE app FROM {role}"),
            (
                f"GRANT INSERT ON kopiur_fixture TO {role}",
                f"REVOKE INSERT ON kopiur_fixture FROM {role}",
            ),
            (
                f"GRANT UPDATE(value) ON kopiur_fixture TO {role}",
                f"REVOKE UPDATE(value) ON kopiur_fixture FROM {role}",
            ),
            (
                f"GRANT MAINTAIN ON kopiur_fixture TO {role}",
                f"REVOKE MAINTAIN ON kopiur_fixture FROM {role}",
            ),
            (
                f"GRANT USAGE ON SEQUENCE kopiur_permission_sequence TO {role}",
                f"REVOKE USAGE ON SEQUENCE kopiur_permission_sequence FROM {role}",
            ),
            (
                f"ALTER DEFAULT PRIVILEGES FOR ROLE app GRANT INSERT ON TABLES TO {role}",
                f"ALTER DEFAULT PRIVILEGES FOR ROLE app REVOKE INSERT ON TABLES FROM {role}",
            ),
            (
                "ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public GRANT UPDATE ON TABLES TO PUBLIC",
                "ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public REVOKE UPDATE ON TABLES FROM PUBLIC",
            ),
        ):
            self.sql(container, acquire, database)
            unsafe = run(*command, stdin=script.read_bytes(), env=env, check=False)
            assert unsafe.returncode, "provisioner accepted an elevated identity"
            self.sql(container, revoke, database)
        run(*command, stdin=script.read_bytes(), env=env)
        self.sql(
            container,
            "CREATE TABLE kopiur_future_fixture (id integer PRIMARY KEY);"
            " INSERT INTO kopiur_future_fixture VALUES (1);",
            database,
            "app",
        )
        assert (
            self.sql(container, "SELECT count(*) FROM kopiur_future_fixture", database, role) == "1"
        ), "future tables lack backup read grants"
        for sql in (
            "INSERT INTO kopiur_future_fixture VALUES (2)",
            "UPDATE kopiur_future_fixture SET id=2",
            "DELETE FROM kopiur_future_fixture",
            "CREATE TABLE unexpected_write (id integer)",
        ):
            denied = run(
                "docker",
                "exec",
                "-i",
                "-e",
                "PGOPTIONS=-c default_transaction_read_only=off",
                container,
                "psql",
                "-X",
                "-U",
                role,
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                stdin=sql.encode(),
                check=False,
            )
            assert denied.returncode and b"permission denied" in denied.stderr, "backup acquired write authority"
        unrelated = "unrelated_fixture_" + database
        self.sql(container, f"CREATE DATABASE {unrelated} OWNER app")
        self.sql(
            container,
            "CREATE TABLE isolated_data (id integer); INSERT INTO isolated_data VALUES (1);",
            unrelated,
            "app",
        )
        denied = run(
            "docker",
            "exec",
            "-i",
            container,
            "psql",
            "-X",
            "-U",
            role,
            "-d",
            unrelated,
            "-v",
            "ON_ERROR_STOP=1",
            stdin=b"SELECT * FROM isolated_data",
            check=False,
        )
        assert denied.returncode and b"permission denied" in denied.stderr, "backup read unrelated data"

    def capture(self, database, config, databases, *, password=None, user=None, check=True, baseline=False):
        mounts = [(config, "/config", "rw")]
        if self.app_name == "whisparr":
            mounts += [
                (self.capture_state, "/kopiur-quiescence", "rw"),
                (RADARR_RECURRING, "/kopiur/recurring.sh", "ro"),
            ]
        user = user or self.capture_user
        helper = self.start(
            "capture-" + uuid.uuid4().hex[:6],
            PG_IMAGE,
            network="container:" + database,
            user="568:568",
            env={
                "PGHOST": "127.0.0.1",
                "PGUSER": user,
                "PGPASSWORD": password or self.backup_password,
                "PGDATABASES": " ".join(databases),
                "CAPTURE_MODE": "quiesced-whisparr-stable-filetree"
                if self.app_name == "whisparr"
                else "single-db-stable-filetree"
                if self.app_name in PAIRED_APPS
                else "legacy",
                "CONFIG_FILE": self.config_file,
            },
            mounts=mounts,
            command=["sleep", "infinity"],
        )
        if self.app_name == "whisparr":
            run("docker", "exec", helper, "sh", "/kopiur/recurring.sh", "acquire")
        try:
            if baseline:
                self.captured_counts = {db: self.counts(database, db) for db in self.databases}
            result = run(
                "docker",
                "exec",
                "-i",
                helper,
                "timeout",
                "600",
                "sh",
                "-s",
                stdin=CAPTURE.read_bytes(),
                check=False,
                timeout=610,
            )
        finally:
            if self.app_name == "whisparr":
                run("docker", "exec", helper, "sh", "/kopiur/recurring.sh", "release")
                # Acknowledgment removal is asynchronous. Do not race the next acquire.
                self.healthy(self.prefix + "-capture-supervisor")
        if check and result.returncode:
            raise RuntimeError(
                "fixture capture failed: "
                + result.stderr.decode().replace(self.backup_password, "[redacted]")
            )
        return result.returncode

    def restore(self, target, bundle, databases):
        verify_bundle(bundle)
        for database in databases:
            # No globals, roles, ACLs, tablespaces or ownership are imported.
            with (bundle / "current" / (database + ".dump")).open("rb") as archive:
                proc = subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-i",
                        target,
                        "pg_restore",
                        "-U",
                        "app",
                        "-d",
                        database,
                        "--no-owner",
                        "--no-privileges",
                        "--no-tablespaces",
                        "--exit-on-error",
                        "--single-transaction",
                    ],
                    stdin=archive,
                    capture_output=True,
                    timeout=600,
                )
            if proc.returncode:
                raise RuntimeError("isolated native database restore failed")

    def reject_filetree_race(self, source, config, holder):
        """Use a real PG table-lock barrier, not a guessed sleep, to force ABA."""
        lock = subprocess.Popen(
            [
                "docker",
                "exec",
                "-i",
                source,
                "psql",
                "-X",
                "-q",
                "-U",
                "postgres",
                "-d",
                self.databases[0],
                "-v",
                "ON_ERROR_STOP=1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        lock.stdin.write(
            b"SET idle_in_transaction_session_timeout='30s'; BEGIN; LOCK TABLE kopiur_fixture IN ACCESS EXCLUSIVE MODE;\n"
        )
        lock.stdin.flush()
        errors = []

        def mutate_and_release():
            try:
                kopiur_docker.wait(
                    lambda: run(
                        "docker",
                        "exec",
                        holder,
                        "test",
                        "-s",
                        "/config/.kopiur-postgres/pending/filetree.before",
                        check=False,
                    ).returncode
                    == 0,
                    seconds=10,
                    interval=0.05,
                    error_message="capture never reached the stable-tree checkpoint",
                )
                run(
                    "docker",
                    "exec",
                    holder,
                    "sh",
                    "-ec",
                    "printf changed > /config/k8s92-private-fixture.bin; printf native-private-proof > /config/k8s92-private-fixture.bin",
                )
            except Exception as error:
                errors.append(error)
            finally:
                lock.stdin.write(b"COMMIT;\n")
                lock.stdin.close()

        try:
            kopiur_docker.wait(
                lambda: self.sql(
                    source,
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE relation='kopiur_fixture'::regclass"
                    " AND mode='AccessExclusiveLock' AND granted)",
                    self.databases[0],
                )
                == "t",
                seconds=10,
                interval=0.05,
                error_message="native lock barrier was not established",
            )
            writer = threading.Thread(target=mutate_and_release)
            writer.start()
            result = self.capture(source, config, self.databases, check=False)
            writer.join(timeout=15)
            assert not writer.is_alive() and not errors
            assert lock.wait(timeout=15) == 0
            assert result != 0, "file rewrite/restore race was accepted as a coherent capture"
            assert (
                run(
                    "docker",
                    "exec",
                    holder,
                    "test",
                    "-e",
                    "/config/.kopiur-postgres/COMPLETE",
                    check=False,
                ).returncode
                != 0
            )
        finally:
            if lock.poll() is None:
                lock.kill()
                lock.wait()

    def counts(self, database, name=None):
        name = name or self.databases[0]
        tables = self.sql(
            database,
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename",
            name,
        ).splitlines()
        return {
            table: int(
                self.sql(
                    database,
                    'SELECT count(*) FROM public."' + table.replace('"', '""') + '"',
                    name,
                )
            )
            for table in tables
        }

    def fingerprints(self, database, name):
        """Compare restored table contents without printing application records."""
        return {
            table: hashlib.sha256(
                self.sql(
                    database,
                    'SELECT row_to_json(t)::text FROM public."'
                    + table.replace('"', '""')
                    + '" t ORDER BY row_to_json(t)::text',
                    name,
                ).encode()
            ).hexdigest()
            for table in self.counts(database, name)
        }

    def close(self):
        kopiur_docker.cleanup(
            containers=self.containers,
            volumes=self.volumes,
            label_key=DRILL_LABEL_KEY,
            owner=DRILL_LABEL_VALUE,
            docker_fn=_docker,
            ignore_signals=threading.current_thread() is threading.main_thread(),
            verify_absent=True,
            force_volumes=True,
            error_message="disposable resource cleanup failed",
        )
        self.containers.clear()
        self.volumes.clear()
