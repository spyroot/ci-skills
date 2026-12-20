"""Render ordered command help from the shared command catalogue.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import textwrap
from collections.abc import Mapping, Sequence
from typing import Optional

from lib.python.core.catalog import HELP_VERB_OPTIONS, proposition
from lib.python.core.json_types import (
    JSONObject,
    json_object,
    json_objects,
    json_string,
    json_strings,
)


class CommandHelpFormatter(argparse.HelpFormatter):
    """Wrap catalogue prose without splitting executable names or options."""

    def _split_lines(self, text: str, width: int) -> list[str]:
        """Wrap option descriptions without breaking a flag at its hyphens.

        :param text: Option description supplied by argparse.
        :param width: Available terminal column width.
        :returns: Lines retaining complete option names for the caller to copy.
        """
        return textwrap.wrap(
            self._whitespace_matcher.sub(" ", text).strip(),
            width,
            break_long_words=False,
            break_on_hyphens=False,
        )

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        """Wrap text at spaces while preserving complete command tokens.

        :param text: Catalogue section or example text supplied by argparse.
        :param width: Available terminal column width.
        :param indent: Indentation applied to each wrapped line.
        :returns: Wrapped text with command names and option tokens intact.
        """
        return textwrap.fill(
            self._whitespace_matcher.sub(" ", text).strip(),
            width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )


class CommandHelp:
    """Read catalogue fields and render the same sections for every command."""

    def __init__(self, document: JSONObject):
        """Retain the command's catalogue entry without changing it.

        :param document: Command metadata returned by the shared describe function.
        """
        self.document = document

    def text(self, name: str, default: str = "") -> str:
        """Read one optional prose field.

        :param name: Catalogue field to read.
        :param default: Text used only when that field is absent.
        :returns: Catalogue text or the supplied default.
        :raises TypeError: If the field is present but is not text.
        """
        value = self.document.get(name, default)
        if not isinstance(value, str):
            raise TypeError(f"catalogue field {name} must be text")
        return value

    def labels(self, name: str) -> Mapping[str, str]:
        """Read a map of option, output-mode, or exit-code descriptions.

        :param name: Catalogue field whose keys and values must be text.
        :returns: The selected descriptions, empty when the field is absent.
        :raises TypeError: If the field is not a mapping of text keys to text values.
        """
        value = self.document.get(name, {})
        if not isinstance(value, Mapping):
            raise TypeError(f"catalogue field {name} must map text to text")
        labels: dict[str, str] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not isinstance(item, str):
                raise TypeError(f"catalogue field {name} must map text to text")
            labels[key] = item
        return labels

    def examples(self, program: str) -> Sequence[str]:
        """Read the command's examples with a discovery example as the default.

        :param program: Executable name used when no examples are declared.
        :returns: Example descriptions and commands in catalogue order.
        :raises TypeError: If examples are not a sequence of text-valued mappings.
        :raises KeyError: If an example lacks description or command.
        """  # noqa: DOC503 - Required example fields use mapping indexing.
        rows = self.document.get("examples")
        if rows is None:
            return [f"Inspect the command: {program} --describe"]
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise TypeError("catalogue examples must be a sequence")
        result = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise TypeError("catalogue example must be a mapping")
            description, command = row["description"], row["command"]
            if not isinstance(description, str) or not isinstance(command, str):
                raise TypeError("catalogue example fields must be text")
            result.append(f"{description}: {command}")
        return result

    def selected_verb(
        self, parser: argparse.ArgumentParser, arguments: Sequence[str]
    ) -> Optional[str]:
        """Find the positional verb without mistaking an option value for it.

        :param parser: Parser that declares which flags take values.
        :param arguments: Original arguments before the end-of-options marker.
        :returns: The explicitly selected verb, or None for command help.
        """
        raw_verbs = self.document.get("subcommands")
        if not raw_verbs:
            return None
        tokens = iter(arguments)
        verbs = json_object(raw_verbs)
        for token in tokens:
            action = parser._option_string_actions.get(token)
            if action is not None and action.nargs != 0:
                next(tokens, None)
            elif token in verbs:
                return token
        return None

    def discovery(
        self, parser: argparse.ArgumentParser, verb: Optional[str]
    ) -> JSONObject:
        """Project the catalogue and installed parser into one compact help record.

        :param parser: Installed parser supplying option names, aliases and defaults.
        :param verb: Explicit operation, or None to list the command's verbs.
        :returns: Versioned help for the selected scope.
        """
        command = self.text("command")
        program = command.rpartition("/")[2]
        raw_verbs = self.document.get("subcommands")
        verbs = json_object(raw_verbs) if raw_verbs else {}
        specific = HELP_VERB_OPTIONS.get(command)
        required = {
            name: json_strings(json_object(fields).get("required_options", []))
            for name, fields in verbs.items()
        }
        labels = self.labels("options")
        options = {
            flag: labels.get(flag, action.help or "")
            for action in parser._actions
            for flag in action.option_strings
            if action.help != argparse.SUPPRESS
        }
        common = (
            set(options).difference(*required.values(), *specific.values())
            if specific is not None
            else set(options)
        )
        declared_examples = list(json_objects(self.document.get("examples", [])))
        examples: dict[str, JSONObject] = {}
        for row in declared_examples:
            parts = json_string(row["command"]).split()
            if len(parts) > 1:
                examples.setdefault(parts[1], row)
        commands: dict[str, JSONObject] = {}
        selected_examples: list[JSONObject] = []
        default_mutates = bool(self.document.get("mutates"))
        for name in (verb,) if verb else verbs:
            fields = json_object(verbs[name])
            arguments = [program, name]
            for flag in required[name]:
                variable = flag.removeprefix("--").replace("-", "_").upper()
                arguments.extend((flag, f'"${variable}"'))
            invocation = " ".join(arguments)
            mutates = fields.get("mutates", default_mutates)
            purpose = json_string(fields.get("purpose", self.text("purpose")))
            example = examples.get(name) or {
                "description": purpose,
                "command": invocation + (" --dry-run --json" if mutates else " --json"),
            }
            selected_examples.append(example)
            verb_specific = specific[name] if specific is not None else ()
            optional = common.union(verb_specific).difference(required[name])
            commands[name] = {
                "purpose": fields.get("purpose", example["description"]),
                "usage": invocation + " [options]",
                "example": example,
                "required_options": list(required[name]),
                "optional_options": [flag for flag in options if flag in optional],
                "mutates": mutates,
            }
        summary = self.text("summary", self.text("purpose"))
        if not verbs:
            selected_examples = declared_examples or [
                {"description": summary, "command": f"{program} --describe --json"}
            ]
            default_usage = f"{program} [options]"
        else:
            default_usage = f"{program} {{{','.join(verbs)}}} [options]"
        usage = self.text("usage", default_usage)
        if verb:
            verb_specific = specific[verb] if specific is not None else ()
            allowed = common.union(required[verb], verb_specific)
            options = {key: value for key, value in options.items() if key in allowed}
            summary = json_string(commands[verb]["purpose"])
            usage = json_string(commands[verb]["usage"])
        return {
            "schema_version": "1.0",
            "command": command,
            "summary": summary,
            "description": self.text("description", self.text("use_when")),
            "examples": selected_examples,
            "options": options,
            "output_modes": self._output_modes(options),
            "usage": usage,
            "subcommands": commands,
        }

    def _output_modes(self, options: Mapping[str, str]) -> Mapping[str, str]:
        """Return declared output modes or derive them from accepted format flags."""
        return self.labels("output_modes") or {
            option.removeprefix("--"): options[option]
            for option in ("--json", "--yaml", "--human")
            if option in options
        }

    def render(
        self, parser: argparse.ArgumentParser, verb: Optional[str] = None
    ) -> str:
        """Render catalogue sections and the parser's actual accepted options.

        :param parser: Parser whose option descriptions are filled from the catalogue.
        :param verb: Limit human option help to the selected operation when supplied.
        :returns: Human-readable help with consistent ordered sections.
        :raises TypeError: If a catalogue text, description map, or example is malformed.
        :raises KeyError: If a catalogue example or reference lacks a required field.
        :raises ValueError: If the command is not registered in the catalogue.
        """  # noqa: DOC502 - Catalogue example/label readers validate input shapes.
        formatter = parser._get_formatter()
        for heading, value in (
            ("Summary", self.text("summary", self.text("purpose"))),
            ("Description", self.text("description", self.text("use_when"))),
        ):
            formatter.start_section(heading)
            formatter.add_text(value)
            if heading == "Description":
                authorities = json_strings(
                    self.document.get("requires_authorities", [])
                )
                if authorities:
                    formatter.add_text(
                        f"Providers: {', '.join(authorities)}. Configure access for "
                        "those required by the selected operation."
                    )
                required = json_strings(self.document.get("required_options", []))
                subcommands = json_object(self.document.get("subcommands", {}))
                if required and not subcommands:
                    formatter.add_text(f"Requires: {', '.join(required)}.")
                for operation, fields in subcommands.items():
                    required = json_strings(
                        json_object(fields).get("required_options", [])
                    )
                    if required:
                        formatter.add_text(
                            f"{operation} requires: {', '.join(required)}."
                        )
                for label, field in (
                    ("Side effects", "side_effects"),
                    ("Returns", "returns"),
                ):
                    if self.text(field):
                        formatter.add_text(f"{label}: {self.text(field)}")
                credentials = json_strings(self.document.get("credentials", []))
                if credentials:
                    formatter.add_text("Credentials:")
                    for line in credentials:
                        formatter.add_text(line)
            formatter.end_section()
        formatter.start_section("Examples")
        for example in self.examples(parser.prog):
            formatter.add_text(example)
        formatter.end_section()
        formatter.start_section("Options")
        options = self.labels("options")
        for action in parser._actions:
            for option in action.option_strings:
                if option in options:
                    action.help = options[option]
                    break
        if verb:
            formatter.add_arguments(
                action
                for action in parser._actions
                if any(flag in options for flag in action.option_strings)
            )
        else:
            formatter.add_arguments(parser._actions)
        formatter.end_section()
        formatter.start_section("Output modes")
        for mode, meaning in self._output_modes(options).items():
            formatter.add_text(f"{mode}: {meaning}")
        formatter.end_section()
        formatter.start_section("Usage")
        formatter.add_text(self.text("usage", parser.format_usage().strip()))
        for code, meaning in self.labels("exit_codes").items():
            formatter.add_text(f"Exit {code}: {meaning}.")
        formatter.end_section()
        references = json_objects(proposition(self.text("command"))["reference"])
        if references:
            formatter.start_section("References")
            for reference in references:
                name = json_string(reference["name"])
                summary = json_string(reference["summary"])
                pointer = json_string(reference["pointer"])
                formatter.add_text(f"{name}: {summary}")
                formatter.add_text(f"reference.py {pointer}")
            formatter.end_section()
        return formatter.format_help()
