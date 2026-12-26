"""Exercise GUI command serialization at the Windows native argv boundary."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from gtnh_save_inspector.filters import parse_where


@unittest.skipUnless(os.name == "nt" and shutil.which("node"), "requires Windows and Node")
class PowerShellCopyTest(unittest.TestCase):
    def replay(self, shell):
        if not shutil.which(shell):
            self.skipTest(shell + " not installed")
        rules = [
            'progress="29178"', 'machine="a=b"', 'machine!="a,b"',
            'machine="O\'Brien $env:PATH \x60 $(1+2) 中文"', 'machine="a\\b"',
            "machine='a\"b'", "machine='a \"b\" c'", "machine='a\\\"b'",
            'machine="a’b"', 'machine="true"', 'machine=""',
        ]
        # Use the actual standalone serializer, with no DOM or browser mocks.
        root = Path(__file__).resolve().parents[1]
        js = (root / "gtnh_save_inspector/gui/static/app.js").read_text(encoding="utf8")
        functions = js[js.index("  function psLiteral("):js.index("  function command(")]
        source = (functions + "\nconst rules=" + json.dumps(rules) + ";\n"
                  "console.log(rules.map(r => option('where',r)).join(' '));")
        options = subprocess.check_output(["node", "-"], input=source, encoding="utf8").strip()
        script = ("& $env:TEST_PYTHON -B -c 'import sys,json; print(json.dumps(sys.argv[1:]))' "
                  + options)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        out = subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-EncodedCommand",
                                       encoded], env=dict(os.environ, TEST_PYTHON=sys.executable))
        args = json.loads(out)
        self.assertEqual(args[::2], ["--where"] * len(rules))
        self.assertEqual(list(map(parse_where, args[1::2])), list(map(parse_where, rules)))

    def test_windows_powershell(self):
        self.replay("powershell.exe")

    def test_pwsh(self):
        self.replay("pwsh.exe")
