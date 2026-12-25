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

# nfpm.yaml is read as YAML (PyYAML; Debian's python3-yaml) and walked: every file it names is an input, whatever YAML
# form names it. What this reader does not know is an error, never a file quietly left out of the inputs (a later change
# to it would then publish nothing): overrides:, a packager section (deb:, rpm:, ...: scripts, templates and signing
# keys live there), a script key or a contents type it does not know, and a path it cannot follow in git.
SCRIPT_KEYS = ("preinstall", "postinstall", "preremove", "postremove")
TYPES_WITH_FILE = (None, "", "config", "config|noreplace", "doc", "license", "readme", "tree")
TYPES_WITHOUT_FILE = ("symlink", "dir", "ghost")  # a symlink's src is its target on the Pi, not a file here
UNREAD = ("overrides", "deb", "rpm", "apk", "archlinux", "ipk")
# Top-level keys that name no file. Any key that is neither one of these, one read below (contents, scripts,
# changelog) nor in UNREAD is an error: a key a newer nfpm adds might name a file.
PLAIN_KEYS = ("name", "arch", "platform", "version", "version_schema", "version_metadata", "epoch", "prerelease",
              "release", "section", "priority", "maintainer", "description", "vendor", "homepage", "license",
              "replaces", "provides", "depends", "recommends", "suggests", "conflicts", "umask", "mtime")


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


def _path(where: str, value) -> str:
    """A path nfpm.yaml names, as git can follow it: a string, relative, inside the repository, no ${VAR}."""
    if not isinstance(value, str) or not value.strip():
        raise VersionError(f"{where} is {value!r}, not a path")
    if "${" in value or value.startswith("/") or ".." in Path(value).parts:
        raise VersionError(f"{where} is {value!r}: packaging/deb-version.py follows only a path inside the "
                           "repository, with no ${VAR}")
    return value.removeprefix("./")


def inputs() -> list[str]:
    """The paths whose change makes a new version: what nfpm.yaml packages, and BUILD_INPUTS."""
    nfpm = REPO / "nfpm.yaml"
    try:
        import yaml
    except ImportError:
        raise VersionError("PyYAML is not installed: packaging/deb-version.py reads nfpm.yaml with it "
                           "(apt-get install python3-yaml)") from None
    try:
        data = yaml.safe_load(nfpm.read_text())
    except OSError as exc:
        raise VersionError(f"cannot read {nfpm}: {exc}") from None
    except yaml.YAMLError as exc:
        raise VersionError(f"{nfpm} is not valid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise VersionError(f"{nfpm} is not a YAML mapping")
    for key in data:
        if key in UNREAD:
            raise VersionError(f"{nfpm}: {key}: is not read by packaging/deb-version.py; the files it names would "
                               "not make a new version. Teach the reader first.")
        if key not in PLAIN_KEYS + ("contents", "scripts", "changelog"):
            raise VersionError(f"{nfpm}: {key}: is a key packaging/deb-version.py does not know; it might name a "
                               "file. Teach the reader first.")
    found = []
    contents = data.get("contents", [])
    if not isinstance(contents, list):
        raise VersionError(f"{nfpm}: contents is {type(contents).__name__}, not a list")
    for n, item in enumerate(contents, 1):
        where = f"{nfpm}: contents item {n}"
        if not isinstance(item, dict):
            raise VersionError(f"{where} is {item!r}, not a mapping")
        kind = item.get("type")
        if kind in TYPES_WITHOUT_FILE:
            continue
        if kind not in TYPES_WITH_FILE:
            raise VersionError(f"{where} has type {kind!r}, which packaging/deb-version.py does not know")
        if "src" not in item:
            raise VersionError(f"{where} has no src")
        found.append(_path(f"{where} src", item["src"]))
    scripts = data.get("scripts", {})
    if not isinstance(scripts, dict):
        raise VersionError(f"{nfpm}: scripts is {type(scripts).__name__}, not a mapping")
    for key, value in scripts.items():
        if key not in SCRIPT_KEYS:
            raise VersionError(f"{nfpm}: scripts: {key} is not a script key packaging/deb-version.py knows "
                               f"({', '.join(SCRIPT_KEYS)})")
        found.append(_path(f"{nfpm}: scripts: {key}", value))
    if "changelog" in data:
        found.append(_path(f"{nfpm}: changelog", data["changelog"]))
    if not found:
        raise VersionError(f"{nfpm} lists no packaged file (no contents src): the inputs cannot be told")
    for path in found:
        # With :(glob), git matches *, ?, [..] and **/ as nfpm does (** is zero or more folders), but not {a,b},
        # $VAR or a stray newline: a path git finds no file for would never make a new version.
        if not _git("ls-files", "--", _pathspec(path)):
            raise VersionError(f"{nfpm} names {path!r}, which matches no file git has: packaging/deb-version.py "
                               "could not see a change to it.")
    return sorted(set(found) | set(BUILD_INPUTS))


def _pathspec(path: str) -> str:
    """`path` as git should match it: globs as nfpm reads them (git's plain pathspec reads **/ as one or more
    folders, nfpm as zero or more)."""
    return ":(glob)" + path


def version_commit() -> str:
    """The last first-parent commit of HEAD that changed an input."""
    if _git("rev-parse", "--is-shallow-repository") == "true":
        raise VersionError(
            "this is a shallow git clone (e.g. `git clone --depth 1`, or a CI checkout without full "
            "history). The version needs the full history (the commit that last changed a packaged file, "
            "and `git describe` of it); in a shallow clone it could look like a downgrade. Fix: use a full "
            "clone (`git fetch --unshallow`), or set `fetch-depth: 0` on the checkout step."
        )
    commit = _git("log", "-1", "--first-parent", "--format=%H", "HEAD", "--", *map(_pathspec, inputs()))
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
