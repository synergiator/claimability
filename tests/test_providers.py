import hashlib
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from claimability.providers import GitSource, _valid_checkout

URL = "https://github.com/o/r"


def _target(root):
    return os.path.join(root, hashlib.sha256(URL.encode()).hexdigest()[:20])


class GitSourceTests(unittest.TestCase):
    def test_fresh_clone_uses_temp_sibling_then_replaces(self):
        with tempfile.TemporaryDirectory() as root:
            target = _target(root)

            def fake_run(cmd, **kwargs):
                tmp = cmd[-1]
                os.makedirs(os.path.join(tmp, ".git"))
                os.makedirs(os.path.join(tmp, "file"))
                return mock.Mock(returncode=0)

            with mock.patch("claimability.providers.subprocess.run", side_effect=fake_run):
                path = GitSource(root).acquire(URL)
            self.assertEqual(str(path), os.path.realpath(target))
            self.assertTrue(os.path.isdir(os.path.join(target, "file")))
            self.assertEqual(
                [p for p in os.listdir(root) if ".tmp-" in p], []
            )

    def test_partial_checkout_is_removed_and_recloned(self):
        with tempfile.TemporaryDirectory() as root:
            target = _target(root)
            os.makedirs(os.path.join(target, ".git"))
            os.makedirs(os.path.join(target, "stale"))
            with open(os.path.join(target, ".git", "shallow.lock"), "w") as fh:
                fh.write("lock")
            self.assertFalse(_valid_checkout(__import__("pathlib").Path(target)))

            def fake_run(cmd, **kwargs):
                if cmd[:2] == ["git", "clone"]:
                    tmp = cmd[-1]
                    os.makedirs(os.path.join(tmp, ".git"))
                    os.makedirs(os.path.join(tmp, "fresh"))
                    return mock.Mock(returncode=0)
                # git rev-parse for the stale partial checkout: no HEAD
                return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")

            with mock.patch("claimability.providers.subprocess.run", side_effect=fake_run):
                GitSource(root).acquire(URL)
            self.assertTrue(os.path.isdir(os.path.join(target, "fresh")))
            self.assertFalse(os.path.exists(os.path.join(target, "stale")))

    def test_failed_clone_cleans_temp_and_leaves_no_target(self):
        with tempfile.TemporaryDirectory() as root:
            target = _target(root)

            def fake_run(cmd, **kwargs):
                os.makedirs(cmd[-1])
                raise RuntimeError("clone failed")

            with mock.patch("claimability.providers.subprocess.run", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    GitSource(root).acquire(URL)
            self.assertFalse(os.path.exists(target))
            self.assertEqual(
                [p for p in os.listdir(root) if ".tmp-" in p], []
            )

    def test_stale_temp_siblings_are_cleaned(self):
        with tempfile.TemporaryDirectory() as root:
            target = _target(root)
            stale = target + ".tmp-999999"
            os.makedirs(stale)

            def fake_run(cmd, **kwargs):
                tmp = cmd[-1]
                os.makedirs(os.path.join(tmp, ".git"))
                return mock.Mock(returncode=0)

            with mock.patch("claimability.providers.subprocess.run", side_effect=fake_run):
                GitSource(root).acquire(URL)
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.isdir(target))


if __name__ == "__main__":
    unittest.main()
