"""End-to-end tests for the config-driven, centralized flow in harness.py:
configure -> copy -> compose -> link -> update, plus the drift/collision cases
the review (item 6) called out. The engine runs centrally against throwaway
destination paths; HOME is redirected so the config, hub, and global Pi dirs all
land under a tmp dir.

These are the verification for the redesign: they prove the engine never needs a
copy of itself in a destination, that copy overwrites+flags local edits to common
files, that compose reads a destination's OWN .shared-llm/ and resolves both
common and this_repo inputs, that repo-scoped pi/codex links are created, that a
stale global Pi link is cleaned up while a global collision is only warned, and
that a second update is a clean no-op.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

TOOLS = Path(__file__).resolve().parent
HARNESS = TOOLS / "harness.py"


def _load():
    spec = importlib.util.spec_from_file_location("harness_cfg_under_test", HARNESS)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def _patch_home(m, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    m.HOME = home
    m.CONFIG_PATH = home / ".shared-llm.yaml"
    m.DEFAULT_SOURCE = home / ".shared-llm"
    # Global skill dirs are computed from HOME at call time (_pi_global_skills /
    # _codex_global_skills), so patching HOME here is enough — no real home touched.


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _scaffold_dest(dest: Path) -> None:
    """A minimal destination in the SPLIT layout: a common layer under public/, a
    this_repo overlay under this_repo/, and one repo-owned skill recipe (in
    this_repo/compose/) that pulls a layer from EACH tree by explicit path."""
    s = dest / ".shared-llm"
    _write(s / "public/layers/skills/common/demo/description.md", "A demo skill.\n")
    _write(
        s / "public/layers/skills/common/demo/practices.md", "COMMON practices body.\n"
    )
    _write(s / "this_repo/layers/skills/this_repo/demo.md", "THIS_REPO overlay body.\n")
    _write(
        s / "this_repo/compose/skills/demo.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": "demo",
                "description": ".shared-llm/public/layers/skills/common/demo/description.md",
                "inputs": [
                    ".shared-llm/public/layers/skills/common/demo/practices.md",
                    ".shared-llm/this_repo/layers/skills/this_repo/demo.md",
                ],
                "output": ".claude/skills/demo/SKILL.md",
            },
            sort_keys=False,
        ),
    )


def _add_slash_skill(dest: Path, name: str, scope: str) -> None:
    """Add a repo-owned slash-command skill recipe under this_repo/compose/
    (scope is the innermost dir, so harness_of resolves it)."""
    s = dest / ".shared-llm"
    base = f"this_repo/layers/slash-commands/this_repo/{scope}/{name}"
    _write(s / f"{base}/command.md", f"{name} body\n")
    _write(s / f"{base}/description.md", f"{name} desc\n")
    _write(
        s / f"this_repo/compose/slash-commands/this_repo/{scope}/{name}.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": name,
                "description": f".shared-llm/{base}/description.md",
                "inputs": [f".shared-llm/{base}/command.md"],
                "output": f".claude/skills/{name}/SKILL.md",
            },
            sort_keys=False,
        ),
    )


def _cfg(m, dest: Path, harnesses):
    return {
        "source": str(m.DEFAULT_SOURCE),
        "global": [],
        "destinations": [{"path": str(dest), "harnesses": list(harnesses)}],
    }


def _quiet(m):
    return m.RunLog(verbose=False)


# --- configure -------------------------------------------------------------


def test_configure_creates_and_is_idempotent(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"

    args = argparse.Namespace(
        source=None, dest=str(dest), list="cc,pi", global_list=None, exclude=None
    )
    m.cmd_configure(args)
    assert m.CONFIG_PATH.exists()
    cfg1 = yaml.safe_load(m.CONFIG_PATH.read_text())
    assert cfg1["destinations"] == [
        {"path": str(dest.resolve()), "harnesses": ["cc", "pi"]}
    ]

    # Re-running with the same dest updates in place (no duplicate entry).
    m.cmd_configure(
        argparse.Namespace(
            source=None,
            dest=str(dest),
            list="cc,pi,codex",
            global_list=None,
            exclude=None,
        )
    )
    cfg2 = yaml.safe_load(m.CONFIG_PATH.read_text())
    assert len(cfg2["destinations"]) == 1
    assert cfg2["destinations"][0]["harnesses"] == ["cc", "pi", "codex"]


def test_configure_rejects_unknown_harness(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")

    args = argparse.Namespace(
        source=None,
        dest=str(tmp_path / "dest"),
        list="cc,bogus",
        global_list=None,
        exclude=None,
    )
    with pytest.raises(SystemExit, match="bogus"):
        m.cmd_configure(args)


@pytest.mark.parametrize(
    "content",
    [
        "global: [pi]\nglobal: [cc]\n",
        "destinations:\n  - path: /tmp/repo\n    harnesses: [pi]\n    harnesses: [cc]\n",
    ],
)
def test_config_rejects_duplicate_yaml_keys(tmp_path: Path, content: str) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    m.CONFIG_PATH.write_text(content)

    with pytest.raises(SystemExit, match="duplicate key"):
        m.load_config()


# --- copy ------------------------------------------------------------------


def test_copy_propagates_new_and_flags_changed(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cc", "pi"])

    # Seed the HUB (flat kit mirror) with a common file the dest doesn't have yet,
    # plus one it does (under public/) but with different content — a stale copy
    # that the wholesale public sweep must overwrite.
    hub = m.DEFAULT_SOURCE
    _write(hub / "layers/skills/common/demo/practices.md", "HUB practices v2.\n")
    _write(hub / "layers/llm/common/new-common.md", "brand new common file.\n")

    m.do_copy(cfg, _quiet(m))

    # New common file propagated into the destination's public/ tree.
    assert (
        dest / ".shared-llm/public/layers/llm/common/new-common.md"
    ).read_text() == "brand new common file.\n"
    # The pre-existing common file (public/) was overwritten with the hub version.
    assert (
        dest / ".shared-llm/public/layers/skills/common/demo/practices.md"
    ).read_text() == "HUB practices v2.\n"
    # The this_repo overlay was NEVER touched by copy.
    assert (
        dest / ".shared-llm/this_repo/layers/skills/this_repo/demo.md"
    ).read_text() == "THIS_REPO overlay body.\n"


def test_copy_prunes_retired_hub_slash_command_layer(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cc", "pi"])
    kit = tmp_path / "kit"
    _write(
        kit / ".shared-llm/public/layers/slash-commands/common/claude/kept/command.md",
        "kept\n",
    )
    m.__dict__["project_root"] = lambda: kit
    _write(
        m.DEFAULT_SOURCE / "layers/slash-commands/common/claude/kept/command.md",
        "old kept\n",
    )
    stale = m.DEFAULT_SOURCE / "layers/slash-commands/common/claude/retired/command.md"
    _write(stale, "retired\n")

    m.do_copy(cfg, _quiet(m))

    assert not stale.exists(), "retired hub command layer must not reach destinations"
    assert (
        dest / ".shared-llm/public/layers/slash-commands/common/claude/kept/command.md"
    ).exists()


def test_copy_removes_retired_files_from_hub_and_destination(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    public = dest / ".shared-llm/public"
    for rel in m.RETIRED_COMMON_RELS:
        _write(m.DEFAULT_SOURCE / rel, "retired\n")
        _write(public / rel, "retired\n")
    local_build = public / "llm/pi/common/extensions/local-build.txt"
    _write(local_build, "keep\n")

    m.do_copy(_cfg(m, dest, ["cc", "pi"]), _quiet(m))

    for rel in m.RETIRED_COMMON_RELS:
        assert not (TOOLS.parent / ".shared-llm/public" / rel).exists()
        assert not (m.DEFAULT_SOURCE / rel).exists()
        assert not (public / rel).exists()
    assert local_build.exists(), "only named files are removed from the runtime tree"


def test_compose_builds_this_repo_references_and_prompts(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    this_repo = dest / ".shared-llm/this_repo"
    _write(this_repo / "layers/note.md", "a note\n")
    for group in ("references", "prompts"):
        _write(
            this_repo / f"compose/{group}/note.yaml",
            yaml.safe_dump(
                {
                    "type": "prompt",
                    "inputs": [".shared-llm/this_repo/layers/note.md"],
                    "output": f"docs/{group}.md",
                }
            ),
        )

    m.do_compose(_cfg(m, dest, ["cc"]), _quiet(m))

    assert "a note" in (dest / "docs/references.md").read_text()
    assert "a note" in (dest / "docs/prompts.md").read_text()


def test_copy_syncs_public_recipes_wholesale_and_leaves_this_repo(
    tmp_path: Path,
) -> None:
    """copy syncs the kit's recipes into public/compose/ (translating flat paths to
    split), prunes a public recipe the kit no longer ships, and never touches a
    this_repo/compose/ recipe."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cc", "pi"])

    # Fake KIT with one recipe that references BOTH a common layer and a this_repo
    # overlay via flat paths (the copy step must translate them).
    kit = tmp_path / "kit"
    kshared = kit / ".shared-llm/public"
    _write(
        kshared / "compose/agents/backend.yaml",
        yaml.safe_dump(
            {
                "type": "agent",
                "name": "backend",
                "model": "sonnet",
                "description": ".shared-llm/layers/agents/common/backend.description.md",
                "inputs": [
                    ".shared-llm/layers/agents/common/backend.md",
                    ".shared-llm/layers/agents/this_repo/backend.md",
                ],
                "output": ".claude/agents/backend.md",
            },
            sort_keys=False,
        ),
    )
    m.__dict__["project_root"] = lambda: kit
    # The recipe's layers must exist at the destination (the sync gates on this).
    # Common layers ride in via the hub (so the public sweep keeps them); the
    # overlay is repo-owned under this_repo/.
    hub = m.DEFAULT_SOURCE
    _write(hub / "layers/agents/common/backend.description.md", "A backend agent.\n")
    _write(hub / "layers/agents/common/backend.md", "common backend body\n")
    _write(
        dest / ".shared-llm/this_repo/layers/agents/this_repo/backend.md",
        "repo backend overlay\n",
    )

    # A STALE public recipe the kit no longer ships → must be pruned.
    _write(
        dest / ".shared-llm/public/compose/agents/gone.yaml",
        "type: agent\nname: gone\ninputs: []\noutput: x\n",
    )
    # A repo-owned recipe under this_repo/compose/ → must be preserved verbatim.
    this_repo_recipe = dest / ".shared-llm/this_repo/compose/skills/demo.yaml"
    demo_before = this_repo_recipe.read_text()

    m.do_copy(cfg, _quiet(m))

    synced = dest / ".shared-llm/public/compose/agents/backend.yaml"
    assert synced.exists(), "kit recipe not synced into public/compose/"
    text = synced.read_text()
    # Flat kit paths were translated to split form: common -> public, overlay -> this_repo.
    assert ".shared-llm/public/layers/agents/common/backend.md" in text
    assert ".shared-llm/this_repo/layers/agents/this_repo/backend.md" in text
    assert (
        ".shared-llm/layers/agents/common/backend.md" not in text
    )  # no lingering flat path
    # output is NOT translated (lands at the repo root).
    assert "output: .claude/agents/backend.md" in text
    # Stale public recipe pruned; this_repo recipe untouched.
    assert not (dest / ".shared-llm/public/compose/agents/gone.yaml").exists()
    assert this_repo_recipe.read_text() == demo_before


def test_copy_excludes_configured_recipe_and_prunes_stale_copy(tmp_path: Path) -> None:
    """A recipe whose kit source path is in the config `exclude` list is never
    synced into public/compose/, and a stale copy already there is pruned — while a
    non-excluded recipe still syncs normally (exclude is selective, not a nuke)."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cc", "pi"])
    cfg["exclude"] = ["compose/skills/python.yaml"]

    # Fake KIT with two self-contained recipes (no layer refs → nothing gates the
    # sync): one kept, one named in exclude. Both WOULD sync absent the exclude,
    # so a missing python.yaml proves the exclude — not a missing-inputs skip.
    kit = tmp_path / "kit"
    kshared = kit / ".shared-llm/public"
    _write(
        kshared / "compose/agents/backend.yaml",
        yaml.safe_dump(
            {
                "type": "agent",
                "name": "backend",
                "inputs": [],
                "output": ".claude/agents/backend.md",
            },
            sort_keys=False,
        ),
    )
    _write(
        kshared / "compose/skills/python.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": "python",
                "inputs": [],
                "output": ".claude/skills/python/SKILL.md",
            },
            sort_keys=False,
        ),
    )
    m.__dict__["project_root"] = lambda: kit

    # A stale copy of the EXCLUDED recipe already at the destination → must be pruned.
    _write(
        dest / ".shared-llm/public/compose/skills/python.yaml",
        "type: skill\nname: python\ninputs: []\noutput: x\n",
    )

    m.do_copy(cfg, _quiet(m))

    # Non-excluded recipe synced normally.
    assert (dest / ".shared-llm/public/compose/agents/backend.yaml").exists(), (
        "non-excluded recipe should still sync"
    )
    # Excluded recipe never synced, and its stale copy was pruned.
    assert not (dest / ".shared-llm/public/compose/skills/python.yaml").exists(), (
        "excluded recipe must be absent from the destination (skipped + stale copy pruned)"
    )


# --- compose ---------------------------------------------------------------


def test_compose_reads_destination_shared_llm_and_merges_overlay(
    tmp_path: Path,
) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    m.do_compose(_cfg(m, dest, ["cc", "pi"]), _quiet(m))

    out = (dest / ".claude/skills/demo/SKILL.md").read_text()
    assert "COMMON practices body." in out
    assert "THIS_REPO overlay body." in out
    # order: common input before this_repo input
    assert out.index("COMMON practices body.") < out.index("THIS_REPO overlay body.")


def test_compose_keeps_modified_meta_planner_skill(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    stale = dest / ".claude/skills/meta-cc-plan-and-grill/SKILL.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("---\nname: meta-cc-plan-and-grill\n---\nold wrapper\n")

    m.do_compose(_cfg(m, dest, ["cc", "pi"]), _quiet(m))

    assert stale.read_text().endswith("old wrapper\n")


def test_compose_prunes_removed_legacy_runner_skill(tmp_path: Path) -> None:
    """Removing the old team recipe also removes its generated entrypoint."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_slash_skill(dest, "team", "claude")
    command = (
        dest
        / ".shared-llm/this_repo/layers/slash-commands/this_repo/claude/team/command.md"
    )
    command.write_text("The meta-orchestrator injects ask_brain.\n")
    cfg = _cfg(m, dest, ["cc", "pi"])

    m.do_compose(cfg, _quiet(m))
    generated = dest / ".claude/skills/team/SKILL.md"
    assert generated.is_file()

    (
        dest / ".shared-llm/this_repo/compose/slash-commands/this_repo/claude/team.yaml"
    ).unlink()
    m.do_compose(cfg, _quiet(m))
    assert not generated.exists()


def test_compose_this_repo_nested_md_recipes_and_skips_public_examples(
    tmp_path: Path,
) -> None:
    """Dest-owned claude-md/agents-md recipes under this_repo/compose/ all run.
    Kit example-* recipes in public/compose/claude-md/ do not land in the dest."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    s = dest / ".shared-llm"
    _write(s / "public/layers/llm/common/root.md", "ROOT LAYER\n")
    _write(s / "public/layers/llm/this_repo/packages/example.md", "EXAMPLE LAYER\n")
    _write(s / "this_repo/layers/llm/this_repo/packages.md", "PACKAGES DIR LAYER\n")
    _write(s / "this_repo/layers/llm/this_repo/packages/foo.md", "FOO PACKAGE LAYER\n")
    _write(
        s / "public/compose/claude-md/root.yaml",
        yaml.safe_dump(
            {
                "type": "claude-md",
                "inputs": [".shared-llm/public/layers/llm/common/root.md"],
                "output": "CLAUDE.md",
            },
            sort_keys=False,
        ),
    )
    _write(
        s / "public/compose/claude-md/example-package.yaml",
        yaml.safe_dump(
            {
                "type": "claude-md",
                "inputs": [
                    ".shared-llm/public/layers/llm/this_repo/packages/example.md"
                ],
                "output": "samples/src/packages/example_package/CLAUDE.md",
            },
            sort_keys=False,
        ),
    )
    _write(
        s / "this_repo/compose/claude-md/packages/foo.yaml",
        yaml.safe_dump(
            {
                "type": "claude-md",
                "inputs": [
                    ".shared-llm/this_repo/layers/llm/this_repo/packages/foo.md"
                ],
                "output": "src/packages/foo/CLAUDE.md",
            },
            sort_keys=False,
        ),
    )
    _write(
        s / "this_repo/compose/agents-md/packages.yaml",
        yaml.safe_dump(
            {
                "type": "agents-md",
                "inputs": [".shared-llm/this_repo/layers/llm/this_repo/packages.md"],
                "output": "src/packages/AGENTS.md",
            },
            sort_keys=False,
        ),
    )

    m.do_compose(_cfg(m, dest, ["cc", "pi"]), _quiet(m))

    assert "ROOT LAYER" in (dest / "CLAUDE.md").read_text()
    assert "FOO PACKAGE LAYER" in (dest / "src/packages/foo/CLAUDE.md").read_text()
    assert "PACKAGES DIR LAYER" in (dest / "src/packages/AGENTS.md").read_text()
    assert not (dest / "samples/src/packages/example_package/CLAUDE.md").exists()


# --- link ------------------------------------------------------------------


def test_link_creates_global_pi_and_codex(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    # Links land in the GLOBAL (no-trust-gate) dirs, not repo-scoped.
    pi_link = home / ".pi/agent/skills/demo"
    codex_link = home / ".agents/skills/demo"
    assert (
        pi_link.is_symlink()
        and pi_link.resolve() == (dest / ".claude/skills/demo").resolve()
    )
    assert (
        codex_link.is_symlink()
        and codex_link.resolve() == (dest / ".claude/skills/demo").resolve()
    )
    # No repo-scoped .pi/skills is created.
    assert not (dest / ".pi/skills").exists()
    # cc reads .claude/ directly.
    assert (dest / ".claude/skills/demo/SKILL.md").exists()


def test_cursor_harness_aliases_codex_surface(tmp_path: Path) -> None:
    """A cursor-only destination gets the codex surface: skills linked into
    ~/.agents/skills (what the Cursor Agent CLI reads), nothing cursor-specific."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["cursor"])
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    cursor_link = home / ".agents/skills/demo"
    assert (
        cursor_link.is_symlink()
        and cursor_link.resolve() == (dest / ".claude/skills/demo").resolve()
    )
    # No Pi links for a cursor-only destination.
    assert not (home / ".pi/agent/skills/demo").exists()


def test_parse_harnesses_accepts_cursor() -> None:
    m = _load()
    assert m.parse_harnesses("cc,cursor") == ["cc", "cursor"]
    assert m.wants_codex_surface(["cursor"])
    assert m.wants_codex_surface(["codex"])
    assert not m.wants_codex_surface(["cc", "pi"])


def test_link_prunes_our_stale_global_link_not_foreign(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["pi"])
    m.do_compose(cfg, _quiet(m))

    g = home / ".pi/agent/skills"
    g.mkdir(parents=True, exist_ok=True)
    # A stale link WE own (points into the dest) for a skill no longer present.
    ours_stale = g / "gone"
    ours_stale.symlink_to(dest / ".claude/skills/gone")
    # A foreign real dir that must never be touched.
    (g / "foreign").mkdir()
    (g / "foreign/SKILL.md").write_text("not ours\n")

    m.do_link(cfg, _quiet(m))

    assert (g / "demo").is_symlink()  # desired link created
    assert not ours_stale.exists()  # our stale link pruned
    assert (g / "foreign/SKILL.md").exists()  # foreign left untouched


def test_link_cleans_up_abandoned_repo_scoped_pi(tmp_path: Path) -> None:
    """The reverted repo-scoped approach left <repo>/.pi/skills links; link removes them."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    cfg = _cfg(m, dest, ["pi"])
    m.do_compose(cfg, _quiet(m))
    # simulate the old repo-scoped link
    rs = dest / ".pi/skills"
    rs.mkdir(parents=True)
    (rs / "demo").symlink_to(dest / ".claude/skills/demo")

    m.do_link(cfg, _quiet(m))
    assert not (dest / ".pi/skills").exists()  # abandoned repo-scoped dir cleaned


# --- update (orchestration + idempotency) ----------------------------------


def test_update_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    # A minimal kit that ships the demo's common layers, so the public sweep keeps
    # them (a real destination's public/ layers are always kit-provided).
    kit = tmp_path / "kit"
    _write(
        kit / ".shared-llm/public/layers/skills/common/demo/description.md",
        "A demo skill.\n",
    )
    _write(
        kit / ".shared-llm/public/layers/skills/common/demo/practices.md",
        "COMMON practices body.\n",
    )
    m.__dict__["project_root"] = lambda: kit
    # Seed the hub so copy has something to propagate.
    _write(m.DEFAULT_SOURCE / "layers/llm/common/x.md", "hub common.\n")

    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    m.save_config(cfg)

    m.cmd_update(argparse.Namespace(verbose=False))

    # First run created the global links.
    assert (dest / ".claude/skills/demo/SKILL.md").exists()
    assert (home / ".pi/agent/skills/demo").is_symlink()
    assert (home / ".agents/skills/demo").is_symlink()

    # Second run: global reconcile is a clean no-op (nothing created/repointed/pruned).
    c = m._reconcile_global(
        home / ".pi/agent/skills",
        m._common_pi_skills(dest),
        [dest],
        m.RunLog(verbose=False),
    )
    assert c["create"] == 0 and c["repoint"] == 0 and c["prune"] == 0


PATTERN_ZERO_SHA256 = "2b460c00db8ff26a67bd83c99e42581e524607dcb6281d4478c7741690923a3d"


def _historical_public(tmp_path: Path, revision: str) -> Path:
    """Read pinned recipe data only; never run code from the historical checkout."""
    git = ["git", "-C", str(TOOLS.parent)]
    if subprocess.run(
        [*git, "cat-file", "-e", revision], capture_output=True
    ).returncode:
        pytest.skip(
            f"historical fixture {revision} unavailable in shallow/archive checkout"
        )
    data = subprocess.check_output(
        [
            *git,
            "archive",
            "--format=zip",
            revision,
            ".shared-llm/public/compose",
            ".shared-llm/public/layers",
        ]
    )
    root = tmp_path / revision
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(root)
    return root


def test_update_retires_original_pattern_zero(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    old = _historical_public(tmp_path, "903f01f86490d1a2392c125934e7e108f0103352")
    dest = tmp_path / "dest"
    composer = m.Composer(old, output_base=dest)
    recipes = old / ".shared-llm/public/compose/slash-commands/common/common"
    for name in ("upagent-pattern-0", "do-convert-pattern-0"):
        composer.compose_one(recipes / f"{name}.yaml")
    skill = dest / ".claude/skills/upagent-pattern-0"
    converter = dest / ".claude/skills/do-convert-pattern-0"
    assert (
        hashlib.sha256((skill / "SKILL.md").read_bytes()).hexdigest()
        == PATTERN_ZERO_SHA256
    )
    assert len(list((skill / "workflows").iterdir())) == 11
    edited = tmp_path / "edited"
    local = tmp_path / "local"
    changed = tmp_path / "changed"
    cfg = _cfg(m, dest, ["cc", "pi"])
    for repo in (edited, local, changed):
        shutil.copytree(dest, repo)
        cfg["destinations"].append({"path": str(repo), "harnesses": ["cc", "pi"]})
    _add_slash_skill(local, skill.name, "common")
    workflow = edited / skill.relative_to(dest) / "workflows/validate.md"
    workflow.write_text("mine\n")
    modified_converter = edited / converter.relative_to(dest) / "SKILL.md"
    modified_converter.write_text("mine\n")
    modified_skill = changed / skill.relative_to(dest) / "SKILL.md"
    modified_skill.write_text(modified_skill.read_text() + "local edits\n")
    # A routed Pi copy and a pre-routing copy can coexist after interruption.
    shutil.copytree(converter, dest / ".pi-skills" / converter.name)
    m.save_config(cfg)
    for _ in range(2):
        m.cmd_update(argparse.Namespace(verbose=False))
        assert not skill.exists()
        assert not converter.exists()
        assert not (dest / ".pi-skills" / converter.name).exists()
        assert modified_skill.read_text().endswith("local edits\n")
        assert len(list((modified_skill.parent / "workflows").iterdir())) == 11
        assert workflow.read_text() == modified_converter.read_text() == "mine\n"
        assert list(workflow.parent.iterdir()) == [workflow]
        replacement = local / skill.relative_to(dest)
        assert "upagent-pattern-0 body" in (replacement / "SKILL.md").read_text()
        assert len(list((replacement / "workflows").iterdir())) == 11


def test_update_retires_pre_manifest_runner_copies(tmp_path: Path) -> None:
    m = _load()
    home, dest = tmp_path / "home", tmp_path / "repo"
    _patch_home(m, home)
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    cfg["global"] = ["cc", "pi", "codex"]
    old = _historical_public(tmp_path, "0bc370e5fa822218eb635bb8d30a0b575a7690c4")
    composer = m.Composer(old, output_base=dest)
    recipes = old / ".shared-llm/public/compose"
    for name in ("phase-watchdog", "plan-lifecycle-watchdog"):
        composer.compose_one(recipes / f"agents/{name}.yaml")
    composer.compose_one(recipes / "slash-commands/common/common/herdr-run.yaml")
    agents = dest / ".claude/agents"
    skill = dest / ".claude/skills/herdr-run"
    for base in (".claude/agents", ".pi/agents"):
        shutil.copytree(agents, home / base)
    for base in (".claude/skills", ".agents/skills", ".pi/agent/skills"):
        shutil.copytree(skill, home / base / skill.name)
    _write(home / ".claude/skills/herdr-run/mine.txt", "keep")
    modified = home / ".pi/agents/phase-watchdog.md"
    modified.write_text(modified.read_text() + "local edits\n")
    # A legacy real home copy must not block a new destination link for a run.
    other = tmp_path / "other"
    _add_slash_skill(other, "herdr-run", "common")
    cfg["destinations"].append({"path": str(other), "harnesses": ["pi"]})
    m.save_config(cfg)
    for _ in range(2):
        m.cmd_update(argparse.Namespace(verbose=False))
        assert not skill.exists()
        for name in ("phase-watchdog.md", "plan-lifecycle-watchdog.md"):
            assert not (agents / name).exists()
            assert not (home / ".claude/agents" / name).exists()
        assert not (home / ".pi/agents/plan-lifecycle-watchdog.md").exists()
        assert modified.read_text().endswith("local edits\n")
        assert not (home / ".claude/skills/herdr-run/SKILL.md").exists()
        assert (home / ".claude/skills/herdr-run/mine.txt").read_text() == "keep"
        assert not (home / ".agents/skills/herdr-run").exists()
        assert (
            home / ".pi/agent/skills/herdr-run"
        ).resolve() == other / ".claude/skills/herdr-run"


def test_update_retires_only_owned_outputs(tmp_path: Path) -> None:
    m = _load()
    home, dest = tmp_path / "home", tmp_path / "repo"
    _patch_home(m, home)
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    cfg["global"] = ["cc", "pi", "codex"]
    for section in (cfg, cfg["destinations"][0]):
        section["upagent"] = {"offering_sets": ["standard"]}
    m.save_config(cfg)
    migrated = m.load_config()
    assert "upagent" not in migrated and "upagent" not in migrated["destinations"][0]

    # Substitute compact fixture bytes rather than shipping the old prompts.
    digest = hashlib.sha256(b"kit").hexdigest()
    owned = []
    for rel, hashes in m.RETIRED["outputs"].items():
        hashes.append(digest)
        output = dest / rel.replace(".claude/skills/do-", ".pi-skills/do-")
        _write(output, "kit")
        owned.append(output)
    assert len(owned) == 51  # 29 at retirement plus 22 earlier outputs.
    # Also pin the original digest in archive checkouts without the Git fixture.
    assert (
        PATTERN_ZERO_SHA256
        in m.RETIRED["outputs"][".claude/skills/upagent-pattern-0/SKILL.md"]
    )
    interrupted = dest / ".claude/skills/do-convert-pattern-10/SKILL.md"
    _write(interrupted, "kit")
    owned.append(interrupted)
    workflows = dest / ".claude/skills/upagent-pattern-10/workflows"
    for name, hashes in m.RETIRED["workflows"].items():
        hashes.append(digest)
        _write(workflows / name, "kit")
        owned.append(workflows / name)
    personal = [
        dest / ".claude/skills/cc-convert/SKILL.md",
        dest / ".pi-skills/do-convert/SKILL.md",
        dest / ".claude/agents/model-picker.md",
        dest / ".shared-llm/this_repo/extensions/common/upagent/offerings.yaml",
        workflows / "notes.md",
        home / ".claude/skills/hil/SKILL.md",
        home / ".pi/agent/agents/model-picker.md",
        home / ".local/state/herdr/upagent/history",
    ]
    for path in personal:
        _write(path, "mine")
    _add_slash_skill(dest, "phase-leader", "common")
    _add_slash_skill(dest, "do-convert-pattern-20", "common")
    local_pi = next(dest.rglob("do-convert-pattern-20.yaml"))
    local_pi.rename(local_pi.with_suffix(".yml"))
    pi_output = dest / ".pi-skills/do-convert-pattern-20/SKILL.md"
    owned.remove(pi_output)
    replacement = dest / ".claude/skills/phase-leader/SKILL.md"
    overlay = dest / ".shared-llm/this_repo"
    _write(overlay / "layers/local.md", "Repository-specific reporting.\n")
    _write(
        overlay / "compose/agents/plan-watchdog.yaml",
        "type: agent\nname: plan-watchdog\n"
        "description: .shared-llm/public/layers/agents/common/plan-adversary.description.md\n"
        "inputs:\n  - .shared-llm/public/layers/agents/common/plan-adversary.md\n"
        "  - .shared-llm/this_repo/layers/local.md\n"
        "output: .claude/agents/plan-watchdog.md\n",
    )
    local_agent = dest / ".claude/agents/plan-watchdog.md"
    external = dest / ".shared-llm/this_repo/mine.md"
    _write(external, "kit")
    foreign = dest / ".claude/agents/team-pulse.md"
    foreign.unlink()
    foreign.symlink_to(external)

    generated = m.generated_root()
    roster = generated / "extensions/common/upagent/offerings.yaml"
    _write(roster, "kit")
    old_skill = generated / "skills/upagent-run"
    old_agent = generated / "agents/intake-clerk.md"
    _write(old_skill / "SKILL.md", "kit")
    _write(old_agent, "kit")
    previous = m.HomeManifest()
    links = {
        home / ".claude/skills/upagent-run": old_skill,
        home / ".claude/agents/intake-clerk.md": old_agent,
    }
    for link, target in links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        previous.record_link(link, target)
    previous._write(_quiet(m))

    for _ in range(2):
        m.cmd_update(argparse.Namespace(verbose=False))
        for path in set(owned) - set(personal) - {replacement, local_agent, foreign}:
            assert not path.exists(), path
        assert "phase-leader body" in replacement.read_text()
        assert "Repository-specific reporting." in local_agent.read_text()
        assert (dest / ".claude/agents/plan-adversary.md").exists()
        assert foreign.is_symlink() and external.read_text() == "kit"
        assert not (home / ".pi/agent/skills/do-convert").is_symlink()
        assert (home / ".pi/agent/skills/do-convert-pattern-20").resolve() == pi_output.parent
        assert "do-convert-pattern-20 body" in pi_output.read_text()
        for path in personal:
            assert path.read_text() == "mine", path
        for path in [*links, old_skill, old_agent, roster]:
            assert not path.exists() and not path.is_symlink(), path


@pytest.mark.parametrize("field", ["description", "inputs", "catalog", "resources"])
def test_retired_public_layer_names_local_recipe_before_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "repo"
    m.save_config(_cfg(m, dest, ["cc"]))
    _add_slash_skill(dest, "local", "common")
    recipe = next(dest.rglob("local.yaml"))
    data = yaml.safe_load(recipe.read_text())
    ref = ".shared-llm/public/layers/slash-commands/common/common/upagent-pattern-10/"
    ref += "resources" if field == "resources" else "command.md"
    data[field] = [ref] if field == "inputs" else ref
    recipe.write_text(yaml.safe_dump(data))
    sentinel = dest / ref / "old" if field == "resources" else dest / ref
    _write(sentinel, "previous")
    with pytest.raises(SystemExit, match="preflight blocked"):
        m.cmd_update(argparse.Namespace(verbose=False))
    err = capsys.readouterr().err
    assert str(recipe) in err and "retired public input" in err
    assert sentinel.read_text() == "previous" and not m.DEFAULT_SOURCE.exists()


# --- global home-skill routing ---------------------------------------------


def test_global_routes_by_scope_and_excludes_do_star_from_cc(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": ["cc", "pi", "codex"],
        "destinations": [],
    }
    m.do_global(cfg, _quiet(m))

    cc = home / ".claude/skills"
    pi = home / ".pi/agent/skills"
    codex = home / ".agents/skills"

    # Convention skills go to all three.
    for base in (cc, pi, codex):
        assert (base / "python/SKILL.md").exists(), f"python missing from {base}"

    # Portable non-do-* command (qa) reaches cc, pi, codex.
    assert (cc / "qa/SKILL.md").exists()
    assert (pi / "qa/SKILL.md").exists()

    assert (codex / "qa/SKILL.md").exists()
    assert (cc / "codex-delegate/SKILL.md").exists()
    assert not (pi / "codex-delegate").exists()
    assert not (codex / "codex-delegate").exists()
    assert m._global_targets_for("common", "do-example") == {"pi"}
    assert m._global_targets_for("claude", "cc-example") == {"cc"}


def test_global_respects_configured_harness_subset(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    # Only pi configured globally — nothing should land in cc or codex home dirs.
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["pi"], "destinations": []}
    m.do_global(cfg, _quiet(m))
    assert (home / ".pi/agent/skills/python/SKILL.md").exists()
    assert not (home / ".claude/skills/python").exists()
    assert not (home / ".agents/skills/python").exists()


def test_global_leaves_foreign_and_divergent_untouched(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cc = home / ".claude/skills"
    # A divergent real dir at qa: must be left untouched (not ours).
    _write(cc / "qa/SKILL.md", "MY OWN qa skill — do not overwrite.\n")
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global(cfg, _quiet(m))
    assert (cc / "qa/SKILL.md").read_text() == "MY OWN qa skill — do not overwrite.\n"


def test_do_star_is_pi_only_cc_star_is_claude_only(tmp_path: Path) -> None:
    """The core routing rule: do-* -> Pi only (out of Claude's .claude/skills),
    cc-* -> Claude only (never Pi/codex), common -> both."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)  # 'demo' = common
    _add_slash_skill(dest, "do-plan-and-grill", "common")  # do-* (recipe scope common)
    _add_slash_skill(dest, "do-loop", "claude")  # do-* even if recipe is claude-scoped
    _add_slash_skill(dest, "cc-plan-and-grill", "claude")  # cc-*
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    cs = dest / ".claude/skills"
    pi = home / ".pi/agent/skills"
    codex = home / ".agents/skills"

    # Claude Code (.claude/skills): cc-* + common present, NO do-*
    assert (cs / "cc-plan-and-grill/SKILL.md").exists()
    assert (cs / "demo/SKILL.md").exists()
    assert not (cs / "do-plan-and-grill").exists(), (
        "do-* must be routed OUT of Claude's dir"
    )
    assert not (cs / "do-loop").exists()
    # do-* routed to the Pi-only source dir
    assert (dest / ".pi-skills/do-plan-and-grill/SKILL.md").exists()
    assert (dest / ".pi-skills/do-loop/SKILL.md").exists()

    # Pi: do-* + common, NO cc-*
    assert (pi / "do-plan-and-grill").is_symlink()
    assert (pi / "do-loop").is_symlink()
    assert (pi / "demo").is_symlink()
    assert not (pi / "cc-plan-and-grill").exists(), "cc-* must never reach Pi"

    # Codex: common only, no do-* (Pi-only) and no cc-* (Claude-only)
    assert (codex / "demo").is_symlink()
    assert not (codex / "do-plan-and-grill").exists()
    assert not (codex / "cc-plan-and-grill").exists()


def test_rexhub_skill_composes_and_links_to_every_harness(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    dest.mkdir()
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])

    m.do_copy(cfg, _quiet(m))
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    skill = (dest / ".claude/skills/rexhub/SKILL.md").read_text()
    assert skill.startswith("---\nname: rexhub\n")
    command = "~/.shared-llm/generated/extensions/common/rexhub/rexhub.py"
    for step in ("submit", "wait", "check", "closeout", "finish", "ls"):
        assert f"{command} {step}" in skill
        assert f"rexhub {step}" not in skill
    assert "rex skill setup" in skill and ".local/bin" not in skill
    for fact in ("2.1.295", "rust-v0.163.0", "1.1.0", "dotfiles", "rex capture"):
        assert fact in skill
    for base in (".pi/agent/skills", ".agents/skills"):
        link = home / base / "rexhub"
        assert link.is_symlink() and (link / "SKILL.md").read_text() == skill


def test_upagenthub_skill_composes_and_links(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    dest.mkdir()
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    m.do_copy(cfg, _quiet(m))
    m.do_compose(cfg, _quiet(m))
    skill = dest / ".claude/skills/upagenthub/SKILL.md"
    text = skill.read_text()
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))
    assert skill.read_text() == text and text.startswith("---\nname: upagenthub\n")
    for command in ("submit", "wait", "check", "continue", "closeout", "finish", "ls"):
        assert f"~/.shared-llm/generated/extensions/common/upagenthub/upagenthub.py {command}" in text
    assert "--mode interactive" in text and "--keep --stop" in text
    for base in (".pi/agent/skills", ".agents/skills"):
        assert (home / base / "upagenthub/SKILL.md").read_text() == text


def test_rexhub_global_skill_reaches_every_harness(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    m.do_global_flow({"global": ["cc", "pi", "codex"], "destinations": []}, _quiet(m))

    for base in (".claude/skills", ".pi/agent/skills", ".agents/skills"):
        link = home / base / "rexhub"
        assert link.is_symlink()
        assert (link / "SKILL.md").read_text().startswith("---\nname: rexhub\n")


def test_repo_pi_front_door_overrides_portable_do_recipe(tmp_path: Path) -> None:
    """The repository Pi front door is the final output when it replaces a portable do-* recipe."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    shared = dest / ".shared-llm"
    public_base = "public/layers/slash-commands/common/common/do-full"
    _write(shared / f"{public_base}/description.md", "portable description\n")
    _write(shared / f"{public_base}/command.md", "PORTABLE PI FRONT DOOR\n")
    _write(
        shared / "public/compose/slash-commands/common/common/do-full.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": "do-full",
                "description": f".shared-llm/{public_base}/description.md",
                "inputs": [f".shared-llm/{public_base}/command.md"],
                "output": ".claude/skills/do-full/SKILL.md",
            },
            sort_keys=False,
        ),
    )
    _add_slash_skill(dest, "do-full", "pi")
    cfg = _cfg(m, dest, ["pi"])

    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    pi_front_door = dest / ".pi-skills/do-full/SKILL.md"
    assert pi_front_door.exists()
    assert "do-full body" in pi_front_door.read_text()
    assert "PORTABLE PI FRONT DOOR" not in pi_front_door.read_text()
    assert not (dest / ".claude/skills/do-full").exists()
    assert m.harness_of(dest, "do-full") == "pi"
    assert (
        home / ".pi/agent/skills/do-full"
    ).resolve() == pi_front_door.parent.resolve()


def test_route_do_skills_prunes_removed_command_output(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_slash_skill(dest, "do-kept", "common")
    m.do_compose(_cfg(m, dest, ["pi"]), _quiet(m))
    stale = dest / ".pi-skills/do-retired/SKILL.md"
    _write(stale, "stale\n")

    m._route_do_skills(dest, _quiet(m))

    assert (dest / ".pi-skills/do-kept/SKILL.md").exists()
    assert not stale.exists(), "removed do-* output must not remain routable by Pi"


def test_compose_prunes_removed_cc_command_output(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_slash_skill(dest, "cc-kept", "claude")
    stale = dest / ".claude/skills/cc-retired/SKILL.md"
    _write(stale, "stale\n")

    m.do_compose(_cfg(m, dest, ["cc"]), _quiet(m))

    assert (dest / ".claude/skills/cc-kept/SKILL.md").exists()
    assert not stale.exists(), (
        "removed cc-* output must not remain discoverable by Claude Code"
    )


def test_common_local_commands_reach_pi_and_codex(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_slash_skill(dest, "local-format", "common")
    _add_slash_skill(dest, "local-check", "common")
    cfg = _cfg(m, dest, ["pi", "codex"])

    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    pi = home / ".pi/agent/skills"
    codex = home / ".agents/skills"
    for name in ("local-format", "local-check"):
        assert (pi / name).is_symlink()
        assert (codex / name).is_symlink()


def test_check_passes_after_update_and_fails_on_violation(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_slash_skill(dest, "do-loop", "claude")
    _add_slash_skill(dest, "cc-loop", "claude")
    cfg = _cfg(m, dest, ["cc", "pi", "codex"])
    m.do_compose(cfg, _quiet(m))
    m.do_link(cfg, _quiet(m))

    assert m.do_check(cfg, _quiet(m)) is True  # invariants hold after a clean update

    # Inject a violation: a do-* leaks into Claude's .claude/skills.
    _write(dest / ".claude/skills/do-sneaky/SKILL.md", "---\nname: do-sneaky\n---\n")
    assert m.do_check(cfg, _quiet(m)) is False


# --- global home runtime (agents + claude/pi runtime) ----------------------


def test_home_runtime_copies_agents_and_excludes_codex(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": ["cc", "pi", "codex"],
        "destinations": [],
    }
    m.do_home_runtime(cfg, _quiet(m))

    # Generic agents land in the cc + pi home agent dirs (a known persona: backend).
    assert (home / ".claude/agents/backend.md").exists()
    # Pi reads personas from inside its config dir, not from ~/.pi/agents.
    assert (home / ".pi/agent/agents/backend.md").exists()
    assert not (home / ".pi/agents").exists()
    # Codex has no user-agent dir — never invented.
    assert not (home / ".codex/agents").exists()
    assert not (home / ".agents/agents").exists()


def test_home_runtime_migrates_legacy_pi_agents_dir(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc", "pi"], "destinations": []}

    # First run populates the new dir; seed the legacy dir the way the old engine
    # did — a byte-identical copy of a composed agent plus a persona symlink.
    m.do_home_runtime(cfg, _quiet(m))
    legacy = home / ".pi/agents"
    legacy.mkdir(parents=True)
    (legacy / "backend.md").write_bytes(
        (home / ".pi/agent/agents/backend.md").read_bytes()
    )
    persona = (
        m.project_root() / ".shared-llm/public/llm/pi/common/agents/doc-reviewer.md"
    )
    (legacy / "doc-reviewer.md").symlink_to(persona)
    # A DIVERGENT same-name file: qa IS a composed persona, but this copy has been
    # hand-edited and no longer matches the staged output. Nothing proves the kit
    # wrote these bytes, so migration must PRESERVE it — deleting on a name match
    # alone would be irreversible data loss.
    divergent = "---\nname: qa\ndescription: hand-edited local override\n---\n"
    (legacy / "qa.md").write_text(divergent)
    assert (legacy / "qa.md").read_text() != (
        home / ".pi/agent/agents/qa.md"
    ).read_text()
    (legacy / "someone-elses.md").write_text("---\nname: someone-elses\n---\n")

    m.do_home_runtime(cfg, _quiet(m))

    # Provably-ours entries are gone: the byte-identical copy and the kit symlink.
    assert not (legacy / "backend.md").exists()
    assert not (legacy / "doc-reviewer.md").is_symlink()
    # The divergent same-name file is PRESERVED, untouched — the data-loss guard:
    # a name match alone must never delete a file whose bytes we did not write.
    assert (legacy / "qa.md").exists()
    assert (legacy / "qa.md").read_text() == divergent
    # A genuinely foreign file (a name the kit does not compose) survives too.
    assert (legacy / "someone-elses.md").exists()
    # Because divergent/foreign files remain, the legacy dir is NOT removed.
    assert legacy.is_dir()

    # Once the user clears the preserved files, the next run removes the empty dir.
    (legacy / "qa.md").unlink()
    (legacy / "someone-elses.md").unlink()
    m.do_home_runtime(cfg, _quiet(m))
    assert not legacy.exists()


def test_rose_theme_has_complete_valid_color_map() -> None:
    theme_path = (
        HARNESS.parent.parent / ".shared-llm/public/llm/pi/common/themes/rose.json"
    )
    theme = json.loads(theme_path.read_text())
    required = {
        "accent",
        "border",
        "borderAccent",
        "borderMuted",
        "success",
        "error",
        "warning",
        "muted",
        "dim",
        "text",
        "thinkingText",
        "selectedBg",
        "userMessageBg",
        "userMessageText",
        "customMessageBg",
        "customMessageText",
        "customMessageLabel",
        "toolPendingBg",
        "toolSuccessBg",
        "toolErrorBg",
        "toolTitle",
        "toolOutput",
        "mdHeading",
        "mdLink",
        "mdLinkUrl",
        "mdCode",
        "mdCodeBlock",
        "mdCodeBlockBorder",
        "mdQuote",
        "mdQuoteBorder",
        "mdHr",
        "mdListBullet",
        "toolDiffAdded",
        "toolDiffRemoved",
        "toolDiffContext",
        "syntaxComment",
        "syntaxKeyword",
        "syntaxFunction",
        "syntaxVariable",
        "syntaxString",
        "syntaxNumber",
        "syntaxType",
        "syntaxOperator",
        "syntaxPunctuation",
        "thinkingOff",
        "thinkingMinimal",
        "thinkingLow",
        "thinkingMedium",
        "thinkingHigh",
        "thinkingXhigh",
        "bashMode",
    }
    optional = {
        "scrollbarTrack",
        "scrollbarThumb",
        "searchMatchBg",
        "searchMatchText",
        "thinkingMax",
    }
    assert theme["name"] == theme_path.stem == "rose"
    assert set(theme["colors"]) == required | optional

    variables = theme["vars"]
    assert all(re.fullmatch(r"#[0-9a-fA-F]{6}", value) for value in variables.values())
    for value in [*theme["colors"].values(), *theme["export"].values()]:
        assert (
            value == "" or value in variables or re.fullmatch(r"#[0-9a-fA-F]{6}", value)
        )

    license_text = theme_path.with_name("ROSE-PINE-LICENSE.txt").read_text()
    assert "Copyright (c) 2023 Rosé Pine" in license_text
    assert "Permission is hereby granted" in license_text


def test_home_runtime_installs_claude_and_pi_runtime(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc", "pi"], "destinations": []}
    m.do_home_runtime(cfg, _quiet(m))

    # Claude settings scaffolded from template.
    assert (home / ".claude/settings.json").exists()
    # Pi extensions symlinked into ~/.pi/agent/extensions.
    compact_ext = home / ".pi/agent/extensions/auto-compact.ts"
    provider_policy_ext = home / ".pi/agent/extensions/disable-amazon-bedrock.ts"
    assert compact_ext.is_symlink()
    assert provider_policy_ext.is_symlink()
    # Pi themes use the same durable generated-copy deployment as extensions.
    rose = home / ".pi/agent/themes/rose.json"
    generated_rose = home / ".shared-llm/generated/pi/themes/rose.json"
    assert rose.is_symlink()
    assert rose.resolve() == generated_rose.resolve()
    assert (
        generated_rose.read_bytes()
        == (
            m.project_root() / ".shared-llm/public/llm/pi/common/themes/rose.json"
        ).read_bytes()
    )
    assert json.loads(rose.read_text())["name"] == "rose"
    # Pi settings scaffolded.
    assert (home / ".pi/agent/settings.json").exists()


def test_home_runtime_reconciles_managed_herdr_config(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["pi"], "destinations": []}

    m.do_home_runtime(cfg, _quiet(m))
    target = home / ".config/herdr/config.toml"
    assert target.is_symlink()
    # The link points at the DURABLE generated copy, never at the repo checkout,
    # so a moved or deleted kit clone cannot break the user's runtime.
    generated = home / ".shared-llm/generated/herdr-config.toml"
    assert target.resolve() == generated.resolve()
    assert (
        generated.read_bytes() == (m.project_root() / "herdr-config.toml").read_bytes()
    )

    counts = m.reconcile(
        m.plan_herdr_config(m.project_root()),
        m.repo_family(m.project_root()),
        plan_only=False,
        force=False,
        repo_root=m.project_root(),
    )
    assert counts["create"] == counts["repoint"] == counts["prune"] == 0


def test_herdr_config_preserves_foreign_destination(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    target = home / ".config/herdr/config.toml"
    _write(target, "mine = true\n")

    counts = m.reconcile(
        m.plan_herdr_config(m.project_root()),
        m.repo_family(m.project_root()),
        plan_only=False,
        force=False,
        repo_root=m.project_root(),
    )
    assert target.read_text() == "mine = true\n"
    assert counts["skip-foreign"] == 1


def test_herdr_config_repoints_and_prunes_managed_stale_link(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    kit = tmp_path / "kit"
    source = kit / "herdr-config.toml"
    _write(source, "onboarding = false\n")
    target = home / ".config/herdr/config.toml"
    target.parent.mkdir(parents=True)
    # The pre-decoupling deployment: a link straight at the kit's own managed
    # path. It is ours, so this run repoints it at the durable generated copy.
    target.symlink_to(source)

    counts = m.reconcile(
        m.plan_herdr_config(kit),
        m.repo_family(kit),
        plan_only=False,
        force=False,
        repo_root=kit,
    )
    generated = home / ".shared-llm/generated/herdr-config.toml"
    assert target.resolve() == generated.resolve()
    assert generated.read_bytes() == source.read_bytes()
    assert counts["repoint"] == 1

    source.unlink()
    counts = m.reconcile(
        m.plan_herdr_config(kit),
        m.repo_family(kit),
        plan_only=False,
        force=False,
        repo_root=kit,
    )
    assert not target.exists() and not target.is_symlink()
    assert counts["prune"] == 1


def test_home_runtime_exclude_by_source_path_skips_install(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    # Baseline: without exclude, hooks + statusline install.
    base_cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": ["cc"],
        "destinations": [],
        "exclude": [],
    }
    m.do_home_runtime(base_cfg, _quiet(m))
    assert (home / ".claude/statusline.sh").exists()
    hooks_dir = home / ".claude/hooks"
    assert hooks_dir.is_dir() and any(hooks_dir.iterdir()), (
        "hooks should install without exclude"
    )

    # Now a fresh home WITH hooks excluded by source path.
    home2 = tmp_path / "home2"
    _patch_home(m, home2)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": ["cc"],
        "destinations": [],
        "exclude": ["llm/claude/common/hooks"],
    }
    m.do_home_runtime(cfg, _quiet(m))
    # hooks skipped, statusline still installed (not excluded)
    assert not (home2 / ".claude/hooks").exists() or not any(
        (home2 / ".claude/hooks").iterdir()
    )
    assert (home2 / ".claude/statusline.sh").exists()


def test_home_runtime_exclude_drops_pi_extension(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": ["pi"],
        "destinations": [],
        "exclude": ["llm/pi/common/extensions/auto-compact.ts"],
    }
    m.do_home_runtime(cfg, _quiet(m))
    # auto-compact.ts excluded, but other extensions still linked (dir not empty)
    ext = home / ".pi/agent/extensions"
    assert not (ext / "auto-compact.ts").exists(), "excluded extension must not be linked"
    assert ext.is_dir() and any(ext.iterdir()), "other extensions still install"


def test_home_runtime_scaffold_never_clobbers_existing_settings(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    _write(home / ".claude/settings.json", '{"mine": true}\n')
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_home_runtime(cfg, _quiet(m))
    # Existing settings preserved verbatim.
    assert (home / ".claude/settings.json").read_text() == '{"mine": true}\n'


# --- public sweep / this_repo isolation ------------------------------------


def test_public_layers_swept_and_this_repo_untouched(tmp_path: Path) -> None:
    """copy sweeps public/layers/ wholesale (a layer the hub no longer ships is
    pruned) and never prunes anything under this_repo/."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    # Empty kit so the recipe sync is a no-op — isolate the layer sweep.
    empty_kit = tmp_path / "emptykit"
    (empty_kit / ".shared-llm").mkdir(parents=True)
    m.__dict__["project_root"] = lambda: empty_kit
    cfg = _cfg(m, dest, ["cc"])

    hub = m.DEFAULT_SOURCE
    _write(hub / "layers/skills/common/demo/practices.md", "hub practices\n")
    # A stale public layer the hub does NOT ship → must be swept.
    _write(dest / ".shared-llm/public/layers/skills/common/stale/old.md", "STALE\n")

    m.do_copy(cfg, _quiet(m))

    assert not (
        dest / ".shared-llm/public/layers/skills/common/stale/old.md"
    ).exists(), "stale public layer not swept"
    # this_repo layer untouched by the sweep.
    assert (
        dest / ".shared-llm/this_repo/layers/skills/this_repo/demo.md"
    ).read_text() == "THIS_REPO overlay body.\n"


# --- build-time placeholder fill -------------------------------------------


def _scaffold_placeholder_dest(dest: Path, *, template: bool = False) -> None:
    """A destination whose composed skill pulls a public/ layer carrying a
    {{PROJECT_NAME}} placeholder. With `template`, the body layer is a TEMPLATE.*
    stub under this_repo/ (exempt from the unfilled check)."""
    s = dest / ".shared-llm"
    _write(
        s / "public/layers/skills/common/tok/description.md",
        "desc for {{PROJECT_NAME}}\n",
    )
    if template:
        body = ".shared-llm/this_repo/layers/skills/this_repo/TEMPLATE.tok.md"
        _write(
            s / "this_repo/layers/skills/this_repo/TEMPLATE.tok.md",
            "Fill {{PROJECT_NAME}} here.\n",
        )
    else:
        body = ".shared-llm/public/layers/skills/common/tok/practices.md"
        _write(
            s / "public/layers/skills/common/tok/practices.md",
            "Build {{PROJECT_NAME}} the right way.\n",
        )
    _write(
        s / "this_repo/compose/skills/tok.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": "tok",
                "description": ".shared-llm/public/layers/skills/common/tok/description.md",
                "inputs": [body],
                "output": ".claude/skills/tok/SKILL.md",
            },
            sort_keys=False,
        ),
    )


def test_placeholder_filled_from_config(tmp_path: Path) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_placeholder_dest(dest)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": [],
        "destinations": [
            {
                "path": str(dest),
                "harnesses": ["cc"],
                "placeholders": {"PROJECT_NAME": "Acme"},
            }
        ],
    }
    m.do_compose(cfg, _quiet(m))
    out = (dest / ".claude/skills/tok/SKILL.md").read_text()
    assert "Build Acme the right way." in out  # body filled
    assert "description: desc for Acme" in out  # frontmatter description filled
    assert "{{PROJECT_NAME}}" not in out


def test_unfilled_placeholder_fails_loud(tmp_path: Path, capsys) -> None:
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_placeholder_dest(dest)
    # No placeholders map → {{PROJECT_NAME}} cannot be filled.
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": [],
        "destinations": [{"path": str(dest), "harnesses": ["cc"]}],
    }
    with pytest.raises(SystemExit) as error:
        m.do_compose(cfg, _quiet(m))
    assert error.value.code not in (0, None)
    err = capsys.readouterr().err
    assert "PROJECT_NAME" in err
    assert "tok/SKILL.md" in err
    # No partial/garbage output written for the failing recipe.
    assert not (dest / ".claude/skills/tok/SKILL.md").exists()


def test_template_input_exempt_from_placeholder_check(tmp_path: Path) -> None:
    """A recipe pulling a TEMPLATE.* stub is exempt — it composes without failing,
    leaving the placeholder in place (the kit's deliberately-unfilled convention)."""
    m = _load()
    _patch_home(m, tmp_path / "home")
    dest = tmp_path / "dest"
    _scaffold_placeholder_dest(dest, template=True)
    cfg = {
        "source": str(m.DEFAULT_SOURCE),
        "global": [],
        "destinations": [{"path": str(dest), "harnesses": ["cc"]}],
    }
    m.do_compose(cfg, _quiet(m))  # must NOT raise
    out = (dest / ".claude/skills/tok/SKILL.md").read_text()
    assert "{{PROJECT_NAME}}" in out  # left unfilled, exempt


if __name__ == "__main__":
    import subprocess

    sys.exit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))


# --- durable generated tree + manifest safety ------------------------------


def test_no_home_link_targets_the_repo_checkout(tmp_path: Path) -> None:
    """Full decoupling: every home symlink resolves into ~/.shared-llm/generated,
    never into the kit checkout — a moved or deleted clone cannot break the
    user's runtime."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc", "pi"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))

    kit = str(m.project_root())
    generated = home / ".shared-llm/generated"
    checked = 0
    for base in (home / ".claude", home / ".pi", home / ".agents", home / ".config"):
        if not base.is_dir():
            continue
        for entry in base.rglob("*"):
            if not entry.is_symlink():
                continue
            checked += 1
            resolved = entry.resolve()
            assert not str(resolved).startswith(kit + "/"), f"{entry} -> {resolved}"
            assert resolved.is_relative_to(generated.resolve()), f"{entry}"
    assert checked, "expected home symlinks to exist"
    # The whole pieces are COPIES under the generated tree, not links out of it.
    assert (generated / "claude/statusline.sh").is_file()
    assert any((generated / "pi/extensions").iterdir())
    assert (generated / "pi/agents/doc-reviewer.md").is_file()
    assert (generated / "pi/themes/rose.json").is_file()


def test_ownership_is_resolved_path_not_substring(tmp_path: Path) -> None:
    """A foreign path that merely SPELLS the generated marker is not ours."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    decoy = tmp_path / "foreign/.shared-llm/generated/x"
    _write(decoy, "not ours\n")
    link = home / "decoy-link"
    link.symlink_to(decoy)
    assert m._link_points_generated(link) is False

    real = home / ".shared-llm/generated/skills/thing"
    _write(real / "SKILL.md", "ours\n")
    ours = home / "ours-link"
    ours.symlink_to(real)
    assert m._link_points_generated(ours) is True

    # A DANGLING link into our generated tree is still ours (so it is prunable).
    dangling = home / "dangling-link"
    dangling.symlink_to(home / ".shared-llm/generated/skills/gone")
    assert m._link_points_generated(dangling) is True


def test_retired_recipe_output_is_not_resurrected_from_staging(tmp_path: Path) -> None:
    """Compose staging is cumulative on disk; an output left by a retired recipe
    must not be read back as current and redeployed."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))

    staging = m.project_root() / "examples"
    _write(staging / ".claude/agents/retired-agent.md", "---\nname: retired\n---\n")
    _write(staging / ".claude/skills/retired-skill/SKILL.md", "---\nname: r\n---\n")

    m.do_global_flow(cfg, _quiet(m))
    assert not (home / ".claude/agents/retired-agent.md").exists()
    assert not (home / ".claude/skills/retired-skill").exists()


def test_empty_global_list_prunes_previous_deployment(tmp_path: Path) -> None:
    """Empty `global:` means an empty desired set — everything previously
    deployed is pruned, identically across every entry point."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))
    agent = home / ".claude/agents/backend.md"
    skill = home / ".claude/skills/python"
    assert agent.is_symlink() and skill.is_symlink()

    m.do_global_flow({**cfg, "global": []}, _quiet(m))
    assert not agent.exists() and not agent.is_symlink()
    assert not skill.exists() and not skill.is_symlink()
    # Settings are mutable and user-owned — never destructively pruned.
    assert (home / ".claude/settings.json").is_file()


def test_unreadable_manifest_prunes_nothing(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))
    agent = home / ".claude/agents/backend.md"
    assert agent.is_symlink()

    _write(m.manifest_path(), "{not json")
    m.do_global_flow({**cfg, "global": []}, _quiet(m))
    # Fail closed: an untrustworthy manifest deletes nothing this run...
    assert agent.is_symlink()
    # ...but a fresh, valid manifest is written so the next run prunes normally.
    import json as _json

    assert _json.loads(m.manifest_path().read_text())["version"] == 1
    # Tracking resumes on the next run that deploys, so a later retirement prunes.
    m.do_global_flow(cfg, _quiet(m))
    m.do_global_flow({**cfg, "global": []}, _quiet(m))
    assert not agent.is_symlink()


def test_preexisting_settings_are_never_adopted_or_deleted(tmp_path: Path) -> None:
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    _write(home / ".claude/settings.json", '{"mine": true}\n')
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))
    import json as _json

    recorded = _json.loads(m.manifest_path().read_text())["paths"]
    assert str(home / ".claude/settings.json") not in recorded

    # A settings file we DID create is recorded, survives the user editing it,
    # and keeps its original deployment hash rather than the mutated bytes.
    home2 = tmp_path / "home2"
    _patch_home(m, home2)
    m.do_global_flow(cfg, _quiet(m))
    settings = home2 / ".claude/settings.json"
    original = _json.loads(m.manifest_path().read_text())["paths"][str(settings)]
    assert original["kind"] == "settings"
    settings.write_text('{"edited": true}\n')
    m.do_global_flow({**cfg, "global": []}, _quiet(m))
    assert settings.read_text() == '{"edited": true}\n'
    after = _json.loads(m.manifest_path().read_text())["paths"][str(settings)]
    assert after["sha256"] == original["sha256"]


def test_generated_sources_survive_a_run_with_only_foreign_targets(
    tmp_path: Path,
) -> None:
    """Retention follows the DESIRED recipe set, not successful deployment, so a
    run whose home targets are all foreign does not churn the generated tree."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    # A divergent real dir at every home skill target: nothing can be deployed.
    _write(home / ".claude/skills/python/SKILL.md", "mine\n")
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))
    generated = home / ".shared-llm/generated/skills/python"
    assert generated.is_dir()
    m.do_global_flow(cfg, _quiet(m))
    assert generated.is_dir()


# --- destination vs global ownership ---------------------------------------


def _add_common_skill(dest: Path, name: str) -> None:
    """A repo-owned common-scope skill under an arbitrary name, so a destination
    can want a name the global home flow also deploys."""
    s = dest / ".shared-llm"
    _write(s / f"this_repo/layers/skills/this_repo/{name}.md", f"{name} body\n")
    _write(
        s / f"this_repo/compose/skills/{name}.yaml",
        yaml.safe_dump(
            {
                "type": "skill",
                "name": name,
                "description": f".shared-llm/this_repo/layers/skills/this_repo/{name}.md",
                "inputs": [f".shared-llm/this_repo/layers/skills/this_repo/{name}.md"],
                "output": f".claude/skills/{name}/SKILL.md",
            },
            sort_keys=False,
        ),
    )


@pytest.mark.parametrize(
    "harness, skill_dir",
    [("pi", ".pi/agent/skills"), ("codex", ".agents/skills")],
)
def test_destination_takes_over_a_name_the_global_flow_deployed(
    tmp_path: Path, harness: str, skill_dir: str
) -> None:
    """A destination that wants a skill name the global flow currently owns takes
    it (destination wins), in ONE update — the generated link must not be judged
    foreign by the link step and then deleted as stale by the global step, which
    left the name with no link at all until a second update."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    target = home / skill_dir / "python"

    # A global run owns the name, pointing into the generated tree.
    m.do_global_flow(
        {"source": str(m.DEFAULT_SOURCE), "global": [harness], "destinations": []},
        _quiet(m),
    )
    assert target.is_symlink()
    assert target.resolve().is_relative_to((home / ".shared-llm/generated").resolve())

    # Now a destination wants its own `python`, and global is emptied.
    dest = tmp_path / "dest"
    _scaffold_dest(dest)
    _add_common_skill(dest, "python")
    cfg = _cfg(m, dest, [harness])
    log = _quiet(m)
    m.do_compose(cfg, log)
    # Exactly what cmd_update does: both home-link steps under one lock.
    with m.home_lock(log):
        m.do_link(cfg, log)
        m.do_global_flow(cfg, log, lock_held=True)

    assert target.is_symlink(), "the destination's skill must still be linked"
    assert target.resolve() == (dest / ".claude/skills/python").resolve()
    # The retired generated source is gone, and nothing points at it.
    assert not (home / ".shared-llm/generated/skills/python").exists()


def test_disabling_a_harness_retires_its_whole_generated_pieces(
    tmp_path: Path,
) -> None:
    """Emptying `global:` retires the whole pieces too — hooks, statusline, Pi
    extensions, personas, themes, and herdr config — not just skills and agents."""
    m = _load()
    home = tmp_path / "home"
    _patch_home(m, home)
    cfg = {"source": str(m.DEFAULT_SOURCE), "global": ["cc", "pi"], "destinations": []}
    m.do_global_flow(cfg, _quiet(m))

    gen = home / ".shared-llm/generated"
    pieces = [
        gen / "claude/hooks",
        gen / "claude/statusline.sh",
        gen / "pi/extensions",
        gen / "pi/agents",
        gen / "pi/themes",
        gen / "herdr-config.toml",
        gen / "extensions/common/rexhub/rexhub.py",
        gen / "extensions/common/hubcore.py",
        gen / "extensions/common/upagenthub/upagenthub.py",
        gen / "extensions/common/upagenthub/preview.py",
        gen / "extensions/common/upagenthub/runner.py",
        gen / "extensions/common/upagenthub/visible.py",
    ]
    assert all(p.exists() for p in pieces), "baseline: every whole piece deployed"

    m.do_global_flow({**cfg, "global": []}, _quiet(m))
    for p in pieces:
        if p.is_dir():
            assert sorted(p.iterdir()) == [], f"{p} still holds generated sources"
        else:
            assert not p.exists(), f"{p} survived the retirement"
    # And no home link survives pointing at any of it.
    for base in (home / ".claude", home / ".pi", home / ".config"):
        if not base.is_dir():
            continue
        for entry in base.rglob("*"):
            assert not entry.is_symlink(), f"{entry} should have been pruned"
