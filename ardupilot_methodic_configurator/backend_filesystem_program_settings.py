"""
Manages program settings at the filesystem level.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# from sys import exit as sys_exit
import os
from contextlib import suppress as contextlib_suppress
from dataclasses import dataclass
from glob import glob as glob_glob
from importlib.resources import files as importlib_files
from json import dump as json_dump
from json import load as json_load
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import warning as logging_warning
from ntpath import normcase as ntpath_normcase
from ntpath import normpath as ntpath_normpath
from os import makedirs as os_makedirs
from os import path as os_path
from pathlib import Path
from platform import system as platform_system
from posixpath import normpath as posixpath_normpath
from re import match as re_match
from threading import Lock
from typing import Any

from platformdirs import site_config_dir, user_config_dir

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_safe_file_io import safe_write
from ardupilot_methodic_configurator.data_model_recent_items_history_list import RecentItemsHistoryList

# Platform detection constant to avoid repeated system calls
IS_WINDOWS = platform_system() == "Windows"
WINDOWS_RESERVED_FILENAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


@dataclass(frozen=True)
class UsagePopupWindowDefinition:
    """Definition for a registered UsagePopupWindow."""

    description: str


USAGE_POPUP_WINDOWS: dict[str, UsagePopupWindowDefinition] = {
    # Element insertion order determines the order in which they appear in the settings and About dialogs
    "workflow_explanation": UsagePopupWindowDefinition(
        description=_("General AMC workflow"),
    ),
    "component_editor": UsagePopupWindowDefinition(
        description=_("Component editor window introduction"),
    ),
    "component_editor_validation": UsagePopupWindowDefinition(
        description=_("Component editor window data validation"),
    ),
    "parameter_editor": UsagePopupWindowDefinition(
        description=_("Parameter file editor and uploader window"),
    ),
    "bitmask_parameter_editor": UsagePopupWindowDefinition(
        description=_("Bitmask parameter editor usage window"),
    ),
    "only_changed_get_uploaded": UsagePopupWindowDefinition(
        description=_("Only changed parameters get upload explanation"),
    ),
    "log_availability_report": UsagePopupWindowDefinition(
        description=_("Log availability report explanation"),
    ),
}


def _is_windows_absolute_path(path: str) -> bool:
    r"""Return True if path looks like a Windows absolute path (e.g. C:\ or C:/)."""
    return bool(re_match(r"^[A-Za-z]:[/\\]", path))


def normalize_path(path: str) -> str:
    """Normalize path with platform-appropriate separators for storage."""
    if IS_WINDOWS:
        if _is_windows_absolute_path(path):
            # Already a Windows absolute path with drive letter - just normalize separators
            return ntpath_normpath(path)
        # Relative or Unix-style path on Windows - use abspath to get the full path with drive
        return os_path.normpath(os_path.abspath(path))
    if _is_windows_absolute_path(path):
        # On non-Windows, don't call abspath on a Windows absolute path (would prepend the CWD)
        return posixpath_normpath(path.replace("\\", "/"))
    return os_path.normpath(os_path.abspath(path))


def normalize_for_comparison(path: str) -> str:
    """Normalize path for comparison (case-insensitive on Windows, case-sensitive on Unix)."""
    if IS_WINDOWS:
        if _is_windows_absolute_path(path):
            return ntpath_normcase(ntpath_normpath(path))
        return os_path.normcase(os_path.normpath(os_path.abspath(path)))
    if _is_windows_absolute_path(path):
        return posixpath_normpath(path.replace("\\", "/"))
    normalized = os_path.normpath(os_path.abspath(path))
    return os_path.normcase(normalized)


def validate_connection_string(connection_string: str) -> None:
    """
    Validate a connection string.

    Args:
        connection_string: Connection string to validate

    Raises:
        ValueError: If connection string is invalid

    """
    stripped_connection_string = connection_string.strip()
    if not stripped_connection_string:
        msg = _("Connection string cannot be empty or whitespace-only")
        raise ValueError(msg)

    if len(stripped_connection_string) > 200:
        msg = _(
            "Connection string is too long (%(length)d chars), maximum is 200",
        ) % {"length": len(stripped_connection_string)}
        raise ValueError(msg)


class ProgramSettings:  # pylint: disable=too-many-public-methods
    """
    A class responsible for managing various settings related to the ArduPilot Methodic Configurator.

    This includes handling paths for icons, logos, and directories for storing vehicle configurations,
    templates, and user preferences. It also manages the creation of new vehicle directories and
    validation of directory names according to specific rules.
    """

    MAX_RECENT_DIRS = 10  # Maximum number of recent vehicle directories to store
    MAX_CONNECTION_HISTORY = 10  # Maximum number of connection strings to store
    # Serialize complete read-modify-write operations across the GUI and reconnect worker.
    _settings_lock = Lock()

    def __init__(self) -> None:
        pass

    @classmethod
    def _get_settings_defaults(cls) -> dict[str, int | bool | str | float | dict | list]:
        """
        Get the default settings dictionary with dynamically computed paths.

        Returns:
            dict: Default settings with all paths properly computed

        """
        # Define default settings directly - no need for deep copying
        settings_directory = cls._user_config_dir()

        return {
            "Format version": 2,  # Version 2: introduced recent_vehicle_history replacing vehicle_dir
            "display_usage_popup": dict.fromkeys(USAGE_POPUP_WINDOWS, True),
            "connection_history": [],
            "last_successful_connection": {},
            "recent_vehicle_history": [],
            "directory_selection": {
                "template_dir": os_path.join(cls.get_templates_base_dir(), "ArduCopter", "empty_4.6.x"),
                "new_base_dir": os_path.join(settings_directory, "vehicles"),
            },
            "auto_open_doc_in_browser": True,
            "annotate_docs_into_param_files": False,
            "plotjuggler": {
                "shade_flight_modes": True,  # shade PlotJuggler plots by flight mode when the log has MODE messages
            },
            "mcp_server_enabled": False,
            "mcp_server_port": 8735,
            "mcp_navigation_timeout_s": 600,
            "mcp_max_log_size_bytes": 2 * 1024**3,
            "mcp_allowed_log_dirs": [],
            "mcp_confirmations": dict.fromkeys(
                (
                    "delete_parameter",
                    "out_of_range",
                    "component_edit",
                    "ftp_upload",
                    "ftp_delete",
                    "ftp_rename",
                    "ftp_mkdir",
                    "overwrite",
                ),
                True,
            )
            | dict.fromkeys(("live_read", "log_analysis", "value_edit", "reason_edit", "flag_edit", "add_parameter"), False),
            "gui_complexity": "simple",  # simple or normal
            # Motor test settings
            "motor_test": {
                "duration": 2,  # Default test duration in seconds
                "throttle_pct": 10,  # Default throttle percentage (10%)
            },
        }

    @staticmethod
    def _recursive_merge_defaults(settings: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
        """
        Recursively merge default values into settings dictionary.

        This handles nested dictionaries properly and is much cleaner than manual checking.

        Args:
            settings: Existing settings dictionary
            defaults: Default values to merge in

        Returns:
            dict: Settings with all defaults applied

        """
        for key, default_value in defaults.items():
            if key not in settings:
                settings[key] = default_value
            elif isinstance(default_value, dict) and isinstance(settings[key], dict):
                # Recursively merge nested dictionaries
                settings[key] = ProgramSettings._recursive_merge_defaults(settings[key], default_value)
        return settings

    @staticmethod
    def _get_settings_as_dict() -> dict[str, Any]:
        settings_path = os_path.join(ProgramSettings._user_config_dir(), "settings.json")
        settings = ProgramSettings._load_settings_from_file(settings_path)
        # fallback to default values if settings are not defined in the json file
        return ProgramSettings._recursive_merge_defaults(settings, ProgramSettings._get_settings_defaults())

    @staticmethod
    def application_icon_filepath() -> str:
        """Get the application icon path, with fallback options."""
        try:
            package_path = importlib_files("ardupilot_methodic_configurator")
        except (ImportError, FileNotFoundError):
            # Fallback: try to find icon relative to the script
            package_path = Path(os_path.dirname(os_path.abspath(__file__)))

        icon_path = str(package_path / "images" / "ArduPilot_icon.png")
        if os_path.exists(icon_path):
            return icon_path
        # If no icon found, return empty string (GUI will handle the error)
        return ""

    @staticmethod
    def application_logo_filepath() -> str:
        package_path = importlib_files("ardupilot_methodic_configurator")
        return str(package_path / "images" / "ArduPilot_logo.png")

    @staticmethod
    def workflow_image_filepath() -> str:
        package_path = importlib_files("ardupilot_methodic_configurator")
        return str(package_path / "images" / "AMC_general_workflow.png")

    @staticmethod
    def what_gets_uploaded_image_filepath() -> str:
        package_path = importlib_files("ardupilot_methodic_configurator")
        return str(package_path / "images" / "what_gets_uploaded.png")

    @staticmethod
    def create_new_vehicle_dir(new_vehicle_dir: str) -> str:
        # Check if the new vehicle directory already exists
        if os_path.exists(new_vehicle_dir):
            return _("Directory already exists, choose a different one")
        try:
            # Create the new vehicle directory
            os_makedirs(new_vehicle_dir, exist_ok=True)
        except OSError as e:
            logging_error(_("Error creating new vehicle directory: %s"), e)
            return str(e)
        return ""

    @staticmethod
    def valid_directory_name(dir_name: str) -> bool:
        """
        Check if a vehicle directory name is a single safe path segment.

        This function is designed to validate a user-provided vehicle name, not an
        arbitrary path. Path separators and traversal segments are rejected so project
        creation always remains under the selected base directory. Dots within a name
        are allowed, but `.` and `..` are rejected as standalone traversal segments.
        On Windows, trailing dots and reserved device names are also rejected.

        Args:
          dir_name (str): The directory name to check.

        Returns:
          bool: True if the directory name matches the allowed pattern, False otherwise.

        """
        if not dir_name or dir_name != dir_name.strip() or dir_name in {".", ".."}:
            return False
        if "/" in dir_name or "\\" in dir_name:
            return False
        if IS_WINDOWS:
            if dir_name.endswith("."):
                return False
            if dir_name.split(".", maxsplit=1)[0].strip().upper() in WINDOWS_RESERVED_FILENAMES:
                return False
        # Embedded spaces are valid in a directory name. In particular,
        # .bin-log imports use the log filename stem as the new vehicle
        # directory name. Leading/trailing whitespace is rejected above,
        # because Windows normalizes it inconsistently.
        pattern = r"^[\w .-]+$"
        return re_match(pattern, dir_name) is not None

    @staticmethod
    def _user_config_dir() -> str:
        user_config_directory = user_config_dir(
            ".ardupilot_methodic_configurator", appauthor=False, roaming=True, ensure_exists=False
        )

        if not os_path.exists(user_config_directory):
            os_makedirs(user_config_directory, exist_ok=True)

        if not os_path.exists(user_config_directory):
            error_msg = _("The user configuration directory '{user_config_directory}' does not exist.")
            raise FileNotFoundError(error_msg.format(**locals()))
        if not os_path.isdir(user_config_directory):
            error_msg = _("The path '{user_config_directory}' is not a directory.")
            raise NotADirectoryError(error_msg.format(**locals()))

        return user_config_directory

    @staticmethod
    def _site_config_dir() -> str:
        site_config_directory = site_config_dir(
            ".ardupilot_methodic_configurator", appauthor=False, version=None, multipath=False, ensure_exists=False
        )

        if not os_path.exists(site_config_directory):
            with contextlib_suppress(OSError):
                os_makedirs(site_config_directory, exist_ok=True)

        if not os_path.exists(site_config_directory):
            error_msg = _("The site configuration directory '{site_config_directory}' does not exist.")
            raise FileNotFoundError(error_msg.format(**locals()))
        if not os_path.isdir(site_config_directory):
            error_msg = _("The path '{site_config_directory}' is not a directory.")
            raise NotADirectoryError(error_msg.format(**locals()))

        return site_config_directory

    @staticmethod
    def _load_settings_from_file(settings_path: str) -> dict[str, Any]:
        """
        Load settings from the specified file path.

        Returns:
            dict: Loaded settings or empty dict if file doesn't exist

        """
        try:
            with open(settings_path, encoding="utf-8-sig") as settings_file:
                loaded_settings: dict[str, Any] = json_load(settings_file)
                return loaded_settings
        except FileNotFoundError:
            # If the file does not exist, it will be created later
            return {}

    @staticmethod
    def _set_settings_from_dict(settings: dict) -> None:
        settings_path = os_path.join(ProgramSettings._user_config_dir(), "settings.json")
        safe_write(settings_path, lambda f: json_dump(settings, f, indent=4))

    @staticmethod
    def _is_template_directory(vehicle_dir: str) -> bool:
        """Check if path is within templates directory (should not be migrated)."""
        try:
            templates_base = ProgramSettings.get_templates_base_dir()
            project = Path(vehicle_dir).resolve()
            if project.is_relative_to(Path(templates_base).resolve()):
                return True
            other = ProgramSettings.get_other_windows_templates_base_dir(templates_base)
            return bool(
                other
                and (Path(other) / "system_vehicle_components_template.json").is_file()
                and project.is_relative_to(Path(other).resolve())
            )
        except (ValueError, OSError, RuntimeError):
            # Can't determine - conservatively assume it's a template to be safe
            return True

    @staticmethod
    def store_recently_used_template_dirs(template_dir: str, new_base_dir: str) -> None:
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()

            # Update the settings with the new values
            settings["directory_selection"].update(
                {
                    "template_dir": normalize_path(template_dir),
                    "new_base_dir": normalize_path(new_base_dir),
                }
            )

            ProgramSettings._set_settings_from_dict(settings)

    @staticmethod
    def store_template_dir(relative_template_dir: str) -> None:
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()

            template_dir = os_path.join(ProgramSettings.get_templates_base_dir(), relative_template_dir)

            # Update the settings with the new values
            settings["directory_selection"].update({"template_dir": normalize_path(template_dir)})

            ProgramSettings._set_settings_from_dict(settings)

    # History manager for vehicle directories
    _recent_vehicle_history = RecentItemsHistoryList(
        settings_key="recent_vehicle_history",
        max_items=MAX_RECENT_DIRS,
        normalizer=normalize_path,
        validator=None,  # No validation - history should be permissive
        comparer=normalize_for_comparison,
    )

    @staticmethod
    def store_recently_used_vehicle_dir(vehicle_dir: str) -> None:
        """Store a vehicle directory in recent history (most recent first, capped at MAX_RECENT_DIRS entries)."""
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()
            settings = ProgramSettings._recent_vehicle_history.store_item(vehicle_dir, settings)
            ProgramSettings._set_settings_from_dict(settings)

    @staticmethod
    def migrate_settings_to_latest_version() -> None:
        """
        Automatically migrate settings to the latest format version.

        Checks the current format version in settings and applies necessary
        migrations to bring it up to the latest version. This should be called
        during application startup.

        Format versions:
        - Version 1: Used vehicle_dir in directory_selection
        - Version 2: Introduced recent_vehicle_history list replacing vehicle_dir
        """
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()
            current_version = settings.get("Format version", 1)  # Default to 1 for old settings

            # Migrate from version 1 to version 2
            if current_version < 2:
                logging_info("Migrating settings from version %d to version 2", current_version)
                ProgramSettings._migrate_v1_to_v2(settings)
                settings["Format version"] = 2
                ProgramSettings._set_settings_from_dict(settings)
                logging_info("Settings migration to version 2 complete")

    @staticmethod
    def _migrate_v1_to_v2(settings: dict) -> None:
        """
        Migrate settings from format version 1 to version 2.

        Version 1 → Version 2 changes:
        - Migrate legacy vehicle_dir to recent_vehicle_history list
        - Remove legacy vehicle_dir from directory_selection

        Args:
            settings: Settings dictionary to modify in-place

        Note: Invalid paths are logged but still removed from legacy settings
        to avoid perpetual migration attempts.

        """
        recent_dirs = settings.get("recent_vehicle_history", [])

        # Handle corrupted history data
        if not isinstance(recent_dirs, list):
            recent_dirs = []

        # Check for legacy vehicle_dir setting
        directory_selection = settings.get("directory_selection", {})
        if not isinstance(directory_selection, dict):
            return

        legacy_vehicle_dir = directory_selection.get("vehicle_dir", "")

        # Only proceed if legacy setting exists
        if not legacy_vehicle_dir or not isinstance(legacy_vehicle_dir, str):
            return

        # Skip template directories (these are defaults, not user selections)
        if ProgramSettings._is_template_directory(legacy_vehicle_dir):
            # Remove template path from legacy setting to avoid confusion
            directory_selection.pop("vehicle_dir", None)
            settings["directory_selection"] = directory_selection
            # Note: Changes are persisted by the caller (migrate_settings_to_latest_version)
            return

        # Normalize and migrate the legacy path (no validation - be permissive)
        normalized_legacy = normalize_path(legacy_vehicle_dir)
        normalized_comparison = normalize_for_comparison(normalized_legacy)

        # Check if it's already in the history (avoid duplicates)
        if not any(normalize_for_comparison(d) == normalized_comparison for d in recent_dirs):
            # Add to front of history if not present
            recent_dirs.insert(0, normalized_legacy)
            # Limit to MAX_RECENT_DIRS
            recent_dirs = recent_dirs[: ProgramSettings.MAX_RECENT_DIRS]
            settings["recent_vehicle_history"] = recent_dirs
            logging_info("Migrated legacy vehicle_dir to history: %s", normalized_legacy)

        # Remove legacy vehicle_dir after migration (successful or not)
        # This prevents repeated migration attempts on every startup
        directory_selection.pop("vehicle_dir", None)
        settings["directory_selection"] = directory_selection

        # Note: Changes are persisted by the caller (migrate_settings_to_latest_version)

    @staticmethod
    def get_recent_vehicle_dirs() -> list[str]:
        """Get recent vehicle directories (most recent first)."""
        settings = ProgramSettings._get_settings_as_dict()
        return ProgramSettings._recent_vehicle_history.get_items(settings)

    @staticmethod
    def get_templates_base_dir() -> str:
        # Allow tests to override the templates directory in a safe temporary location
        test_templates_dir = os.environ.get("AMC_COMPONENT_TEMPLATES_DIR_TEST")
        if test_templates_dir:
            logging_debug("Using test templates directory: %s", test_templates_dir)
            return test_templates_dir

        package_path = importlib_files("ardupilot_methodic_configurator")
        logging_debug("current script directory1: %s", package_path)
        if platform_system() == "Windows":
            package_path = Path(ProgramSettings._user_config_dir())
            # Uninstall can leave personal presets behind; require an installer-owned file.
            if not (package_path / "vehicle_templates" / "system_vehicle_components_template.json").is_file():
                package_path = Path(ProgramSettings._site_config_dir())
        logging_debug("current script directory2: %s", package_path)

        logging_debug(_("site_directory: %s"), package_path)
        return str(package_path / "vehicle_templates")

    @staticmethod
    def get_other_windows_templates_base_dir(templates_dir: str) -> str | None:
        """Find the other installation scope without creating its configuration directory."""
        if platform_system() != "Windows" or os.environ.get("AMC_COMPONENT_TEMPLATES_DIR_TEST"):
            return None
        user_dir = (
            Path(user_config_dir(".ardupilot_methodic_configurator", appauthor=False, roaming=True)) / "vehicle_templates"
        )
        site_dir = Path(site_config_dir(".ardupilot_methodic_configurator", appauthor=False)) / "vehicle_templates"
        selected = os_path.normcase(os_path.abspath(templates_dir))
        if selected == os_path.normcase(os_path.abspath(user_dir)):
            return str(site_dir)
        if selected == os_path.normcase(os_path.abspath(site_dir)):
            return str(user_dir)
        return None

    @staticmethod
    def get_vehicles_default_dir() -> Path:
        settings_directory = Path(ProgramSettings._user_config_dir())
        return settings_directory / "vehicles"

    @staticmethod
    def get_recently_used_dirs() -> tuple[str, str, str]:
        settings_directory = ProgramSettings._user_config_dir()
        vehicles_default_dir = os_path.join(settings_directory, "vehicles")
        if not os_path.exists(vehicles_default_dir):
            os_makedirs(vehicles_default_dir, exist_ok=True)

        settings = ProgramSettings._get_settings_as_dict()
        template_dir = settings["directory_selection"].get("template_dir")
        new_base_dir = settings["directory_selection"].get("new_base_dir")

        # Use the most recent vehicle directory from history, or fall back to default
        recent_dirs = ProgramSettings.get_recent_vehicle_dirs()
        vehicle_dir = recent_dirs[0] if recent_dirs else vehicles_default_dir

        return template_dir, new_base_dir, vehicle_dir

    @staticmethod
    def display_usage_popup(ptype: str) -> bool:
        display_usage_popup_settings = ProgramSettings._get_settings_as_dict().get("display_usage_popup", {})
        return bool(display_usage_popup_settings.get(ptype, True))

    @staticmethod
    def set_display_usage_popup(ptype: str, value: bool) -> None:
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()
            if ptype in settings.get("display_usage_popup", {}):
                settings["display_usage_popup"][ptype] = value
                ProgramSettings._set_settings_from_dict(settings)
            else:
                logging_error(_("Usage popup type '%s' not found in settings dictionary"), ptype)

    @staticmethod
    def mcp_allowed_log_dirs() -> list[str]:
        value = ProgramSettings._get_settings_as_dict().get("mcp_allowed_log_dirs", [])
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    @staticmethod
    def mcp_token_path() -> Path:
        return Path(ProgramSettings._user_config_dir()) / "mcp_token"

    @staticmethod
    def get_setting(setting: str) -> int | bool | str | float | None:
        settings = ProgramSettings._get_settings_as_dict()
        setting_parts = setting.split("/")
        for part in setting_parts:
            if part in settings:
                settings = settings[part]
            else:
                logging_error(_("Setting '%s' not found in settings dictionary"), setting)
                return None
        if isinstance(settings, (int, bool, str, float)):
            return settings
        return None

    @staticmethod
    def set_setting(setting: str, value: bool | str | float) -> None:
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()
            setting_parts = setting.split("/")

            # Handle hierarchical setting paths (e.g., "directory_selection/template_dir")
            if len(setting_parts) > 1:
                current = settings
                # Navigate to the nested dictionary, except for the last part
                for i, part in enumerate(setting_parts[:-1]):
                    if part not in current or not isinstance(current[part], dict):
                        logging_error(
                            _("Cannot set nested setting '%s': parent path '%s' not found or not a dictionary"),
                            setting,
                            "/".join(setting_parts[: i + 1]),
                        )
                        return
                    current = current[part]

                # Set the value at the final level
                last_part = setting_parts[-1]
                if last_part in current:
                    current[last_part] = value
                    ProgramSettings._set_settings_from_dict(settings)
                else:
                    logging_error(_("Setting path '%s' not found in settings dictionary"), setting)
            # Handle simple (non-hierarchical) setting
            elif setting in settings:
                settings[setting] = value
                ProgramSettings._set_settings_from_dict(settings)
            else:
                logging_error(_("Setting '%s' not found in settings dictionary"), setting)

    # Motor Test Settings

    @staticmethod
    def motor_diagram_filepath(frame_class: int, frame_type: int) -> tuple[str, str]:
        """
        Get the filepath for the motor diagram PNG file.

        Args:
            frame_class: ArduPilot frame class (1=QUAD, 2=HEXA, etc.)
            frame_type: ArduPilot frame type (0=PLUS, 1=X, etc.)

        Returns:
            str: Absolute path to the motor diagram PNG file
            str: Error message if multiple or no files found, empty string if no error

        """
        # See https://github.com/ArduPilot/ardupilot_wiki/pull/6215
        # Determine the application directory (where images are stored)
        package_path = importlib_files("ardupilot_methodic_configurator")

        images_dir = package_path / "images" / "motor_diagrams_png"

        # Generate PNG filename based on frame configuration
        filename = f"m_{frame_class:02d}_{frame_type:02d}_*.png"

        # Search for matching PNG file (since exact naming varies)
        matching_files = glob_glob(str(images_dir / filename))

        err_msg = (
            ""
            if len(matching_files) == 1
            else _("Multiple motor diagrams found for class %d and type %d") % (frame_class, frame_type)
        )

        if matching_files:
            if err_msg:
                logging_error(err_msg)
            return matching_files[0], err_msg  # Return first match

        # If not found, return empty string
        err_msg = _("Motor diagram not found for class %d and type %d") % (frame_class, frame_type)
        logging_error(err_msg)
        return "", err_msg

    @staticmethod
    def motor_diagram_exists(frame_class: int, frame_type: int) -> bool:
        """
        Check if a motor diagram exists for the given frame configuration.

        Args:
            frame_class: ArduPilot frame class
            frame_type: ArduPilot frame type

        Returns:
            bool: True if diagram exists, False otherwise

        """
        filepath, _error_msg = ProgramSettings.motor_diagram_filepath(frame_class, frame_type)
        return filepath != "" and os_path.exists(filepath)

    # History manager for connection strings
    @staticmethod
    def get_last_successful_connection() -> tuple[str, int] | None:
        """Return the last successful connection when both saved values are valid."""
        saved = ProgramSettings._get_settings_as_dict().get("last_successful_connection")
        if not isinstance(saved, dict):
            return None
        device, baudrate = saved.get("device"), saved.get("baudrate")
        if not isinstance(device, str) or not device.strip() or device != device.strip():
            return None
        if (
            len(device) > 200
            or device in ("none", "file")
            or isinstance(baudrate, bool)
            or not isinstance(baudrate, int)
            or baudrate < 1200
        ):
            return None
        return device, baudrate

    @staticmethod
    def store_last_successful_connection(device: str, baudrate: int) -> None:
        """Save the device and baud rate together only when the successful connection changes."""
        with ProgramSettings._settings_lock:
            settings = ProgramSettings._get_settings_as_dict()
            connection = {"device": device, "baudrate": baudrate}
            if settings.get("last_successful_connection") == connection:
                return
            settings["last_successful_connection"] = connection
            ProgramSettings._set_settings_from_dict(settings)

    _connection_history = RecentItemsHistoryList(
        settings_key="connection_history",
        max_items=MAX_CONNECTION_HISTORY,
        normalizer=str.strip,
        validator=validate_connection_string,
        comparer=None,  # Use default identity function for simple string equality
    )

    @staticmethod
    def get_connection_history() -> list[str]:
        """
        Get the list of previously used connection strings.

        Returns the connection history from settings, filtering out any invalid entries.
        Only valid string entries are returned.

        Returns:
            List of connection strings in most-recent-first order (up to MAX_CONNECTION_HISTORY items).

        """
        settings = ProgramSettings._get_settings_as_dict()
        return ProgramSettings._connection_history.get_items(settings)

    @staticmethod
    def store_connection(connection_string: str) -> str | None:
        """
        Save a new connection string to history.

        The history maintains up to MAX_CONNECTION_HISTORY most recent connections in chronological order.
        If the connection already exists, it's moved to the top of the list.
        Empty strings, whitespace-only strings, and strings longer than 200 characters
        are rejected.

        Args:
            connection_string: The connection string to store (max 200 characters).

        Returns:
            The normalized connection string that was stored, or None if invalid.

        """
        with ProgramSettings._settings_lock:
            try:
                settings = ProgramSettings._get_settings_as_dict()
                settings = ProgramSettings._connection_history.store_item(connection_string, settings)
                ProgramSettings._set_settings_from_dict(settings)
                return ProgramSettings._connection_history.normalizer(connection_string)
            except ValueError as e:
                # Log validation errors but don't raise (backward compatible behavior)
                logging_warning("Failed to store connection string to history: %s", e)
                return None
