#!/usr/bin/env python3
"""
Regression tests for the SPDX source SBOM generator.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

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
        "License-Expression: BSD-3-Clause OR MIT\n",
        encoding="utf-8",
    )
    # Use synthetic source metadata so the SPDX graph tests can run without a Git checkout.
    archive = ("fixture-src.tar.gz", "a" * 128, "b" * 64)
    git_outputs = {
        ("rev-parse", "HEAD"): "c" * 40,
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
    build_archive.assert_called_once_with(script.__version__, git_outputs["rev-parse", "HEAD"])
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
