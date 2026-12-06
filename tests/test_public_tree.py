from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_public_tree


class PublicTreeTests(unittest.TestCase):
    def test_sensitive_patterns_catch_private_paths_and_tokens(self) -> None:
        samples = [
            "C:\\Us" + "ers\\alice\\secret.txt",
            "D:\\Des" + "ktop\\private",
            "gh" + "p_" + "a" * 36,
            "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
        ]
        for sample in samples:
            self.assertTrue(
                any(re.search(p, sample) for p in check_public_tree.SENSITIVE_PATTERNS),
                f"Expected pattern to match: {sample}",
            )

    def test_repo_tree_has_no_privacy_violations(self) -> None:
        self.assertEqual(check_public_tree.check_tree(ROOT), [])


if __name__ == "__main__":
    unittest.main()
