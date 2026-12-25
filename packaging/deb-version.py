#!/usr/bin/env python3
"""Derive the Debian package version from the last commit that changed what the package is built from.

The version commit is the last commit on the first-parent line of HEAD (main's merges, and any commit made
straight on main) that changed an input: a file nfpm.yaml packages (its ``src:`` lines and its scripts), or
nfpm.yaml itself, this script, or build-deb.yml. A merge that changes only docs, tests or CI therefore keeps
the version already published, and build-deb.yml publishes nothing for it (issue 41). A merge that changes an
input is its own version commit, and gets the version the HEAD-based scheme always gave it, so versions only
ever go up.

The version is ``git describe`` of the version commit. Series tags are two-component, ``vX.Y`` (``v0.0`` is the
root commit); this matches the repo's tag ruleset. At the tag the version is ``X.Y``; N commits later it is
``X.Y.postN``. These are valid Debian versions verbatim, and match the ``hatch-vcs`` post-release scheme used
elsewhere in the fpgas.online rolling-release projects. The series (the release the package is published to)
is that tag. With no tag, or in a shallow clone, it fails rather than guess.

fpgas-online/fpgas.online-test-designs versions its Acorn LitePCIe driver packages the same way
(packaging/acorn-litepcie/build_debs.py, VERSION_INPUTS).

Usage:
    python3 packaging/deb-version.py            # the version
    python3 packaging/deb-version.py --series   # the vX.Y tag it belongs to
    python3 packaging/deb-version.py --commit   # the version commit
    python3 packaging/deb-version.py --inputs   # the paths that make a new version
    python3 packaging/deb-version.py --explain  # all of it, for a CI log
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

# REPO normally points at this script's own checkout, but can be overridden
# (e.g. by tests) to point ``git`` at an arbitrary repo instead.
_DEFAULT_REPO = Path(__file__).resolve().parent.parent
_REPO_OVERRIDE = os.environ.get("DEB_VERSION_REPO")
REPO = Path(_REPO_OVERRIDE) if _REPO_OVERRIDE else _DEFAULT_REPO

# What decides how the package is built, besides the files it packages.
BUILD_INPUTS = ("nfpm.yaml", "packaging/deb-version.py", ".github/workflows/build-deb.yml")

# nfpm.yaml is read line by line, strictly: a form this reader does not know is an error, never a file quietly
# left out of the inputs (a later change to it would then publish nothing). It reads `src: <path>` in a `contents:`
# item (first key or not), `<script>: <path>` directly under the top-level `scripts:`, and the top-level
# `changelog: <path>`; a path is one word, quoted or not, and a trailing `# comment` is allowed.
_PATH = r"""(?:'([^'\s]+)'|"([^"\s]+)"|([^\s'"#{}\[\],]+))"""
_SRC = re.compile(r"^\s+(?:-\s+)?src:\s*" + _PATH + r"\s*$")
_SCRIPT_KEYS = ("preinstall", "postinstall", "preremove", "postremove")
_SCRIPT = re.compile(r"^  (" + "|".join(_SCRIPT_KEYS) + r"):\s*" + _PATH + r"\s*$")
_CHANGELOG = re.compile(r"^changelog:\s*" + _PATH + r"\s*$")
# Keys that name a file nfpm reads, anywhere: each such line must be one the reader took.
_FILE_KEY = re.compile(r"(?:^|[\s{,-])(src|preinstall|postinstall|preremove|postremove|postupgrade|preupgrade|"
                       r"pretrans|posttrans|templates|config|rules|changelog):(?:\s|$)")


def _uncomment(line: str) -> str:
    return re.sub(r"(^|\s)#.*$", "", line).rstrip()


def _path(m: re.Match) -> str:
    return next(g for g in m.groups()[-3:] if g)


class VersionError(Exception):
    pass


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(REPO), *args],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except FileNotFoundError:
        raise VersionError(
            "'git' executable not found on PATH; packaging/deb-version.py cannot derive a package "
            "version without it."
        ) from None
    except subprocess.CalledProcessError as exc:
        raise VersionError(f"git {' '.join(args)}: {exc.stderr.strip()}") from None


def inputs() -> list[str]:
    """The paths whose change makes a new version: what nfpm.yaml packages, and BUILD_INPUTS."""
    nfpm = REPO / "nfpm.yaml"
    try:
        lines = nfpm.read_text().splitlines()
    except OSError as exc:
        raise VersionError(f"cannot read {nfpm}: {exc}") from None
    found, section = [], None
    for number, raw in enumerate(lines, 1):
        line = _uncomment(raw)
        if not line.strip():
            continue
        if not line[0].isspace():
            section = line.split(":", 1)[0].strip()
            if section == "overrides":
                raise VersionError(f"{nfpm}:{number}: overrides: is not read by packaging/deb-version.py; the files "
                                   "it names would not make a new version. Teach the reader first.")
        if section == "contents" and (m := _SRC.match(line)):
            found.append(_path(m))
        elif section == "scripts" and (m := _SCRIPT.match(line)):
            found.append(_path(m))
        elif m := _CHANGELOG.match(line):
            found.append(_path(m))
        elif key := _FILE_KEY.search(line):
            raise VersionError(f"{nfpm}:{number}: {raw.strip()!r} names a file ({key.group(1)}:) in a form "
                               "packaging/deb-version.py does not read; it would be left out of the inputs, and a "
                               "later change to it would publish nothing. Write it as the reader takes it, or teach "
                               "the reader.")
    if not found:
        raise VersionError(f"{nfpm} lists no packaged file (no `- src:` line): the inputs cannot be told")
    return sorted(set(found) | set(BUILD_INPUTS))


def version_commit() -> str:
    """The last first-parent commit of HEAD that changed an input."""
    if _git("rev-parse", "--is-shallow-repository") == "true":
        raise VersionError(
            "this is a shallow git clone (e.g. `git clone --depth 1`, or a CI checkout without full "
            "history). The version needs the full history (the commit that last changed a packaged file, "
            "and `git describe` of it); in a shallow clone it could look like a downgrade. Fix: use a full "
            "clone (`git fetch --unshallow`), or set `fetch-depth: 0` on the checkout step."
        )
    commit = _git("log", "-1", "--first-parent", "--format=%H", "HEAD", "--", *inputs())
    if not commit:
        raise VersionError(f"no commit on HEAD's first-parent line changes any of {', '.join(inputs())}")
    return commit


def describe(commit: str) -> tuple[str, str]:
    """(series tag, version) of `commit`: vX.Y and X.Y or X.Y.postN."""
    try:
        out = _git("describe", "--tags", "--long", "--match", "v[0-9]*.[0-9]*", commit)
    except VersionError as exc:
        raise VersionError(f"no vX.Y series tag is reachable from {commit[:12]} (were the tags fetched?): "
                           f"{exc}") from None
    m = re.fullmatch(r"(v(\d+\.\d+))-(\d+)-g[0-9a-f]+", out)
    if not m:
        raise VersionError(f"unexpected git describe output {out!r}")
    tag, base, n = m.group(1), m.group(2), int(m.group(3))
    return tag, (base if n == 0 else f"{base}.post{n}")


def version() -> str:
    return describe(version_commit())[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    what = parser.add_mutually_exclusive_group()
    for flag in ("--series", "--commit", "--inputs", "--explain"):
        what.add_argument(flag, action="store_true")
    args = parser.parse_args()
    try:
        if args.inputs:
            print("\n".join(inputs()))
            return
        commit = version_commit()
        tag, ver = describe(commit)
    except VersionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    if args.series:
        print(tag)
    elif args.commit:
        print(commit)
    elif args.explain:
        head = _git("rev-parse", "HEAD")
        print(f"HEAD {head}")
        print(f"commit {commit} ({'HEAD itself' if commit == head else 'HEAD changed no input since it'})")
        print(f"version {ver}")
        print(f"series {tag}")
        print(f"inputs {' '.join(inputs())}")
    else:
        print(ver)


if __name__ == "__main__":
    main()
