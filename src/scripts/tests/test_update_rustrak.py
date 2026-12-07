import io
import json
import subprocess
import tarfile
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from scripts import update_rustrak as updater

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
OLD = updater.Image("v0.33.0", "sha256:" + "1" * 64, "sha256:" + "2" * 64)
NEW = updater.Image("v0.37.0", "sha256:" + "3" * 64, "sha256:" + "4" * 64)


def release(version, age, **fields):
    return {
        "tag_name": version,
        "published_at": (NOW - age).isoformat(),
        "draft": False,
        "prerelease": False,
        **fields,
    }


def test_select_newest_stable_version_at_least_three_days_old():
    releases = [
        release("v0.9.0", timedelta(days=12)),
        release("v0.38.0", timedelta(days=2, hours=23)),
        release("v0.37.0", timedelta(days=3)),
        release("v0.39.0", timedelta(days=4), draft=True),
        release("v0.40.0", timedelta(days=4), prerelease=True),
        release("v0.41.0-rc.1", timedelta(days=4)),
        release("v0.36.5", timedelta(days=4)),
    ]
    assert updater.select_release(releases, NOW, 3) == "v0.37.0"
    assert updater.select_release(releases, NOW, 0) == "v0.38.0"
    assert updater.select_release(releases, NOW, 5) == "v0.9.0"
    with pytest.raises(updater.UpdateError, match="No stable"):
        updater.select_release([release("v0.38.0", timedelta(days=2))], NOW, 3)


@pytest.fixture
def setup_update(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "PROJECT_DIR", tmp_path)
    monkeypatch.delenv("CLIST_RUSTRAK_BACKUP_DIR", raising=False)
    root = tmp_path / "backups" / "rustrak"
    root.mkdir(parents=True, mode=0o700)
    state_path = root / "state.json"
    updater.write_json(state_path, {"current": asdict(OLD)})
    monkeypatch.setattr(
        updater, "container", Mock(return_value=("container", True, updater.MANAGED_IMAGE, OLD.image_id))
    )
    monkeypatch.setattr(updater, "inspect_image", Mock(return_value=OLD))
    monkeypatch.setattr(updater, "latest_release", Mock(return_value=NEW.version))
    monkeypatch.setattr(updater, "pull_image", Mock(return_value=NEW))
    monkeypatch.setattr(updater, "check_backup_space", Mock(return_value=(1024, "db-image")))
    monkeypatch.setattr(updater, "postgres", Mock(return_value="f"))
    calls = Mock()
    monkeypatch.setattr(updater, "check_ready", calls.ready)
    monkeypatch.setattr(updater, "compose", calls.compose)
    monkeypatch.setattr(updater, "backup", calls.backup)
    monkeypatch.setattr(updater, "validate_candidate", calls.validate)
    monkeypatch.setattr(updater, "rotate_backups", calls.rotate)
    monkeypatch.setattr(updater, "tag_image", calls.tag)
    calls.backup.return_value = root / "complete-backup"
    return root, state_path, calls


@pytest.mark.parametrize(
    ("options", "delay", "jobs", "keep"),
    [([], 3, 2, 3), (["--release-delay-days", "5", "--jobs", "3", "--keep-backups", "2"], 5, 3, 2)],
)
def test_update_validates_online_backup_before_recreating(setup_update, options, delay, jobs, keep):
    root, state_path, calls = setup_update

    assert updater.main(options) == 0
    updater.latest_release.assert_called_once_with(delay)
    assert calls.mock_calls == [
        ("ready", (OLD,), {}),
        ("backup", (root, "container", OLD, NEW, 1024), {}),
        ("validate", (root / "complete-backup", NEW, "db-image", jobs), {}),
        ("tag", (NEW,), {}),
        ("compose", ("up", "--detach", "--no-deps", "--force-recreate", "--pull", "never", "rustrak"), {}),
        ("ready", (NEW,), {}),
        ("rotate", (root, keep), {}),
    ]
    assert updater.read_state(state_path) == {"current": asdict(NEW)}


@pytest.mark.parametrize("version", [OLD.version, "v0.32.1"])
def test_up_to_date_or_newer_does_not_stop_or_pull(setup_update, version):
    _, state_path, calls = setup_update
    updater.latest_release.return_value = version
    assert updater.main([]) == 0
    assert not calls.mock_calls
    updater.pull_image.assert_not_called()
    assert updater.read_state(state_path) == {"current": asdict(OLD)}


@pytest.mark.parametrize(("options", "delay"), [([], 0), (["--release-delay-days", "4"], 4)])
def test_dry_run_validates_without_activating(setup_update, capsys, options, delay):
    root, state_path, calls = setup_update
    assert updater.main(["--dry-run", *options]) == 0
    updater.latest_release.assert_called_once_with(delay)
    updater.pull_image.assert_called_once_with(NEW.version)
    assert calls.mock_calls == [
        ("ready", (OLD,), {}),
        ("backup", (root, "container", OLD, NEW, 1024), {}),
        ("validate", (root / "complete-backup", NEW, "db-image", 2), {}),
        ("rotate", (root, 3), {}),
    ]
    assert "validated; production remains on" in capsys.readouterr().out
    assert updater.read_state(state_path) == {"current": asdict(OLD)}


@pytest.mark.parametrize("options", [["--jobs", "0"], ["--release-delay-days", "-1"], ["--keep-backups", "0"]])
def test_rejects_invalid_options_before_update(setup_update, options):
    _, _, calls = setup_update
    with pytest.raises(SystemExit) as error:
        updater.main(options)
    assert error.value.code == 2
    assert not calls.mock_calls


def test_insufficient_backup_space_does_not_stop_container(setup_update):
    _, state_path, calls = setup_update
    updater.check_backup_space.side_effect = updater.UpdateError("Insufficient backup space")
    assert updater.main([]) == 1
    calls.compose.assert_not_called()
    calls.tag.assert_not_called()
    assert updater.read_state(state_path) == {"current": asdict(OLD)}


@pytest.mark.parametrize("stage", ["backup", "validate"])
def test_failed_preparation_leaves_production_running(setup_update, stage):
    _, state_path, calls = setup_update
    getattr(calls, stage).side_effect = updater.UpdateError("preparation failed")
    assert updater.main([]) == 1
    calls.compose.assert_not_called()
    calls.tag.assert_not_called()
    calls.rotate.assert_not_called()
    assert updater.read_state(state_path) == {"current": asdict(OLD)}


def test_failed_readiness_does_not_roll_back_after_migrations(setup_update):
    root, state_path, calls = setup_update
    calls.ready.side_effect = [None, updater.UpdateError("not ready")]
    assert updater.main([]) == 1
    assert updater.read_state(state_path)["pending"] == {
        "target": asdict(NEW),
        "backup": str(root / "complete-backup"),
    }
    assert calls.compose.call_count == 1
    calls.tag.assert_called_once_with(NEW)
    calls.rotate.assert_not_called()
    calls.reset_mock()
    assert updater.main([]) == 1
    assert not calls.mock_calls


def test_rotation_keeps_newest_completed_backups_only(tmp_path):
    def completed(name):
        path = tmp_path / name
        path.mkdir()
        for filename in ("rustrak.dump", "data.tar", "manifest.json", "SHA256SUMS"):
            (path / filename).touch()
        return path

    backups = [completed(f"2026120{day}T000000.000000Z") for day in range(1, 5)]
    unrelated = completed("manual-backup")
    incomplete = tmp_path / "20261201T010000.000000Z"
    incomplete.mkdir()
    (incomplete / "rustrak.dump").touch()
    in_progress = completed(".20261201T020000.000000Z.in-progress")
    symlink = tmp_path / "20261201T030000.000000Z"
    symlink.symlink_to(unrelated, target_is_directory=True)
    updater.rotate_backups(tmp_path, 2)
    assert set(tmp_path.iterdir()) == {*backups[-2:], unrelated, incomplete, in_progress, symlink}


@pytest.mark.parametrize("fails", [False, True])
def test_candidate_check_uses_isolated_project_and_cleans_up(tmp_path, monkeypatch, fails):
    (tmp_path / "rustrak.dump").touch()
    (tmp_path / "data.tar").touch()
    commands = []

    def run(*args, **kwargs):
        commands.append(args)
        assert kwargs["env"]["RUSTRAK_TEST_IMAGE"] == NEW.image_id
        assert kwargs["env"]["RUSTRAK_TEST_DUMP"] == str(tmp_path / "rustrak.dump")
        assert kwargs["env"]["RUSTRAK_TEST_JOBS"] == "3"
        if "pg_restore" in args:
            assert "--jobs=3" in args
            assert args[-1] == "/backup/rustrak.dump"
            assert "stdin" not in kwargs
        if fails and "wget" in args[-1]:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(updater, "run", run)
    if fails:
        with pytest.raises(updater.UpdateError, match="readiness check failed"):
            updater.validate_candidate(tmp_path, NEW, "db-image", 3)
    else:
        updater.validate_candidate(tmp_path, NEW, "db-image", 3)
    assert all(command[:5] == ("docker", "compose", "--progress", "quiet", "-p") for command in commands)
    assert all(command[5] == commands[0][5] for command in commands)
    assert commands[0][5].startswith("clist-rustrak-check-")
    assert all(command[6:8] == ("-f", "docker-compose.rustrak-test.yml") for command in commands)
    assert commands[-1][-2:] == ("down", "--volumes")


@pytest.mark.parametrize("existing", [True, False])
def test_initialize_does_not_start_or_migrate(setup_update, existing):
    _, state_path, calls = setup_update
    state_path.unlink()
    image = OLD if existing else NEW
    updater.container.return_value = (
        ("container", True, f"{updater.REPOSITORY}:{OLD.version}-postgres", OLD.image_id) if existing else None
    )
    assert updater.main(["--initialize", "--release-delay-days", "5"]) == 0
    assert updater.pull_image.call_count == int(not existing)
    if not existing:
        updater.latest_release.assert_called_once_with(5)
    calls.tag.assert_called_once_with(image)
    calls.compose.assert_not_called()
    assert updater.read_state(state_path) == {"current": asdict(image)}


@pytest.mark.parametrize("source", ["database", "volume"])
def test_initialize_refuses_existing_data_without_container(setup_update, source):
    _, state_path, calls = setup_update
    state_path.unlink()
    updater.container.return_value = None
    if source == "database":
        updater.postgres.return_value = "t"
    else:
        data_dir = updater.PROJECT_DIR / "volumes" / "rustrak_data"
        data_dir.mkdir(parents=True)
        (data_dir / "data").touch()

    assert updater.main(["--initialize"]) == 1
    updater.pull_image.assert_not_called()
    calls.tag.assert_not_called()
    assert not state_path.exists()


def test_readiness_rejects_wrong_or_unreachable_container(monkeypatch):
    monkeypatch.setattr(
        updater, "container", Mock(return_value=("container", True, updater.MANAGED_IMAGE, OLD.image_id))
    )
    compose = Mock()
    monkeypatch.setattr(updater, "compose", compose)
    with pytest.raises(updater.UpdateError, match="is not running"):
        updater.check_ready(NEW)
    assert "-fs" in compose.call_args.args
    compose.side_effect = subprocess.CalledProcessError(7, "curl")
    with pytest.raises(updater.UpdateError, match="readiness check failed"):
        updater.check_ready(NEW)


def test_progress_estimates_remaining_time(monkeypatch):
    line = updater.progress_line("Dump", 10, 50 * 1024**2, 100 * 1024**2)
    assert "~50%" in line
    assert "ETA ~0:00:10" in line
    assert "5.0 MiB/s" in line
    assert "ETA" not in updater.progress_line("Dump", 10, 100, 50)

    monkeypatch.setattr(updater, "postgres", Mock(return_value="events|50|100|10"))
    assert updater.dump_detail() == "events ~50%, table ETA ~0:00:10"


def test_backup_verifies_archives_and_records_checksums(tmp_path, monkeypatch):
    def compose(*args, stdout=None, stdin=None):
        if args[3] == "sh":
            assert args[-2:] == ("pg_dump", "-Fc")
            stdout.write(b"database dump")
        else:
            assert args[3:] == ("pg_restore", "--list")
            assert stdin.read() == b"database dump"

    def copy_data(*args, stdout):
        assert args == ("docker", "cp", "container:/data/.", "-")
        with tarfile.open(fileobj=stdout, mode="w") as archive:
            member = tarfile.TarInfo("file")
            member.size = 4
            archive.addfile(member, io.BytesIO(b"data"))

    monkeypatch.setattr(updater, "compose", compose)
    monkeypatch.setattr(updater, "run", copy_data)
    path = updater.backup(tmp_path, "container", OLD, NEW)
    assert json.loads((path / "manifest.json").read_text()) == {"current": asdict(OLD), "target": asdict(NEW)}
    for line in (path / "SHA256SUMS").read_text().splitlines():
        checksum, filename = line.split("  ")
        assert checksum == updater.checksum(path / filename)
    assert not list(tmp_path.glob(".*.in-progress"))
