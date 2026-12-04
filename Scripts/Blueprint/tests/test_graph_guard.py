import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from graph_guard import GuardError, analyze, compare, duplicates, overlaps, parse_export, project_cleanup, read_text_export


def guid(number):
    return f"{number:032X}"


def pin(number, name, category, out=False, **props):
    prop = {"PinId": guid(number), "PinName": f'"{name}"',
            "PinType.PinCategory": f'"{category}"', **props}
    if out:
        prop["Direction"] = '"EGPD_Output"'
    return {"properties": prop, "links": []}


def node(number, kind, *pins, **props):
    return {"guid": guid(number), "kind": kind,
            "properties": {"NodePosX": str(number * 300), **props}, "pins": list(pins)}


def link(graph, a, out_number, b, in_number):
    outgoing = next(p for p in graph["nodes"][a]["pins"] if p["properties"]["PinId"] == guid(out_number))
    incoming = next(p for p in graph["nodes"][b]["pins"] if p["properties"]["PinId"] == guid(in_number))
    outgoing["links"].append([b, guid(in_number)])
    incoming["links"].append([a, guid(out_number)])


def k2(**nodes):
    return {"class": "/Script/Engine.EdGraph", "properties": {"Schema": "EdGraphSchema_K2"},
            "order": list(nodes), "nodes": nodes}


def asset(graph, kind="Blueprint"):
    return {"asset": "/Game/Test.Test", "graphs": {"Function": graph},
            "metadata": {"/Game/Test.Test": {"class": "/Script/Engine." + kind, "properties": {}}}}


class BlueprintGuardTests(unittest.TestCase):
    def fixture(self):
        graph = k2(
            entry=node(1, "K2Node_FunctionEntry", pin(11, "then", "exec", True), pin(12, "Number", "real", True)),
            old=node(2, "K2Node_FunctionResult", pin(21, "execute", "exec"), pin(22, "Result", "real")),
            new=node(3, "K2Node_FunctionResult", pin(31, "execute", "exec"), pin(32, "Result", "real")),
            stale_math=node(4, "K2Node_CallFunction", pin(41, "A", "real"), pin(42, "Out", "real", True),
                            FunctionReference='(MemberName="Square")'),
            live_math=node(5, "K2Node_CallFunction", pin(51, "A", "real"), pin(52, "Out", "real", True),
                           FunctionReference='(MemberName="Square")'),
            shared=node(6, "K2Node_VariableGet", pin(61, "Scale", "real", True), VariableReference='(MemberName="Scale")'),
        )
        for a, x, b, y in (("entry", 11, "new", 31), ("entry", 12, "stale_math", 41),
                           ("entry", 12, "live_math", 51), ("stale_math", 42, "old", 22),
                           ("live_math", 52, "new", 32)):
            link(graph, a, x, b, y)
        graph["nodes"]["live_math"]["pins"].append(pin(53, "Scale", "real"))
        graph["nodes"]["stale_math"]["pins"].append(pin(43, "Scale", "real"))
        link(graph, "shared", 61, "live_math", 53)
        link(graph, "shared", 61, "stale_math", 43)
        return graph

    def test_shared_input_and_stale_return(self):
        graph = self.fixture()
        self.assertEqual(set(analyze(graph)["live"]), {"entry", "new", "live_math", "shared"})
        self.assertEqual(duplicates(graph), [(guid(4), guid(5))])
        before = asset(graph)
        after = project_cleanup(before, "Function", {guid(2), guid(4)})
        self.assertTrue({"entry", "new", "live_math", "shared"} == after["graphs"]["Function"]["nodes"].keys())
        for name, n in after["graphs"]["Function"]["nodes"].items():
            self.assertEqual(n["guid"], graph["nodes"][name]["guid"])
        self.assertEqual(after["graphs"]["Function"]["nodes"]["shared"]["pins"][0]["links"], [["live_math", guid(53)]])
        for bad in (guid(6), guid(99)):
            with self.assertRaises(GuardError):
                project_cleanup(before, "Function", [bad])

    def test_multiple_live_returns_and_latent_continuation(self):
        graph = k2(
            entry=node(1,"K2Node_FunctionEntry",pin(11,"then","exec",True)),
            branch=node(2,"K2Node_IfThenElse",pin(21,"execute","exec"),pin(22,"true","exec",True),pin(23,"false","exec",True)),
            delay=node(3,"K2Node_CallFunction",pin(31,"execute","exec"),pin(32,"then","exec",True)),
            first=node(4,"K2Node_FunctionResult",pin(41,"execute","exec")),
            second=node(5,"K2Node_FunctionResult",pin(51,"execute","exec")),
        )
        for a,x,b,y in (("entry",11,"branch",21),("branch",22,"first",41),
                        ("branch",23,"delay",31),("delay",32,"second",51)):
            link(graph,a,x,b,y)
        self.assertEqual(set(analyze(graph)["live"]), set(graph["order"]))

    def test_pure_return_preserves_data_producer(self):
        graph=k2(get=node(1,"K2Node_VariableGet",pin(11,"Value","real",True)),
                 result=node(2,"K2Node_FunctionResult",pin(21,"Value","real")))
        link(graph,"get",11,"result",21)
        self.assertEqual(analyze(graph)["execution"], [])
        self.assertEqual(set(analyze(graph)["data"]), {"get","result"})

    def test_bound_and_custom_events_are_roots(self):
        graph=k2(event=node(1,"K2Node_ComponentBoundEvent",pin(11,"then","exec",True)),
                 callback=node(2,"K2Node_CustomEvent",pin(21,"then","exec",True)),
                 input=node(3,"K2Node_EnhancedInputAction",pin(31,"Started","exec",True)))
        self.assertEqual(set(analyze(graph)["roots"]), {"event","callback","input"})

    def test_timeline_callback_requires_review(self):
        graph=k2(timeline=node(1,"K2Node_Timeline",pin(11,"Play","exec"),pin(12,"Update","exec",True)),
                 fn=node(2,"K2Node_CallFunction",pin(21,"execute","exec")))
        link(graph,"timeline",12,"fn",21)
        self.assertEqual(set(analyze(graph)["live"]),{"timeline","fn"})
        self.assertTrue(analyze(graph)["issues"])
        self.assertFalse(analyze(graph,[guid(1)])["issues"])
        with self.assertRaises(GuardError):
            project_cleanup(asset(graph),"Function",[])

    def test_dead_impure_source_required_by_live_data_fails(self):
        graph=self.fixture()
        graph["nodes"]["old"]["pins"].append(pin(23,"Output","real",True))
        graph["nodes"]["live_math"]["pins"].append(pin(54,"Input","real"))
        link(graph,"old",23,"live_math",54)
        self.assertIn("outside directed reachability", "\n".join(analyze(graph)["issues"]))

    def test_animation_is_protected_and_metadata_is_compared(self):
        graph=k2(root=node(1,"AnimGraphNode_Root"))
        graph["properties"]["Schema"]="AnimationGraphSchema"
        self.assertTrue(analyze(graph)["issues"])
        before=asset(self.fixture(),"AnimBlueprint")
        before["metadata"]["PropertyAccess"]={"Subsystem":"(Library=(CopyBatchArray=(13 mappings)))"}
        after=copy.deepcopy(before)
        del after["metadata"]["PropertyAccess"]["Subsystem"]
        self.assertTrue(compare(before,after,fresh_load=True)["differences"])
        with self.assertRaisesRegex(GuardError,"Animation Blueprint"):
            project_cleanup(before,"Function",[guid(2)])

    def test_animation_pose_and_state_routes_are_read_only(self):
        pose = k2(
            result=node(1, "AnimGraphNode_Root", pin(11, "Pose", "struct")),
            player=node(2, "AnimGraphNode_SequencePlayer", pin(21, "Pose", "struct", True)),
            linked=node(3, "AnimGraphNode_LinkedInputPose", pin(31, "Pose", "struct", True)),
        )
        pose["class"] = "/Script/AnimGraph.AnimationGraph"
        pose["properties"]["Schema"] = "AnimationGraphSchema"
        link(pose, "player", 21, "result", 11)
        self.assertEqual(analyze(pose)["data"], ["player", "result"])
        self.assertEqual(set(analyze(pose)["live"]), {"player", "result", "linked"})
        states = k2(
            entry=node(1, "AnimStateEntryNode", pin(11, "Out", "state", True)),
            grounded=node(2, "AnimStateNode", pin(21, "In", "state"), pin(22, "Out", "state", True)),
            transition=node(3, "AnimStateTransitionNode", pin(31, "In", "state")),
        )
        states["class"] = "/Script/AnimGraph.AnimationStateMachineGraph"
        states["properties"]["Schema"] = "AnimationStateMachineSchema"
        link(states, "entry", 11, "grounded", 21)
        link(states, "grounded", 22, "transition", 31)
        self.assertEqual(analyze(states)["execution"], ["entry", "grounded", "transition"])
        with self.assertRaisesRegex(GuardError, "manual review"):
            project_cleanup(asset(states), "Function", [guid(3)])

    def test_overlaps_and_unreviewed_wire_changes_fail(self):
        before=asset(self.fixture())
        with self.assertRaisesRegex(GuardError,"overlap"):
            project_cleanup(before,"Function",[guid(2)],positions={guid(1):(1800,0)})
        after=project_cleanup(before,"Function",[guid(2),guid(4)])
        changed=copy.deepcopy(after)
        changed["graphs"]["Function"]["nodes"]["shared"]["pins"][0]["links"].clear()
        self.assertTrue(analyze(changed["graphs"]["Function"])["issues"])
        self.assertTrue(compare(after,changed)["differences"])
        self.assertEqual(overlaps(after["graphs"]["Function"]),set())

    def test_fresh_load_allowance_is_specific_and_reported(self):
        before=asset(self.fixture())
        p=pin(99,"ErrorTolerance","", bHidden="True", bOrphanedPin="False")
        before["graphs"]["Function"]["nodes"]["live_math"]["pins"].append(p)
        after=copy.deepcopy(before)
        q=after["graphs"]["Function"]["nodes"]["live_math"]["pins"][-1]["properties"]
        q["PinId"]=guid(100)
        self.assertTrue(compare(before,after)["differences"])
        result=compare(before,after,fresh_load=True)
        self.assertFalse(result["differences"])
        self.assertEqual(len(result["cosmetics"]),1)
        q["DefaultValue"]='"0.5"'
        self.assertTrue(compare(before,after,fresh_load=True)["differences"])

    def test_saved_historical_fixture_projects_same_three_guids(self):
        folder=Path(__file__).resolve().parents[3]/"Saved/Codex/TechnicalHealthRemediationPhase1"
        if not (folder/"fixture_before.t3d").exists():
            self.skipTest("Historical local fixture exports are unavailable.")
        path="/Game/BP_GraphGuardFixture.BP_GraphGuardFixture"
        graphs=[path+":"+g for g in ("EventGraph","UserConstructionScript","CalculateHitVelocity")]
        before,after=(parse_export(path,read_text_export(folder/file),graphs)
                      for file in ("fixture_before.t3d","fixture_after.t3d"))
        target=graphs[-1]
        removed=set(n["guid"] for n in before["graphs"][target]["nodes"].values())-set(
            n["guid"] for n in after["graphs"][target]["nodes"].values())
        self.assertEqual(len(removed),3)
        prediction=project_cleanup(before,target,removed)
        # Both historical files were exported around the first application, before compile.
        self.assertFalse(compare(prediction,after)["differences"])


if __name__ == "__main__":
    unittest.main()

