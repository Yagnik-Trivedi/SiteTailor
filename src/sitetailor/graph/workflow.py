"""StateGraph wiring: design -> approval gate -> assemble -> build -> refine -> site gate (-> change / undo / check or build again)."""
import hashlib
import shutil
from pathlib import Path

import yaml
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from sitetailor.graph.nodes.assembler import assemble
from sitetailor.graph.nodes.code_builder import EditError, restore
from sitetailor.graph.nodes.design_director import make_node
from sitetailor.graph.nodes.hitl_design_gate import (
    hitl_design_gate,
    route_after_gate,
)
from sitetailor.graph.nodes.refine import save
from sitetailor.graph.state import RunState
from sitetailor.observability import logged
from sitetailor.schemas.brand_brief import BrandBrief
from sitetailor.schemas.design_spec import DesignSpec


def _built(site_dir: Path) -> set[str]:
    """What the visitor's browser gets: pages, styles and scripts. ponytail: equal bytes mean no effect; a change in the
    bytes that nobody can see still counts as one, a comparison of pictures would catch that."""
    return {hashlib.sha256(f.read_bytes()).hexdigest() for f in Path(site_dir, "dist").rglob("*") if f.suffix in (".html", ".css", ".js")}


def _hash(site_dir: Path, path: str) -> str:
    return hashlib.sha256(Path(site_dir, path).read_bytes()).hexdigest()


def _put_back(kept: Path, target: Path) -> None:
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(kept, target, dirs_exist_ok=True)


def load_pipeline(path="config/pipeline.yaml") -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if cfg.get("hitl", {}).get("design_approval") is not True:
        raise ValueError("hitl.design_approval must stay true: the design gate is never bypassed")
    return cfg


def ensure_restored_dist(run_dir: Path, site_dir: Path, build_fn) -> dict:
    """Rebuild dist/ once for a restored run whose archive omitted site/dist, or return {} if current."""
    marker = Path(run_dir) / ".needs_build"
    if (Path(site_dir) / "dist" / "index.html").is_file():
        marker.unlink(missing_ok=True)
        return {}
    if not marker.is_file():
        return {}
    status = marker.read_text(encoding="utf-8")
    if status.startswith("failed"):
        failed_log = status.split("\n", 1)[1] if "\n" in status else ""
        return {"build_ok": False, "build_log": failed_log}
    if status != "1":
        return {}
    ok, log = build_fn(Path(site_dir))
    if ok:
        marker.unlink(missing_ok=True)
    else:
        marker.write_text(f"failed\n{log[-2000:]}", encoding="utf-8", newline="\n")
    return {"build_ok": ok, "build_log": log[-2000:]}


def build_graph(propose_fn, out_dir, checkpointer, build_fn, customise_fn=None, refine_fn=None, translate_fn=None, looks_fn=None, draft_fn=None):
    """build_fn(site_dir) -> (ok, log). customise_fn(request, site_dir) -> (previous texts of edited files, what was done).
    refine_fn(site_dir, run_dir) -> (AuditReport, rounds log): audits + refinement loop after the first build."""
    out_dir = Path(out_dir)

    def assemble_node(state):
        spec = DesignSpec(**state["design"])
        (out_dir / "design.approved.json").write_text(spec.model_dump_json(indent=2), encoding="utf-8")
        installed = out_dir / "drafts" / "work" / "node_modules"
        if installed.is_dir() and not (out_dir / "site" / "node_modules").exists():  # the drafts needed the same packages
            (out_dir / "site").mkdir(exist_ok=True)
            installed.rename(out_dir / "site" / "node_modules")
        return {"site_dir": str(assemble(BrandBrief(**state["brief"]), spec, out_dir / "site",
                                         translations=state.get("translations"))), "site_edits": []}

    marker = out_dir / ".needs_build"

    def ensure_dist(state) -> dict:
        site_dir = state.get("site_dir")
        if not site_dir or not state.get("build_ok"):
            return {}
        return ensure_restored_dist(out_dir, Path(site_dir), build_fn)

    def build_node(state):
        ok, log = build_fn(Path(state["site_dir"]))
        if ok:
            marker.unlink(missing_ok=True)
        return {"build_ok": ok, "build_log": log[-2000:]}

    def refine_node(state):
        rebuilt = ensure_dist(state)
        if rebuilt and not rebuilt["build_ok"]:
            build_log = rebuilt.get("build_log", state.get("build_log", ""))
            return {
                "build_ok": False,
                **({"build_log": build_log} if build_log else {}),
                "audit_passed": False,
                "audit_issues": [build_log[-1500:]] if build_log else ["build failed"],
                "unchecked": False,
            }
        # checked again after the owner's changes: faults only, the critic must not redesign what they asked for
        again = {"use_critic": False} if state.get("site_edits") else {}
        report, rounds = refine_fn(Path(state["site_dir"]), out_dir, **again)
        save(out_dir, report, rounds)
        return rebuilt | {"build_ok": report.build.passed, "audit_passed": report.passed, "audit_issues": report.issues(),
                          "refine_rounds": rounds, "unchecked": False}

    def site_gate(state):
        rebuilt = ensure_dist(state)
        build_ok = rebuilt.get("build_ok", state["build_ok"])
        build_log = rebuilt.get("build_log", state["build_log"])
        d = interrupt({"gate": "site", "site_dir": state["site_dir"], "build_ok": build_ok,
                       "build_log": build_log, "site_edits": state.get("site_edits", []),
                       "audit_passed": state.get("audit_passed"), "audit_issues": state.get("audit_issues", []),
                       "refine_rounds": state.get("refine_rounds", []), "unchecked": state.get("unchecked", False),
                       "can_undo": bool(state.get("undo"))})
        if d["action"] == "edit" and d.get("request", "").strip():
            return rebuilt | {"site_request": d["request"].strip(), "site_next": "customise"}
        if d["action"] == "undo":
            return rebuilt | {"site_request": None, "site_next": "undo"}
        if d["action"] == "check" and (refine_fn or not build_ok):
            return rebuilt | {"site_request": None, "site_next": "refine" if build_ok else "build"}
        if d["action"] == "done":
            return rebuilt | {"status": "done", "site_request": None, "site_next": None}
        raise ValueError(f"unknown decision: {d}")

    def customise_node(state):
        request, site_dir = state["site_request"], Path(state["site_dir"])
        edits, undo = state.get("site_edits", []), state.get("undo", [])
        kept, source = out_dir / "before" / str(len(edits)), out_dir / "unfinished" / str(len(edits))
        if source.is_dir():  # this change was cut off before it was recorded: start again from the site as it was
            _put_back(source, site_dir / "src")
            if kept.is_dir():
                _put_back(kept, site_dir / "dist")
        rebuilt = ensure_dist(state)
        if rebuilt and not rebuilt["build_ok"]:
            return {
                "site_edits": edits + [{"request": request, "result": "not applied: could not build existing site"}],
                "site_request": None,
                **rebuilt,
            }
        before = _built(site_dir)
        if not source.is_dir():
            shutil.rmtree(kept, ignore_errors=True)
            if before:  # the site as it was, to look at beside the new one
                shutil.copytree(site_dir / "dist", kept)
            shutil.rmtree(source.parent, ignore_errors=True)
            copying = source.with_name("copying")
            shutil.copytree(site_dir / "src", copying)
            copying.rename(source)  # only a complete copy counts
        try:
            old, done = customise_fn(request, site_dir)
        except (EditError, ValueError) as e:
            ok, log, result = state["build_ok"], state["build_log"], f"not applied: {e}"
        else:
            ok, log = build_fn(site_dir)
            result = f"applied: {done}"
            if ok and before and _built(site_dir) == before:
                restore(site_dir, old)
                result = "not applied: the edit changed nothing on the page"
            if not ok:  # never leave a broken site behind: put the files back and rebuild
                restore(site_dir, old)
                ok, log = build_fn(site_dir)
                result = "reverted: the edit broke the build"
        out = {"site_edits": edits + [{"request": request, "result": result}], "site_request": None, "build_ok": ok, "build_log": log[-2000:]}
        if not result.startswith("applied"):
            shutil.rmtree(kept, ignore_errors=True)
            return out
        return out | {"undo": undo + [{"edit": len(edits), "old": old, "new": {p: _hash(site_dir, p) for p in old}}], "unchecked": True}

    def undo_node(state):
        """Takes back the latest change that is still on the site; nothing else in the files may be lost by it."""
        site_dir, edits, undo = Path(state["site_dir"]), state.get("site_edits", []), state.get("undo", [])
        def refused(why, **more):
            return {"site_edits": edits + [{"request": "Undo", "result": f"not applied: {why}"}], **more}
        if not undo:
            return refused("there is no change to take back")
        last = undo[-1]
        def ours(p, h):  # as the change left it, or already taken back by an undo that was cut off
            f = Path(site_dir, p)
            return f.is_file() and (_hash(site_dir, p) == h or f.read_text(encoding="utf-8") == last["old"][p])
        if touched := [p for p, h in last["new"].items() if not ours(p, h)]:
            return refused(f"{', '.join(touched)} changed in the meantime, and that would be lost")
        now = {p: Path(site_dir, p).read_text(encoding="utf-8") for p in last["old"]}
        restore(site_dir, last["old"])
        ok, log = build_fn(site_dir)
        if not ok:
            restore(site_dir, now)
            ok, log = build_fn(site_dir)
            return refused("the site could not be built that way", build_ok=ok, build_log=log[-2000:])
        shutil.rmtree(out_dir / "before" / str(last["edit"]), ignore_errors=True)
        entry = edits[last["edit"]]
        edits = [*edits[:last["edit"]], entry | {"result": entry["result"].replace("applied", "undone", 1)}, *edits[last["edit"] + 1:]]
        return {"site_edits": edits, "undo": undo[:-1], "unchecked": True, "build_ok": ok, "build_log": log[-2000:]}

    g = StateGraph(RunState)
    nodes = {"design_director": make_node(propose_fn, out_dir, translate_fn, looks_fn, draft_fn), "hitl_design_gate": hitl_design_gate,
             "assemble": assemble_node, "build": build_node, "site_gate": site_gate, "customise": customise_node, "undo": undo_node}
    if refine_fn:
        nodes["refine"] = refine_node
    for name, fn in nodes.items():
        g.add_node(name, logged(out_dir, name, fn))
    g.add_edge(START, "design_director")
    g.add_edge("design_director", "hitl_design_gate")
    g.add_conditional_edges("hitl_design_gate", route_after_gate)
    g.add_edge("assemble", "build")
    # a page that was not built cannot be checked: say so at the gate, where it can be built again
    g.add_conditional_edges("build", lambda s: "refine" if refine_fn and s["build_ok"] else "site_gate")
    if refine_fn:
        g.add_edge("refine", "site_gate")
    g.add_conditional_edges("site_gate", lambda s: s.get("site_next") or END)
    g.add_edge("customise", "site_gate")
    g.add_edge("undo", "site_gate")
    return g.compile(checkpointer=checkpointer)


def reopen(graph, cfg) -> None:
    """A finished site takes changes again: back to the site gate, with its files and its list of changes as they were."""
    if graph.get_state(cfg).values.get("status") != "done":
        raise ValueError("this site is not finished, so there is nothing to open again")
    graph.update_state(cfg, {"status": None}, as_node="undo")
    graph.invoke(None, cfg)
