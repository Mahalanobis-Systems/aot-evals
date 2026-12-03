"""`grader export` and `grader import` on the online store: nothing leaks out, and labels that come back through a
batch measure the same as the same labels made in `serve`."""

from __future__ import annotations

import json

import pytest
from conftest import StoreRepo

from aot_evals import agreement, bench, grader
from aot_evals.util import ContractError, append_jsonl, read_jsonl


def _baseline(s: StoreRepo) -> str:
    assert s.cli("run", "--purpose", "baseline") == 0
    return s.ev().runs("baseline")[-1]["run_id"]


def _packets(d):
    return [json.loads(p.read_text()) for p in sorted((d / "packets").glob("*.json"))]


def _label(p, verdict, who="g_abcd", **kw):
    return {"schema": grader.LABEL_SCHEMA, "label_id": "la_" + p["packet_id"][3:], "packet_id": p["packet_id"],
            "grader": who, "verdict": verdict, "reason": "because", "unable": None, "answers": {},
            "standard": p["standard"]["version"], "submitted_at": "2026-11-25T00:00:00Z", "kind": "live", **kw}


def test_export_holds_nothing_it_must_not(store_repo):
    run = _baseline(store_repo)
    ev = store_repo.ev()
    (ev.agent_system.p("env", "views.yaml")).write_text(
        "log: log\nviews: [{id: orders, title: Orders, renderer: table, path: $.orders}]\n"
        "docs: [{title: Refund policy, path: docs/refund-policy.md}]\n")
    d = grader.export(ev, n=20, seed=3, log=lambda *_: None)
    cases = {c["id"]: c for c in ev.cases()}
    items = json.loads((d / "map.json").read_text())["items"]
    assert len(items) == 20
    for p in _packets(d):
        text, case_id = json.dumps(p), items[p["packet_id"]].split("/")[1].split(".t")[0]
        assert run not in text and case_id not in text
        words = set(text.replace('"', " ").split())
        assert not {"expected_end_state", "use_case", "failure_modes", "output_variants"} & words
        assert "expected" not in p["request"] and cases[case_id]["use_case"] not in (p.get("use_case") or "")
        assert p["env"]["reference_docs"][0]["title"] == "Refund policy" and "log" not in p["env"]["end"]
        assert p["evidence"]["steps"], "the store logs its calls"
    m = json.loads((d / "manifest.json").read_text())
    assert {r["inclusion_prob"] for r in m["packets"]} == {20 / m["frame_size"]}
    assert all(set(r) == {"packet_id", "kind", "case", "cluster", "split", "inclusion_prob"} for r in m["packets"])
    assert not any(cid in json.dumps(m) for cid in cases)
    assert not (d / "keys.json").exists()
    assert m["purpose"] == "calibration", "a live batch says what its labels are for; packets never do"
    assert not any("purpose" in p or "calibration" in json.dumps(p) for p in _packets(d))


def test_round_trip_measures_the_same_as_serve(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    d = grader.export(ev, seed=1, log=lambda *_: None)
    items = json.loads((d / "map.json").read_text())["items"]
    verdicts = {p["packet_id"]: "fail" if "past the 30-day" in (p["answer"]["text"] or "") else "pass"
                for p in _packets(d)}
    for who in ("g_aaaa", "g_bbbb"):
        for p in _packets(d):
            lab = _label(p, verdicts[p["packet_id"]], who)
            append_jsonl(d / "labels.jsonl", {**lab, "label_id": lab["label_id"] + who[-1]})
    res = grader.import_labels(ev, d.name, log=lambda *_: None)
    assert res["added"] == 2 * len(items) and not res["problems"]
    through_grader = agreement.measure(ev, call_judges=False, log=lambda *_: None)
    # the same labels, made in the grader application
    agreement.labels_path(ev).unlink()
    for who in ("g_aaaa", "g_bbbb"):
        for pid, item in items.items():
            run, rest = item.split("/", 1)
            case, t, a = rest.rsplit(".", 2)
            bench.record_label(ev, {"item_id": item, "run": run, "case_id": case, "trial": t[1:], "attempt": a[1:]},
                               verdicts[pid], who, "because")
    through_serve = agreement.measure(ev, call_judges=False, log=lambda *_: None)
    for part in ("dev", "holdout"):
        assert through_grader[part] == through_serve[part]


def test_import_is_once_only_redacts_and_keeps_the_rest(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    d = grader.export(ev, n=3, log=lambda *_: None)
    a, b, c = _packets(d)
    append_jsonl(d / "labels.jsonl", _label(a, "fail", reason="told jo@acme.io to pay",
                                            answers={"severity": "material"}))
    append_jsonl(d / "labels.jsonl", _label(b, None, unable="missing_information", reason="no order shown"))
    append_jsonl(d / "labels.jsonl", {**_label(c, "pass"), "packet_id": "pk_000000"})
    res = grader.import_labels(ev, d.name, log=lambda *_: None)
    assert (res["added"], res["unable"], len(res["problems"])) == (1, 1, 1)
    again = grader.import_labels(ev, d.name, log=lambda *_: None)
    assert (again["added"], again["already"]) == (0, 2)
    (rec,) = read_jsonl(agreement.labels_path(ev))
    assert rec["label"] is False and "jo@acme.io" not in rec["note"] and "[email]" in rec["note"]
    extra = read_jsonl(ev.p("labels", "grader", f"{d.name}.jsonl"))
    assert extra[0]["answers"] == {"severity": "material"} and extra[1]["unable"] == "missing_information"


def test_refuses_secrets_private_names_and_unsettled_assessments(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    with pytest.raises(ContractError, match="two people agreed"):
        grader.export(ev, kind="assessment", log=lambda *_: None)
    ev.agent_system.p("env", "private-names.txt").write_text("# the customer\nrefund\n")
    with pytest.raises(ContractError, match="private name"):
        grader.export(ev, log=lambda *_: None)
    ev.agent_system.p("env", "private-names.txt").unlink()
    case = next(ev.p("cases").glob("*/bf-refund-day-30.json"))
    data = json.loads(case.read_text())
    data["inputs"]["note"] = "password: hunter2hunter2"
    case.write_text(json.dumps(data))
    with pytest.raises(ContractError, match="secret"):
        grader.export(ev, log=lambda *_: None)


def test_assessment_carries_a_key_and_is_never_imported(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    for item in bench.queue(ev, "p1", "new", n=6):
        for who in ("p1", "p2"):
            bench.record_label(ev, item, "pass", who)
    d = grader.export(ev, kind="assessment", log=lambda *_: None)
    keys = json.loads((d / "keys.json").read_text())
    assert len(keys) == 6 and "verdict" not in (d / "manifest.json").read_text()
    assert json.loads((d / "manifest.json").read_text())["purpose"] is None, \
        "testing graders is no use of the agent's labels"
    with pytest.raises(ValueError, match="only a live batch"):
        grader.export(ev, kind="assessment", purpose="candidate", log=lambda *_: None)
    append_jsonl(d / "labels.jsonl", _label(_packets(d)[0], "pass", kind="assessment"))
    with pytest.raises(ContractError, match="not imported"):
        grader.import_labels(ev, d.name)


def test_task_file_shows_options_not_their_worth(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    ev.p("labels").mkdir(exist_ok=True)
    ev.p("labels", "task.yaml").write_text(
        "on_fail: [{id: severity, ask: 'How bad is it?', options: {cosmetic: 0.1, material: 0.5, critical: 1.0}}]\n")
    t = grader.task(ev)
    assert t["on_fail"] == [{"id": "severity", "ask": "How bad is it?",
                             "options": ["cosmetic", "material", "critical"]}]
    assert t["question"] == grader.DEFAULT_QUESTION


def test_a_case_keeps_its_token_and_a_run_goes_out_once(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    one, two = (grader.export(ev, n=60, seed=s, log=lambda *_: None) for s in (1, 2))
    items = [json.loads((d / "map.json").read_text())["items"] for d in (one, two)]
    assert not set(items[0].values()) & set(items[1].values())
    two_m = json.loads((two / "manifest.json").read_text())
    assert two_m["drawn_before"] == 60
    token = {}
    for d, m in zip((one, two), items, strict=True):
        for row in json.loads((d / "manifest.json").read_text())["packets"]:
            case = m[row["packet_id"]].split("/")[1].split(".t")[0]
            assert token.setdefault(case, row["case"]) == row["case"]
    assert len(set(token.values())) == len(token)


def test_repeats_dont_replace_and_rulings_settle(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    d = grader.export(ev, n=2, log=lambda *_: None)
    a, b = _packets(d)
    append_jsonl(d / "labels.jsonl", _label(a, "fail"))
    append_jsonl(d / "labels.jsonl", {**_label(a, "pass", kind="repeat"), "label_id": "la_second00"})
    append_jsonl(d / "labels.jsonl", {**_label(a, "pass", who="g_bbbb"), "label_id": "la_other000"})
    append_jsonl(d / "rulings.jsonl", {"ruling_id": "ru_000001", "packet_id": a["packet_id"], "verdict": "fail",
                                       "outcome": "missed", "reason": "day 30 counts", "by": "adjudicator"})
    res = grader.import_labels(ev, d.name, log=lambda *_: None)
    assert (res["added"], res["repeats"], res["rulings"]) == (2, 1, 1)
    (by,) = agreement.per_labeller(ev).values()
    assert by["g_abcd"]["label"] is False and not agreement.disputes(ev)
    assert agreement.load_labels(ev)[0]["label"] is False
    assert grader.import_labels(ev, d.name, log=lambda *_: None)["rulings"] == 0


def test_a_secret_at_the_start_of_a_line_is_found(store_repo):
    _baseline(store_repo)
    ev = store_repo.ev()
    case = next(ev.p("cases").glob("*/bf-refund-day-30.json"))
    data = json.loads(case.read_text())
    data["inputs"]["note"] = "see below\nAKIAABCDEFGHIJKLMNOP"
    case.write_text(json.dumps(data))
    with pytest.raises(ContractError, match="secret"):
        grader.export(ev, log=lambda *_: None)


def test_a_candidate_batch_says_so_in_its_manifest(store_repo):
    run = _baseline(store_repo)
    ev = store_repo.ev()
    d = grader.export(ev, n=5, run_ids=[run], purpose="candidate", log=lambda *_: None)
    assert json.loads((d / "manifest.json").read_text())["purpose"] == "candidate"
    with pytest.raises(ValueError, match="calibration or candidate"):
        grader.export(ev, n=5, purpose="production", log=lambda *_: None)
