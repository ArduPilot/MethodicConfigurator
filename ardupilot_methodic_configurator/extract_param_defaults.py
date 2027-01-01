#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK

"""
Extracts parameter values or parameter default values from an ArduPilot .bin log file.

Currently has 95% unit test coverage

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import contextlib
import logging
from pathlib import Path

import argcomplete
from argcomplete.completers import FilesCompleter

from ardupilot_methodic_configurator.backend_bin_log import close_log, open_log
from ardupilot_methodic_configurator.backend_safe_file_io import safe_write
from ardupilot_methodic_configurator.data_model_par_dict import validate_param_name

NO_DEFAULT_VALUES_MESSAGE = (
    "The .bin file contained no parameter default values. Update to a newer ArduPilot firmware version."
)

MAVLINK_SYSID_MAX = 2**24
MAVLINK_COMPID_MAX = 2**8
MAV_PARAM_TYPE_REAL32 = 9


def create_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extracts parameter default values from an ArduPilot .bin log file.")
    parser.add_argument(
        "-f",
        "--format",
        choices=["missionplanner", "mavproxy", "qgcs"],
        default="missionplanner",
        help="Output file format. Default is %(default)s.",
    )
    parser.add_argument(
        "-s",
        "--sort",
        choices=["none", "missionplanner", "mavproxy", "qgcs"],
        default="",
        help="Sort the parameters in the file. Default is the same as the format.",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version="%(prog)s 1.1",
        help="Display version information and exit.",
    )
    parser.add_argument(
        "-i",
        "--sysid",
        type=int,
        default=-1,
        help="System ID for qgcs output format. Default is MAV_SYSID if defined, else SYSID_THISMAV, else 1.",
    )
    parser.add_argument(
        "-c",
        "--compid",
        type=int,
        default=-1,
        help="Component ID for qgcs output format. Default is 1.",
    )
    parser.add_argument(
        "-t",
        "--type",
        choices=["defaults", "values", "non_default_values"],
        default="defaults",
        help="Type of parameter values to extract. Default is %(default)s.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help='Write output to the specified file instead of stdout (use "-" for stdout).',
    )
    parser.add_argument(
        "bin_file",
        help="The ArduPilot .bin log file to read",
    ).completer = FilesCompleter(allowednames=[".bin"])  # type: ignore[attr-defined]

    argcomplete.autocomplete(parser)
    return parser


def parse_arguments(args: list[str] | None = None) -> argparse.Namespace:
    """
    Parses command line arguments for the script.

    Args:
        args: List of command line arguments. Default is None, which means it uses sys.argv.

    Returns:
        Namespace object containing the parsed arguments.

    """
    parser = create_argument_parser()
    parsed_args, _ = parser.parse_known_args(args)

    if parsed_args.sort == "":
        parsed_args.sort = parsed_args.format

    if parsed_args.format != "qgcs":
        if parsed_args.sysid != -1:
            msg = "--sysid parameter is only relevant if --format is qgcs"
            raise SystemExit(msg)
        if parsed_args.compid != -1:
            msg = "--compid parameter is only relevant if --format is qgcs"
            raise SystemExit(msg)

    return parsed_args


def _get_parm_value(m: object, pname: str, param_type: str) -> float | None:
    """
    Extract the float value from a PARM message for the requested param_type.

    Args:
        m: A MAVLink PARM message object.
        pname: The parameter name (used only for log messages).
        param_type: One of 'defaults', 'values', or 'non_default_values'.

    Returns:
        The extracted float value, or None if the message should be skipped.

    """
    if param_type == "defaults":
        default_val = getattr(m, "Default", None)
        if default_val is None:
            logging.debug("PARM message for %s has no Default field; skipping.", pname)
            return None
        try:
            return float(default_val)
        except ValueError as e:
            msg = f"Error converting {default_val} to float"
            raise SystemExit(msg) from e
    if param_type == "values":
        value_val = getattr(m, "Value", None)
        if value_val is None:
            logging.debug("PARM message for %s has no Value field; skipping.", pname)
            return None
        try:
            return float(value_val)
        except ValueError as e:
            msg = f"Error converting {value_val} to float"
            raise SystemExit(msg) from e
    if param_type == "non_default_values":
        value_val = getattr(m, "Value", None)
        default_val = getattr(m, "Default", None)
        if value_val is None or default_val is None or value_val == default_val:
            return None
        try:
            return float(value_val)
        except ValueError as e:
            msg = f"Error converting {value_val} to float"
            raise SystemExit(msg) from e
    msg = f"Invalid type {param_type}"
    raise SystemExit(msg)


def extract_parameter_values(logfile: str, param_type: str = "defaults") -> dict[str, float]:
    """
    Extracts the parameter values from an ArduPilot .bin log file.

    Args:
        logfile: The path to the ArduPilot .bin log file.
        param_type: The type of parameter values to extract. Can be 'defaults', 'values' or 'non_default_values'.

    Returns:
        A dictionary with parameter names as keys and their values as float.

    """
    mlog = open_log(logfile)
    values: dict[str, float] = {}
    try:
        while True:
            m = mlog.recv_match(type=["PARM"])
            if m is None:
                break
            pname = str(m.Name)
            is_valid, error_msg = validate_param_name(pname)
            if not is_valid:
                raise SystemExit(error_msg)
            # parameter names are supposed to be unique
            if pname in values:
                continue
            value = _get_parm_value(m, pname, param_type)
            if value is not None:
                values[pname] = value
    finally:
        close_log(mlog)
    if not values:
        raise SystemExit(NO_DEFAULT_VALUES_MESSAGE)
    return values


def missionplanner_sort(item: str) -> tuple[str, ...]:
    """
    Sorts a parameter name according to the rules defined in the Mission Planner software.

    Args:
        item: The parameter name to sort.

    Returns:
        A tuple representing the sorted parameter name.

    """
    parts = item.split("_")  # Split the parameter name by underscore
    # Compare the parts separately
    return tuple(parts)


def mavproxy_sort(item: str) -> str:
    """
    Sorts a parameter name according to the rules defined in the MAVProxy software.

    Args:
        item: The parameter name to sort.

    Returns:
        The sorted parameter name.

    """
    return item


def sort_params(params: dict[str, float], sort_type: str = "none") -> dict[str, float]:
    """
    Sorts parameter names according to sort_type.

    Args:
        params: A dictionary with parameter names as keys and their values as float.
        sort_type: The type of sorting to apply. Can be 'none', 'missionplanner', 'mavproxy' or 'qgcs'.

    Returns:
        A dictionary with parameter names as keys and their values as float.

    """
    if sort_type == "missionplanner":
        params = dict(sorted(params.items(), key=lambda x: missionplanner_sort(x[0])))
    elif sort_type == "mavproxy":
        params = dict(sorted(params.items(), key=lambda x: mavproxy_sort(x[0])))
    elif sort_type == "qgcs":
        params = dict(sorted(params.items(), key=lambda x: x[0]))
    return params


def _validate_qgcs_ids(params: dict[str, float], sysid: int, compid: int) -> tuple[int, int]:
    if sysid == -1:
        # if unspecified, prefer MAV_SYSID, fall back to SYSID_THISMAV, then 1
        if "MAV_SYSID" in params:
            sysid = int(params["MAV_SYSID"])
        elif "SYSID_THISMAV" in params:
            sysid = int(params["SYSID_THISMAV"])
        else:
            sysid = 1
    if compid == -1:
        compid = 1  # if unspecified, default to 1
    if sysid < 0:
        msg = f"Invalid system ID parameter {sysid} must not be negative"
        raise SystemExit(msg)
    if sysid > MAVLINK_SYSID_MAX - 1:
        msg = f"Invalid system ID parameter {sysid} must be smaller than {MAVLINK_SYSID_MAX}"
        raise SystemExit(msg)
    if compid < 0:
        msg = f"Invalid component ID parameter {compid} must not be negative"
        raise SystemExit(msg)
    if compid > MAVLINK_COMPID_MAX - 1:
        msg = f"Invalid component ID parameter {compid} must be smaller than {MAVLINK_COMPID_MAX}"
        raise SystemExit(msg)
    return sysid, compid


def _format_param_lines(
    params: dict[str, float],
    format_type: str,
    sysid: int,
    compid: int,
) -> list[str]:
    lines: list[str] = []
    if format_type == "qgcs":
        # see https://dev.qgroundcontrol.com/master/en/file_formats/parameters.html
        lines.append("\n# # Vehicle-Id Component-Id Name Value Type\n")

    for param_name, param_value in params.items():
        if format_type == "missionplanner":
            param_value_conv: float | str = param_value
            # preserve non-floating point strings, if present
            with contextlib.suppress(ValueError):
                param_value_conv = format(param_value, ".6f").rstrip("0").rstrip(".")
            lines.append(f"{param_name},{param_value_conv}")
        elif format_type == "mavproxy":
            lines.append(f"{param_name:<15} {param_value:.6f}")
        elif format_type == "qgcs":
            lines.append(f"{sysid} {compid} {param_name:<15} {param_value:.6f} {MAV_PARAM_TYPE_REAL32}")
    return lines


def output_params(
    params: dict[str, float],
    format_type: str = "missionplanner",
    sysid: int = -1,
    compid: int = -1,
    output_file: str | None = None,
) -> None:
    """
    Outputs parameter names and their values to stdout or a file.

    Args:
        params: A dictionary with parameter names as keys and their values as float.
        format_type: The output file format. Can be 'missionplanner', 'mavproxy' or 'qgcs'.
        sysid: MAVLink System ID
        compid: MAVLink component ID
        output_file: Optional file path to write output to instead of stdout.

    """
    if format_type == "qgcs":
        sysid, compid = _validate_qgcs_ids(params, sysid, compid)

    lines = _format_param_lines(params, format_type, sysid, compid)

    if output_file is not None and output_file != "-":
        try:
            safe_write(output_file, lambda out_fh: out_fh.writelines(f"{line}\n" for line in lines))
        except OSError as e:
            msg = f"Error writing output file {output_file}: {e}"
            raise SystemExit(msg) from e
    else:
        for line in lines:
            print(line)  # noqa: T201


def main() -> None:
    args = parse_arguments()
    if args.output is not None and args.output != "-":
        with contextlib.suppress(OSError):
            if Path(args.output).samefile(args.bin_file):
                msg = f"Error: output file {args.output} cannot be the same as input file {args.bin_file}"
                raise SystemExit(msg)
    parameter_values = extract_parameter_values(args.bin_file, args.type)
    parameter_values = sort_params(parameter_values, args.sort)
    output_params(parameter_values, args.format, args.sysid, args.compid, args.output)


if __name__ == "__main__":
    main()
