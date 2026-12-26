"""Cross-check machine discovery against registrations and the executed CLI."""

from gtnh_save_inspector import services
from gtnh_save_inspector.machines import registry
from tests.test_v13_cli import CommandTest, WORLD


class CatalogProvenanceTest(CommandTest):
    def test_numeric_queries_and_grouping_preserve_registration_origin(self):
        args = ("machines", "--query", "148")
        registrations = self.result(*args)
        self.assertEqual({(item["pack"], item["label"]) for item in registrations}, {
            ("2.8.4", "MTEOilDrillInfinite"), ("2.9.0", "MTEOilDrillInfiniteLegacy"),
        })
        for row in registrations:
            self.assertEqual(self.result(*args, "--profile", row["pack"]), [row])
        groups = self.result(*args, "--group-by", "pack")
        self.assertEqual(groups["count"], 2)
        self.assertEqual({g["value"]: g["count"] for g in groups["groups"]},
                         {"2.8.4": 1, "2.9.0": 1})

    def test_every_merged_id_has_verifiable_pack_provenance(self):
        merged = services.machine_catalog()
        expected = {(pack, row["class"], number) for pack in registry().packs
                    for row in services.machine_catalog(pack) for number in row["ids"]}
        actual = set()
        for row in merged:
            ids = row["ids_by_pack"]
            self.assertIn(row["pack"], ids)
            self.assertEqual(set(row["ids"]), {num for numbers in ids.values() for num in numbers})
            actual.update((pack, row["class"], num) for pack in ids for num in ids[pack])
        self.assertEqual(expected, actual)
        self.assertEqual(len([row for row in merged if 211 in row["ids"]]), 1)
        self.assertEqual(sum(len(services.machine_catalog(p)) for p in registry().packs),
                         self.result("machines", "--group-by", "pack")["count"])


class DiscoverableRulesTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.commands = self.result("capabilities")["commands"]

    def test_runtime_conflicts_are_advertised_and_rejected(self):
        baseline = self.baseline()
        for command, inputs, option in (
            ("scan", ("--world", WORLD), "--jsonl"),
            ("diff", ("--a", baseline, "--b", baseline), "--jsonl"),
            ("machines", ("--query", 15410), "--schema"),
        ):
            groups = self.commands[command]["mutually_exclusive"]
            self.assertIn(["--count", "--group-by"], groups)
            group = "pack" if command == "machines" else "machine"
            for flags in (("--summary",), ("--count",), ("--group-by", group)):
                with self.subTest(command=command, flags=flags):
                    self.assertIn([option, flags[0]], groups)
                    if option == "--jsonl":
                        self.invoke(command, *inputs, option, *flags, rc=2)
                    else:
                        self.error(command, *inputs, option, *flags)
        check = self.commands["check"]
        for flags in (("--fast",), ("--all",), ("--profile", "auto")):
            self.assertIn(["--snapshot", flags[0]], check["mutually_exclusive"])
            self.error("check", "--snapshot", baseline, *flags)
        self.assertIn({"when_present": "--snapshot", "allowed_values": {"--jobs": [1]}},
                      check["conditional_constraints"])
        self.error("check", "--snapshot", baseline, "--jobs", 2)
        self.assertIn({"when": {"--expect-count": 0}, "forbids": ["--require-field", "--expect"]},
                      check["conditional_constraints"])
        self.error("check", "--snapshot", baseline, "--expect-count", 0, "--require-field", "max")

    def test_actual_json_shape_follows_declared_variant_precedence(self):
        for command, flags in (
            ("machines", ("--limit", 1, "--summary")),
            ("machines", ("--offset", 1, "--count")),
            ("machines", ("--offset", 0, "--summary", "--group-by", "pack")),
            ("scan", ("--world", WORLD, "--limit", 1, "--summary", "--group-by", "dim")),
        ):
            with self.subTest(command=command, flags=flags):
                output = self.commands[command]["output"]
                selected = next(flag for flag in output["variant_precedence"] if flag in flags)
                payload = self.result(command, *flags)
                self.assertLessEqual(set(output["variants"][selected]["keys"]), payload.keys())
                if command == "machines":
                    self.assertNotIn("page", payload)
                    self.assertNotIn("machines", payload)

    def test_early_stop_restarts_at_explicit_zero(self):
        pagination = self.commands["scan"]["output"]["pagination"]
        for flag in ("--limit", "--top"):
            early = self.scan("--all", flag, 2)["page"]
            self.assertEqual(pagination["early_stop"],
                             {key: early[key] for key in ("total", "next_offset", "restart_offset")})
            restart = self.scan("--all", flag, 2, "--offset", early["restart_offset"])
            self.assertEqual(restart["page"]["total"], 4)
            self.assertEqual(restart["page"]["next_offset"], 2)
            self.assertNotIn("restart_offset", restart["page"])

    def test_rules_reference_real_options(self):
        for node in self.commands.values():
            for command in node.get("subcommands", {"": node}).values():
                flags = {f for o in command["options"] for f in o["flags"]}
                for group in command.get("mutually_exclusive", []):
                    self.assertLessEqual(set(group), flags)
                for name in ("distinct_output_paths", "required_without_defaults"):
                    self.assertLessEqual(set(command.get(name, [])), flags)
                for name in ("requires", "effective_with"):
                    for source, deps in command.get(name, {}).items():
                        self.assertLessEqual({source, *deps}, flags)
