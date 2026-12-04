# Jurassic Tumble development standards

## Blueprint edit preflight

- Record Git HEAD and status, the target package hashes, live dirty content and maps, and PIE state. Protect existing user edits and unsaved packages.
- Inspect fresh loaded assets and all authored graphs with an existing-node export. Capture GUIDs, pins, types, defaults, links, layout, class metadata, components, bindings and external/placed references. Keep graph views equivalent for structural comparisons.
- Identify execution entry points and live data consumers independently. Account for engine and widget overrides, enhanced input, delegates, latent continuations, Timeline callbacks, pure returns, nested graphs, animation state machines, transition rules and property access. Require manual review when the graph schema or implicit roots are unsupported.
- Avoid production node-type probes and unsafe DSL read paths. Run diagnostics that create nodes, compile during investigation, or can destabilize Unreal in a disposable editor process. Leave installed Unreal tooling intact.

## Blueprint edits and validation

- Prefer edits in place. Review the exact GUIDs approved for removal and retain producers used by live consumers. Preserve surviving GUIDs, active paths and pin semantics. Similar math, separate branches, repeated callbacks and opposite-direction variants require context before consolidation.
- Use `Scripts/Blueprint/graph_guard.py` to trace supported K2 graphs and project a GUID-scoped change. Review duplicate candidates and coordinate collisions. Use actual graph-editor bounds and screenshots for layout review. `Scripts/Blueprint/unreal_graph_guard.py` supplies read-only exports and a disposable-only cleanup rehearsal.
- The installed Blueprint DSL writer can retain stale implementations through shared inputs. Its output requires rehearsal with a declared structural diff. Require a no-op repeat before save and after reload. Use the same guard to compare the complete asset, including metadata and binding tables. Do not extend the cosmetic exception list without evidence from equivalent fresh loads.
- Animation Blueprint edits require an independent structural and animation review. Compare semantic source-to-destination property-access mappings, transitions, bindings, animation variables, poses and recovery. Stop on a missing or changed live mapping. Use supported Unreal operations and normal compilation.
- For layout work, preserve graph topology and document the intended offsets. Confirm the surviving graph is readable. Keep functional edits in a separately reviewed batch.
- Compile and run the relevant behavior regression against the current baseline. Use disposable gameplay worlds and settings profiles. After an unexpected meaningful diff or regression, stop the affected batch and preserve the project files.

## Save and handoff

- Save only explicitly authorized packages after each has passed structural and behavioral checks. Never use a bulk save as part of automation. Reopen from disk in a fresh process and confirm the exact intended saved result.
- Record actual graph counts, removed and surviving GUIDs, visual evidence, compile results, runtime results, remaining findings and modified files. Report cosmetic reconstruction separately from meaningful differences.

