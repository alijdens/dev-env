"""Runs install.sh against a copy of this directory in a throwaway git repo, installing into a
throwaway home (AI_WORKFLOW_HOME), so nothing here or under ~ changes. The copy keeps only the core
feature and adds a `demo` one with every part, so the tests don't depend on which features exist."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1]

DEMO = {
    "docs/guide.md": "# Guide\n",
    "skills/demo-skill/SKILL.md": "Read {{AI_WORKFLOW_DOCS_DIR}}/demo/guide.md\n",
    "bin/demo": "#!/bin/sh\n",
    "lib/demo_pkg/__init__.py": "VERSION = 1\n",
    "plugins/claude-code/demo-plugin/.claude-plugin/plugin.json": '{ "name": "demo-plugin" }\n',
}


def sh(*args, cwd, env=None):
    return subprocess.run(list(map(str, args)), cwd=cwd, capture_output=True, text=True, check=True, env=env).stdout


def git(*args, cwd):
    return sh("git", *args, cwd=cwd).strip()


@pytest.fixture
def setup(tmp_path):
    repo = tmp_path / "repo"
    wf = repo / "ai-workflow"
    shutil.copytree(SRC, wf, ignore=shutil.ignore_patterns(".rendered*", "__pycache__", ".git"))
    for feature in (wf / "features").iterdir():
        if feature.name != "core":
            shutil.rmtree(feature)
    for path, text in DEMO.items():
        (wf / "features/demo" / path).parent.mkdir(parents=True, exist_ok=True)
        (wf / "features/demo" / path).write_text(text)
    (wf / "features/demo/bin/demo").chmod(0o755)
    git("init", "-q", "-b", "main", cwd=repo)
    git("config", "user.email", "dev@example.com", cwd=repo)
    git("config", "user.name", "Dev", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    home = tmp_path / "home"
    env = {**os.environ, "AI_WORKFLOW_HOME": str(home), "SHELL": "/bin/bash"}
    # One set outside would have every test, and parallel workers, render into the same directory.
    env.pop("AI_WORKFLOW_RENDERED_DIR", None)
    return wf, home, env


def install(wf, env, *args):
    return sh(wf / "install.sh", *args, cwd=wf, env=env)


def test_tools_see_only_the_rendered_copy(setup):
    wf, home, env = setup
    out = install(wf, env, "claude")
    rendered = wf / ".rendered"
    assert "skipping git hooks" in out
    # Through `.rendered`, not the slot behind it, which the next render replaces.
    assert os.readlink(home / ".claude/CLAUDE.md") == f"{rendered}/AGENTS.md"
    assert os.readlink(home / ".claude/docs") == f"{rendered}/docs"
    assert os.readlink(home / ".claude/skills/demo-skill") == f"{rendered}/skills/demo-skill"
    assert os.readlink(home / ".claude/skills/demo-plugin") == f"{rendered}/plugins/claude-code/demo-plugin"
    assert os.readlink(home / ".claude/skills/pending-items") == f"{rendered}/plugins/claude-code/pending-items"
    skill = (rendered / "skills/demo-skill/SKILL.md").read_text()
    assert f"{rendered}/docs/demo/guide.md" in skill and "{{AI_WORKFLOW_DOCS_DIR}}" not in skill
    assert (rendered / "docs/demo/guide.md").is_file() and (rendered / "docs/pull-requests.md").is_file()
    assert (rendered / "lib/demo_pkg/__init__.py").read_text() == DEMO["lib/demo_pkg/__init__.py"]
    assert not (home / ".codex").exists()
    # The rc wiring: bin/ on PATH and the core shell snippets loaded.
    shell = sh("bash", "--norc", "-c", f'. "{home}/.bashrc" && command -v demo && type git', cwd=home)
    assert f"{rendered}/bin/demo" in shell and "git is a function" in shell


def test_refresh_only_follows_the_default_branch(setup):
    wf, home, env = setup
    install(wf, env, "claude")
    demo = wf / ".rendered/bin/demo"
    before = demo.read_text()
    lib = wf / ".rendered/lib/demo_pkg/__init__.py"
    lib_before = lib.read_text()

    git("switch", "-q", "-c", "feature", cwd=wf)
    (wf / "features/demo/bin/demo").write_text(before + "# feature\n")
    (wf / "features/demo/lib/demo_pkg/__init__.py").write_text("VERSION = 2\n")
    assert lib.read_text() == lib_before  # a copy, not a link to the working tree
    shutil.rmtree(wf / "features/demo/skills/demo-skill")
    git("commit", "-q", "-am", "feature work", cwd=wf)
    install(wf, env, "--refresh")
    assert demo.read_text() == before and (home / ".claude/skills/demo-skill").exists()
    assert lib.read_text() == lib_before

    install(wf, env, "claude")  # explicit: renders what is checked out
    assert demo.read_text().endswith("# feature\n") and not (home / ".claude/skills/demo-skill").exists()
    assert lib.read_text() == "VERSION = 2\n"

    git("switch", "-q", "main", cwd=wf)
    install(wf, env, "--refresh")
    assert demo.read_text() == before and (home / ".claude/skills/demo-skill").exists()
    assert lib.read_text() == lib_before


INSTALLED = [
    ".claude/CLAUDE.md",
    ".claude/docs/pull-requests.md",
    ".claude/skills/demo-skill/SKILL.md",
    ".claude/skills/demo-plugin/.claude-plugin/plugin.json",
]


def test_concurrent_refreshes_all_succeed_and_leave_a_complete_copy(setup):
    wf, home, env = setup
    install(wf, env, "claude")
    refreshes = [
        subprocess.Popen([wf / "install.sh", "--refresh"], cwd=wf, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    errors = [p.communicate(timeout=60)[1] for p in refreshes]
    assert [p.returncode for p in refreshes] == [0] * 8, errors
    assert all((home / path).is_file() for path in INSTALLED)
    assert (wf / ".rendered/bin/demo").is_file()
    assert not (wf / ".rendered.new").exists() and not (wf / ".rendered.old").exists()


def test_the_installed_copy_exists_after_every_step_of_a_refresh(setup, tmp_path):
    wf, home, env = setup
    install(wf, env, "claude")
    # Wraps the commands that change the filesystem, to look at the installed copy after each one.
    shims, missing = tmp_path / "shims", tmp_path / "missing"
    shims.mkdir()
    paths = " ".join(f'"{p}"' for p in [wf / ".rendered/bin/demo", *(home / p for p in INSTALLED)])
    for command in ["cp", "ln", "mv", "rm", "python3"]:
        (shims / command).write_text(
            f'#!/bin/sh\n"{shutil.which(command)}" "$@"\nstatus=$?\n'
            f'for f in {paths}; do [ -e "$f" ] || echo "{command} $*: $f" >> "{missing}"; done\n'
            "exit $status\n"
        )
        (shims / command).chmod(0o755)
    env = {**env, "PATH": f"{shims}{os.pathsep}{env['PATH']}"}

    for _ in range(2):  # one render into each slot
        install(wf, env, "--refresh")
    assert not missing.exists(), missing.read_text()


# MIGRATION(rendered-symlink): remove with the migration code in install.sh.
def test_migrates_a_rendered_directory_to_a_symlink(setup):
    wf, home, env = setup
    install(wf, env, "--features", "none", "claude")
    rendered = wf / ".rendered"
    slot = rendered.resolve()
    rendered.unlink()
    slot.rename(rendered)

    install(wf, env, "claude")
    assert rendered.is_symlink() and (rendered / "features").read_text() == "\n"
    assert (home / ".claude/CLAUDE.md").is_file() and not (wf / ".rendered.old").exists()


def test_features_install_and_uninstall_as_a_unit(setup):
    wf, home, env = setup
    install(wf, env, "claude")
    rendered = wf / ".rendered"

    install(wf, env, "--features", "none", "claude")
    for part in ["skills/demo-skill", "plugins/claude-code/demo-plugin", "bin/demo", "lib/demo_pkg", "docs/demo"]:
        assert not (rendered / part).exists()
    assert sorted(p.name for p in (home / ".claude/skills").iterdir()) == ["pending-items", "redact-secrets"]
    assert (rendered / "bin/pull-pr-description").is_file()

    install(wf, env, "--refresh")  # the git hooks keep the selection
    install(wf, env, "claude")  # and so does a run without --features
    assert not (home / ".claude/skills/demo-skill").exists()

    install(wf, env, "--features", "demo", "claude")
    assert (home / ".claude/skills/demo-skill").exists() and (home / ".claude/skills/demo-plugin").exists()


def test_a_feature_missing_from_the_checkout_stays_selected(setup):
    wf, home, env = setup
    install(wf, env, "claude")

    # A checkout of a branch that doesn't have the feature (e.g. main while it lives on a branch).
    git("switch", "-q", "-c", "without-demo", cwd=wf)
    shutil.rmtree(wf / "features/demo")
    git("commit", "-q", "-am", "no demo", cwd=wf)
    install(wf, env, "claude")
    assert not (home / ".claude/skills/demo-skill").exists()
    assert "demo (installed, not in this checkout)" in install(wf, env, "--list")

    git("switch", "-q", "main", cwd=wf)
    install(wf, env, "--refresh")
    assert (home / ".claude/skills/demo-skill").exists()


@pytest.mark.parametrize("files, error", [
    (["features/extra/bin/demo"], "another feature already provides bin/demo"),
    (["features/extra/lib/demo_pkg/other.py"], "another feature already provides lib/demo_pkg"),
    (["features/extra/plugins/claude-code/demo-skill/README.md"], "a skill has the same name"),
    (["features/core/docs/extra/a.md", "features/extra/docs/b.md"], "core already provides docs/extra"),
])
def test_a_name_clash_between_features_keeps_the_installed_copy(setup, files, error):
    wf, home, env = setup
    install(wf, env, "claude")
    demo = (wf / ".rendered/bin/demo").read_text()
    for file in files:
        (wf / file).parent.mkdir(parents=True, exist_ok=True)
        (wf / file).write_text("x\n")

    with pytest.raises(subprocess.CalledProcessError) as failed:
        install(wf, env, "--features", "demo,extra", "claude")
    assert error in failed.value.stderr
    assert (wf / ".rendered/bin/demo").read_text() == demo
    assert (wf / ".rendered/features").read_text() == "demo\n"
    assert not (wf / ".rendered.new").exists()


def test_bytecode_caches_are_not_rendered_and_do_not_clash(setup):
    wf, home, env = setup
    for cache in ["core/bin", "core/lib", "demo/bin", "demo/lib", "demo/lib/demo_pkg", "demo/lib/demo_pkg/sub"]:
        (wf / "features" / cache / "__pycache__").mkdir(parents=True)
        (wf / "features" / cache / "__pycache__/mod.cpython-312.pyc").write_text("x\n")

    install(wf, env, "claude")
    install(wf, env, "--refresh")
    rendered = wf / ".rendered"
    assert (rendered / "bin/demo").is_file() and (rendered / "lib/demo_pkg/__init__.py").is_file()
    assert not [*rendered.glob("bin/**/__pycache__"), *rendered.glob("lib/**/__pycache__")]


def test_the_installed_secrets_runs_the_library_installed_with_it_whatever_pythonpath_says(setup):
    wf, home, env = setup
    install(wf, env, "claude")
    rendered, checkout = wf / ".rendered", wf / "features/core"
    (checkout / "lib/secrets_cli/__init__.py").write_text("def main(argv):\n    print('checkout')\n    return 0\n")
    link = home / "secrets"
    link.symlink_to(rendered / "bin/secrets")

    other = {**env, "PYTHONPATH": str(checkout / "lib")}
    for script in (rendered / "bin/secrets", link):
        assert sh(script, "has", "--env", "PYTHONPATH", cwd=home, env=other) == "PYTHONPATH: set in env\n"
    assert sh(checkout / "bin/secrets", cwd=home, env={**env, "PYTHONPATH": str(rendered / "lib")}) == "checkout\n"

    # With lib/ ahead of the standard library, as the entrypoint puts it.
    code = "import secrets, secrets_cli; print(secrets.__file__, secrets_cli.__file__, sep='\\n')"
    stdlib, package = sh(sys.executable, "-c", code, cwd=home, env={**env, "PYTHONPATH": str(rendered / "lib")}).splitlines()
    assert Path(stdlib).parent == Path(os.__file__).parent
    assert Path(package).resolve() == (rendered / "lib/secrets_cli/__init__.py").resolve()


# MIGRATION(feature-dirs): remove with the migration code in install.sh.
def test_migrates_an_install_from_before_feature_dirs(setup):
    wf, home, env = setup
    (home / ".claude/skills").mkdir(parents=True)
    old_plugins = wf / "plugins/claude-code"
    (home / ".claude/skills/pending-items").symlink_to(old_plugins / "pending-items")
    (home / ".codex/skills").mkdir(parents=True)
    (home / ".codex/skills/removed-plugin").symlink_to(old_plugins / "removed-plugin")
    (home / ".bashrc").write_text(f'echo mine\nexport PATH="{wf}/.rendered/bin:$PATH" # dev-env:ai-workflow-bin\n')

    install(wf, env, "claude")
    assert os.readlink(home / ".claude/skills/pending-items") == f"{wf}/.rendered/plugins/claude-code/pending-items"
    assert not (home / ".codex/skills/removed-plugin").is_symlink()
    rc = (home / ".bashrc").read_text()
    assert rc.startswith("echo mine\n") and "ai-workflow-bin" not in rc and rc.count("ai-workflow-env") == 1
