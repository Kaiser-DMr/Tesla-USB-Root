#!/usr/bin/env python3
"""许可证文件测试：MIT + NO CLAUDE（MITNC-1.0）。"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LicenseTests(unittest.TestCase):
    def test_license_file_is_mitnc_1_0(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("MIT + NO CLAUDE License (MITNC-1.0)"))
        self.assertIn("SPDX-License-Identifier: LicenseRef-MITNC-1.0", text)
        self.assertIn("Copyright (c) 2026 Kaiser-DMr", text)
        self.assertNotIn("The Shop", text)
        for needle in (
            "Permission is hereby granted, free of charge",
            "NO CLAUDE EXCLUSION AND RESERVATION OF RIGHTS",
            "Anthropic, PBC",
            "Claude, Claude Code, ClaudeBot",
            "WITHOUT WARRANTY OF ANY KIND",
        ):
            self.assertIn(needle, text)

    def test_readme_references_license(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("MIT + NO CLAUDE", readme)
        self.assertIn("MITNC-1.0", readme)
        self.assertIn("](LICENSE)", readme)


if __name__ == "__main__":
    unittest.main()
