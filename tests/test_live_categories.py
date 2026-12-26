"""Profile-aware category selection before the JVM cap and after decoding."""

import os
from types import SimpleNamespace
from unittest import mock

from gtnh_save_inspector import live
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.gui import server
from gtnh_save_inspector.live.convert import agent_filter, live_candidates, machine_to_entry
from gtnh_save_inspector.machines import registry
from tests.test_v13_cli import CommandTest


def machine(mid, pack, x):
    registration = registry().profile_named(pack).machine_for_id(mid)
    return {"dim": 0, "x": x, "y": 60, "z": 3, "mID": mid,
            "class": registration.class_name.rsplit(".", 1)[-1],
            "fullClass": registration.class_name, "fields": {"mID": mid}}


class LiveCategoryTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.machines = [machine(mid, "2.8.4", i)
                         for i, mid in enumerate((91, 15410, 461, 9230, 1200, 15499))]
        self.machines.extend([machine(15499, "2.9.0", 6), machine(12071, "2.9.0", 7)])
        self.frame = {"machines": self.machines, "count": len(self.machines), "tick": 1, "time": 1}

    def test_every_registered_category_is_prefiltered_by_the_agent(self):
        for profile in registry().profiles:
            for category in ("machine", "multiblock", "hatch", "storage", "pipe", "other"):
                values = set(agent_filter(category, profile).split(","))
                selected = {mid for mid, record in profile._machines.items()
                            if "#" + str(mid) in values or "=" + record.class_name in values}
                expected = {mid for mid, record in profile._machines.items() if record.category == category}
                self.assertEqual(selected, expected, (profile.pack, category))
        for cat in ("machine", "hatch"):
            self.assertNotIn("#15499", agent_filter(cat).split(","))
        self.assertIsNotNone(agent_filter("other", registry().profile_named("2.8.4")))

    def test_decoded_categories_separate_conflicting_ids_and_honor_alternatives(self):
        rows = [machine_to_entry(row) for row in self.machines]
        for name, coords in (("machine", [2, 5]), ("HATCH", [0, 6]), ("storage", [3]),
                             ("pipe", [4]), ("multiblock", [1]), ("other", [7]),
                             ("hatch,15410", [0, 1, 6]), ("storage,MTEMassfabricator", [2, 3])):
            self.assertEqual([e["pos"][0] for e in live_candidates(rows, name)], coords, name)
        for name in ("*", "ALL", "machine,all"):
            self.assertIsNone(agent_filter(name))
            self.assertEqual(live_candidates(rows, name), rows)

    def test_probe_commands_recheck_results_and_forward_prefilter(self):
        # The mocked JVM deliberately over-returns data, including wrong categories.
        with mock.patch.object(live, "attach_agent") as attach, \
                mock.patch.object(live, "clear_stop_flag"), \
                mock.patch.object(live, "follow_samples", return_value=[self.frame]), \
                mock.patch.object(cli, "_stop_probe"):
            for cmd in ("dump", "watch"):
                for name, expected in (("machine", [2, 5]), ("hatch", [0, 6]),
                                       ("*", list(range(8))), ("all", list(range(8))), (None, [1])):
                    opts = ["--machine", name] if name else []
                    if cmd == "watch":
                        opts.extend(["--samples", 1])
                    out = self.result("probe", cmd, "--pid", os.getpid(), "--max", 50, *opts)
                    rows = out if cmd == "dump" else out["machines"]
                    self.assertEqual([e["pos"][0] for e in rows], expected)
                    options = attach.call_args.args[1]
                    self.assertEqual(";mbonly=true" in options, name is None)
                    if name in ("machine", "hatch"):
                        self.assertIn(";filter=" + agent_filter(name), options)
                    else:
                        self.assertNotIn(";filter=", options)

    def test_gui_and_cli_share_category_rules(self):
        app = SimpleNamespace(workspace=str(self.root))
        with mock.patch.object(server.LiveSession, "_run"), mock.patch.object(server, "clear_stop_flag"), \
                mock.patch.object(server, "attach_agent") as attach:
            for token, coords in (("machine", [2, 5]), ("hatch", [0, 6]),
                                  ("all", list(range(8))), ("*", list(range(8))), (None, [1])):
                session = server.LiveSession(app, os.getpid(), machine=token)
                session.thread.join(1)
                self.assertEqual(";mbonly=true" in attach.call_args.args[1], token is None)
                session._process(self.frame, [], [], [[]])
                self.assertEqual([e["pos"][0] for e in session.state()["entries"]], coords)
                if token in ("*", "all"):
                    self.assertTrue(session.state()["scope"]["include_fallback"])
