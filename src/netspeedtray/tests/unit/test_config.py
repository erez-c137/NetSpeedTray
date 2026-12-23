"""
Unit tests for the ConfigManager class in the NetSpeedTray application.
"""
import pytest
from unittest.mock import patch, mock_open
import json
from pathlib import Path
from netspeedtray import constants
from netspeedtray.utils.config import ConfigManager, ConfigError

@pytest.fixture
def config_manager(tmp_path):
    config_path = tmp_path / "netspeedtray_test.conf"
    return ConfigManager(config_path)

def test_load_creates_default_config_if_missing(config_manager):
    with patch.object(Path, "exists", return_value=False):
        with patch.object(config_manager, "save") as mock_save:
            config = config_manager.load()
            mock_save.assert_called_once()
            assert mock_save.call_args[0][0] == constants.config.defaults.DEFAULT_CONFIG
            assert config == constants.config.defaults.DEFAULT_CONFIG

def test_load_valid_config_merges_with_defaults(config_manager):
    mock_content = json.dumps({"update_rate": 5.0, "font_size": 10})
    with patch.object(Path, "exists", return_value=True):
        with patch.object(Path, "open", mock_open(read_data=mock_content)):
            config = config_manager.load()
    assert config["update_rate"] == 5.0
    assert config["font_size"] == 10
    assert config["font_weight"] == constants.config.defaults.DEFAULT_CONFIG["font_weight"]

def test_save_removes_null_keys_from_file(config_manager):
    config_to_save = constants.config.defaults.DEFAULT_CONFIG.copy()
    assert config_to_save["position_x"] is None

    with patch("json.dump") as mock_json_dump:
        with patch("tempfile.NamedTemporaryFile", mock_open()):
            with patch("netspeedtray.utils.config.os.replace"):
                config_manager.save(config_to_save)
                written_data = mock_json_dump.call_args[0][0]
                assert "position_x" not in written_data
                assert "graph_window_pos" not in written_data

def test_validate_config_corrects_invalid_values(config_manager):
    invalid_config = {
        "update_rate": -2,
        "default_color_light": "not-a-hex-code",
        "color_coding": "not-a-boolean",
        "selected_interfaces": "not-a-list",
    }
    with patch.object(config_manager.logger, 'warning'):
        validated_config = config_manager._validate_config(invalid_config)
    
    assert validated_config["update_rate"] == constants.config.defaults.DEFAULT_UPDATE_RATE
    assert validated_config["default_color_light"] == constants.config.defaults.DEFAULT_CONFIG["default_color_light"]
    assert validated_config["color_coding"] == constants.config.defaults.DEFAULT_COLOR_CODING
    assert validated_config["selected_interfaces"] == []

def test_validate_config_handles_threshold_swap(config_manager):
    swapped_config = { "low_speed_threshold": 100.0, "high_speed_threshold": 50.0 }
    with patch.object(config_manager.logger, 'warning'):
        validated_config = config_manager._validate_config(swapped_config)
        assert validated_config["low_speed_threshold"] == constants.config.defaults.DEFAULT_LOW_SPEED_THRESHOLD
        assert validated_config["high_speed_threshold"] == constants.config.defaults.DEFAULT_HIGH_SPEED_THRESHOLD

def test_validate_config_handles_equal_thresholds(config_manager):
    equal_config = { "low_speed_threshold": 10.0, "high_speed_threshold": 10.0 }
    with patch.object(config_manager.logger, 'warning'):
        validated_config = config_manager._validate_config(equal_config)
        assert validated_config["low_speed_threshold"] == constants.config.defaults.DEFAULT_LOW_SPEED_THRESHOLD
        assert validated_config["high_speed_threshold"] == constants.config.defaults.DEFAULT_HIGH_SPEED_THRESHOLD

def test_validate_config_preserves_high_thresholds_when_valid(config_manager):
    """High threshold values are preserved as long as low < high invariant holds."""
    inflated_config = { "low_speed_threshold": 1.0, "high_speed_threshold": 10000.0 }
    validated_config = config_manager._validate_config(inflated_config)
    assert validated_config["low_speed_threshold"] == 1.0
    assert validated_config["high_speed_threshold"] == 10000.0

def test_validate_config_accepts_high_speed_thresholds(config_manager):
    """Valid thresholds on a multi-gigabit link are preserved without resetting."""
    high_speed_config = { "low_speed_threshold": 100.0, "high_speed_threshold": 2500.0 }
    validated_config = config_manager._validate_config(high_speed_config)
    assert validated_config["low_speed_threshold"] == 100.0
    assert validated_config["high_speed_threshold"] == 2500.0


# ============================================================================
# P0.1: Tests for Config Version Validation (NEW)
# ============================================================================

def test_version_less_than_valid_versions(config_manager):
    """Verify _version_less_than correctly compares valid versions."""
    # Valid comparisons
    assert config_manager._version_less_than("1.0", "2.0") is True
    assert config_manager._version_less_than("1.0", "1.1") is True
    assert config_manager._version_less_than("1.5", "2.0") is True
    assert config_manager._version_less_than("2.0", "1.9") is False
    assert config_manager._version_less_than("1.0", "1.0") is False


def test_version_less_than_invalid_format_raises_error(config_manager):
    """Verify _version_less_than raises ConfigError on invalid version strings."""
    # Invalid first parameter
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("invalid", "1.0")
    
    # Invalid second parameter
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("1.0", "not_a_version")
    
    # Non-numeric components
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("1.0.alpha", "2.0")
    
    # Too many components (non-numeric)
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("1.0.0.0.too.many", "2.0")


def test_version_less_than_empty_string_raises_error(config_manager):
    """Verify _version_less_than rejects empty version strings."""
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("", "1.0")
    
    with pytest.raises(ConfigError, match="Invalid version format"):
        config_manager._version_less_than("1.0", "")


def test_config_migration_with_corrupted_version(config_manager):
    """v2.1.5 item 4a: an unparseable config_version must NOT wipe the user's settings.

    Field-level migrations are idempotent and version-independent, so they run
    regardless; the version string is treated like an unknown-but-newer one and
    left untouched. DEFAULT_CONFIG.copy() is reachable only from load()'s
    unreadable-file branch (which makes a .corrupt backup first).
    """
    corrupted_config = {
        "config_version": "INVALID_VERSION",
        "update_rate": 5.0,
        "font_size": 12,
    }

    # Should not raise, and must NOT reset to defaults
    result = config_manager._migrate_config(corrupted_config)

    assert result["update_rate"] == 5.0
    assert result["font_size"] == 12
    # The unparseable version string is left as-is, never stamped over.
    assert result["config_version"] == "INVALID_VERSION"


def test_config_migration_with_valid_version(config_manager):
    """Verify migration succeeds with valid version strings."""
    current_version = constants.config.defaults.CONFIG_SCHEMA_VERSION
    valid_config = {
        "config_version": "1.0",
        "update_rate": 5.0,
        "font_size": 12,
    }
    
    # Should not raise, should migrate successfully
    result = config_manager._migrate_config(valid_config)
    
    # Should maintain the migrated version
    assert result["config_version"] == current_version
    # Original values should be preserved (validated)
    assert "update_rate" in result
    assert "font_size" in result


def test_keep_data_legacy_value_snaps_to_nearest_not_year(config_manager):
    """#3: a retention value from the OLD ladder (e.g. 7-day) must snap to the nearest CURRENT ladder
    value (the 31-day minimum), not get reset to the 1-year default by validation on upgrade."""
    valid = list(constants.data.retention.DAYS_MAP.values())
    # Old short retentions -> the new minimum, not 365
    for old in (1, 7, 14, 30):
        result = config_manager._migrate_config({"keep_data": old})
        assert result["keep_data"] == min(valid), f"old keep_data {old} -> {result['keep_data']}"
    # Values still on the current ladder are untouched
    for keep in (90, 365):
        assert config_manager._migrate_config({"keep_data": keep})["keep_data"] == keep


def test_config_migration_with_non_string_version(config_manager):
    """Verify migration handles non-string version values (edge case).

    v2.1.5 item 4a: unparseable == keep the user's values. The bogus version is
    left for _validate_config to coerce (its schema type is str), so migration
    itself must not touch it - and must not wipe anything else.
    """
    invalid_config = {
        "config_version": 123,  # Integer instead of string
        "update_rate": 5.0,
    }

    # Should handle gracefully, preserving user values
    result = config_manager._migrate_config(invalid_config)
    assert result["update_rate"] == 5.0
    assert result["config_version"] == 123


def test_config_migration_missing_version_defaults_to_1_0(config_manager):
    """Verify migration defaults to version 1.0 if config_version is missing."""
    config_without_version = {
        "update_rate": 5.0,
        "font_size": 12,
    }

    # Should not raise, should default to 1.0 and migrate
    result = config_manager._migrate_config(config_without_version)

    # Should set to current version
    assert result["config_version"] == constants.config.defaults.CONFIG_SCHEMA_VERSION


# ============================================================================
# v2.1.5 item 4: config round-trip safety
# 4a - unparseable version keeps user settings; 4b - never stamp the version
# DOWNWARD; 4c - unknown keys survive load -> mutate -> save; plus the
# version-mismatch backup (`config.json.bak.v<loaded>`).
# ============================================================================

def _write_config_file(tmp_path, payload):
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_unparseable_version_preserves_user_settings(tmp_path):
    """4a: config_version='2.0-beta' (a rollback from a prerelease build) must load
    with ALL user settings intact - reproducing the exact wipe from the action plan."""
    path = _write_config_file(tmp_path, {
        "config_version": "2.0-beta",
        "language": "de_DE",
        "keep_data": 36500,
        "data_cap_gb": 250.0,
        "plan_down_mbps": 500,
        "tray_offset_x": -120,
    })
    loaded = ConfigManager(path).load()

    assert loaded["language"] == "de_DE"
    assert loaded["keep_data"] == 36500
    assert loaded["data_cap_gb"] == 250.0
    assert loaded["plan_down_mbps"] == 500
    assert loaded["tray_offset_x"] == -120


def test_unparseable_version_string_survives_load(tmp_path):
    """4a: the unparseable version string itself is left alone, so the config still
    looks like what wrote it (a prerelease build) instead of getting restamped."""
    path = _write_config_file(tmp_path, {"config_version": "2.0-beta", "font_size": 10})
    loaded = ConfigManager(path).load()
    assert loaded["config_version"] == "2.0-beta"
    assert loaded["font_size"] == 10


def test_newer_version_is_not_stamped_down(config_manager):
    """4b: a config_version that parses HIGHER than the schema version must not be
    stamped downward - '1.9' in must stay '1.9', not become '1.3'."""
    result = config_manager._migrate_config({"config_version": "1.9"})
    assert result["config_version"] == "1.9"


def test_newer_version_survives_full_load(tmp_path):
    """4b, end to end: load() of a newer-versioned config keeps the version."""
    path = _write_config_file(tmp_path, {"config_version": "1.9", "font_size": 10})
    loaded = ConfigManager(path).load()
    assert loaded["config_version"] == "1.9"
    assert loaded["font_size"] == 10


def test_older_version_still_stamped_forward(config_manager):
    """Guard: 4b must not break the normal upgrade stamp (older -> current)."""
    result = config_manager._migrate_config({"config_version": "1.0"})
    assert result["config_version"] == constants.config.defaults.CONFIG_SCHEMA_VERSION


def test_unknown_key_survives_load_mutate_save(tmp_path):
    """4c: keys written by a newer build must ride through a full
    load -> mutate -> save round trip untouched, or a rollback erases them."""
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    path = _write_config_file(tmp_path, {
        "config_version": current,
        "font_size": 10,
        "metrics_endpoint_enabled": True,       # hypothetical 2.2-era keys
        "beta_opt_in": {"channel": "beta"},
    })
    manager = ConfigManager(path)
    loaded = manager.load()

    assert loaded["metrics_endpoint_enabled"] is True
    assert loaded["beta_opt_in"] == {"channel": "beta"}

    loaded["font_size"] = 9                     # a realistic settings edit
    manager.save(loaded)

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["font_size"] == 9
    assert on_disk["metrics_endpoint_enabled"] is True
    assert on_disk["beta_opt_in"] == {"channel": "beta"}


def test_unknown_key_rides_through_noop_save_shortcut(tmp_path):
    """4c blast radius: save() filters on `is not None` and compares against
    _last_config for its no-op shortcut. Unknown keys must be present on BOTH
    sides of that comparison, or the shortcut stops firing."""
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    path = _write_config_file(tmp_path, {
        "config_version": current,
        "font_size": 10,
        "future_key": "x",
    })
    manager = ConfigManager(path)
    loaded = manager.load()
    assert loaded["future_key"] == "x"

    mtime_before = path.stat().st_mtime_ns
    manager.save(dict(loaded))  # nothing changed -> the no-op shortcut must fire
    assert path.stat().st_mtime_ns == mtime_before, "no-op save rewrote the file"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["future_key"] == "x"


def test_version_mismatch_creates_config_backup(tmp_path):
    """A config written by a DIFFERENT schema version is copied to
    `<name>.bak.v<loaded_version>` before migration touches it."""
    path = _write_config_file(tmp_path, {"config_version": "1.0", "font_size": 10})
    ConfigManager(path).load()

    backup = path.with_name(f"{path.name}.bak.v1.0")
    assert backup.exists(), "no pre-migration config backup was created"
    raw = json.loads(backup.read_text(encoding="utf-8"))
    assert raw["config_version"] == "1.0"
    assert raw["font_size"] == 10


def test_same_version_creates_no_backup(tmp_path):
    """No version change -> no backup churn on every launch."""
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    # hardware_label_color: every file this build writes has it; one without it is migrated (2.3).
    path = _write_config_file(tmp_path, {"config_version": current, "font_size": 10,
                                         "hardware_label_color": "brand"})
    ConfigManager(path).load()
    assert not list(tmp_path.glob("*.bak.v*"))


def test_backup_filename_sanitizes_hostile_version_string(tmp_path):
    """A corrupted version string must still produce a usable backup filename."""
    path = _write_config_file(tmp_path, {"config_version": "2.0/beta:*?", "font_size": 10})
    loaded = ConfigManager(path).load()
    assert loaded["font_size"] == 10           # 4a: still no wipe
    backups = list(tmp_path.glob("*.bak.v*"))
    assert len(backups) == 1, "hostile version string prevented the backup"

# --- adversarial-review regressions (C2, L4) ---------------------------------------------------

def test_config_backup_is_not_overwritten_by_a_second_load(tmp_path):
    """Review C2: the FIRST backup per source version is the pristine one. Launch 2 of a
    rolled-back build must not overwrite it with the by-then-mutated config."""
    path = _write_config_file(tmp_path, {"config_version": "9.9", "font_size": 10})
    ConfigManager(path).load()
    backup = path.with_name(f"{path.name}.bak.v9.9")
    pristine = backup.read_text(encoding="utf-8")

    mutated = json.loads(path.read_text(encoding="utf-8"))
    mutated["font_size"] = 22                   # the exit-save of session 1
    path.write_text(json.dumps(mutated), encoding="utf-8")
    ConfigManager(path).load()                  # session 2

    assert backup.read_text(encoding="utf-8") == pristine, (
        "the pristine pre-migration backup was overwritten by a later load")


def test_unknown_null_key_survives_save(tmp_path):
    """Review L4: for a newer build's key, null and absent are different things - a JSON-null
    unknown key must ride through a real save, not be dropped by the is-not-None filter."""
    path = _write_config_file(
        tmp_path, {"config_version": "9.9", "font_size": 10, "future_null_key": None})
    mgr = ConfigManager(path)
    cfg = mgr.load()
    assert "future_null_key" in cfg
    cfg["font_size"] = 22                       # a real change, so the no-op shortcut cannot hide it
    mgr.save(cfg)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert "future_null_key" in on_disk and on_disk["future_null_key"] is None


# --- a load-time migration is persisted once (2.2.0-rc.1 checkup) --------------------------------

import logging
import os
import stat


def _v11_config():
    """What a 2.1.x build left on disk: schema 1.1 with keys the 1.2 migration rewrites."""
    return {
        "config_version": "1.1",
        "font_size": 10,
        "taskbar_height": 48,                       # runtime-only state, dropped by 1.2
        "hardware_label_style": "icons_monochrome",  # split into style + colour by 1.2
        "update_rate": -1.0,                        # the old SMART sentinel -> 2.0 s
    }


def _config_records(caplog):
    return [r for r in caplog.records if r.name == "NetSpeedTray.Config"]


def _temp_leftovers(tmp_path):
    return [p for p in tmp_path.iterdir() if p.name.startswith("tmp")]


def test_migration_from_1_1_is_written_to_disk(tmp_path):
    path = _write_config_file(tmp_path, _v11_config())
    ConfigManager(path).load()

    backup = path.with_name(f"{path.name}.bak.v1.1")
    assert json.loads(backup.read_text(encoding="utf-8")) == _v11_config(), \
        "the pristine pre-migration backup must hold the 1.1 file"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["config_version"] == constants.config.defaults.CONFIG_SCHEMA_VERSION == "1.5"
    assert "taskbar_height" not in on_disk
    assert on_disk["hardware_label_style"] == "icons"
    assert on_disk["hardware_label_color"] == "match_text"
    assert on_disk["update_rate"] == 2.0
    assert on_disk["font_size"] == 10
    assert not _temp_leftovers(tmp_path), "temp file left behind"


def test_second_load_after_migration_does_not_migrate_or_log(tmp_path, caplog):
    path = _write_config_file(tmp_path, _v11_config())
    first = ConfigManager(path).load()

    caplog.clear()
    mtime = path.stat().st_mtime_ns
    with caplog.at_level(logging.INFO, logger="NetSpeedTray.Config"):
        second = ConfigManager(path).load()

    assert second == first
    assert [r.getMessage() for r in _config_records(caplog) if r.levelno >= logging.INFO] == []
    assert path.stat().st_mtime_ns == mtime, "an up-to-date config was rewritten on load"


def test_a_config_without_the_label_color_is_rewritten_once_as_vivid(tmp_path):
    """2.3: a same-version file with no hardware_label_color is an existing user's (every save writes
    the key), so it is filled with "brand" (Vivid), not the new Soft default - a field migration:
    written once with a `.fields` backup of the original, then left alone."""
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    original = {"config_version": current, "font_size": 10}
    path = _write_config_file(tmp_path, original)
    assert ConfigManager(path).load()["hardware_label_color"] == "brand"
    assert json.loads(path.read_text(encoding="utf-8"))["hardware_label_color"] == "brand"
    backups = list(tmp_path.glob("*.bak.v*.fields*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text(encoding="utf-8")) == original
    after = path.read_bytes()
    ConfigManager(path).load()
    assert path.read_bytes() == after, "rewritten again on the next launch"


def test_up_to_date_config_is_not_rewritten_on_load(tmp_path):
    # hardware_label_color: every file this build writes has it; one without it is migrated (2.3).
    path = _write_config_file(
        tmp_path, {"config_version": constants.config.defaults.CONFIG_SCHEMA_VERSION, "font_size": 10,
                   "hardware_label_color": "brand_soft"})
    before = path.read_bytes()
    ConfigManager(path).load()
    assert path.read_bytes() == before


def test_newer_or_unparseable_version_is_not_rewritten_on_load(tmp_path):
    """A rollback from a newer build, or a prerelease's unparseable version, stays as its writer
    left it - even when a field-level migration touched the in-memory copy."""
    for version in ("9.9", "2.0-beta"):
        path = _write_config_file(tmp_path, {"config_version": version, "taskbar_height": 48})
        before = path.read_bytes()
        ConfigManager(path).load()
        assert path.read_bytes() == before, version


def test_corrupt_config_is_moved_aside_not_overwritten(tmp_path):
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_text('{"config_version": "1.1", "font_size": 1', encoding="utf-8")   # truncated
    broken = path.read_bytes()
    cfg = ConfigManager(path).load()
    assert cfg == constants.config.defaults.DEFAULT_CONFIG
    assert path.with_name(f"{path.name}.corrupt").read_bytes() == broken


def _fail_move_aside(suffix):
    """os.replace that fails only for the move to `<name><suffix>`; ordinary saves still work."""
    real_replace = os.replace

    def replace(src, dst):
        if str(dst).endswith(suffix):
            raise OSError("locked")
        return real_replace(src, dst)
    return replace


def test_corrupt_config_that_cannot_be_moved_is_copied_before_any_save(tmp_path):
    """The real startup flow: load() cannot move the corrupt file aside, then the widget's OWN
    ConfigManager saves the first-run flags ~1.2 s later. The user's bytes must already be safe
    in `.corrupt` by then - it used to be overwritten with no copy anywhere."""
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_text('{"font_size": 13, "language": "de_DE"', encoding="utf-8")
    broken = path.read_bytes()

    with patch("netspeedtray.utils.config.os.replace", side_effect=_fail_move_aside(".corrupt")):
        cfg = ConfigManager(path).load()
    assert cfg == constants.config.defaults.DEFAULT_CONFIG
    assert path.read_bytes() == broken, "load() itself must not write over the original"

    cfg = dict(cfg, first_run_ever=False, first_run_v2_seen=True)   # _maybe_show_welcome
    ConfigManager(path).save(cfg)

    assert path.with_name(f"{path.name}.corrupt").read_bytes() == broken
    assert json.loads(path.read_text(encoding="utf-8"))["first_run_ever"] is False


def test_corrupt_config_that_cannot_be_moved_or_copied_is_never_overwritten(tmp_path):
    """No preserved copy could be made at all: any later save, from any ConfigManager, refuses."""
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_text('{"font_size": 13', encoding="utf-8")
    broken = path.read_bytes()

    with patch("netspeedtray.utils.config.os.replace", side_effect=_fail_move_aside(".corrupt")), \
         patch("netspeedtray.utils.config.shutil.copy2", side_effect=OSError("disk full")):
        cfg = ConfigManager(path).load()
    assert cfg == constants.config.defaults.DEFAULT_CONFIG

    with pytest.raises(ConfigError):
        ConfigManager(path).save(dict(cfg, first_run_ever=False))
    assert path.read_bytes() == broken
    assert not path.with_name(f"{path.name}.corrupt").exists()
    assert not _temp_leftovers(tmp_path), "temp file left behind"


@pytest.mark.parametrize("raw", [b"[]", b"null", b"42", b'"text"', b"\xff\xfe\x00garbage"],
                         ids=["list", "null", "number", "string", "not-utf8"])
def test_non_object_or_non_utf8_config_is_treated_as_corrupt(tmp_path, raw):
    """Valid JSON that is not an object, and bytes that are not UTF-8, used to escape load() as
    AttributeError / UnicodeDecodeError. Same handling as invalid JSON: moved aside, defaults."""
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_bytes(raw)
    cfg = ConfigManager(path).load()
    assert cfg == constants.config.defaults.DEFAULT_CONFIG
    assert path.with_name(f"{path.name}.corrupt").read_bytes() == raw
    assert json.loads(path.read_text(encoding="utf-8"))   # a fresh, valid config


def test_migration_is_not_persisted_when_the_backup_fails(tmp_path, caplog):
    """No `.bak.v1.1` copy -> the 1.1 original is the only record of what the user had, so the
    migration runs in memory only; the failure is logged once, not on every load."""
    original = dict(_v11_config(), widget_display_mode="future")   # a value 1.2 resets
    path = _write_config_file(tmp_path, original)
    before = path.read_bytes()

    manager = ConfigManager(path)
    with patch("netspeedtray.utils.config.shutil.copy2", side_effect=OSError("disk full")), \
         caplog.at_level(logging.INFO, logger="NetSpeedTray.Config"):
        cfg = manager.load()
        manager.load()                              # a reload in the same session

    assert cfg["config_version"] == constants.config.defaults.CONFIG_SCHEMA_VERSION and cfg["update_rate"] == 2.0   # migrated in memory
    assert path.read_bytes() == before
    assert not path.with_name(f"{path.name}.bak.v1.1").exists()
    failures = [r for r in _config_records(caplog) if "Failed to back up config" in r.getMessage()]
    assert len(failures) == 1


def test_same_version_field_migration_takes_its_own_backup(tmp_path):
    """A 2.2 beta wrote `taskbar_height` into a current-schema file. Rewriting it to drop that key is a write
    over the user's file like any migration, so it keeps a copy first - under `.fields`, so it can
    never pose as the `.bak.v1.5` a future 1.6 build must take of the file as it is then."""
    original = {"config_version": "1.5", "taskbar_height": 40, "font_size": 13,
                "widget_display_mode": "future_mode"}
    path = _write_config_file(tmp_path, original)
    ConfigManager(path).load()

    assert json.loads(path.with_name(f"{path.name}.bak.v1.5.fields").read_text(encoding="utf-8")) \
        == original
    assert not path.with_name(f"{path.name}.bak.v1.5").exists()
    assert "taskbar_height" not in json.loads(path.read_text(encoding="utf-8"))


def test_a_repeat_field_migration_snapshots_the_state_just_before_it(tmp_path):
    """rc.2 D3: `.fields` keeps only the FIRST copy, so a second same-version field migration
    rewrote the file with no backup of the state right before it. It must snapshot that state too,
    keep the pristine copy as it was, and keep only the newest FIELD_MIGRATION_SNAPSHOTS_KEPT."""
    from datetime import datetime as real_datetime
    first = {"config_version": "1.5", "taskbar_height": 40, "font_size": 13}
    path = _write_config_file(tmp_path, first)
    ConfigManager(path).load()
    pristine = path.with_name(f"{path.name}.bak.v1.5.fields")
    kept = constants.config.defaults.FIELD_MIGRATION_SNAPSHOTS_KEPT

    states = []
    for i in range(kept + 2):
        state = {"config_version": "1.5", "taskbar_height": 50 + i, "font_size": 14 + i}
        states.append(state)
        path.write_text(json.dumps(state), encoding="utf-8")

        class _Clock(real_datetime):
            @classmethod
            def now(cls, tz=None, _i=i):
                return real_datetime(2026, 10, 22, 12, 0, _i // 2)   # two per second: same-second ties
        with patch("datetime.datetime", _Clock):
            ConfigManager(path).load()
        assert "taskbar_height" not in json.loads(path.read_text(encoding="utf-8"))

    assert json.loads(pristine.read_text(encoding="utf-8")) == first
    snaps = sorted(tmp_path.glob(f"{pristine.name}.*"),
                   key=lambda p: p.name.replace(".fields.", ".fields.~"))
    assert len(snaps) == kept
    got = [json.loads(p.read_text(encoding="utf-8")) for p in snaps]
    assert sorted(got, key=lambda d: d["font_size"]) == states[-kept:]


def test_a_clock_set_back_never_prunes_the_snapshot_just_taken(tmp_path):
    """Review L2: names sort by their timestamp, so with the clock set back the newest snapshot sorts
    oldest. It holds the state this migration overwrites - it must survive the prune."""
    from datetime import datetime as real_datetime
    path = _write_config_file(tmp_path, {"config_version": "1.5", "taskbar_height": 40})
    ConfigManager(path).load()
    pristine = path.with_name(f"{path.name}.bak.v1.5.fields")
    kept = constants.config.defaults.FIELD_MIGRATION_SNAPSHOTS_KEPT

    def migrate_at(when, height):
        path.write_text(json.dumps({"config_version": "1.5", "taskbar_height": height}), encoding="utf-8")

        class _Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return when
        with patch("datetime.datetime", _Clock):
            ConfigManager(path).load()

    for i in range(kept):
        migrate_at(real_datetime(2026, 10, 22, 12, 0, i), 50 + i)
    migrate_at(real_datetime(2025, 1, 1, 0, 0, 0), 99)          # the clock is now a year behind
    snaps = list(tmp_path.glob(f"{pristine.name}.*"))
    assert len(snaps) == kept
    assert any(json.loads(p.read_text(encoding="utf-8"))["taskbar_height"] == 99 for p in snaps)


def test_a_failed_snapshot_blocks_the_repeat_field_migration(tmp_path):
    path = _write_config_file(tmp_path, {"config_version": "1.5", "taskbar_height": 40})
    ConfigManager(path).load()                                   # takes the pristine `.fields`
    path.write_text(json.dumps({"config_version": "1.5", "taskbar_height": 41}), encoding="utf-8")
    before = path.read_bytes()
    with patch("netspeedtray.utils.config.shutil.copy2", side_effect=OSError("disk full")):
        ConfigManager(path).load()
    assert path.read_bytes() == before


def test_same_version_field_migration_is_not_persisted_when_the_backup_fails(tmp_path):
    path = _write_config_file(tmp_path, {"config_version": "1.5", "taskbar_height": 40})
    before = path.read_bytes()
    with patch("netspeedtray.utils.config.shutil.copy2", side_effect=OSError("disk full")):
        ConfigManager(path).load()
    assert path.read_bytes() == before


def test_read_only_config_migration_fails_once_and_does_not_loop(tmp_path, caplog):
    path = _write_config_file(tmp_path, _v11_config())
    os.chmod(path, stat.S_IREAD)
    try:
        manager = ConfigManager(path)
        with caplog.at_level(logging.INFO, logger="NetSpeedTray.Config"):
            cfg = manager.load()                    # must not raise
            assert cfg["config_version"] == "1.5"   # runs on the migrated settings in memory
            manager.load()                          # a reload in the same session: no retry
            manager.save(dict(cfg))                 # unchanged: the no-op shortcut, no write
        failures = [r for r in _config_records(caplog)
                    if "Could not save the migrated configuration" in r.getMessage()]
        assert len(failures) == 1
        assert json.loads(path.read_text(encoding="utf-8")) == _v11_config()
        assert not _temp_leftovers(tmp_path), "temp file left behind"
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


# ============================================================================
# A config saved with a UTF-8 BOM (older Notepad) is a valid config, not a corrupt one.
# ============================================================================

_BOM = b"\xef\xbb\xbf"


def _write_bom_config(tmp_path, payload):
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_bytes(_BOM + json.dumps(payload).encode("utf-8"))
    return path


def test_bom_prefixed_config_loads_and_is_saved_back_without_the_bom(tmp_path):
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    path = _write_bom_config(tmp_path, {"config_version": current, "font_size": 8,
                                        "update_rate": 2.0, "hardware_label_color": "brand"})
    manager = ConfigManager(path)

    cfg = manager.load()

    assert cfg["font_size"] == 8 and cfg["update_rate"] == 2.0   # main: reset to defaults
    assert not path.with_name(f"{path.name}.corrupt").exists()
    assert path.read_bytes().startswith(_BOM)                     # load alone does not rewrite

    manager.save(dict(cfg, font_size=9))

    raw = path.read_bytes()
    assert not raw.startswith(_BOM)
    saved = json.loads(raw.decode("utf-8"))
    assert saved["font_size"] == 9 and saved["update_rate"] == 2.0


def test_write_guard_accepts_a_bom_prefixed_config(tmp_path):
    """A ConfigManager that never loaded the file (the widget builds its own) must not refuse to
    save over a BOM-prefixed config as if it were an unpreserved corrupt one."""
    current = constants.config.defaults.CONFIG_SCHEMA_VERSION
    path = _write_bom_config(tmp_path, {"config_version": current, "font_size": 8})
    cfg = constants.config.defaults.DEFAULT_CONFIG.copy()

    ConfigManager(path).save(dict(cfg, font_size=10))             # main: ConfigError

    assert json.loads(path.read_text(encoding="utf-8"))["font_size"] == 10


def test_update_notice_reads_the_language_from_a_bom_prefixed_config(tmp_path, monkeypatch):
    from netspeedtray.core import update_notice
    folder = tmp_path / constants.app.APP_NAME
    folder.mkdir()
    (folder / constants.config.defaults.CONFIG_FILENAME).write_bytes(
        _BOM + json.dumps({"language": "de_DE"}).encode("utf-8"))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert update_notice._saved_language() == "de_DE"


def test_unreadable_config_that_cannot_be_moved_or_copied_logs_that_a_save_replaces_it(
        tmp_path, caplog):
    """An unreadable file is NOT protected by the write guard (replacing it heals the ACL, #307),
    so the log must not claim it 'will not be overwritten'."""
    path = _write_config_file(tmp_path, {"font_size": 13})
    real_open = Path.open

    def deny_read(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "denied")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", deny_read), \
         patch("netspeedtray.utils.config.os.replace", side_effect=_fail_move_aside(".unreadable")), \
         patch("netspeedtray.utils.config.shutil.copy2", side_effect=OSError("disk full")), \
         caplog.at_level(logging.INFO, logger="NetSpeedTray.Config"):
        ConfigManager(path).load()

    messages = [r.getMessage() for r in _config_records(caplog)]
    assert not any("will not be overwritten" in m for m in messages)
    assert any("Failed to copy the config file to" in m and "next save will replace it" in m
               for m in messages)


@pytest.mark.parametrize("bad", [[], ["bits"], {}, {"a": 1}])
def test_non_string_unit_type_loads_as_default(tmp_path, bad):
    """2.2.2 config fuzz: a hand-edited list/dict unit_type raised TypeError (unhashable) in the
    unit migration and stopped startup. It must load and fall back to the default unit."""
    path = _write_config_file(tmp_path, {"config_version": "1.5", "unit_type": bad, "font_size": 10})
    cfg = ConfigManager(path).load()
    assert cfg["unit_type"] == constants.config.defaults.DEFAULT_CONFIG["unit_type"]
    assert cfg["font_size"] == 10


def test_absurdly_nested_config_is_moved_aside(tmp_path):
    """2.2.2 config fuzz: JSON nested ~5000 deep raised RecursionError out of load(), so the file
    was neither loaded nor set aside. It is unusable: treat it like any corrupt file."""
    path = tmp_path / "NetSpeedTray_Config.json"
    path.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    broken = path.read_bytes()
    cfg = ConfigManager(path).load()
    assert cfg == constants.config.defaults.DEFAULT_CONFIG
    assert path.with_name(f"{path.name}.corrupt").read_bytes() == broken
    ConfigManager(path).save(dict(cfg))     # and a later save is not refused
