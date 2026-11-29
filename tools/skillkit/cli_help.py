"""Shared ordered CLI help formatter enforcing the documentation contract.

Why this module exists and what problem it solves:
Standard ``argparse.ArgumentParser.format_help()`` prints ``usage:`` first,
places ``options:`` before ``epilog``, and omits subcommand options and output
modes from top-level or subcommand ``--help``. The documentation contract
(``docs.cli.sections`` and ``docs.cli.examples``) requires caller-facing CLI
entrypoints and subcommands to present help in the fixed order ``Summary``,
optional ``Description``, ``Examples`` (each paired with a short purpose
comment), ``Options``, ``Output modes``, and ``Usage``, while listing every
accepted argument and output mode.

Centralizing ``HelpSpec``, ``OrderedHelpFormatter``, and
``OrderedHelpArgumentParser`` here avoids duplicating custom ``argparse``
rendering logic across verification and smoke CLI tools while preserving
standard ``argparse`` parsing, subparser dispatch, and ``-h``/``--help``
behavior without importing from ``ci-skills/``.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Optional

SECTION_SUMMARY: Final = "Summary"
SECTION_DESCRIPTION: Final = "Description"
SECTION_EXAMPLES: Final = "Examples"
SECTION_OPTIONS: Final = "Options"
SECTION_OUTPUT_MODES: Final = "Output modes"
SECTION_USAGE: Final = "Usage"
HELP_SHORT_FLAG: Final = "-h"
HELP_LONG_FLAG: Final = "--help"


class OrderedHelpFormatter(argparse.HelpFormatter):
    """Wrap help prose without splitting executable names or option flags."""

    def _split_lines(self, text: str, width: int) -> list[str]:
        """Wrap option help without breaking hyphenated flag names.

        :param text: Option description supplied by ``argparse``.
        :param width: Available terminal column width.
        :returns: Wrapped lines keeping complete flag tokens intact.
        """
        return textwrap.wrap(
            self._whitespace_matcher.sub(" ", text).strip(),
            width,
            break_long_words=False,
            break_on_hyphens=False,
        )

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        """Wrap section text at spaces while preserving command tokens.

        :param text: Section prose or example text supplied by ``argparse``.
        :param width: Available terminal column width.
        :param indent: Leading indentation applied to each wrapped line.
        :returns: Wrapped text keeping command and option tokens intact.
        """
        return textwrap.fill(
            self._whitespace_matcher.sub(" ", text).strip(),
            width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )


@dataclass(frozen=True, slots=True)
class HelpSpec:
    """Declarative help metadata required by the CLI documentation contract.

    Validating required fields at construction time ensures a CLI entrypoint or
    subcommand cannot silently ship missing summaries, unlabeled examples, or
    undocumented output modes.
    """

    summary: str
    examples: tuple[tuple[str, str], ...]
    output_modes: tuple[tuple[str, str], ...]
    description: str = ""
    exit_codes: tuple[tuple[int, str], ...] = ()

    def __post_init__(self) -> None:
        """Validate that required sections and example purposes are populated.

        :raises ValueError: If ``summary``, ``examples``, any example purpose
            or command, or ``output_modes`` is empty.
        """
        if not self.summary.strip():
            raise ValueError("CLI help summary must not be empty")
        if not self.examples:
            raise ValueError("CLI help must declare at least one example")
        for purpose, command in self.examples:
            if not purpose.strip() or not command.strip():
                raise ValueError(
                    "Each CLI help example must include both purpose and command"
                )
        if not self.output_modes:
            raise ValueError("CLI help must declare at least one output mode")


class OrderedHelpArgumentParser(argparse.ArgumentParser):
    """ArgumentParser emitting contract-ordered help for parsers and subparsers."""

    def __init__(
        self,
        prog: Optional[str] = None,
        usage: Optional[str] = None,
        description: Optional[str] = None,
        epilog: Optional[str] = None,
        parents: Sequence[argparse.ArgumentParser] = (),
        formatter_class: type[argparse.HelpFormatter] = OrderedHelpFormatter,
        prefix_chars: str = "-",
        fromfile_prefix_chars: Optional[str] = None,
        argument_default: Optional[object] = None,
        conflict_handler: str = "error",
        add_help: bool = True,
        allow_abbrev: bool = True,
        exit_on_error: bool = True,
        *,
        help_spec: Optional[HelpSpec] = None,
    ) -> None:
        """Initialize the parser with optional ordered-help metadata.

        :param prog: Program name displayed in usage output.
        :param usage: Optional custom usage string overriding auto-generation.
        :param description: Optional parser summary description.
        :param epilog: Optional epilog text retained for compatibility.
        :param parents: Parent parsers whose arguments are inherited.
        :param formatter_class: Help formatter class used for section layout.
        :param prefix_chars: Characters prefixing optional flags.
        :param fromfile_prefix_chars: Prefix identifying argument files.
        :param argument_default: Global default value for registered options.
        :param conflict_handler: Strategy for resolving conflicting option strings.
        :param add_help: Whether ``-h``/``--help`` is registered automatically.
        :param allow_abbrev: Whether unambiguous long-option prefixes match.
        :param exit_on_error: Whether parse errors exit instead of raising.
        :param help_spec: Contract help sections for this parser or subparser.
        """
        super().__init__(
            prog=prog,
            usage=usage,
            description=description,
            epilog=epilog,
            parents=parents,
            formatter_class=formatter_class,
            prefix_chars=prefix_chars,
            fromfile_prefix_chars=fromfile_prefix_chars,
            argument_default=argument_default,
            conflict_handler=conflict_handler,
            add_help=add_help,
            allow_abbrev=allow_abbrev,
            exit_on_error=exit_on_error,
        )
        self._help_spec = help_spec

    def _subcommand_parsers(self) -> tuple[tuple[str, argparse.ArgumentParser], ...]:
        """Collect registered subcommand parsers in declaration order.

        :returns: Sequence of ``(name, subparser)`` pairs for attached subparsers.
        """
        subparsers: list[tuple[str, argparse.ArgumentParser]] = []
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, subparser in action.choices.items():
                    if isinstance(subparser, argparse.ArgumentParser):
                        subparsers.append((str(name), subparser))
        return tuple(subparsers)

    def format_help(self) -> str:
        """Render help in exact contract order across top-level and subcommands.

        Outputs ``Summary``, optional ``Description``, ``Examples`` (with
        purpose labels), ``Options`` (including subcommand option groups on
        top-level parsers), ``Output modes``, and ``Usage``. Falls back to the
        standard ``argparse`` layout only for internal helper parsers without a
        ``HelpSpec``.

        :returns: Human-readable help text formatted for callers.
        """
        if self._help_spec is None:
            return super().format_help()

        spec = self._help_spec
        formatter = self._get_formatter()

        formatter.start_section(SECTION_SUMMARY)
        formatter.add_text(spec.summary)
        formatter.end_section()

        if spec.description.strip():
            formatter.start_section(SECTION_DESCRIPTION)
            formatter.add_text(spec.description)
            formatter.end_section()

        formatter.start_section(SECTION_EXAMPLES)
        for purpose, command in spec.examples:
            formatter.add_text(f"{purpose}: {command}")
        formatter.end_section()

        formatter.start_section(SECTION_OPTIONS)
        formatter.add_arguments(self._actions)
        for sub_name, sub_parser in self._subcommand_parsers():
            sub_actions = [
                action
                for action in sub_parser._actions
                if HELP_SHORT_FLAG not in action.option_strings
                and HELP_LONG_FLAG not in action.option_strings
            ]
            if sub_actions:
                formatter.start_section(f"Subcommand '{sub_name}' options")
                formatter.add_arguments(sub_actions)
                formatter.end_section()
        formatter.end_section()

        formatter.start_section(SECTION_OUTPUT_MODES)
        for mode, meaning in spec.output_modes:
            formatter.add_text(f"{mode}: {meaning}")
        formatter.end_section()

        formatter.start_section(SECTION_USAGE)
        formatter.add_text(self.format_usage().strip())
        for code, meaning in spec.exit_codes:
            formatter.add_text(f"Exit {code}: {meaning}.")
        formatter.end_section()

        return formatter.format_help()
