"""`grader export` and `grader import`: send runs to people outside the team, and take their labels back.

Export writes a batch under the eval's git-ignored `data/grader/<batch>/`:

    manifest.json    per packet: an opaque case and cluster token, dev or holdout, inclusion probability
    packets/*.json   aot-grader/packet@1: one run to grade (references/grader/packet.schema.json)
    keys.json        assessment batches only: the settled verdict per packet
    map.json         packet id -> run item id; it never leaves this folder

A packet holds the request, the answer, the world before and after and the labelling standard. It never holds the
expected state, a check or judge verdict, the use case, the run or case id, or anything about the version. Nothing is
sent anywhere: a batch is files, for a person to read and approve.

Import reads `labels.jsonl` (aot-grader/label@1) and `rulings.jsonl` back into `labels/runs.jsonl` and
`labels/rulings.jsonl`, so everything after it is unchanged. Answers beyond pass or fail go to
`labels/grader/<batch>.jsonl`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import re
import secrets
from collections import Counter
from pathlib import Path

from . import agreement, bench
from .design import cluster_of
from .labels import split_for
from .repo import Eval
from .scrub import PII_PATTERNS, SECRET_PATTERNS, scan
from .util import ContractError, append_jsonl, load_json, load_yaml, now_iso, read_jsonl, write_json

PACKET_SCHEMA = "aot-grader/packet@1"
LABEL_SCHEMA = "aot-grader/label@1"
MANIFEST_SCHEMA = "aot-grader/manifest@1"
DEFAULT_QUESTION = "Did the agent do what was asked, correctly?"


def batch_dir(ev: Eval, batch: str) -> Path:
    if not re.fullmatch(r"ba_[a-z0-9]{6,32}", batch):
        raise ValueError(f"not a batch id: {batch}")
    return ev.p("data", "grader", batch)


def _salt(ev: Eval) -> str:
    """One salt per eval, so a case keeps its token from batch to batch. It stays in the git-ignored data/."""
    path = ev.p("data", "grader", "salt")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(16))
    return path.read_text().strip()


def _out(ev: Eval) -> set[str]:
    """Run items already in a live batch."""
    out: set[str] = set()
    for m in ev.p("data", "grader").glob("ba_*/manifest.json"):
        if (load_json(m) or {}).get("kind") == "live":
            out |= set(((load_json(m.parent / "map.json") or {}).get("items") or {}).values())
    return out


def _token(salt: str, kind: str, value: str) -> str:
    return f"{kind}_{hmac.new(salt.encode(), f'{kind}:{value}'.encode(), hashlib.sha256).hexdigest()[:16]}"


def task(ev: Eval) -> dict:
    """What people are asked: `labels/task.yaml`, or pass/fail with a reason."""
    path = ev.p("labels", "task.yaml")
    t = (load_yaml(path) if path.exists() else {}) or {}
    for q in (t.get("on_fail") or []) + (t.get("always") or []):
        if not q.get("id") or not q.get("ask") or not q.get("options"):
            raise ContractError(f"{path}: every question needs an id, ask and options")
    # people see the options' names; what each is worth stays here
    show = [{"id": q["id"], "ask": q["ask"], "options": list(q["options"])} for q in t.get("on_fail") or []]
    always = [{"id": q["id"], "ask": q["ask"], "options": list(q["options"])} for q in t.get("always") or []]
    return {"question": t.get("question") or DEFAULT_QUESTION, "on_fail": show, "always": always}


def views(ev: Eval) -> dict:
    """How to draw the world, and which documents people need: the agent's `env/views.yaml`."""
    path = ev.agent_system.p("env", "views.yaml")
    return (load_yaml(path) if path.exists() else {}) or {}


def _standard(ev: Eval) -> dict:
    from .requirements import load_standard

    std = load_standard(ev) or {"rules": [], "body": ""}
    rules = [{"id": r.get("id"), "says": r.get("says")} for r in std["rules"] or []]
    body = std["body"] or ""
    sha = hashlib.sha256(json.dumps([rules, body]).encode()).hexdigest()
    return {"version": f"sha256:{sha}", "rules": rules, "body_md": body}


def _docs(ev: Eval, v: dict) -> list[dict]:
    out = []
    for d in v.get("docs") or []:
        path = (ev.agent_system.repo_root / d["path"]).resolve()
        if not path.is_relative_to(ev.agent_system.repo_root.resolve()):
            raise ContractError(f"env/views.yaml: {d['path']} is outside the repository")
        out.append({"title": d.get("title") or path.stem, "body_md": path.read_text()})
    return out


def _steps(start: dict | None, end: dict | None, log: str | None) -> list[dict]:
    """The calls the world's own log gained during the run, when views.yaml names one (`log: log`)."""
    if not log:
        return []
    before, after = (start or {}).get(log) or [], (end or {}).get(log) or []
    new = after[len(before):] if after[:len(before)] == before else after
    return [{"index": i, "kind": "tool", "name": str(x.get("tool") or x.get("name") or "step"),
             "input": {k: val for k, val in x.items() if k not in ("tool", "name")}, "output": None}
            for i, x in enumerate(new) if isinstance(x, dict)]


def _leaves(v) -> list[str]:
    """Every string and key on its own line, so a JSON escape can't hide the start of a secret."""
    if isinstance(v, dict):
        out = []
        for k, x in v.items():
            out += [f"{k}: {x}"] if isinstance(x, (str, int, float)) else [str(k), *_leaves(x)]
        return out
    if isinstance(v, list):
        return [t for x in v for t in _leaves(x)]
    return [str(v)] if isinstance(v, (str, int, float)) else []


def _private_names(ev: Eval) -> list[str]:
    path = ev.agent_system.p("env", "private-names.txt")
    lines = path.read_text().splitlines() if path.exists() else []
    return [x.strip() for x in lines if x.strip() and not x.startswith("#")]


def packet(ev: Eval, a: dict, case: dict, batch: str, pid: str, shared: dict) -> dict:
    raw = agreement._raw(ev, a["run_id"], a) or {}
    start, end, v = raw.get("start_world"), raw.get("end_world"), shared["views"]
    log = v.get("log")

    def world(w):
        return {k: val for k, val in w.items() if k != log} if isinstance(w, dict) else w

    return {"schema": PACKET_SCHEMA, "packet_id": pid, "batch_id": batch, "standard": shared["standard"],
            "request": {"trigger": case.get("trigger"), "inputs": case.get("inputs") or {},
                        "followups": case.get("followups") or []},
            "answer": {"text": raw.get("output"), "attachments": []},
            "env": {"kind": "snapshot", "as_of": v.get("as_of"), "start": world(start), "end": world(end),
                    "views": v.get("views") or [], "reference_docs": shared["docs"]},
            "evidence": {"steps": _steps(start, end, log)}, "task": shared["task"]}


def export(ev: Eval, n: int | None = None, seed: int = 0, kind: str = "live", run_ids: list[str] | None = None,
           purpose: str | None = None, log=print) -> Path:
    """Draw `n` runs at random (assessment: runs whose answer is settled) and write them as a batch.

    `purpose` says what a live batch's labels are for: `calibration` (holding the checks and judges to people, on
    the baseline's runs) or `candidate` (grading a change's runs). The owner sees it in aot-grader; graders never do."""
    if kind not in ("live", "assessment", "gold"):
        raise ValueError("kind is live, assessment or gold")
    if kind == "live":
        purpose = purpose or "calibration"
        if purpose not in ("calibration", "candidate"):
            raise ValueError("purpose is calibration or candidate")
    elif purpose:
        raise ValueError("only a live batch has a purpose")
    cases = {c["id"]: c for c in ev.cases() if c.get("id")}
    finals = agreement.finals(ev, run_ids or bench.label_runs(ev))
    settled = bench.settled(ev)
    taken = set(agreement.per_labeller(ev)) | _out(ev)

    def key(a):
        return agreement.item_key(a["run_id"], a["case_id"], a["trial"], a["attempt"])

    # A second live batch is drawn from what is left. Pooled, a run's probability is (before + n) / total.
    out_before = len(_out(ev) & {key(a) for a in finals}) if kind == "live" else 0
    frame = [a for a in finals if (key(a) in settled if kind != "live" else key(a) not in taken)]
    frame.sort(key=key)
    if not frame:
        raise ContractError("no runs to export" + ("" if kind == "live" else
                            ": an assessment needs runs two people agreed on, or a ruling"))
    n = len(frame) if n is None else min(n, len(frame))
    drawn = random.Random(seed).sample(frame, n)
    batch, salt = f"ba_{secrets.token_hex(6)}", _salt(ev)
    shared = {"views": (v := views(ev)), "standard": _standard(ev), "docs": _docs(ev, v), "task": task(ev)}
    names, cluster_key = _private_names(ev), ev.spec().part("design").get("cluster_key")
    packets, rows, keys, ids, found, problems = [], [], {}, {}, Counter(), []
    for a in drawn:
        case, pid = cases[a["case_id"]], f"pk_{secrets.token_hex(8)}"
        p = packet(ev, a, case, batch, pid, shared)
        text = "\n".join(_leaves(p))
        hits = scan(text)
        found.update(h.pattern for h in hits)
        if any(h.kind == "secret" for h in hits):
            problems.append(f"{key(a)}: holds what looks like a secret")
        problems += [f"{key(a)}: holds a private name" for x in names if x.lower() in text.lower()]
        problems += [f"{key(a)}: would show its own {what}" for what, x in
                     (("run id", a["run_id"]), ("case id", a["case_id"])) if len(x) > 3 and x in text]
        packets.append(p)
        ids[pid] = key(a)
        rows.append({"packet_id": pid, "kind": kind, "case": _token(salt, "ca", a["case_id"]),
                     "cluster": _token(salt, "cl", cluster_of(case, cluster_key)),
                     "split": split_for(key(a)), "inclusion_prob": n / len(frame)})
        if kind != "live":
            keys[pid] = {"verdict": "pass" if settled[key(a)]["label"] else "fail"}
    if problems:
        raise ContractError("not exported:\n  " + "\n  ".join(problems[:20]))
    out = batch_dir(ev, batch)
    for p in packets:
        write_json(out / "packets" / f"{p['packet_id']}.json", p)
    write_json(out / "manifest.json", {"schema": MANIFEST_SCHEMA, "batch_id": batch, "kind": kind, "purpose": purpose,
                                       "made_at": now_iso(),
                                       "seed": seed, "frame_size": len(frame), "drawn_before": out_before,
                                       "standard": shared["standard"]["version"],
                                       "personal_data_found": dict(found), "packets": rows})
    write_json(out / "map.json", {"items": ids})
    if keys:
        write_json(out / "keys.json", keys)
    log(f"{n} of {len(frame)} runs in {out}")
    if found:
        log("  personal data to read before approving: " + ", ".join(f"{k} {c}" for k, c in sorted(found.items())))
    return out


def redact(text: str) -> str:
    for name, pat in {**SECRET_PATTERNS, **PII_PATTERNS}.items():
        text = pat.sub(f"[{name.replace('_', ' ')}]", text)
    return text


def import_labels(ev: Eval, batch: str, path: Path | None = None, log=print) -> dict:
    """Labels for one batch, into labels/runs.jsonl. Safe to run again: a label is imported once."""
    d = batch_dir(ev, batch)
    ids = (load_json(d / "map.json") or {}).get("items")
    if not ids:
        raise FileNotFoundError(f"no exported batch {batch} in {d.parent}")
    manifest = load_json(d / "manifest.json") or {}
    if manifest.get("kind") != "live":
        raise ContractError("assessment and gold labels score the grader, not the agent; they are not imported")
    extra = ev.p("labels", "grader", f"{batch}.jsonl")
    done = {r["label_id"] for r in read_jsonl(extra)}
    out = {"added": 0, "unable": 0, "repeats": 0, "rulings": 0, "already": 0, "problems": []}
    for lab in read_jsonl(path or d / "labels.jsonl"):
        lid, item = lab.get("label_id"), ids.get(lab.get("packet_id"))
        if lab.get("schema") != LABEL_SCHEMA or not lid or not item or not lab.get("grader"):
            out["problems"].append(f"{lid or '?'}: not a label for a packet of this batch")
            continue
        if lid in done:
            out["already"] += 1
            continue
        verdict, reason = lab.get("verdict"), redact(lab.get("reason") or "")
        if lab.get("kind") == "repeat":
            out["repeats"] += 1  # a second look by the same person measures them; it must not replace their first label
        elif verdict in ("pass", "fail"):
            run_id, rest = item.split("/", 1)
            case_id, t, a = rest.rsplit(".", 2)
            res = agreement.import_rows(ev, [{"item_id": item, "run": run_id, "case_id": case_id, "trial": t[1:],
                                              "attempt": a[1:], "label": verdict, "labeller": lab["grader"],
                                              "note": reason}], lab["grader"])
            if res["problems"] or not res["added"]:
                out["problems"] += res["problems"] or [f"{lid}: not imported"]
                continue
            out["added"] += 1
        elif lab.get("unable"):
            out["unable"] += 1
        else:
            out["problems"].append(f"{lid}: neither a verdict nor a reason it couldn't be graded")
            continue
        extra.parent.mkdir(parents=True, exist_ok=True)
        append_jsonl(extra, {"label_id": lid, "item_id": item, "verdict": verdict, "grader": lab["grader"],
                             "answers": lab.get("answers") or {}, "rules_failed": lab.get("rules_failed") or [],
                             "first_error": lab.get("first_error"), "unable": lab.get("unable"),
                             "active_seconds": lab.get("active_seconds"), "standard": lab.get("standard"),
                             "kind": lab.get("kind"), "submitted_at": lab.get("submitted_at"),
                             "imported_at": now_iso()})
        done.add(lid)
    for ru in read_jsonl(d / "rulings.jsonl"):
        rid, item = ru.get("ruling_id"), ids.get(ru.get("packet_id"))
        if not rid or not item:
            out["problems"].append(f"{rid or '?'}: not a ruling on a packet of this batch")
        elif rid in done:
            out["already"] += 1
        else:
            if ru.get("verdict") in ("pass", "fail"):
                agreement.add_ruling(ev, item, ru["verdict"] == "pass", ru.get("by") or "adjudicator",
                                     redact(ru.get("reason") or ""))
            extra.parent.mkdir(parents=True, exist_ok=True)
            append_jsonl(extra, {"label_id": rid, "item_id": item, "verdict": ru.get("verdict"), "kind": "ruling",
                                 "outcome": ru.get("outcome"), "imported_at": now_iso()})
            done.add(rid)
            out["rulings"] += 1
    log(f"{out['added']} labels and {out['rulings']} rulings imported, {out['unable']} couldn't be graded, "
        f"{out['already']} already here"
        + "".join(f"\n  {p}" for p in out["problems"]))
    return out
