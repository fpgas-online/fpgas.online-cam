"""The package version comes from the last commit on main that changed what the package is built from (issue 41).

A merge that changes only docs, tests or CI gets the version that is already published, so build-deb.yml publishes
nothing for it; a merge that changes a packaged file gets a new one. Each test builds a real git history the way main
grows (a vX.Y tag, then pull requests merged with merge commits) and runs the real packaging/deb-version.py on it:

    uv run --no-project --with pytest pytest tests/test_deb_version.py
"""

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "packaging" / "deb-version.py"

# What nfpm.yaml packages today, and what decides how it is built. If nfpm.yaml gains a file, the script picks it up
# from nfpm.yaml; this list is here so that a change to the parsing cannot quietly drop one.
PACKAGED = ["gst-libcam.sh", "gst-libcam-yt.sh", "cam-lens.py", "af/ov5647.json", "cam.service", "postinstall.sh"]
BUILD = ["nfpm.yaml", "packaging/deb-version.py", ".github/workflows/build-deb.yml"]
NOT_PACKAGED = ["docs/camera.md", "README.md", "tests/test_source_select.py", ".github/workflows/ci.yml",
                "CLAUDE.md"]


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def version(repo, *args, check=True):
    done = subprocess.run(["python3", str(SCRIPT), *args], capture_output=True, text=True,
                          env={"DEB_VERSION_REPO": str(repo), "PATH": "/usr/bin:/bin"})
    if check:
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()
    return done


class Main:
    """A repository whose main grows by merge commits, as fpgas.online-cam's does."""

    def __init__(self, path):
        self.path = path
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.email", "test@example.invalid")
        git(path, "config", "user.name", "test")
        git(path, "config", "commit.gpgsign", "false")
        git(path, "config", "tag.gpgsign", "false")
        for name in PACKAGED + BUILD + NOT_PACKAGED:
            self.write(name, "first\n")
        shutil.copy(ROOT / "nfpm.yaml", path / "nfpm.yaml")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "root")
        self.n = 0

    def write(self, name, text):
        (self.path / name).parent.mkdir(parents=True, exist_ok=True)
        (self.path / name).write_text(text)

    def change(self, name, what):
        """nfpm.yaml gains a comment (it must still list what it packages); any other file is rewritten."""
        if name == "nfpm.yaml":
            self.write(name, (self.path / name).read_text() + f"# {what}\n")
        else:
            self.write(name, what + "\n")

    def merge(self, *names):
        """A pull request changing `names`, merged with a merge commit; the merge's id."""
        self.n += 1
        branch = f"pr-{self.n}"
        git(self.path, "checkout", "-q", "-b", branch)
        for name in names:
            self.change(name, f"change {self.n}")
            git(self.path, "add", name)
            git(self.path, "commit", "-q", "-m", f"change {name}")
        git(self.path, "checkout", "-q", "main")
        git(self.path, "merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch)
        return git(self.path, "rev-parse", "HEAD")

    def commit(self, *names):
        """A commit straight on main (no merge); its id."""
        self.n += 1
        for name in names:
            self.change(name, f"direct {self.n}")
            git(self.path, "add", name)
        git(self.path, "commit", "-q", "-m", f"direct {self.n}")
        return git(self.path, "rev-parse", "HEAD")

    def tag(self, name, ref="HEAD"):
        git(self.path, "tag", "-a", name, "-m", name, ref)

    def describe(self, ref):
        """What the old script gave at `ref`: vX.Y-N-g... -> X.Y.postN."""
        m = re.fullmatch(r"v(.+)-(\d+)-g[0-9a-f]+", git(self.path, "describe", "--tags", "--long", "--match",
                                                      "v[0-9]*", ref))
        return m.group(1) if m.group(2) == "0" else f"{m.group(1)}.post{m.group(2)}"


@pytest.fixture
def main(tmp_path):
    repo = Main(tmp_path / "cam")
    repo.tag("v0.0")
    return repo


def test_a_docs_only_merge_gets_the_version_already_published(main):
    packaged = main.merge("gst-libcam.sh")
    before = version(main.path)
    assert before == main.describe(packaged) == "0.0.post2"  # the branch commit and the merge
    main.merge("docs/camera.md")
    assert version(main.path) == before
    assert version(main.path, "--commit") == packaged


def test_a_merge_that_changes_a_packaged_file_gets_a_new_higher_version(main):
    main.merge("gst-libcam.sh")
    main.merge("docs/camera.md")
    before = version(main.path)
    merged = main.merge("cam.service")
    after = version(main.path)
    assert after == main.describe(merged) == "0.0.post6" and after != before
    assert version(main.path, "--commit") == merged


def test_the_version_of_a_packaged_change_is_what_the_old_script_gave_so_it_stays_above_every_published_one(main):
    # the old script versioned HEAD; for a merge that changes a packaged file HEAD is the version's commit, so the
    # new version is the one the old script would have given, above all the HEAD versions published before it
    for names in (["docs/camera.md"], ["README.md"], ["tests/test_source_select.py"]):
        main.merge(*names)
    published_by_old = main.describe("HEAD")
    merged = main.merge("gst-libcam-yt.sh")
    assert version(main.path) == main.describe(merged)
    assert int(version(main.path).rsplit("post", 1)[1]) > int(published_by_old.rsplit("post", 1)[1])


@pytest.mark.parametrize("name", PACKAGED + BUILD)
def test_each_packaged_file_and_each_build_input_gives_a_new_version(main, name):
    main.merge("README.md")
    before = version(main.path)
    merged = main.merge(name)
    assert version(main.path, "--commit") == merged and version(main.path) != before


@pytest.mark.parametrize("name", NOT_PACKAGED)
def test_docs_tests_and_ci_give_no_new_version(main, name):
    packaged = main.merge("cam-lens.py")
    main.merge(name)
    assert version(main.path, "--commit") == packaged


def test_a_file_nfpm_yaml_gains_counts_from_then_on(main):
    # a new packaged file is added in the same change as its nfpm.yaml line; later changes to it give new versions
    nfpm = (main.path / "nfpm.yaml").read_text()
    main.write("nfpm.yaml", nfpm.replace("contents:\n", "contents:\n  - src: new-tool.sh\n"
                                          "    dst: /usr/local/bin/new-tool.sh\n", 1))
    main.write("new-tool.sh", "one\n")
    git(main.path, "add", "nfpm.yaml", "new-tool.sh")
    git(main.path, "commit", "-q", "-m", "package new-tool.sh")
    main.merge("docs/camera.md")
    merged = main.merge("new-tool.sh")
    assert version(main.path, "--commit") == merged


def test_a_commit_straight_on_main_counts_like_a_merge(main):
    main.merge("docs/camera.md")
    direct = main.commit("af/ov5647.json")
    main.commit("README.md")
    assert version(main.path, "--commit") == direct
    assert version(main.path) == main.describe(direct)


def test_a_change_made_on_a_branch_counts_at_its_merge_not_at_the_branch_commit(main):
    # only main's first-parent line is versioned: the merge, which is what CI tested and build-deb builds
    merged = main.merge("gst-libcam.sh", "docs/camera.md")
    assert version(main.path, "--commit") == merged
    assert git(main.path, "rev-list", "--first-parent", "HEAD").splitlines()[0] == merged


def test_the_series_is_the_tag_of_the_versions_commit(main):
    packaged = main.merge("gst-libcam.sh")
    main.merge("docs/camera.md")
    main.tag("v0.1")  # a new series cut on a docs-only commit: nothing to publish to it yet
    assert version(main.path) == main.describe(packaged)
    assert version(main.path, "--series") == "v0.0"
    merged = main.merge("cam.service")
    assert version(main.path) == "0.1.post2" == main.describe(merged)
    assert version(main.path, "--series") == "v0.1"


def test_at_a_tag_on_a_packaged_change_the_version_is_the_series(main):
    main.merge("gst-libcam.sh")
    main.tag("v0.1")
    assert version(main.path) == "0.1" and version(main.path, "--series") == "v0.1"


def test_explain_says_which_commit_and_why(main):
    packaged = main.merge("gst-libcam.sh")
    main.merge("docs/camera.md")
    explained = version(main.path, "--explain")
    assert f"commit {packaged}" in explained
    assert "version 0.0.post2" in explained and "series v0.0" in explained
    assert "gst-libcam.sh" in explained and "nfpm.yaml" in explained


def test_the_inputs_are_what_the_real_nfpm_yaml_packages_and_each_exists():
    listed = version(ROOT, "--inputs").splitlines()
    assert sorted(listed) == sorted(PACKAGED + BUILD)
    for name in listed:
        assert (ROOT / name).exists(), name


def test_a_shallow_clone_is_refused(main, tmp_path):
    main.merge("gst-libcam.sh")
    main.merge("docs/camera.md")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{main.path}", str(shallow)], check=True)
    done = version(shallow, check=False)
    assert done.returncode != 0 and "shallow" in done.stderr


def test_with_no_series_tag_it_is_an_error_not_a_guess(tmp_path):
    repo = Main(tmp_path / "untagged")
    repo.merge("gst-libcam.sh")
    done = version(repo.path, check=False)
    assert done.returncode != 0 and "vX.Y" in done.stderr


def test_an_nfpm_yaml_that_lists_no_file_is_an_error_not_a_guess(main):
    main.write("nfpm.yaml", "name: fpgas-online-cam\n")
    git(main.path, "commit", "-q", "-am", "nfpm.yaml without contents")
    done = version(main.path, check=False)
    assert done.returncode != 0 and "lists no packaged file" in done.stderr


# Review of PR 42: nfpm.yaml is read as YAML (PyYAML), and walked: every file it names is an input, whatever YAML form
# names it. What the reader does not know (overrides:, a packager section, an unknown script key or entry type, a path
# it cannot follow) is an error, never a file quietly left out of the inputs (a later change to it would publish
# nothing).

NFPM_HEAD = "name: fpgas-online-cam\narch: all\nversion: \"${VERSION}\"\ndescription: \"Camera config: lens, src: files\"\n"
A = "contents:\n  - src: a.sh\n    dst: /a\n"


# The files the nfpm.yaml variants below name: each input must be a file git has.
NAMED = ["a.sh", "b.sh", "c.sh", "d.sh", "e.sh", "f.sh", "g.sh", "h.sh", "i.sh", "j k.sh", "l.sh", "m/one", "m/two",
         "post.sh", "pre.sh", "changelog.yml", "x.sh", "tool.sh", "more.sh"]


def inputs_of(main, nfpm):
    for name in NAMED:
        main.write(name, name + "\n")
    main.write("nfpm.yaml", NFPM_HEAD + nfpm)
    git(main.path, "add", "-A")
    git(main.path, "commit", "-q", "-m", "nfpm.yaml")
    return version(main.path, "--inputs", check=False)


@pytest.mark.parametrize("nfpm, taken", [
    ("contents:\n  - src: a.sh # the tool\n    dst: /usr/local/bin/a\n", "a.sh"),
    ("contents:\n  - dst: /usr/local/bin/b\n    src: b.sh\n    file_info:\n      mode: 0755\n", "b.sh"),
    ("contents:\n  - src: 'c.sh'\n    dst: /c\n", "c.sh"),
    ("contents:\n  - {src: d.sh, dst: /d}\n", "d.sh"),
    ("contents:\n  - src: >-\n      e.sh\n    dst: /e\n", "e.sh"),
    ("contents:\n  - \"src\": f.sh\n    dst: /f\n", "f.sh"),
    ("contents:\n  - src : g.sh\n    dst: /g\n", "g.sh"),
    ("contents:\n  - src: &t h.sh\n    dst: /h\n  - src: *t\n    dst: /h2\n", "h.sh"),
    ("contents:\n- src: i.sh\n  dst: /i\n", "i.sh"),
    ("contents:\n  - src: \"j k.sh\"\n    dst: /j\n", "j k.sh"),
    ("contents:\n  - src: l.sh\n    dst: /l\n    type: config\n", "l.sh"),
    ("contents:\n  - src: a.sh\n    dst: /a\n  - src: m\n    dst: /m\n    type: tree\n", "m"),
    (A + "scripts:\n  postinstall: post.sh  # after\n", "post.sh"),
    (A + "scripts:\n    preremove: pre.sh\n", "pre.sh"),
    (A + "changelog: changelog.yml\n", "changelog.yml"),
])
def test_every_yaml_form_that_names_a_file_is_read(main, nfpm, taken):
    done = inputs_of(main, nfpm)
    assert done.returncode == 0, done.stderr
    assert taken in done.stdout.splitlines()


def test_a_symlinks_target_is_not_an_input(main):
    done = inputs_of(main, A + "  - src: /usr/local/bin/a\n    dst: /usr/bin/a\n    type: symlink\n")
    assert done.returncode == 0, done.stderr
    assert "/usr/local/bin/a" not in done.stdout.splitlines() and "a.sh" in done.stdout.splitlines()


@pytest.mark.parametrize("nfpm, why", [
    (A + "overrides:\n  deb:\n    scripts:\n      postinstall: deb-post.sh\n", "overrides"),
    (A + "deb:\n  scripts:\n    templates: templates\n", "deb"),
    (A + "deb:\n  signature:\n    key_file: key.gpg\n", "deb"),
    (A + "scripts:\n  postupgrade: up.sh\n", "postupgrade"),
    (A + "scripts:\n  postinstall: [a.sh]\n", "postinstall"),
    (A + "  - src: x.sh\n    dst: /x\n    type: whatever\n", "whatever"),
    (A + "  - src: ${TOOL}\n    dst: /x\n", "${TOOL}"),
    (A + "  - src: /etc/x.conf\n    dst: /etc/x.conf\n", "/etc/x.conf"),
    (A + "  - src: ../x.sh\n    dst: /x\n", "../x.sh"),
    (A + "  - dst: /x\n", "no src"),
    (A + "  - src: [x.sh]\n    dst: /x\n", "src"),
    ("contents: a.sh\n", "not a list"),
    (A + "  - src: \"{tool,more}.sh\"\n    dst: /t\n", "{tool,more}.sh"),
    (A + "  - src: $TOOL\n    dst: /t\n", "$TOOL"),
    (A + "  - src: |\n      tool.sh\n    dst: /t\n", "tool.sh"),
    (A + "  - src: gone.sh\n    dst: /g\n", "gone.sh"),
    (A + "srpm:\n  scripts:\n    pre: x.sh\n", "srpm"),
    (A + "foo: bar\n", "foo"),
    ("contents:\n  - src: a.sh\n  dst: [\n", "YAML"),
])
def test_what_the_reader_does_not_know_is_an_error_not_a_file_left_out(main, nfpm, why):
    done = inputs_of(main, nfpm)
    assert done.returncode != 0, done.stdout
    assert why in done.stderr and "nfpm.yaml" in done.stderr


def test_an_annotated_tag_that_is_not_vx_y_is_not_a_series(main):
    packaged = main.merge("gst-libcam.sh")
    main.tag("v1-rc", packaged)  # not two-component: the repo's ruleset refuses it, and the version ignores it
    assert version(main.path, "--series") == "v0.0" and version(main.path) == "0.0.post2"


def test_without_pyyaml_it_says_what_to_install(main):
    # python3 -S leaves out the site packages, where python3-yaml lives
    done = subprocess.run(["python3", "-S", str(SCRIPT), "--inputs"], capture_output=True, text=True,
                          env={"DEB_VERSION_REPO": str(main.path), "PATH": "/usr/bin:/bin"})
    assert done.returncode != 0 and "python3-yaml" in done.stderr


def test_a_glob_that_matches_files_is_taken(main):
    done = inputs_of(main, "contents:\n  - src: \"[a-c].sh\"\n    dst: /usr/local/bin/\n")
    assert done.returncode == 0, done.stderr
    assert "[a-c].sh" in done.stdout.splitlines()


def test_every_top_level_key_of_the_real_nfpm_yaml_is_known():
    assert version(ROOT, "--inputs", check=False).returncode == 0


def test_a_double_star_glob_counts_a_file_at_the_top_of_its_folder(main):
    # nfpm reads **/ as zero or more folders; git's plain pathspec reads it as one or more (review of PR 42, round 4)
    main.write("af/x.json", "x\n")
    main.write("af/sub/y.json", "y\n")
    done = inputs_of(main, A + "  - src: \"af/**/*.json\"\n    dst: /usr/share/af/\n")
    assert done.returncode == 0, done.stderr
    main.commit("af/sub/y.json")
    top = main.commit("af/x.json")
    assert version(main.path, "--commit") == top


def test_an_unread_section_says_so_and_how_to_go_on(main):
    done = inputs_of(main, A + "rpm:\n  group: x\n")
    assert done.returncode != 0
    assert "rpm: is not read by packaging/deb-version.py" in done.stderr and "Teach the reader first" in done.stderr
