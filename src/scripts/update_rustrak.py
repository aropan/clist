#!/usr/bin/env python3
"""Select, back up and update the host's managed Rustrak image."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

PROJECT_DIR = Path(__file__).resolve().parents[2]
REPOSITORY = "rustrak/rustrak-server"
MANAGED_IMAGE = "localhost/clist/rustrak:managed"
RELEASES_URL = "https://api.github.com/repos/rustrak/rustrak/releases?per_page=100"
VERSION_PATTERN = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
BACKUP_RESERVE = 1024**3
DUMP_APP_NAME = "clist-rustrak-backup"


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class Image:
    version: str
    image_id: str
    digest: str


def version_key(version):
    return tuple(map(int, version.removeprefix("v").split(".")))


def select_release(releases, now, release_delay_days):
    cutoff = now - timedelta(days=release_delay_days)
    versions = [
        release["tag_name"]
        for release in releases
        if not release["draft"]
        and not release["prerelease"]
        and VERSION_PATTERN.fullmatch(release["tag_name"])
        and release["published_at"]
        and datetime.fromisoformat(release["published_at"]) <= cutoff
    ]
    if not versions:
        raise UpdateError(f"No stable Rustrak release at least {release_delay_days} days old")
    return max(versions, key=version_key)


def latest_release(release_delay_days):
    request = Request(RELEASES_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "CLIST"})
    with urlopen(request, timeout=30) as response:
        return select_release(json.load(response), datetime.now(UTC), release_delay_days)


def run(*args, capture=False, **kwargs):
    if capture:
        kwargs.update(stdout=subprocess.PIPE, text=True)
    result = subprocess.run(args, check=True, cwd=PROJECT_DIR, **kwargs)
    return result.stdout.strip() if capture else None


def compose(*args, **kwargs):
    return run("docker", "compose", *args, **kwargs)


def postgres(command, *args, **kwargs):
    shell = 'PGPASSWORD="$POSTGRES_PASSWORD" exec "$@" -h 127.0.0.1 -U "$POSTGRES_USER" --no-password -d rustrak'
    return compose("exec", "-T", "db", "sh", "-ec", shell, "sh", command, *args, **kwargs)


def inspect_image(reference, version):
    result = run("docker", "image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", reference, capture=True)
    image_id, digests = result.split(" ", 1)
    prefix = f"{REPOSITORY}@"
    for digest in json.loads(digests) or []:
        if digest.removeprefix("docker.io/").startswith(prefix):
            return Image(version, image_id, digest.split("@", 1)[1])
    raise UpdateError("Rustrak image has no upstream registry digest")


def pull_image(version):
    reference = f"{REPOSITORY}:{version}-postgres"
    run("docker", "pull", reference)
    return inspect_image(reference, version)


def tag_image(image):
    run("docker", "image", "tag", image.image_id, MANAGED_IMAGE)


def container():
    ids = compose("ps", "-aq", "rustrak", capture=True).split()
    if not ids:
        return None
    (container_id,) = ids
    fields = "{{.State.Running}} {{.Config.Image}} {{.Image}}"
    running, reference, image_id = run("docker", "inspect", "--format", fields, container_id, capture=True).split()
    return container_id, running == "true", reference, image_id


def check_ready(image):
    curl = [
        "curl",
        "-fs",
        "--max-time",
        "5",
        "--retry",
        "60",
        "--retry-all-errors",
        "--retry-delay",
        "5",
        "--retry-max-time",
        "300",
        "-o",
        "/dev/null",
        "http://rustrak:8080/health/ready",
    ]
    try:
        compose("exec", "-T", "prod", *curl, timeout=320)
    except subprocess.SubprocessError as error:
        raise UpdateError(f"Rustrak {image.version} readiness check failed (/health/ready)") from error
    active = container()
    if not active or not active[1] or active[3] != image.image_id:
        raise UpdateError(f"Rustrak {image.version} is not running")


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    sync(temporary)
    temporary.replace(path)
    sync(path.parent)


def read_state(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def checksum(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def human_size(size):
    unit, divisor = ("GiB", 1024**3) if size >= 1024**3 else ("MiB", 1024**2)
    return f"{size / divisor:.1f} {unit}"


def duration(seconds):
    return str(timedelta(seconds=int(seconds)))


def progress_line(label, elapsed, written=None, expected=None, detail=""):
    parts = [label]
    if written is not None:
        if expected and 0 < written < expected:
            fraction = written / expected
            filled = int(fraction * 20)
            parts.append(f"[{'#' * filled}{'-' * (20 - filled)}] ~{int(fraction * 100)}%")
            parts.append(f"ETA ~{duration(elapsed * (1 / fraction - 1))}")
        parts.extend([human_size(written), f"{human_size(written / max(elapsed, 0.1))}/s"])
    parts.append(f"elapsed {duration(elapsed)}")
    if detail:
        parts.append(detail)
    return " | ".join(parts)


@contextmanager
def progress(label, path=None, expected=None, detail=None):
    started = time.monotonic()
    stop = threading.Event()
    terminal = sys.stdout.isatty()
    completed = False

    def show(final=False):
        written = path.stat().st_size if path and path.exists() else (0 if path else None)
        if final:
            extra = "done" if completed else "failed"
        else:
            extra = detail() if detail and not (expected and written and written < expected) else ""
        line = progress_line(label, time.monotonic() - started, written, None if final else expected, extra)
        if terminal:
            print(f"\r{line}\033[K", end="\n" if final else "", flush=True)
        else:
            print(line, flush=True)

    def monitor():
        while not stop.wait(2 if terminal else 10):
            show()

    print(f"{label}...", flush=True)
    worker = threading.Thread(target=monitor)
    worker.start()
    try:
        yield
        completed = True
    finally:
        stop.set()
        worker.join()
        show(final=True)


def dump_detail():
    # COPY TO has no total byte count; estimate the active table from its row statistics.
    query = f"""
        SELECT c.relname, p.tuples_processed, c.reltuples::bigint,
               EXTRACT(EPOCH FROM now() - a.query_start)::bigint
        FROM pg_stat_progress_copy p JOIN pg_stat_activity a USING (pid)
        JOIN pg_class c ON c.oid = p.relid
        WHERE a.application_name = '{DUMP_APP_NAME}' AND p.command = 'COPY TO'
    """
    try:
        result = postgres("psql", "-Atc", query, capture=True, timeout=3, stderr=subprocess.DEVNULL)
        if not result:
            return ""
        table, copied, total, elapsed = result.split("|")
        copied, total, elapsed = map(int, (copied, total, elapsed))
    except Exception:
        # Progress is best effort and should not interrupt a backup.
        return ""
    if 0 < copied < total:
        return f"{table} ~{copied / total:.0%}, table ETA ~{duration(elapsed * (total - copied) / copied)}"
    return f"{table}: {copied:,} rows"


def check_backup_space(root, container_id):
    database_size = int(postgres("psql", "-Atc", "SELECT pg_database_size(current_database())", capture=True))
    db_image = compose("images", "-q", "db", capture=True)
    # Rustrak may have no shell or du; reuse the local PostgreSQL image to inspect /data read-only.
    options = ["run", "--rm", "--pull", "never", "--network", "none", "--volumes-from"]
    size = run("docker", *options, f"{container_id}:ro", "--entrypoint", "du", db_image, "-sb", "/data", capture=True)
    volume_size = int(size.split()[0])
    # Reserve space for both the backup and the restored validation stack.
    required = (database_size + volume_size) * 22 // 10 + BACKUP_RESERVE
    if shutil.disk_usage(root).free < required:
        raise UpdateError(f"Insufficient backup space (need {required // 1024**2} MiB including reserve)")
    return volume_size, db_image


def backup(root, container_id, current, target, volume_size=None):
    destination = root / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    work = root / f".{destination.name}.in-progress"
    work.mkdir(mode=0o700)
    try:
        dump = work / "rustrak.dump"
        # Last successful compressed dump gives a useful, approximate overall ETA.
        previous = sorted(root.glob("[0-9]*/rustrak.dump"))
        expected = previous[-1].stat().st_size if previous else None
        with progress("PostgreSQL dump", dump, expected, dump_detail), dump.open("wb") as file:
            postgres("env", f"PGAPPNAME={DUMP_APP_NAME}", "pg_dump", "-Fc", stdout=file)
        with progress("Checking PostgreSQL dump"), dump.open("rb") as file:
            compose("exec", "-T", "db", "pg_restore", "--list", stdin=file, stdout=subprocess.DEVNULL)
        data = work / "data.tar"
        with progress("Copying /data", data, volume_size), data.open("wb") as file:
            run("docker", "cp", f"{container_id}:/data/.", "-", stdout=file)
        with progress("Verifying backup"):
            with tarfile.open(data) as archive:
                archive.getmembers()
            write_json(work / "manifest.json", {"current": asdict(current), "target": asdict(target)})
            files = (dump, data, work / "manifest.json")
            checksums = work / "SHA256SUMS"
            checksums.write_text("".join(f"{checksum(file)}  {file.name}\n" for file in files), encoding="utf-8")
            for path in (*files, checksums, work):
                sync(path)
        work.rename(destination)
    except BaseException:
        try:
            shutil.rmtree(work)
        except OSError as error:
            print(f"Warning: could not remove incomplete backup {work.name}: {error}", file=sys.stderr, flush=True)
        raise
    sync(root)
    print(f"Verified backup: {destination}", flush=True)
    return destination


def rotate_backups(root, keep_backups):
    backups = sorted(
        path
        for path in root.iterdir()
        if re.fullmatch(r"\d{8}T\d{6}\.\d{6}Z", path.name)
        and not path.is_symlink()
        and path.is_dir()
        and all((path / name).is_file() for name in ("rustrak.dump", "data.tar", "manifest.json", "SHA256SUMS"))
    )
    for path in backups[:-keep_backups]:
        try:
            shutil.rmtree(path)
        except OSError as error:
            print(f"Warning: could not remove old backup {path.name}: {error}", file=sys.stderr, flush=True)
        else:
            print(f"Removed old backup: {path.name}", flush=True)


def validate_candidate(backup_path, target, db_image, jobs):
    project = f"clist-rustrak-check-{uuid.uuid4().hex[:12]}"
    environment = {
        **os.environ,
        "RUSTRAK_TEST_DB_IMAGE": db_image,
        "RUSTRAK_TEST_IMAGE": target.image_id,
        "RUSTRAK_TEST_DUMP": str((backup_path / "rustrak.dump").resolve()),
        "RUSTRAK_TEST_JOBS": str(jobs),
    }

    def test_compose(*args, **kwargs):
        return run(
            "docker",
            "compose",
            "--progress",
            "quiet",
            "-p",
            project,
            "-f",
            "docker-compose.rustrak-test.yml",
            *args,
            env=environment,
            **kwargs,
        )

    try:
        with progress("Starting isolated PostgreSQL"):
            test_compose("up", "-d", "--wait", "--wait-timeout", "60", "db")
            test_compose(
                "exec",
                "-T",
                "db",
                "psql",
                "-q",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE ROLE rustrak LOGIN PASSWORD 'rustrak-test'",
                "-c",
                "CREATE DATABASE rustrak OWNER rustrak",
            )
        with progress(f"Restoring test PostgreSQL ({jobs} jobs)"):
            test_compose(
                "exec",
                "-T",
                "--user",
                "root",
                "db",
                "pg_restore",
                f"--jobs={jobs}",
                "--exit-on-error",
                "--no-owner",
                "--no-privileges",
                "-U",
                "rustrak",
                "-d",
                "rustrak",
                "/backup/rustrak.dump",
            )
        with progress("Restoring test /data"), (backup_path / "data.tar").open("rb") as file:
            test_compose("exec", "-T", "--user", "root", "db", "tar", "-xpf", "-", "-C", "/data", stdin=file)
        with progress(f"Checking Rustrak {target.version} on isolated data"):
            test_compose("up", "-d", "--no-deps", "rustrak")
            command = (
                "for i in $(seq 1 60); do "
                "wget -q -T 5 -O /dev/null http://rustrak:8080/health/ready 2>/dev/null && exit 0; "
                "sleep 5; done; exit 1"
            )
            try:
                test_compose("exec", "-T", "db", "sh", "-ec", command, timeout=320)
            except subprocess.SubprocessError as error:
                raise UpdateError(f"Candidate {target.version} readiness check failed") from error
        print(f"Candidate {target.version} passed the isolated readiness check", flush=True)
    finally:
        with progress("Removing isolated test stack"):
            test_compose("down", "--volumes")


def initialize(state_path, state, release_delay_days):
    active = container()
    if state:
        current = Image(**state["current"])
        if active and active[3] != current.image_id:
            raise UpdateError("Existing container does not match the recorded image")
        try:
            local = inspect_image(current.image_id, current.version)
        except subprocess.CalledProcessError:
            reference = f"{REPOSITORY}@{current.digest}"
            run("docker", "pull", reference)
            local = inspect_image(reference, current.version)
        if local != current:
            raise UpdateError("Recovered image does not match the recorded image")
    elif active:
        _, running, reference, image_id = active
        match = re.fullmatch(rf"{REPOSITORY}:({VERSION_PATTERN.pattern})-postgres", reference)
        if not match or not running:
            raise UpdateError("Cannot adopt Rustrak: expected a running, versioned PostgreSQL image")
        current = inspect_image(image_id, match[1])
        check_ready(current)
    else:
        data_dir = PROJECT_DIR / "volumes" / "rustrak_data"
        query = "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema'))"
        if (data_dir.exists() and any(data_dir.iterdir())) or postgres("psql", "-Atc", query, capture=True) != "f":
            raise UpdateError("Rustrak data already exists; start the previous version before initializing")
        current = pull_image(latest_release(release_delay_days))
    write_json(state_path, {"current": asdict(current)})
    tag_image(current)
    print(f"Managed tag: {current.version}", flush=True)


def acknowledge(state_path, state):
    if not state or not state.get("pending"):
        raise UpdateError("No failed or interrupted update to acknowledge")
    active = container()
    for candidate in (state["current"], state["pending"]["target"]):
        image = Image(**candidate)
        if active and active[3] == image.image_id:
            check_ready(image)
            tag_image(image)
            write_json(state_path, {"current": candidate})
            print(f"Acknowledged {image.version}; automatic updates unblocked", flush=True)
            return
    raise UpdateError("Running container does not match either recorded update image")


def update(root, state_path, state, *, release_delay_days, jobs, keep_backups, dry_run):
    if not state:
        raise UpdateError("Managed image is not initialized; run with --initialize first")
    current = Image(**state["current"])
    active = container()
    if not active or not active[1] or active[3] != current.image_id:
        raise UpdateError("Running Rustrak does not match the recorded image")
    if inspect_image(MANAGED_IMAGE, current.version) != current:
        raise UpdateError("Local managed tag does not match the recorded image")
    version = latest_release(release_delay_days)
    if version_key(version) <= version_key(current.version):
        print(f"Rustrak {current.version} is up to date", flush=True)
        return

    if dry_run:
        print(f"DRY RUN: validating {version} without production activation", flush=True)
    check_ready(current)
    target = pull_image(version)
    volume_size, db_image = check_backup_space(root, active[0])
    destination = backup(root, active[0], current, target, volume_size)
    try:
        validate_candidate(destination, target, db_image, jobs)
    except BaseException:
        try:
            shutil.rmtree(destination)
        except OSError as error:
            print(f"Warning: could not remove failed backup {destination.name}: {error}", file=sys.stderr, flush=True)
        else:
            print(f"Removed backup from failed validation: {destination.name}", flush=True)
        raise
    if dry_run:
        rotate_backups(root, keep_backups)
        print(f"DRY RUN complete: {target.version} validated; production remains on {current.version}", flush=True)
        return

    if container() != active or inspect_image(MANAGED_IMAGE, current.version) != current:
        raise UpdateError("Production Rustrak changed during validation")
    state["pending"] = {"target": asdict(target), "backup": str(destination)}
    write_json(state_path, state)
    tag_image(target)
    compose("up", "--detach", "--no-deps", "--force-recreate", "--pull", "never", "rustrak")
    with progress("Waiting for Rustrak readiness (startup may take a while)"):
        check_ready(target)
    write_json(state_path, {"current": asdict(target)})
    rotate_backups(root, keep_backups)
    print(f"Rustrak updated: {current.version} → {target.version}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--initialize", action="store_true", help="initialize or recover the managed image")
    mode.add_argument("--acknowledge", action="store_true", help="unblock updates after manual recovery")
    mode.add_argument("--dry-run", action="store_true", help="validate the latest stable release without activating it")
    parser.add_argument("--jobs", type=int, default=2, help="parallel pg_restore workers (default: 2)")
    parser.add_argument("--keep-backups", type=int, default=3, help="number of completed backups to keep (default: 3)")
    parser.add_argument(
        "--release-delay-days", type=int, help="minimum age of a stable release (default: 3, or 0 in --dry-run mode)"
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    if args.keep_backups < 1:
        parser.error("--keep-backups must be at least 1")
    if args.release_delay_days is None:
        args.release_delay_days = 0 if args.dry_run else 3
    elif args.release_delay_days < 0:
        parser.error("--release-delay-days must be non-negative")
    root = Path(os.environ.get("CLIST_RUSTRAK_BACKUP_DIR") or PROJECT_DIR / "backups" / "rustrak")
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise UpdateError("Rustrak backup directory must be private (mode 0700) and not a symlink")
        with (root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state_path = root / "state.json"
            state = read_state(state_path)
            if args.acknowledge:
                acknowledge(state_path, state)
            elif state and state.get("pending"):
                raise UpdateError("Previous update failed or was interrupted; recover manually, then run --acknowledge")
            elif args.initialize:
                initialize(state_path, state, args.release_delay_days)
            else:
                update(
                    root,
                    state_path,
                    state,
                    release_delay_days=args.release_delay_days,
                    jobs=args.jobs,
                    keep_backups=args.keep_backups,
                    dry_run=args.dry_run,
                )
        return 0
    except (UpdateError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"Rustrak update failed: {error}", file=sys.stderr)
        return 1


def interrupt(_signum, _frame):
    raise UpdateError("Update interrupted")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
