"""The tracked tree carries no personal paths or secret-like strings.

``scripts/privacy_check.py`` does the scan; this runs it in the unit
suite so CI fails on a fixture copied from a real machine or a pasted
key. Private names (people, companies, hosts) go in an untracked file
named by ``$OVERCODE_PRIVACY_DENYLIST``, never in the repo.
"""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("privacy_check", ROOT / "scripts" / "privacy_check.py")
privacy_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(privacy_check)


def kinds(text, extra=()):
    return [kind for _, kind in privacy_check.scan_text(text, extra)]


class TestScanText:
    def test_placeholder_homes_pass(self):
        text = ("/home/user/proj /Users/dev/code -Users-user-Code-app "
                "%2FUsers%2Fuser%2F.claude\nuser@laptop proj % ls\n")
        assert kinds(text) == []

    def test_real_looking_homes_are_caught(self):
        text = ("cd /Users/jdoe/Code/app\n-Users-jdoe-Code-app\n"
                "%2FUsers%2Fjdoe%2Fx\njdoe@workbox proj % grok\n")
        assert kinds(text) == ["home path", "encoded home path",
                               "percent-encoded home path", "shell prompt"]

    def test_secret_shapes_are_caught(self):
        # Built at run time so this file never holds a key-shaped literal.
        fake = {
            "AWS access key": "AKIA" + "Q" * 16,
            "GitHub token": "ghp_" + "a1" * 18,
            "Anthropic key": "sk-ant-" + "x" * 40,
            "private key": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        }
        for kind, value in fake.items():
            assert kind in kinds(f"token = {value}\n"), kind

    def test_placeholders_are_not_secrets(self):
        assert kinds('export ANTHROPIC_API_KEY="sk-ant-..."\napi_key: "secret"\n') == []

    def test_denylist_terms(self, tmp_path, monkeypatch):
        deny = tmp_path / "deny.txt"
        deny.write_text("# private names\nacme-internal\n")
        monkeypatch.setenv("OVERCODE_PRIVACY_DENYLIST", str(deny))
        extra = privacy_check.extra_patterns()
        assert kinds("see https://ACME-internal.example/x\n", extra) == ["denylisted term"]


@pytest.mark.skipif(not (ROOT / ".git").exists() or shutil.which("git") is None,
                    reason="needs a git checkout")
def test_tracked_tree_is_clean():
    try:
        problems = privacy_check.scan(ROOT)
    except subprocess.CalledProcessError:
        pytest.skip("git ls-files failed")
    assert problems == [], "\n".join(problems)
