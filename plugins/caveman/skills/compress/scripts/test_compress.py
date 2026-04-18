#!/usr/bin/env python3

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from caveman.skills.compress.scripts import compress


class SelectProviderTests(unittest.TestCase):
    def test_select_provider_prefers_codex_in_codex_env(self):
        env = {"CODEX_THREAD_ID": "thread-id"}
        which_map = {"codex": "/usr/bin/codex", "claude": "/usr/bin/claude"}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(compress.shutil, "which", side_effect=which_map.get):
                self.assertEqual(compress.select_provider(), compress.PROVIDER_CODEX)

    def test_select_provider_prefers_claude_outside_codex_env(self):
        which_map = {"codex": "/usr/bin/codex", "claude": "/usr/bin/claude"}
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(compress.shutil, "which", side_effect=which_map.get):
                self.assertEqual(compress.select_provider(), compress.PROVIDER_CLAUDE)

    def test_select_provider_honors_override(self):
        env = {"CAVEMAN_PROVIDER": "codex"}
        with patch.dict(os.environ, env, clear=True):
            with patch.object(compress.shutil, "which", return_value="/usr/bin/codex"):
                self.assertEqual(compress.select_provider(), compress.PROVIDER_CODEX)


class CallCodexTests(unittest.TestCase):
    def test_call_codex_reads_last_message_file(self):
        seen = {}

        def fake_run(cmd, input, text, capture_output, check):
            self.assertEqual(input, "prompt body")
            self.assertTrue(text)
            self.assertTrue(capture_output)
            self.assertTrue(check)
            output_path = Path(cmd[cmd.index("-o") + 1])
            output_path.write_text("compressed text")
            seen["cmd"] = cmd
            return None

        with patch.dict(os.environ, {}, clear=True):
            with patch.object(compress.subprocess, "run", side_effect=fake_run):
                text = compress.call_codex("prompt body")

        self.assertEqual(text, "compressed text")
        self.assertIn("--ephemeral", seen["cmd"])
        self.assertIn("read-only", seen["cmd"])


if __name__ == "__main__":
    unittest.main()
