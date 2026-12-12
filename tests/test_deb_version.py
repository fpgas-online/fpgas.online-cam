"""packaging/deb-version.py: a version from the history, or a failed build."""

import os
import pathlib
import subprocess
import sys

SCRIPT = pathlib.Path(__file__).parent.parent / "packaging" / "deb-version.py"


def version(repo):
    return subprocess.run([sys.executable, str(SCRIPT)], env={**os.environ, "DEB_VERSION_REPO": str(repo)},
                          capture_output=True, text=True)


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def test_the_version_counts_the_commits_and_a_tag_starts_anew(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "one")
    assert version(tmp_path).stdout == "0.0.post1\n"
    git(tmp_path, "tag", "v0.1")
    assert version(tmp_path).stdout == "0.1\n"
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "two")
    assert version(tmp_path).stdout == "0.1.post1\n"


def test_without_a_history_the_build_fails(tmp_path, monkeypatch):
    """It printed 0.0, which apt never installs over a published version, with exit status 0."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    done = version(tmp_path)
    assert done.returncode == 1 and done.stdout == "" and "cannot count the commits" in done.stderr
