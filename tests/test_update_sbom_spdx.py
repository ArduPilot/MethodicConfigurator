#!/usr/bin/env python3
"""
Regression tests for the SPDX source SBOM generator.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import hashlib
import json
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts import update_sbom_spdx as sbom
from tests.script_loading_helper import load_script_module


@pytest.fixture(scope="module", name="sbom_elements")
def fixture_sbom_elements(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    """Generate an SBOM from a lockfile with extras and two sources for one release."""
    script = load_script_module(Path(__file__).resolve().parents[1] / "scripts" / "update_sbom_spdx.py")
    work = tmp_path_factory.mktemp("source-sbom")
    lock = work / "uv.lock"
    lock.write_text(
        """
[[package]]
name = "ardupilot-methodic-configurator"
source = { editable = "." }
dependencies = [
    { name = "httpx2", extra = ["socks"] },
    { name = "matplotlib" },
    { name = "variant", version = "1.0", source = { registry = "https://example.org/a" } },
]

[package.optional-dependencies]
win-dist = [{ name = "variant", version = "1.0", source = { registry = "https://example.org/b" } }]

[[package]]
name = "httpx2"
version = "99.0"
source = { registry = "https://example.org/a" }

[package.optional-dependencies]
socks = [{ name = "socksio" }]

[[package]]
name = "matplotlib"
version = "3.11.2"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "socksio"
version = "99.0"
source = { registry = "https://example.org/a" }

[[package]]
name = "variant"
version = "1.0"
source = { registry = "https://example.org/a" }
resolution-markers = ["sys_platform == 'win32'"]

[[package.wheels]]
url = "https://example.org/a/variant-1.0-py3-none-any.whl"
hash = "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
size = 3
upload-time = "2026-01-01T00:00:00.123Z"

[[package]]
name = "variant"
version = "1.0"
source = { registry = "https://example.org/b" }
wheels = [{ url = "https://example.org/b/variant-1.0-py3-none-any.whl" }]
""",
        encoding="utf-8",
    )
    dist = work / "httpx2-99.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: httpx2\nVersion: 99.0\nSummary: Test HTTP client\n"
        "License-Expression: BSD-3-Clause OR MIT\nAuthor-email: HTTPX2 maintainers <maintainers@example.org>\n",
        encoding="utf-8",
    )
    matplotlib_dist = work / "matplotlib-3.11.2.dist-info"
    matplotlib_dist.mkdir()
    (matplotlib_dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: matplotlib\nVersion: 3.11.2\n"
        "Author: John D. Hunter, Michael Droettboom\nAuthor-email: Unknown <matplotlib-users@python.org>\n",
        encoding="utf-8",
    )
    # Use synthetic source metadata so the SPDX graph tests can run without a Git checkout.
    archive = ("fixture-src.tar.gz", "a" * 128, "b" * 64)
    git_outputs = {
        ("rev-parse", "HEAD"): "c" * 40,
        ("tag", "--points-at", "c" * 40): f"v{script.__version__}",
        ("status", "--porcelain", "--untracked-files=no"): "",
    }
    build_archive = Mock(return_value=archive)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.syspath_prepend(str(work))
        monkeypatch.setattr(script, "LOCK", lock)
        monkeypatch.setattr(script, "OUT_DIR", work)
        monkeypatch.setattr(script, "build_source_archive", build_archive)
        monkeypatch.setattr(script, "git_output", lambda args: git_outputs[tuple(args)])
        script.main()
    document = json.loads(next(work.glob("*.spdx.json")).read_text(encoding="utf-8"))
    build_archive.assert_called_once_with(
        f"ardupilot_methodic_configurator-{script.__version__}", git_outputs["rev-parse", "HEAD"]
    )
    manifest = next(element for element in document["@graph"] if element.get("software_primaryPurpose") == "manifest")
    assert (work / manifest["name"]).read_bytes() == lock.read_bytes()
    return list(document["@graph"])


def test_sbom_links_dependencies_activated_by_extras(sbom_elements: list[dict[str, Any]]) -> None:
    """
    Trace dependencies provided by extras in the lockfile.

    GIVEN: The app requests the socks extra and offers a Windows distribution extra.
    WHEN: A source SBOM is generated for the universal lockfile.
    THEN: Readers can trace extra activation and follow both optional dependencies.
    """
    packages = {element["name"]: element["spdxId"] for element in sbom_elements if element["type"] == "software_Package"}
    root_id = packages["ardupilot_methodic_configurator"]
    http_id = packages["httpx2"]

    assert any(
        element.get("relationshipType") == "dependsOn"
        and element["from"] == root_id
        and http_id in element["to"]
        and "Enables target extras: socks." in element["comment"]
        for element in sbom_elements
    )
    assert any(
        element.get("relationshipType") == "hasOptionalDependency"
        and element["from"] == http_id
        and element["to"] == [packages["socksio"]]
        and "'socks' extra" in element["comment"]
        for element in sbom_elements
    )
    assert any(
        element.get("relationshipType") == "hasOptionalDependency"
        and element["from"] == root_id
        and "'win-dist' extra" in element["comment"]
        for element in sbom_elements
    )


def test_sbom_preserves_license_expressions_and_identifies_unknown_licenses(sbom_elements: list[dict[str, Any]]) -> None:
    """
    Publish standardized licenses and identify unavailable license information.

    GIVEN: One installed dependency supplies a modern license expression and another has no metadata.
    WHEN: A source SBOM is generated for the locked versions.
    THEN: The declaration is preserved and the SPDX graph makes no independent license conclusion.
    """
    elements = {element["spdxId"]: element for element in sbom_elements if "spdxId" in element}
    declared = {
        elements[element["from"]]["name"]: element["to"][0]
        for element in sbom_elements
        if element.get("relationshipType") == "hasDeclaredLicense"
    }
    concluded = {
        elements[element["from"]]["name"]: element["to"][0]
        for element in sbom_elements
        if element.get("relationshipType") == "hasConcludedLicense"
    }

    assert elements[declared["httpx2"]]["simplelicensing_licenseExpression"] == "BSD-3-Clause OR MIT"
    assert elements[declared["ardupilot_methodic_configurator"]]["simplelicensing_licenseExpression"] == "GPL-3.0-or-later"
    assert "socksio" not in declared
    assert concluded["httpx2"] == concluded["socksio"] == "expandedlicensing_NoAssertionLicense"
    assert next(element for element in sbom_elements if element.get("name") == "httpx2")["summary"] == "Test HTTP client"


def test_sbom_credits_collective_author_as_an_agent(sbom_elements: list[dict[str, Any]]) -> None:
    """
    Credit a collective author without classifying it as a person.

    GIVEN: A dependency lists its maintainers as the author in its installed metadata.
    WHEN: The SBOM is generated.
    THEN: The package credits the team as an Agent and preserves its email address.
    """
    package = next(element for element in sbom_elements if element.get("name") == "httpx2")
    (author_id,) = package["originatedBy"]
    author = next(element for element in sbom_elements if element.get("spdxId") == author_id)

    assert author["type"] == "Agent"
    assert author["name"] == "HTTPX2 maintainers"
    assert author["externalIdentifier"][0]["identifier"] == "maintainers@example.org"


def test_sbom_credits_authors_alongside_a_placeholder_mailbox(sbom_elements: list[dict[str, Any]]) -> None:
    """
    Preserve the credit and contact details published by matplotlib.

    GIVEN: Matplotlib lists two authors and a shared mailbox labeled Unknown.
    WHEN: The SBOM is generated from the installed metadata.
    THEN: The package links to each author separately and preserves the shared mailbox.
    """
    package = next(element for element in sbom_elements if element.get("name") == "matplotlib")
    agents = {element["spdxId"]: element for element in sbom_elements if element["type"] == "Agent"}
    authors = {agents[agent_id]["name"]: agents[agent_id] for agent_id in package["originatedBy"]}

    assert set(authors) == {"John D. Hunter", "Michael Droettboom", "Unknown"}
    assert "externalIdentifier" not in authors["John D. Hunter"]
    assert "externalIdentifier" not in authors["Michael Droettboom"]
    assert authors["Unknown"]["externalIdentifier"][0]["identifier"] == "matplotlib-users@python.org"


def test_sbom_keeps_variants_and_their_artifacts_distinct(sbom_elements: list[dict[str, Any]]) -> None:
    """
    Follow package and artifact links to the requested registry.

    GIVEN: Two lock entries have the same version and wheel filename across separate registries.
    WHEN: The app's base install and its Windows extra reference different sources.
    THEN: Each dependency link identifies the correct package variant and distribution file.
    """
    elements = {element["spdxId"]: element for element in sbom_elements if "spdxId" in element}
    variants = {
        element["software_downloadLocation"]: element["spdxId"]
        for element in sbom_elements
        if element.get("name") == "variant"
    }
    first = variants["https://example.org/a/variant-1.0-py3-none-any.whl"]
    second = variants["https://example.org/b/variant-1.0-py3-none-any.whl"]
    distribution_files = {
        element["from"]: elements[element["to"][0]]
        for element in sbom_elements
        if element.get("relationshipType") == "hasDistributionArtifact"
    }
    targets = {
        (element["relationshipType"], target)
        for element in sbom_elements
        if element.get("relationshipType") in {"dependsOn", "hasOptionalDependency"}
        and elements[element["from"]]["name"] == "ardupilot_methodic_configurator"
        for target in element["to"]
    }

    assert first != second
    assert elements[first]["software_packageUrl"] == "pkg:pypi/variant@1.0?repository_url=https:%2F%2Fexample.org%2Fa"
    assert elements[first]["software_packageUrl"] != elements[second]["software_packageUrl"]
    assert "sys_platform == 'win32'" in elements[first]["comment"]
    assert ("dependsOn", first) in targets
    assert ("hasOptionalDependency", second) in targets
    assert distribution_files[first]["spdxId"] != distribution_files[second]["spdxId"]
    assert distribution_files[first]["verifiedUsing"] == [
        {
            "type": "Hash",
            "algorithm": "sha256",
            "hashValue": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        }
    ]
    assert distribution_files[second]["software_primaryPurpose"] == "archive"
    assert "No artifact checksum recorded" in distribution_files[second]["comment"]
    assert distribution_files[first]["releaseTime"] == "2026-01-01T00:00:00Z"
    assert "3 bytes" in distribution_files[first]["comment"]
    assert distribution_files[second]["externalIdentifier"][0]["identifier"] == elements[second]["software_downloadLocation"]


def test_sbom_links_the_input_lockfile_to_the_application(
    sbom_elements: list[dict[str, Any]], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """
    Verify the dependency resolution published with the source SBOM.

    GIVEN: The input lockfile is generated separately from the source archive.
    WHEN: The application package describes its dependency manifest.
    THEN: The manifest links to a published copy of the input and verifies its checksum.
    """
    elements = {element["spdxId"]: element for element in sbom_elements if "spdxId" in element}
    link = next(element for element in sbom_elements if element.get("relationshipType") == "hasDependencyManifest")
    manifest = elements[link["to"][0]]
    lock_copy = next(tmp_path_factory.getbasetemp().glob(f"source-sbom*/{manifest['name']}"))

    assert elements[link["from"]]["name"] == "ardupilot_methodic_configurator"
    assert manifest["verifiedUsing"] == [
        {"type": "Hash", "algorithm": "sha256", "hashValue": hashlib.sha256(lock_copy.read_bytes()).hexdigest()}
    ]


@pytest.fixture(name="source_lock")
def fixture_source_lock(tmp_path: Path) -> Path:
    """Create a lockfile and installed metadata for one dependency."""
    lock = tmp_path / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "ardupilot-methodic-configurator"\nversion = "0.0.0"\nsource = { editable = "." }\n'
        'dependencies = [{ name = "example-dependency" }]\n'
        '[[package]]\nname = "example-dependency"\nversion = "1.2.3"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    dist_info = tmp_path / "example_dependency-1.2.3.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Name: example-dependency\nVersion: 1.2.3\nLicense: CC0-1.0\n"
        'Author-email: "Doe, Jane" <jane@example.com>, joe@example.com, joe@example.com\n',
        encoding="utf-8",
    )
    return lock


def assert_dependency_metadata(elements: list[dict[str, Any]]) -> None:
    """Verify author mailboxes and the declared legacy license in the SBOM."""
    dependency = next(element for element in elements if element.get("name") == "example-dependency")
    authors = {element["spdxId"]: element for element in elements if element["type"] == "Agent"}
    assert [
        (authors[agent]["name"], authors[agent]["externalIdentifier"][0]["identifier"]) for agent in dependency["originatedBy"]
    ] == [("Doe, Jane", "jane@example.com"), ("joe@example.com", "joe@example.com")]
    declared_license = next(
        element["to"][0]
        for element in elements
        if element.get("relationshipType") == "hasDeclaredLicense" and element["from"] == dependency["spdxId"]
    )
    license_element = next(element for element in elements if element.get("spdxId") == declared_license)
    assert license_element["simplelicensing_licenseExpression"] == "CC0-1.0"


def clear_git_repository_environment(monkeypatch: pytest.MonkeyPatch, local_env_vars: str) -> None:
    """Remove settings a Git hook may have exported for the outer repository."""
    for name in local_env_vars.splitlines():
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("release", [False, True], ids=["development", "release"])
def test_source_sbom_identifies_commit_and_preserves_shebang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_lock: Path, release: bool
) -> None:
    """
    Verify source artifact identity and portability.

    GIVEN: A repository configured for CRLF checkout at a release tag or a later commit
    WHEN: The source SBOM is generated
    THEN: The archive preserves executable script bytes and the artifacts identify the correct build
    """
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required to build the source archive")

    def run_git(*args: str) -> str:
        return subprocess.check_output([git, *args], cwd=tmp_path, text=True).strip()  # noqa: S603

    # Given
    clear_git_repository_environment(monkeypatch, run_git("rev-parse", "--local-env-vars"))
    run_git("init", "--quiet")
    run_git("config", "core.autocrlf", "true")
    script = b"#!/bin/bash\nexit 0\n"
    (tmp_path / "setup.sh").write_bytes(script)
    run_git("add", "--chmod=+x", "setup.sh")
    run_git("config", "user.name", "Test")
    run_git("config", "user.email", "test@example.com")
    run_git("commit", "--no-gpg-sign", "-m", "Source")
    run_git("tag", "--no-sign", "-m", "Release", f"v{sbom.__version__}")
    if not release:
        run_git("commit", "--no-gpg-sign", "--allow-empty", "-m", "Development snapshot")
    revision = run_git("rev-parse", "HEAD")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sbom, "ROOT", tmp_path)
    monkeypatch.setattr(sbom, "LOCK", source_lock)
    monkeypatch.setattr(sbom, "OUT_DIR", tmp_path / "sbom")

    # When
    sbom.main()

    # Then
    stem = f"ardupilot_methodic_configurator-{sbom.__version__}"
    if not release:
        stem += f"-g{revision[:12]}"
    with tarfile.open(sbom.OUT_DIR / f"{stem}-src.tar.gz") as archive:
        member = archive.getmember(f"{stem}/setup.sh")
        archived_script = archive.extractfile(member)
        assert archived_script is not None
        with archived_script:
            assert archived_script.read() == script
        assert member.mode & 0o111 == 0o111
    assert (sbom.OUT_DIR / f"{stem}-dependencies.uv.lock").read_bytes() == source_lock.read_bytes()
    elements = json.loads((sbom.OUT_DIR / f"{stem}-sbom.spdx.json").read_text(encoding="utf-8"))["@graph"]
    root = next(element for element in elements if element.get("software_primaryPurpose") == "application")
    assert revision in root["software_sourceInfo"]
    expected_purl = f"pkg:pypi/ardupilot-methodic-configurator@{sbom.__version__}" if release else None
    assert root.get("software_packageUrl") == expected_purl
    assert_dependency_metadata(elements)


@pytest.mark.parametrize("missing", ["urn:example:package", sbom.CREATION_INFO_ID])
def test_spdx_rejects_references_to_dropped_elements(missing: str) -> None:
    """
    Reject dangling references to both SPDX elements and CreationInfo.

    GIVEN: A graph that references an element dropped from the emitted output
    WHEN: The graph's references are validated
    THEN: Validation reports the missing target
    """
    # Given
    pkg_id = "urn:example:package"
    elements: list[dict[str, Any]] = [
        {"@id": sbom.CREATION_INFO_ID, "type": "CreationInfo"},
        {"spdxId": pkg_id, "type": "software_Package", "creationInfo": sbom.CREATION_INFO_ID},
        {
            "spdxId": "urn:example:sbom",
            "type": "software_Sbom",
            "creationInfo": sbom.CREATION_INFO_ID,
            "rootElement": [pkg_id],
        },
    ]
    graph = {
        "elements": [element for element in elements if (element.get("spdxId") or element.get("@id")) != missing],
        "ids": {pkg_id, "urn:example:sbom"},
    }

    # When / Then
    with pytest.raises(ValueError, match=f"Dangling reference {missing}"):
        sbom.validate_references(graph)
