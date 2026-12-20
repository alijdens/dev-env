"""`FakeVcs` held to what `GitVcs` does (adr: 2026-12-17-ports-and-dst-for-sdd-testing): each test runs the same steps and
assertions against real git and against the fake, on every run, whichever backend the run selects for the other tests.
"""
import os
import shutil

import pytest

from sdd.errors import Error
from sdd.ports import VcsError


@pytest.fixture(params=["git", "fake"])
def b(request, make_backend):
    return make_backend(request.param)


def at(b, name):
    return os.path.join(b.root, name)


def commit(vcs, files, message="change"):
    for name, text in files.items():
        vcs.write_file(name, text)
    vcs.commit_all(message, ".")
    return vcs.rev_parse("HEAD")


def branch(vcs, name, start, files):
    """A branch `name` from `start` with one commit writing `files`, left checked out."""
    vcs.switch_create(name, start)
    return commit(vcs, files, name)


# --- files ---------------------------------------------------------------------------------


def test_worktree_files(b):
    vcs, _, _ = b()
    vcs.write_file("d/a.txt", "a\r\nb\n")
    vcs.make_dir("d/e/empty")
    vcs.write_file("d/e/b.txt", "b")
    assert vcs.read_file("d/a.txt") == "a\nb\n"
    assert vcs.is_dir("d") and not vcs.is_file("d") and vcs.is_file("d/a.txt") and vcs.exists("d/e/empty")
    assert vcs.list_files("d/", "missing", "d/a.txt") == ["d/a.txt", "d/e/b.txt", "d/a.txt"]
    vcs.move_file("d/a.txt", "m/a.txt")
    assert not vcs.exists("d/a.txt") and vcs.read_file("m/a.txt") == "a\nb\n"
    vcs.move_file("d/e", "moved")
    assert vcs.list_files("moved") == ["moved/b.txt"] and vcs.is_dir("moved/empty")
    for wrong, error in ((lambda: vcs.read_file("nope"), FileNotFoundError), (lambda: vcs.move_file("nope", "x"), FileNotFoundError),
                         (lambda: vcs.remove_file("nope"), FileNotFoundError), (lambda: vcs.remove_file("m"), IsADirectoryError),
                         (lambda: vcs.make_dir("m/a.txt"), FileExistsError), (lambda: vcs.copy_file("nope", "x"), FileNotFoundError)):
        with pytest.raises(error):
            wrong()
    vcs.remove_file("m/a.txt")
    assert not vcs.exists("m/a.txt") and vcs.is_dir("m")
    b.symlink(vcs, "gone", "link")
    assert vcs.lexists("link") and not vcs.exists("link")

    b.write_bytes(vcs, "raw/latin1", b"Caf\xe9\r\n")
    b.write_bytes(vcs, "raw/.h/x", b"")
    b.write_bytes(vcs, "raw/.dotfile", b"")
    assert vcs.read_bytes("raw/latin1") == b"Caf\xe9\r\n" and vcs.file_size("raw/latin1") == 6
    assert vcs.list_files("raw") == ["raw/.dotfile", "raw/latin1", "raw/.h/x"]
    assert vcs.list_files("raw", hidden=False) == ["raw/.dotfile", "raw/latin1"]
    assert vcs.list_files("raw/.h", hidden=False) == ["raw/.h/x"]
    for wrong in (vcs.read_bytes, vcs.file_size):
        with pytest.raises(FileNotFoundError):
            wrong("link")


def test_copy_keeps_the_mode(b):
    vcs, _, _ = b()
    b.write_bytes(vcs, "run.sh", b"#!/bin/sh\n", executable=True)
    b.write_bytes(vcs, "plain.sh", b"#!/bin/sh\n")
    vcs.commit_all("scripts", ".")
    vcs.copy_file("run.sh", "plain.sh")
    vcs.copy_file("run.sh", "new/copy.sh")
    assert vcs.status_porcelain() == " M plain.sh\n?? new/\n"


def test_files_at_a_revision(b):
    vcs, _, _ = b({"docs/a.md": "A\r\n", "docs/sub/b.md": "B\n", "top.md": "T\n"})
    first = vcs.rev_parse("HEAD")
    commit(vcs, {"docs/a.md": "changed\n"})
    docs = vcs.for_path("docs")
    assert docs.read_file("docs/a.md", rev=first) == "A\n"  # next to a rev, from the top
    assert docs.list_files(rev=first) == ["a.md", "sub/b.md"]  # from the directory
    assert vcs.list_files("docs/", rev="HEAD") == ["docs/a.md", "docs/sub/b.md"]
    assert vcs.list_files("nope", rev="HEAD") == []
    assert vcs.batch_read_blobs(first, ["docs/a.md", "missing.md", "top.md"]) == {"docs/a.md": "A\n", "top.md": "T\n"}
    assert vcs.batch_read_blobs(first, []) == {}
    with pytest.raises(FileNotFoundError):
        vcs.read_file("missing.md", rev="HEAD")
    with pytest.raises(VcsError):
        vcs.list_files(rev="nope")


def test_batch_read_blobs_reads_lines_as_files_are_read(b):
    vcs, _, _ = b({"empty.md": ""})
    b.write_bytes(vcs, "crlf.md", "Café\r\nb\r\n".encode())
    vcs.commit_all("crlf", ".")
    assert vcs.batch_read_blobs("HEAD", ["crlf.md", "empty.md"]) == {"crlf.md": vcs.read_file("crlf.md"), "empty.md": ""}
    assert vcs.read_file("crlf.md") == vcs.read_file("crlf.md", rev="HEAD") == "Café\nb\n"


# --- the repo ------------------------------------------------------------------------------


def test_the_repo_its_worktrees_and_their_git_paths(b):
    vcs, host, _ = b()
    top = at(b, "repo")
    vcs.make_dir("sub")
    assert vcs.toplevel() == top == vcs.for_path("sub").toplevel()
    common = vcs.git_common_dir()
    assert common == os.path.join(top, ".git") and vcs.exists(".git")
    vcs.worktree_add(at(b, "wt"), "HEAD")
    wt = vcs.for_path(at(b, "wt"))
    assert wt.toplevel() == at(b, "wt") and wt.git_common_dir() == common and wt.exists(".git")
    assert vcs.git_path("sdd-claims/x") == os.path.join(common, "sdd-claims/x")
    assert wt.git_path("sdd-claims/x") == os.path.join(common, "worktrees/wt/sdd-claims/x")
    assert wt.git_path("info/exclude") == os.path.join(common, "info/exclude")
    outside = b.vcs(b.root)
    for wrong in (outside.toplevel, outside.git_common_dir, host.remote.toplevel):
        with pytest.raises(Error):
            wrong()
    assert outside.rev_parse("HEAD", check=False) is None and outside.symbolic_ref("HEAD") is None
    assert not outside.cat_file_exists("HEAD") and outside.merge_tree("HEAD", "HEAD") == (None, [])
    assert outside.local_config("sdd.root") is None


def test_config_and_local_mode(b):
    vcs = b.init(at(b, "local"))
    assert vcs.remote_url("origin") is None and vcs.local_config("sdd.root") is None and vcs.remote_head("origin") is None
    vcs.set_local_config("sdd.root", "/data")
    assert vcs.local_config("sdd.root") == vcs.local_config("SDD.Root") == vcs.config_get("sdd.root") == "/data"
    assert vcs.config_get("user.email") is None  # the identity is the environment's, not the config's
    for wrong in (lambda: vcs.fetch("origin", retry=False), lambda: vcs.ls_remote("origin"), lambda: vcs.push("origin", "HEAD:refs/heads/main")):
        with pytest.raises(VcsError):
            wrong()
    assert vcs.symbolic_ref("HEAD") == "main" and vcs.rev_parse("HEAD", check=False) is None
    root = commit(vcs, {"a.md": "a"}, "root")
    assert vcs.parents(root) == [] and vcs.log("HEAD", fmt="%s") == ["root"]
    vcs.switch_create("x")
    assert vcs.symbolic_ref("HEAD") == "x" and vcs.rev_parse("x") == root
    cloned, host, _ = b()
    assert cloned.remote_url("origin") == host.remote.path


def test_separate_data_repo(b):
    code, _, _ = b()
    data = b.clone(b.init(at(b, "data.git"), bare=True), at(b, "data"))
    sha = commit(data, {"docs/goal.md": "goal\n"}, "data")
    from_code = code.for_path(at(b, "data"))
    assert from_code.toplevel() == at(b, "data") and from_code.git_common_dir() == os.path.join(at(b, "data"), ".git")
    assert from_code.rev_parse("HEAD") == sha != code.rev_parse("HEAD")
    assert not code.cat_file_exists(sha) and from_code.read_file("docs/goal.md", rev="HEAD") == "goal\n"
    data.push("origin", "HEAD:refs/heads/main")
    assert [ref for _, ref in from_code.ls_remote("origin")] == ["HEAD", "refs/heads/main"]
    assert [ref for _, ref in code.ls_remote("origin")] == ["HEAD", "refs/heads/main"]


# --- revisions ------------------------------------------------------------------------------


def test_revisions(b):
    vcs, _, _ = b()
    c1 = vcs.rev_parse("HEAD")
    c2 = commit(vcs, {"a.txt": "a\n"}, "second\n\nwith a body")
    assert vcs.rev_parse("HEAD~1") == vcs.rev_parse("HEAD^") == vcs.rev_parse(f"{c2}~") == c1
    assert vcs.rev_parse(f"{c2}^{{commit}}") == c2 and vcs.rev_parse(c2[:10]) == c2
    assert vcs.cat_file_exists(vcs.rev_parse("HEAD^{tree}")) and vcs.cat_file_exists(f"{c2}:a.txt")
    assert vcs.rev_parse("HEAD:a.txt") == vcs.hash_object("a.txt") and not vcs.cat_file_exists("HEAD:nope")
    assert vcs.rev_parse("origin/main") == vcs.rev_parse("refs/remotes/origin/HEAD") == vcs.rev_parse("origin") == c1
    assert vcs.symbolic_ref("refs/remotes/origin/HEAD") == "origin/main" and vcs.symbolic_ref("HEAD") == "main"
    assert vcs.rev_parse("nope", check=False) is None and vcs.rev_parse("HEAD~5", check=False) is None
    with pytest.raises(VcsError):
        vcs.rev_parse("nope")
    missing = "1" * 40
    assert vcs.rev_parse(missing) == missing  # --verify takes a full hash on its face
    assert not vcs.cat_file_exists(missing) and not vcs.cat_file_exists(f"{missing}^{{commit}}")
    assert vcs.merge_base_is_ancestor(c1, c2) and not vcs.merge_base_is_ancestor(c2, c1) and not vcs.merge_base_is_ancestor(missing, c2)
    assert vcs.rev_list(f"{c1}..HEAD") == [c2] and vcs.rev_list("HEAD") == [c2, c1]
    assert vcs.rev_list_count(f"{c1}..HEAD", "a.txt") == 1 and vcs.rev_list_count("HEAD", "README.md") == 1
    assert vcs.parents(c2) == [c1]
    assert vcs.log("HEAD", fmt="%H %s") == [f"{c2} second", f"{c1} first"]
    assert vcs.log("HEAD", fmt="%b") == ["with a body", "", ""]
    assert vcs.log("HEAD", exclude=(c1,)) == vcs.log("HEAD", not_on_remote="origin") == vcs.log("HEAD", limit=1) == [c2]
    assert vcs.log("HEAD", path="README.md") == [c1]
    vcs.worktree_add(at(b, "detached"), c1)
    detached = vcs.for_path(at(b, "detached"))
    assert detached.symbolic_ref("HEAD") is None and detached.rev_parse("HEAD") == c1


def test_commits_made_leaves_out_what_head_only_moved_onto(b):
    vcs, _, _ = b()
    base = vcs.rev_parse("HEAD")
    for name in ("theirs", "mine"):
        vcs.worktree_add(at(b, name), base)
    theirs, mine = vcs.for_path(at(b, "theirs")), vcs.for_path(at(b, "mine"))
    fetched = commit(theirs, {"t.md": "t\n"})
    assert mine.commits_made() == []
    mine.merge_ff_only(fetched)
    made = commit(mine, {"m.md": "m\n"})
    merged = b.merge(mine, commit(theirs, {"u.md": "u\n"}), "merge theirs")
    resolved = b.merge(mine, commit(theirs, {"v.md": "v\n"}), "merge again", edit=lambda v: None)
    mine.reset_hard(fetched)
    assert set(mine.commits_made()) == {made, merged, resolved}


def test_a_commit_another_clone_made_is_missing_until_fetched(b):
    vcs, host, _ = b()
    other = b.clone(host.remote, at(b, "other"))
    c = commit(other, {"n.md": vcs.read_file("README.md")})  # its blob is one this repo has
    assert [vcs.rev_parse(f"{c}{s}", check=False) for s in ("^{commit}", "^{tree}", "~1")] == [None, None, None]
    assert not vcs.cat_file_exists(f"{c}^{{commit}}") and not vcs.cat_file_exists(f"{c}:n.md")
    with pytest.raises(FileNotFoundError):
        vcs.read_file("n.md", rev=c)
    assert vcs.batch_read_blobs(c, ["n.md"]) == {}
    other.push("origin", "HEAD:refs/heads/main")
    vcs.fetch("origin", "main")
    assert vcs.cat_file_exists(f"{c}^{{commit}}") and vcs.read_file("n.md", rev=c) == vcs.read_file("README.md")


# --- merges -------------------------------------------------------------------------------


LINES = "1\n2\n3\n4\n5\n"
LONG = "".join(f"line {i}\n" for i in range(20))


def test_merge_tree_lists_the_conflicted_paths(b):
    vcs, _, _ = b({"f": LINES, "g": "x\n", "d": "del\n", "doc.md": LONG})
    base = vcs.rev_parse("HEAD")
    branch(vcs, "o", base, {"f": "1o\n2\n3\n4\n5\n", "g": "xo\n", "d": "del2\n", "doc.md": LONG.replace("line 3\n", "line three\n")})
    vcs.switch_create("t", base)
    vcs.remove_file("d")
    vcs.move_file("doc.md", "moved.md")
    commit(vcs, {"f": "1\n2t\n3\n4\n5t\n", "g": "xt\n", "n": "new\n"}, "t")
    tree, conflicts = vcs.merge_tree("o", "t")
    assert tree and conflicts == ["d", "f", "g"]  # adjacent lines conflict; a delete against a change does
    branch(vcs, "s", base, {"f": "1\n2\n3s\n4\n5\n"})
    assert vcs.merge_tree("o", "s")[1] == []  # one untouched line between the changes is enough
    branch(vcs, "a1", base, {"n": "other\n"})
    assert vcs.merge_tree("t", "a1")[1] == ["n"]  # added on both sides, differently
    orphan = vcs.commit_tree(vcs.mktree(), "unrelated")
    assert vcs.merge_tree("HEAD", orphan) == (None, [])


def test_squash_merge_follows_a_rename_and_stops_on_a_conflict(b):
    vcs, _, _ = b({"f": LINES, "doc.md": LONG})
    base = vcs.rev_parse("HEAD")
    branch(vcs, "edit", base, {"doc.md": LONG.replace("line 3\n", "line three\n"), "new.md": "new\n"})
    vcs.switch_create("rename", base)
    vcs.move_file("doc.md", "renamed.md")
    vcs.write_file("renamed.md", vcs.read_file("renamed.md") + "added at the end\n")
    vcs.commit_all("rename", ".")
    vcs.worktree_add(at(b, "squash"), "edit")
    wt = vcs.for_path(at(b, "squash"))
    wt.merge_squash("rename")
    assert wt.status_porcelain() == "R  doc.md -> renamed.md\n" and not wt.exists("doc.md")
    assert "line three\n" in wt.read_file("renamed.md") and wt.read_file("renamed.md").endswith("added at the end\n")
    wt.commit_all("squashed", ".")
    assert wt.parents("HEAD") == [vcs.rev_parse("edit")]
    branch(vcs, "clash", base, {"f": "1c\n2\n3\n4\n5\n"})
    vcs.worktree_add(at(b, "clash-wt"), base)
    clash = vcs.for_path(at(b, "clash-wt"))
    commit(clash, {"f": "1x\n2\n3\n4\n5\n"})
    with pytest.raises(VcsError):
        clash.merge_squash("clash")
    assert clash.status_porcelain() == "UU f\n"
    clash.reset_hard()
    assert clash.status_porcelain() == "" and clash.read_file("f") == "1x\n2\n3\n4\n5\n"


def test_merge_tree_tells_a_clean_main_merge_from_a_hand_resolved_one(b):
    """What `small_final_fix` relies on: a merge commit's tree is git's own merge of its parents only when nobody
    resolved anything by hand."""
    vcs, _, _ = b({"f": LINES})
    base = vcs.rev_parse("HEAD")
    branch(vcs, "pr", base, {"f": "1p\n2\n3\n4\n5\n"})
    branch(vcs, "trunk", base, {"f": "1\n2\n3\n4\n5t\n"})
    vcs.switch_create("pr2", "pr")
    clean = b.merge(vcs, "trunk", "merge trunk")
    assert vcs.parents(clean) == [vcs.rev_parse("pr"), vcs.rev_parse("trunk")]
    assert vcs.merge_tree(*vcs.parents(clean)) == (vcs.rev_parse(f"{clean}^{{tree}}"), [])
    assert vcs.rev_list(f"{vcs.rev_parse('pr')}..HEAD", first_parent=True) == [clean]
    assert vcs.read_file("f") == "1p\n2\n3\n4\n5t\n"
    vcs.switch_create("pr3", "pr")
    edited = b.merge(vcs, "trunk", "merge trunk, and more", edit=lambda v: v.write_file("f", v.read_file("f") + "6\n"))
    tree, conflicts = vcs.merge_tree(*vcs.parents(edited))
    assert conflicts == [] and tree != vcs.rev_parse(f"{edited}^{{tree}}")
    branch(vcs, "trunk2", base, {"f": "1t\n2\n3\n4\n5\n"})
    vcs.switch_create("pr4", "pr")
    resolved = b.merge(vcs, "trunk2", "merge trunk2", edit=lambda v: v.write_file("f", "1p\n2\n3\n4\n5\n"))
    assert vcs.merge_tree(*vcs.parents(resolved))[1] == ["f"]


# --- diffs ---------------------------------------------------------------------------------


def test_numstat_names_and_quiet_diffs(b):
    vcs, _, _ = b({"a.txt": "1\n2\n3\n", "keep/k.txt": LONG, "doc.md": LONG})
    b.write_bytes(vcs, "bin", b"\0\1")
    vcs.commit_all("binary", ".")
    base = vcs.rev_parse("HEAD")
    b.write_bytes(vcs, "bin", b"\0\2")
    vcs.move_file("keep/k.txt", "moved/k.txt")
    vcs.move_file("doc.md", "doc2.md")
    vcs.write_file("doc2.md", LONG.replace("line 5\n", "line five\n"))
    head = commit(vcs, {"a.txt": "1\nX\n3\n4\n", "new.txt": "n\n", "café.txt": "c\n"})
    assert vcs.diff_numstat(base, head) == [("2", "1", "a.txt"), ("-", "-", "bin"), ("1", "0", "café.txt"), ("0", "20", "doc.md"),
                                            ("20", "0", "doc2.md"), ("0", "20", "keep/k.txt"), ("20", "0", "moved/k.txt"), ("1", "0", "new.txt")]
    everything = ["a.txt", "bin", "café.txt", "doc.md", "doc2.md", "keep/k.txt", "moved/k.txt", "new.txt"]
    assert vcs.diff_names(base, head) == everything
    assert vcs.diff_names(base, head, added=True) == ["café.txt", "doc2.md", "moved/k.txt", "new.txt"]
    assert vcs.diff_names(base, head, added=True, renames=True) == ["café.txt", "new.txt"]
    assert vcs.diff_names(base, head, modified=True) == ["a.txt", "bin"]
    assert vcs.diff_names(base, head, renames=True) == ["a.txt", "bin", "café.txt", "doc2.md", "moved/k.txt", "new.txt"]
    assert vcs.diff_names(base, head, ".", ":(exclude)keep", ":(exclude)moved", quoted=True) == [
        "a.txt", "bin", '"caf\\303\\251.txt"', "doc.md", "doc2.md", "new.txt"]
    assert vcs.for_path("keep").diff_names(base, head, ".") == ["keep/k.txt"]  # pathspecs from the directory, names from the top
    assert not vcs.diff_quiet(base, head) and vcs.diff_quiet(base, base) and vcs.diff_quiet(base, head, "unrelated")


def test_check_attr_reads_the_attributes_of_a_past_commit(b):
    vcs, _, _ = b({".gitattributes": "gen/** linguist-generated\n*.lock linguist-generated=true\nkeep.txt -linguist-generated\n",
                   "sub/.gitattributes": "*.txt linguist-generated\n"})
    base = vcs.rev_parse("HEAD")
    commit(vcs, {".gitattributes": "", "sub/.gitattributes": ""})
    paths = ["gen/a.js", "x.lock", "keep.txt", "src/b.py", "sub/x.txt", "x.txt"]
    assert vcs.check_attr("linguist-generated", paths, source=base) == {
        "gen/a.js": "set", "x.lock": "true", "keep.txt": "unset", "src/b.py": "unspecified", "sub/x.txt": "set", "x.txt": "unspecified"}
    assert set(vcs.check_attr("linguist-generated", paths, source="HEAD").values()) == {"unspecified"}
    assert vcs.check_attr("linguist-generated", paths, source="nope") is None


# git only: the fake has no older version to stand in for; test_sdd.py's round tests take this None
def test_check_attr_reads_nothing_on_a_git_too_old_for_source(make_backend, tmp_path, monkeypatch):
    b = make_backend("git")
    vcs, _, _ = b({".gitattributes": "*.gen linguist-generated\n"})
    old = tmp_path / "oldgit"
    old.mkdir()
    (old / "git").write_text(f"#!/bin/sh\n[ \"$1\" = check-attr ] && {{ echo 'error: unknown option `source=...`' >&2; exit 129; }}\nexec {shutil.which('git')} \"$@\"\n")
    (old / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{old}{os.pathsep}{os.environ['PATH']}")
    assert vcs.check_attr("linguist-generated", ["a.gen"], source="HEAD") is None


def test_grep_searches_tracked_and_untracked_text_files_not_ignored_ones(b):
    # Not sdd's citation words: `sdd validate` would take these lines for citations.
    vcs, _, _ = b({"src/b.py": "x = 1  # see: 2026-01-02-foo\nno\n", ".gitignore": "ignored/\n", "docs/d.md": "note: 2026-01-02-x\n"})
    b.write_bytes(vcs, "src/bin.dat", b"\0see: 2026-01-02-x\n")
    vcs.write_file("src/a_new.py", "pass\n# note:\t2026-03-04-bar\n")
    vcs.write_file("ignored/c.py", "# see: 2026-01-02-c\n")
    pattern = r"(see|note):[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}-"
    assert vcs.grep(pattern, ".", ":(exclude)docs") == [("src/a_new.py", 2, "# note:\t2026-03-04-bar"), ("src/b.py", 1, "x = 1  # see: 2026-01-02-foo")]
    assert vcs.for_path("src").grep("note", "../src") == [("a_new.py", 2, "# note:\t2026-03-04-bar")]
    assert vcs.for_path("src").grep("note", "../docs") == [("../docs/d.md", 1, "note: 2026-01-02-x")]
    assert vcs.grep("nothing like it", ".") == []


# --- the worktree ------------------------------------------------------------------------------


def test_status_and_changed_files(b):
    vcs, _, _ = b({"t.txt": "t\n", "d/keep.txt": "k\n", "gone.txt": "g\n", ".gitignore": "*.log\n"})
    other = branch(vcs, "other", "main", {"added.txt": "a\n"})
    vcs.switch_create("work", "main")
    vcs.write_file("t.txt", "changed\n")
    vcs.remove_file("gone.txt")
    vcs.rm_cached("d/keep.txt")
    vcs.checkout_paths(other, "added.txt")
    for name in ("u/a.txt", "u/b/c.txt", "x.log", "secret.txt", "sp ace.txt"):
        vcs.write_file(name, "?\n")
    vcs.write_file(vcs.git_path("info/exclude"), "secret.txt\n")
    tracked = "A  added.txt\nD  d/keep.txt\n D gone.txt\n M t.txt\n"
    assert vcs.status_porcelain() == tracked + '?? d/\n?? "sp ace.txt"\n?? u/\n'
    assert vcs.status_porcelain(untracked="all") == tracked + '?? d/keep.txt\n?? "sp ace.txt"\n?? u/a.txt\n?? u/b/c.txt\n'
    assert vcs.status_porcelain(untracked="no") == tracked
    assert vcs.status_porcelain("u") == "?? u/\n" and vcs.status_porcelain("u/b") == "?? u/b/\n"
    assert vcs.for_path("u").status_porcelain(".") == "?? u/\n"
    assert vcs.changed_files(".") == [("A ", "added.txt"), ("D ", "d/keep.txt"), (" D", "gone.txt"), (" M", "t.txt"),
                                      ("??", "d/keep.txt"), ("??", "sp ace.txt"), ("??", "u/a.txt"), ("??", "u/b/c.txt")]
    assert vcs.changed_files("u") == [("??", "u/a.txt"), ("??", "u/b/c.txt")]


def test_commit_checkout_reset_and_clean(b):
    vcs, _, _ = b({"a/x": "x\n", ".gitignore": "*.log\n"})
    base = vcs.rev_parse("HEAD")
    vcs.write_file("a/x", "x2\n")
    vcs.write_file("b/y", "y\n")
    vcs.commit_all("a only", "a")
    assert vcs.status_porcelain() == "?? b/\n" and vcs.diff_names(base, "HEAD") == ["a/x"]
    for wrong in (lambda: vcs.commit_all("nothing", "a"), lambda: vcs.commit_all("nothing", "missing"),
                  lambda: vcs.checkout_paths(base, "nope"), lambda: vcs.switch_create("main"), lambda: vcs.merge_ff_only("nope")):
        with pytest.raises(VcsError):
            wrong()
    vcs.checkout_paths(base, "a/x")
    assert vcs.read_file("a/x") == "x\n" and vcs.status_porcelain(untracked="no") == "M  a/x\n"
    vcs.reset_hard()
    assert vcs.read_file("a/x") == "x2\n" and vcs.status_porcelain() == "?? b/\n"
    vcs.switch_create("ff", base)
    assert vcs.read_file("a/x") == "x\n" and vcs.exists("b/y")  # untracked files come along
    vcs.merge_ff_only("main")
    assert vcs.rev_parse("HEAD") == vcs.rev_parse("main") and vcs.read_file("a/x") == "x2\n"
    diverged = branch(vcs, "diverged", base, {"z": "z\n"})
    vcs.switch_create("back", "main")
    with pytest.raises(VcsError):
        vcs.merge_ff_only(diverged)
    vcs.write_file("a/x", "local\n")
    with pytest.raises(VcsError):
        vcs.switch_create("lose", base)  # the change would be lost
    assert vcs.symbolic_ref("HEAD") == "back"
    vcs.write_file("b/deep/z.txt", "z\n")
    vcs.write_file("b/keep.log", "log\n")
    vcs.make_dir("empty/dir")
    vcs.clean(".")
    assert not vcs.exists("b/y") and not vcs.exists("b/deep") and not vcs.exists("empty") and vcs.exists("b/keep.log")
    vcs.reset_hard(base)
    assert vcs.read_file("a/x") == "x\n" and vcs.status_porcelain() == "" and vcs.rev_parse("back") == base
    assert vcs.exists("b/keep.log")


def test_hash_object_matches_the_committed_blob(b):
    vcs, _, _ = b({"f.md": "text\n"})
    assert vcs.hash_object("f.md") == vcs.rev_parse("HEAD:f.md")
    with pytest.raises(VcsError):
        vcs.hash_object("nope")


# --- refs ----------------------------------------------------------------------------------


def test_ref_namespace_prefixes_collide(b):
    vcs, host, _ = b()
    head = vcs.rev_parse("HEAD")
    vcs.update_ref("refs/sdd/resume/a/q", head)
    with pytest.raises(VcsError):
        vcs.update_ref("refs/sdd/resume/a", head)
    assert vcs.for_each_ref("refs/sdd/resume/") == vcs.for_each_ref("refs/sdd/resume") == [("refs/sdd/resume/a/q", head)]
    assert vcs.for_each_ref("refs/sdd/res") == []
    vcs.push("origin", f"{head}:refs/sdd/owner/a/q")
    with pytest.raises(VcsError):
        vcs.push("origin", f"{head}:refs/sdd/owner/a")
    vcs.push("origin", f"{head}:refs/heads/c/x")
    other = b.clone(host.remote, at(b, "other"))
    other.push("origin", ":refs/heads/c/x")
    other.push("origin", f"{head}:refs/heads/c")
    with pytest.raises(VcsError):
        vcs.fetch("origin")  # the stale origin/c/x is in the way of origin/c
    assert vcs.rev_parse("refs/remotes/origin/c", check=False) is None


def test_mktree_commit_tree_and_update_ref(b):
    vcs, _, _ = b()
    empty = vcs.mktree()
    assert empty == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    lock = vcs.commit_tree(empty, "run-a takes x on: held (abc123)")
    assert vcs.parents(lock) == [] and vcs.log(lock, fmt="%s") == ["run-a takes x on: held (abc123)"]
    vcs.update_ref("refs/sdd/owner/x", lock)
    assert vcs.for_each_ref("refs/sdd/owner") == [("refs/sdd/owner/x", lock)]
    with pytest.raises(VcsError):
        vcs.commit_tree(lock, "a commit is no tree")
    with pytest.raises(VcsError):
        vcs.update_ref("refs/heads/t", empty)


# --- worktrees -------------------------------------------------------------------------------


def test_worktrees_are_isolated_and_lock_their_branch(b):
    vcs, _, _ = b()
    base = vcs.rev_parse("HEAD")
    vcs.worktree_add(at(b, "wt1"), base, branch="feature")
    wt1 = vcs.for_path(at(b, "wt1"))
    assert wt1.symbolic_ref("HEAD") == "feature" and wt1.read_file("README.md") == "A repo.\n"
    tip = commit(wt1, {"only-here.txt": "x"})
    assert not vcs.exists("only-here.txt") and vcs.rev_parse("feature") == tip and vcs.status_porcelain() == ""
    for wrong in (lambda: vcs.worktree_add(at(b, "wt2"), branch="feature"), lambda: vcs.worktree_add(at(b, "wt2"), base, branch="feature"),
                  lambda: vcs.branch_force("feature", base), lambda: vcs.branch_force("main", base),
                  lambda: vcs.worktree_add(at(b, "wt1"), base)):
        with pytest.raises(VcsError):
            wrong()
    vcs.branch_delete("feature")
    assert vcs.rev_parse("refs/heads/feature") == tip  # still checked out
    vcs.worktree_add(at(b, "wt2"), base)
    assert vcs.worktree_list() == [(at(b, "repo"), "refs/heads/main"), (at(b, "wt1"), "refs/heads/feature"), (at(b, "wt2"), None)]
    wt1.write_file("dirty.txt", "d")
    with pytest.raises(VcsError):
        vcs.worktree_remove(at(b, "wt1"), force=False)
    wt1.remove_file("dirty.txt")
    vcs.worktree_remove(at(b, "wt1"), force=False)
    assert not vcs.exists(at(b, "wt1"))
    vcs.branch_force("feature", base)
    vcs.branch_delete("feature")
    assert vcs.rev_parse("refs/heads/feature", check=False) is None
    b.rmtree(at(b, "wt2"))
    assert [p for p, _ in vcs.worktree_list()] == [at(b, "repo"), at(b, "wt2")]
    with pytest.raises(VcsError):
        vcs.worktree_add(at(b, "wt2"), base)  # missing, but still registered
    vcs.worktree_prune()
    assert vcs.worktree_list() == [(at(b, "repo"), "refs/heads/main")]
    vcs.worktree_add(at(b, "wt2"), base)
    vcs.for_path(at(b, "wt2")).write_file("dirt", "d")
    vcs.worktree_remove(at(b, "wt2"))
    assert not vcs.exists(at(b, "wt2")) and len(vcs.worktree_list()) == 1


def test_worktree_on_a_branch_only_the_remote_has(b):
    vcs, _, _ = b()
    vcs.push("origin", "HEAD:refs/heads/remote-only")
    vcs.fetch("origin")
    vcs.worktree_add(at(b, "wt"), branch="remote-only")
    assert vcs.for_path(at(b, "wt")).symbolic_ref("HEAD") == "remote-only"
    with pytest.raises(VcsError):
        vcs.worktree_add(at(b, "wt3"), branch="nowhere")


def test_worktree_of_a_bare_repo(b):
    _, host, _ = b()
    remote = host.remote
    remote.worktree_add(at(b, "bare-wt"), "refs/heads/main")
    wt = remote.for_path(at(b, "bare-wt"))
    commit(wt, {"from-bare.txt": "b\n"})
    remote.update_ref("refs/heads/main", wt.rev_parse("HEAD"))
    remote.worktree_remove(at(b, "bare-wt"))
    assert remote.worktree_list() == [(remote.path, None)]
    assert remote.read_file("from-bare.txt", rev="refs/heads/main") == "b\n"


# --- the remote -------------------------------------------------------------------------------


def test_ls_remote_fetch_and_fetch_head(b):
    vcs, host, _ = b()
    c1 = vcs.rev_parse("HEAD")
    other = b.clone(host.remote, at(b, "other"))
    c2 = branch(other, "topic", "HEAD", {"o.txt": "o\n"})
    other.push("origin", "HEAD:refs/heads/topic")
    assert vcs.ls_remote("origin") == [(c1, "HEAD"), (c1, "refs/heads/main"), (c2, "refs/heads/topic")]
    assert vcs.ls_remote("origin", "topic") == vcs.ls_remote("origin", "heads/topic") == [(c2, "refs/heads/topic")]
    assert vcs.ls_remote("origin", "refs/heads/*") == [(c1, "refs/heads/main"), (c2, "refs/heads/topic")]
    assert vcs.ls_remote("origin", "opic") == [] and vcs.remote_head("origin") == "main"
    assert not vcs.cat_file_exists(c2)
    vcs.fetch("origin", "topic")
    assert vcs.rev_parse("FETCH_HEAD") == vcs.rev_parse("origin/topic") == c2 and vcs.log(c2, fmt="%s") == ["topic", "first"]
    lock = other.commit_tree(other.mktree(), "run-b takes topic on")
    other.push("origin", f"{lock}:refs/sdd/owner/topic")
    vcs.fetch("origin", "refs/sdd/owner/topic", fetch_head=False)
    assert vcs.rev_parse("FETCH_HEAD") == c2 and vcs.log(lock, fmt="%s") == ["run-b takes topic on"]
    c3 = commit(other, {"o.txt": "o2\n"})
    other.push("origin", f"{c3}:refs/review/x")
    vcs.fetch("origin", c3)
    assert vcs.cat_file_exists(c3) and vcs.rev_parse("FETCH_HEAD") == c3
    vcs.fetch("origin", "+refs/review/x:refs/remotes/origin/review")
    assert vcs.rev_parse("refs/remotes/origin/review") == c3
    with pytest.raises(VcsError):
        vcs.fetch("origin", "nope")


def test_push_fast_forwards_unless_forced_or_leased(b):
    vcs, host, _ = b()
    c1 = vcs.rev_parse("HEAD")
    other = b.clone(host.remote, at(b, "other"))
    ahead = commit(other, {"o.txt": "o\n"})
    other.push("origin", "HEAD:refs/heads/main")
    mine = commit(vcs, {"m.txt": "m\n"})
    with pytest.raises(VcsError):
        vcs.push("origin", "HEAD:refs/heads/main")
    vcs.push("origin", "HEAD:refs/heads/mine")
    assert vcs.rev_parse("origin/mine") == mine  # the remote-tracking ref follows the push
    ref = "refs/sdd/owner/a"
    vcs.push("origin", f"{c1}:{ref}")
    with pytest.raises(VcsError):
        vcs.push("origin", f"{mine}:{ref}", lease=(ref, mine))
    with pytest.raises(VcsError):
        vcs.push("origin", f"{mine}:refs/sdd/owner/a", lease=(ref, ""))  # an empty lease: only while there is none
    vcs.push("origin", f"{mine}:{ref}", lease=(ref, c1))
    assert vcs.ls_remote("origin", ref) == [(mine, ref)]
    vcs.push("origin", f"+{c1}:refs/heads/mine")
    vcs.push("origin", f":{ref}")
    assert vcs.ls_remote("origin", ref) == []
    vcs.push("origin", f":{ref}")  # a full ref that is gone already: git only warns
    with pytest.raises(VcsError):
        vcs.push("origin", ":nope")
    vcs.delete_remote_branch("origin", "nope")
    vcs.delete_remote_branch("origin", "mine")
    assert vcs.ls_remote("origin", "mine") == [] and vcs.rev_parse("origin/mine", check=False) is None
    vcs.fetch("origin")
    assert vcs.rev_parse("origin/main") == ahead
