"""
Resolve and persist parameter documentation for a vehicle project.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>
SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, auto
from logging import warning as logging_warning
from pathlib import Path
from re import compile as re_compile
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_xml_fromstring

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.annotate_params import (
    PARAM_DEFINITION_XML_FILE,
    create_doc_dict,
    download_parameter_metadata,
    get_fallback_xml_url,
    get_xml_url,
)

PARAMETER_METADATA_VERSION_KEY = "Parameter metadata firmware version"
_TEXT_FIELDS = ("Units", "Range", "Bitmask", "Calibration", "ReadOnly", "RebootRequired")
_RELEASE_TAG = re_compile(r"(?:([A-Za-z][\w-]*?)-)?(\d+\.\d+(?:\.\d+)?(?:[-.]?(?:alpha|beta|rc|dev)\d*)?)")
_LEGACY_TAG = re_compile(r"<!--\s*Generated from git tag (\S+) [^<>]*-->")
_CACHE_PROVENANCE = re_compile(r"<!-- AMC parameter metadata: (?:(\w+) )?([\w.\-]+) -->\s*\Z")


class MetadataOpenMode(Enum):
    """Control when opening can refresh or publish project XML."""

    CONNECTED = auto()
    OFFLINE = auto()
    READ_ONLY = auto()


class MetadataCompatibility(Enum):
    """Describe what startup should report about incompatible definitions."""

    USABLE = auto()
    USING_FALLBACK = auto()
    CACHE_REMOVED = auto()


@dataclass(frozen=True)
class MetadataResolution:
    """
    Definitions for this session and the known firmware version of the XML on disk.

    An empty version records unknown provenance. None preserves the association of legacy XML.
    """

    definitions: dict[str, Any]
    cached_version: str | None
    refresh_failed: bool = False


@dataclass(frozen=True)
class _MetadataDocument:
    definitions: dict[str, Any]
    version: str | None
    development: bool = False


def process_numeric_fields(param_info: dict[str, Any]) -> None:
    """Convert range and bitmask fields, rejecting invalid numbers before caching XML."""
    param_fields = param_info["fields"]
    if "Range" in param_fields and "min" not in param_info:
        range_parts = param_fields["Range"].split()
        if len(range_parts) >= 2:
            param_info["min"] = float(range_parts[0].strip())
            param_info["max"] = float(range_parts[1].strip())

    if "Bitmask" in param_fields and "Bitmask" not in param_info:
        bitmask_items = param_fields["Bitmask"].split(",")
        param_info["Bitmask"] = {
            int(key.strip()): value.strip() for item in bitmask_items if ":" in item for key, value in [item.split(":", 1)]
        }


class _MetadataFamilyMismatchError(ValueError):
    """The XML belongs to a different firmware family."""


def _firmware_family(name: str) -> str:
    return {"Heli": "Copter", "AntennaTracker": "Tracker", "AP_Periph": "Periph"}.get(name, name.removeprefix("Ardu"))


def _check_family(family: str | None, vehicle_type: str) -> None:
    if family and _firmware_family(family) != _firmware_family(vehicle_type):
        msg = _("Parameter metadata tag {tag} does not match vehicle type {vehicle_type}.")
        raise _MetadataFamilyMismatchError(msg.format(tag=family, vehicle_type=vehicle_type))


def _release_version(tag: str, vehicle_type: str) -> str | None:
    match = _RELEASE_TAG.fullmatch(tag.strip())
    if not match:
        return None
    _check_family(match[1], vehicle_type)
    return match[2]


def _matches_firmware(cached: str, requested: str) -> bool:
    """Match an exact release or a snapshot identified only by its major and minor."""
    return cached == requested or (cached.count(".") == 1 and requested.startswith(f"{cached}."))


def _is_incompatible(firmware_version: str, definitions: Mapping[str, Any]) -> bool:
    return firmware_version.startswith("4.6.") and "FSTRATE_ENABLE" in definitions


class ProjectParameterMetadata:
    """Own project XML, its provenance, and recovery after an interrupted open."""

    def __init__(self, max_line_length: int) -> None:
        self._max_line_length = max_line_length
        self._cache_key: tuple[Path, str, int, int, int] | None = None
        self._document: _MetadataDocument | None = None

    def load(
        self, xml_dir: str, vehicle_type: str, firmware_version: str, recorded_version: str, mode: MetadataOpenMode
    ) -> MetadataResolution:
        """Resolve the project's metadata and infer its durable version from the file when possible."""
        path = Path(xml_dir) / PARAM_DEFINITION_XML_FILE
        try:
            cached = self._read_cached(path, vehicle_type)
        except (FileNotFoundError, _MetadataFamilyMismatchError):
            cached = None
        except (OSError, ValueError, ParseError, DefusedXmlException):
            if mode is not MetadataOpenMode.CONNECTED:
                raise
            cached = None

        if cached is not None:
            version = cached.version if cached.version is not None else recorded_version
            if mode is not MetadataOpenMode.CONNECTED or (
                cached.definitions and not cached.development and _matches_firmware(version, firmware_version)
            ):
                return MetadataResolution(cached.definitions, cached.version if cached.definitions else None)

        try:
            return self._download(path, vehicle_type, firmware_version, cached, mode)
        except (OSError, ValueError) as error:
            if cached is None or not cached.definitions:
                raise
            logging_warning(_("Using cached parameter metadata after firmware refresh failed: %s"), error)
            return self._fallback_resolution(path, vehicle_type, cached.definitions)

    def _fallback_resolution(self, path: Path, vehicle_type: str, definitions: dict[str, Any]) -> MetadataResolution:
        """Keep session definitions, but check whether another writer replaced the XML during the refresh."""
        try:
            version = self._read_cached(path, vehicle_type).version
        except (OSError, ValueError, ParseError, DefusedXmlException):
            # Preserve the legacy version if the replacement cannot establish its own provenance.
            version = None
        return MetadataResolution(definitions, version, refresh_failed=True)

    def check_compatibility(
        self, xml_dir: str, firmware_version: str, definitions: Mapping[str, Any], *, keep_cached: bool
    ) -> MetadataCompatibility:
        """Remove an incompatible cache unless the session needs it as a fallback."""
        if not _is_incompatible(firmware_version, definitions):
            return MetadataCompatibility.USABLE
        if keep_cached:
            return MetadataCompatibility.USING_FALLBACK
        (Path(xml_dir) / PARAM_DEFINITION_XML_FILE).unlink(missing_ok=True)
        self._cache_key = None
        self._document = None
        return MetadataCompatibility.CACHE_REMOVED

    def _read_cached(self, path: Path, vehicle_type: str) -> _MetadataDocument:
        stat = path.stat()
        key = (path, vehicle_type, stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if key != self._cache_key or self._document is None:
            self._document = self._parse(path.read_text(encoding="utf-8"), vehicle_type)
            self._cache_key = key
        return self._document

    def _parse(self, xml: str, vehicle_type: str) -> _MetadataDocument:
        root = safe_xml_fromstring(xml)
        firmware = root.find("firmware")
        version = _release_version(firmware.get("git_tag", ""), vehicle_type) if firmware is not None else None
        if version is None:
            legacy = _LEGACY_TAG.search(xml.partition("<paramfile")[0])
            if legacy:
                version = _release_version(legacy[1], vehicle_type)
        provenance = _CACHE_PROVENANCE.search(xml)
        if provenance:
            _check_family(provenance[1], vehicle_type)
        marker = provenance[2] if provenance else ""
        development = marker == "development" or "amc-development-metadata" in root.attrib
        if version is None:
            version = "" if development or marker == "unknown" else _release_version(marker, vehicle_type)
        definitions = create_doc_dict(root, vehicle_type, self._max_line_length)
        for name, param_info in definitions.items():
            fields = param_info["fields"]
            if None in param_info["values"] or any(fields.get(key, "") is None for key in _TEXT_FIELDS):
                msg = _("Invalid parameter metadata for {name}.").format(name=name)
                raise ValueError(msg)
            process_numeric_fields(param_info)
        return _MetadataDocument(definitions, version, development)

    def _download(
        self, path: Path, vehicle_type: str, version: str, cached: _MetadataDocument | None, mode: MetadataOpenMode
    ) -> MetadataResolution:
        connected = mode is MetadataOpenMode.CONNECTED
        with TemporaryDirectory(dir=None if mode is MetadataOpenMode.READ_ONLY else path.parent) as directory:
            staged = Path(directory) / path.name
            document = self._stage_download(staged, vehicle_type, version, connected=connected)
            if connected and document.development:
                logging_warning(_("Using development parameter metadata for this session after firmware refresh failed."))
                if cached is not None and cached.definitions:
                    return self._fallback_resolution(path, vehicle_type, document.definitions)

            if mode is not MetadataOpenMode.READ_ONLY:
                staged.replace(path)
            return MetadataResolution(
                document.definitions, document.version, refresh_failed=connected and document.development
            )

    def _stage_download(self, staged: Path, vehicle_type: str, version: str, *, connected: bool) -> _MetadataDocument:
        sources = {get_xml_url(vehicle_type, version) + PARAM_DEFINITION_XML_FILE: version or None}
        snapshot_url = get_fallback_xml_url(vehicle_type, version)
        if snapshot_url:
            sources[snapshot_url] = ".".join(version.split(".")[:2])
        sources[get_xml_url(vehicle_type, "") + PARAM_DEFINITION_XML_FILE] = None

        last_error: Exception | None = None
        for url, source_version in sources.items():
            try:
                # Resume is safe only within a single source, never across URLs.
                staged.unlink(missing_ok=True)
                if not download_parameter_metadata(url, str(staged)):
                    continue
                xml = staged.read_text(encoding="utf-8")
                document = self._parse_download(xml, vehicle_type, version, connected=connected)
            except (OSError, ValueError, ParseError, DefusedXmlException) as error:
                logging_warning(_("Ignoring unusable parameter metadata from %s: %s"), url, error)
                last_error = error
            else:
                return self._record_download_provenance(staged, xml, vehicle_type, source_version, document)

        msg = _("Could not load parameter metadata for firmware {version}.").format(version=version)
        raise ValueError(msg) from last_error

    @staticmethod
    def _record_download_provenance(
        staged: Path, xml: str, vehicle_type: str, source_version: str | None, document: _MetadataDocument
    ) -> _MetadataDocument:

        development = source_version is None or document.development
        cached_version = document.version or (
            "" if development else _release_version(source_version or "", vehicle_type) or ""
        )
        # Publish the definitions and their source together in one atomic XML replacement.
        if (development and not document.development) or (not development and document.version is None):
            marker = "development" if development else cached_version or "unknown"
            staged.write_text(
                f"{xml.rstrip()}\n<!-- AMC parameter metadata: {_firmware_family(vehicle_type)} {marker} -->\n",
                encoding="utf-8",
            )
        return _MetadataDocument(document.definitions, cached_version, development)

    def _parse_download(self, xml: str, vehicle_type: str, version: str, *, connected: bool) -> _MetadataDocument:
        document = self._parse(xml, vehicle_type)
        if not document.definitions:
            msg = _("Parameter metadata for firmware {version} contains no parameter definitions.").format(version=version)
            raise ValueError(msg)
        if connected and _is_incompatible(version, document.definitions):
            msg = _("The downloaded parameter metadata is incompatible with firmware {version}.").format(version=version)
            raise ValueError(msg)
        return document
