"""Interpolation-free Compose assets for a guided Docker installation."""

from __future__ import annotations

import json
from pathlib import Path

_SECRET_INIT = """\
import os
import stat
import tempfile
from pathlib import Path


def publish(target, expected, uid):
    target_path = Path(target)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists() or target_path.is_symlink():
        info = target_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o400 or target_path.read_bytes() != expected:
            raise SystemExit("refusing to replace a different installed credential")
        return
    fd, temporary = tempfile.mkstemp(prefix=".install-", dir=target_path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), uid, 0)
            os.fchmod(stream.fileno(), 0o400)
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target_path, follow_symlinks=False)
        directory_fd = os.open(target_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        os.unlink(temporary)


"""


def _quoted(value: str | Path) -> str:
    return json.dumps(str(value).replace("$", "$$"))


def _source(path: Path, root: Path) -> str:
    """Use project-relative binds so special characters in the root stay literal."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return _quoted(path)
    return _quoted("./" + relative.as_posix())


def _labels(instance_id: str, run_id: str, indent: str) -> str:
    return "\n".join(
        (
            f"{indent}io.cairn.install.instance: {_quoted(instance_id)}",
            f"{indent}io.cairn.install.run: {_quoted(run_id)}",
        )
    )


# The catalogue on the project's `postgres` service, verified against the
# server certificate's DNS:postgres with the installation's private CA. Both
# files come from the `store-secrets` volume, which only Cairn mounts.
_STORE_CONFIG = """\
store:
  host: postgres
  port: 5432
  database: cairn
  user: cairn_app
  password_file: /var/run/secrets/cairn-store/cairn_app
  sslmode: verify-full
  sslrootcert: /var/run/secrets/cairn-store/ca.crt
"""


def render_config(instance_id: str, realm: str | None) -> str:
    """Cairn's configuration; without a realm, as installers before v3.5.0
    wrote it. Quoted, because a realm may be called `null` or `on`."""
    instructions = f'mcp:\n  instructions_realm: "{realm}"\n' if realm else ""
    return f"""\
schema_version: cairn.config/v1
instance_id: {instance_id}
mode: production
http:
  host: 0.0.0.0
  port: 8000
paths:
  data: /var/lib/cairn
  credentials: /var/run/secrets/cairn
attic:
  enabled: true
{_STORE_CONFIG}delivery:
  interval_seconds: 5
{instructions}"""


def render_pg_hba() -> str:
    """The PostgreSQL service's client authentication, bind-mounted read-only
    and named by `hba_file`, so the copy initdb writes is never read."""
    return """\
# SCRAM-SHA-256 only. The local socket serves the image's own first-run
# initialisation; every TCP connection must be TLS: there is no `host` line.
#
# TYPE   DATABASE  USER  ADDRESS  METHOD
local    all       all            scram-sha-256
hostssl  all       all   all      scram-sha-256
"""


def _postgres_assets(
    *, image: str, postgres_image: str, root: Path, instance_id: str, run_id: str
) -> tuple[str, str, str, str, str]:
    """Cairn's extra mount and gate, the services, volumes and secrets."""
    secrets = root / "postgres/secrets"
    cairn_mount = """
      - type: volume
        source: store-secrets
        target: /var/run/secrets/cairn-store
        read_only: true"""
    cairn_depends = """
    depends_on:
      postgres:
        condition: service_healthy"""
    # Reuse only the atomic publisher: the CA certificate and the application
    # role's password, nothing else, in a root-owned directory Cairn traverses.
    code = (
        _SECRET_INIT
        + """
names = ("ca.crt", "cairn_app")
# A run killed inside publish() leaves its own temporary file, which would
# otherwise refuse every later run. Only this container writes here.
for stale in os.listdir("/target"):
    if stale.startswith(".install-") and stat.S_ISREG(os.lstat("/target/" + stale).st_mode):
        os.unlink("/target/" + stale)
if set(os.listdir("/target")) - set(names):
    raise SystemExit("refusing a store-secrets volume holding other files")
for name in names:
    value = Path("/source/" + name).read_bytes()
    if not value or len(value) > 1048576:
        raise SystemExit("invalid store secret source")
    publish("/target/" + name, value, 65532)
os.chown("/target", 0, 0)
os.chmod("/target", 0o755)
"""
    )
    init_code = "\n".join(f"        {line}" for line in code.splitlines())
    services = f"""\
  postgres:
    image: {_quoted(postgres_image)}
    environment:
      POSTGRES_PASSWORD_FILE: /run/secrets/postgres_password
      POSTGRES_INITDB_ARGS: >-
        --auth-host=scram-sha-256 --auth-local=scram-sha-256
        --encoding=UTF8 --locale=C
    secrets:
      - postgres_password
    command:
      - sh
      - -euc
      - >-
        test "$$(stat -f -c %T /run/postgresql-tls)" = tmpfs;
        install -d -o postgres -g postgres -m 0700 /run/postgresql-tls;
        install -o postgres -g postgres -m 0600
        /run/store-tls/server.key /run/postgresql-tls/server.key;
        install -o postgres -g postgres -m 0644
        /run/store-tls/server.crt /run/postgresql-tls/server.crt;
        exec docker-entrypoint.sh postgres
        -c ssl=on
        -c ssl_cert_file=/run/postgresql-tls/server.crt
        -c ssl_key_file=/run/postgresql-tls/server.key
        -c ssl_min_protocol_version=TLSv1.2
        -c hba_file=/etc/postgresql/pg_hba.conf
        -c fsync=on
        -c synchronous_commit=on
        -c full_page_writes=on
        -c password_encryption=scram-sha-256
        -c shared_preload_libraries=
        -c session_preload_libraries=
        -c local_preload_libraries=
        -c log_destination=stderr
        -c log_error_verbosity=terse
        -c log_min_messages=warning
        -c log_min_error_statement=panic
        -c log_statement=none
        -c log_parameter_max_length=0
        -c log_parameter_max_length_on_error=0
        -c log_min_duration_statement=-1
        -c log_min_duration_sample=-1
        -c log_statement_sample_rate=0
        -c log_transaction_sample_rate=0
        -c debug_print_parse=off
        -c debug_print_rewritten=off
        -c debug_print_plan=off
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - DAC_OVERRIDE
      - FOWNER
      - SETUID
      - SETGID
    security_opt:
      - no-new-privileges:true
    read_only: true
    tmpfs:
      - /run/postgresql-tls:rw,noexec,nosuid,nodev,size=1m,mode=0700
      - /var/run/postgresql:rw,noexec,nosuid,nodev,size=1m
      - /tmp:rw,noexec,nosuid,nodev,size=64m
    volumes:
      - type: volume
        source: pgdata
        target: /var/lib/postgresql/data
      - type: bind
        source: {_source(secrets / "server.key", root)}
        target: /run/store-tls/server.key
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: {_source(secrets / "server.crt", root)}
        target: /run/store-tls/server.crt
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: {_source(root / "postgres/pg_hba.conf", root)}
        target: /etc/postgresql/pg_hba.conf
        read_only: true
        bind:
          create_host_path: false
    healthcheck:
      test:
        - CMD
        - pg_isready
        - --host=127.0.0.1
        - --port=5432
        - --username=postgres
        - --dbname=postgres
      start_period: 60s
      start_interval: 1s
      interval: 10s
      timeout: 5s
      retries: 3
    stop_grace_period: 60s
    restart: always
    labels:
{_labels(instance_id, run_id, "      ")}
  store-secret-init:
    profiles: [store-init]
    image: {_quoted(image)}
    user: "0:0"
    network_mode: none
    read_only: true
    cap_drop: [ALL]
    cap_add: [CHOWN, DAC_OVERRIDE, FOWNER]
    security_opt: [no-new-privileges:true]
    entrypoint: [python, -c]
    command:
      - |-
{init_code}
    volumes:
      - type: bind
        source: {_source(secrets / "ca.crt", root)}
        target: /source/ca.crt
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: {_source(secrets / "cairn_app", root)}
        target: /source/cairn_app
        read_only: true
        bind:
          create_host_path: false
      - type: volume
        source: store-secrets
        target: /target
    restart: "no"
    labels:
{_labels(instance_id, run_id, "      ")}
"""
    volumes = f"""\
  pgdata:
    labels:
{_labels(instance_id, run_id, "      ")}
  store-secrets:
    labels:
{_labels(instance_id, run_id, "      ")}
"""
    top_secrets = f"""
secrets:
  postgres_password:
    file: {_source(secrets / "postgres", root)}
"""
    return cairn_mount, cairn_depends, services, volumes, top_secrets


def render_compose(
    *,
    image: str,
    port: int,
    root: Path,
    instance_id: str,
    run_id: str,
    garden_image: str | None = None,
    garden_port: int = 8443,
    garden_listen: str = "0.0.0.0",
    postgres_image: str,
) -> str:
    if not postgres_image:
        raise ValueError("a PostgreSQL store needs postgres_image")
    store_mount, store_depends, store_services, store_volumes, store_secrets = (
        _postgres_assets(
            image=image,
            postgres_image=postgres_image,
            root=root,
            instance_id=instance_id,
            run_id=run_id,
        )
    )
    credentials_mount = f"""\
      - type: bind
        source: {_source(root / "credentials", root)}
        target: /var/run/secrets/cairn
        read_only: true
        bind:
          create_host_path: false"""
    garden_services = ""
    garden_volumes = ""
    garden_publish = ""
    if garden_image:
        # Compose port syntax needs IPv6 host addresses in brackets.
        host = f"[{garden_listen}]" if ":" in garden_listen else garden_listen
        garden_publish = f"\n      - {_quoted(f'{host}:{garden_port}:9443')}"
        # Reuse only the atomic publisher; TLS PEM deliberately permits newlines.
        code = (
            _SECRET_INIT
            + """
for name in ("server.crt", "server.key"):
    value = Path("/source/" + name).read_bytes()
    if not value or len(value) > 1048576:
        raise SystemExit("invalid TLS source")
    publish("/target/tls/" + name, value, 65532)
os.chown("/target/data", 65532, 65532)
os.chmod("/target/data", 0o700)
"""
        )
        init_code = "\n".join(f"        {line}" for line in code.splitlines())
        garden_services = f"""
  garden:
    profiles: [garden]
    image: {_quoted(garden_image)}
    user: "65532:65532"
    network_mode: service:cairn
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=16m
    volumes:
      - type: bind
        source: {_source(root / "garden/host.json", root)}
        target: /etc/garden/host.json
        read_only: true
        bind:
          create_host_path: false
      - type: volume
        source: garden-data
        target: /var/lib/garden
      - type: volume
        source: garden-tls
        target: /var/run/secrets/garden
        read_only: true
    stop_grace_period: 30s
    restart: always
    labels:
{_labels(instance_id, run_id, "      ")}
  garden-secret-init:
    profiles: [garden]
    image: {_quoted(image)}
    user: "0:0"
    network_mode: none
    read_only: true
    cap_drop: [ALL]
    cap_add: [CHOWN, DAC_OVERRIDE, FOWNER]
    security_opt: [no-new-privileges:true]
    entrypoint: [python, -c]
    command:
      - |-
{init_code}
    volumes:
      - type: bind
        source: {_source(root / "garden/tls/server.crt", root)}
        target: /source/server.crt
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: {_source(root / "garden/tls/server.key", root)}
        target: /source/server.key
        read_only: true
        bind:
          create_host_path: false
      - type: volume
        source: garden-tls
        target: /target/tls
      - type: volume
        source: garden-data
        target: /target/data
    restart: "no"
    labels:
{_labels(instance_id, run_id, "      ")}
"""
        garden_volumes = f"""
  garden-data:
    labels:
{_labels(instance_id, run_id, "      ")}
  garden-tls:
    labels:
{_labels(instance_id, run_id, "      ")}
"""

    return f"""\
services:
  cairn:
    image: {_quoted(image)}
    ports:
      - {_quoted(f"127.0.0.1:{port}:8000")}{garden_publish}
    read_only: true
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=256m
    volumes:
      - type: bind
        source: {_source(root / "config.yaml", root)}
        target: /etc/cairn/config.yaml
        read_only: true
        bind:
          create_host_path: false
{credentials_mount}
      - type: volume
        source: cairn-data
        target: /var/lib/cairn{store_mount}{store_depends}
    healthcheck:
      test:
        - CMD
        - python
        - -c
        - import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/health/ready", timeout=2)
      start_period: 300s
      start_interval: 5s
      interval: 10s
      timeout: 5s
      retries: 3
    stop_grace_period: 60s
    restart: always
    labels:
{_labels(instance_id, run_id, "      ")}

{store_services}{garden_services}
volumes:
  cairn-data:
    labels:
{_labels(instance_id, run_id, "      ")}

{store_volumes}{garden_volumes}
networks:
  default:
    labels:
{_labels(instance_id, run_id, "      ")}
{store_secrets}"""
