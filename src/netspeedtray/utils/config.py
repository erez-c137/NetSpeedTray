"""
Configuration management for NetSpeedTray.

This module provides a robust ConfigManager for loading, validating, and saving application
settings to a JSON file. It ensures data integrity through atomic writes, default value
merging, and strict validation, preventing corrupted or invalid configurations from
affecting the application.
"""

import hashlib
import os
import json
import logging
import logging.handlers  # RotatingFileHandler - `logging` alone doesn't import this submodule
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from netspeedtray.utils.helpers import get_app_data_path
from netspeedtray.utils.timer_utils import snap_update_rate
from netspeedtray import constants


# Length of the hex digest kept in a stable pseudonym (e.g. "NIC-1a2b3c4d"): long
# enough that collisions among one machine's handful of adapters/displays are
# implausible, short enough to keep log lines readable.
_PSEUDONYM_HEX_LEN = 8


def stable_pseudonym(name: Optional[str], prefix: str = "NIC") -> str:
    """
    Replace a user-identifying device name with a stable, non-reversible pseudonym.

    Used for network adapter friendly names (users rename them to personal/site
    labels like "Office VPN") and display device names, both of which the support
    bundle's MANIFEST promises never ship verbatim.

    Same input -> same output across runs and processes (sha256, NOT the
    per-process-salted builtin ``hash()``), so repeated log lines still correlate -
    the edge-triggered primary-interface logging (#263) depends on being able to
    tell "changed A -> B" apart from "changed B -> A" without knowing the names.

    ``None`` maps to the string ``"None"`` so ``%s`` call sites keep their shape.
    """
    if name is None:
        return "None"
    digest = hashlib.sha256(str(name).encode("utf-8", "replace")).hexdigest()
    return f"{prefix}-{digest[:_PSEUDONYM_HEX_LEN]}"


class ObfuscatingFormatter(logging.Formatter):
    """
    Logging formatter that redacts sensitive information from log records.

    Redacted patterns:
    - User paths (plain, repr/JSON-escaped and forward-slash forms, any drive letter,
      case-insensitive)
    - The account name as a bare word (backstop; generic names like "user" excluded)
    - IPv4 addresses
    - IPv6 addresses (full, compressed, link-local with zone IDs, IPv4-mapped)
    - Hostname / computer name
    - MAC addresses (colon and dash separated)
    - Windows network interface GUIDs
    - Windows display device names (pseudonymized, not blanked)
    - Network adapter friendly names in KNOWN message shapes (pseudonymized)

    All regexes are pre-compiled at construction time.
    """
    IPV4_REGEX = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

    # --- Message-shape rules (v2.1.5 item 7) --------------------------------
    # Known log lines whose operands are NETWORK ADAPTER FRIENDLY NAMES - free
    # text users rename to personal/site labels ("Office VPN"). We deliberately
    # do NOT enumerate psutil.net_if_addrs() here: names change at runtime, and
    # an adapter literally named "Ethernet" would redact that word everywhere.
    # Instead, each known message shape has its operands replaced with the SAME
    # stable pseudonym the live code logs (see core/controller.py), so lines
    # written by old builds and scrubbed here still correlate with lines the
    # current build writes (#263's edge-triggered logging needs that).
    NIC_CHANGED_REGEX = re.compile(
        r"(Primary network interface changed: )(.+?) -> (.+)$", re.MULTILINE
    )
    NIC_RESOLVED_REGEX = re.compile(
        r"(Determined primary interface: )(.+?)( with IP .*)$", re.MULTILINE
    )
    # v1.1.9-v1.2.6 logged "Found new primary interface: '<name>' (Gateway: <ip>)" at INFO
    # (removed in v1.3.1, commit 66e8b30) - long-lived logs still carry those lines, so the
    # bundle re-scrub must cover the shape (review C4). The gateway suffix stays OUT of the
    # hashed operand so the pseudonym correlates with modern lines for the same adapter; the
    # generic IPv4 rule redacts the gateway afterwards.
    NIC_FOUND_REGEX = re.compile(
        r"(Found new primary interface: )(.+?)(\s*\(Gateway: .*\))?$", re.MULTILINE
    )
    # An operand already safe to keep as-is: a None marker or a pseudonym.
    # Keeping pseudonyms untouched makes the shape rules idempotent, so lines
    # written by the current build are never double-hashed by the bundle scrub.
    _SAFE_OPERAND_REGEX = re.compile(r"^(?:None|[A-Z]+-[0-9a-f]{%d})$" % _PSEUDONYM_HEX_LEN)

    # Windows display device names ('\\.\DISPLAY2'). Unlike adapter names this
    # is an OS-generated shape, so a global pattern IS safe. Pseudonymized (not
    # blanked) so multi-monitor log lines keep telling displays apart.
    DISPLAY_NAME_REGEX = re.compile(r"\\\\\.\\DISPLAY\d+", re.IGNORECASE)

    # IPv6 covering full, compressed (::), and link-local with zone IDs (%5).
    # Boundaries use negative lookarounds for hex chars and colons to avoid
    # partial matches in larger hex strings.
    IPV6_REGEX = re.compile(
        r"(?<![0-9A-Fa-f:])"
        r"(?:"
        r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"                 # full form
        r"|"
        r"(?:[0-9A-Fa-f]{1,4}:){1,7}:"                              # trailing ::
        r"|"
        r":(?::[0-9A-Fa-f]{1,4}){1,7}"                              # leading ::
        r"|"
        r"(?:[0-9A-Fa-f]{1,4}:){1,6}(?::[0-9A-Fa-f]{1,4}){1,6}"     # middle ::
        r"|"
        r"::"                                                       # bare ::
        r")"
        r"(?:%[0-9A-Za-z_-]+)?"                                     # optional zone id
        r"(?![0-9A-Fa-f:])"
    )

    # MAC addresses: 6 groups of 2 hex chars separated by : or -.
    # Anchored by either end so we don't snip the middle of longer hex runs.
    MAC_REGEX = re.compile(r"\b[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}\b")

    # Windows network interface GUIDs: {12345678-1234-1234-1234-123456789012}
    GUID_REGEX = re.compile(
        r"\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}"
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._path_regexes: List[re.Pattern] = []
        self._hostname_regex: Optional[re.Pattern] = None
        self._username_regex: Optional[re.Pattern] = None
        self._setup_paths()
        self._setup_username()
        self._setup_hostname()

    def _setup_paths(self):
        import sys
        paths_to_obfuscate = set()
        potential_paths = []
        try: potential_paths.append(str(Path.home().resolve()))
        except Exception: pass
        try: potential_paths.append(str(Path(get_app_data_path()).resolve()))
        except Exception: pass
        try: potential_paths.append(str(Path(tempfile.gettempdir()).resolve()))
        except Exception: pass
        if not getattr(sys, 'frozen', False):
            try:
                project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
                potential_paths.append(project_root)
                python_exe_dir = os.path.dirname(os.path.abspath(sys.executable))
                potential_paths.append(python_exe_dir)
            except Exception: pass
        escaped_sources = set()
        for path_str in potential_paths:
            if not path_str or len(path_str) <= 3: continue
            paths_to_obfuscate.add(os.path.normcase(os.path.normpath(path_str)))
            # Original case on purpose: normcase lowercases "Ł" to "ł", and the escape of each is a
            # different code point (\u0141 vs \u0142) - IGNORECASE cannot bridge that.
            escaped_sources.add(os.path.normpath(path_str))
        # Sort longest-first so AppData paths get matched before the user home prefix.
        patterns = [(len(p), self._path_pattern(p)) for p in paths_to_obfuscate]
        # faulthandler (the crash log's stall / fault dumps) writes a non-ASCII path ESCAPED -
        # C:\Users\\u0141ukasz - so a user name with "Ł" or Hebrew letters would pass the plain
        # rule. Match that spelling too (#218 review), in any separator spelling like the plain rule.
        patterns += [(len(self.faulthandler_escape(p)), self._path_pattern(p, escaped=True))
                     for p in escaped_sources if not p.isascii()]
        patterns.sort(key=lambda lp: lp[0], reverse=True)
        self._path_regexes = [re.compile(pat, re.IGNORECASE) for _len, pat in patterns]

    @staticmethod
    def faulthandler_escape(text: str) -> str:
        """``text`` as faulthandler writes it: ASCII kept, other characters as \\xhh (< 0x100),
        \\uhhhh (< 0x10000) or \\Uhhhhhhhh, lowercase hex (CPython's _Py_DumpASCII)."""
        out = []
        for ch in text:
            c = ord(ch)
            if c < 0x80:
                out.append(ch)
            elif c < 0x100:
                out.append("\\x%02x" % c)
            elif c < 0x10000:
                out.append("\\u%04x" % c)
            else:
                out.append("\\U%08x" % c)
        return "".join(out)

    # One path separator in any spelling a log line carries it: "\" (plain), "\\" (repr() - every
    # OSError message - and JSON), "\\\\" (repr of JSON), or "/" (pathlib repr, URLs). Matching only
    # the literal plain form leaked the username through every "[Errno 13] ... 'C:\\Users\\<name>'"
    # line in 2.1.6 (#306).
    _PATH_SEP = r"(?:\\{1,4}|/)"

    @classmethod
    def _path_pattern(cls, path: str, escaped: bool = False) -> str:
        """Regex for `path` in any separator spelling, on any drive letter (a profile on D: is
        still the user's name). ``escaped``: each component in faulthandler's escaped spelling
        (escaped AFTER splitting, so an escape's own backslash is never taken for a separator -
        C:/Users/\\u05e9... with mixed separators matches too)."""
        parts = [p for p in re.split(r"[\\/]+", path) if p]
        if not parts:
            return re.escape(path)
        enc = cls.faulthandler_escape if escaped else (lambda t: t)
        head = r"[a-z]:" if re.fullmatch(r"[a-zA-Z]:", parts[0]) else cls._PATH_SEP + re.escape(enc(parts[0]))
        return head + "".join(cls._PATH_SEP + re.escape(enc(p)) for p in parts[1:])

    # Account names that are also ordinary words. Redacting them as bare words would blank out
    # "user", "admin" etc. across every log line; the path rules still catch them inside paths.
    _GENERIC_ACCOUNT_NAMES = frozenset({
        "admin", "administrator", "user", "users", "owner", "default", "public", "guest", "test",
    })

    @staticmethod
    def _current_username() -> str:
        return Path.home().name

    def _setup_username(self):
        """Backstop for path shapes the rules above don't anticipate: the bare account name as a
        whole word. Same length guard as the hostname rule, plus the generic-name list."""
        self._username_regex = None
        names = {self._current_username(), os.environ.get("USERNAME", "")}
        names = {n for n in names
                 if n and len(n) > 3 and n.lower() not in self._GENERIC_ACCOUNT_NAMES}
        names |= {self.faulthandler_escape(n) for n in names}   # crash-log dumps (see _setup_paths)
        names = sorted(names, key=len, reverse=True)
        if names:
            alternation = "|".join(re.escape(n) for n in names)
            self._username_regex = re.compile(
                r"(?<![A-Za-z0-9_])(?:" + alternation + r")(?![A-Za-z0-9_])", re.IGNORECASE
            )

    def _setup_hostname(self):
        try:
            import socket
            hostname = socket.gethostname()
            if hostname and len(hostname) > 3:
                # Bound by non-word chars so we don't snip a substring of an
                # unrelated identifier.
                self._hostname_regex = re.compile(
                    r"\b" + re.escape(hostname) + r"\b", re.IGNORECASE
                )
        except Exception:
            self._hostname_regex = None

    @classmethod
    def _pseudonymize_operand(cls, operand: str) -> str:
        """One adapter-name operand -> its stable pseudonym.

        Accepts the %r-quoted form historical log lines carry, the bare form,
        ``None``, and already-pseudonymized values (returned unchanged, so
        write-time formatting and the bundle re-scrub never double-hash).
        """
        raw = operand.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1]
        if cls._SAFE_OPERAND_REGEX.match(raw):
            return raw
        return stable_pseudonym(raw, "NIC")

    def _apply_message_shape_rules(self, message: str) -> str:
        """Pseudonymize adapter/display names in the known message shapes."""
        message = self.NIC_CHANGED_REGEX.sub(
            lambda m: f"{m.group(1)}{self._pseudonymize_operand(m.group(2))} -> "
                      f"{self._pseudonymize_operand(m.group(3))}",
            message,
        )
        message = self.NIC_RESOLVED_REGEX.sub(
            lambda m: f"{m.group(1)}{self._pseudonymize_operand(m.group(2))}{m.group(3)}",
            message,
        )
        message = self.NIC_FOUND_REGEX.sub(
            lambda m: f"{m.group(1)}{self._pseudonymize_operand(m.group(2))}{m.group(3) or ''}",
            message,
        )
        message = self.DISPLAY_NAME_REGEX.sub(
            lambda m: stable_pseudonym(m.group(0), "DISPLAY"), message
        )
        return message

    def format(self, record: logging.LogRecord) -> str:
        formatted_message = super().format(record)
        sanitized_message = formatted_message
        # Shape rules FIRST: they hash the ORIGINAL operand, so the pseudonym
        # for a given adapter is identical whether a line is written live or
        # scrubbed from history - the generic rules below must not get a chance
        # to alter the operand before it is hashed.
        sanitized_message = self._apply_message_shape_rules(sanitized_message)
        # Order matters: paths first (most specific), then narrower patterns.
        for pattern in self._path_regexes:
            sanitized_message = pattern.sub("<REDACTED_PATH>", sanitized_message)
        if self._username_regex is not None:
            sanitized_message = self._username_regex.sub("<REDACTED_USER>", sanitized_message)
        # MAC and GUID before IPv6 - they contain hex/colons that could be
        # partially matched by the IPv6 regex if processed in the wrong order.
        sanitized_message = self.MAC_REGEX.sub("<REDACTED_MAC>", sanitized_message)
        sanitized_message = self.GUID_REGEX.sub("<REDACTED_GUID>", sanitized_message)
        sanitized_message = self.IPV4_REGEX.sub("<REDACTED_IP>", sanitized_message)
        sanitized_message = self.IPV6_REGEX.sub("<REDACTED_IP>", sanitized_message)
        if self._hostname_regex is not None:
            sanitized_message = self._hostname_regex.sub("<REDACTED_HOST>", sanitized_message)
        return sanitized_message


class ConfigError(Exception):
    """
    Custom exception for configuration-related errors.
    
    Raised when:
    - Configuration version strings are invalid or malformed
    - Configuration file I/O operations fail
    - Configuration migration encounters critical issues
    - Configuration data is corrupted or unrecoverable
    
    By raising ConfigError instead of silently failing, we ensure that
    configuration issues are caught early and logged explicitly, preventing
    silent data corruption or incompatibilities.
    """


class ConfigManager:
    """
    Manages loading, saving, and validation of NetSpeedTray's configuration.
    """
    BASE_DIR = Path(get_app_data_path())
    LOG_DIR = BASE_DIR


    def __init__(self, config_path: Optional[Union[str, Path]] = None) -> None:
        """
        Initializes the ConfigManager.
        """
        self.config_path = Path(config_path or self.BASE_DIR / constants.config.defaults.CONFIG_FILENAME)
        self.logger = logging.getLogger("NetSpeedTray.Config")
        self._last_config: Optional[Dict[str, Any]] = None
        # Set once persisting a load-time migration has failed (read-only/locked file): later
        # loads in this session do not retry it, so the failure is logged once, not every load.
        self._migration_persist_failed = False
        # A failed pre-migration backup is logged once per session, not on every load.
        self._backup_failure_logged = False


    def _migrate_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Migrates old configuration fields to the current schema.
        Handles both field renaming and version-based schema upgrades.
        
        Migration strategy:
        1. Extract the config version (defaults to "1.0" if missing)
        2. Parse the version to learn its direction (never resets on failure)
        3. Apply field migrations (support for renamed/removed fields)
        4. Apply version-based migrations if needed
        5. Stamp config_version forward - never downward (see below)

        Args:
            config: Configuration dictionary to migrate

        Returns:
            Migrated configuration dictionary

        Version handling (v2.1.5 item 4):
        - Unparseable version (4a): keep ALL user values and the version string
          itself; the field-level migrations below are idempotent and
          version-independent, so they still run. DEFAULT_CONFIG.copy() is
          reachable only from load()'s unreadable-file branch, which backs the
          original up as `.corrupt` first.
        - Version parses HIGHER than this build's schema (4b): a rollback from a
          newer build. Leave the version untouched - stamping it down would make
          an already-migrated config look un-migrated and re-run every
          version-gated migration on the next upgrade.
        """
        current_version = constants.config.defaults.CONFIG_SCHEMA_VERSION
        loaded_version = config.get("config_version", "1.0")  # Default to 1.0 for configs predating versioning

        if loaded_version != current_version:
            self.logger.info(f"Migrating config from version {loaded_version} to {current_version}")
        else:
            self.logger.debug(f"Config version {loaded_version} is up to date")

        # Parse the version ONCE to learn its direction. Neither outcome may reset
        # the user's settings (v2.1.5 item 4a).
        version_parses = True
        loaded_is_newer = False
        try:
            loaded_is_newer = self._version_less_than(current_version, loaded_version)
        except ConfigError:
            version_parses = False
            self.logger.warning(
                "Unparseable config_version %r (written by a pre-release build?): "
                "keeping all user settings; running field-level migrations only.",
                loaded_version,
            )

        # Field renaming / removal (legacy migrations)
        migration_map = {
            "monitoring_mode": "interface_mode",
            "tray_icon_offset": "tray_offset_x",
            "tray_offset": "tray_offset_x",
            "dynamic_update_rate": "dynamic_update_enabled",
            "color_coding_enabled": "color_coding",
            "history_duration": "history_minutes",
            "fixed_width_values": None, # Explicitly drop removed field
            "location_onboarding_dismissed": None,  # Connected-profile SSID reads retired the explainer
            # Runtime-only state that 2.0-2.2 betas wrote into the file (C3); dropped, not preserved
            # as an "unknown key from a newer version".
            "taskbar_height": None,
        }

        migrated = config.copy()
        changes_made = False

        for old_key, new_key in migration_map.items():
            if old_key in migrated:
                val = migrated.pop(old_key)
                if new_key:
                    # Only move if the new key doesn't already exist or has a default-like value
                    if new_key not in migrated:
                        migrated[new_key] = val
                        self.logger.info(f"Migrated config field: '{old_key}' -> '{new_key}'")
                        changes_made = True
                else:
                    self.logger.debug(f"Dropped obsolete config field: '{old_key}'")
                    changes_made = True
        
        # Unit type migration (old short names to new explicit names)
        unit_migration = {
            "bytes": "bytes_binary",
            "bits": "bits_decimal"
        }
        current_unit = migrated.get("unit_type")
        # isinstance first: a hand-edited list/dict is unhashable and `in` would raise at startup;
        # validation resets any non-string value to the default further on.
        if isinstance(current_unit, str) and current_unit in unit_migration:
            migrated["unit_type"] = unit_migration[current_unit]
            self.logger.info(f"Migrated unit_type: '{current_unit}' -> '{migrated['unit_type']}'")
            changes_made = True

        # keep_data: the retention ladder values changed between versions (the old 1/7/14/30-day options
        # were replaced by 31/90/180/...). Snap any legacy value not on the CURRENT ladder to the nearest
        # current value, so an old short-retention choice maps to the new minimum (31d) instead of being
        # reset by validation to the 1-year default - which silently expanded a privacy-conscious user's
        # 7-day retention to a full year (#3). Runs before _validate_config (see load()).
        try:
            valid_days = list(constants.data.retention.DAYS_MAP.values())
            kd = migrated.get("keep_data")
            if isinstance(kd, (int, float)) and not isinstance(kd, bool) and int(kd) not in valid_days:
                nearest = min(valid_days, key=lambda v: abs(v - kd))
                self.logger.info("Migrated keep_data %s -> %s (nearest on the current retention ladder)", kd, nearest)
                migrated["keep_data"] = nearest
                changes_made = True
        except Exception as e:
            self.logger.debug("keep_data migration skipped: %s", e)

        # update_rate (2.2): SMART mode is gone and the slider offers exactly the UpdateMode presets
        # (1/2/5/10 s; 0.5 s added back in 2.2.1, #456). SMART was
        # persisted as the sentinel -1.0 (and, before that, 0) and sampled at a fixed 2.0 s, so any
        # non-positive rate becomes 2.0 - the cadence that user actually had, not the 1 s default.
        # Every other value snaps to the nearest preset (10 s stays 10 s; ties go to the faster one,
        # as keep_data's do); garbage becomes the default. Idempotent, version-independent, and runs
        # before _validate_config, whose `choices` rule would otherwise reset -1.0 to 1 s. A missing
        # key is left for validation to fill.
        if "update_rate" in migrated:
            old_rate = migrated["update_rate"]
            new_rate = snap_update_rate(old_rate)
            if type(old_rate) is not float or old_rate != new_rate:   # NaN != NaN: rewritten too
                migrated["update_rate"] = new_rate
                self.logger.info("Migrated update_rate %r -> %s s (the update-rate presets)",
                                 old_rate, new_rate)
                changes_made = True

        # hardware_label_style (2.2): the old three-way style mixed shape and colour. It is now a shape
        # ("icons" | "text") plus hardware_label_color ("brand" | "match_text" | "custom"):
        #   icons_monochrome -> icons + match_text. The same look on a dark taskbar (white text there),
        #                       and no longer invisible on a light one.
        #   icons_colored    -> icons + brand   } both painted the fixed blue/red, which meant nothing;
        #   text             -> text  + brand   } Brand gives the colour a meaning and falls back to
        #                                         exactly that blue/red when the vendor is unknown.
        # The implied colour applies ONLY when hardware_label_color is missing. Its presence means this
        # build wrote it - the user's real choice - and the old style beside it is a rollback artefact:
        # 2.1.x / 2.2 beta.2 reset the unknown "icons" to their default icons_monochrome but keep the
        # unknown colour keys, so icons+brand comes back as icons_monochrome+brand and must stay brand.
        # Idempotent: the new values are not in the map. Runs before _validate_config, whose `choices`
        # rule would otherwise reset the old values to the default.
        legacy_style = migrated.get("hardware_label_style")
        legacy_map = {
            "icons_colored": ("icons", "brand"),
            "icons_monochrome": ("icons", "match_text"),
            "text": ("text", "brand"),
        }
        if isinstance(legacy_style, str) and legacy_style in legacy_map and (
                legacy_style != "text" or "hardware_label_color" not in migrated):
            new_style, implied_color = legacy_map[legacy_style]
            migrated["hardware_label_style"] = new_style
            if "hardware_label_color" not in migrated:
                migrated["hardware_label_color"] = implied_color
            self.logger.info("Migrated hardware_label_style %r -> %r + hardware_label_color %r",
                             legacy_style, new_style, migrated["hardware_label_color"])
            changes_made = True

        # hardware_label_color (2.3): the default became "brand_soft" (Soft) for NEW installs only. A
        # config file without the key belongs to an existing user, whose widget showed what a missing key
        # meant before 2.3 - "brand", now named Vivid - so it is filled with "brand", never the new
        # default: nobody's widget changes without them choosing it. Every save since 2.2 writes the key
        # (_write_atomic writes each schema key), so in practice this is a pre-2.2 file with no
        # hardware_label_style either (the block above fills it from a legacy style) or a hand-edited
        # one. A brand-new install never gets here: load() builds it from DEFAULT_CONFIG instead
        # (reset_to_defaults). Idempotent; runs before _validate_config, which would fill the default.
        if "hardware_label_color" not in migrated:
            migrated["hardware_label_color"] = "brand"
            self.logger.info("Config has no hardware_label_color: keeping the pre-2.3 look ('brand', Vivid)")
            changes_made = True

        if self._migrate_color_scheme(migrated):
            changes_made = True

        # Pre-release 2.2 rc.2 builds stored the default font as its optical size ("Segoe UI Variable
        # Text"), a name Qt can't resolve (2.1.7 after a rollback drew Tahoma). Read it as the family, at
        # any version: no build ever offered the optical size as a choice, so it is never a user's pick.
        for key in ("font_family", "arrow_font_family"):
            value = migrated.get(key)
            renamed = constants.fonts.FAMILY_RENAMES.get(value) if isinstance(value, str) else None
            if renamed:
                migrated[key] = renamed
                changes_made = True
                self.logger.info("Migrated %s %r -> %r", key, value, renamed)

        # 1.4 (legibility "L"): once, for a file written before it - never re-run on a 1.4 file, where an
        # old factory value (say a dark High of #00FF00) is the user's deliberate pick by then.
        if version_parses and not loaded_is_newer and self._version_less_than(str(loaded_version), "1.4"):
            if self._migrate_to_1_4(migrated):
                changes_made = True

        # 1.5 (#332): once, for a file written before it - the white/white text pair a 2.2 prerelease
        # seeded from 2.1.7's stuck "fixed" factory white. On a 1.5 file a white/white pair is a choice.
        if version_parses and not loaded_is_newer and self._version_less_than(str(loaded_version), "1.5"):
            if self._migrate_to_1_5(migrated):
                changes_made = True

        # Version-based migrations (applied if loaded_version < target version)
        # Example structure for future versions:
        # if self._version_less_than(loaded_version, "2.0"):
        #     migrated = self._migrate_to_v2_0(migrated)
        #     changes_made = True
        
        # Update config_version to current - but NEVER stamp it DOWNWARD or over an
        # unparseable value (v2.1.5 items 4a/4b, see docstring).
        if version_parses and not loaded_is_newer:
            if migrated.get("config_version") != current_version:
                migrated["config_version"] = current_version
                if not changes_made:
                    self.logger.info(f"Updated config_version from {loaded_version} to {current_version}")
                else:
                    self.logger.info(f"Updated config_version from {loaded_version} to {current_version} (with other migrations)")
                changes_made = True
        elif loaded_is_newer:
            self.logger.info(
                "Config version %s is newer than this build's schema %s (rollback?): leaving it untouched.",
                loaded_version, current_version,
            )

        if changes_made and loaded_version != current_version:
            self.logger.info(f"Config migration completed. User should be notified of any breaking changes.")

        return migrated
    
    def _migrate_color_scheme(self, migrated: Dict[str, Any]) -> bool:
        """
        Schema 1.3 (2.2 rc.2): seed each themed colour's `<stem>_dark` / `<stem>_light` pair from the
        pre-1.3 single key, in place. Returns True when it wrote anything.

        Gated per stem on the pair being absent - not on the version - so it is idempotent, and a file
        that went rc.2 -> rollback -> rc.2 keeps the pair this build wrote (the older build preserved it
        as unknown keys). A stem with no legacy value is left for validation to fill with defaults.
        - Text: `color_is_automatic` decides, never the stored hex. An automatic user on a light taskbar
          has #000000 on disk (the old startup sync wrote it), and copying that would make the dark text
          black. Automatic (or missing - the old default; or not a bool, which old validation also
          reset to True) -> the white / black defaults. Fixed -> that colour on both taskbars, exactly
          today's look (#332: a fixed #151618 stays #151618 until the user changes one). Except a fixed
          #FFFFFF or #000000, which takes the white / near-black defaults (see _migrate_to_1_5).
        - High / Low / both arrows: a custom colour is copied to both taskbars, so nobody's widget
          changes (#168). The FACTORY value, which nobody chose, becomes the theme defaults instead: the
          same on a dark taskbar, and readable on a light one (the white down arrow was invisible there).
        - The legacy keys are left in the file, inert, so a rollback to rc.1 / 2.1.x reads the colours it
          had. Edits made from here on do not carry back; that is accepted.
        """
        d = constants.config.defaults
        wrote = False
        for stem in d.THEMED_COLOR_STEMS:
            dark_key, light_key = f"{stem}_dark", f"{stem}_light"
            if dark_key in migrated or light_key in migrated:
                continue
            if stem == "default_color":
                if "default_color" not in migrated and "color_is_automatic" not in migrated:
                    continue
                if migrated.get("color_is_automatic", True) is not False:
                    seeded = d.THEMED_COLOR_DEFAULTS[stem]
                elif self._is_hex(migrated.get("default_color")):
                    if self._is_stuck_theme_text(migrated["default_color"]):
                        # #332: 2.1.7 turned the flag off for good the moment the colour picker was
                        # confirmed, so a fixed white (the factory value) or black (what the old theme
                        # sync wrote on a light taskbar) was the theme's, not a choice - copied to both
                        # halves it painted white on a light bar or black on a dark one forever. It takes
                        # the theme defaults instead.
                        seeded = d.THEMED_COLOR_DEFAULTS[stem]
                    else:
                        seeded = (migrated["default_color"],) * 2
                else:
                    continue
            elif stem in d.LEGACY_COLOR_KEYS:
                old = migrated.get(stem)
                if not self._is_hex(old):
                    continue
                # The pre-1.3 factory value - pinned, not today's dark default (High's moved in 1.4).
                if old.upper() == d.LEGACY_COLOR_FACTORY[stem].upper():
                    seeded = d.THEMED_COLOR_DEFAULTS[stem]
                else:
                    seeded = (old, old)
            else:
                continue   # new in 1.3 (Medium, graph colours): validation fills the defaults
            migrated[dark_key], migrated[light_key] = seeded
            wrote = True
            self.logger.info("Migrated %s -> %s=%s, %s=%s", stem, dark_key, seeded[0], light_key, seeded[1])
        return wrote

    def _migrate_to_1_4(self, migrated: Dict[str, Any]) -> bool:
        """
        Schema 1.4 (2.2 rc.2, the legibility package "L"): move values still on an OLD factory default to
        the new one, in place. Returns True when it wrote anything. The caller runs it once, for a file
        older than 1.4.

        - The dark High band colour, exactly #00FF00 (case-insensitive) -> #8CF2C3. Any other value is the
          user's and stays. (A 2.1.x file reaches here already seeded by _migrate_color_scheme, which maps
          its factory #00FF00 straight to the new pair; this covers a 1.3 file.)
        - The font and the arrow font, exactly "Segoe UI" -> "Segoe UI Variable" (7a; drawn at its Text
          optical size).
        - The separate arrow font, on at exactly the old default (Segoe UI, 10 pt, DemiBold) -> off, so
          the arrows follow the text font (7b). A changed arrow font keeps the option on.
        Medium and the light colours were new in 1.3 (never shipped), so they need no step.
        """
        d = constants.config.defaults
        wrote = False
        for key, (old, new) in d.MIGRATE_1_4_DEFAULTS.items():
            value = migrated.get(key)
            if isinstance(value, str) and value.strip().lower() == old.lower():
                migrated[key] = new
                wrote = True
                self.logger.info("Migrated %s %r -> %r (the old default; 1.4)", key, value, new)
        family, size, weight = d.LEGACY_ARROW_FONT
        arrow_family = migrated.get("arrow_font_family")
        if (migrated.get("use_separate_arrow_font") is True
                and isinstance(arrow_family, str)
                and arrow_family.strip().lower() in (family.lower(), d.DEFAULT_ARROW_FONT_FAMILY.lower())
                and migrated.get("arrow_font_size", size) == size
                and migrated.get("arrow_font_weight", weight) == weight):
            migrated["use_separate_arrow_font"] = False
            wrote = True
            self.logger.info("Migrated use_separate_arrow_font -> False (the old default arrow font; 1.4)")
        return wrote

    def _migrate_to_1_5(self, migrated: Dict[str, Any]) -> bool:
        """
        Schema 1.5 (2.2 rc.4, #332): repair the text pair a 2.2 prerelease seeded from 2.1.7's stuck flag,
        in place. Returns True when it wrote anything. The caller runs it once, for a file older than 1.5.

        2.1.7 set `color_is_automatic` to False for good the moment the colour picker was confirmed - even
        on the factory white, or on the #000000 its theme sync had written on a light taskbar - and the
        1.3 seeding copied a fixed colour to both taskbars: white text on a light bar, or black on a dark
        one, forever. _migrate_color_scheme now seeds those as the theme defaults; this covers a file that
        already went through the old seeding (rc.2 / rc.3, schema 1.4).
        Only when BOTH halves are present and the SAME stuck colour (white/white or black/black) AND the
        legacy flag is still in the file and False - the old seeding's signature (the legacy keys ride
        through every save, inert). Both halves then take the factory pair, as a fresh seeding would. A
        half that is missing or not a colour is not that signature: the file is left to validation. A
        user who set such a pair on 2.2 without ever having the 2.1.x flag is left alone. Nothing else is
        touched.
        """
        d = constants.config.defaults
        dark, light = migrated.get("default_color_dark"), migrated.get("default_color_light")
        if migrated.get("color_is_automatic") is not False or not self._is_stuck_theme_text(dark):
            return False
        if self._normalized_hex(dark) != self._normalized_hex(light):
            return False
        pair = d.THEMED_COLOR_DEFAULTS["default_color"]
        if (dark, light) == pair:
            return False
        migrated["default_color_dark"], migrated["default_color_light"] = pair
        self.logger.info("Migrated default_color_dark/_light %r/%r -> %r/%r (2.1.7's stuck fixed colour; "
                         "#332, 1.5)", dark, light, *pair)
        return True

    @staticmethod
    def _normalized_hex(value: Any) -> Optional[str]:
        """'#RRGGBB' upper-case for a #RGB / #RRGGBB string (surrounding whitespace allowed), else None."""
        if not isinstance(value, str):
            return None
        v = value.strip()
        if re.fullmatch(r"#[0-9a-fA-F]{3}", v):
            v = "#" + "".join(c * 2 for c in v[1:])
        return v.upper() if re.fullmatch(r"#[0-9a-fA-F]{6}", v) else None

    @classmethod
    def _is_stuck_theme_text(cls, value: Any) -> bool:
        """A 2.1.7 'fixed' text colour that was really the theme's (#332): the factory white or black."""
        c = constants.color
        return cls._normalized_hex(value) in (c.WHITE.upper(), c.BLACK.upper())

    @staticmethod
    def _is_hex(value: Any) -> bool:
        return isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) is not None

    def _version_less_than(self, version_a: str, version_b: str) -> bool:
        """
        Compare two semantic versions. Returns True if version_a < version_b.
        
        Args:
            version_a: Version string (e.g., "1.0", "2.1")
            version_b: Version string to compare against
        
        Returns:
            True if version_a < version_b, False otherwise
        
        Raises:
            ConfigError: If either version string is invalid or malformed.
                Prevents silent failures that could skip critical migrations.
        
        Examples:
            _version_less_than("1.0", "2.0") → True
            _version_less_than("2.0", "1.0") → False
            _version_less_than("invalid", "1.0") → raises ConfigError
        """
        try:
            parts_a = tuple(map(int, version_a.split(".")))
            parts_b = tuple(map(int, version_b.split(".")))
            return parts_a < parts_b
        except (ValueError, AttributeError) as e:
            error_msg = f"Invalid version format: version_a={version_a}, version_b={version_b}"
            self.logger.error(error_msg)
            raise ConfigError(error_msg) from e


    @classmethod
    def get_log_file_path(cls) -> Path:
        """Returns the absolute path to the log file."""
        return cls.BASE_DIR / constants.logs.LOG_FILENAME


    @classmethod
    def setup_logging(cls, log_level: str = 'INFO') -> None:
        """
        Initializes logging with handlers for both a file and the console.
        """
        try:
            cls.ensure_directories()
            # Use the root logger to catch all logs in the process (including netspeedtray and NetSpeedTray)
            logger = logging.getLogger()
            # Set the root logger level to the most verbose level we will use.
            logger.setLevel(logging.DEBUG)
            logger.handlers.clear()

            # Create and configure the rotating file handler
            file_handler = logging.handlers.RotatingFileHandler(
                cls.get_log_file_path(),
                maxBytes=constants.logs.MAX_LOG_SIZE,
                backupCount=constants.logs.LOG_BACKUP_COUNT,
                encoding='utf-8'
            )
            file_handler.setLevel(constants.logs.FILE_LOG_LEVEL)

            file_formatter = ObfuscatingFormatter(
                constants.logs.LOG_FORMAT,
                datefmt=constants.logs.LOG_DATE_FORMAT
            )
            file_handler.setFormatter(file_formatter)
            logger.addHandler(file_handler)

            # Create and configure the console handler. Uses ObfuscatingFormatter
            # too so dev-mode console output never leaks paths/IPs accidentally
            # pasted into bug reports or screenshots.
            console_handler = logging.StreamHandler()
            console_handler.setLevel(constants.logs.CONSOLE_LOG_LEVEL)
            console_formatter = ObfuscatingFormatter('%(name)s - %(levelname)s - %(message)s')
            console_handler.setFormatter(console_formatter)
            logger.addHandler(console_handler)

            logger.debug("Logging initialized successfully.")
        except Exception as e:
            logging.basicConfig(level=logging.ERROR)
            logging.error("Failed to initialize file logging, falling back to basic console: %s", e)


    @classmethod
    def ensure_directories(cls) -> None:
        """Creates necessary application directories if they don't exist."""
        try:
            cls.BASE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ConfigError(f"Failed to create application directory at {cls.BASE_DIR}: {e}") from e


    def _validate_value(self, key: str, value: Any, rules: Dict[str, Any]) -> Any:
        """
        Validates a single value against its schema rules.
        Returns the valid value (sanitized/coerced) or the default if invalid.
        """
        default = rules["default"]
        
        # 1. Type Check
        expected_type = rules.get("type")
        if expected_type:
            # Handle Optional types (e.g. (int, type(None)))
            if not isinstance(value, expected_type):
                # Special case: float to int conversion if safe?
                # For now, strict type check as per schema.
                self.logger.warning(f"Invalid type for {key}: expected {expected_type}, got {type(value)}. Resetting to default.")
                return default

        # If value is None and allowed (via type), return it early unless default is not None?
        # If type allows None, and value is None, it is valid. 
        # Check specific constraints only if value is not None.
        if value is None:
            return value

        # 2. Choice Check
        choices = rules.get("choices")
        if choices:
            # Case-insensitive string match if applicable
            if isinstance(value, str) and isinstance(choices[0], str):
                 norm_value = value.lower()
                 # Find matching choice
                 for choice in choices:
                     if choice and choice.lower() == norm_value:
                         return choice
                 # If None is a valid choice
                 if None in choices and value is None: 
                     return None
                 
                 self.logger.warning(constants.config.messages.INVALID_CHOICE.format(key=key, value=value, default=default, choices=choices))
                 return default
            elif value not in choices:
                 self.logger.warning(constants.config.messages.INVALID_CHOICE.format(key=key, value=value, default=default, choices=choices))
                 return default

        # 3. Range Check (Min/Max)
        if isinstance(value, (int, float)):
            min_v = rules.get("min")
            max_v = rules.get("max")
            if min_v is not None and value < min_v:
                self.logger.warning(f"{key} {value} is below minimum {min_v}. Resetting to default.")
                return default # Or clamp? Previous logic reset to default or clamped? 
                               # _validate_numeric previously reset to default if out of range.
            if max_v is not None and value > max_v:
                self.logger.warning(f"{key} {value} is above maximum {max_v}. Resetting to default.")
                return default

        # 4. Regex Check
        regex = rules.get("regex")
        if regex and isinstance(value, str):
            if not re.fullmatch(regex, value):
                self.logger.warning(f"Invalid format for {key} ('{value}'). Resetting to default.")
                return default
        
        # 5a. List Item Choices: keep only known items (first occurrence wins), dropping the rest one
        # by one - unlike the whole-list reset below, a stray entry never costs the user their list.
        item_choices = rules.get("item_choices")
        if item_choices is not None and isinstance(value, list):
            kept = []
            for item in value:
                if isinstance(item, str) and item in item_choices and item not in kept:
                    kept.append(item)
            if len(kept) != len(value):
                self.logger.warning(f"Dropped unknown or duplicate items from {key}: kept {kept}.")
            value = kept

        # 5b. List Item Type Check
        item_type = rules.get("item_type")
        if item_type and isinstance(value, list):
            if not all(isinstance(i, item_type) for i in value):
                self.logger.warning(f"Invalid list items for {key}. Resetting to default.")
                return default

        # 6. Coercion (e.g. graph_opacity: a float on disk is stored as the int the UI expects)
        if rules.get("coerce") is int and isinstance(value, float):
            value = int(round(value))

        return value

    def _validate_config(self, loaded_config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validates the configuration using the central VALIDATION_SCHEMA.
        """
        validated = {}
        schema = constants.config.defaults.VALIDATION_SCHEMA
        
        # Iterate over schema to ensure all expected keys are present and valid
        for key, rules in schema.items():
            loaded_value = loaded_config.get(key)
            
            # Use default if key missing
            if key not in loaded_config:
                validated[key] = rules["default"]
                continue
                
            validated[key] = self._validate_value(key, loaded_value, rules)

        # Handle specific cross-field logic (Business Rules)
        # Rule: high_speed_threshold must be strictly greater than low_speed_threshold.
        # Per-field schema validation already enforces each field's range, so we only
        # need to check the invariant between them. If invalid (swapped, equal, or
        # non-numeric), reset both to defaults so color coding works on every load.
        try:
            low = validated.get("low_speed_threshold")
            high = validated.get("high_speed_threshold")
            low_f = float(low) if low is not None else None
            high_f = float(high) if high is not None else None
            if low_f is None or high_f is None or not (low_f < high_f):
                self.logger.warning(
                    "Invalid speed thresholds (high=%s, low=%s): resetting both to defaults.",
                    high, low,
                )
                validated["high_speed_threshold"] = constants.config.defaults.DEFAULT_HIGH_SPEED_THRESHOLD
                validated["low_speed_threshold"] = constants.config.defaults.DEFAULT_LOW_SPEED_THRESHOLD
        except (TypeError, ValueError) as exc:
            self.logger.warning("Failed to evaluate threshold pair: %s. Resetting to defaults.", exc)
            validated["high_speed_threshold"] = constants.config.defaults.DEFAULT_HIGH_SPEED_THRESHOLD
            validated["low_speed_threshold"] = constants.config.defaults.DEFAULT_LOW_SPEED_THRESHOLD

        # Rule (#9): the optional Medium threshold is 0 (Off) or strictly between Low and High. Checked
        # after the pair above settled; a misplaced Medium is reset ALONE, so a bad Medium entry never
        # costs the user their High / Low. (The Settings spinboxes don't enforce the order, like High /
        # Low's; the renderer ignores a misplaced Medium until this corrects it on the next load.)
        try:
            medium = float(validated.get("medium_speed_threshold") or 0.0)
            low_f = float(validated["low_speed_threshold"])
            high_f = float(validated["high_speed_threshold"])
            if medium != 0.0 and not (low_f < medium < high_f):
                self.logger.warning(
                    "Medium speed threshold %s is not between low %s and high %s: turning it off.",
                    medium, low_f, high_f)
                validated["medium_speed_threshold"] = constants.config.defaults.DEFAULT_MEDIUM_SPEED_THRESHOLD
        except (TypeError, ValueError, KeyError):
            validated["medium_speed_threshold"] = constants.config.defaults.DEFAULT_MEDIUM_SPEED_THRESHOLD

        # Preserve unknown keys VERBATIM (v2.1.5 item 4c). They are usually settings
        # written by a NEWER build; a rollback must not strip them from disk. They
        # ride through save() too: save() drops None values and compares against
        # `_last_config` for its no-op shortcut, and both sides of that comparison
        # carry the same preserved keys, so the shortcut still fires.
        extra_keys = set(loaded_config.keys()) - set(schema.keys())
        # The pre-1.3 colour keys are expected here (kept inert for a rollback): not worth a warning.
        unknown = extra_keys - set(constants.config.defaults.LEGACY_COLOR_KEYS)
        if unknown:
            self.logger.warning(
                "Preserving unknown config fields (written by a newer version?): %s",
                ", ".join(sorted(unknown)),
            )
        if extra_keys:
            for key in extra_keys:
                validated[key] = loaded_config[key]

        return validated


    # `config.json.bak.v<version>` backups: keep filesystem-safe characters only,
    # and cap the suffix length so a corrupted version string cannot produce an
    # unusable filename.
    _BACKUP_VERSION_SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
    _BACKUP_VERSION_MAX_LEN = 32

    def _backup_config_if_version_differs(self, config: Dict[str, Any], *,
                                          same_version: bool = False) -> bool:
        """
        Copy the on-disk config to `<name>.bak.v<loaded_version>` when the loaded
        config_version differs from the current schema version (v2.1.5 item 4).

        The FIRST copy per source version is kept and later loads leave it untouched (review
        C2): a rolled-back build re-loads a differing version on every launch, and by launch 2
        the on-disk config is already the old-schema-mangled one - the pristine copy is the
        whole point of the backup.

        `same_version=True` is for a field-level migration of a file already at this schema
        (e.g. a 2.2 beta's `taskbar_height`): it is about to be rewritten too, so it gets its own
        `<name>.bak.v<version>.fields` copy - a separate name, so it can never stand in for the
        `.bak.v<version>` a later schema bump must take of the file as it is then. Like every
        backup here, `.fields` keeps the FIRST copy ever made. A LATER field migration of the same
        version is about to rewrite a file that copy no longer matches, so it also snapshots the
        file as it is now, to `.fields.<YYYYmmdd_HHMMSS>[_n]`, keeping the newest
        FIELD_MIGRATION_SNAPSHOTS_KEPT of those (rc.2 D3; see _snapshot_before_field_migration).

        Returns True when a backup exists afterwards - none was needed, one was already there,
        or it was just copied - and False when it could not be made. A failure never blocks
        loading; it only stops load() from writing the migration over the original.
        """
        loaded_version = str(config.get("config_version", "1.0"))
        if loaded_version == constants.config.defaults.CONFIG_SCHEMA_VERSION and not same_version:
            return True
        safe_version = self._BACKUP_VERSION_SAFE_CHARS.sub("_", loaded_version)
        safe_version = safe_version[: self._BACKUP_VERSION_MAX_LEN] or "unknown"
        suffix = ".fields" if same_version else ""
        backup_path = self.config_path.with_name(
            f"{self.config_path.name}.bak.v{safe_version}{suffix}")
        try:
            if backup_path.exists():
                self.logger.debug("Config backup %s already exists; keeping the pristine copy.",
                                  backup_path.name)
                if same_version:
                    return self._snapshot_before_field_migration(backup_path)
                return True
            shutil.copy2(self.config_path, backup_path)
            self.logger.info(
                "Backed up config written by schema version %s to %s before migrating.",
                loaded_version, backup_path.name,
            )
            return True
        except Exception:
            if not self._backup_failure_logged:
                self._backup_failure_logged = True
                self.logger.exception("Failed to back up config before migration; running on the "
                                      "migrated settings in memory without saving them over the "
                                      "original.")
            return False

    def _snapshot_before_field_migration(self, pristine: Path) -> bool:
        """
        Copy the on-disk config to `<pristine>.<YYYYmmdd_HHMMSS>[_n]` before a repeat same-version
        field migration rewrites it, then prune to the newest FIELD_MIGRATION_SNAPSHOTS_KEPT.

        Why a rolling set and not one more fixed name: the pristine `.fields` must never move (it is
        the oldest state we hold), and a single "previous" slot would be overwritten by the very
        migration it is meant to undo if that one is retried. Timestamped names sort by age, never
        collide, and the cap bounds the disk use. The snapshot is taken before pruning, so a failed
        prune can only leave one extra copy - never fewer than promised. Returns False only when the
        snapshot itself could not be made (load() then does not write the migration).
        """
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = pristine.with_name(f"{pristine.name}.{stamp}")
        n = 1
        while target.exists():
            target = pristine.with_name(f"{pristine.name}.{stamp}_{n}")
            n += 1
        try:
            shutil.copy2(self.config_path, target)
            self.logger.info("Snapshotted config to %s before a repeat field migration.", target.name)
        except Exception:
            if not self._backup_failure_logged:
                self._backup_failure_logged = True
                self.logger.exception("Failed to snapshot config before a field migration; running "
                                      "on the migrated settings in memory without saving them.")
            return False
        try:
            stamp_re = re.compile(re.escape(pristine.name) + r"\.(\d{8}_\d{6})(?:_(\d+))?$")
            snapshots = []
            for p in pristine.parent.iterdir():
                m = stamp_re.match(p.name)
                if m:   # age order: the zero-padded stamp, then the same-second counter
                    snapshots.append(((m.group(1), int(m.group(2) or 0)), p))
            snapshots.sort()
            # Name order is age order only while the clock moves forward: with the clock set back, the
            # snapshot just taken sorts OLDEST and would be pruned first (review L2). It is the one copy
            # of the state this migration overwrites - never prune it; drop the oldest others instead.
            others = [p for _, p in snapshots if p != target]
            keep_others = max(0, constants.config.defaults.FIELD_MIGRATION_SNAPSHOTS_KEPT - 1)
            for old in others[:max(0, len(others) - keep_others)]:
                old.unlink()
        except OSError as e:
            self.logger.debug("Could not prune old field-migration snapshots: %s", e)
        return True

    def load(self) -> Dict[str, Any]:
        """Loads and validates the configuration from the file."""
        if not self.config_path.exists():
            self.logger.info("Configuration file not found. Creating with default settings.")
            return self.reset_to_defaults()
        try:
            # utf-8-sig: older Notepad saves UTF-8 with a BOM, which plain utf-8 + json.load
            # rejects - a hand-edited config would be set aside as corrupt and every setting lost.
            # Saves still write plain UTF-8 (_write_atomic), so the BOM goes on the next save.
            with self.config_path.open("r", encoding="utf-8-sig") as f:
                config = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            # RecursionError: JSON nested thousands deep parses past the stack limit - still not a
            # usable config, so it is set aside as .corrupt like any other unparseable file.
            config = None   # not JSON, or not UTF-8 text: handled with the non-object case below
        except PermissionError as e:
            # The file exists but its ACL denies us read (#307/#308: a config left writable only
            # elevated). Raising here made startup show a fatal "must close" dialog. Start on
            # defaults instead, and move the file aside rather than overwrite it - the folder
            # allows the rename, and the user's settings survive for whoever CAN read them.
            self.logger.error("Configuration file is not readable (%s). Moving it aside and "
                              "starting with default settings.", e)
            return self._set_aside_and_use_defaults(".unreadable")
        except OSError as e:
            msg = f"OS error reading config file {self.config_path}: {e}"
            self.logger.critical(msg)
            raise ConfigError(msg) from e

        if not isinstance(config, dict):
            # Invalid JSON, invalid UTF-8, or valid JSON that is not an object (`[]`, `null`, a
            # number): none of it is a config, and the migration below needs a dict.
            self.logger.error("Configuration file is corrupt. Backing it up and using defaults.")
            return self._set_aside_and_use_defaults(".corrupt")

        # Keep a pristine pre-migration copy whenever the file on disk was written
        # by a DIFFERENT schema version (older, newer after a rollback, or
        # unparseable). This is the only config backup that exists anywhere.
        backed_up = self._backup_config_if_version_differs(config)

        migrated_config = self._migrate_config(config)
        validated_config = self._validate_config(migrated_config)
        self._last_config = validated_config.copy()
        self._persist_migration(config, migrated_config, validated_config, backed_up)
        return validated_config

    def _set_aside_and_use_defaults(self, suffix: str) -> Dict[str, Any]:
        """
        Preserve a config load() cannot use as `<name><suffix>`, then start on factory defaults.

        The normal path moves it aside and writes fresh defaults. If the move fails (a locked
        file), the bytes are COPIED to that name instead and the defaults stay in memory: the
        widget builds its own ConfigManager and saves within seconds of startup, so leaving the
        only copy of the user's settings at the config path would let that save destroy it. If
        the copy fails too: a `.corrupt` file is protected by _write_atomic's guard, but an
        `.unreadable` one is NOT - the guard cannot read it, and the next save replaces it on
        purpose, because that replacement is what heals a deny-write ACL (#307).
        """
        aside = self.config_path.with_name(f"{self.config_path.name}{suffix}")
        try:
            os.replace(self.config_path, aside)
        except OSError:
            self.logger.exception("Failed to move the config file aside to %s; copying it there "
                                  "and using defaults in memory.", aside.name)
            try:
                shutil.copy2(self.config_path, aside)
            except OSError:
                if suffix == ".unreadable":
                    self.logger.exception("Failed to copy the config file to %s; the next save "
                                          "will replace it with these defaults (that replacement "
                                          "is what repairs its permissions).", aside.name)
                else:
                    self.logger.exception("Failed to copy the config file to %s; it will not be "
                                          "overwritten.", aside.name)
            return self._defaults_in_memory()
        return self.reset_to_defaults()

    def _persist_migration(self, original: Dict[str, Any], migrated: Dict[str, Any],
                           validated: Dict[str, Any], backed_up: bool) -> None:
        """
        Write a load-time migration back to disk, once.

        Without this the file kept its old schema until the user happened to change a setting
        (save() skips an unchanged config), so the migration - and its log lines - re-ran on every
        launch. Only written when a pre-migration backup exists (`backed_up` from load(); a
        same-version field migration takes its own `.fields` backup here): with no backup, the
        rewrite would leave the user no copy of what was on disk. Only a migration that ended on
        THIS build's schema version is persisted: a newer (rollback) or unparseable version is
        left exactly as its writer left it. Never raises - a failed backup or a read-only or
        locked file is logged once and the app runs on the in-memory config.
        """
        if migrated == original or self._migration_persist_failed:
            return
        if migrated.get("config_version") != constants.config.defaults.CONFIG_SCHEMA_VERSION:
            return
        if str(original.get("config_version", "1.0")) == constants.config.defaults.CONFIG_SCHEMA_VERSION:
            backed_up = self._backup_config_if_version_differs(original, same_version=True)
        if not backed_up:
            self._migration_persist_failed = True   # logged by the backup; no retry this session
            return
        try:
            self._write_atomic(validated)
            self.logger.info("Saved the migrated configuration (schema %s) to %s.",
                             constants.config.defaults.CONFIG_SCHEMA_VERSION, self.config_path.name)
        except ConfigError as e:
            self._migration_persist_failed = True
            self.logger.warning("Could not save the migrated configuration (%s); running on the "
                                "migrated settings in memory.", e)

    def _defaults_in_memory(self) -> Dict[str, Any]:
        """Factory defaults for this session WITHOUT writing them over the file on disk."""
        defaults = constants.config.defaults.DEFAULT_CONFIG.copy()
        self._last_config = defaults.copy()
        return defaults


    def save(self, config: Dict[str, Any]) -> None:
        """Atomically saves the provided configuration to the file."""
        validated_config = self._validate_config(config)
        
        # For SCHEMA-KNOWN keys, None means "use the default" and absence is equivalent - they
        # are filtered so defaults never pin themselves to disk. An UNKNOWN key (a newer build's,
        # preserved by item 4c) must ride through even when null: for a schema we do not know,
        # null and absent may mean different things (review L4).
        known_keys = set(constants.config.defaults.VALIDATION_SCHEMA)
        config_to_save = { key: value for key, value in validated_config.items()
                           if value is not None or key not in known_keys }
        last_config_to_compare = ({ k: v for k, v in self._last_config.items()
                                    if v is not None or k not in known_keys }
                                  if self._last_config else None)

        if last_config_to_compare == config_to_save:
            self.logger.debug("Skipping save, configuration is unchanged.")
            return

        self._write_atomic(validated_config)

    def _unpreserved_unusable_file(self) -> Optional[str]:
        """
        Why the file at the config path must not be overwritten, or None when it may be.

        A readable file that is not a JSON object and has no identical `.corrupt` copy beside it
        is the only copy of whatever the user had: load() could neither move nor copy it aside.
        Every ConfigManager checks this before writing, including ones that never loaded the file
        (the widget builds its own). A file we cannot READ is not refused: a deny-write ACL can
        block reads too, and replacing that file is exactly how a save heals it (#307).
        """
        try:
            with open(self.config_path, "rb") as f:
                raw = f.read()
        except OSError:
            return None
        try:
            if isinstance(json.loads(raw.decode("utf-8-sig")), dict):   # a BOM is fine, as in load()
                return None
        except (ValueError, RecursionError):      # JSONDecodeError, UnicodeDecodeError, absurd nesting
            pass
        try:
            if self.config_path.with_name(f"{self.config_path.name}.corrupt").read_bytes() == raw:
                return None
        except OSError:
            pass
        return "it is corrupt and no .corrupt copy of it exists"

    def _write_atomic(self, validated_config: Dict[str, Any]) -> None:
        """Write an already-validated config via temp file + os.replace. Raises ConfigError."""
        reason = self._unpreserved_unusable_file()
        if reason:
            msg = f"Refusing to overwrite {self.config_path}: {reason}."
            self.logger.error(msg)
            raise ConfigError(msg)
        known_keys = set(constants.config.defaults.VALIDATION_SCHEMA)
        config_to_save = { key: value for key, value in validated_config.items()
                           if value is not None or key not in known_keys }
        temp_path = None
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", delete=False, dir=self.config_path.parent, encoding="utf-8"
            ) as temp_f:
                temp_path = temp_f.name
                json.dump(config_to_save, temp_f, indent=4)
            # os.replace, NOT shutil.move (#307). On Windows shutil.move degrades to COPYING over an
            # existing destination, which needs write access to the file itself - so a config whose
            # ACL denies the user write failed every save. os.replace needs only the delete right
            # the folder grants, and the new file inherits the folder's ACL, healing that state.
            os.replace(temp_path, self.config_path)
            temp_path = None
            self._last_config = validated_config.copy()
            self.logger.debug("Configuration saved successfully to %s", self.config_path)
        except OSError as e:
            msg = f"Failed to save configuration to {self.config_path}: {e}"
            self.logger.error(msg)
            raise ConfigError(msg) from e
        finally:
            if temp_path is not None:   # a failed save used to leave a tmpXXXX file behind every time
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass


    def reset_to_defaults(self) -> Dict[str, Any]:
        """Resets the configuration to factory defaults and saves it."""
        self.logger.info("Resetting configuration to default values.")
        defaults = constants.config.defaults.DEFAULT_CONFIG.copy()
        self.save(defaults)
        return defaults
