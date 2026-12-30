"""Standard-library-only Docker, wait, cleanup, and original-verification helpers for Kopiur drills."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ENDPOINT_SUFFIX = ".r2.cloudflarestorage.com"
_CLUSTER_SETTINGS_ENDPOINT_RE = re.compile(
    r'^\s*KOPIUR_R2_ENDPOINT:\s*["\']?([0-9a-f]{32})\.r2\.cloudflarestorage\.com["\']?\s*$',
    re.MULTILINE,
)
_SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


def _decode_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value


def r2_account_id(repo_root: Path | None = None) -> str:
    """Resolve the Cloudflare R2 account ID from environment or cluster-settings.yaml."""
    account = os.environ.get("KOPIUR_R2_ACCOUNT_ID", "").strip()
    if account:
        if not _ACCOUNT_ID_RE.fullmatch(account):
            raise ValueError("invalid KOPIUR_R2_ACCOUNT_ID value")
        return account

    endpoint = os.environ.get("KOPIUR_R2_ENDPOINT", "").strip()
    if endpoint:
        candidate = endpoint.removesuffix(_ENDPOINT_SUFFIX)
        if not _ACCOUNT_ID_RE.fullmatch(candidate):
            raise ValueError("invalid KOPIUR_R2_ENDPOINT value")
        return candidate

    settings_path = (repo_root or REPO_ROOT) / "kubernetes/flux/vars/cluster-settings.yaml"
    if not settings_path.is_file():
        raise ValueError("Kopiur R2 account ID not set and cluster-settings.yaml not found")
    match = _CLUSTER_SETTINGS_ENDPOINT_RE.search(settings_path.read_text(encoding="utf-8"))
    if not match:
        raise ValueError("KOPIUR_R2_ENDPOINT missing or malformed in cluster-settings.yaml")
    return match.group(1)


def r2_endpoint(account_id: str | None = None, repo_root: Path | None = None) -> str:
    """Return the Cloudflare R2 S3 endpoint host for the configured account."""
    resolved = account_id if account_id is not None else r2_account_id(repo_root)
    if not _ACCOUNT_ID_RE.fullmatch(resolved):
        raise ValueError("invalid Kopiur R2 account ID")
    return resolved + _ENDPOINT_SUFFIX


def ignore_termination_signals(sig_module: Any = signal) -> tuple[Any, Any]:
    """Ignore SIGTERM and SIGINT while bounded cleanup removes owned resources, returning prior handlers."""
    prev_term = sig_module.signal(sig_module.SIGTERM, sig_module.SIG_IGN)
    prev_int = sig_module.signal(sig_module.SIGINT, sig_module.SIG_IGN)
    return prev_term, prev_int


@contextlib.contextmanager
def termination_signals_ignored(sig_module: Any = signal):
    """Temporarily ignore SIGTERM and SIGINT and restore the previous handlers on exit."""
    prev_term, prev_int = ignore_termination_signals(sig_module)
    try:
        yield
    finally:
        sig_module.signal(sig_module.SIGTERM, prev_term)
        sig_module.signal(sig_module.SIGINT, prev_int)


def run_command(
    args: list[str] | tuple[str, ...],
    *,
    stdin: bytes | str | None = None,
    check: bool = True,
    timeout: float = 180.0,
    text: bool = False,
    env: dict[str, str] | None = None,
    error_message: str = "isolated command failed",
    on_error: Callable[[subprocess.CompletedProcess[Any]], Any] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run a command with captured output and sanitized failure handling."""
    exec_fn = runner or subprocess.run
    kwargs: dict[str, Any] = {"input": stdin, "capture_output": True, "timeout": timeout}
    if text:
        kwargs["text"] = True
    if env is not None:
        kwargs["env"] = env
    result = exec_fn(list(args), **kwargs)
    if check and result.returncode:
        if on_error is not None:
            on_error(result)
        raise RuntimeError(error_message)
    return result


def docker(
    *args: str,
    check: bool = True,
    ok: bool | None = None,
    timeout: float = 120.0,
    text: bool = False,
    data: bytes | str | None = None,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
    error_message: str = "isolated Docker operation failed",
    timeout_message: str = "Docker absolute command deadline exceeded",
    on_error: Callable[[subprocess.CompletedProcess[Any]], Any] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Execute a Docker CLI command with optional deadline enforcement."""
    should_check = check if ok is None else ok
    effective_timeout = timeout
    if deadline is not None:
        remaining = deadline - (monotonic or time.monotonic)()
        if remaining <= 0:
            raise TimeoutError(timeout_message)
        effective_timeout = min(timeout, remaining)
    return run_command(
        ["docker", *args],
        stdin=data,
        check=should_check,
        timeout=effective_timeout,
        text=text,
        env=env,
        error_message=error_message,
        on_error=on_error,
        runner=runner,
    )


def volume(
    name: str,
    *,
    label_key: str | None = None,
    label_value: str | None = None,
    driver: str | None = None,
    opts: tuple[str, ...] | list[str] = (),
    tracker: list[str] | None = None,
    docker_fn: Callable[..., Any] | None = None,
) -> str:
    """Create a Docker volume with optional label, driver, options, and ownership tracking."""
    args: list[str] = ["volume", "create"]
    if label_key is not None:
        if label_value is None:
            raise ValueError("label_value is required when label_key is set")
        args += ["--label", f"{label_key}={label_value}"]
    if driver is not None:
        args += ["--driver", driver]
    for opt in opts:
        args += ["--opt", opt]
    args.append(name)
    if tracker is not None:
        tracker.append(name)
    (docker_fn or docker)(*args)
    return name


def wait(
    predicate: Callable[[], bool],
    seconds: float = 300.0,
    interval: float = 1.0,
    *,
    deadline: float | None = None,
    error_message: str = "native fixture deadline expired",
    ignore_errors: tuple[type[BaseException], ...] = (),
    timeout_exc: type[BaseException] = RuntimeError,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Poll predicate until truthy or the bounded deadline expires."""
    clock = monotonic or time.monotonic
    sleeper = sleep or time.sleep
    end = clock() + seconds
    if deadline is not None:
        end = min(deadline, end)
    while clock() < end:
        if ignore_errors:
            try:
                if predicate():
                    return
            except ignore_errors:
                pass
        elif predicate():
            return
        sleeper(interval)
    raise timeout_exc(error_message)


def _is_missing_resource(kind: str, stderr: str | bytes | None) -> bool:
    stderr_lower = _decode_text(stderr).lower()
    return f"no such {kind}" in stderr_lower or "no such object" in stderr_lower


def inspect_owned(
    kind: str,
    name: str,
    label_key: str,
    owner: str,
    *,
    docker_fn: Callable[..., Any] | None = None,
    missing_error: str = "owned resource inspection failed",
    mismatch_error: str = "resource ownership mismatch",
    mismatch_exc: type[BaseException] = RuntimeError,
) -> bool:
    """Verify a Docker container, volume, or network exists and matches the expected owner label."""
    fn = docker_fn or docker
    result = fn(kind, "inspect", name, check=False)
    if result.returncode:
        if _is_missing_resource(kind, result.stderr):
            return False
        raise RuntimeError(missing_error)
    info = json.loads(_decode_text(result.stdout))[0]
    labels = (info.get("Labels") if kind != "container" else info.get("Config", {}).get("Labels")) or {}
    if labels.get(label_key) != owner:
        raise mismatch_exc(mismatch_error)
    return True


def cleanup(
    *,
    containers: list[str] | tuple[str, ...] = (),
    networks: list[str] | tuple[str, ...] = (),
    volumes: list[str] | tuple[str, ...] = (),
    label_key: str | None = None,
    owner: str | None = None,
    docker_fn: Callable[..., Any] | None = None,
    inspect_fn: Callable[[str, str, str], bool] | None = None,
    ignore_signals: bool = True,
    sig_module: Any = signal,
    verify_absent: bool = True,
    force_volumes: bool = False,
    error_message: str = "owned cleanup incomplete",
    mismatch_exc: type[BaseException] = RuntimeError,
    timeout: float | None = None,
    suppress_on_active_exception: bool = True,
) -> None:
    """Signal-safely remove owned Docker containers, networks, and volumes with optional ownership verification."""
    active_exc = sys.exc_info()[1]
    guard = termination_signals_ignored(sig_module) if ignore_signals else contextlib.nullcontext()
    fn = docker_fn or docker
    failures: list[str] = []
    rm_flag = "-fv" if force_volumes else "-f"
    with guard:
        for kind, names in (("container", containers), ("network", networks), ("volume", volumes)):
            for name in reversed(list(names)):
                try:
                    if inspect_fn is not None:
                        if not inspect_fn(kind, name, owner or ""):
                            continue
                    elif label_key is not None:
                        if not inspect_owned(
                            kind,
                            name,
                            label_key,
                            owner or "",
                            docker_fn=fn,
                            mismatch_exc=mismatch_exc,
                        ):
                            continue
                    cmd = ("rm", rm_flag, name) if kind == "container" else (kind, "rm", name)
                    if timeout is not None:
                        result = fn(*cmd, check=False, timeout=timeout)
                    else:
                        result = fn(*cmd, check=False)
                    if getattr(result, "returncode", 0):
                        if not _is_missing_resource(kind, getattr(result, "stderr", None)):
                            failures.append(kind)
                        continue
                    if verify_absent:
                        if inspect_fn is not None:
                            if inspect_fn(kind, name, owner or ""):
                                failures.append(kind)
                        elif label_key is not None:
                            if inspect_owned(
                                kind,
                                name,
                                label_key,
                                owner or "",
                                docker_fn=fn,
                                mismatch_exc=mismatch_exc,
                            ):
                                failures.append(kind)
                except Exception:
                    failures.append(kind)
    if failures and not (suppress_on_active_exception and active_exc is not None):
        raise RuntimeError(error_message)


@contextlib.contextmanager
def unix_channel(
    prefix: str,
    base_dir: str | os.PathLike[str] | None = None,
    *,
    socket_factory: Callable[..., Any] = socket.socket,
):
    """Allocate a unique per-run Unix-socket directory, bind a 0600 listener, and clean up safely."""
    directory = Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=base_dir))
    path = str(directory / "socket")
    try:
        with socket_factory(socket.AF_UNIX) as listener:
            listener.bind(path)
            os.chmod(path, 0o600)
            listener.listen(1)
            yield listener, path
    finally:
        if os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        if directory.is_dir():
            try:
                directory.rmdir()
            except OSError:
                pass


def receive_json_payload(
    connection: Any,
    deadline: float,
    *,
    max_bytes: int = 65536,
    size_error: str = "transport payload exceeds bounds",
    timeout_error: str = "transport receive deadline exceeded",
    size_exc: type[BaseException] = RuntimeError,
    timeout_exc: type[BaseException] = RuntimeError,
    monotonic: Callable[[], float] = time.monotonic,
) -> Any:
    """Read a bounded JSON payload from a Unix-socket connection under an absolute deadline."""
    data = bytearray()
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise timeout_exc(timeout_error)
        connection.settimeout(max(0.01, remaining))
        chunk = connection.recv(8192)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > max_bytes:
            raise size_exc(size_error)
        if monotonic() > deadline:
            raise timeout_exc(timeout_error)
    connection.settimeout(30)
    return json.loads(data)


def send_json_receipt(
    connection: Any,
    receipt: Any,
    *,
    timeout: float = 30.0,
    print_before_send: bool = False,
) -> str:
    """Reset the socket timeout and send a JSON-encoded receipt to the connected client."""
    encoded = json.dumps(receipt)
    if print_before_send:
        print(encoded, flush=True)
    connection.settimeout(timeout)
    connection.sendall(encoded.encode())
    return encoded


def cleanup_owned_container(
    name: str,
    label_key: str,
    owner: str,
    *,
    docker_fn: Callable[..., Any] | None = None,
    force_volumes: bool = True,
    ignore_signals: bool = False,
    sig_module: Any = signal,
) -> None:
    """Remove a single owned container by exact name filter after verifying its owner label."""
    if ignore_signals:
        ignore_termination_signals(sig_module)
    fn = docker_fn or docker
    listing = ("container", "ls", "-a", "--filter", "name=^/" + name + "$", "--format", "{{.ID}}")
    ids = _decode_text(fn(*listing).stdout).split()
    if not ids:
        return
    assert len(ids) == 1
    info = json.loads(_decode_text(fn("inspect", ids[0]).stdout))[0]
    assert info["Config"].get("Labels", {}).get(label_key) == owner
    fn("rm", "-fv" if force_volumes else "-f", ids[0])
    assert not _decode_text(fn(*listing).stdout).strip()


def startup_hold_marker(
    name: str,
    python_bin: str,
    *,
    docker_fn: Callable[..., Any] | None = None,
    error_message: str = "native evidence read failed, not confirmed absent",
) -> dict[str, Any] | None:
    """Read the startup-hold evidence JSON from a container, returning None on exit 3."""
    fn = docker_fn or docker
    result = fn("exec", name, python_bin, "/hold.py", "evidence", ok=False)
    if result.returncode == 3:
        return None
    if result.returncode:
        raise RuntimeError(error_message)
    return json.loads(result.stdout)


def startup_hold_probe(
    name: str,
    expected: dict[str, Any],
    minimum: int = 1,
    *,
    python_bin: str,
    docker_fn: Callable[..., Any] | None = None,
) -> bool:
    """Verify startup-hold evidence matches expected identity with at least minimum seconds left."""
    fn = docker_fn or docker
    return (
        fn(
            "exec",
            name,
            python_bin,
            "/hold.py",
            "check",
            json.dumps(expected, sort_keys=True),
            str(minimum),
            ok=False,
        ).returncode
        == 0
    )


def startup_hold_ready(
    name: str,
    url: str,
    *,
    python_bin: str,
    docker_fn: Callable[..., Any] | None = None,
) -> bool:
    """Return True when the container's local HTTP health URL returns 200."""
    fn = docker_fn or docker
    code = f'import urllib.request; assert urllib.request.urlopen("{url}",timeout=3).status==200'
    return fn("exec", name, python_bin, "-c", code, ok=False).returncode == 0


def startup_hold_await_expiry(
    name: str,
    expected: dict[str, Any],
    *,
    marker_fn: Callable[[str], dict[str, Any] | None],
    absent_fn: Callable[[str], bool],
    seconds: float,
    early_release_message: str,
    early_writer_message: str,
    timeout_message: str,
    wall_clock: Callable[[], float] | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Poll until a startup hold expires without early release or premature native writer startup."""
    wall = wall_clock or time.time
    mono = monotonic or time.monotonic
    sleeper = sleep or time.sleep
    until = mono() + seconds
    while mono() < until:
        current = marker_fn(name)
        expired = wall() >= expected["deadline"] or mono() >= expected["monotonic_end"]
        if current is None:
            assert expired, early_release_message
            return
        assert current == expected
        absent = absent_fn(name)
        expired_after = wall() >= expected["deadline"] or mono() >= expected["monotonic_end"]
        assert absent or expired_after, early_writer_message
        sleeper(0.25)
    raise RuntimeError(timeout_message)


def validate_original(
    payload: dict[str, Any],
    *,
    required_fields: set[str] | frozenset[str],
    optional_fields: set[str] | frozenset[str] = frozenset(),
    digest_fields: tuple[str, ...] | list[str] = (),
    nested_digests: dict[str, set[str] | frozenset[str]] | None = None,
    generation_field: str | None = None,
    contract_error: str = "unexpected original contract",
) -> dict[str, Any]:
    """Validate retained-original payload structure, distinct NAS/R2 snapshot IDs, and SHA-256 digests."""
    original = payload["original"]
    if not isinstance(original, dict):
        raise ValueError(contract_error)
    keys = set(original)
    if not (set(required_fields) <= keys <= (set(required_fields) | set(optional_fields))):
        raise ValueError(contract_error)

    points = original["snapshots"]
    if (
        not isinstance(points, dict)
        or set(points) != {"nas", "r2"}
        or points["nas"] == points["r2"]
        or not all(isinstance(x, str) and _SNAPSHOT_ID_RE.fullmatch(x) for x in points.values())
    ):
        raise ValueError("exact distinct original IDs required")

    for field in digest_fields:
        if field in original:
            value = original[field]
            if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
                raise ValueError("exact original digest required")

    for field, expected_keys in (nested_digests or {}).items():
        mapping = original.get(field)
        if (
            not isinstance(mapping, dict)
            or set(mapping) != set(expected_keys)
            or not all(isinstance(x, str) and _SHA256_RE.fullmatch(x) for x in mapping.values())
        ):
            raise ValueError("original hashes required")

    if generation_field is not None:
        generation = original.get(generation_field)
        if not isinstance(generation, str) or not _UUID_RE.fullmatch(generation):
            raise ValueError("exact original generation required")

    return original
