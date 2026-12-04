"""Read Unreal text exports and verify an explicitly reviewed Blueprint edit."""

from collections import defaultdict, deque
from copy import deepcopy
from itertools import combinations
import json
import re
from pathlib import Path


class GuardError(RuntimeError):
    """The edit needs review or disagrees with its approved projection."""


EXPORT_OBJECT = re.compile(r"""ExportPath="([^']+)'([^']+)'""")
GUID = re.compile(r"[0-9A-Fa-f]{32}")
LINK = re.compile(r"([^\s(),]+)\s+([0-9A-Fa-f]{32})")
ANNOTATIONS = {"EdGraphNode_Comment", "EdGraphNode_Documentation"}
K2_ROOTS = {
    "K2Node_FunctionEntry", "K2Node_Event", "K2Node_CustomEvent",
    "K2Node_ComponentBoundEvent", "K2Node_ActorBoundEvent",
    "K2Node_MatineeController", "K2Node_InputDebugKey",
}
ANIMATION_SINKS = {
    "AnimGraphNode_Root", "AnimGraphNode_StateResult", "AnimGraphNode_TransitionResult",
    "AnimGraphNode_ConduitResult",
}


def fields(value):
    """Split Unreal's parenthesized, quoted property lists at the top level."""
    body = value[1:-1] if value.startswith("(") and value.endswith(")") else value
    parts = []
    depth = start = 0
    quoted = escaped = False
    for index, char in enumerate(body):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
    parts.append(body[start:])
    return dict(part.split("=", 1) for part in parts if "=" in part)


def export_objects(export):
    objects = {}
    stack = []
    for source in export.splitlines():
        line = source.strip()
        if line.startswith("Begin Object"):
            match = EXPORT_OBJECT.search(line)
            path = match[2] if match else None
            stack.append(path)
            if path:
                objects.setdefault(path, {"class": match[1], "properties": {}, "pins": []})
        elif line == "End Object":
            if stack:
                stack.pop()
        elif stack and stack[-1]:
            obj = objects[stack[-1]]
            if line.startswith("CustomProperties Pin "):
                props = fields(line.removeprefix("CustomProperties Pin "))
                links = [list(link) for link in LINK.findall(props.pop("LinkedTo", ""))]
                obj["pins"].append({"properties": props, "links": links})
            elif "=" in line:
                key, value = line.split("=", 1)
                obj["properties"][key] = value
    return objects


def _object_name(path):
    return re.split(r"[.:]", path)[-1]


def _reference(value):
    return value.rsplit("'", 2)[-2] if "'" in value else value.strip('"')


def _member_keys(props):
    return [key for key in props if re.fullmatch(r"Nodes\(\d+\)", key)]


def _generated_graph(path, obj, asset, authored_graphs, objects):
    if path in authored_graphs:
        return False
    member = path[len(asset) + 1:].split(".", 1)[0]
    if member.startswith(("ExecuteUbergraph_", "EvaluateGraphExposedInputs_")) or member.endswith("_MERGED"):
        return True
    members = [_reference(obj["properties"][key]) for key in _member_keys(obj["properties"])]
    # Unreal flags generated event adapters, such as delegate and input stubs,
    # on each of their nodes. Unknown unlisted graphs still require review.
    if members and all(objects.get(path + "." + name, {}).get("properties", {}).get(
            "bIsIntermediateNode") == "True" for name in members):
        return True
    if re.fullmatch(r"EdGraph_\d+", member):
        return bool(members and any(name.startswith("K2Node_Tunnel_") for name in members))
    return False


def parse_export(asset, export, authored_graphs):
    """Reconcile the authored graph list with serialized members and asset metadata."""
    objects = export_objects(export)
    if asset not in objects:
        raise GuardError(f"Missing serialized Blueprint {asset}")
    authored_graphs = set(authored_graphs)
    graph_objects = {
        path: obj for path, obj in objects.items()
        if "Schema" in obj["properties"] and "Graph" in obj["class"].rsplit(".", 1)[-1]
        and path.startswith((asset + ":", asset + "."))
    }
    if authored_graphs - graph_objects.keys():
        raise GuardError(f"Missing authored graphs: {sorted(authored_graphs - graph_objects.keys())}")
    generated = {
        p for p, o in graph_objects.items() if _generated_graph(p, o, asset, authored_graphs, objects)
    }
    unknown = graph_objects.keys() - authored_graphs - generated
    if unknown:
        raise GuardError(f"Unclassified serialized graphs require review: {sorted(unknown)}")
    graphs = {}
    graph_members = set()
    for path in sorted(authored_graphs):
        obj = graph_objects[path]
        props = obj["properties"]
        keys = _member_keys(props)
        nodes = {}
        for key in sorted(keys, key=lambda k: int(k[6:-1])):
            name = _reference(props[key])
            member = path + "." + name
            node = objects.get(member)
            if node is None or name in nodes:
                raise GuardError(f"Invalid serialized node membership: {member}")
            guid = node["properties"].get("NodeGuid", "")
            if not GUID.fullmatch(guid) or any(n["guid"] == guid for n in nodes.values()):
                raise GuardError(f"Invalid or duplicate node GUID: {member}")
            graph_members.add(member)
            nodes[name] = {
                "kind": node["class"].rsplit(".", 1)[-1], "guid": guid,
                "properties": node["properties"], "pins": node["pins"],
            }
        graphs[path] = {"class": obj["class"],
                        "properties": {k: v for k, v in props.items() if k not in keys},
                        "order": list(nodes), "nodes": nodes}
    # Unreal's exporter can still see removed UObjects until garbage collection.
    # The graph's Nodes array is the authored membership authority.
    detached = {
        path for path, obj in objects.items()
        if path not in graph_members and "NodeGuid" in obj["properties"]
        and path.rpartition(".")[0] in authored_graphs
    }
    metadata = {
        path: obj for path, obj in objects.items()
        if path not in graph_members and path not in authored_graphs
        and not any(path == g or path.startswith(g + ".") for g in generated | detached)
    }
    # A persisted graph viewport bookmark describes Slate state only.
    presentations = {
        k: metadata[asset]["properties"].pop(k)
        for k in list(metadata[asset]["properties"]) if k.startswith("LastEditedDocuments(")
    }
    return {"asset": asset, "graphs": graphs, "metadata": metadata,
            "excluded_generated_graphs": sorted(generated), "detached_exported_nodes": sorted(detached),
            "presentation": presentations}


def _pin_id(pin):
    return pin["properties"].get("PinId")


def _category(pin):
    return pin["properties"].get("PinType.PinCategory", "").strip('"')


def _output(pin):
    return pin["properties"].get("Direction") == '"EGPD_Output"'


def _orphan(pin):
    return pin["properties"].get("bOrphanedPin") == "True"


def _walk(starts, edges):
    reached = set(starts)
    queue = deque(reached)
    while queue:
        for node in edges[queue.popleft()]:
            if node not in reached:
                reached.add(node)
                queue.append(node)
    return reached


def _connections(graph):
    nodes = graph["nodes"]
    pins = {(name, _pin_id(pin)): pin for name, node in nodes.items() for pin in node["pins"]}
    exec_edges = defaultdict(set)
    data_inputs = defaultdict(set)
    issues = []
    for name, node in nodes.items():
        seen = set()
        for pin in node["pins"]:
            pin_id = _pin_id(pin)
            if not pin_id or pin_id in seen:
                issues.append(f"{name}.{pin_id}: missing or repeated pin ID")
            seen.add(pin_id)
            if _orphan(pin):
                issues.append(f"{name}.{pin_id}: orphaned pin")
            for link in pin["links"]:
                target = pins.get(tuple(link))
                if target is None or [name, pin_id] not in target["links"] or _output(pin) == _output(target):
                    issues.append(f"{name}.{pin_id}: invalid reciprocal link {link}")
                    continue
                if not _output(pin) or _orphan(pin) or _orphan(target):
                    continue
                if _category(pin) == "exec" and _category(target) == "exec":
                    exec_edges[name].add(link[0])
                elif (_category(pin) == "exec") != (_category(target) == "exec"):
                    issues.append(f"{name}.{pin_id}: execution and data pin mismatch {link}")
                else:
                    data_inputs[link[0]].add(name)
    return exec_edges, data_inputs, issues


def analyze(graph, reviewed_roots=()):
    nodes = graph["nodes"]
    if "EdGraphSchema_K2" not in graph["properties"].get("Schema", ""):
        # Discover visible animation routes for inspection. Hidden bindings,
        # cached poses, compiled mappings and unsupported nodes stay protected.
        animation = "Animation" in graph["class"] or "AnimGraph" in graph["properties"].get("Schema", "")
        state_machine = "AnimationStateMachineGraph" in graph["class"]
        sink_kinds = {"AnimStateEntryNode"} if state_machine else ANIMATION_SINKS
        roots = {n for n, node in nodes.items() if animation and node["kind"] in sink_kinds}
        edges = defaultdict(set)
        if animation:
            for name, node in nodes.items():
                for pin in node["pins"]:
                    for neighbor, _ in pin["links"]:
                        if neighbor in nodes and not _orphan(pin):
                            if state_machine and _output(pin):
                                edges[name].add(neighbor)
                            elif not state_machine and not _output(pin):
                                edges[name].add(neighbor)
        visible = sorted(_walk(roots, edges))
        return {"execution": visible if state_machine else [], "data": visible if not state_machine else [],
                "live": list(graph["order"]), "roots": sorted(roots),
                "issues": ["Graph schema requires manual review of pose, transition, binding or other engine semantics."]}
    exec_edges, data_inputs, issues = _connections(graph)
    reviewed = set(reviewed_roots)
    if reviewed - {node["guid"] for node in nodes.values()}:
        issues.append("A reviewed callback GUID is missing from this graph.")
    roots = set()
    pure_returns = set()
    impure = set()
    for name, node in nodes.items():
        kind = node["kind"]
        has_in = any(_category(p) == "exec" and not _output(p) for p in node["pins"] if not _orphan(p))
        has_out = any(_category(p) == "exec" and _output(p) for p in node["pins"] if not _orphan(p))
        if has_in or has_out:
            impure.add(name)
        if node["properties"].get("EnabledState") == "Disabled" and not any(p["links"] for p in node["pins"]):
            roots.add(name)
        elif (kind in K2_ROOTS or kind.startswith(("K2Node_Input", "K2Node_EnhancedInput"))
              or (kind == "K2Node_Tunnel" and has_out and not has_in)
              or node["guid"] in reviewed):
            roots.add(name)
        elif kind == "K2Node_Timeline" and exec_edges[name]:
            roots.add(name)
            issues.append(f"{name}: review Timeline callback and autoplay roots by GUID.")
        elif has_out and not has_in and exec_edges[name]:
            roots.add(name)
            issues.append(f"{name}: unrecognized implicit execution root.")
        if not has_in and not has_out and kind in {"K2Node_FunctionResult", "K2Node_Tunnel"}:
            if any(not _output(p) for p in node["pins"]):
                pure_returns.add(name)
    execution = _walk(roots, exec_edges)
    data = _walk(execution | pure_returns, data_inputs)
    if data & impure - execution:
        issues.append(f"Live data depends on an execution node outside directed reachability: {sorted(data & impure - execution)}")
    return {"execution": sorted(execution), "data": sorted(data), "live": sorted(execution | data),
            "roots": sorted(roots), "issues": issues}


def duplicates(graph):
    """Identify matching pure expressions and callback signatures for review."""
    nodes = graph["nodes"]
    outputs = {(name, _pin_id(pin)): pin for name, n in nodes.items() for pin in n["pins"] if _output(pin)}
    memo = {}
    pure_groups = defaultdict(set)
    event_groups = defaultdict(set)

    def value(name, pin_id, stack):
        node = nodes.get(name)
        pin = outputs.get((name, pin_id))
        if node is None or pin is None or name in stack:
            return ("unresolved", name, pin_id)
        key = (name, pin_id)
        props = node["properties"]
        if not (props.get("FunctionReference") or props.get("VariableReference")) or any(
            _category(p) == "exec" for p in node["pins"]
        ):
            return ("producer", name, pin_id)
        if key not in memo:
            args = []
            for p in node["pins"]:
                if _output(p):
                    continue
                descriptor = {k: v for k, v in p["properties"].items()
                              if k.startswith(("PinType.", "Default")) or k == "PinName"}
                sources = tuple(value(a, b, stack | {name}) for a, b in p["links"])
                args.append((tuple(sorted(descriptor.items())), sources))
            output = tuple(sorted((k, v) for k, v in pin["properties"].items()
                                  if k == "PinName" or k.startswith("PinType.")))
            memo[key] = (node["kind"], props.get("FunctionReference"), props.get("VariableReference"), output, tuple(args))
        return memo[key]

    for name, node in nodes.items():
        props = node["properties"]
        if node["kind"] in K2_ROOTS and any(key in props for key in
                                            ("EventReference", "CustomFunctionName", "DelegatePropertyName")):
            signature = tuple((key, props.get(key)) for key in (
                "EventReference", "CustomFunctionName", "DelegatePropertyName", "ComponentPropertyName"))
            event_groups[(node["kind"], signature)].add(node["guid"])
        for pin in node["pins"]:
            if _output(pin) and pin["links"]:
                expr = value(name, _pin_id(pin), set())
                if expr[0] not in {"unresolved", "producer"}:
                    pure_groups[expr].add(node["guid"])
    return sorted({tuple(sorted(group)) for group in [*pure_groups.values(), *event_groups.values()] if len(group) > 1})


def overlaps(graph, measured=None):
    candidates = []
    for name, node in graph["nodes"].items():
        if node["kind"] in ANNOTATIONS or node["kind"] == "K2Node_Knot":
            continue
        props = node["properties"]
        x, y = [int(props.get(key, "0")) for key in ("NodePosX", "NodePosY")]
        width, height = (measured or {}).get(node["guid"], [int(props.get(key, "0")) for key in ("NodeWidth", "NodeHeight")])
        candidates.append((node["guid"], x, y, width, height))
    result = set()
    for (a, x, y, w, h), (b, X, Y, W, H) in combinations(candidates, 2):
        if ((x, y) == (X, Y) or
                (min(w, h, W, H) > 0 and max(x, X) < min(x+w, X+W) and max(y, Y) < min(y+h, Y+H))):
            result.add(tuple(sorted((a, b))))
    return result


def project_cleanup(snapshot, graph_path, approved_guids, *, reviewed_roots=(), positions=None, bounds=None):
    """Return the only accepted after-state for this removal and position plan."""
    graph = snapshot["graphs"].get(graph_path)
    if graph is None:
        raise GuardError(f"Unknown authored graph {graph_path}")
    if snapshot["metadata"][snapshot["asset"]]["class"].endswith(".AnimBlueprint"):
        raise GuardError("Animation Blueprint mutations require an independent animation-specific review.")
    analysis = analyze(graph, reviewed_roots)
    if analysis["issues"]:
        raise GuardError("; ".join(analysis["issues"]))
    by_guid = {node["guid"]: name for name, node in graph["nodes"].items()}
    if len(by_guid) != len(graph["nodes"]):
        raise GuardError("Duplicate node GUIDs require review.")
    approved = set(approved_guids)
    if approved - by_guid.keys():
        raise GuardError(f"Approved GUIDs missing from baseline: {sorted(approved - by_guid.keys())}")
    names = {by_guid[guid] for guid in approved}
    if names & set(analysis["live"]):
        raise GuardError(f"Approved nodes have live execution or data consumers: {sorted(names & set(analysis['live']))}")
    if any(graph["nodes"][name]["kind"] in ANNOTATIONS for name in names):
        raise GuardError("Comment removal requires its own reviewed change.")
    if any("BoundGraph" in graph["nodes"][name]["properties"] for name in names):
        raise GuardError("Removal of a node owning a nested graph requires separate review.")
    if set(positions or {}) - (by_guid.keys() - approved):
        raise GuardError("Position plan includes unknown or removed GUIDs.")

    after = deepcopy(snapshot)
    cleaned = after["graphs"][graph_path]
    for name in names:
        del cleaned["nodes"][name]
    cleaned["order"] = [name for name in graph["order"] if name not in names]
    for node in cleaned["nodes"].values():
        for pin in node["pins"]:
            pin["links"] = [link for link in pin["links"] if link[0] not in names]
        if node["guid"] in (positions or {}):
            x, y = positions[node["guid"]]
            for coordinate, value in (("NodePosX", x), ("NodePosY", y)):
                if value:
                    node["properties"][coordinate] = str(value)
                else:
                    node["properties"].pop(coordinate, None)
    after_issues = _connections(cleaned)[2]
    if after_issues:
        raise GuardError("; ".join(after_issues))
    old_pairs = {p for group in duplicates(graph) for p in combinations(group, 2)}
    if any(p not in old_pairs for group in duplicates(cleaned) for p in combinations(group, 2)):
        raise GuardError("Projection introduces a matching implementation.")
    if overlaps(cleaned, bounds) - overlaps(graph, bounds):
        raise GuardError("Projection introduces a node overlap.")
    return after


def _cosmetic_pin(before, after):
    """Recognize the narrowly observed hidden pin and latent label reconstruction."""
    x, y = before["properties"], after["properties"]
    if before["links"] != after["links"]:
        return None
    if (not before["links"] and x.get("PinName") == y.get("PinName") == '"ErrorTolerance"'
            and x.get("bHidden") == y.get("bHidden") == "True" and not _category(before) and not _category(after)
            and not _output(before) and not _output(after) and not _orphan(before) and not _orphan(after)
            and all(not any(k.startswith("Default") or k in {"ParentPin", "SubPins", "ReferencePassThroughConnection"} for k in p) for p in (x, y))
            and x.get("PinId") != y.get("PinId")
            and {k:v for k,v in x.items() if k!="PinId"} == {k:v for k,v in y.items() if k!="PinId"}):
        return "Regenerated ID on unused hidden ErrorTolerance pin"
    if x.get("PinName") == y.get("PinName") == '"then"' and _category(before) == _category(after) == "exec" and _output(before) and _output(after):
        label = re.compile(r'^NSLOCTEXT\("", "[0-9A-Fa-f]{32}", "Completed"\)$')
        canonical = lambda props: {k: ('"Completed"' if k == "PinFriendlyName" and label.fullmatch(v) else v)
                                   for k, v in props.items()}
        if x.get("PinFriendlyName") in (None, '"Completed"') and y.get("PinFriendlyName") not in (None, '"Completed"'):
            x = {**x, "PinFriendlyName": '"Completed"'}
        if y.get("PinFriendlyName") in (None, '"Completed"') and x.get("PinFriendlyName") not in (None, '"Completed"'):
            y = {**y, "PinFriendlyName": '"Completed"'}
        if canonical(x) == canonical(y):
            return "Reconstructed localization on the Completed execution-pin label"
    return None


def compare(expected, actual, *, fresh_load=False):
    """Return an auditable diff. Only fresh-load comparisons allow known pin cosmetics."""
    report = {"differences": [], "cosmetics": []}
    meaningful = report["differences"]
    if expected["asset"] != actual["asset"]:
        meaningful.append("Blueprint asset identity differs.")
    for path in sorted(expected["metadata"].keys() | actual["metadata"].keys()):
        if expected["metadata"].get(path) != actual["metadata"].get(path):
            meaningful.append(f"Asset metadata differs: {path}")
    if expected.get("presentation", {}) != actual.get("presentation", {}):
        report["cosmetics"].append({"reason": "Editor graph viewport bookmarks differ."})
    for path in sorted(expected["graphs"].keys() | actual["graphs"].keys()):
        left, right = expected["graphs"].get(path), actual["graphs"].get(path)
        if left is None or right is None:
            meaningful.append(f"Authored graph membership differs: {path}")
            continue
        for field in ("class", "properties", "order"):
            if left[field] != right[field]:
                meaningful.append(f"Graph {field} differs: {path}")
        for name in sorted(left["nodes"].keys() | right["nodes"].keys()):
            a, b = left["nodes"].get(name), right["nodes"].get(name)
            if a is None or b is None:
                meaningful.append(f"Node membership differs: {path}.{name}")
                continue
            for field in ("kind", "guid", "properties"):
                if a[field] != b[field]:
                    meaningful.append(f"Node {field} differs: {path}.{name}")
            if len(a["pins"]) != len(b["pins"]):
                meaningful.append(f"Pin membership differs: {path}.{name}")
                continue
            for x, y in zip(a["pins"], b["pins"]):
                if x == y:
                    continue
                reason = _cosmetic_pin(x, y) if fresh_load else None
                item = {"graph": path, "node": name, "guid": a["guid"],
                        "pin": x["properties"].get("PinName"), "before_pin_id": _pin_id(x), "after_pin_id": _pin_id(y)}
                if reason:
                    report["cosmetics"].append({**item, "reason": reason})
                else:
                    meaningful.append(f"Pin differs: {path}.{name}.{item['pin']} ({item['before_pin_id']})")
    return report


def require_match(expected, actual, *, fresh_load=False):
    report = compare(expected, actual, fresh_load=fresh_load)
    if report["differences"]:
        raise GuardError("\n".join(report["differences"]))
    return report


def read_text_export(filename):
    raw = Path(filename).read_bytes()
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return raw.decode(encoding)


def write_json(filename, value):
    Path(filename).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

