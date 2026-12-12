#!/usr/bin/env python3

"""
Generate an SPDX 3.0.1 JSON-LD source SBOM.

The SBOM uses pyproject.toml, uv.lock and matching installed metadata.
It publishes a byte-for-byte copy of the input lockfile alongside the source archive.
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
from email.utils import getaddresses
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from ardupilot_methodic_configurator import __version__

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "uv.lock"
PYPROJECT = ROOT / "pyproject.toml"
OUT_DIR = ROOT / "sbom"

SPDX_CONTEXT = "https://spdx.org/rdf/3.0.1/spdx-context.jsonld"
SPEC_VERSION = "3.0.1"
CREATION_INFO_ID = "_:creationinfo"
NO_ASSERTION_LICENSE = "expandedlicensing_NoAssertionLicense"
PYPI_INDEX = "https://pypi.org/simple"
# Only map a metadata License string when it is exactly an SPDX identifier;
# free-form legacy metadata cannot reliably identify a license.
KNOWN_LICENSE_IDS = {
    "0BSD",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "CC0-1.0",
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


def pypi_purl(name: str, version: str, registry: str = PYPI_INDEX) -> str:
    """Build a Python package URL that distinguishes alternate registries."""
    normalized_name = re.sub(r"[-_.]+", "-", name).lower()
    purl = f"pkg:pypi/{normalized_name}@{quote(version, safe=':')}"
    if registry.rstrip("/") != PYPI_INDEX:
        purl += f"?repository_url={quote(registry, safe=':')}"
    return purl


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


def metadata_value(dist: metadata.PackageMetadata, key: str) -> str:
    """Return a stripped metadata field or an empty string when it is absent."""
    return dist[key].strip() if key in dist else ""


def license_expression(dist: metadata.PackageMetadata | None) -> str | None:
    """Read the standardized SPDX expression or an unambiguous legacy license."""
    if dist is None:
        return None
    expression = metadata_value(dist, "License-Expression")
    if expression:
        return expression
    legacy = metadata_value(dist, "License")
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
            "completeness": "noAssertion",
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


def build_source_archive(output_stem: str, revision: str) -> tuple[str, str, str]:
    """Archive the committed sources; return (file name, SHA-512, SHA-256)."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    archive = OUT_DIR / f"{output_stem}-src.tar.gz"
    subprocess.run(
        [
            "git",
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar.gz",
            f"--prefix={output_stem}/",
            "-o",
            str(archive),
            revision,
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


def build_root_elements(graph: dict[str, Any], project: dict[str, Any], person_id: str, root_id: str) -> str:
    """Add the application and source archive elements, and return the artifact filename stem."""
    revision = git_output(["rev-parse", "HEAD"])
    release_tags = git_output(["tag", "--points-at", revision]).splitlines()
    is_release = f"v{__version__}" in release_tags
    output_stem = f"{project['name']}-{__version__}"
    if not is_release:
        output_stem = f"{output_stem}-g{revision[:12]}"
    archive_name, sha512, sha256 = build_source_archive(output_stem, revision)
    if git_output(["status", "--porcelain", "--untracked-files=no"]):
        print("Warning: tracked files differ from HEAD; the source archive reflects HEAD only.")
    file_id = f"{graph['base']}#File-source-archive"
    urls = project["urls"]
    graph["elements"].append(
        {
            "type": "software_Package",
            "spdxId": root_id,
            "creationInfo": CREATION_INFO_ID,
            "name": project["name"],
            "summary": project["description"],
            "software_packageVersion": __version__,
            **({"software_packageUrl": pypi_purl(project["name"], __version__)} if is_release else {}),
            "software_primaryPurpose": "application",
            "software_downloadLocation": urls["download"],
            "software_sourceInfo": f"Source archive built from Git commit {revision}.",
            "originatedBy": [person_id],
            "software_homePage": urls["homepage"],
            "externalRef": [
                {
                    "type": "ExternalRef",
                    "externalRefType": "vcs",
                    "locator": [f"{urls['source']}/tree/{revision}"],
                },
                {"type": "ExternalRef", "externalRefType": "documentation", "locator": [urls["documentation"]]},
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
            "comment": f"Archive of tracked source files at Git commit {revision}.",
            "verifiedUsing": [
                {"type": "Hash", "algorithm": "sha512", "hashValue": sha512},
                {"type": "Hash", "algorithm": "sha256", "hashValue": sha256},
            ],
        }
    )
    add_relationship(graph, root_id, "hasDistributionArtifact", [file_id])
    license_id = add_license_expression(graph, project["license"])
    add_relationship(graph, root_id, "hasDeclaredLicense", [license_id], "Declared in pyproject.toml.")
    add_relationship(
        graph, root_id, "hasConcludedLicense", [NO_ASSERTION_LICENSE], "Source files were not analyzed for licensing."
    )
    graph["ids"].update({root_id, file_id})
    return output_stem


def add_lockfile(graph: dict[str, Any], root_id: str, filename: str, content: bytes) -> None:
    """Record the exact resolution input and link it to the application."""
    file_id = f"{graph['base']}#File-dependency-lock"
    graph["elements"].append(
        {
            "type": "software_File",
            "spdxId": file_id,
            "creationInfo": CREATION_INFO_ID,
            "name": filename,
            "description": "Unmodified uv.lock used to resolve the packages and artifacts in this SBOM.",
            "software_fileKind": "file",
            "software_primaryPurpose": "manifest",
            "verifiedUsing": [{"type": "Hash", "algorithm": "sha256", "hashValue": hashlib.sha256(content).hexdigest()}],
        }
    )
    graph["ids"].add(file_id)
    add_relationship(graph, root_id, "hasDependencyManifest", [file_id])


def add_library_agents(graph: dict[str, Any], dist: metadata.PackageMetadata) -> list[str]:
    """Return Agent IDs for authors whose type is unspecified in the distribution metadata."""
    author = metadata_value(dist, "Author")
    contacts = [(name, address) for name, address in getaddresses([metadata_value(dist, "Author-email")]) if "@" in address]
    mailbox_names = {name.casefold() for name, _ in contacts if name}
    # A mailbox may already cover the entire Author field, including a name with a comma.
    if author and author.casefold() not in mailbox_names:
        author_names = [name.strip() for name in author.split(",") if name.strip()]
        if len(contacts) == len(author_names) == 1 and not contacts[0][0]:
            contacts[0] = (author_names[0], contacts[0][1])
        else:
            contacts.extend((name, "") for name in author_names if name.casefold() not in mailbox_names)

    agents = graph["agents"]
    unique_contacts = dict.fromkeys(contacts)
    for key in unique_contacts:
        if key in agents:
            continue
        name, address = key
        agent_id = f"{graph['base']}#Agent-{slug(name)}-{slug(address)}"
        if agent_id in graph["ids"]:
            agent_id = f"{agent_id}-{len(graph['elements'])}"
        agent: dict[str, Any] = {
            "type": "Agent",
            "spdxId": agent_id,
            "name": name or address,
            "creationInfo": CREATION_INFO_ID,
        }
        if address:
            agent["externalIdentifier"] = [
                {
                    "type": "ExternalIdentifier",
                    "externalIdentifierType": "email",
                    "identifier": address,
                }
            ]
        graph["elements"].append(agent)
        graph["ids"].add(agent_id)
        agents[key] = agent_id
    return [agents[key] for key in unique_contacts]


def add_distribution_artifact(
    graph: dict[str, Any], pkg_id: str, artifact: dict[str, Any], index: int, *, is_source: bool
) -> None:
    """Add a distribution archive with its own checksum and package link."""
    file_id = f"{pkg_id}-File-{index}"
    url = artifact["url"]
    file_name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    file_element: dict[str, Any] = {
        "type": "software_File",
        "spdxId": file_id,
        "creationInfo": CREATION_INFO_ID,
        "name": file_name,
        "software_fileKind": "file",
        "software_primaryPurpose": "archive",
        "externalIdentifier": [{"type": "ExternalIdentifier", "externalIdentifierType": "urlScheme", "identifier": url}],
    }
    if is_source:
        file_element["software_additionalPurpose"] = ["source"]
    if upload_time := artifact.get("upload-time"):
        # SPDX 3.0.1 DateTime uses whole seconds. Preserve the original precision in the published lockfile.
        file_element["releaseTime"] = datetime.fromisoformat(upload_time).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = []
    if (size := artifact.get("size")) is not None:
        notes.append(f"Size recorded in uv.lock: {size} bytes.")
    algorithm, _, value = artifact.get("hash", "").partition(":")
    if algorithm and value:
        file_element["verifiedUsing"] = [{"type": "Hash", "algorithm": algorithm.lower(), "hashValue": value}]
    else:
        notes.append("No artifact checksum recorded in uv.lock.")
        graph["stats"]["missingChecksum"].append(file_name)
    if notes:
        file_element["comment"] = " ".join(notes)
    graph["elements"].append(file_element)
    add_relationship(graph, pkg_id, "hasDistributionArtifact", [file_id])
    graph["ids"].add(file_id)


def add_package_artifacts(graph: dict[str, Any], package: dict[str, Any], pkg: dict[str, Any]) -> None:
    """Describe the package's resolution markers and link each locked distribution file."""
    sdist = pkg.get("sdist")
    artifacts = ([sdist] if sdist is not None else []) + pkg.get("wheels", [])
    notes = []
    if markers := pkg.get("resolution-markers"):
        notes.append("Resolution markers (any may apply): " + "; ".join(markers) + ".")
    if not artifacts:
        notes.append("No distribution artifact recorded in uv.lock.")
    if notes:
        package["comment"] = " ".join(notes)
    for index, artifact in enumerate(artifacts):
        add_distribution_artifact(graph, package["spdxId"], artifact, index, is_source=artifact is sdist)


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
    }
    registry = pkg["source"].get("registry")
    if registry:
        package["software_packageUrl"] = pypi_purl(name, version, registry)
        package["software_sourceInfo"] = f"Registry recorded in uv.lock: {registry}."
    if dist is not None and (summary := metadata_value(dist, "Summary")):
        package["summary"] = summary
    download_url = artifact_download_url(pkg)
    if download_url:
        package["software_downloadLocation"] = download_url
    if dist is not None and (author_ids := add_library_agents(graph, dist)):
        package["originatedBy"] = author_ids
    add_package_artifacts(graph, package, pkg)
    graph["elements"].append(package)
    expression = license_expression(dist)
    if expression is not None:
        license_id = add_license_expression(graph, expression)
        add_relationship(graph, pkg_id, "hasDeclaredLicense", [license_id], "From matching installed distribution metadata.")
        graph["stats"]["packagesWithConcreteLicense"] += 1
    add_relationship(
        graph, pkg_id, "hasConcludedLicense", [NO_ASSERTION_LICENSE], "Distribution files were not analyzed for licensing."
    )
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
    for pkg in packages:
        add_library(graph, pkg, distributions.get(package_id(graph["base"], pkg)))
    graph["stats"]["agents"] = len(graph["agents"])


def validate_references(graph: dict[str, Any]) -> None:
    """Fail fast on dangling references or duplicate spdxIds."""
    ids: set[str] = set()
    for element in graph["elements"]:
        element_id = element.get("spdxId") or element.get("@id")
        if element_id in ids:
            msg = f"Duplicate SPDX identifier {element_id}"
            raise ValueError(msg)
        if element_id:
            ids.add(element_id)

    for element in graph["elements"]:
        element_id = element.get("spdxId") or element.get("@id")
        targets = [element.get("creationInfo"), element.get("from"), *element.get("to", [])]
        for field in ("createdBy", "originatedBy", "rootElement", "element"):
            targets.extend(element.get(field, []))
        for target in targets:
            if target and target not in ids and target != NO_ASSERTION_LICENSE:
                msg = f"Dangling reference {target} in {element_id or '?'}"
                raise ValueError(msg)


def add_document_elements(graph: dict[str, Any], root_id: str, name: str) -> None:
    """Collect all generated elements into a source SBOM and its SPDX document."""
    sbom_id = f"{graph['base']}#sbom"
    graph["ids"].add(sbom_id)
    graph["elements"].append(
        {
            "type": "software_Sbom",
            "spdxId": sbom_id,
            "creationInfo": CREATION_INFO_ID,
            "name": name,
            "software_sbomType": ["source"],
            "description": (
                "Inventory of the universal uv.lock resolution, including platform and Python variants, runtime dependencies, "
                "optional extras such as development and packaging tools, and their recorded distribution files. "
                "Dependency links retain environment markers and extra activation from the lockfile. "
                "The source archive contains tracked files; the accompanying lockfile captures the dependency resolution. "
                "Installed metadata, when available, supplies package summaries and declared licenses."
            ),
            "comment": "Scope is the universal source resolution. Installed and packaged component sets vary by build.",
            "rootElement": [root_id],
            "element": sorted(graph["ids"] - {sbom_id}),
        }
    )
    graph["elements"].append(
        {
            "type": "SpdxDocument",
            "spdxId": graph["base"],
            "name": name,
            "creationInfo": CREATION_INFO_ID,
            "rootElement": [sbom_id],
            "element": sorted(graph["ids"]),
            "profileConformance": ["core", "software"],
        }
    )


def print_summary(graph: dict[str, Any], out: Path, package_count: int) -> None:
    """Report the generated inventory and artifacts missing a locked checksum."""
    stats = graph["stats"]
    print(f"Wrote {out}")
    print(f"  graph elements: {len(graph['elements'])}")
    print(f"  packages: {package_count} | agents: {stats['agents']}")
    print(f"  dependencies with declared license expressions: {stats['packagesWithConcreteLicense']}")
    missing_checksums: list[str] = stats["missingChecksum"]
    if missing_checksums:
        print(f"  artifacts without a checksum in uv.lock: {', '.join(missing_checksums)}")


def main() -> None:
    """Write the SPDX 3.0.1 JSON SBOM and print a summary."""
    lock_bytes = LOCK.read_bytes()
    locked_packages = tomllib.loads(lock_bytes.decode("utf-8"))["package"]
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    root_pkg = next(
        p for p in locked_packages if p["name"] == "ardupilot-methodic-configurator" and p["source"].get("editable") == "."
    )
    root_pkg["version"] = __version__
    packages_by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in locked_packages:
        packages_by_name.setdefault(pkg["name"], []).append(pkg)
    graph: dict[str, Any] = {
        "base": f"https://github.com/ArduPilot/MethodicConfigurator/sbom/{uuid.uuid4()}",
        "elements": [],
        "ids": set(),
        "agents": {},
        "packages_by_name": packages_by_name,
        "stats": {"packagesWithConcreteLicense": 0, "agents": 0, "missingChecksum": []},
    }

    person_id = build_creator_elements(graph, project)
    root_id = package_id(graph["base"], root_pkg)
    output_stem = build_root_elements(graph, project, person_id, root_id)
    lock_filename = f"{output_stem}-dependencies.uv.lock"
    add_lockfile(graph, root_id, lock_filename, lock_bytes)
    build_libraries(graph, [pkg for pkg in locked_packages if pkg is not root_pkg])
    add_package_dependencies(graph, root_id, root_pkg)
    add_document_elements(graph, root_id, f"{output_stem} Source SBOM")
    validate_references(graph)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / lock_filename).write_bytes(lock_bytes)
    out = OUT_DIR / f"{output_stem}-sbom.spdx.json"
    document = {"@context": SPDX_CONTEXT, "@graph": graph["elements"]}
    out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print_summary(graph, out, len(locked_packages))


if __name__ == "__main__":
    main()
