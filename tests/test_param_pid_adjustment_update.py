#!/usr/bin/env python3

"""
Tests for the param_pid_adjustment_update.py file.

Updates the PID adjustment parameters to be factor of the corresponding autotuned or optimized parameters.

Usage:
    ./param_pid_adjustment_update.py -d /path/to/directory optimized_parameter_file.param

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import os
import tempfile
import unittest

import pytest

from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.param_pid_adjustment_update import (
    load_param_file_with_content,
    ranged_type,
    update_pid_adjustment_params,
)


class TestRangedType(unittest.TestCase):
    """Test cases for validating the ranged_type function."""

    def test_valid_input(self) -> None:
        assert ranged_type(int, 1, 10)(5) == 5
        assert ranged_type(float, 0.1, 1.2)(0.5) == 0.5

    def test_invalid_input(self) -> None:
        with pytest.raises(argparse.ArgumentTypeError) as cm:
            ranged_type(int, 1, 10)(15)
        assert cm.value.args[0] == "must be within [1, 10]"
        with pytest.raises(argparse.ArgumentTypeError) as cm:
            ranged_type(float, 0.1, 1.2)(1.5)
        assert cm.value.args[0] == "must be within [0.1, 1.2]"
        with pytest.raises(argparse.ArgumentTypeError) as cm:
            ranged_type(float, 0.1, 1.2)("sf")
        assert cm.value.args[0] == "must be a valid <class 'float'>"


class TestLoadParamFileIntoDict(unittest.TestCase):
    """Test cases for validating the LoadParamFileIntoDict class."""

    def setUp(self) -> None:
        # The directory lifetime spans the whole unittest method.
        self.temp_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.param_file = os.path.join(self.temp_directory.name, "temp.param")

    def test_valid_input(self) -> None:
        # Create a temporary file with valid parameter data
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 1.0\n")
            f.write("# PARAM2 2.0\n")
            f.write("PARAM3 3.0 # Comment\n")

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert len(params) == 2
        assert params["PARAM1"].value == 1.0
        assert params["PARAM3"].value == 3.0

    def test_user_can_load_utf16_parameter_file_with_content(self) -> None:
        """
        User can load a UTF-16 parameter file while retaining its header content.

        GIVEN: A valid UTF-16 parameter file with a comment header
        WHEN: The PID adjustment loader reads the file
        THEN: Parameters and stripped source lines are returned
        """
        with open(self.param_file, "wb") as f:
            f.write("# HEADER\r\nPARAM1,1.0  # Comment\r\n".encode("utf-16"))

        params, content = load_param_file_with_content(self.param_file)

        assert params == {"PARAM1": Par(1.0, "Comment")}
        assert content == ["# HEADER", "PARAM1,1.0  # Comment"]

    def test_user_can_load_utf32_parameter_file_with_content(self) -> None:
        """
        User can load a UTF-32 parameter file while retaining its header content.

        GIVEN: A valid UTF-32 parameter file with a comment header
        WHEN: The PID adjustment loader reads the file
        THEN: Parameters and stripped source lines are returned
        """
        with open(self.param_file, "wb") as f:
            f.write("# HEADER\r\nPARAM1,1.0  # Comment\r\n".encode("utf-32"))

        params, content = load_param_file_with_content(self.param_file)
        assert params == {"PARAM1": Par(1.0, "Comment")}
        assert content == ["# HEADER", "PARAM1,1.0  # Comment"]

    def test_invalid_input(self) -> None:
        # Create a temporary file with invalid parameter data
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 1.0\n")
            f.write("PARAM2\n")  # Missing value
            f.write("PARAM3 3.0 # Invalid comment\n")

            # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert "Missing parameter-value separator:" in str(cm.value)

    def test_empty_file(self) -> None:
        # Create an empty temporary file
        with open(self.param_file, "w", encoding="utf-8") as _f:
            pass

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert len(params) == 0

    def test_only_comments(self) -> None:
        # Create a temporary file with only comments
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("# Comment 1\n")
            f.write("# Comment 2\n")

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert len(params) == 0

    def test_missing_value(self) -> None:
        # Create a temporary file with a missing value
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1\n")

        # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert cm.value.args[0] == f"Missing parameter-value separator: PARAM1 in {self.param_file} line 1"

    def test_space_separator(self) -> None:
        # Create a temporary file with a space as the separator
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 1.0\n")

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert params["PARAM1"].value == 1.0

    def test_comma_separator(self) -> None:
        # Create a temporary file with a comma as the separator
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.0\n")

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert params["PARAM1"].value == 1.0

    def test_tab_separator(self) -> None:
        # Create a temporary file with a tab as the separator
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1\t1.0\n")

        # Call the function and check the result
        params, _ = load_param_file_with_content(self.param_file)
        assert params["PARAM1"].value == 1.0

    def test_invalid_characters(self) -> None:
        # Create a temporary file with invalid characters in the parameter name
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM-1 1.0\n")

        # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert cm.value.args[0] == f"Invalid characters in parameter name PARAM-1 in {self.param_file} line 1"

    def test_long_parameter_name(self) -> None:
        # Create a temporary file with a too long parameter name
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAMETER_THAT_IS_TOO_LONG 1.0\n")

        # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert cm.value.args[0] == f"Too long parameter name: PARAMETER_THAT_IS_TOO_LONG in {self.param_file} line 1"

    def test_invalid_value(self) -> None:
        # Create a temporary file with an invalid value
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 VALUE\n")

        # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert cm.value.args[0] == f"Invalid parameter value VALUE in {self.param_file} line 1"

    def test_duplicated_parameter(self) -> None:
        # Create a temporary file with duplicated parameters
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 1.0\n")
            f.write("PARAM1 2.0\n")

        # Call the function and check that it raises an exception
        with pytest.raises(SystemExit) as cm:
            load_param_file_with_content(self.param_file)
        assert cm.value.args[0] == f"Duplicated parameter PARAM1 in {self.param_file} line 2"

    def tearDown(self) -> None:
        self.temp_directory.cleanup()


class TestExportToParam(unittest.TestCase):
    """Test cases for validating the ExportToParam class."""

    def setUp(self) -> None:
        # The directory lifetime spans the whole unittest method.
        self.temp_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.param_file = os.path.join(self.temp_directory.name, "temp.param")
        self.output_file = os.path.join(self.temp_directory.name, "output.param")

    def test_valid_input(self) -> None:
        # Create a temporary file with valid parameter data
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1 1.0\n")
            f.write("PARAM2 2.0\n")
            f.write("PARAM3 3.0 # Comment\n")

        # Load the parameters into a dictionary
        params, _ = load_param_file_with_content(self.param_file)

        # Export the parameters to a file
        params.export_to_param(self.output_file)

        # Check the contents of the output file
        with open(self.output_file, encoding="utf-8") as f:
            output = f.read()
        assert output == "PARAM1,1\nPARAM2,2\nPARAM3,3  # Comment\n"

    def test_with_header(self) -> None:
        # Create a temporary file with valid parameter data
        with open(self.param_file, "w", encoding="utf-8") as f:
            f.write("# HEADER\n")
            f.write("PARAM1 1.0\n")
            f.write("PARAM2 2.0\n")
            f.write("PARAM3 3.0\n")

        # Load the parameters into a dictionary
        params, _ = load_param_file_with_content(self.param_file)

        # Export the parameters to a file, including the header
        params.export_to_param(self.output_file, content_header=["# HEADER"])

        # Check the contents of the output file
        with open(self.output_file, encoding="utf-8") as f:
            output = f.read()
        assert output == "# HEADER\nPARAM1,1\nPARAM2,2\nPARAM3,3\n"

    def tearDown(self) -> None:
        self.temp_directory.cleanup()


class TestUpdatePidAdjustmentParams(unittest.TestCase):
    """Test cases for validating the UpdatePidAdjustmentParams class."""

    def setUp(self) -> None:
        # Create a directory for the test files
        # The directory lifetime spans the whole unittest method.
        self.test_directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.test_dir = self.test_directory.name
        # Create a default, adjustment and optimized parameter file for testing
        self.default_param_file = os.path.join(self.test_dir, "00_default.param")
        self.adjustment_param_file = os.path.join(self.test_dir, "27_optional_pid_adjustment.param")
        self.optimized_param_file = os.path.join(self.test_dir, "optimized_parameter_file.param")
        with open(self.default_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.0\nPARAM2,2.0\nPARAM3,3.0\n")
        with open(self.adjustment_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.5\nPARAM2,2.5\nPARAM3,3.5\n")
        with open(self.optimized_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.5\nPARAM2,2.5\nPARAM3,3.5\n")

    def test_user_can_update_pid_gains_in_a_legacy_project(self) -> None:
        """
        Projects that retain the earlier step numbering still support PID adjustment.

        GIVEN: A project with the PID adjustment file at step 23
        WHEN: The user applies optimized gains
        THEN: The existing file is selected and gains receive the requested adjustment
        """
        legacy_path = os.path.join(self.test_dir, "23_optional_pid_adjustment.param")
        os.rename(self.adjustment_param_file, legacy_path)

        parameters, filename, _header = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )

        assert filename == legacy_path
        assert parameters["PARAM1"].value == pytest.approx(0.75)

    def test_user_can_update_pid_gains_in_the_current_heli_step(self) -> None:
        """
        Heli's renumbered PID adjustment step receives optimized gains.

        GIVEN: A Heli project with the PID adjustment file at step 40
        WHEN: The user applies optimized gains
        THEN: The current Heli file is selected and receives the requested adjustment
        """
        heli_path = os.path.join(self.test_dir, "40_optional_pid_adjustment.param")
        os.rename(self.adjustment_param_file, heli_path)

        parameters, filename, _header = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )

        assert filename == heli_path
        assert parameters["PARAM1"].value == pytest.approx(0.75)

    def test_user_can_reload_the_adjusted_file_when_it_has_no_comment_header(self) -> None:
        """
        A PID adjustment file without a comment header is still valid after an update.

        GIVEN: A PID adjustment file that starts directly with parameters, like the vehicle templates
        WHEN: The user applies optimized gains and the result is saved to the same file
        THEN: Each parameter is written once, with its adjusted value, and the file can be loaded again
        """
        parameters, filename, header = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )
        ParDict(parameters).export_to_param(filename, content_header=header)

        reloaded = ParDict.from_file(filename)
        assert {name: par.value for name, par in reloaded.items()} == {"PARAM1": 0.75, "PARAM2": 1.25, "PARAM3": 1.75}

    def test_user_keeps_the_comment_header_of_the_adjusted_file(self) -> None:
        """
        The comment header of the PID adjustment file survives an update.

        GIVEN: A PID adjustment file with a two-line comment header
        WHEN: The user applies optimized gains
        THEN: Only the two comment lines are kept as the header
        """
        with open(self.adjustment_param_file, "w", encoding="utf-8") as f:
            f.write("# PID adjustment\n# second line\nPARAM1,1.5\nPARAM2,2.5\nPARAM3,3.5\n")

        _parameters, _filename, header = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )

        assert header == ["# PID adjustment", "# second line"]

    def test_all_parameters_present(self) -> None:
        # Remove a parameter from the default parameter file
        with open(self.default_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.0\nPARAM3,3.0\n")

        # Call the function and expect a SystemExit exception
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)

        # Assert that the error message is as expected
        assert cm.value.args[0] == f"Parameter PARAM2 is not present in {self.default_param_file}"

    def test_parameter_missing_from_default_file(self) -> None:
        # A parameter is missing from the default parameter file
        with open(self.default_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.0\nPARAM3,3.0\n")
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Parameter PARAM2 is not present in {self.default_param_file}"

    def test_parameter_missing_from_optimized_file(self) -> None:
        # A parameter is missing from the optimized parameter file
        with open(self.optimized_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.5\nPARAM3,3.5\n")
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Parameter PARAM2 is not present in {self.optimized_param_file}"

    def test_empty_files(self) -> None:
        # Both the default and optimized parameter files are empty
        with open(self.default_param_file, "w", encoding="utf-8") as _f:  # F841
            pass
        with open(self.optimized_param_file, "w", encoding="utf-8") as _f:
            pass
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Failed to load default parameters from {self.default_param_file}"

    def test_empty_default_file(self) -> None:
        # Create an empty default parameter file
        with open(self.default_param_file, "w", encoding="utf-8") as _f:
            pass
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Failed to load default parameters from {self.default_param_file}"

    def test_empty_optimized_file(self) -> None:
        # Create an empty optimized parameter file
        with open(self.optimized_param_file, "w", encoding="utf-8") as _f:
            pass
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Failed to load optimized parameters from {self.optimized_param_file}"

    def test_empty_adjustment_file(self) -> None:
        # Create an empty adjustment parameter file
        with open(self.adjustment_param_file, "w", encoding="utf-8") as _f:
            pass
        with pytest.raises(SystemExit) as cm:
            update_pid_adjustment_params(self.test_dir, os.path.basename(self.optimized_param_file), 0.5)
        assert cm.value.args[0] == f"Failed to load PID adjustment parameters from {self.adjustment_param_file}"

    def test_zero_default_value(self) -> None:
        # Set a parameter in the default parameter file to zero
        with open(self.default_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,0.0\nPARAM2,2.0\nPARAM3,3.0\n")

        # Call the function
        pid_adjustment_params_dict, _pid_adjustment_file_path, _content_header = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )

        # Assert that the PID adjustment parameter value is zero
        assert pid_adjustment_params_dict["PARAM1"].value == 0

    def test_update_comment(self) -> None:
        # Set a parameter in the default parameter file
        with open(self.default_param_file, "w", encoding="utf-8") as f:
            f.write("PARAM1,1.0\nPARAM2,2.0\nPARAM3,3.0\n")

        # Call the function
        pid_adjustment_params_dict, _, _ = update_pid_adjustment_params(
            self.test_dir, os.path.basename(self.optimized_param_file), 0.5
        )

        # Assert that the comment is updated correctly
        assert pid_adjustment_params_dict["PARAM1"].comment == " = 0.75 * (1 default)"

    def tearDown(self) -> None:
        self.test_directory.cleanup()


if __name__ == "__main__":
    unittest.main()
