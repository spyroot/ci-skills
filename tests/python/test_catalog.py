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
from collections.abc import MutableSet
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import REPO_ROOT, SCRIPT_ROOT, import_script_module, load_module

CATALOG = import_script_module("lib.python.core.catalog")
CLI = import_script_module("lib.python.core.cli")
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
