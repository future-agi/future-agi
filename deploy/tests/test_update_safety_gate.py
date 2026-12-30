"""Daemon-free developer-gate contract and bad/safe fixtures (stdlib only)."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("update_safety_gate", ROOT / "scripts/check_update_safety.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def registry():
    return {"schema_version": 1, "tables": [
        {"database": db, "table": table, "reason": "Traffic-proportional fact history", "source": "fixture"}
        for db, table in (("postgres", "hot_events"), ("trajectdb", "spans"))]}


def reviewed(risks):
    return {"schema_version": 1, "risk_classes": sorted({r["risk_class"] for r in risks}),
            "tables": sorted({r["table"] for r in risks}),
            "mitigation": "Backfill in batches of 500 with a bounded transaction and a resumable cursor.",
            "review": "https://github.com/future-agi/future-agi/pull/123#discussion_r456",
            "reviewer": "fixture-reviewer", "large_volume_rehearsal": True}


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.contract = gate.document(ROOT / "deploy/update/automatic-layout.json")
        self.model = {"services": {}, "volumes": copy.deepcopy(self.contract["volumes"])}
        for name, row in self.contract["services"].items():
            self.model["services"][name] = {"profiles": row["profiles"], "restart": row["restart"], "volumes": copy.deepcopy(row["mounts"])}
            if row.get("tmpfs"):
                self.model["services"][name]["tmpfs"] = [target + ":rw,nosuid,nodev" for target in row["tmpfs"]]

    def fails(self):
        with self.assertRaisesRegex(gate.GateError, "update .*automatic-layout|update docker-compose"):
            gate.check_layout(self.model, self.contract)

    def test_current_layout_passes(self):
        gate.check_layout(self.model, self.contract)

    def test_new_service_fails(self):
        self.model["services"]["writer"] = {"restart": "unless-stopped"}
        self.fails()

    def test_reviewed_new_service_still_needs_storage_coverage(self):
        self.model["services"]["writer"] = {"restart": "no"}
        self.contract["services"]["writer"] = {"profiles": [], "restart": "no", "mounts": []}
        self.fails()
        self.contract["service_storage"]["writer"] = {"volumes": [], "ephemeral": True, "reason": "Stateless fixture service"}
        gate.check_layout(self.model, self.contract)

    def test_new_named_volume_fails(self):
        self.model["volumes"]["unbacked"] = {}
        self.fails()

    def test_new_bind_fails(self):
        self.model["services"]["app"]["volumes"].append({"type": "bind", "source": "./new", "target": "/unbacked"})
        self.fails()

    def test_bind_propagation_change_fails(self):
        mount = next(m for m in self.model["services"]["app"]["volumes"] if m["type"] == "bind")
        mount["bind"] = {"propagation": "shared"}
        self.fails()

    def test_compose_default_bind_variants_pass(self):
        for options in ({}, {"create_host_path": True}):
            for service in self.model["services"].values():
                for mount in service["volumes"]:
                    if mount["type"] == "bind":
                        mount["bind"] = options
            gate.check_layout(self.model, self.contract)

    def test_new_profile_fails(self):
        self.model["services"]["app"]["profiles"] = ["new"]
        self.fails()

    def test_unsafe_restarts_fail(self):
        for restart in ("always", "on-failure", "on-failure:3"):
            with self.subTest(restart=restart):
                self.model["services"]["app"]["restart"] = restart
                self.fails()

    def test_no_restart_is_supported_when_reviewed(self):
        self.model["services"]["app"]["restart"] = "no"
        self.contract["services"]["app"]["restart"] = "no"
        gate.check_layout(self.model, self.contract)

    def test_new_volume_requires_coverage_even_after_contract_update(self):
        self.model["volumes"]["new"] = {}
        self.contract["volumes"]["new"] = {}
        self.fails()

    def test_missing_logical_domain_fails(self):
        self.contract["backup_coverage"]["app-data"]["domains"] = ["object_store"]
        self.fails()

    def test_missing_bind_coverage_fails(self):
        self.contract["bind_coverage"] = {}
        self.fails()

    def test_indirect_mount_and_swarm_restart_fail(self):
        for field, value in (("volumes_from", ["other"]),
                             ("deploy", {"restart_policy": {"condition": "any"}})):
            with self.subTest(field=field):
                self.model["services"]["app"][field] = value
                self.fails()
                del self.model["services"]["app"][field]

    def test_external_volume_fails(self):
        self.model["volumes"]["app-data"] = {"external": True}
        self.fails()

    def test_code_executor_runs_by_default_with_reviewed_tmpfs_scratch(self):
        self.assertEqual(self.contract["services"]["code-executor"],
                         {"profiles": [], "restart": "unless-stopped", "mounts": [], "tmpfs": ["/sandbox/scripts", "/tmp"]})
        self.assertEqual(self.contract["service_storage"]["code-executor"]["ephemeral"], True)
        self.assertEqual(self.contract["automatic_unsupported"]["services"], {})
        gate.check_layout(self.model, self.contract)

    def test_tmpfs_options_do_not_change_the_reviewed_target(self):
        for entries in (["/tmp", "/sandbox/scripts"], ["/tmp:size=64m", "/sandbox/scripts:rw,noexec,uid=65534"]):
            with self.subTest(entries=entries):
                self.model["services"]["code-executor"]["tmpfs"] = entries
                gate.check_layout(self.model, self.contract)

    def test_every_tmpfs_target_must_be_named(self):
        service = self.model["services"]["code-executor"]
        for entries in (["/tmp"], ["/tmp", "/sandbox/scripts", "/scratch"], ["/tmp", "/sandbox/other"],
                        ["/tmp", "/tmp:size=1m", "/sandbox/scripts"]):
            with self.subTest(entries=entries):
                service["tmpfs"] = entries
                self.fails()
        del service["tmpfs"]
        self.fails()
        self.model["services"]["app"]["tmpfs"] = ["/scratch"]
        self.fails()

    def test_tmpfs_target_cannot_shadow_a_mount(self):
        self.model["services"]["app"]["tmpfs"] = ["/data"]
        self.contract["services"]["app"]["tmpfs"] = ["/data"]
        self.fails()

    def test_not_covered_entries_need_a_reason_and_a_known_name(self):
        self.contract["automatic_unsupported"]["services"]["serving"] = "  "
        self.fails()
        self.contract["automatic_unsupported"]["services"]["serving"] = "Optional model-serving service is excluded in this fixture."
        gate.check_layout(self.model, self.contract)
        self.contract["automatic_unsupported"]["services"]["writer"] = "Not defined by Compose"
        self.fails()
        del self.contract["automatic_unsupported"]["services"]["writer"]
        del self.contract["automatic_unsupported"]["services"]["serving"]
        del self.contract["automatic_unsupported"]
        self.fails()


class EnvironmentTests(unittest.TestCase):
    def reference(self, default='"optional empty"', generated=False):
        return ('schema = 1\n[[part]]\n' + ('role = "generated"\n' if generated else '') +
                '[[part.section]]\n[[part.section.row]]\nkeys = ["TOKEN"]\nsetups = ["S"]\ndefault = ' + default + '\n')

    def test_required_variable_fails(self):
        for compose in ("value: ${TOKEN}", "value: ${TOKEN:?required}", "value: $TOKEN", "value: ${TOKEN:+present}"):
            with self.subTest(compose=compose), self.assertRaisesRegex(gate.GateError, "TOKEN.*env-generators"):
                gate.check_env(compose, self.reference(), set())

    def test_explicit_default_passes(self):
        for compose in ("value: ${TOKEN:-}", "value: ${TOKEN-default}"):
            gate.check_env(compose, self.reference(), set())

    def test_explicit_registry_not_generated_section_supplies_generator(self):
        gate.check_env("value: ${TOKEN}", self.reference(), {"TOKEN"})
        with self.assertRaises(gate.GateError):
            gate.check_env("value: ${TOKEN}", self.reference(generated=True), set())
        with self.assertRaises(gate.GateError):
            gate.check_env("value: ${TOKEN}", self.reference(), "fill_secret TOKEN gen_secret")

    def test_documented_required_with_compose_default_is_supported(self):
        gate.check_env("value: ${TOKEN:-}", self.reference(default='"required"'), set())
        with self.assertRaisesRegex(gate.GateError, "required Standalone TOKEN"):
            gate.check_env("services: {}", self.reference(default='"required"'), set())

    def test_setup_specific_required_default_fails(self):
        for default in ('{ S = "required", D = "optional empty" }', '{ "S D" = "no default", H = "optional empty" }',
                        "{ 'S' = 'required', D = 'optional empty' }"):
            with self.subTest(default=default), self.assertRaisesRegex(gate.GateError, "required Standalone TOKEN"):
                gate.check_env("services: {}", self.reference(default=default), set())

    def test_commented_toml_headers_do_not_hide_required_rows(self):
        for header in ('[[part.section.row]] # New setting', '[[ part . section . row ]] # supported TOML',
                       '[[part.section.row]] # comment with "quotes"'):
            reference = self.reference(default='{ S = "required", D = "optional empty" }').replace('[[part.section.row]]', header)
            with self.subTest(header=header), self.assertRaisesRegex(gate.GateError, 'required Standalone TOKEN'):
                gate.check_env('services: {}', reference, set())

    def test_toml_comments_preserve_generators_and_literal_hashes(self):
        reference = self.reference(default='{ S = "required" }', generated=True)
        reference = reference.replace('[[part]]', '[[part]] # credentials').replace('keys = ["TOKEN"]', 'keys = ["TOKEN"] # comment')
        gate.check_env('value: ${TOKEN}', reference, {"TOKEN"})
        gate.check_env('services: {}', self.reference(default='"optional # not required"'), set())

    def test_unsupported_toml_headers_refuse_instead_of_dropping_rows(self):
        for header in ('[["part".section.row]]', '[[part.section.row]] garbage'):
            with self.subTest(header=header), self.assertRaisesRegex(gate.GateError, 'unsupported table header'):
                gate.check_env('services: {}', self.reference().replace('[[part.section.row]]', header), set())

    def test_setup_specific_optional_default_and_generator_pass(self):
        gate.check_env("services: {}", self.reference(default='{ S = "optional empty", D = "required" }'), set())
        gate.check_env("value: ${TOKEN}", self.reference(default='{ "S D" = "required" }'), {"TOKEN"})

    def test_setup_specific_defaults_are_validated_not_guessed(self):
        for default in ('{ D = "optional empty" }', '{ S = "", "S D" = "required" }', '{ S = "", S = "required" }',
                        '{ S = false }', '{ S = "required" garbage }'):
            with self.subTest(default=default), self.assertRaises(gate.GateError):
                gate.check_env("services: {}", self.reference(default=default), set())

    def test_an_optional_addition_needs_a_default_somewhere_else(self):
        gate.check_env("a: ${TOKEN:-}\nb: x${TOKEN:+,app:y}", self.reference(), set())
        gate.check_env("b: x${TOKEN+,app:y}\na: ${TOKEN-}", self.reference(), set())
        with self.assertRaisesRegex(gate.GateError, "TOKEN.*env-generators"):
            gate.check_env("b: x${TOKEN:+,app:y}", self.reference(), set())

    def test_nested_default_checks_inner_variable(self):
        with self.assertRaisesRegex(gate.GateError, "UNKNOWN"):
            gate.check_env("value: ${TOKEN:-${UNKNOWN}}", self.reference(), set())

    def test_escaped_dollars_and_comments_pass(self):
        gate.check_env("# value: ${UNKNOWN}\nvalue: $$UNKNOWN", self.reference(), set())

    def test_current_reference_and_compose_pass(self):
        generators = gate.check_generators(ROOT, gate.document(ROOT / 'deploy/update/env-generators.json'))
        gate.check_env((ROOT / "docker-compose.yml").read_text(), (ROOT / "deploy/env-reference.toml").read_text(), generators)


class GeneratorRegistryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='generator-definition-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'generator.sh'
        self.registry = {"schema_version": 1, "generators": [{"variables": ["TOKEN"], "path": "generator.sh",
            "language": "shell", "symbol": "gen_token", "entrypoint": "write_secrets", "availability": "every_install",
            "reason": "Generates an absent token without changing retained credentials."}]}
        self.valid = 'gen_token() {\n printf token\n}\nwrite_secrets() {\n :\n}\n'
        self.path.write_text(self.valid)

    def test_exact_definitions_exist(self):
        self.assertEqual(gate.check_generators(self.root, self.registry), {"TOKEN"})

    def test_source_log_text_and_calls_are_not_definitions(self):
        variants = ['echo "gen_token() {"\n', "printf '%s' 'gen_token() {'\n", '# gen_token() {\n',
                    'gen_token\n', 'printf "message\ngen_token() {\n}\n"\n',
                    "cat <<'CODE'\ngen_token() {\n :\n}\nCODE\n"]
        for text in variants:
            self.path.write_text(text + 'write_secrets() { :; }\n')
            with self.subTest(text=text), self.assertRaises(gate.GateError):
                gate.check_generators(self.root, self.registry)

    def test_deleted_generator_or_entrypoint_fails(self):
        for name in ('gen_token', 'write_secrets'):
            self.path.write_text(self.valid.replace(name + '()', 'wrong()'))
            with self.subTest(name=name), self.assertRaisesRegex(gate.GateError, name):
                gate.check_generators(self.root, self.registry)

    def test_closed_registry_and_required_fields(self):
        for key in self.registry['generators'][0]:
            value = copy.deepcopy(self.registry)
            del value['generators'][0][key]
            with self.subTest(missing=key), self.assertRaises(gate.GateError):
                gate.check_generators(self.root, value)
        for value in ({**self.registry, 'unknown': True}, {**self.registry, 'schema_version': True}):
            with self.subTest(value=value), self.assertRaises(gate.GateError):
                gate.check_generators(self.root, value)

    def test_symlinked_generator_parent_cannot_supply_a_definition(self):
        directory = self.root / 'actual'
        directory.mkdir()
        (directory / 'generator.sh').write_text(self.valid)
        (self.root / 'linked').symlink_to(directory, target_is_directory=True)
        self.registry['generators'][0]['path'] = 'linked/generator.sh'
        with self.assertRaisesRegex(gate.GateError, 'missing/indirect'):
            gate.check_generators(self.root, self.registry)

    def test_python_log_string_is_not_definition(self):
        self.path = self.root / 'generator.py'
        row = self.registry['generators'][0]
        row.update(path='generator.py', language='python')
        self.path.write_text('def gen_token():\n return "token"\ndef write_secrets():\n pass\n')
        self.assertEqual(gate.check_generators(self.root, self.registry), {'TOKEN'})
        self.path.write_text('message="def gen_token():"\ndef write_secrets():\n pass\n')
        with self.assertRaises(gate.GateError):
            gate.check_generators(self.root, self.registry)

    def test_duplicate_variable_unknown_language_and_symlink_fail(self):
        for key, value in (('variables', ['TOKEN', 'TOKEN']), ('language', 'go'), ('path', '../escape.sh')):
            registry = copy.deepcopy(self.registry)
            registry['generators'][0][key] = value
            with self.subTest(key=key), self.assertRaises(gate.GateError):
                gate.check_generators(self.root, registry)
        target = self.root / 'target.sh'
        target.write_text(self.valid)
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(gate.GateError):
            gate.check_generators(self.root, self.registry)


class RawSqlReviewChainTests(unittest.TestCase):
    """A scheduled run compares two releases; a path may change several times between them.

    The registry keeps one row per path (the latest review), so A -> B -> C
    across two reviewed pull requests leaves only the B -> C row. The gate
    accepts A -> C only through reviewed rows from the registry's own history.
    """

    PATH = "product/schema.py"
    REGISTER = "deploy/update/raw-sql-change-reviews.json"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="schema-chain-fixture-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        self.git("init", "-q", "-b", "main")
        self.sources = {"schema_version": 1, "sources": [{"pattern": "product/**",
                        "reason": "Product schema sources require review on every change."}], "exclusions": []}
        self.sources_by_name = {name: f"ALTER TABLE spans ADD COLUMN {name.lower()} String\n" for name in "ABC"}
        self.blobs = {name: gate.content_sha(source.encode()) for name, source in self.sources_by_name.items()}

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, source, reviews):
        target = self.root / self.PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
        register = self.root / self.REGISTER
        register.parent.mkdir(parents=True, exist_ok=True)
        register.write_text(json.dumps({"schema_version": 1, "changes": reviews}))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def row(self, before, after):
        return {"path": self.PATH, "before_sha256": self.blobs.get(before, before), "after_sha256": self.blobs[after],
                "declaration": reviewed([{"table": "trajectdb:spans", "risk_class": "raw_sql_change"}])}

    def check(self, base, history=True):
        current = json.loads((self.root / self.REGISTER).read_text())
        return gate.check_raw_sql_changes(
            self.root, [("M", self.PATH)], base, self.sources, current, registry(),
            history=(lambda: gate.review_history(self.root, base, registry())) if history else None)

    def chain(self, middle_row=True, tamper=False):
        base = self.commit("A", "ALTER TABLE spans ADD COLUMN a String\n", [])
        self.commit("B", "ALTER TABLE spans ADD COLUMN b String\n",
                    [self.row("A", "B")] if middle_row else [])
        last = self.row("B", "C") if not tamper else None
        if tamper:
            last = self.row("0" * 64, "C")
        self.commit("C", "ALTER TABLE spans ADD COLUMN c String\n", [last])
        return base

    def test_two_reviewed_changes_since_the_release_pass_as_a_chain(self):
        base = self.chain()
        self.assertEqual(len(self.check(base)), 1)
        # The exact comparison alone, as before this change, refuses it.
        with self.assertRaisesRegex(gate.GateError, "exact base-to-head change"):
            self.check(base, history=False)

    def test_a_step_without_its_review_breaks_the_chain(self):
        base = self.chain(middle_row=False)
        with self.assertRaisesRegex(gate.GateError, "no chain of reviewed changes"):
            self.check(base)

    def test_a_link_that_does_not_start_at_the_previous_blob_breaks_the_chain(self):
        base = self.chain(tamper=True)
        with self.assertRaisesRegex(gate.GateError, "no chain of reviewed changes"):
            self.check(base)

    def test_a_change_merged_without_any_review_row_still_fails_the_nightly(self):
        # An admin merge that skipped the review: the path has no row at all.
        base = self.commit("A", "ALTER TABLE spans ADD COLUMN a String\n", [])
        self.commit("B", "ALTER TABLE spans ADD COLUMN b String\n", [self.row("A", "B")])
        self.commit("C", "ALTER TABLE spans ADD COLUMN c String\n", [])
        with self.assertRaisesRegex(gate.GateError, "human-reviewed declarations"):
            self.check(base)

    def declared(self, before, after, table):
        return {**self.row(before, after),
                "declaration": reviewed([{"table": table, "risk_class": "raw_sql_change"}])}

    def test_every_reviewed_link_keeps_its_tables(self):
        # A -> B declares spans, B -> C declares events: the release keeps both.
        base = self.commit("A", self.sources_by_name["A"], [])
        self.commit("B", self.sources_by_name["B"], [self.declared("A", "B", "trajectdb:spans")])
        events_c = "ALTER TABLE events ADD COLUMN c String\n"
        self.blobs["C_events"] = gate.content_sha(events_c.encode())
        self.commit("C", events_c, [self.declared("B", "C_events", "trajectdb:events")])
        [required] = self.check(base)
        self.assertEqual(required["tables"], ["trajectdb:spans", "trajectdb:events"])

    def test_a_carried_forward_row_for_contents_the_file_never_had_links_nothing(self):
        # The file goes A -> C in this span. A registry-only commit carries an
        # old A -> B row forward, and the current row reviews B -> C: B never
        # existed here, so no reviewed chain leads from A to C.
        base = self.commit("A", self.sources_by_name["A"], [])
        register = self.root / self.REGISTER
        register.write_text(json.dumps({"schema_version": 1, "changes": [self.row("A", "B")]}))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "registry only")
        self.commit("C", self.sources_by_name["C"], [self.row("B", "C")])
        with self.assertRaisesRegex(gate.GateError, "no chain of reviewed changes"):
            self.check(base)

    def test_reviews_of_the_clickhouse_releases_still_link_a_release_span_across_the_crossing(self):
        # A -> B was reviewed in the ClickHouse releases' register, which the crossing replaced; B -> C has its
        # row in this one. The old row links the chain, and its tables, of a store that is gone, are not rehearsed.
        base = self.commit("A", self.sources_by_name["A"], [])
        legacy = self.root / gate.LEGACY_SQL_REVIEWS
        old = self.row("A", "B")
        old["declaration"] = {**old["declaration"], "tables": ["clickhouse:spans"], "risk_classes": ["clickhouse_change"]}
        legacy.write_text(json.dumps({"schema_version": 1, "changes": [old]}))
        self.commit("B", self.sources_by_name["B"], [])
        legacy.unlink()
        self.commit("C", self.sources_by_name["C"], [self.row("B", "C")])
        [required] = self.check(base)
        self.assertEqual(required["tables"], ["trajectdb:spans"])

    def test_an_exact_review_passes_without_reading_history(self):
        # A corrected draft left an invalid row in the history; the current row
        # reviews exactly the whole span, so the history is never read.
        base = self.commit("A", self.sources_by_name["A"], [])
        broken = self.row("A", "B")
        broken["after_sha256"] = "not-a-hash"
        (self.root / self.REGISTER).write_text(json.dumps({"schema_version": 1, "changes": [broken]}))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "draft")
        self.commit("C", self.sources_by_name["C"], [self.row("A", "C")])
        self.assertEqual(len(self.check(base)), 1)

    def test_non_ddl_edits_between_reviewed_changes_need_no_row(self):
        # A and B hold only a SELECT, so a pull request making A -> B needs no
        # review; B -> C adds the first CREATE and has its exact review.
        base = self.commit("A", "QUERY = 'SELECT 1'\n", [])
        self.commit("B", "QUERY = 'SELECT 2'\n", [])
        self.sources_by_name["B"] = "QUERY = 'SELECT 2'\n"
        self.blobs["B"] = gate.content_sha(self.sources_by_name["B"].encode())
        self.commit("C", self.sources_by_name["C"], [self.row("B", "C")])
        [required] = self.check(base)
        self.assertEqual(required["tables"], ["trajectdb:spans"])
        # Without the history (a pull request), the exact rule still applies.
        with self.assertRaisesRegex(gate.GateError, "exact base-to-head change"):
            self.check(base, history=False)

    def test_an_invalid_past_registry_version_fails(self):
        base = self.commit("A", "ALTER TABLE spans ADD COLUMN a String\n", [])
        broken = self.row("A", "A")
        broken["after_sha256"] = "not-a-hash"
        target = self.root / self.PATH
        target.write_text("ALTER TABLE spans ADD COLUMN b String\n")
        (self.root / self.REGISTER).write_text(json.dumps({"schema_version": 1, "changes": [broken]}))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "B")
        self.commit("C", "ALTER TABLE spans ADD COLUMN c String\n", [self.row("B", "C")])
        with self.assertRaisesRegex(gate.GateError, "invalid after_sha256"):
            self.check(base)


class RawSqlRegistryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='schema-review-fixture-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.sources = {"schema_version": 1, "sources": [{"pattern": "product/**", "reason": "Product schema sources require review on every change."}], "exclusions": []}
        self.reviews = {"schema_version": 1, "changes": []}
        self.before = b'# previous schema runner\n'
        self.path = 'product/schema.py'

    def write(self, source, path=None):
        path = path or self.path
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
        return target

    def check(self, status='M', old_sources=None):
        from unittest.mock import patch
        def blob(root, base, path):
            if path == 'deploy/update/raw-sql-sources.json':
                return json.dumps(old_sources).encode() if old_sources else None
            return self.before
        with patch.object(gate, 'base_bytes', side_effect=blob):
            return gate.check_raw_sql_changes(self.root, [(status, self.path)], 'fixture-base', self.sources, self.reviews, registry())

    def review(self, risks=None):
        target = self.root / self.path
        blob = target.read_bytes() if target.exists() else None
        if risks is None:
            derived = gate.raw_sql_statement_risks(blob, path=self.path) if gate.source_blob(self.path, blob) else []
            risks = derived or [{'table': 'trajectdb:spans', 'risk_class': 'raw_sql_change'}]
            if not any('table' in r for r in risks):
                risks = [{**r, 'table': 'trajectdb:spans'} for r in risks]
        value = reviewed(risks)
        self.reviews['changes'] = [{'path': self.path, 'before_sha256': gate.content_sha(self.before),
            'after_sha256': gate.content_sha(blob), 'declaration': value}]

    def test_literal_schema_and_mutation_statements_require_review_in_all_languages(self):
        statements = ['ALTER TABLE spans ADD COLUMN x String', 'CREATE TABLE spans (x UInt64)',
                      'CREATE MATERIALIZED VIEW v AS SELECT * FROM spans', 'DROP TABLE spans',
                      'RENAME TABLE spans TO old_spans', 'TRUNCATE TABLE spans', 'TRUNCATE spans',
                      'OPTIMIZE TABLE spans FINAL', 'ALTER TABLE spans UPDATE x=1 WHERE 1',
                      'ALTER TABLE spans DELETE WHERE 1', 'DELETE FROM spans WHERE 1']
        for suffix in ('schema.py', 'schema.go', 'schema.sql', 'schema.sh', 'start'):
            self.path = 'product/' + suffix
            for statement in statements:
                text = statement if suffix.endswith('.sql') else 'query="' + statement + '"\n'
                if suffix == 'start':
                    text = '#!/bin/sh\n' + text
                self.write(text)
                self.reviews['changes'] = []
                with self.subTest(path=self.path, statement=statement), self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check()
                self.review()
                expected_table = 'trajectdb:v' if 'VIEW v ' in statement else 'trajectdb:spans'
                self.assertEqual(self.check()[0]['tables'], [expected_table])

    def test_truncate_without_table_with_modifiers_requires_review(self):
        statements = ('TRUNCATE spans SYNC', 'TRUNCATE spans ON CLUSTER analytics',
                      'TRUNCATE IF EXISTS default.spans ON CLUSTER analytics SYNC',
                      'TRUNCATE `default`.`spans` SYNC')
        for suffix in ('py', 'go', 'sql', 'sh', 'bash'):
            self.path = 'product/schema.' + suffix
            for statement in statements:
                text = statement + ';\n' if suffix == 'sql' else 'query="' + statement + '"\n'
                self.write(text)
                self.reviews['changes'] = []
                with self.subTest(path=self.path, statement=statement):
                    self.assertEqual(gate.check_source_coverage(self.root, self.sources, [self.path]), [self.path])
                    with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                        self.check()
                    self.review()
                    self.assertEqual(self.check()[0]['tables'], ['trajectdb:spans'])

    def test_bash_suffix_and_shebang_sources_require_registration_and_review(self):
        variants = (('schema.sh', ''), ('schema.bash', ''), ('start', '#!/bin/bash\n'),
                    ('.bootstrap', '#!/usr/bin/env bash\n'), ('schema.command', '#!/bin/bash -eu\n'),
                    ('schema.run', '#!/usr/bin/env -S bash -eu\n'))
        for name, shebang in variants:
            self.path = 'product/' + name
            self.write(shebang + 'trajectdb query "DROP TABLE spans"\n')
            self.reviews['changes'] = []
            with self.subTest(path=self.path):
                self.assertEqual(gate.check_source_coverage(self.root, self.sources, [self.path]), [self.path])
                unregistered = {**self.sources, 'sources': []}
                with self.assertRaisesRegex(gate.GateError, 'unregistered schema/mutation'):
                    gate.check_source_coverage(self.root, unregistered, [self.path])
                with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check()
                self.review()
                self.assertEqual(len(self.check()), 1)

    def test_removing_bash_shebang_or_file_still_reviews_the_old_statement(self):
        self.path = 'product/schema.command'
        self.before = b'#!/usr/bin/env bash\ntrajectdb query "DROP TABLE spans"\n'
        target = self.write('Documentation only, no shell entrypoint now.\n')
        for status in ('M', 'D'):
            if status == 'D':
                target.unlink()
            self.reviews['changes'] = []
            with self.subTest(status=status):
                with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check(status)
                self.review()
                self.assertEqual(len(self.check(status)), 1)

    def test_readonly_bash_sources_do_not_require_review(self):
        for name, shebang in (('schema.bash', ''), ('start', '#!/bin/bash\n'),
                              ('schema.command', '#!/usr/bin/env bash\n')):
            self.path = 'product/' + name
            self.write(shebang + 'trajectdb query "SELECT count() FROM spans"\n')
            with self.subTest(path=self.path):
                self.assertEqual(gate.check_source_coverage(self.root, self.sources, [self.path]), [])
                self.assertEqual(self.check(), [])

    def test_client_calls_readonly_builders_and_registration_alone_do_not_trigger_review(self):
        for text in ('# comment only\n', 'client.command(query)', 'conn.Exec(ctx, query)',
                     'get_trajectdb_client("reader").query("SELECT * FROM spans")',
                     'import httpx\nquery = "SELECT * FROM spans"', 'var q = "SELECT count() FROM spans"'):
            self.write(text)
            self.assertEqual(gate.check_source_coverage(self.root, self.sources, [self.path]), [])
            self.assertEqual(self.check(), [])

    def test_obfuscated_sql_is_explicitly_outside_the_keyword_scan_threat_model(self):
        self.write('parts=["AL", "TER", " TABLE spans"]; client.command("".join(parts))')
        self.assertEqual(self.check(), [])

    def test_new_and_deleted_files_need_exact_hash_review(self):
        self.before = None
        self.write('CREATE TABLE spans (id UInt64)')
        with self.assertRaises(gate.GateError):
            self.check('A')
        self.review()
        self.assertEqual(len(self.check('A')), 1)
        self.before = (self.root / self.path).read_bytes()
        (self.root / self.path).unlink()
        with self.assertRaises(gate.GateError):
            self.check('D')
        self.review()
        self.assertEqual(len(self.check('D')), 1)

    def test_review_cannot_be_reused_after_any_edit_or_base_change(self):
        self.write('ALTER TABLE spans ADD COLUMN x String;')
        self.review()
        self.write('ALTER TABLE spans ADD COLUMN x String; -- comment')
        with self.assertRaisesRegex(gate.GateError, 'exact base-to-head change'):
            self.check()
        self.write('ALTER TABLE spans ADD COLUMN x String;')
        self.before = b'# different base'
        with self.assertRaises(gate.GateError):
            self.check()

    def test_removing_source_registration_cannot_bypass_previous_registry(self):
        old = copy.deepcopy(self.sources)
        self.sources['sources'] = []
        self.write('DELETE FROM spans WHERE id=1')
        with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
            self.check(old_sources=old)

    def test_deleted_or_obfuscated_unregistered_old_marker_still_requires_review(self):
        self.sources['sources'] = []
        self.before = b'ALTER TABLE spans MODIFY COLUMN x String'
        self.write('# removed all DDL markers')
        with self.assertRaises(gate.GateError):
            self.check()

    def test_new_discovery_paths_require_registration(self):
        self.sources['sources'] = []
        for path, source in (('new/schema.py', 'client.execute("DELETE FROM spans WHERE 1")'),
                             ('new/schema.go', 'conn.Exec(ctx, "OPTIMIZE TABLE spans FINAL")'),
                             ('new/schema.sql', 'CREATE MATERIALIZED VIEW v AS SELECT * FROM spans'),
                             ('new/start', '#!/bin/sh\ntrajectdb query "DROP TABLE spans"'),
                             ('new/schema.sh', 'ALTER TABLE spans ADD COLUMN x String')):
            self.write(source, path)
            with self.subTest(path=path), self.assertRaisesRegex(gate.GateError, 'unregistered schema/mutation'):
                gate.check_source_coverage(self.root, self.sources, [path])

    def test_test_like_production_filenames_never_get_an_implicit_exemption(self):
        for path in ('product/test_executor.py', 'product/executor_test.py', 'product/executor_test.go'):
            self.path = path
            self.write('query="DELETE FROM spans WHERE 1"')
            self.assertEqual(gate.check_source_coverage(self.root, self.sources, [path]), [path])
            with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                self.check()

    def test_only_concrete_test_directories_or_individually_reviewed_files_can_be_excluded(self):
        for pattern in ('**/test_*.py', '**/*_test.go', '**/tests/**', 'product/test_executor.py'):
            bad = copy.deepcopy(self.sources)
            bad['exclusions'] = [{'pattern': pattern, 'reason': 'A name is not evidence that this is a test.', 'sha256': None}]
            with self.subTest(pattern=pattern), self.assertRaises(gate.GateError):
                gate.source_registry(bad)
        path = 'product/tests/fixture.py'
        self.write('query="DROP TABLE spans"', path)
        self.sources['exclusions'] = [{'pattern': 'product/tests/**', 'reason': 'Verified fixture-only directory for this product.', 'sha256': None}]
        self.assertEqual(gate.check_source_coverage(self.root, self.sources, [path]), [])

    def test_historical_review_cost_reads_tag_blobs_and_uses_the_statement_trigger(self):
        from unittest.mock import patch
        blobs = {('v1.54.0', 'product/client.py'): b'query="SELECT 1"',
                 ('v1.55.0', 'product/client.py'): b'client.command("SELECT 2")',
                 ('v1.54.0', 'product/schema.sql'): b'CREATE TABLE spans (x UInt64)',
                 ('v1.55.0', 'product/schema.sql'): b'ALTER TABLE spans ADD COLUMN x UInt64'}
        with patch.object(gate, 'base_bytes', side_effect=lambda root, tag, path: blobs[(tag, path)]):
            candidates = gate.raw_sql_review_candidates(self.root,
                [('M', 'product/client.py'), ('M', 'product/schema.sql')], 'v1.54.0', self.sources, head='v1.55.0')
        self.assertEqual([row['path'] for row in candidates], ['product/schema.sql'])
        self.assertEqual(candidates[0]['after_sha256'], gate.content_sha(blobs[('v1.55.0', 'product/schema.sql')]))

    def test_whole_line_comments_and_text_truncation_prose_are_not_statements(self):
        for text in ('# DELETE FROM store\n', '// Create quota enforcement plugin\n', '-- ALTER TABLE spans\n',
                     'def truncate():\n    """Truncate a long display string."""\n    pass\n'):
            with self.subTest(text=text):
                self.assertEqual(gate.schema_statements(text.encode()), [])

    def test_extensionless_binary_and_non_source_assets_are_not_shell_sources(self):
        binary = self.root / 'product/native-helper'
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'\x7fELF\xff\x00ALTER TABLE spans')
        self.write('ALTER TABLE spans', 'product/notes.md')
        self.assertEqual(gate.check_source_coverage(self.root, self.sources,
                         ['product/native-helper', 'product/notes.md']), [])

    def test_missing_review_error_lists_exact_blobs_and_human_fields(self):
        self.write('client.execute("DELETE FROM spans WHERE 1")')
        with self.assertRaises(gate.GateError) as failure:
            self.check()
        for field in ('before_sha256', 'after_sha256', 'mitigation', 'actual reviewer', 'PR discussion', 'trajectdb:'):
            self.assertIn(field, str(failure.exception))

    def test_exclusion_is_blob_pinned_and_does_not_exempt_changed_source(self):
        self.sources['sources'] = []
        target = self.write('docker.command("inspect")')
        self.sources['exclusions'] = [{'pattern': self.path, 'reason': 'Docker-only commands are not database schema operations.', 'sha256': gate.content_sha(target.read_bytes())}]
        gate.check_source_coverage(self.root, self.sources, [self.path])
        target.write_text('client.command("ALTER TABLE spans MODIFY COLUMN x String")')
        with self.assertRaises(gate.GateError):
            gate.check_source_coverage(self.root, self.sources, [self.path])

    def test_indirect_or_broken_source_symlinks_fail_closed(self):
        target = self.root / self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(self.root / 'missing.py')
        with self.assertRaisesRegex(gate.GateError, 'indirect source'):
            gate.check_source_coverage(self.root, self.sources, [self.path])
        directory = self.root / 'tooling'
        directory.mkdir()
        (self.root / 'tool-link').symlink_to(directory, target_is_directory=True)
        self.assertEqual(gate.check_source_coverage(self.root, self.sources, ['tool-link']), [])

    def test_registry_closed_schema_and_malformed_review_refuse(self):
        self.write('SELECT 1;')
        self.review()
        for key in self.reviews['changes'][0]:
            broken = copy.deepcopy(self.reviews)
            del broken['changes'][0][key]
            original = self.reviews
            self.reviews = broken
            try:
                with self.subTest(missing=key), self.assertRaises(gate.GateError):
                    self.check()
            finally:
                self.reviews = original
        self.reviews['changes'][0]['declaration']['extra'] = True
        with self.assertRaises(gate.GateError):
            self.check()
        with self.assertRaises(gate.GateError):
            gate.source_registry({**self.sources, 'unknown': True})

    def test_placeholder_reviewer_in_review_row_refuses(self):
        self.write('DROP TABLE spans')
        self.review()
        gate.review_rows(self.reviews, registry(), 'reviews.json')
        self.reviews['changes'][0]['declaration']['reviewer'] = 'PENDING-OWNER'
        with self.assertRaisesRegex(gate.GateError, 'placeholder'):
            gate.review_rows(self.reviews, registry(), 'reviews.json')

    def test_review_row_under_declaring_tables_or_classes_fails(self):
        self.path = 'product/retention.py'
        self.write(
            'def purge(store):\n'
            '    store.execute("ALTER TABLE metric_field_values DELETE WHERE 1 SETTINGS mutations_sync = 2")\n'
            '    store.execute("ALTER TABLE metric_bucket_totals DELETE WHERE 1 SETTINGS mutations_sync = 2")\n'
        )
        # Under-declaring a risk class (missing raw_sql_mutation) fails.
        self.review([
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:metric_bucket_totals', 'risk_class': 'raw_sql_change'},
        ])
        with self.assertRaisesRegex(gate.GateError, 'does not cover detected tables/classes'):
            self.check()

        # Under-declaring a target table fails.
        self.review([
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_mutation'},
        ])
        with self.assertRaisesRegex(gate.GateError, 'does not cover detected tables/classes'):
            self.check()

        # Exact roster passes.
        self.review([
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_mutation'},
            {'table': 'trajectdb:metric_bucket_totals', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:metric_bucket_totals', 'risk_class': 'raw_sql_mutation'},
        ])
        self.assertEqual(len(self.check()), 1)

        # Conservative over-declaration (extra class + extra table) passes.
        self.review([
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_mutation'},
            {'table': 'trajectdb:metric_field_values', 'risk_class': 'raw_sql_rewrite'},
            {'table': 'trajectdb:metric_bucket_totals', 'risk_class': 'raw_sql_change'},
            {'table': 'trajectdb:derived_metrics', 'risk_class': 'raw_sql_change'},
        ])
        self.assertEqual(len(self.check()), 1)

    def test_raw_sql_statement_risks_ignores_docstrings_and_non_literal_qualified_names(self):
        py_src = (
            '"""Module docstring mentioning CREATE TABLE in replicated mode and\n'
            'CREATE TABLE target and delete from\n'
            'organization_id in prose.\n'
            '"""\n'
            'PG_DDL = f"CREATE TABLE IF NOT EXISTS public.{OUTBOX} (seq bigserial PRIMARY KEY)"\n'
            'def run(pg, tdb, table):\n'
            '    """Docstring: CREATE TABLE statement has an engine."""\n'
            '    pg.execute(f"DELETE FROM {OUTBOX} WHERE seq = ANY(%s)", (ids,))\n'
            '    tdb.execute(f"CREATE TABLE IF NOT EXISTS default.{table} (id UInt64) ENGINE = MergeTree")\n'
            '    tdb.execute(f"CREATE TABLE IF NOT EXISTS {db}.spans (id UInt64) ENGINE = MergeTree")\n'
            '    tdb.execute("CREATE MATERIALIZED VIEW IF NOT EXISTS default.`spans_mv` AS SELECT 1")\n'
        ).encode()
        risks = gate.raw_sql_statement_risks(py_src, path="product/cdc.py")
        tables = {r["table"] for r in risks if "table" in r}
        classes = {r["risk_class"] for r in risks}
        self.assertEqual(tables, {"trajectdb:spans", "trajectdb:spans_mv"})
        # The PostgreSQL DELETE names no literal table but still counts as a mutation.
        self.assertEqual(classes, {"raw_sql_change", "raw_sql_mutation"})

    def test_postgres_statements_outside_migrations_need_their_own_review(self):
        # The guard the ClickHouse registry gave PostgreSQL by accident, now on purpose: PostgreSQL DDL that
        # no Django migration carries is discovered, must be registered, and needs a review naming its tables.
        self.path = 'product/capture.py'
        statement = 'ALTER TABLE public.accounts_user ENABLE TRIGGER capture'
        self.write('def install(cursor):\n    cursor.execute("' + statement + '")\n')
        unregistered = {**self.sources, 'sources': []}
        with self.assertRaisesRegex(gate.GateError, 'unregistered schema/mutation'):
            gate.check_source_coverage(self.root, unregistered, [self.path])
        with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
            self.check()
        # Naming only a TrajectDB table does not cover it, and the PostgreSQL one alone is enough.
        self.review([{'table': 'trajectdb:accounts_user', 'risk_class': 'raw_sql_change'}])
        with self.assertRaisesRegex(gate.GateError, 'does not cover detected tables/classes.*postgres:accounts_user'):
            self.check()
        self.review([{'table': 'postgres:accounts_user', 'risk_class': 'raw_sql_change'}])
        self.assertEqual(self.check()[0]['tables'], ['postgres:accounts_user'])

    def test_a_statement_of_an_unproven_store_is_covered_by_the_store_the_review_names(self):
        self.path = 'product/cleanup.py'
        self.write('def run(cursor):\n    cursor.execute("DELETE FROM accounts_envelope_nonce WHERE 1")\n')
        for store in ('postgres', 'trajectdb'):
            self.review([{'table': store + ':accounts_envelope_nonce', 'risk_class': c} for c in ('raw_sql_change', 'raw_sql_mutation')])
            self.assertEqual(self.check()[0]['tables'], [store + ':accounts_envelope_nonce'])
        self.review([{'table': 'postgres:another_table', 'risk_class': c} for c in ('raw_sql_change', 'raw_sql_mutation')])
        with self.assertRaisesRegex(gate.GateError, 'does not cover detected tables/classes'):
            self.check()

    def test_current_review_register_remains_valid(self):
        reg = registry()
        # Empty at the TrajectDB crossing: rows of the ClickHouse register name stores that are gone,
        # and nobody but the reviewer may write one.
        reviews = gate.document(ROOT / 'deploy/update/raw-sql-change-reviews.json')
        entries = gate.review_rows(reviews, reg, 'deploy/update/raw-sql-change-reviews.json')
        for rel, row in entries.items():
            blob = (ROOT / rel).read_bytes() if (ROOT / rel).is_file() else None
            if gate.source_blob(rel, blob):
                with self.subTest(path=rel):
                    gate.validate_declaration(
                        row['declaration'],
                        gate.raw_sql_statement_risks(blob, path=rel, declared=row['declaration']['tables']),
                        reg,
                        rel,
                    )

    def test_repository_inventory_covers_literal_statements_not_readonly_client_sources(self):
        sources = gate.document(ROOT / 'deploy/update/raw-sql-sources.json')
        covered = gate.check_source_coverage(ROOT, sources)
        # TrajectDB schema files, and PostgreSQL DDL that no Django migration carries.
        for path in ('futureagi/tracer/services/trajectdb/schema/002_core_tables.sql',
                     'futureagi/tracer/services/trajectdb/schema/006_cdc_dicts_and_views.sql',
                     'futureagi/tracer/services/trajectdb/cdc_bootstrap.py',
                     'futureagi/accounts/host_events/capture_sql.py', 'deploy/standalone/bin/bootstrap.py'):
            self.assertIn(path, covered)
        for path in ('futureagi/simulate/services/harness_versioning/assembly.py',
                     'futureagi/simulate/services/hosted_harness_gateway.py', 'deploy/update/probes/standalone.py',
                     'fi-collector/pkg/tdbwriter/writer.go'):
            self.assertNotIn(path, covered)

    def test_production_harness_modules_are_classified_by_statements_not_path_exclusions(self):
        sources = gate.document(ROOT / 'deploy/update/raw-sql-sources.json')
        for path in ('futureagi/simulate/services/harness_versioning/assembly.py',
                     'futureagi/simulate/services/hosted_harness_gateway.py', 'futureagi/simulate/services/test_executor.py'):
            content = (ROOT / path).read_bytes()
            self.assertFalse(gate.excluded_source(path, sources['exclusions'], content))
            self.assertEqual(gate.schema_statements(content), [])


class InspectedPinsTests(unittest.TestCase):
    """Exact inspected blobs, not filename or SQL-dialect exemptions.

    These pins cover the benchmark fixtures and the dev blobs in its CI merge.
    Their before blobs were also inspected: three additions, and error_codes.py
    previously contained the same display text. A matching after pin skips the
    whole change, so a pin must never be added without that before-blob review.
    """

    pins = {
        'fi-collector/pkg/auth/billingmode_pg_test.go':
            ('9c2fbfde35ad9b35ff4db59c2cdd62e94726d2a1e6f8665e09dfe53c7eddfda1', 'CREATE VIEW', 14),
        'fi-collector/pkg/ingestbench/bench_test.go':
            ('6a6c60124250fd5dfd8536617f18accfd02fdac6c93f1a88351f661cef1c1722', 'DROP TABLE', 51),
        'fi-collector/pkg/ingestbench/integration_test.go':
            ('5c80872210f8113062cd6a34e1e7358d7e9d5b81fa9c8005be58e166e4b32f53', 'CREATE TABLE', 163),
        'futureagi/tfc/utils/error_codes.py':
            ('7e1efc817e93e1949ab26b76c8ac119c9f873b363a6b10f7895c15174437e38b', 'CREATE USER', 379),
        'futureagi/tracer/services/instant_eval_answers.py':
            ('e5f82a3c2f4d4b334fdd4b26020705bf41f4ec89e6d2ac3a8f072353eee1e6fd', 'DELETE FROM', 218),
    }

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='gate-inspected-pins-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.sources = gate.source_registry(gate.document(ROOT / 'deploy/update/raw-sql-sources.json'))
        self.reviews = {'schema_version': 1, 'changes': []}

    def check(self, path, before, after, sources=None):
        from unittest import mock
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if after is None:
            target.unlink(missing_ok=True)
        else:
            target.write_bytes(after)
        status = 'D' if after is None else 'A' if before is None else 'M'
        with mock.patch.object(gate, 'base_bytes', return_value=before):
            return gate.check_raw_sql_changes(
                self.root, [(status, path)], 'inspected-base',
                self.sources if sources is None else sources, self.reviews, registry())

    def test_each_exact_pin_is_scoped_to_its_inspected_blob_and_path(self):
        for path, (digest, keyword, line) in self.pins.items():
            with self.subTest(path=path):
                blob = (ROOT / path).read_bytes()
                entries = [row for row in self.sources['exclusions'] if row['pattern'] == path]
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]['sha256'], digest)
                self.assertEqual(gate.content_sha(blob), digest)
                # The conservative alarm remains intact; only the registry pin applies.
                self.assertEqual(gate.schema_statements(blob), [{'keyword': keyword, 'line': line}])
                self.assertTrue(gate.excluded_source(path, self.sources['exclusions'], blob))
                self.assertEqual(self.check(path, None, blob), [])
                self.assertEqual(gate.check_source_coverage(self.root, self.sources, [path]), [])
                other = str(Path(path).with_name('unpinned_' + Path(path).name))
                self.assertFalse(gate.excluded_source(other, self.sources['exclusions'], blob))
                with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check(other, None, blob)

    def test_removing_each_pin_restores_the_original_alarm(self):
        for path in self.pins:
            with self.subTest(path=path):
                sources = copy.deepcopy(self.sources)
                sources['exclusions'] = [row for row in sources['exclusions'] if row['pattern'] != path]
                with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check(path, None, (ROOT / path).read_bytes(), sources)

    @staticmethod
    def mutation(path):
        if path.endswith('.go'):
            return b'\nfunc unreviewed(client interface{ Exec(string) error }) { _ = client.Exec("DROP TABLE spans") }\n'
        return b'\nclient.command("DELETE FROM spans WHERE 1")\n'

    def test_comment_and_executable_edits_invalidate_every_pin(self):
        for path in self.pins:
            before = (ROOT / path).read_bytes()
            comment = b'\n// changed fixture\n' if path.endswith('.go') else b'\n# changed fixture\n'
            for edit in (comment, self.mutation(path)):
                with self.subTest(path=path, edit=edit):
                    after = before + edit
                    self.assertFalse(gate.excluded_source(path, self.sources['exclusions'], after))
                    with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations') as failure:
                        self.check(path, before, after)
                    self.assertIn(gate.content_sha(before), str(failure.exception))
                    self.assertIn(gate.content_sha(after), str(failure.exception))
                    self.assertEqual(gate.check_source_coverage(self.root, self.sources, [path]), [path])

    def test_unpinned_old_mutations_cannot_disappear_by_deletion_or_replacement(self):
        for path in self.pins:
            before = (ROOT / path).read_bytes() + self.mutation(path)
            replacement = b'package ingestbench\n' if path.endswith('.go') else b'value = 1\n'
            for after in (None, replacement):
                with self.subTest(path=path, deleted=after is None):
                    with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations') as failure:
                        self.check(path, before, after)
                    self.assertIn(gate.content_sha(before), str(failure.exception))
                    self.assertIn('before_statements', str(failure.exception))

    def test_production_raw_sql_mutations_still_need_review(self):
        path = 'futureagi/tracer/services/trajectdb/unreviewed.py'
        for statement in ('DROP TABLE spans', 'ALTER TABLE spans DELETE WHERE 1',
                          'DELETE FROM spans WHERE 1', 'TRUNCATE TABLE spans'):
            with self.subTest(statement=statement):
                blob = ('client.command(' + repr(statement) + ')\n').encode()
                self.assertFalse(gate.excluded_source(path, self.sources['exclusions'], blob))
                with self.assertRaisesRegex(gate.GateError, 'human-reviewed declarations'):
                    self.check(path, None, blob)


class StaticEntryPointTests(unittest.TestCase):
    def setUp(self):
        import shutil
        self.directory = tempfile.TemporaryDirectory(prefix='gate-entrypoint-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        for relative in ('deploy/update/high-volume-tables.json', 'deploy/update/automatic-layout.json',
                         'deploy/update/raw-sql-sources.json', 'deploy/update/raw-sql-change-reviews.json',
                         'deploy/update/env-generators.json', 'deploy/update/migration-apps.json',
                         'deploy/env-reference.toml', 'docker-compose.yml', 'bin/lib/secrets.sh'):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        contract = gate.document(self.root / 'deploy/update/automatic-layout.json')
        self.model = self.root / 'model.json'
        self.model.write_text(json.dumps({'volumes': contract['volumes'], 'services': {
            name: {
                'profiles': row['profiles'],
                'restart': row['restart'],
                'volumes': row['mounts'],
                **({'tmpfs': [t + ':rw,nosuid,nodev' for t in row['tmpfs']]} if row.get('tmpfs') else {}),
            }
            for name, row in contract['services'].items()}}))

    def run_changed_source(self, path, source, status='M', before=None, flags=('--static',)):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if source is not None:
            target.write_text(source)
        elif target.exists():
            target.unlink()
        return self.run_changes([(status, path)], {path: before}, flags)

    def run_changes(self, changes, before, flags=('--static',)):
        import contextlib
        import io
        from unittest.mock import patch
        out, err = io.StringIO(), io.StringIO()
        def blob(root, baseline, path):
            self.assertEqual(root, self.root)
            self.assertEqual(baseline, 'merge-base')
            return before.get(path)
        with patch.object(gate, 'changed_paths', return_value=changes), patch.object(gate, 'base_commit', return_value='merge-base'), \
                patch.object(gate, 'base_bytes', side_effect=blob), \
                patch.object(gate, 'repository_paths', return_value=[p for _, p in changes]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gate.main(['--root', str(self.root), *flags, '--base', 'fixture', '--compose-model', str(self.model), '--json'])
        return code, out.getvalue(), err.getvalue()

    def test_only_a_release_tag_base_reads_the_review_chain(self):
        # A pull request, push or merge group passes a commit: its raw SQL
        # change must match one review row exactly. Only the release-span
        # comparison (an exact release tag) may use the reviewed chain.
        import contextlib
        import io
        from unittest.mock import patch
        for base, chained in (('0' * 39 + '1', False), ('fixture', False), ('v1.59.0-pr1.abc', False),
                              ('v1.59.0', True)):
            seen = []
            def capture(*args, history=None, **kwargs):
                seen.append(history)
                return []
            with patch.object(gate, 'changed_paths', return_value=[]), \
                    patch.object(gate, 'base_commit', return_value='merge-base'), \
                    patch.object(gate, 'repository_paths', return_value=[]), \
                    patch.object(gate, 'check_raw_sql_changes', side_effect=capture), \
                    patch.object(gate, 'review_history', return_value={}) as history, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = gate.main(['--root', str(self.root), '--static', '--base', base,
                                  '--compose-model', str(self.model), '--json'])
                self.assertEqual(code, 0, base)
                self.assertEqual(len(seen), 1, base)
                self.assertEqual(seen[0] is not None, chained, base)
                if chained:
                    self.assertEqual(seen[0](), {})
                    history.assert_called_once_with(self.root, 'merge-base', unittest.mock.ANY)
                else:
                    history.assert_not_called()

    def test_static_cli_logs_resolved_base_on_stderr(self):
        code, _, err = self.run_changes([], {})
        self.assertEqual(code, 0, err)
        self.assertIn("update-safety: comparing against base merge-base", err)

    migration = 'futureagi/tracer/migrations/existing.py'
    migration_source = ('from django.db import migrations\n\n'
                        'def forwards(apps, schema_editor):\n    pass\n\n'
                        'class Migration(migrations.Migration):\n'
                        '    dependencies = []\n'
                        '    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]\n')

    def migration_declaration(self):
        return 'UPDATE_SAFETY = ' + repr(reviewed([{'table': 'postgres:tracer_trace', 'risk_class': 'data_migration'}])) + '\n'

    def test_declaration_only_addition_passes_static_gate(self):
        for declaration in (self.migration_declaration(), self.migration_declaration().replace('UPDATE_SAFETY =', 'UPDATE_SAFETY: dict =')):
            with self.subTest(declaration=declaration):
                code, stdout, err = self.run_changed_source(self.migration, declaration + self.migration_source,
                                                          before=self.migration_source.encode())
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(stdout)['new_migrations'], 1)

    def test_declaration_only_addition_is_validated_like_a_new_migration(self):
        invalid = (('UPDATE_SAFETY = {}\n', 'expected exactly'),
                   ('UPDATE_SAFETY = dict()\n', 'literal dict'),
                   ('UPDATE_SAFETY = {"schema_version": 1, "schema_version": 1}\n', 'literal keys'),
                   (self.migration_declaration().replace("'data_migration'", "'unknown_risk'"), 'invalid risk_classes'),
                   (self.migration_declaration().replace("'large_volume_rehearsal': True", "'large_volume_rehearsal': False"), 'mandatory'))
        for declaration, message in invalid:
            for status in ('A', 'M'):
                with self.subTest(declaration=declaration, status=status):
                    code, _, err = self.run_changed_source(self.migration, declaration + self.migration_source,
                                                          status, self.migration_source.encode() if status == 'M' else None)
                    self.assertEqual(code, 1, err)
                    self.assertNotIn('histories are immutable', err)
                    self.assertIn(message, err)

    def test_declaration_plus_other_ast_edit_is_immutable(self):
        edited = (self.migration_source.replace('operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]', 'operations = []'),
                  self.migration_source.replace('    pass', '    return None'),
                  '"New module docstring"\n' + self.migration_source)
        for source in edited:
            with self.subTest(source=source):
                code, _, err = self.run_changed_source(self.migration, self.migration_declaration() + source,
                                                      before=self.migration_source.encode())
                self.assertEqual(code, 1, err)
                self.assertIn('existing migration changed/deleted: deployed histories are immutable', err)

    def test_changing_an_existing_declaration_is_immutable(self):
        before = self.migration_declaration() + self.migration_source
        after = before.replace("'fixture-reviewer'", "'another-reviewer'")
        code, _, err = self.run_changed_source(self.migration, after, before=before.encode())
        self.assertEqual(code, 1, err)
        self.assertIn('histories are immutable', err)

    def test_removing_an_existing_declaration_is_immutable(self):
        before = self.migration_declaration() + self.migration_source
        code, _, err = self.run_changed_source(self.migration, self.migration_source, before=before.encode())
        self.assertEqual(code, 1, err)
        self.assertIn('histories are immutable', err)

    def test_deleting_an_existing_migration_is_immutable(self):
        for before in (self.migration_source, self.migration_declaration() + self.migration_source):
            with self.subTest(before=before):
                code, _, err = self.run_changed_source(self.migration, None, 'D', before.encode())
                self.assertEqual(code, 1, err)
                self.assertIn('histories are immutable', err)

    def test_renaming_an_existing_migration_is_immutable(self):
        renamed = self.migration.replace('existing.py', 'renamed.py')
        target = self.root / renamed
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.migration_declaration() + self.migration_source)
        # changed_paths uses --no-renames, so a rename is a deletion plus addition.
        for changes in ([('A', renamed), ('D', self.migration)], [('R100', self.migration)]):
            with self.subTest(changes=changes):
                code, _, err = self.run_changes(changes, {self.migration: self.migration_source.encode()})
                self.assertEqual(code, 1, err)
                self.assertIn('histories are immutable', err)

    def test_modified_migration_needs_exactly_one_new_module_declaration(self):
        declarations = ('', self.migration_declaration() * 2, 'if True:\n    ' + self.migration_declaration(),
                        'UPDATE_SAFETY = {\n')
        for declaration in declarations:
            with self.subTest(declaration=declaration):
                code, _, err = self.run_changed_source(self.migration, declaration + self.migration_source,
                                                      before=self.migration_source.encode())
                self.assertEqual(code, 1, err)
                self.assertIn('histories are immutable', err)

    def test_declaration_addition_reaches_the_same_django_risk_gate(self):
        from unittest.mock import patch
        source = self.migration_declaration() + self.migration_source
        for flags in (('--django',), ('--static', '--django')):
            for status in ('A', 'M'):
                for failure in (None, gate.GateError('declaration does not cover detected tables/classes')):
                    with self.subTest(flags=flags, status=status, failure=failure), \
                            patch.object(gate, 'django_gate', return_value=[], side_effect=failure) as check:
                        code, _, err = self.run_changed_source(self.migration, source, status,
                                                              self.migration_source.encode() if status == 'M' else None, flags)
                        self.assertEqual(code, int(failure is not None), err)
                        check.assert_called_once_with(self.root, [self.migration],
                                                      gate.document(self.root / 'deploy/update/migration-apps.json'),
                                                      gate.document(self.root / 'deploy/update/high-volume-tables.json'))
                        if failure:
                            self.assertIn(str(failure), err)

    def test_registered_source_without_statements_does_not_need_a_declaration(self):
        code, stdout, err = self.run_changed_source('deploy/standalone/bin/bootstrap.py', '# documentation only')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(stdout)['large_volume_rehearsal_required'], [])

    def test_unregistered_new_sql_shell_python_and_go_statement_sources_fail(self):
        for path, text in (('new/schema.py', 'client.execute("DELETE FROM spans WHERE 1")'),
                           ('new/schema.go', 'conn.Exec(ctx, "OPTIMIZE TABLE spans FINAL")'),
                           ('new/start', '#!/bin/sh\ntrajectdb query "DROP TABLE spans"'),
                           ('new/schema.sql', 'ALTER TABLE spans MODIFY COLUMN x String;')):
            with self.subTest(path=path):
                code, _, err = self.run_changed_source(path, text, 'A')
                self.assertEqual(code, 1, err)
                self.assertIn('unregistered schema/mutation', err)

    def test_truncate_modifiers_and_bash_sources_reach_static_review_gate(self):
        for path, text in (('scripts/schema.sql', 'TRUNCATE spans SYNC;'),
                           ('scripts/schema.py', 'query="TRUNCATE spans ON CLUSTER analytics"'),
                           ('scripts/schema.bash', 'trajectdb query "DROP TABLE spans"'),
                           ('scripts/schema.command', '#!/usr/bin/env bash\ntrajectdb query "DROP TABLE spans"')):
            with self.subTest(path=path):
                code, _, err = self.run_changed_source(path, text, 'A')
                self.assertEqual(code, 1, err)
                self.assertIn('human-reviewed declarations', err)

    def test_commented_required_row_reaches_real_static_gate(self):
        reference = (ROOT / 'deploy/env-reference.toml').read_text()
        reference += '\n[[part]]\n[[part.section]]\n[[part.section.row]] # New setting\nkeys=["NEW_REQUIRED_TOKEN"]\nsetups=["S", "D"]\ndefault={S="required", D="optional empty"}\n'
        code, _, err = self.run_changed_source('deploy/env-reference.toml', reference)
        self.assertEqual(code, 1)
        self.assertIn('required Standalone NEW_REQUIRED_TOKEN', err)

    def test_existing_migration_modifications_and_deletions_fail(self):
        for status in ('M', 'D'):
            with self.subTest(status=status):
                code, _, err = self.run_changed_source('futureagi/tracer/migrations/old.py', '', status)
                self.assertEqual(code, 1)
                self.assertIn('histories are immutable', err)

    def test_verified_test_directory_is_not_a_product_schema_change(self):
        code, stdout, err = self.run_changed_source('deploy/tests/fixture.py', 'client.command("DROP TABLE spans")')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(stdout)['large_volume_rehearsal_required'], [])


class WorkflowWiringTests(unittest.TestCase):
    def test_update_safety_filter_covers_every_scanned_source_change(self):
        text = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        self.assertIn('git show "$policy:$file"', text)
        self.assertIn('update_safety: ${{ steps.filter.outputs.update_safety }}', text)
        self.assertIn(
            "if: ${{ !cancelled() && needs.changes.result == 'success' && "
            "(needs.changes.outputs.backend == 'true' || needs.changes.outputs.update_safety == 'true') }}",
            text,
        )
        # Shebang, not suffix, makes this a scanned input. The planner's complete
        # diff fixtures exercise this source outside the old backend roots.
        content = b'#!/usr/bin/env bash\ntrajectdb query "DROP TABLE spans"\n'
        self.assertTrue(gate.source_blob("docs/rebuild-catalog", content))
        self.assertTrue(gate.schema_statements(content))
        self.assertIn("        update-safety,", text.split("  backend-tests:\n", 1)[1])

    def test_backend_gate_is_required_and_uses_oss_settings(self):
        text = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        job = text.split("  update-safety:\n", 1)[1].split("\n  plan:", 1)[0]
        self.assertIn("DJANGO_SETTINGS_MODULE: tfc.settings.settings", job)
        self.assertIn('EE_LICENSE_KEY: ""', job)
        self.assertIn("makemigrations --check --dry-run", job)
        self.assertIn("--static --django", job)
        self.assertIn("--calibrate", job)
        self.assertIn("uv sync --frozen --no-dev", job)
        self.assertIn("python -m unittest discover -s tests -p test_update_safety_gate_django.py", job)
        self.assertNotIn("python -I -m unittest", job)
        required = text.split("  backend-tests:\n", 1)[1]
        self.assertIn("        update-safety,", required)
        self.assertIn("scripts/check_update_safety.py", text.split("  plan:", 1)[0])

    def test_update_static_gate_has_backend_and_bootstrap_triggers(self):
        text = (ROOT / ".github/workflows/update-ci.yml").read_text()
        triggers = text.split("permissions:", 1)[0]
        # Both triggers list each path (pull requests on dev's list, pushes on
        # the push list), and a merge group selects the jobs on the push list
        # in ci_scope.py. A pull request that changes only backend source
        # leaves this gate to Backend CI's update-safety job (above).
        policy = runpy.run_path(str(ROOT / ".github/scripts/ci_scope.py"))
        for path in ("futureagi/**", "bin/lib/**", "scripts/check_update_safety.py"):
            self.assertEqual(triggers.count('"' + path + '"'), 2)
            self.assertIn(path, policy["UPDATE_CI_PATHS"])
        for path, relevant in ((b"scripts/check_update_safety.py", True), (b"bin/lib/env.sh", True),
                               (b"futureagi/tracer/views/x.py", False)):
            self.assertIs(policy["update_ci_relevant"]({path}), relevant, path)
            self.assertTrue(policy["update_ci_group_relevant"]({path}), path)
        job = text.split("  safety:\n", 1)[1].split("\n  unit:", 1)[0]
        self.assertIn("--static --base", job)
        self.assertNotIn("up -d", job)

    def test_both_gate_jobs_have_room_for_a_release_comparison(self):
        # A release compares every file and migration since the last release, so
        # these limits are sized for that, not for a push to dev.
        for workflow, start, end, minutes in (
                ("update-ci.yml", "  safety:\n", "\n  unit:", 15),
                ("backend-ci.yml", "  update-safety:\n", "\n  plan:", 30)):
            with self.subTest(workflow=workflow):
                text = (ROOT / ".github/workflows" / workflow).read_text()
                job = text.split(start, 1)[1].split(end, 1)[0]
                self.assertIn(f"\n    timeout-minutes: {minutes}\n", job)


class GitComparisonTests(unittest.TestCase):
    def test_pr_base_includes_merge_base_diff_and_untracked_migrations(self):
        from unittest.mock import patch
        with patch.object(gate, "git", side_effect=["base\n", "merge-base\n",
                "A\tfutureagi/example/migrations/feature.py\n", "futureagi/example/migrations/untracked.py\n"]) as command:
            paths = gate.changed_paths(ROOT, "pr-base")
        self.assertEqual(paths, [("A", "futureagi/example/migrations/feature.py"),
                                 ("A", "futureagi/example/migrations/untracked.py")])
        self.assertEqual(command.call_args_list[1].args[1:], ("merge-base", "pr-base", "HEAD"))
        self.assertIn("merge-base", command.call_args_list[2].args)


class ShippedReleaseRestoreTests(unittest.TestCase):
    """Release-tag restoration: a changed migration may only carry the latest release's exact text."""

    path = "futureagi/example/migrations/0001_seed.py"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="gate-shipped-restore-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.run_git("init", "-q", "-b", "main")
        self.commit("v1 text\n", tag="v1.0.0")
        self.commit("v1.1 text\n", tag="v1.1.0")
        self.commit("release candidate text\n", tag="v1.2.0-rc1")
        self.run_git("checkout", "-q", "-b", "side")
        self.commit("unreachable text\n", tag="v9.0.0")
        self.run_git("checkout", "-q", "main")
        self.commit("developer edit\n")

    def run_git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
                        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args], check=True, capture_output=True)

    def commit(self, text, tag=None):
        target = self.root / self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", text.strip())
        if tag:
            self.run_git("tag", tag)

    def restore(self, text):
        (self.root / self.path).write_text(text)
        return gate.shipped_release_restore(self.root, self.path)

    def test_latest_reachable_plain_release_is_the_baseline(self):
        self.assertEqual(gate.latest_release_tag(self.root), "v1.1.0")

    def test_restoring_the_latest_release_text_is_allowed_and_named(self):
        tag, blob = self.restore("v1.1 text\n")
        self.assertEqual(tag, "v1.1.0")
        self.assertRegex(blob, r"^[0-9a-f]{40}$")

    def test_other_texts_are_refused(self):
        for text in ("developer edit, changed again\n", "v1 text\n", "release candidate text\n",
                     "unreachable text\n", "v1.1 text"):
            with self.subTest(text=text):
                self.assertIsNone(self.restore(text))

    def test_versions_order_numerically_not_lexically(self):
        for tag in ("v1.2.0", "v1.10.0", "v1.9.0"):
            self.commit(f"{tag} text\n", tag=tag)
        self.assertEqual(gate.latest_release_tag(self.root), "v1.10.0")
        self.assertEqual(self.restore("v1.10.0 text\n")[0], "v1.10.0")
        self.assertIsNone(self.restore("v1.9.0 text\n"))

    def test_the_gate_module_binds_each_top_level_name_once(self):
        import ast
        import collections
        tree = ast.parse((ROOT / "scripts/check_update_safety.py").read_text())
        names = collections.Counter()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names[node.name] += 1
            elif isinstance(node, ast.Assign):
                names.update(t.id for t in node.targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names[node.target.id] += 1
        self.assertEqual([name for name, count in names.items() if count > 1], [])

    def test_a_tree_git_cannot_read_has_no_release(self):
        with tempfile.TemporaryDirectory(prefix="gate-not-a-repo-") as other:
            self.assertIsNone(gate.latest_release_tag(Path(other)))

    def test_no_reachable_release_fails_closed(self):
        for tag in ("v1.0.0", "v1.1.0"):
            self.run_git("tag", "-d", tag)
        self.assertIsNone(self.restore("v1.1 text\n"))


class DeclarationTests(unittest.TestCase):
    def setUp(self):
        self.risks = [{"table": "postgres:hot_events", "risk_class": "data_migration"}]
        self.value = reviewed(self.risks)

    def test_reviewed_literal_passes(self):
        source = "UPDATE_SAFETY = " + repr(self.value)
        gate.validate_declaration(gate.declaration(source, "migration.py"), self.risks, registry(), "migration.py")

    def test_missing_or_bad_declaration_fails(self):
        for value in (None, {}, {**self.value, "large_volume_rehearsal": False},
                      {**self.value, "tables": ["postgres:*"]}, {**self.value, "risk_classes": ["index"]},
                      {**self.value, "review": "approved"}, {**self.value, "mitigation": "TODO"},
                      {**self.value, "ignored": True}):
            with self.subTest(value=value), self.assertRaisesRegex(gate.GateError, "update migration.py"):
                gate.validate_declaration(value, self.risks, registry(), "migration.py")

    def test_declaration_is_never_executed(self):
        with self.assertRaises(gate.GateError):
            gate.declaration('UPDATE_SAFETY = dict(schema_version=1)', "migration.py")

    def test_small_unregistered_table_is_reviewable_not_implicitly_safe(self):
        value = {**self.value, 'tables': ['postgres:small_config']}
        gate.validate_declaration(value, [{'risk_class': 'data_migration'}], registry(), 'migration.py')

    def test_duplicate_keys_and_non_dict_literal_declarations_fail(self):
        for source in ('UPDATE_SAFETY = None', 'UPDATE_SAFETY = []',
                       'UPDATE_SAFETY = {"schema_version": 1, "schema_version": 1}',
                       'UPDATE_SAFETY = {}\nUPDATE_SAFETY = {}',
                       'class Migration:\n    UPDATE_SAFETY = {}',
                       'if True:\n    UPDATE_SAFETY = {}'):
            with self.subTest(source=source), self.assertRaises(gate.GateError):
                gate.declaration(source, 'migration.py')

    def test_all_declaration_fields_are_required_and_typed(self):
        for key in self.value:
            bad = self.value.copy()
            del bad[key]
            with self.subTest(key=key), self.assertRaises(gate.GateError):
                gate.validate_declaration(bad, self.risks, registry(), 'migration.py')
        for key, value in (('reviewer', ''), ('reviewer', 'not a login'), ('reviewer', 'login-'), ('reviewer', 'two--hyphens'), ('schema_version', True),
                           ('risk_classes', ['data_migration', 'data_migration']), ('tables', ['postgres:hot_events'] * 2),
                           ('large_volume_rehearsal', 1), ('tables', ['unknown:table'])):
            with self.subTest(key=key, value=value), self.assertRaises(gate.GateError):
                gate.validate_declaration({**self.value, key: value}, self.risks, registry(), 'migration.py')

    def test_placeholder_reviewer_fails(self):
        for name in ("PENDING-OWNER", "Pending", "pending-review", "tbd", "TODO",
                     "Owner", "REVIEWER", "none", "NA", "n-a", "Unknown",
                     "placeholder", "xxx", "someone", "reviewer-login"):
            value = {**self.value, "reviewer": name}
            with self.subTest(name=name), self.assertRaisesRegex(gate.GateError, "placeholder"):
                gate.validate_declaration(value, self.risks, registry(), "migration.py")

    def test_real_looking_reviewer_passes(self):
        for name in ("nik13", "NVJKKartik", "reviewer-ops", "owner-ops", "nathan",
                     "tbd-team"):
            value = {**self.value, "reviewer": name}
            with self.subTest(name=name):
                gate.validate_declaration(value, self.risks, registry(), "migration.py")

    def test_duplicate_and_unknown_registry_fail(self):
        duplicate = registry()
        duplicate["tables"].append(copy.deepcopy(duplicate["tables"][0]))
        with self.assertRaises(gate.GateError):
            gate.registry_tables(duplicate, "postgres")

    def test_real_registry_has_explicit_labels(self):
        rows = gate.document(ROOT / "deploy/update/migration-apps.json")["apps"]
        labels = {r["module"]: r["label"] for r in rows}
        self.assertEqual(labels["ee.licensing"], "ee_licensing")
        self.assertEqual(labels["agentcc"], "prism")
        self.assertEqual(labels["ee.usage"], "usage")

    def test_blocked_historical_calibration_cannot_report_cli_success(self):
        import contextlib
        import io
        from unittest.mock import patch
        result = {'status': 'blocked', 'qualification': False, 'releases': [{'real_django_loader': False}]}
        output = io.StringIO()
        with patch.object(gate, 'calibrate_releases', return_value=result), contextlib.redirect_stdout(output):
            self.assertEqual(gate.main(['--calibrate', '--json']), 1)
        self.assertEqual(json.loads(output.getvalue()), result)

    def test_missing_base_fails_cli(self):
        process = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/check_update_safety.py")], capture_output=True, text=True)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("explicit --base", process.stderr)

    def test_migration_filename_not_limited_to_numbers(self):
        self.assertTrue(gate.migration_path("futureagi/new/migrations/feature_name.py"))
        self.assertFalse(gate.migration_path("futureagi/new/migrations/__init__.py"))


class LoaderChildTests(unittest.TestCase):
    """The EE loader pass's env and launcher. This job has no Django: subprocess.run is patched."""

    PATH = "futureagi/ee_only/migrations/0001_initial.py"
    PLACEHOLDER = "update-safety-gate-not-a-license"
    # One name from each license/cloud family the backend reads, plus an unrelated one.
    PARENT = {"CLOUD_DEPLOYMENT": "US", "CLOUD_DEPLOYMENT_SECRET": "parent-cloud-secret",
              "EE_LICENSE_KEY": "parent-license", "EE_LICENSE_PUBLIC_KEYS": "parent-public-keys",
              "EE_LICENSE_PRIVATE_KEY": "parent-private-key", "FUTUREAGI_CLOUD_API_KEY": "parent-cloud-key",
              "ACTIVATION_PRIVATE_KEY": "parent-activation-key", "ACTIVATION_SIGNING_SERVICE_URL": "https://signer.example",
              "FUTURE_AGI_LICENSE_URL": "https://license.example", "FUTURE_AGI_TELEMETRY_URL": "https://telemetry.example",
              "FUTUREAGI_CLOUD_GATEWAY_URL": "https://gateway.example", "AGENTCC_INTERNAL_URL": "http://gateway.internal",
              "AGENTCC_INTERNAL_API_KEY": "parent-internal-key", "AGENTCC_GATEWAY_INTERNAL_URL": "http://gw.internal",
              "AGENTCC_GATEWAY_URL": "https://gw.example", "AGENTCC_API_KEY": "parent-gateway-key",
              "AGENTCC_HARNESS_API_KEY": "parent-harness-key", "UNRELATED_SETTING": "kept"}
    OK = {"real_django_loader": True, "installed": ["falcon_ai"], "linted": [PATH], "migrations": [],
          "requirements": [], "deferred_ee": []}

    def env(self, inventory):
        from unittest.mock import patch
        with patch.dict(os.environ, self.PARENT):
            return gate.gate_env(inventory)

    def test_child_env_drops_every_parent_license_and_cloud_setting(self):
        import re
        ee, oss = self.env("ee"), self.env("oss")
        self.assertEqual(ee["EE_LICENSE_KEY"], self.PLACEHOLDER)
        self.assertEqual(oss["EE_LICENSE_KEY"], "")
        for env in (ee, oss):
            with self.subTest(key=env["EE_LICENSE_KEY"]):
                # Only the gate's own fixed values remain; no parent value survives.
                self.assertEqual(sorted(k for k in env if re.search("LICEN[CS]E|CLOUD|ACTIVATION|AGENTCC_", k, re.I)),
                                 ["AGENTCC_GATEWAY_INTERNAL_URL", "AGENTCC_GATEWAY_URL", "AGENTCC_INTERNAL_URL",
                                  "EE_LICENSE_KEY", "FUTUREAGI_CLOUD_GATEWAY_URL", "FUTURE_AGI_LICENSE_URL"])
                self.assertEqual([k for k, v in self.PARENT.items() if env.get(k) == v], ["UNRELATED_SETTING"])
                self.assertEqual(env["UNRELATED_SETTING"], "kept")
                self.assertEqual(env["DJANGO_SETTINGS_MODULE"], "tfc.settings.settings")
                self.assertEqual(env["FUTURE_AGI_TELEMETRY_DISABLED"], "true")
        # A source literal, never read from the environment or a secret.
        self.assertIn(f'EE_GATE_LICENSE = "{self.PLACEHOLDER}"', (ROOT / "scripts/check_update_safety.py").read_text())

    def test_child_license_and_telemetry_urls_are_a_refused_loopback_port(self):
        import socket
        from urllib.parse import urlsplit
        for inventory in ("ee", "oss"):
            env = self.env(inventory)
            for name in ("FUTURE_AGI_LICENSE_URL", "FUTURE_AGI_TELEMETRY_URL", "FUTUREAGI_CLOUD_GATEWAY_URL",
                         "AGENTCC_GATEWAY_INTERNAL_URL", "AGENTCC_INTERNAL_URL", "AGENTCC_GATEWAY_URL"):
                parts = urlsplit(env[name])
                with self.subTest(inventory=inventory, name=name):
                    self.assertEqual((parts.scheme, parts.hostname, parts.port), ("http", "127.0.0.1", 9))
                    # Loopback only: the configured endpoint refuses, so the child has no egress.
                    with self.assertRaises(OSError):
                        socket.create_connection((parts.hostname, parts.port), timeout=5).close()

    def launch(self, outcome, strict):
        from unittest.mock import patch
        effect = {"side_effect": outcome} if isinstance(outcome, BaseException) else {"return_value": outcome}
        with patch.dict(os.environ, self.PARENT), patch.object(gate.subprocess, "run", **effect) as run:
            try:
                return gate.loader_child(ROOT, "ee", [self.PATH], {"apps": []}, registry(), strict=strict, timeout=7)
            finally:
                command = run.call_args.args[0]
                self.assertEqual(command[:4], [sys.executable, "-I", "-B", "-c"])
                self.assertEqual(command[-2:], ["ee", "strict" if strict else "report"])
                self.assertEqual(run.call_args.kwargs["env"]["EE_LICENSE_KEY"], self.PLACEHOLDER)
                self.assertNotIn("CLOUD_DEPLOYMENT", run.call_args.kwargs["env"])
                self.assertEqual(run.call_args.kwargs["timeout"], 7)

    def test_loaded_result_is_returned_in_both_modes(self):
        for strict in (True, False):
            with self.subTest(strict=strict):
                self.assertEqual(self.launch(subprocess.CompletedProcess([], 0, json.dumps(self.OK), ""), strict), self.OK)

    def test_crash_exit_timeout_and_unreadable_output_fail_closed_when_strict(self):
        failures = (
            (subprocess.CompletedProcess([], 1, "", "Traceback\nImportError: no falcon"), "ImportError: no falcon"),
            (subprocess.CompletedProcess([], 1, json.dumps({"error": "x.py: reviewed declaration required"}), ""),
             "reviewed declaration required"),
            (subprocess.CompletedProcess([], -9, "", ""), "exit -9 without a result"),
            (subprocess.TimeoutExpired(["python"], 7), "timed out after 7 s"),
            (subprocess.CompletedProcess([], 0, "not json", ""), "JSONDecodeError"),
            (subprocess.CompletedProcess([], 0, "", ""), "exit 0 without a result"),
            (subprocess.CompletedProcess([], 0, json.dumps({"real_django_loader": True}), ""), "exit 0 without a result"),
            (subprocess.CompletedProcess([], 0, json.dumps({**self.OK, "real_django_loader": False}), ""), "exit 0"),
            (OSError("no interpreter"), "no interpreter"),
        )
        for outcome, message in failures:
            with self.subTest(outcome=outcome):
                with self.assertRaisesRegex(gate.GateError, "(?s)EE loader child: .*" + message):
                    self.launch(outcome, strict=True)
                result = self.launch(outcome, strict=False)
                self.assertIs(result["real_django_loader"], False)
                self.assertIn(message, result["loader_error"])

    def test_calibration_ee_pass_is_report_only_within_its_budget(self):
        import io
        import itertools
        import tarfile
        from unittest.mock import patch

        def archive(command, **kwargs):
            data = b"from django.db import migrations\n"
            member = tarfile.TarInfo(self.PATH)
            member.size = len(data)
            with tarfile.open(command[command.index("--output") + 1], "w") as stream:
                stream.addfile(member, io.BytesIO(data))
            return subprocess.CompletedProcess(command, 0)

        calls = []

        def child(source, inventory, paths, mapping, registry, *, strict, timeout):
            calls.append((inventory, paths, strict, timeout))
            if inventory == "oss":
                return {**self.OK, "installed": [], "linted": [], "deferred_ee": list(paths),
                        "migrations": [{"path": p, "status": "deferred_ee", "requirements": []} for p in paths]}
            return {"real_django_loader": False, "loader_error": "EE loader child: timed out"}

        clock = itertools.count(0, 100)  # each EE child "takes" 100 s
        with patch.object(gate, "changed_paths", return_value=[("A", self.PATH)]), \
                patch.object(gate, "raw_sql_review_candidates", return_value=[]), \
                patch.object(gate.subprocess, "run", side_effect=archive), \
                patch.object(gate.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(gate, "loader_child", side_effect=child):
            result = gate.calibrate_releases(ROOT)
        # A failed EE child never turns calibration red; deferred paths are not "passed".
        self.assertEqual(result["status"], "calibrated")
        releases = result["releases"]
        self.assertEqual([r["migrations"][0]["status"] for r in releases], ["deferred_ee"] * len(releases))
        self.assertTrue(all(r["developer_cost"]["exact_migration_cost_verified"] for r in releases))
        self.assertEqual([c for c in calls if c[0] == "oss"], [("oss", [self.PATH], False, 180)] * len(releases))
        # 180 s in total: 90 s, then the 80 s left, then no more children.
        self.assertEqual([c for c in calls if c[0] == "ee"], [("ee", [self.PATH], False, 90), ("ee", [self.PATH], False, 80)])
        self.assertEqual(releases[0]["ee"]["loader_error"], "EE loader child: timed out")
        self.assertEqual([r["ee"] for r in releases[2:]], [{"skipped": "budget"}] * (len(releases) - 2))

    def test_calibration_timeout_reports_timeout_status_and_records_timing(self):
        import io
        import tarfile
        from unittest.mock import patch

        def archive(command, **kwargs):
            data = b"from django.db import migrations\n"
            member = tarfile.TarInfo(self.PATH)
            member.size = len(data)
            with tarfile.open(command[command.index("--output") + 1], "w") as stream:
                stream.addfile(member, io.BytesIO(data))
            return subprocess.CompletedProcess(command, 0)

        ticks = iter([10.0, 11.25] * 16)
        with patch.object(gate, "changed_paths", return_value=[("A", self.PATH)]), \
                patch.object(gate, "raw_sql_review_candidates", return_value=[]), \
                patch.object(gate.subprocess, "run", side_effect=archive), \
                patch.object(gate.time, "perf_counter", side_effect=lambda: next(ticks)), \
                patch.object(gate, "loader_child", return_value={
                    "real_django_loader": False,
                    "loader_error": "OSS loader child: timed out after 180 s",
                    "timed_out": True,
                }):
            result = gate.calibrate_releases(ROOT)
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(all(r.get("timed_out") is True for r in result["releases"]))
        self.assertTrue(all(r["calibration_seconds"] == 1.25 for r in result["releases"]))
        self.assertTrue(all(r["calibration_timeout_seconds"] == 180 for r in result["releases"]))
        self.assertTrue(all(r["calibration_margin_seconds"] == 178.75 for r in result["releases"]))

    def test_loader_child_timeout_sets_timed_out_flag(self):
        result = self.launch(subprocess.TimeoutExpired(["python"], 7), strict=False)
        self.assertIs(result["real_django_loader"], False)
        self.assertIs(result["timed_out"], True)
        self.assertIn("timed out after 7 s", result["loader_error"])

    def run_chain(self, drive, fail_on=None):
        """Lint a fake 0002 -> 0003 -> 0004 chain with `drive(loader, files, root)`.

        Returns (project_state replay calls, states seen by operation_risks).
        `fail_on` makes operation_risks raise GateError for that migration.
        """
        import inspect
        from types import SimpleNamespace
        from unittest.mock import patch

        class FakeState:
            def __init__(self, applied=None):
                self.applied = list(applied or [])

            def clone(self):
                return FakeState(self.applied)

        class FakeOp:
            def __init__(self, label):
                self.label = label

            def state_forwards(self, app, state):
                state.applied.append((app, self.label))

        class FakeNode:
            def __init__(self, key, parents):
                self.key = key
                self.parents = parents

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mig_dir = root / "futureagi" / "demo" / "migrations"
            mig_dir.mkdir(parents=True)
            files = []
            migrations_by_key = {}
            for idx, name in enumerate(["0002_first", "0003_second", "0004_third"], start=2):
                f = mig_dir / f"{name}.py"
                f.write_text("# empty migration\n")
                files.append(f"futureagi/demo/migrations/{name}.py")
                cls = type(f"Migration_{idx}", (), {"operations": [FakeOp(name)]})
                migrations_by_key[("demo", name)] = (cls(), f)

            n1 = FakeNode(("demo", "0001_initial"), [])
            n2 = FakeNode(("demo", "0002_first"), [n1])
            n3 = FakeNode(("demo", "0003_second"), [n2])
            n4 = FakeNode(("demo", "0004_third"), [n3])

            replay_calls = []

            class FakeLoader:
                disk_migrations = {k: v[0] for k, v in migrations_by_key.items()}
                graph = SimpleNamespace(node_map={n.key: n for n in (n1, n2, n3, n4)})

                def project_state(self, parents):
                    replay_calls.append(tuple(parents))
                    chain = [n.key for n in (n1, n2, n3)]
                    return FakeState(chain[:chain.index(parents[-1]) + 1])

            file_map = {type(v[0]): str(v[1]) for v in migrations_by_key.values()}
            seen_states = []

            def fake_risks(op, app, state, registry, fresh, *_args, **_kwargs):
                seen_states.append((op.label, list(state.applied)))
                if op.label == fail_on:
                    raise gate.GateError(f"{op.label}: fixture failure")
                return []

            with patch.object(inspect, "getfile", side_effect=lambda cls: file_map[cls]), \
                    patch.object(gate, "operation_risks", side_effect=fake_risks):
                drive(FakeLoader(), files, root)
        return replay_calls, seen_states

    CHAIN_STATES = [
        ("0002_first", [("demo", "0001_initial")]),
        ("0003_second", [("demo", "0001_initial"), ("demo", "0002_first")]),
        ("0004_third", [("demo", "0001_initial"), ("demo", "0002_first"), ("demo", "0003_second")]),
    ]

    def test_lint_migrations_bounds_project_state_replay_across_chained_migrations(self):
        replay_calls, seen_states = self.run_chain(
            lambda loader, files, root: gate.lint_migrations(loader, files, root, {"databases": {}}))
        # Only the first migration in the chain replays from 0001_initial; 0003 and 0004 reuse advanced states.
        self.assertEqual(replay_calls, [(("demo", "0001_initial"),)])
        self.assertEqual(seen_states, self.CHAIN_STATES)

    def test_lint_migrations_shared_replay_cache_bounds_per_path_calls(self):
        # The loader child lints one path per call; a shared cache must still replay once.
        def per_path(loader, files, root):
            replay_cache = {}
            for path in files:
                gate.lint_migrations(loader, [path], root, {"databases": {}}, replay_cache=replay_cache)

        replay_calls, seen_states = self.run_chain(per_path)
        self.assertEqual(replay_calls, [(("demo", "0001_initial"),)])
        self.assertEqual(seen_states, self.CHAIN_STATES)

    def test_lint_migrations_does_not_store_post_state_of_failed_path(self):
        def per_path(loader, files, root):
            replay_cache = {}
            for path in files:
                try:
                    gate.lint_migrations(loader, [path], root, {"databases": {}}, replay_cache=replay_cache)
                except gate.GateError:
                    pass
            self.assertNotIn(("demo", "0003_second"), replay_cache["post_states"])

        replay_calls, seen_states = self.run_chain(per_path, fail_on="0003_second")
        # 0004 cannot reuse the failed 0003 post-state, so it replays from its parent.
        self.assertEqual(replay_calls, [(("demo", "0001_initial"),), (("demo", "0003_second"),)])
        self.assertEqual(seen_states, self.CHAIN_STATES)

    def test_parentless_post_state_keeps_loader_real_apps_for_its_child(self):
        # A cached root post-state must carry real_apps like loader.project_state does.
        import inspect
        import types
        from types import SimpleNamespace
        from unittest.mock import patch

        class FakeProjectState:
            def __init__(self, real_apps=None):
                self.real_apps = set(real_apps or ())

            def clone(self):
                return FakeProjectState(self.real_apps)

        class FakeOp:
            label = "op"

            def state_forwards(self, app, state):
                pass

        state_module = types.ModuleType("django.db.migrations.state")
        state_module.ProjectState = FakeProjectState
        package = types.ModuleType("django")
        fake_django = {"django": package, "django.db": package, "django.db.migrations": package,
                       "django.db.migrations.state": state_module}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mig_dir = root / "futureagi" / "telemetry" / "migrations"
            mig_dir.mkdir(parents=True)
            files, file_map, disk = [], {}, {}
            for name in ("0001_initial", "0002_child"):
                f = mig_dir / f"{name}.py"
                f.write_text("# empty migration\n")
                files.append(f"futureagi/telemetry/migrations/{name}.py")
                cls = type(f"Migration_{name}", (), {"operations": [FakeOp()]})
                file_map[cls] = str(f)
                disk[("telemetry", name)] = cls()
            root_node = SimpleNamespace(key=("telemetry", "0001_initial"), parents=[])
            child_node = SimpleNamespace(key=("telemetry", "0002_child"), parents=[root_node])
            replay_calls, seen = [], []

            class FakeLoader:
                disk_migrations = disk
                unmigrated_apps = {"licensing", "tfc"}
                graph = SimpleNamespace(node_map={n.key: n for n in (root_node, child_node)})

                def project_state(self, parents):
                    replay_calls.append(tuple(parents))
                    return FakeProjectState(self.unmigrated_apps)

            def fake_risks(op, app, state, registry, fresh, *_args, **_kwargs):
                seen.append(set(state.real_apps))
                return []

            replay_cache = {}
            with patch.dict(sys.modules, fake_django), \
                    patch.object(inspect, "getfile", side_effect=lambda cls: file_map[cls]), \
                    patch.object(gate, "operation_risks", side_effect=fake_risks):
                for path in files:
                    gate.lint_migrations(FakeLoader(), [path], root, {"databases": {}}, replay_cache=replay_cache)
        # The child reused the root post-state (no replay) and still sees the unmigrated apps.
        self.assertEqual(replay_calls, [])
        self.assertEqual(seen, [{"licensing", "tfc"}, {"licensing", "tfc"}])
        self.assertEqual(replay_cache["post_states"][("telemetry", "0002_child")].real_apps, {"licensing", "tfc"})

    def test_loader_child_shares_one_replay_cache_across_paths(self):
        loop = gate.LOADER_CHILD[gate.LOADER_CHILD.index("replay_cache = {}"):gate.LOADER_CHILD.index("deferred += skipped")]
        self.assertIn('for path in data["paths"]:', loop)
        self.assertIn("replay_cache=replay_cache", loop)


if __name__ == "__main__":
    unittest.main()


class LowVolumeNotNullDefaultGateTests(unittest.TestCase):
    def test_add_field_not_null_without_db_default_flagged_on_low_volume_table(self):
        import types
        from types import SimpleNamespace
        from unittest.mock import patch

        not_provided = object()

        class FakeValue:
            pass

        class FakeAddField:
            def __init__(self, model_name, name, field):
                self.model_name = model_name
                self.name = name
                self.field = field

            def state_forwards(self, app_label, state):
                state.models[(app_label, self.model_name.lower())].fields[
                    self.name
                ] = self.field

        class FakeField:
            def __init__(self, *, null=False, db_default=not_provided):
                self.null = null
                self.default = not_provided
                self.db_default = db_default
                self.db_index = False
                self.unique = False
                self.primary_key = False
                self.remote_field = None

            def db_parameters(self, connection):
                return {"type": "varchar(32)", "check": None}

        class FakeModelState:
            def __init__(self, db_table):
                self.options = {"db_table": db_table}
                self.fields = {}

        class FakeState:
            def __init__(self, models_map):
                self.models = models_map

            def clone(self):
                cloned = {}
                for key, ms in self.models.items():
                    copy = FakeModelState(ms.options["db_table"])
                    copy.fields = dict(ms.fields)
                    cloned[key] = copy
                return FakeState(cloned)

            @property
            def apps(self):
                models_map = self.models

                class _Apps:
                    def get_model(self, app_label, model_name):
                        ms = models_map[(app_label, model_name.lower())]

                        class _Meta:
                            def get_field(self, field_name):
                                return ms.fields[field_name]

                        return SimpleNamespace(_meta=_Meta())

                return _Apps()

        fake_migrations = types.ModuleType("django.db.migrations")
        for cls_name in (
            "SeparateDatabaseAndState",
            "CreateModel",
            "RunPython",
            "RunSQL",
            "AlterField",
            "AddConstraint",
            "RemoveConstraint",
            "RenameField",
            "RemoveField",
            "DeleteModel",
            "RenameModel",
        ):
            setattr(fake_migrations, cls_name, type(cls_name, (), {}))
        FakeAddField.__module__ = "django.db.migrations.operations.fields"
        fake_migrations.AddField = FakeAddField

        fake_models = types.ModuleType("django.db.models")
        fake_models.Value = FakeValue
        fake_models.NOT_PROVIDED = not_provided
        fake_models.fields = types.ModuleType("django.db.models.fields")
        fake_models.fields.NOT_PROVIDED = not_provided

        fake_db = types.ModuleType("django.db")
        fake_db.migrations = fake_migrations
        fake_db.models = fake_models
        fake_db.connection = object()

        fake_django = {
            "django": types.ModuleType("django"),
            "django.db": fake_db,
            "django.db.migrations": fake_migrations,
            "django.db.models": fake_models,
            "django.db.models.fields": fake_models.fields,
        }

        state = FakeState(
            {("accounts", "smallsetting"): FakeModelState("accounts_small_setting")}
        )
        registry = {"schema_version": 1, "tables": []}

        with patch.dict(sys.modules, fake_django), patch.object(gate, "fk_parents", return_value=[]):
            op_missing = FakeAddField("smallsetting", "label", FakeField(null=False))
            risks_missing = gate.operation_risks(
                op_missing, "accounts", state, registry, set()
            )
            self.assertTrue(
                any(
                    r["table"] == "postgres:accounts_small_setting"
                    and r["risk_class"] == "not_null"
                    for r in risks_missing
                ),
                f"Expected not_null risk on low-volume table, got {risks_missing}",
            )

            op_with_default = FakeAddField(
                "smallsetting", "label", FakeField(null=False, db_default="")
            )
            risks_ok = gate.operation_risks(
                op_with_default, "accounts", state, registry, set()
            )
            self.assertFalse(
                any(r["risk_class"] == "not_null" for r in risks_ok),
                f"Unexpected not_null risk when db_default is set: {risks_ok}",
            )
