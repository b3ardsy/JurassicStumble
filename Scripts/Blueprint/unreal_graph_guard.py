"""Run the project safeguard from Unreal Python. The adapter never saves packages."""

from pathlib import Path
from tempfile import TemporaryDirectory

import unreal

from graph_guard import GuardError, compare, parse_export, project_cleanup, read_text_export, require_match


def snapshot_blueprint(blueprint):
    """Use existing graphs and Unreal's text exporter, without spawning probe nodes."""
    with TemporaryDirectory(prefix="JTBlueprint-") as folder:
        path = Path(folder) / "blueprint.t3d"
        task = unreal.AssetExportTask()
        task.set_editor_properties({"object": blueprint, "filename": str(path), "automated": True,
                                    "prompt": False, "replace_identical": True})
        if not unreal.Exporter.run_asset_export_task(task):
            raise GuardError(f"Unreal could not export {blueprint.get_path_name()}")
        graphs = unreal.BlueprintEditorLibrary.list_graphs(blueprint)
        return parse_export(blueprint.get_path_name(), read_text_export(path),
                            (g.get_path_name() for g in graphs))


def apply_disposable_cleanup(blueprint, baseline, path, guids, project_dir, *,
                             reviewed_roots=(), positions=None, bounds=None, fresh_load=False):
    """Apply only to an explicitly named disposable project and verify the in-memory result."""
    live_project = Path(__file__).resolve().parents[2]
    current_project = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_dir())).resolve()
    if current_project == live_project or current_project != Path(project_dir).resolve():
        raise GuardError("Run this mutation adapter in the explicitly named disposable project.")
    guids = set(guids)
    expected = project_cleanup(baseline, path, guids, reviewed_roots=reviewed_roots, positions=positions, bounds=bounds)
    current = snapshot_blueprint(blueprint)
    result = compare(expected, current, fresh_load=fresh_load)
    if not result["differences"]:
        return {"mutated": False, "after": current, "validation": result}

    before = require_match(baseline, current, fresh_load=fresh_load)
    target = next(g for g in unreal.BlueprintEditorLibrary.list_graphs(blueprint) if g.get_path_name() == path)
    graph_editor = unreal.BlueprintGraphEditor.get_graph_editor(target)
    live_nodes = {n.get_name(): n for n in graph_editor.list_all_nodes()}
    by_guid = {n["guid"]: name for name, n in baseline["graphs"][path]["nodes"].items()}
    names = {by_guid[guid] for guid in guids | set(positions or {})}
    if names - live_nodes.keys():
        raise GuardError(f"Unreal does not expose all reviewed nodes: {sorted(names - live_nodes.keys())}")
    with unreal.ScopedEditorTransaction("Apply reviewed Blueprint node changes") as transaction:
        try:
            if guids:
                graph_editor.remove_nodes([live_nodes[by_guid[guid]] for guid in sorted(guids)])
            for guid, (x, y) in (positions or {}).items():
                live_nodes[by_guid[guid]].set_node_pos(unreal.IntPoint(x, y))
            after = snapshot_blueprint(blueprint)
            validation = require_match(expected, after, fresh_load=fresh_load)
        except Exception:
            transaction.cancel()
            raise
    return {"mutated": True, "after": after, "validation": validation, "precondition": before}

