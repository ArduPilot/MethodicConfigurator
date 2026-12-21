#!/usr/bin/env python3

"""
Tests for log-analysis backend orchestration.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from pathlib import Path
from typing import Any

import numpy as np
from pytest_mock import MockerFixture

from ardupilot_methodic_configurator import backend_bin_log
from ardupilot_methodic_configurator.log_analysis import backend_log_analysis
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_file
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData, MessageSchema
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterChange, ParameterHistory


def test_analyze_log_file_loads_inputs_and_builds_context(monkeypatch: Any) -> None:  # noqa: ANN401
    """Backend orchestration should load the log and pass loaded project data into the pure analyzer."""
    log_data = LogData()
    log_data.vehicle_type = "ArduCopter"
    log_data.firmware_version = (4, 6, 3)
    log_data.add_message_columns(
        "PARM",
        np.array(
            [(1.0, "LOG_BITMASK", 5.0), (2.0, "LOG_BITMASK", 7.0)],
            dtype=[("TimeUS", "f8"), ("Name", "U16"), ("Value", "f8")],
        ),
        # pylint: disable=duplicate-code
        MessageSchema(
            name="PARM",
            msg_type=1,
            length=1,
            format="QNf",
            fields=["TimeUS", "Name", "Value"],
            stored_units=["s", "", ""],
            scaled_units=["s", "", ""],
            multipliers=[None, None, None],
            multipliers_applied_at_ingest=[False, False, False],
            records=2,
        ),
        # pylint: enable=duplicate-code
    )
    log_data.parameter_history = ParameterHistory(
        {"LOG_BITMASK": 5.0},
        {"LOG_BITMASK": (ParameterChange(2.0, 7.0),)},
    )

    sentinel_summary = object()

    def progress_callback(_current: int, _total: int) -> None:
        pass

    seen: dict[str, Any] = {}

    def fake_extract_log(_filepath: str, progress_callback: object | None = None) -> LogData:
        seen["progress_callback"] = progress_callback
        return log_data

    monkeypatch.setattr(backend_log_analysis, "extract_log", fake_extract_log)

    def fake_validate(
        log_vehicle_type: str,
        log_version: tuple[int, int, int],
        project_type: object,
        project_version: object,
    ) -> None:
        seen["validate"] = (log_vehicle_type, log_version, project_type, project_version)

    def fake_analyze(
        received_log_data: LogData, context: backend_log_analysis.LogAnalysisContext, *, check_cancelled: None
    ) -> object:
        assert check_cancelled is None
        seen["log_data"] = received_log_data
        seen["context"] = context
        return sentinel_summary

    monkeypatch.setattr(backend_log_analysis, "validate_log_matches_vehicle", fake_validate)
    monkeypatch.setattr(backend_log_analysis, "analyze_log", fake_analyze)
    monkeypatch.setattr(
        log_data,
        "iter_message_records",
        lambda _message_name: (_ for _ in ()).throw(AssertionError("analysis must reuse first-pass parameter data")),
    )

    summary = analyze_log_file(
        "/fake/log.bin",
        project_vehicle_type="ArduCopter",
        project_firmware_version="4.6.3",
        vehicle_components={"Frame": {}},
        configuration_steps={"05_battery.param": {}},
        apm_doc={"LOG_BITMASK": {}},
        progress_callback=progress_callback,
    )

    assert summary is sentinel_summary
    assert seen["validate"] == ("ArduCopter", (4, 6, 3), "ArduCopter", "4.6.3")
    assert seen["log_data"] is log_data
    assert seen["context"].parameters == {"LOG_BITMASK": 7.0}
    assert seen["context"].parameter_history.value_at("LOG_BITMASK", 1.5) == 5.0
    assert seen["context"].parameter_history.value_at("LOG_BITMASK", 2.0) == 7.0
    assert seen["context"].configuration_steps == {"05_battery.param": {}}
    assert seen["context"].vehicle_components == {"Frame": {}}
    assert seen["context"].apm_doc == {"LOG_BITMASK": {}}
    assert seen["progress_callback"] is progress_callback


def test_log_analysis_reads_a_stable_binary_log_in_two_parsing_passes(mocker: MockerFixture) -> None:
    """
    Analyze a binary log with one sizing pass and one array-fill pass.

    GIVEN: A stable DataFlash log and live extraction progress
    WHEN: The analysis workflow loads the log and builds its summary
    THEN: Extraction sizes and fills the arrays once each, and the summary contains decoded messages
    """
    # Arrange (Given)
    log = Path(__file__).parents[1] / "fixtures" / "backend_log_80k.bin"
    first_pass = mocker.spy(backend_bin_log, "_extract_log_first_pass_uncached")
    second_pass = mocker.spy(backend_bin_log, "_fill_message_arrays")

    # Act (When)
    summary = analyze_log_file(
        str(log),
        project_vehicle_type="",
        project_firmware_version="",
        vehicle_components=None,
        configuration_steps=None,
        apm_doc=None,
        validate_project=False,
        progress_callback=lambda _current, _total: None,
    )

    # Assert (Then)
    first_pass.assert_called_once()
    second_pass.assert_called_once()
    assert summary.total_messages > 0
