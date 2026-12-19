"""
Translations to other written languages.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import gettext
from collections.abc import Callable
from functools import cache
from os import path as os_path

# Do not import nor use logging functions in this file.
# Logging is not yet configured when these functions are called

LANGUAGE_CHOICES = ["en", "zh_CN", "pt", "de", "it", "ja"]


def identity_function(s: str) -> str:
    return s


def _locale_dir() -> str:
    return os_path.join(os_path.dirname(os_path.abspath(__file__)), "locale")


@cache
def translations_in_every_language(msgid: str) -> tuple[str, ...]:
    """
    Return msgid followed by its translation in every shipped language, without duplicates.

    Used to recognise text that was saved to a file while the UI was in any language.
    """
    texts = {msgid: None}
    for language in LANGUAGE_CHOICES[1:]:
        try:
            catalogue = gettext.translation("ardupilot_methodic_configurator", localedir=_locale_dir(), languages=[language])
        except OSError:
            continue
        texts[catalogue.gettext(msgid)] = None
    return tuple(texts)


def load_translation() -> Callable[[str], str]:
    default_language = LANGUAGE_CHOICES[0]

    # First, pre-parse to find the --language argument
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--language", type=str, default=default_language, choices=LANGUAGE_CHOICES)
    pre_args, _list_str = pre_parser.parse_known_args()

    if pre_args.language == default_language:
        return identity_function

    # Load the correct language ASAP based on the command line argument
    try:
        locale_dir = _locale_dir()
        print(f"Searching for translation files on {locale_dir}")  # noqa: T201
        translation = gettext.translation(
            "ardupilot_methodic_configurator", localedir=locale_dir, languages=[pre_args.language], fallback=False
        )
        translation.install()
        # Do not use logging functions here the logging system has not been configured yet
        # Do not translate this message, the translation will not work here anyways
        print(f"Loaded {pre_args.language} translation files.")  # noqa: T201
        return translation.gettext
    except FileNotFoundError:
        # Do not use logging functions here the logging system has not been configured yet
        # Do not translate this message, the translation will not work here anyways
        print(f"{pre_args.language} translation files not found. Using default {default_language} language.")  # noqa: T201
        return identity_function  # Return identity function on error
