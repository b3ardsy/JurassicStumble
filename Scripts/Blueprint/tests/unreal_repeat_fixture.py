"""Reuse the old disposable actor to seed, apply, save and replay a guarded cleanup."""

from pathlib import Path
import json
import os
import sys

import unreal

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from graph_guard import analyze, duplicates, project_cleanup, require_match, write_json
from unreal_graph_guard import apply_disposable_cleanup, snapshot_blueprint


ASSET = "/Game/BP_GraphGuardFixture.BP_GraphGuardFixture"
GRAPH = ASSET + ":CalculateHitVelocity"


def dirty():
    editor = unreal.EditorLoadingAndSavingUtils
    return sorted(p.get_path_name() for p in editor.get_dirty_content_packages() + editor.get_dirty_map_packages())


def main():
    project = Path(os.environ["JT_GUARD_FIXTURE"]).resolve()
    out = Path(os.environ["JT_GUARD_EVIDENCE"])
    stage = os.environ["JT_GUARD_STAGE"]
    actual = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_dir())).resolve()
    if actual != project or actual.name != "GuardFixture":
        raise RuntimeError(f"Refusing to run the mutation test in {actual}")
    bp = unreal.load_asset(ASSET)
    before_dirty = dirty()
    original = snapshot_blueprint(bp)
    if dirty() != before_dirty:
        raise RuntimeError("Snapshot changed the dirty set.")
    plan = out / "NATIVE_GUARD_PLAN.json"
    if stage == "apply":
        from editor_toolset.toolsets.blueprint import BlueprintTools

        original_nodes = original["graphs"][GRAPH]["nodes"]
        if len(original_nodes) != 4:
            raise RuntimeError("Expected the reused four-node saved fixture.")
        graph = next(g for g in unreal.BlueprintEditorLibrary.list_graphs(bp) if g.get_path_name() == GRAPH)
        # Seed the tested hazard through the stock writer, on a copied fixture.
        original_dsl = BlueprintTools.read_graph_dsl(graph)
        BlueprintTools.write_graph_dsl(graph, original_dsl)
        baseline = snapshot_blueprint(bp)
        detail = analyze(baseline["graphs"][GRAPH])
        nodes = baseline["graphs"][GRAPH]["nodes"]
        approved = {n["guid"] for name, n in nodes.items() if name not in detail["live"]}
        groups = duplicates(baseline["graphs"][GRAPH])
        if len(nodes) != 7 or len(approved) != 3 or not groups or detail["issues"]:
            raise RuntimeError(f"Fixture did not reproduce the seven-node duplicate: {len(nodes)}, {approved}, {groups}, {detail}")
        expected = project_cleanup(baseline, GRAPH, approved)
        first = apply_disposable_cleanup(bp, baseline, GRAPH, approved, project)
        second = apply_disposable_cleanup(bp, baseline, GRAPH, approved, project)
        if not first["mutated"] or second["mutated"]:
            raise RuntimeError("Expected first mutation and an immediate no-op repeat.")
        unreal.BlueprintEditorLibrary.compile_blueprint(bp)
        compiled = snapshot_blueprint(bp)
        compilation = str(bp.get_editor_property("status"))
        if "BS_UP_TO_DATE:" not in compilation:
            raise RuntimeError(f"Compiler status is {compilation}")
        post_compile = require_match(expected, compiled)
        if not unreal.EditorAssetLibrary.save_asset(ASSET, only_if_is_dirty=False):
            raise RuntimeError("Fixture save failed.")
        post_save = require_match(expected, snapshot_blueprint(bp))
        write_json(plan, {"baseline": baseline, "expected": expected, "approved_guids": sorted(approved)})
        write_json(out / "NATIVE_GUARD_APPLY.json", {
            "before_count": len(nodes), "after_count": len(compiled["graphs"][GRAPH]["nodes"]),
            "approved_guids": sorted(approved), "duplicate_groups_before": groups,
            "compile_status": compilation, "first_validation": first["validation"],
            "repeat_mutated": second["mutated"], "repeat_validation": second["validation"],
            "post_compile": post_compile, "post_save": post_save, "dirty_after_save": dirty(),
        })
    elif stage == "reload":
        data = json.loads(plan.read_text(encoding="utf-8"))
        first = require_match(data["expected"], original, fresh_load=True)
        repeated = apply_disposable_cleanup(bp, data["baseline"], GRAPH, data["approved_guids"], project, fresh_load=True)
        if repeated["mutated"] or dirty() != before_dirty:
            raise RuntimeError("Fresh-process verification was not a no-op.")
        write_json(out / "NATIVE_GUARD_RELOAD.json", {
            "count": len(original["graphs"][GRAPH]["nodes"]), "validation": first,
            "repeat_mutated": repeated["mutated"], "dirty_before": before_dirty, "dirty_after": dirty(),
        })
    else:
        raise RuntimeError(f"Unknown fixture stage {stage}")


if __name__ == "__main__":
    main()

