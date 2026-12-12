#!/usr/bin/env python3

"""
Generate an SPDX 3.0.1 JSON-LD source SBOM.

The SBOM uses pyproject.toml, uv.lock and matching installed metadata.
Dependency distribution checksums are included when the lockfile records them.
Re-run after dependency changes to refresh the SBOM in sbom/.
The graph is lockfile-wide: every platform and marker variant recorded in
uv.lock is listed, so the component set can be larger than any single installation.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# ruff: noqa: T201, S603, S607  # standalone helper script, prints progress, invokes git

import hashlib
import json
import re
import subprocess
import tomllib
import uuid
from collections import Counter
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ardupilot_methodic_configurator import __version__

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "uv.lock"
PYPROJECT = ROOT / "pyproject.toml"
OUT_DIR = ROOT / "sbom"

SPDX_CONTEXT = "https://spdx.org/rdf/3.0.1/spdx-context.jsonld"
SPEC_VERSION = "3.0.1"
CREATION_INFO_ID = "_:creationinfo"
NO_ASSERTION_LICENSE = "expandedlicensing_NoAssertionLicense"
# Only map a metadata License string when it is exactly an SPDX identifier;
# free-form legacy metadata cannot reliably identify a license.
KNOWN_LICENSE_IDS = {
    "0BSD",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "CC0-1.1",
    "GPL-2.0-or-later",
    "GPL-3.0-or-later",
    "ISC",
    "LGPL-2.1-or-later",
    "LGPL-3.0-or-later",
    "MIT",
    "MPL-1.1",
    "MPL-2.0",
    "PSF-2.0",
    "Unlicense",
}


def slug(text: str) -> str:
    """Make a string safe for use inside an spdxId fragment."""
    return re.sub(r"[^A-Za-z0-9.\-]", "-", text)


def pypi_purl(name: str, version: str) -> str:
    """Build a PURL using PyPI name normalization (runs of -_. collapse to one -)."""
    return f"pkg:pypi/{re.sub(r'[-_.]+', '-', name).lower()}@{version}"


def package_id(base: str, pkg: dict[str, Any]) -> str:
    """Build a package SPDX ID from its name, version and locked source."""
    source = json.dumps(pkg["source"], sort_keys=True, separators=(",", ":"))
    source_digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return f"{base}#Package-{slug(pkg['name'])}-{pkg['version']}-{source_digest}"


def dependency_ids(graph: dict[str, Any], dependency: dict[str, Any]) -> list[str]:
    """Resolve a lockfile dependency using its name, version and source when specified."""
    name = dependency["name"]
    candidates = graph["packages_by_name"].get(name, [])
    ids = [
        package_id(graph["base"], pkg)
        for pkg in candidates
        if all(key not in dependency or dependency[key] == pkg.get(key) for key in ("version", "source"))
    ]
    if not ids:
        msg = f"Lockfile dependency {name!r} has no package entry in uv.lock"
        raise ValueError(msg)
    return ids


def artifact_download_url(pkg: dict[str, Any]) -> str | None:
    """Return the sdist URL, else the first wheel URL, else None."""
    url: str | None = None
    if "sdist" in pkg:
        url = pkg["sdist"]["url"]
    elif pkg.get("wheels"):
        url = pkg["wheels"][0]["url"]
    return url


def installed_distribution(name: str, version: str) -> metadata.PackageMetadata | None:
    """Return installed metadata only when it matches the locked version."""
    try:
        dist = metadata.distribution(name)
        return dist.metadata if dist.version == version else None
    except metadata.PackageNotFoundError:
        return None


def license_expression(dist: metadata.PackageMetadata | None) -> str | None:
    """Read the standardized SPDX expression or an unambiguous legacy license."""
    if dist is None:
        return None
    expression = (dist.get("License-Expression") or "").strip()
    if expression:
        return expression
    legacy = (dist.get("License") or "").strip()
    return legacy if legacy in KNOWN_LICENSE_IDS else None


def add_license_expression(graph: dict[str, Any], expression: str) -> str:
    """Add a license expression element once per unique expression; return its spdxId."""
    digest = hashlib.sha256(expression.encode("utf-8")).hexdigest()
    license_id = f"{graph['base']}#License-{slug(expression)}-{digest}"
    if license_id not in graph["ids"]:
        graph["elements"].append(
            {
                "type": "simplelicensing_LicenseExpression",
                "spdxId": license_id,
                "creationInfo": CREATION_INFO_ID,
                "simplelicensing_licenseExpression": expression,
            }
        )
        graph["ids"].add(license_id)
    return license_id


def add_relationship(
    graph: dict[str, Any], from_id: str, relationship_type: str, to_ids: list[str], comment: str = ""
) -> None:
    """Add a Relationship element linking from_id to the given targets."""
    relationship_id = f"{graph['base']}#Relationship-{len(graph['elements'])}"
    graph["elements"].append(
        {
            "type": "Relationship",
            "spdxId": relationship_id,
            "creationInfo": CREATION_INFO_ID,
            "from": from_id,
            "relationshipType": relationship_type,
            "to": to_ids,
            "completeness": "complete",
            **({"comment": comment} if comment else {}),
        }
    )
    graph["ids"].add(relationship_id)


def add_package_dependencies(graph: dict[str, Any], pkg_id: str, pkg: dict[str, Any]) -> None:
    """Connect required dependencies and dependencies enabled by each extra."""
    dependency_groups = {None: pkg.get("dependencies", []), **pkg.get("optional-dependencies", {})}
    for extra, dependencies in dependency_groups.items():
        targets_by_condition: dict[tuple[str, tuple[str, ...]], dict[str, None]] = {}
        for dependency in dependencies:
            condition = dependency.get("marker", ""), tuple(sorted(dependency.get("extra", [])))
            targets_by_condition.setdefault(condition, {}).update(dict.fromkeys(dependency_ids(graph, dependency)))
        for (marker, enabled_extras), targets in targets_by_condition.items():
            notes = []
            if extra is not None:
                notes.append(f"Enabled by the {extra!r} extra.")
            if marker:
                notes.append(f"Environment marker: {marker}.")
            if enabled_extras:
                notes.append(f"Enables target extras: {', '.join(enabled_extras)}.")
            relationship_type = "hasOptionalDependency" if extra is not None else "dependsOn"
            add_relationship(graph, pkg_id, relationship_type, list(targets), " ".join(notes))


def git_output(args: list[str]) -> str:
    """Run a git command in the repository root and return stripped stdout."""
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, cwd=ROOT).stdout.strip()


def build_source_archive(version: str) -> tuple[str, str, str]:
    """Archive the committed sources; return (file name, SHA-512, SHA-256)."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    archive = OUT_DIR / f"ardupilot_methodic_configurator-{version}-src.tar.gz"
    subprocess.run(
        [
            "git",
            "archive",
            "--format=tar.gz",
            f"--prefix=ardupilot_methodic_configurator-{version}/",
            "-o",
            str(archive),
            "HEAD",
        ],
        check=True,
        cwd=ROOT,
    )
    content = archive.read_bytes()
    return archive.name, hashlib.sha512(content).hexdigest(), hashlib.sha256(content).hexdigest()


def build_creator_elements(graph: dict[str, Any], project: dict[str, Any]) -> str:
    """Add CreationInfo, the creator Person and Organization; return the Person spdxId."""
    author = project["authors"][0]
    person_id = f"{graph['base']}#Person-{slug(author['name'])}"
    org_id = f"{graph['base']}#Organization-ardupilot"
    graph["elements"].append(
        {
            "type": "CreationInfo",
            "@id": CREATION_INFO_ID,
            "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "createdBy": [person_id, org_id],
            "specVersion": SPEC_VERSION,
        }
    )
    graph["elements"].append(
        {
            "type": "Person",
            "spdxId": person_id,
            "name": author["name"],
            "creationInfo": CREATION_INFO_ID,
            "externalIdentifier": [
                {
                    "type": "ExternalIdentifier",
                    "externalIdentifierType": "email",
                    "identifier": author["email"],
                }
            ],
        }
    )
    graph["elements"].append(
        {
            "type": "Organization",
            "spdxId": org_id,
            "name": "ArduPilot Methodic Configurator",
            "creationInfo": CREATION_INFO_ID,
        }
    )
    graph["ids"].update({person_id, org_id})
    return person_id


def build_root_elements(graph: dict[str, Any], project: dict[str, Any], person_id: str, root_id: str) -> None:
    """Add the application package, its source archive file, and their relationships."""
    archive_name, sha512, sha256 = build_source_archive(__version__)
    revision = git_output(["rev-parse", "HEAD"])
    if git_output(["status", "--porcelain", "--untracked-files=no"]):
        print("Warning: tracked files differ from HEAD; the source archive reflects HEAD only.")
    file_id = f"{graph['base']}#File-source-archive"
    license_id = add_license_expression(graph, "GPL-3.0-or-later")
    author = project["authors"][0]
    urls = project["urls"]
    graph["elements"].append(
        {
            "type": "software_Package",
            "spdxId": root_id,
            "creationInfo": CREATION_INFO_ID,
            "name": project["name"],
            "software_packageVersion": __version__,
            "software_downloadLocation": urls["download"],
            "software_copyrightText": f"SPDX-FileCopyrightText: 2024-2026 {author['name']} <{author['email']}>",
            "comment": f"Source archive built from git commit {revision}.",
            "originatedBy": [person_id],
            "externalIdentifier": [
                {"type": "ExternalIdentifier", "externalIdentifierType": "urlScheme", "identifier": urls["source"]},
                {
                    "type": "ExternalIdentifier",
                    "externalIdentifierType": "urlScheme",
                    "identifier": f"{urls['source']}/tree/{revision}",
                },
            ],
        }
    )
    graph["elements"].append(
        {
            "type": "software_File",
            "spdxId": file_id,
            "creationInfo": CREATION_INFO_ID,
            "name": archive_name,
            "software_fileKind": "file",
            "software_primaryPurpose": "archive",
            "software_additionalPurpose": ["source"],
            "verifiedUsing": [
                {"type": "Hash", "algorithm": "sha512", "hashValue": sha512},
                {"type": "Hash", "algorithm": "sha256", "hashValue": sha256},
            ],
        }
    )
    add_relationship(graph, root_id, "hasDistributionArtifact", [file_id])
    add_relationship(graph, root_id, "hasConcludedLicense", [license_id])
    # pyproject declares GPL-3.0-or-later; without independent analysis the
    # concluded license equals the declared one.
    add_relationship(graph, root_id, "hasDeclaredLicense", [license_id])
    graph["ids"].update({root_id, file_id})


def collect_library_agents(
    graph: dict[str, Any], distributions: dict[str, metadata.PackageMetadata]
) -> dict[tuple[str, str], str]:
    """Add deduplicated Person agents from installed metadata; return contact -> spdxId."""
    agents: dict[tuple[str, str], str] = {}
    for dist in distributions.values():
        author = (dist.get("Author") or "").strip()
        email = (dist.get("Author-email") or "").strip()
        if not author and not email:
            continue
        key = (author, email)
        if key in agents:
            continue
        agent_id = f"{graph['base']}#Person-{slug(author)}-{slug(email)}"
        if agent_id in graph["ids"]:
            agent_id = f"{agent_id}-{len(graph['elements'])}"
        agent: dict[str, Any] = {
            "type": "Person",
            "spdxId": agent_id,
            "name": author or email,
            "creationInfo": CREATION_INFO_ID,
        }
        if email:
            agent["externalIdentifier"] = [
                {
                    "type": "ExternalIdentifier",
                    "externalIdentifierType": "email",
                    "identifier": email,
                }
            ]
        graph["elements"].append(agent)
        graph["ids"].add(agent_id)
        agents[key] = agent_id
    return agents


def add_distribution_artifact(
    graph: dict[str, Any], pkg_id: str, artifact: dict[str, Any], index: int, *, is_source: bool
) -> None:
    """Add a distribution archive with its own checksum and package link."""
    file_id = f"{pkg_id}-File-{index}"
    file_name = Path(urlsplit(artifact["url"]).path).name
    file_element: dict[str, Any] = {
        "type": "software_File",
        "spdxId": file_id,
        "creationInfo": CREATION_INFO_ID,
        "name": file_name,
        "software_fileKind": "file",
        "software_primaryPurpose": "archive",
    }
    if is_source:
        file_element["software_additionalPurpose"] = ["source"]
    algorithm, _, value = artifact.get("hash", "").partition(":")
    if algorithm and value:
        file_element["verifiedUsing"] = [{"type": "Hash", "algorithm": algorithm.lower(), "hashValue": value}]
    else:
        file_element["comment"] = "No artifact checksum recorded in uv.lock."
        graph["stats"]["missingChecksum"].append(file_name)
    graph["elements"].append(file_element)
    add_relationship(graph, pkg_id, "hasDistributionArtifact", [file_id])
    graph["ids"].add(file_id)


def add_library(graph: dict[str, Any], pkg: dict[str, Any], dist: metadata.PackageMetadata | None) -> None:
    """Add SPDX elements for one locked library package: package, file, license, dependencies."""
    name, version = pkg["name"], pkg["version"]
    pkg_id = package_id(graph["base"], pkg)
    package: dict[str, Any] = {
        "type": "software_Package",
        "spdxId": pkg_id,
        "creationInfo": CREATION_INFO_ID,
        "name": name,
        "software_packageVersion": version,
        "software_packageUrl": pypi_purl(name, version),
        "software_copyrightText": "NOASSERT",
    }
    download_url = artifact_download_url(pkg)
    if download_url:
        package["software_downloadLocation"] = download_url
    contact = (
        (
            (dist.get("Author") or "").strip(),
            (dist.get("Author-email") or "").strip(),
        )
        if dist
        else ("", "")
    )
    if contact in graph["agents"]:
        package["originatedBy"] = [graph["agents"][contact]]
    sdist = pkg.get("sdist")
    artifacts = ([sdist] if sdist is not None else []) + pkg.get("wheels", [])
    if not artifacts:
        package["comment"] = "No distribution artifact recorded in uv.lock."
    for index, artifact in enumerate(artifacts):
        add_distribution_artifact(graph, pkg_id, artifact, index, is_source=artifact is sdist)
    graph["elements"].append(package)
    expression = license_expression(dist)
    license_id = NO_ASSERTION_LICENSE
    if expression is not None:
        license_id = add_license_expression(graph, expression)
        # Declared license equals the concluded one: no independent analysis available.
        add_relationship(graph, pkg_id, "hasDeclaredLicense", [license_id])
        graph["stats"]["packagesWithConcreteLicense"] += 1
    add_relationship(graph, pkg_id, "hasConcludedLicense", [license_id])
    add_package_dependencies(graph, pkg_id, pkg)
    graph["ids"].add(pkg_id)


def build_libraries(graph: dict[str, Any], packages: list[dict[str, Any]]) -> None:
    """Add all library packages, their agents, and dependency edges."""
    version_counts = Counter((pkg["name"], pkg["version"]) for pkg in packages)
    # An installed name and version cannot identify a registry when several sources supply it.
    distributions = {
        package_id(graph["base"], pkg): dist
        for pkg in packages
        if version_counts[pkg["name"], pkg["version"]] == 1
        and (dist := installed_distribution(pkg["name"], pkg["version"])) is not None
    }
    graph["agents"] = collect_library_agents(graph, distributions)
    graph["stats"]["agents"] = len(graph["agents"])
    for pkg in packages:
        add_library(graph, pkg, distributions.get(package_id(graph["base"], pkg)))


def validate_references(graph: dict[str, Any]) -> None:
    """Fail fast on dangling references or duplicate spdxIds."""
    ids = graph["ids"]
    seen: set[str] = set()
    for element in graph["elements"]:
        spdx_id = element.get("spdxId")
        if spdx_id:
            if spdx_id in seen:
                msg = f"Duplicate spdxId {spdx_id}"
                raise ValueError(msg)
            seen.add(spdx_id)
        if element["type"] == "CreationInfo":
            continue
        targets = [element.get("from"), *element.get("to", [])]
        targets += element.get("createdBy", []) + element.get("rootElement", []) + element.get("element", [])
        for target in targets:
            if target and target not in ids and target != NO_ASSERTION_LICENSE and not target.startswith("_:"):
                msg = f"Dangling reference {target} in {spdx_id or '?'}"
                raise ValueError(msg)


def main() -> None:
    """Write the SPDX 3.0.1 JSON SBOM and print a summary."""
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8"))
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = pyproject["project"]
    root_pkg = next(
        p for p in lock["package"] if p["name"] == "ardupilot-methodic-configurator" and p["source"].get("editable") == "."
    )
    root_pkg["version"] = __version__
    packages = [p for p in lock["package"] if p is not root_pkg]
    packages_by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in lock["package"]:
        packages_by_name.setdefault(pkg["name"], []).append(pkg)
    graph: dict[str, Any] = {
        "base": f"https://github.com/ArduPilot/MethodicConfigurator/sbom/{uuid.uuid4()}",
        "elements": [],
        "ids": set(),
        "packages_by_name": packages_by_name,
        "stats": {"packagesWithConcreteLicense": 0, "agents": 0, "missingChecksum": []},
    }

    person_id = build_creator_elements(graph, project)
    root_id = package_id(graph["base"], root_pkg)
    build_root_elements(graph, project, person_id, root_id)
    build_libraries(graph, packages)
    add_package_dependencies(graph, root_id, root_pkg)

    sbom_id = f"{graph['base']}#sbom"
    graph["ids"].add(sbom_id)
    graph["elements"].append(
        {
            "type": "software_Sbom",
            "spdxId": sbom_id,
            "creationInfo": CREATION_INFO_ID,
            "software_sbomType": ["source"],
            "comment": "Lockfile-wide SBOM: all platform and marker variants are included.",
            "rootElement": [root_id],
            "element": sorted(graph["ids"] - {sbom_id}),
        }
    )
    graph["elements"].append(
        {
            "type": "SpdxDocument",
            "spdxId": graph["base"],
            "name": f"{project['name']}-{__version__} SBOM",
            "creationInfo": CREATION_INFO_ID,
            "rootElement": [sbom_id],
            "element": sorted(graph["ids"]),
            "profileConformance": ["core", "software"],
        }
    )
    validate_references(graph)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{project['name']}-{__version__}-sbom.spdx.json"
    document = {"@context": SPDX_CONTEXT, "@graph": graph["elements"]}
    out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    stats = graph["stats"]
    print(f"Wrote {out}")
    print(f"  graph elements: {len(graph['elements'])}")
    print(f"  packages: {len(packages) + 1} | agents: {stats['agents']}")
    print(f"  packages with concrete license ids: {stats['packagesWithConcreteLicense']}")
    missing_checksums: list[str] = stats["missingChecksum"]
    if missing_checksums:
        print(f"  artifacts without a checksum in uv.lock: {', '.join(missing_checksums)}")


if __name__ == "__main__":
    main()
