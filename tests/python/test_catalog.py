"""Tests that the declared interface is the real one, and that it is consistent.

Routing only works if an agent can trust the declaration. Two failures would
break that: a command accepting different options than the catalog says, and
`tools.json` drifting from the module it is rendered from. Both are test
failures here rather than a surprise at run time.

Consistency is the other half. Options are declared in capability tiers, so
`--json` means the same thing in all API commands and a command that filters
records always spells it `--search`. These tests assert the tiers hold, which is
what lets a caller learn one interface instead of five.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import textwrap
from collections.abc import MutableSet
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import REPO_ROOT, SCRIPT_ROOT, import_script_module, load_module

CATALOG = import_script_module("lib.python.core.catalog")
CLI = import_script_module("lib.python.core.cli")
HELP = import_script_module("lib.python.core.help")
MODES = import_script_module("lib.python.core.action_modes")
PROJECT_BINDING = import_script_module("lib.python.core.project_binding")
ENDPOINTS = import_script_module("lib.python.core.endpoints")
RENDER = load_module("render_manifest", REPO_ROOT / "tools" / "render_manifest.py")
MANIFEST_PATH = SCRIPT_ROOT.parent / "tools.json"
REQUIRED_CONTRACT_FIELDS = set(
    json.loads((REPO_ROOT / "schemas" / "command-contract.schema.json").read_text())[
        "required"
    ]
)
PYTHON_COMMANDS = tuple(
    sorted(
        {
            *CATALOG.COMMANDS,
            *CATALOG.NODE_LOCAL_COMMANDS,
            *CATALOG.DISCOVERY_COMMANDS,
        }
    )
)


def test_runner_actions_declare_mutation_and_readback() -> None:
    """Expose each runner write and its read-back in the machine contract.
    :returns: None; assertions in the body validate the regression.
    """
    contract = CATALOG.describe("gitlab_runner.py")
    assert contract["mutates"] is True
    assert contract["side_effects"] != "none"
    for action in ("assign", "create", "delete", "tag"):
        verb = contract["subcommands"][action]
        assert verb["mutates"] is True
        assert verb["side_effects"] != "none"
        assert verb["purpose"]
        assert verb["read_back"]
    for action in ("get", "list"):
        verb = contract["subcommands"][action]
        assert verb["mutates"] is False
        assert verb["read_back"]
        assert verb["result_schema"] == "schemas/results/gitlab-runner-read.schema.json"


def _parser_for(script: str) -> argparse.ArgumentParser:
    """Load the actual installed-command or node-local parser.

    :param script: Catalogue command path, including its ``.py`` suffix.
    :returns: Parser constructed by the matching entrypoint or node adapter.
    """
    if script in CATALOG.NODE_LOCAL_COMMANDS:
        node_cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
        return node_cli.parser(script.removesuffix(".py"))
    module = load_module(
        f"entrypoint_{script.removesuffix('.py')}", SCRIPT_ROOT / script
    )
    return module.build_parser()


def _actual_options(script: str) -> MutableSet[str]:
    """Read accepted long options from a command's parser, excluding prose.

    :param script: Catalogue command path to inspect.
    :returns: Long option names accepted by the real parser.
    """
    found: MutableSet[str] = set()

    def visit(parser: argparse.ArgumentParser) -> None:
        """Collect accepted long options from one parser and its subcommands.

        :param parser: Argument parser whose option actions are traversed recursively.

        :returns: None; the helper records behavior through its side effects.
        """
        for action in parser._actions:
            found.update(
                option for option in action.option_strings if option.startswith("--")
            )
            if isinstance(action, argparse._SubParsersAction):
                for subparser in action.choices.values():
                    visit(subparser)

    visit(_parser_for(script))
    return found - {"--help"}


@pytest.mark.parametrize("script", sorted(CATALOG.COMMANDS))
def test_every_command_accepts_the_universal_tier(script: Path) -> None:
    """Require all catalogue-wide flags on every Python command.

    :param script: Catalogued command whose parser is inspected.

    :returns: None; assertions in the body validate the regression.
    """
    actual = _actual_options(script)

    missing = sorted(set(CATALOG.UNIVERSAL_OPTIONS) - actual)

    assert missing == [], f"{script} is missing universal options {missing}"


def test_logging_options_have_one_canonical_spelling() -> None:
    """The catalog owns exactly the three supported diagnostic option names.
    :returns: None; assertions in the body validate the regression.
    """
    logging = {
        option for option in CATALOG.UNIVERSAL_OPTIONS if option.startswith("--log-")
    }

    assert logging == {"--log-file", "--log-format", "--log-level"}
    assert "--logging-level" not in CATALOG.UNIVERSAL_OPTIONS


@pytest.mark.parametrize("script", PYTHON_COMMANDS)
def test_every_python_command_parser_and_manifest_match_its_catalog_contract(
    script: Path,
) -> None:
    """Require parser, catalogue, and rendered manifest option parity.

    :param script: Python command tested across all three contracts.

    :returns: None; assertions in the body validate the regression.
    """
    if script in CATALOG.NODE_LOCAL_COMMANDS:
        contract = CATALOG.describe_node(script)
    else:
        contract = CATALOG.describe(script)
    declared = set(contract["options"])
    actual = _actual_options(script)
    manifest_entry = CATALOG.manifest()["commands"][script]

    assert REQUIRED_CONTRACT_FIELDS <= contract.keys()
    assert contract["command"] == script
    assert contract["kind"] == "command_contract"
    assert contract["skill"] == "ci-skills"
    for field in ("report_kind", "purpose", "use_when", "returns", "required_tools"):
        assert contract[field] == manifest_entry[field], (script, field)
    assert sorted(declared - actual) == [], f"{script} declares options it lacks"
    assert sorted(actual - declared) == [], f"{script} accepts undeclared options"
    assert set(manifest_entry["options"]) == declared


@pytest.mark.parametrize("script", sorted(CATALOG.COMMANDS))
def test_each_capability_brings_its_whole_tier(script: Path) -> None:
    """Require every claimed capability to expose all of its flags.

    :param script: Catalogued command whose capability tiers are checked.

    :returns: None; assertions in the body validate the regression.
    """
    actual = _actual_options(script)

    for capability in CATALOG.COMMANDS[script]["capabilities"]:
        expected = set(CATALOG.CAPABILITY_OPTIONS[capability])
        assert expected <= actual, (
            f"{script} claims {capability} without {expected - actual}"
        )


def _option_action(
    parser: argparse.ArgumentParser, option: str
) -> list[argparse.Action]:
    """Find every action accepting one long option in a parser and its subcommands.

    :param parser: Real command parser.
    :param option: Long option spelling.
    :returns: Matching actions in traversal order.
    """
    found: list[argparse.Action] = []
    for action in parser._actions:
        if option in action.option_strings:
            found.append(action)
        if isinstance(action, argparse._SubParsersAction):
            for subparser in action.choices.values():
                found.extend(_option_action(subparser, option))
    return found


def test_every_gitlab_command_offers_the_instance_selector() -> None:
    """Offer ``--gitlab private|public`` and the deprecated alias together.

    :returns: None; assertions verify the catalogue and each real parser agree.
    """
    endpoints = import_script_module("lib.python.core.endpoints")
    selecting = [
        script
        for script in CATALOG.COMMANDS
        if CATALOG.supports_gitlab_selection(script)
    ]
    assert "gitlab_issue.py" in selecting
    assert "access_check.py" in selecting
    for script in selecting:
        options = CATALOG.options_for(script)
        assert options[CATALOG.GITLAB_TARGET_OPTION] == CATALOG.GITLAB_TARGET_HELP, (
            script
        )
        assert options[CATALOG.GITLAB_PROFILE_OPTION] == CATALOG.GITLAB_PROFILE_HELP, (
            script
        )
        actions = _option_action(_parser_for(script), CATALOG.GITLAB_TARGET_OPTION)
        assert actions, script
        for action in actions:
            assert tuple(action.choices) == tuple(endpoints.GITLAB_SELECTORS), script
            assert action.default is None, script
    for script in set(CATALOG.COMMANDS) - set(selecting):
        assert CATALOG.GITLAB_TARGET_OPTION not in CATALOG.options_for(script), script


def test_a_command_without_a_capability_does_not_offer_its_options() -> None:
    """Otherwise the tiers carry no information.
    :returns: None; assertions in the body validate the regression.
    """
    for script, entry in CATALOG.COMMANDS.items():
        actual = _actual_options(script)
        for capability, options in CATALOG.CAPABILITY_OPTIONS.items():
            if capability in entry["capabilities"]:
                continue
            leaked = sorted(set(options) & actual)
            assert leaked == [], (
                f"{script} offers {leaked} without claiming {capability}"
            )


def test_every_command_describes_itself_without_credentials() -> None:
    """`--describe` must answer before any authority is contacted.
    :returns: None; assertions in the body validate the regression.
    """
    for script in sorted(CATALOG.COMMANDS):
        result = subprocess.run(
            [sys.executable, str(SCRIPT_ROOT / script), "--describe"],
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
            env={"PATH": "/nonexistent", "HOME": "/nonexistent"},
        )
        contract = json.loads(result.stdout)
        assert contract["command"] == script
        assert contract["kind"] == "command_contract"
        assert contract["report_kind"] == CATALOG.COMMANDS[script]["kind"]
        assert set(contract["options"]) == set(CATALOG.options_for(script))


def test_the_rendered_manifest_matches_the_module() -> None:
    """`tools.json` is generated, so a stale copy must fail rather than mislead.

        Byte equality, matching `tools/render_manifest.py --check`. Comparing parsed
        JSON here while the tool compared bytes let a hand-reindented manifest be
        current to one authority and stale to the other.

    :returns: None; assertions in the body validate the regression.
    """
    assert MANIFEST_PATH.read_text(encoding="utf-8") == RENDER.render(REPO_ROOT), (
        "tools.json is stale; run tools/render_manifest.py"
    )


def test_the_manifest_routes_every_command_and_nothing_else() -> None:
    """Routing that omits a command sends an agent to read prose instead.
    :returns: None; assertions in the body validate the regression.
    """
    manifest = CATALOG.manifest()

    declared = (
        set(CATALOG.COMMANDS)
        | set(CATALOG.NODE_LOCAL_COMMANDS)
        | set(CATALOG.READ_COMMANDS)
        | set(CATALOG.DISCOVERY_COMMANDS)
    )
    assert set(manifest["commands"]) == declared
    assert set(manifest["routing"].values()) == declared
    for command in CATALOG.READ_COMMANDS:
        contract = manifest["commands"][command]
        assert (SCRIPT_ROOT.parent / command).is_file()
        assert contract["options"] and contract["required_tools"]
        assert contract["read_only"] is True


@pytest.mark.parametrize("script", PYTHON_COMMANDS)
@pytest.mark.parametrize("secret_option", ("--token", "--password"))
def test_python_parsers_reject_direct_credential_values_before_resolution(
    script: Path, secret_option: str
) -> None:
    """Reject direct secret flags before target credential resolution.

    :param script: Python command parser under test.
    :param secret_option: Direct token or password flag that must be rejected.

    :returns: None; assertions in the body validate the regression.
    """
    with pytest.raises(SystemExit) as rejected:
        _parser_for(script).parse_args([secret_option, "private-value"])

    assert rejected.value.code == 2


@pytest.mark.parametrize("script", sorted(CATALOG.NODE_LOCAL_COMMANDS))
def test_node_local_commands_publish_their_distinct_interface(script: Path) -> None:
    """Require node-local parser options and access route to match the contract.

    :param script: Node-local command whose parser and proposition are compared.

    :returns: None; assertions in the body validate the regression.
    """
    contract = CATALOG.describe_node(script)

    assert contract["kind"] == "command_contract"
    assert "--target" not in contract["options"]
    assert contract["requires_authorities"] == [ENDPOINTS.KUBERNETES_AUTHORITY]
    assert contract["access_protocol"] == {
        ENDPOINTS.KUBERNETES_AUTHORITY: CATALOG.ACCESS_PROTOCOL[
            ENDPOINTS.KUBERNETES_AUTHORITY
        ],
    }
    assert contract["execution_surface"] == (
        "Kubernetes API and one existing Pod on the selected node"
    )
    assert contract["target_protocol"] == CATALOG.TARGET_PROTOCOL
    assert contract["required_options"] == contract["capabilities"] == []
    assert contract["default_output"] == (
        "json when stdout is not a terminal, human when it is"
    )
    assert contract["status_values"] == CATALOG.STATUS_MEANING
    assert contract["exit_codes"] == CATALOG.EXIT_CODES


def test_each_command_declares_the_authorities_it_needs_and_their_protocol() -> None:
    """An agent must know what access a command needs before running it.
    :returns: None; assertions in the body validate the regression.
    """
    for script, entry in CATALOG.COMMANDS.items():
        authorities = CATALOG.command_authorities(script)
        assert authorities, f"{script} declares no authority"
        assert set(authorities) == set(entry["requires"]) | set(
            entry.get("optional_requires", ())
        )
        for authority in authorities:
            assert authority in CATALOG.AUTHORITIES
            assert authority in CATALOG.ACCESS_PROTOCOL, (
                f"{authority} has no declared resolution chain"
            )
        contract = CATALOG.describe(script)
        assert contract["requires_authorities"] == list(entry["requires"])
        assert contract["access_protocol"] == {
            authority: CATALOG.ACCESS_PROTOCOL[authority] for authority in authorities
        }
        assert contract["target_protocol"] == CATALOG.TARGET_PROTOCOL
        assert contract["default_output"] == (
            "json when stdout is not a terminal, human when it is"
        )
        assert contract["status_values"] == CATALOG.STATUS_MEANING
        assert contract["exit_codes"] == CATALOG.EXIT_CODES
        for field in ("capabilities", "required_options", "credentials"):
            if field != "credentials" or field in entry:
                assert contract[field] == list(entry.get(field, ())), (script, field)
            else:
                assert field not in contract
        assert contract["mutates"] is entry.get("mutates", False)
        assert contract["subcommands"] == json.loads(
            json.dumps(entry.get("subcommands", {}))
        )
        assert contract["side_effects"] == entry.get("side_effects", "none")
        for field in ("description", "examples"):
            if field in entry:
                assert contract[field] == json.loads(json.dumps(entry[field])), (
                    script,
                    field,
                )
        assert contract["execution_surface"] == entry.get(
            "execution_surface", "selected authority API"
        )


@pytest.mark.parametrize(
    ("command", "output", "access", "target_protocol"),
    (
        (
            "bin/ci-api",
            "json",
            (ENDPOINTS.GITHUB_AUTHORITY, ENDPOINTS.GITLAB_AUTHORITY),
            CATALOG.TARGET_PROTOCOL,
        ),
        ("bin/ci-binary-build", "json", (), []),
        ("reference.py", "json for legacy nodes; human for next/get", (), []),
    ),
)
def test_catalog_describes_read_and_discovery_commands(
    command: str,
    output: str,
    access: tuple[str, ...],
    target_protocol: list[dict[str, str]],
) -> None:
    """Publish each read or discovery command's distinct standalone contract."""
    read = command in CATALOG.READ_COMMANDS
    registry = CATALOG.READ_COMMANDS if read else CATALOG.DISCOVERY_COMMANDS
    entry = registry[command]
    contract = CATALOG.describe(command)

    assert REQUIRED_CONTRACT_FIELDS <= contract.keys()
    assert contract["command"] == command
    assert contract["kind"] == "command_contract"
    assert contract["schema_version"] == "1.0"
    assert contract["summary"] == entry["purpose"]
    for field in (
        "report_kind",
        "purpose",
        "use_when",
        "requires_authorities",
        "required_tools",
        "required_options",
        "description",
        "examples",
        "output_modes",
        "usage",
        "returns",
        "side_effects",
        "execution_surface",
    ):
        assert contract[field] == entry[field], (command, field)
    assert contract["subcommands"] == entry.get("subcommands", {})
    assert contract["mutates"] is False
    assert contract["capabilities"] == []
    assert "credentials" not in contract
    assert contract["default_output"] == output
    assert contract["status_values"] == CATALOG.STATUS_MEANING
    assert contract["exit_codes"] == (
        CATALOG.READ_EXIT_CODES if read else CATALOG.EXIT_CODES
    )
    assert contract["target_protocol"] == target_protocol
    assert contract["access_protocol"] == {
        name: CATALOG.ACCESS_PROTOCOL[name] for name in access
    }
    if read:
        assert contract["options"] == entry["options"]
    else:
        assert contract["options"] == {
            name: {**CATALOG.UNIVERSAL_OPTIONS, **CATALOG.NAV_OPTIONS}[name]
            for name in entry["options"]
        }


def test_the_kubernetes_chain_declares_ambient_fallback_after_selected_sources() -> (
    None
):
    """The published order matches the effective kubeconfig source binder.
    :returns: None; assertions in the body validate the regression.
    """
    chain = [
        step["source"]
        for step in CATALOG.ACCESS_PROTOCOL[ENDPOINTS.KUBERNETES_AUTHORITY]
    ]

    assert chain[0] == f"target:{ENDPOINTS.KUBERNETES_AUTHORITY}.kubeconfigs"
    assert f"target:{ENDPOINTS.KUBERNETES_AUTHORITY}.kubeconfig" in chain
    assert f"binding:{ENDPOINTS.KUBERNETES_AUTHORITY}.sources" in chain
    assert chain[-2:] == ["env:KUBECONFIG", "kubectl-default:~/.kube/config"]
    assert "first match wins" in CATALOG.ACCESS_PROTOCOL["rule"]


def test_the_manifest_is_committed_and_valid_json() -> None:
    """Require the shipped skill manifest to exist and identify its kind.
    :returns: None; assertions in the body validate the regression.
    """
    assert MANIFEST_PATH.is_file(), "tools.json must ship with the skill"
    assert json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["kind"] == (
        "skill_manifest"
    )


def test_every_report_kind_the_cli_can_produce_is_a_declared_command() -> None:
    """`--describe` and required options are looked up by kind, so each must exist.

        The lookup tolerates an undeclared kind rather than raising, which is right
        for a caller-supplied collector but would hide a real command falling out of
        the catalog. This is what closes that.

    :returns: None; assertions in the body validate the regression.
    """
    produced = {CLI.ACCESS_CHECK_KIND, *CLI.COLLECTOR_KINDS.values()}

    assert produced <= set(CATALOG.COMMAND_BY_KIND)
    assert len(CATALOG.COMMAND_BY_KIND) == len(CATALOG.COMMANDS)
    for kind in produced:
        assert CATALOG.COMMAND_BY_KIND[kind] in CATALOG.COMMANDS


def test_mutating_commands_are_identified_in_the_manifest() -> None:
    """An agent must see the write boundary before it chooses a command.
    :returns: None; assertions in the body validate the regression.
    """
    manifest = CATALOG.manifest()
    assert manifest["read_only"] is False
    for script, entry in CATALOG.COMMANDS.items():
        assert manifest["commands"][script]["read_only"] is not entry.get(
            "mutates", False
        )
        if entry.get("mutates", False):
            command = manifest["commands"][script]
            assert command["subcommands"] or {
                "--apply",
                "--confirm-plan",
            } <= set(command["options"])


def test_the_declared_github_chain_is_the_chain_the_code_resolves(
    target_file: Path,
) -> None:
    """Require enterprise and dotcom credential chains to match the binder.

    :param target_file: Fixture target selecting an Enterprise GitHub host.

    :returns: None; assertions in the body validate the regression.
    """
    target_mod = import_script_module("lib.python.core.target")
    target = target_mod.load_target(target_file)  # host: github.example.test

    declared = {
        step["source"]: step["when"]
        for step in CATALOG.ACCESS_PROTOCOL[ENDPOINTS.GITHUB_AUTHORITY]
    }
    enterprise = "env:" + " or ".join(CATALOG.GITHUB_ENTERPRISE_VARIABLES)
    dotcom = "env:" + " or ".join(CATALOG.GITHUB_CLOUD_VARIABLES)

    assert enterprise in declared
    assert CATALOG.GITHUB_DOTCOM_HOST in declared[dotcom]
    # The declaration says a non-dotcom host uses the Enterprise variables.
    assert CATALOG.github_variables(target.github.host) == (
        CATALOG.GITHUB_ENTERPRISE_VARIABLES
    )
    assert CATALOG.github_variables(CATALOG.GITHUB_DOTCOM_HOST) == (
        CATALOG.GITHUB_CLOUD_VARIABLES
    )


def test_the_declared_gitlab_variables_are_the_ones_resolved() -> None:
    """One list, consumed by the binder and published by the manifest.
    :returns: None; assertions in the body validate the regression.
    """
    credentials = import_script_module("lib.python.access.gitlab_credentials")
    access = import_script_module("lib.python.access.gitlab")
    declared = [
        step["source"] for step in CATALOG.ACCESS_PROTOCOL[ENDPOINTS.GITLAB_AUTHORITY]
    ]

    for name in CATALOG.GITLAB_VARIABLES:
        assert any(name in source for source in declared), name
    assert credentials.GITLAB_VARIABLES is CATALOG.GITLAB_VARIABLES
    assert access.GITLAB_VARIABLES is CATALOG.GITLAB_VARIABLES


def test_the_declared_target_protocol_is_the_chain_the_code_searches() -> None:
    """`TARGET_PROTOCOL` is published, so reordering it must not be free.
    :returns: None; assertions in the body validate the regression.
    """
    declared = [step["source"] for step in CATALOG.TARGET_PROTOCOL]
    searched = [source for source, _path in PROJECT_BINDING.target_candidates()]

    # No CI_SKILLS_TARGET in this environment, so that tier is absent from the
    # live chain; the remaining order must be exactly the declared one.
    assert [step for step in declared if step != "env:CI_SKILLS_TARGET"] == searched
    assert [step["location"] for step in CATALOG.TARGET_PROTOCOL][1:] == [
        f"./{CATALOG.PROJECT_DIR}/{CATALOG.TARGET_FILENAME}",
        f"~/{CATALOG.PROJECT_DIR}/{CATALOG.TARGET_FILENAME}",
    ]


@pytest.mark.parametrize(
    ("script", "values", "missing"),
    (
        ("gitlab_job.py", {}, ["--job-url"]),
        ("gitlab_job.py", {"action": "get", "job_url": ""}, ["--job-url"]),
        ("gitlab_job.py", {"action": "list"}, []),
        ("gitlab_job.py", {"action": "unregistered"}, ["--job-url"]),
        ("storage_report.py", {}, []),
        ("storage_report.py", {"action": "get"}, []),
        ("gitlab_agent.py", {"action": "delete"}, ["--run-id", "--agent-name"]),
        (
            "gitlab_agent.py",
            {"action": "delete", "run_id": "test-run"},
            ["--agent-name"],
        ),
        (
            "gitlab_job.py",
            {"action": "get", "job_url": "https://gitlab.example.test/g/p/-/jobs/1"},
            [],
        ),
    ),
)
def test_a_declared_required_option_is_enforced_before_any_authority(
    script: str, values: dict[str, str], missing: list[str]
) -> None:
    """Use the selected verb's fields, including an explicitly empty requirement."""
    assert (
        CATALOG.missing_required_options(script, argparse.Namespace(**values))
        == missing
    )


@pytest.mark.parametrize(
    ("policy", "reads", "live_plan", "receipt_modes", "report_modes"),
    (
        (
            MODES.GITLAB_MODE_POLICY,
            ("verify",),
            True,
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "read (verify without mode flags)"
            ),
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "live-plan (--live-plan); read (verify without mode flags). "
                "Not allowed in offline mode (the default for changes)."
            ),
        ),
        (
            MODES.TOOL_POD_MODE_POLICY,
            (),
            True,
            "confirmed apply (--apply --confirm-plan SHA256)",
            (
                "offline (--dry-run); confirmed apply (--apply --confirm-plan SHA256); "
                "live-plan (--live-plan)."
            ),
        ),
        (
            MODES.GITLAB_MODE_POLICY,
            ("get", "list"),
            True,
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "read (get/list without mode flags)"
            ),
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "live-plan (--live-plan); read (get/list without mode flags). "
                "Not allowed in offline mode (the default for changes)."
            ),
        ),
        (
            MODES.GITLAB_MODE_POLICY,
            (),
            False,
            "confirmed apply (--apply --confirm-plan SHA256)",
            (
                "confirmed apply (--apply --confirm-plan SHA256). "
                "Not allowed in offline mode (the default for changes)."
            ),
        ),
        (
            replace(MODES.GITLAB_MODE_POLICY, default_mode=MODES.ActionMode.READ),
            ("get",),
            None,
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "read (get without mode flags)"
            ),
            (
                "confirmed apply (--apply --confirm-plan SHA256); "
                "read (get without mode flags). Not allowed in offline mode."
            ),
        ),
    ),
    ids=("agent", "tool-pod", "runner", "gitlab-write", "read-default"),
)
def test_discovery_distinguishes_receipts_from_other_persisted_outputs(
    policy: MODES.ActionModePolicy,
    reads: tuple[str, ...],
    live_plan: bool | None,
    receipt_modes: str,
    report_modes: str,
) -> None:
    """Describe persistence for the distinct mode sets used by shipped commands."""
    mode_flags = {"live_plan": live_plan} if live_plan is not None else {}
    options = CATALOG.persistence_options(
        policy,
        "write the operation receipt",
        read_operations=reads,
        **mode_flags,
    )

    assert options == {
        "--receipt-out": f"write the operation receipt. Allowed in {receipt_modes}. "
        "Not allowed in offline or live-plan mode.",
        "--output-dir": f"{CATALOG.UNIVERSAL_OPTIONS['--output-dir']}. "
        f"Allowed in {report_modes}",
        "--log-file": f"{CATALOG.UNIVERSAL_OPTIONS['--log-file']}. "
        f"Allowed in {report_modes}",
    }


@pytest.mark.parametrize(
    ("name", "slug"),
    (
        ("Toolbox v2_Ready!", "toolbox-v2_ready"),
        ("API v2_Examples / OCI", "api-v2_examples--oci"),
        ("?!", "reference"),
    ),
)
def test_reference_slug_normalizes_a_display_name(name: str, slug: str) -> None:
    """Keep emitted reference pointers compatible with the documented alphabet."""
    assert CATALOG.reference_slug(name) == slug


def test_unknown_proposition_reports_the_lookup_reason() -> None:
    """Return the catalog lookup reason used by the installed reference command."""
    with pytest.raises(ValueError, match="^path_unknown$"):
        CATALOG.proposition("missing-unit-command")


def test_offline_catalog_expands_its_declared_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expand optional help and task references for a selected offline tool."""
    script = "inspect_inputs.py"
    name = "project binding"
    output_modes = {"json": "Validated input values"}
    usage = "inspect_inputs.py --json"
    command = {
        "kind": "inspect_inputs",
        "purpose": "Inspect declared input files.",
        "use_when": "Read inputs before choosing a provider.",
        "requires": (),
        "capabilities": (),
        "options": {},
        "references": (name,),
        "returns": "An input summary.",
        "output_modes": output_modes,
        "usage": usage,
    }
    monkeypatch.setattr(CATALOG, "COMMANDS", {script: command})

    assert CATALOG.manifest()["read_only"] is True
    offline = CATALOG.proposition()["offline"]
    assert script in offline["tools"]
    assert offline["reference"] == []
    selected = CATALOG.proposition("offline")
    assert selected["tools"] == offline["tools"]
    assert selected["reference"] == [
        {
            "name": name,
            "summary": "Project target and credential binding.",
            "pointer": "get project-binding",
        },
    ]
    contract = CATALOG.describe(script)
    assert contract["output_modes"] == output_modes
    assert contract["usage"] == usage


def test_command_help_formatter_preserves_tokens_and_indentation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrap prose cleanly without splitting option flags or long tokens."""
    formatter = HELP.CommandHelpFormatter("tool.py")
    wrap_calls: list[dict[str, object]] = []
    fill_calls: list[dict[str, object]] = []
    real_wrap = textwrap.wrap
    real_fill = textwrap.fill

    def spy_wrap(text: str, width: int = 70, **kwargs: object) -> list[str]:
        wrap_calls.append({"width": width, **kwargs})
        return real_wrap(text, width, **kwargs)

    def spy_fill(text: str, width: int = 70, **kwargs: object) -> str:
        fill_calls.append({"width": width, **kwargs})
        return real_fill(text, width, **kwargs)

    monkeypatch.setattr(HELP.textwrap, "wrap", spy_wrap)
    monkeypatch.setattr(HELP.textwrap, "fill", spy_fill)

    sample = "  use   --long-option   superlongunbreakabletoken  "
    assert formatter._split_lines(sample, 16) == [
        "use",
        "--long-option",
        "superlongunbreakabletoken",
    ]
    assert wrap_calls == [
        {"width": 16, "break_long_words": False, "break_on_hyphens": False}
    ]

    assert formatter._fill_text(sample, 16, "  ") == (
        "  use\n  --long-option\n  superlongunbreakabletoken"
    )
    assert fill_calls == [
        {
            "width": 16,
            "initial_indent": "  ",
            "subsequent_indent": "  ",
            "break_long_words": False,
            "break_on_hyphens": False,
        }
    ]


def test_command_help_readers_validate_text_labels_and_examples() -> None:
    """Validate optional text, label maps, and example sequences in CommandHelp."""
    empty = HELP.CommandHelp({})
    assert empty.text("missing") == ""
    assert empty.text("missing", "fallback") == "fallback"
    assert HELP.CommandHelp({"purpose": "ok"}).text("purpose", "fallback") == "ok"
    with pytest.raises(TypeError, match=r"^catalogue field purpose must be text$"):
        HELP.CommandHelp({"purpose": 42}).text("purpose")

    assert empty.labels("options") == {}
    assert HELP.CommandHelp({"options": {"--json": "Emit JSON"}}).labels("options") == {
        "--json": "Emit JSON"
    }
    for bad_labels in (["not-a-map"], {1: "value"}, {"--flag": 2}):
        with pytest.raises(
            TypeError, match=r"^catalogue field options must map text to text$"
        ):
            HELP.CommandHelp({"options": bad_labels}).labels("options")

    assert empty.examples("tool.py") == ["Inspect the command: tool.py --describe"]
    assert HELP.CommandHelp({"examples": []}).examples("tool.py") == []
    assert HELP.CommandHelp(
        {"examples": [{"description": "Check state", "command": "tool.py --json"}]}
    ).examples("tool.py") == ["Check state: tool.py --json"]
    for bad_examples in (123, "bad", b"bad"):
        with pytest.raises(TypeError, match=r"^catalogue examples must be a sequence$"):
            HELP.CommandHelp({"examples": bad_examples}).examples("tool.py")
    with pytest.raises(TypeError, match=r"^catalogue example must be a mapping$"):
        HELP.CommandHelp({"examples": ["bad"]}).examples("tool.py")
    for bad_row in (
        {"description": 1, "command": "tool.py"},
        {"description": "Run", "command": 2},
    ):
        with pytest.raises(TypeError, match=r"^catalogue example fields must be text$"):
            HELP.CommandHelp({"examples": [bad_row]}).examples("tool.py")


@pytest.mark.parametrize(
    ("arguments", "expected"),
    (
        (["get"], "get"),
        (["--json", "list"], "list"),
        (["--project", "list"], None),
        (["--project=list", "get"], "get"),
        (["--one", "list"], None),
        (["--project"], None),
        (["unknown"], None),
    ),
)
def test_command_help_selected_verb_skips_option_values_and_dangling_flags(
    arguments: list[str], expected: str | None
) -> None:
    """Resolve the explicit verb without mistaking option values for subcommands."""
    parser = argparse.ArgumentParser(prog="tool.py", add_help=False)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--project")
    parser.add_argument("--one", nargs=1)
    helper = HELP.CommandHelp({"subcommands": {"get": {}, "list": {}}})

    assert helper.selected_verb(parser, arguments) == expected


def test_command_help_discovery_projects_command_and_verb_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project command-level and verb-level discovery records with all fallbacks."""
    from types import MappingProxyType

    command = "dir/sub/sample.py"
    monkeypatch.setattr(
        HELP,
        "HELP_VERB_OPTIONS",
        MappingProxyType(
            {
                **HELP.HELP_VERB_OPTIONS,
                command: MappingProxyType(
                    {"get": ("--filter",), "create": ("--title",), "delete": ()}
                ),
            }
        ),
    )
    parser = argparse.ArgumentParser(prog="sample.py", add_help=False)
    parser.add_argument("--json", action="store_true", help="parser json")
    parser.add_argument("--yaml", action="store_true", help="parser yaml")
    parser.add_argument("--human", action="store_true", help="parser human")
    parser.add_argument("--binding", help="parser binding")
    parser.add_argument("--bare")
    parser.add_argument("--secret", help=argparse.SUPPRESS)
    parser.add_argument("--job-url", help="job url")
    parser.add_argument("--filter", help="filter text")
    parser.add_argument("--title", help="title text")

    document = {
        "command": command,
        "purpose": "Root purpose.",
        "use_when": "Root use_when.",
        "options": {
            "--json": "Catalog JSON",
            "--yaml": "Catalog YAML",
            "--human": "Catalog Human",
        },
        "examples": [
            {
                "description": "Declared get example",
                "command": "sample.py get --filter ok --json",
            },
            {
                "description": "Secondary get example",
                "command": "sample.py get --filter other --json",
            },
        ],
        "subcommands": {
            "get": {"purpose": "Verb get purpose.", "mutates": False},
            "create": {"required_options": ["--job-url"], "mutates": True},
            "delete": {"purpose": "Delete item."},
        },
    }
    helper = HELP.CommandHelp(document)

    full = helper.discovery(parser, None)
    assert full == {
        "schema_version": "1.0",
        "command": command,
        "summary": "Root purpose.",
        "description": "Root use_when.",
        "examples": [
            {
                "description": "Declared get example",
                "command": "sample.py get --filter ok --json",
            },
            {
                "description": "Root purpose.",
                "command": 'sample.py create --job-url "$JOB_URL" --dry-run --json',
            },
            {
                "description": "Delete item.",
                "command": "sample.py delete --json",
            },
        ],
        "options": {
            "--json": "Catalog JSON",
            "--yaml": "Catalog YAML",
            "--human": "Catalog Human",
            "--binding": "parser binding",
            "--bare": "",
            "--job-url": "job url",
            "--filter": "filter text",
            "--title": "title text",
        },
        "output_modes": {
            "json": "Catalog JSON",
            "yaml": "Catalog YAML",
            "human": "Catalog Human",
        },
        "usage": "sample.py {get,create,delete} [options]",
        "subcommands": {
            "get": {
                "purpose": "Verb get purpose.",
                "usage": "sample.py get [options]",
                "example": {
                    "description": "Declared get example",
                    "command": "sample.py get --filter ok --json",
                },
                "required_options": [],
                "optional_options": [
                    "--json",
                    "--yaml",
                    "--human",
                    "--binding",
                    "--bare",
                    "--filter",
                ],
                "mutates": False,
            },
            "create": {
                "purpose": "Root purpose.",
                "usage": 'sample.py create --job-url "$JOB_URL" [options]',
                "example": {
                    "description": "Root purpose.",
                    "command": 'sample.py create --job-url "$JOB_URL" --dry-run --json',
                },
                "required_options": ["--job-url"],
                "optional_options": [
                    "--json",
                    "--yaml",
                    "--human",
                    "--binding",
                    "--bare",
                    "--title",
                ],
                "mutates": True,
            },
            "delete": {
                "purpose": "Delete item.",
                "usage": "sample.py delete [options]",
                "example": {
                    "description": "Delete item.",
                    "command": "sample.py delete --json",
                },
                "required_options": [],
                "optional_options": [
                    "--json",
                    "--yaml",
                    "--human",
                    "--binding",
                    "--bare",
                ],
                "mutates": False,
            },
        },
    }
    assert full["subcommands"]["delete"]["mutates"] is False

    scoped = helper.discovery(parser, "create")
    assert scoped == {
        "schema_version": "1.0",
        "command": command,
        "summary": "Root purpose.",
        "description": "Root use_when.",
        "examples": [
            {
                "description": "Root purpose.",
                "command": 'sample.py create --job-url "$JOB_URL" --dry-run --json',
            }
        ],
        "options": {
            "--json": "Catalog JSON",
            "--yaml": "Catalog YAML",
            "--human": "Catalog Human",
            "--binding": "parser binding",
            "--bare": "",
            "--job-url": "job url",
            "--title": "title text",
        },
        "output_modes": {
            "json": "Catalog JSON",
            "yaml": "Catalog YAML",
            "human": "Catalog Human",
        },
        "usage": 'sample.py create --job-url "$JOB_URL" [options]',
        "subcommands": {"create": full["subcommands"]["create"]},
    }

    overrides = HELP.CommandHelp(
        {
            "command": command,
            "summary": "Explicit summary.",
            "purpose": "Unused purpose.",
            "description": "Explicit description.",
            "use_when": "Unused use_when.",
            "usage": "sample.py custom",
            "output_modes": {"ndjson": "Line-delimited JSON"},
            "subcommands": {"delete": {"purpose": "Delete item."}},
        }
    ).discovery(parser, None)
    assert overrides["summary"] == "Explicit summary."
    assert overrides["description"] == "Explicit description."
    assert overrides["usage"] == "sample.py custom"
    assert overrides["output_modes"] == {"ndjson": "Line-delimited JSON"}


def test_command_help_render_covers_all_sections_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render all ordered help sections, verb filtering, defaults, and references."""
    refs = {
        "with_refs.py": {
            "reference": [
                {
                    "name": "Binding Guide",
                    "summary": "Explains target binding.",
                    "pointer": "get binding-guide",
                }
            ]
        },
        "no_refs.py": {"reference": []},
    }
    monkeypatch.setattr(HELP, "proposition", lambda name: refs[name])

    def make_parser(prog: str) -> argparse.ArgumentParser:
        result = argparse.ArgumentParser(
            prog=prog, add_help=False, formatter_class=HELP.CommandHelpFormatter
        )
        result.add_argument("-j", "--json", action="store_true", help="raw json")
        result.add_argument("--yaml", action="store_true", help="raw yaml")
        result.add_argument("--human", action="store_true", help="raw human")
        result.add_argument("--extra", help="extra parser flag")
        return result

    parser_a = make_parser("tool-a.py")
    full_text = HELP.CommandHelp(
        {
            "command": "with_refs.py",
            "summary": "Explicit summary.",
            "purpose": "Fallback purpose.",
            "description": "Explicit description.",
            "use_when": "Fallback use_when.",
            "requires_authorities": ["gitlab", "kubernetes"],
            "required_options": ["--req-a", "--req-b"],
            "side_effects": "Writes state.",
            "returns": "Structured report.",
            "credentials": ["GITLAB_TOKEN: API token", "KUBECONFIG: Cluster file"],
            "examples": [{"description": "Run tool", "command": "tool-a.py --json"}],
            "options": {"--json": "Catalog JSON label"},
            "output_modes": {"compact": "One line"},
            "usage": "tool-a.py --run",
            "exit_codes": {"0": "OK", "2": "Blocked"},
        }
    ).render(parser_a)

    headings = [
        "Summary:\n",
        "Description:\n",
        "Examples:\n",
        "Options:\n",
        "Output modes:\n",
        "Usage:\n",
        "References:\n",
    ]
    positions = [full_text.index(heading) for heading in headings]
    assert positions == sorted(positions)
    summary_section = full_text[positions[0] : positions[1]]
    description_section = " ".join(full_text[positions[1] : positions[2]].split())
    examples_section = " ".join(full_text[positions[2] : positions[3]].split())
    options_section = full_text[positions[3] : positions[4]]
    modes_section = full_text[positions[4] : positions[5]]
    usage_section = full_text[positions[5] : positions[6]]
    refs_section = " ".join(full_text[positions[6] :].split())

    assert "Explicit summary." in summary_section
    assert "Providers:" not in summary_section
    assert "Explicit description." in description_section
    assert (
        "Providers: gitlab, kubernetes. Configure access for "
        "those required by the selected operation."
    ) in description_section
    assert "Requires: --req-a, --req-b." in description_section
    assert "Side effects: Writes state." in description_section
    assert "Returns: Structured report." in description_section
    assert "\n  Credentials:\n" in full_text
    assert "GITLAB_TOKEN: API token" in description_section
    assert "KUBECONFIG: Cluster file" in description_section
    assert "Run tool: tool-a.py --json" in examples_section
    assert "Catalog JSON label" in options_section
    assert "--extra" in options_section
    assert "compact: One line" in modes_section
    assert "tool-a.py --run" in usage_section
    assert "Exit 0: OK." in usage_section
    assert "Exit 2: Blocked." in usage_section
    assert "Binding Guide: Explains target binding." in refs_section
    assert "reference.py get binding-guide" in refs_section

    parser_b = make_parser("tool-b.py")
    expected_usage = parser_b.format_usage().strip()
    fallback_text = HELP.CommandHelp(
        {
            "command": "no_refs.py",
            "purpose": "Fallback purpose.",
            "use_when": "Fallback use_when.",
            "required_options": ["--root-only"],
            "subcommands": {
                "create": {"required_options": ["--a", "--b"]},
                "list": {},
            },
            "options": {
                "--json": "Emit JSON",
                "--yaml": "Emit YAML",
                "--human": "Emit Human",
            },
        }
    ).render(parser_b, verb="create")

    assert "Fallback purpose." in fallback_text
    assert "Fallback use_when." in fallback_text
    assert "Providers:" not in fallback_text
    assert "Requires:" not in fallback_text
    assert "create requires: --a, --b." in " ".join(fallback_text.split())
    assert "list requires:" not in fallback_text
    assert "Side effects:" not in fallback_text
    assert "Returns:" not in fallback_text
    assert "Credentials:" not in fallback_text
    assert "Inspect the command: tool-b.py --describe" in fallback_text
    options_b = fallback_text[
        fallback_text.index("Options:\n") : fallback_text.index("Output modes:\n")
    ]
    assert "--json" in options_b
    assert "Emit JSON" in options_b
    assert "--extra" not in options_b
    modes_b = fallback_text[
        fallback_text.index("Output modes:\n") : fallback_text.index("Usage:\n")
    ]
    assert [line.strip() for line in modes_b.splitlines() if line.strip()] == [
        "Output modes:",
        "json: Emit JSON",
        "yaml: Emit YAML",
        "human: Emit Human",
    ]
    usage_b = " ".join(fallback_text[fallback_text.index("Usage:\n") :].split())
    assert expected_usage in usage_b
    assert "References:" not in fallback_text

    minimal_text = HELP.CommandHelp(
        {"command": "no_refs.py", "purpose": "Minimal.", "use_when": "Minimal use."}
    ).render(make_parser("tool-c.py"))
    assert "Requires:" not in minimal_text


def test_command_help_schema_immutability_and_independent_verb_contracts() -> None:
    """Validate command-help schema, HELP_VERB_OPTIONS immutability, and all 34 CLIs."""
    from copy import deepcopy

    from jsonschema import Draft202012Validator, ValidationError

    # 1. HELP_VERB_OPTIONS and its inner per-command verb mappings are immutable.
    with pytest.raises(TypeError):
        CATALOG.HELP_VERB_OPTIONS["injected.py"] = {}  # type: ignore[index]

    skill_bin = REPO_ROOT / "ci-skills" / "bin"
    read_cli = import_script_module("lib.python.core.read_cli")
    node_local_cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    def _parser_for(command_name: str) -> argparse.ArgumentParser:
        if command_name == "bin/ci-api":
            return read_cli.build_api_parser()
        if command_name == "bin/ci-binary-build":
            return read_cli.build_binary_parser()
        if command_name in CATALOG.NODE_LOCAL_COMMANDS:
            return node_local_cli.parser(command_name.removesuffix(".py"))
        mod = load_module(
            f"help_test_{command_name.removesuffix('.py').replace('-', '_')}",
            skill_bin / command_name,
        )
        builder = getattr(mod, "build_parser", None) or mod.parser
        return builder()

    for command_name, verb_map in CATALOG.HELP_VERB_OPTIONS.items():
        with pytest.raises(TypeError):
            verb_map["injected"] = ()  # type: ignore[index]
        contract = CATALOG.describe(command_name)
        assert set(verb_map) == set(contract["subcommands"])
        parser_flags = {
            flag
            for action in _parser_for(command_name)._actions
            for flag in action.option_strings
        }
        for verb_name, specific_flags in verb_map.items():
            assert set(specific_flags) <= parser_flags
            required_flags = set(
                contract["subcommands"][verb_name].get("required_options", [])
            )
            assert set(specific_flags).isdisjoint(required_flags)

    # 2. Metaschema check and negative fixture checks on schemas/command-help.schema.json.
    schema = json.loads(
        (REPO_ROOT / "schemas" / "command-help.schema.json").read_text(encoding="utf-8")
    )
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    # 3. Validate ALL 34 real commands + every verb in-memory AND via -h --json / --json -h.

    all_commands = (
        *CATALOG.COMMANDS,
        *CATALOG.NODE_LOCAL_COMMANDS,
        *CATALOG.READ_COMMANDS,
        *CATALOG.DISCOVERY_COMMANDS,
    )
    assert len(all_commands) == 34

    sample_valid: dict[str, object] | None = None
    for command_name in all_commands:
        contract = (
            CATALOG.describe_node(command_name)
            if command_name in CATALOG.NODE_LOCAL_COMMANDS
            else CATALOG.describe(command_name)
        )
        helper = HELP.CommandHelp(contract)
        verbs = tuple(contract.get("subcommands") or ())
        for verb in (None, *verbs):
            cli = _parser_for(command_name)
            if cli.help_contract is None:
                cli.prog = Path(command_name).name
            # In-memory discovery document must validate directly against schema.
            record = helper.discovery(cli, verb)
            validator.validate(record)
            if sample_valid is None:
                sample_valid = deepcopy(record)

            # Both flag orders (-h --json and --json -h) emit identical single-line JSON.
            prefix = (verb,) if verb else ()
            cli.requested = (*prefix, "-h", "--json")
            out_a = cli.format_help()
            cli.requested = (*prefix, "--json", "-h")
            out_b = cli.format_help()
            assert out_a == out_b
            assert "\n" not in out_a.strip()
            parsed = json.loads(out_a)
            validator.validate(parsed)
            assert parsed == record

    # 4. Independent option membership, mutates inheritance, & primary example assertions.
    mr_update = HELP.CommandHelp(CATALOG.describe("gitlab_mr.py")).discovery(
        _parser_for("gitlab_mr.py"), "update"
    )
    assert "--mr-iid" in mr_update["subcommands"]["update"]["required_options"]
    assert "--description-file" in mr_update["options"]
    assert "--milestone-id" in mr_update["options"]
    assert (
        "--description-file" in mr_update["subcommands"]["update"]["optional_options"]
    )
    assert "--milestone-id" in mr_update["subcommands"]["update"]["optional_options"]
    for create_only in ("--source-branch", "--target-branch", "--title"):
        assert create_only not in mr_update["options"]
    assert "--milestone-id" in mr_update["subcommands"]["update"]["example"]["command"]

    pipe_help = HELP.CommandHelp(CATALOG.describe("gitlab_pipeline.py"))
    pipe_start = pipe_help.discovery(_parser_for("gitlab_pipeline.py"), "start")
    pipe_get = pipe_help.discovery(_parser_for("gitlab_pipeline.py"), "get")
    pipe_watch = pipe_help.discovery(_parser_for("gitlab_pipeline.py"), "watch")
    assert "--file-variable" in pipe_start["options"]
    assert "--file-variable" in pipe_start["subcommands"]["start"]["optional_options"]
    assert "--file-variable" not in pipe_get["options"]
    assert "--file-variable" not in pipe_watch["options"]
    assert "--live-plan" in pipe_start["subcommands"]["start"]["example"]["command"]

    bp_get = HELP.CommandHelp(
        CATALOG.describe("gitlab_branch_protection.py")
    ).discovery(_parser_for("gitlab_branch_protection.py"), "get")
    assert bp_get["subcommands"]["get"]["mutates"] is False
    assert "--push-access-level" not in bp_get["options"]
    assert "--apply" not in bp_get["options"]

    gpu_help = HELP.CommandHelp(CATALOG.describe("nvidia_gpu_operator.py"))
    gpu_hc = gpu_help.discovery(_parser_for("nvidia_gpu_operator.py"), "health-check")
    gpu_pause = gpu_help.discovery(_parser_for("nvidia_gpu_operator.py"), "pause")
    gpu_resume = gpu_help.discovery(_parser_for("nvidia_gpu_operator.py"), "resume")
    assert gpu_hc["subcommands"]["health-check"]["mutates"] is False
    assert "--node" in gpu_hc["options"]
    assert "--node" in gpu_pause["options"]
    assert "--node" in gpu_resume["options"]
    assert "--scope" not in gpu_hc["options"]
    assert "--apply" not in gpu_hc["options"]

    runner_help = HELP.CommandHelp(CATALOG.describe("gitlab_runner.py"))
    for runner_verb in CATALOG.HELP_VERB_OPTIONS["gitlab_runner.py"]:
        runner_scoped = runner_help.discovery(
            _parser_for("gitlab_runner.py"), runner_verb
        )
        assert "--project" in runner_scoped["options"]
        if runner_verb in {"bind-project", "rename-tag", "set-name", "set-protected"}:
            assert "--group" not in runner_scoped["options"]
        else:
            assert "--group" in runner_scoped["options"]

    var_help = HELP.CommandHelp(CATALOG.describe("gitlab_variable.py"))
    var_get = var_help.discovery(_parser_for("gitlab_variable.py"), "get")
    var_list = var_help.discovery(_parser_for("gitlab_variable.py"), "list")
    var_update = var_help.discovery(_parser_for("gitlab_variable.py"), "update")
    assert "--environment-scope" in var_get["options"]
    assert "--environment-scope" in var_update["options"]
    assert "--environment-scope" not in var_list["options"]
    assert "--value" not in var_get["options"]
    assert "--apply" not in var_get["options"]

    milestone_help = HELP.CommandHelp(
        CATALOG.describe("gitlab_milestone.py")
    ).discovery(_parser_for("gitlab_milestone.py"), None)
    assert milestone_help["subcommands"]["create"]["mutates"] is True
    assert milestone_help["subcommands"]["update"]["mutates"] is True
    assert milestone_help["subcommands"]["adjust-time"]["mutates"] is True

    # Two-token examples (program + verb) must still match the verb.
    two_token_doc = {
        "command": "two_token.py",
        "purpose": "Two-token test.",
        "use_when": "Testing two-token example matching.",
        "examples": [
            {"description": "Single token skipped", "command": "two_token.py"},
            {"description": "Exact two-token ping", "command": "two_token.py ping"},
        ],
        "subcommands": {"ping": {"purpose": "Ping verb."}},
    }
    two_token_parser = argparse.ArgumentParser(prog="two_token.py", add_help=False)
    two_token_help = HELP.CommandHelp(two_token_doc).discovery(two_token_parser, None)
    assert two_token_help["subcommands"]["ping"]["example"] == {
        "description": "Exact two-token ping",
        "command": "two_token.py ping",
    }

    agent_view = HELP.CommandHelp(CATALOG.describe("gitlab_agent.py"))
    agent_help = agent_view.discovery(_parser_for("gitlab_agent.py"), None)
    assert agent_help["subcommands"]["connect"]["mutates"] is True
    assert agent_help["subcommands"]["verify"]["mutates"] is False
    assert agent_help["subcommands"]["delete"]["mutates"] is True
    for agent_verb in ("connect", "verify", "delete"):
        scoped = agent_view.discovery(_parser_for("gitlab_agent.py"), agent_verb)
        assert "--run-id" in scoped["options"]
        assert "--namespace" in scoped["options"]

    # Uncurated multi-verb CLIs preserve flags required by another verb when optional here.
    wiki_update = HELP.CommandHelp(CATALOG.describe("gitlab_wiki.py")).discovery(
        _parser_for("gitlab_wiki.py"), "update"
    )
    assert "--title" in wiki_update["options"]
    assert "--title" in wiki_update["subcommands"]["update"]["optional_options"]
    runner_create = HELP.CommandHelp(
        CATALOG.describe("create_selfhosted_runner.py")
    ).discovery(_parser_for("create_selfhosted_runner.py"), "create")
    assert "--name" in runner_create["options"]
    assert "--namespace" in runner_create["options"]
    pod_prepare = HELP.CommandHelp(CATALOG.describe("prepare_tool_pod.py")).discovery(
        _parser_for("prepare_tool_pod.py"), "prepare"
    )
    assert "--run-id" in pod_prepare["options"]

    ref_help = HELP.CommandHelp(CATALOG.describe("reference.py")).discovery(
        _parser_for("reference.py"), None
    )
    assert ref_help["subcommands"] == {}
    assert any(row["command"] == "reference.py" for row in ref_help["examples"])

    node_help = HELP.CommandHelp(CATALOG.describe_node("ceph_kernel.py")).discovery(
        _parser_for("ceph_kernel.py"), None
    )
    assert node_help["subcommands"] == {}
    assert "--classification" in node_help["options"]
    assert node_help["examples"] == [
        {
            "description": node_help["summary"],
            "command": "ceph_kernel.py --describe --json",
        }
    ]

    # 5. Negative schema fixtures: missing required field, unknown property, wrong type, dupes.
    assert sample_valid is not None
    missing_usage = deepcopy(sample_valid)
    del missing_usage["usage"]
    with pytest.raises(ValidationError):
        validator.validate(missing_usage)

    unknown_prop = {**sample_valid, "unexpected_field": True}
    with pytest.raises(ValidationError):
        validator.validate(unknown_prop)

    wrong_type = {**sample_valid, "command": 123}
    with pytest.raises(ValidationError):
        validator.validate(wrong_type)

    dup_options = deepcopy(sample_valid)
    first_verb = next(iter(dup_options["subcommands"]))  # type: ignore[arg-type]
    dup_options["subcommands"][first_verb]["required_options"] = ["--x", "--x"]  # type: ignore[index]
    with pytest.raises(ValidationError):
        validator.validate(dup_options)
