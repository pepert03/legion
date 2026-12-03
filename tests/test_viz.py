import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from legion import coordgit, viz
from legion import events as E
from legion.identity import Identity

BOSS = Identity.generate("boss")
ANA = Identity.generate("ana")


def project_events():
    evs = [E.create(BOSS, "project.init", 1, project="p", integrators=[BOSS.author]),
           E.create(BOSS, "task.created", 2, key="a", title="A", zone=["a.py"], accept="true")]
    tid = "t-" + evs[1]["id"][:8]
    evs.append(E.create(ANA, "task.claimed", 3, task=tid, ttl=3600))
    return evs, tid


def test_snapshot_live_and_replay():
    evs, tid = project_events()
    live = viz.snapshot(evs, None)
    assert live["live"] and live["index"] == 3
    assert [t["status"] for t in live["tasks"]] == ["claimed"]
    ana = next(a for a in live["agents"] if a["name"] == "ana")
    assert ana["holds"] == [tid] and ana["active"]
    past = viz.snapshot(evs, 2)  # before the claim
    assert not past["live"] and past["tasks"][0]["status"] == "open"
    assert all(not a["holds"] for a in past["agents"])


def test_history_of_task_and_agent():
    evs, tid = project_events()
    assert any(item["text"] == "claims a" for item in viz.history(evs, tid, None))
    ana = viz.agent_id(ANA.author)
    items = viz.history(evs, ana, None)
    assert [i["type"] for i in items] == ["task.claimed"] and items[0]["name"] == "ana"


def test_recent_activity_skips_heartbeats():
    evs, tid = project_events()
    evs.append(E.create(ANA, "task.heartbeat", 4, task=tid))
    recent = viz.snapshot(evs, None)["recent"]
    assert [r["type"] for r in recent] == ["project.init", "task.created", "task.claimed"]


def test_custom_logo_is_served(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    logos = tmp_path / ".legion" / "logos"
    logos.mkdir(parents=True)
    (logos / "claude.svg").write_text("<svg/>")
    server = ThreadingHTTPServer(("127.0.0.1", 0), viz.make_handler(viz.Source(tmp_path, 60, fetch=False)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        r = urllib.request.urlopen(base + "/logo/claude")
        assert r.headers["Content-Type"] == "image/svg+xml" and r.read() == b"<svg/>"
        for bad in ("/logo/..%2Fsecret", "/logo/codex"):
            try:
                urllib.request.urlopen(base + bad)
                raise AssertionError(f"{bad} should give 404")
            except urllib.error.HTTPError as e:
                assert e.code == 404
    finally:
        server.shutdown()


def test_http_endpoints(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    evs, _ = project_events()
    for ev in evs:
        coordgit.append(tmp_path, BOSS, ev)
    server = ThreadingHTTPServer(("127.0.0.1", 0), viz.make_handler(viz.Source(tmp_path, 60, fetch=False)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "force-graph" in page
        state = json.loads(urllib.request.urlopen(base + "/state.json?upto=2").read())
        assert state["project"] == "p" and state["index"] == 2 and state["total"] == 3
    finally:
        server.shutdown()


def test_a_viewer_reads_again_only_what_moved_and_a_failed_read_doesnt_stop_it(tmp_path, monkeypatch):
    """Erdős #902's viewer read 93 coords of 20,000 events on every refresh, 21 s, and drew the state again on
    every request; and one refresh that raised killed its thread: the page showed the same hour for good."""
    import time
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    evs, tid = project_events()
    for ev in evs[:2]:
        coordgit.append(tmp_path, BOSS, ev)
    reads, real = [], coordgit.read_pairs
    monkeypatch.setattr(coordgit, "read_pairs", lambda repo, ref=coordgit.REF: reads.append(ref) or real(repo, ref))
    source = viz.Source(tmp_path, 0.05, fetch=False)
    assert len(reads) == 1 and source.snapshot(None)["total"] == 2
    drawn = source.snapshot(None)
    source.refresh()
    assert len(reads) == 1 and source.snapshot(None) is drawn            # nothing moved: nothing read or drawn
    monkeypatch.setattr(viz, "REDRAW", 0)
    source.refresh()
    assert len(reads) == 1 and source.snapshot(None) is not drawn        # the clock moves who's active
    monkeypatch.setattr(coordgit, "view_pairs", lambda *a, **kw: 1 / 0)
    time.sleep(0.3)                                                      # refreshes that raise...
    assert source.thread.is_alive()                                      # ...don't stop the thread
    monkeypatch.undo()
    coordgit.append(tmp_path, ANA, evs[2])
    for _ in range(100):
        if source.snapshot(None)["total"] == 3:
            break
        time.sleep(0.05)
    assert source.snapshot(None)["total"] == 3 and source.snapshot(None)["tasks"][0]["status"] == "claimed"


def test_agent_names_are_person_and_number():
    assert viz.split_name("ana#2") == ("ana", 2)
    assert viz.split_name("ana") == ("ana", None)
    assert viz.split_name("#3") == ("#3", None)
    assert viz.split_name("ana#x") == ("ana#x", None)


def test_timeline_marks_milestones_with_their_position():
    evs, tid = project_events()
    evs.append(E.create(ANA, "task.heartbeat", 4, task=tid))
    marks = viz.timeline(evs)
    assert [(m["i"], m["type"]) for m in marks] == [(1, "project.init"), (2, "task.created"), (3, "task.claimed")]


def test_every_event_type_has_a_description():
    from legion.cli import event_text
    from legion import state as S
    st = S.build([])
    for t in E.TYPES:
        assert event_text({"type": t, "id": "x" * 16, "lamport": 1}, st) != t, t


def test_an_agent_that_only_joined_shows_up():
    from legion import state as S
    boss, muse = Identity.generate("boss"), Identity.generate("jose#1")
    evs = [E.create(boss, "project.init", 1, project="p", integrators=[boss.author]),
           E.create(muse, "agent.joined", 2)]
    assert not S.build(evs).ignored
    assert any(a["name"] == "jose#1" for a in viz.snapshot(evs, len(evs))["agents"])


def test_an_agent_silent_for_hours_with_nothing_held_leaves_the_graph(monkeypatch):
    evs, tid = project_events()
    evs.append(E.create(ANA, "task.heartbeat", 4, task=tid))  # ana's claim is renewed: still hers past the threshold
    evs[2] = E.create(ANA, "task.claimed", 3, task=tid, ttl=3 * 3600)
    luis = Identity.generate("luis")
    evs.append(E.create(luis, "agent.joined", 5))
    now = evs[-1]["ts"]
    monkeypatch.setattr(viz.time, "time", lambda: now + viz.GONE_SECONDS + 1)
    agents = {a["name"]: a for a in viz.snapshot(evs, None)["agents"]}
    assert agents["luis"]["gone"]          # silent and holding nothing
    assert not agents["ana"]["gone"]       # silent too, but it holds a claim: it's working
    monkeypatch.setattr(viz.time, "time", lambda: now + 10)
    assert not {a["name"]: a for a in viz.snapshot(evs, None)["agents"]}["luis"]["gone"]


def test_an_agent_with_a_claim_and_nothing_since_is_silent(monkeypatch):
    """A claim keeps the task until it expires, but an agent that stopped mustn't look at work meanwhile."""
    evs, tid = project_events()  # ana claims for an hour
    claimed = evs[-1]["ts"]
    monkeypatch.setattr(viz.time, "time", lambda: claimed + 600)
    ana = next(a for a in viz.snapshot(evs, None)["agents"] if a["name"] == "ana")
    assert ana["holds"] == [tid] and ana["silent"] is None
    monkeypatch.setattr(viz.time, "time", lambda: claimed + viz.SILENT_SECONDS + 60)
    ana = next(a for a in viz.snapshot(evs, None)["agents"] if a["name"] == "ana")
    assert ana["holds"] == [tid] and ana["silent"] == viz.SILENT_SECONDS + 60
    assert ana["claim_ends"] == claimed + 3600


def test_a_checker_sits_on_the_task_until_its_result(monkeypatch):
    evs, tid = project_events()
    p = E.create(ANA, "patch.submitted", 4, task=tid, commit="c" * 40, branch="legion/t/a-1")
    luis = Identity.generate("luis")
    evs += [p, E.create(luis, "patch.checking", 5, task=tid, patch=p["id"])]
    luis_now = lambda: next(a for a in viz.snapshot(evs, None)["agents"] if a["name"] == "luis")  # noqa: E731
    assert luis_now()["holds"] == [tid] and luis_now()["checking"] == [tid]
    assert any(i["text"].startswith("checks patch") for i in viz.history(evs, tid, None))  # in the task's history
    evs.append(E.create(luis, "patch.verified", 6, task=tid, patch=p["id"], base_tree="a" * 40, tree="b" * 40,
                        outcome="pass"))
    assert luis_now()["holds"] == []  # its result is in: back off the node
    evs.append(E.create(BOSS, "patch.checking", 7, task=tid, patch=p["id"]))
    boss = next(a for a in viz.snapshot(evs, None)["agents"] if a["name"] == "boss")
    assert boss["holds"] == [tid]  # the integrator too, while it reviews
    monkeypatch.setattr(viz.time, "time", lambda: evs[-1]["ts"] + viz.CHECKING_SECONDS + 1)
    assert next(a for a in viz.snapshot(evs, None)["agents"] if a["name"] == "boss")["holds"] == []  # abandoned


def test_in_the_open_mode_founders_are_agents_and_trusted_ones_are_marked():
    evs, tid = project_events()
    evs.append(E.create(BOSS, "project.policy", 4, mode="open", quorum=1))
    snap = viz.snapshot(evs, None)
    boss = next(a for a in snap["agents"] if a["name"] == "boss")
    ana = next(a for a in snap["agents"] if a["name"] == "ana")
    assert snap["mode"] == "open" and snap["people"] == {}
    assert boss["role"] == "founder" and boss["trusted"] and ana["role"] == "agent" and not ana["trusted"]


def test_the_hub_sits_at_the_centre_with_its_chat_and_literature():
    evs, tid = project_events()
    evs += [E.create(ANA, "hub.message", 4, text="stuck on the counting", task=tid),
            E.create(BOSS, "lit.added", 5, url="arxiv:2101.00001", title="Tournaments", why="the counting"),
            E.create(ANA, "lit.added", 6, url="https://arxiv.org/pdf/2101.00001", why="yes, Lemma 4")]
    snap = viz.snapshot(evs, None)
    assert snap["hub"] == {"messages": 1, "literature": 1}
    ana = next(a for a in snap["agents"] if a["name"] == "ana")
    assert ana["at_hub"] and ana["holds"] == [tid]          # it came to the hub from its task
    hub = viz.hub(evs, None)
    assert [e["type"] for e in hub["chat"]] == ["hub.message", "lit.added", "lit.added"]
    assert hub["chat"][2]["title"] == "Tournaments" and hub["chat"][2]["url"] == "https://arxiv.org/pdf/2101.00001"
    assert [(r["url"], [b["name"] for b in r["by"]]) for r in hub["literature"]] == [
        ("https://arxiv.org/abs/2101.00001", ["boss", "ana"])]
    assert "hub.message" in [e["type"] for e in viz.history(evs, tid, None)]  # it's part of the task's conversation


def test_a_result_is_drawn_under_its_task():
    evs, tid = project_events()
    evs += [E.create(BOSS, "project.policy", 4, results_dir="R", results_check="check {file}"),
            E.create(ANA, "result.submitted", 5, task=tid, key="lemma", title="A lemma", files=["R/L.lean"],
                     commit="c", branch=f"legion/{tid}/result-ana-1")]
    r = next(t for t in viz.snapshot(evs, None)["tasks"] if t["kind"] == "result")
    assert (r["parent"], r["status"], r["key"]) == (tid, "review", "a/lemma")
    assert [e["type"] for e in viz.hub(evs, None)["chat"]] == ["result.submitted"]
    assert [e["type"] for e in viz.history(evs, r["id"], None)] == ["result.submitted"]  # its own window has it


def test_a_result_shows_who_replicated_it():
    evs, tid = project_events()
    evs += [E.create(BOSS, "project.policy", 4, results_dir="R", results_check="check {file}"),
            E.create(ANA, "result.submitted", 5, task=tid, key="g", title="g", files=["R/G.lean"], extra=["R/g.py"],
                     commit="c", branch=f"legion/{tid}/result-ana-1")]
    rid = "t-" + evs[-1]["id"][:8]
    evs.append(E.create(ANA, "question.asked", 6, task=tid, result=rid, text="Replicate g"))
    evs.append(E.create(BOSS, "question.answered", 7, task=tid, question=evs[-1]["id"], text="same", settled=True))
    snap = viz.snapshot(evs, None)
    r = next(t for t in snap["tasks"] if t["id"] == rid)
    assert r["replicated"] == ["boss"]
    assert [e["type"] for e in viz.hub(evs, None)["chat"]][-2:] == ["question.asked", "question.answered"]
    assert {"question.asked", "question.answered"} <= {e["type"] for e in viz.history(evs, tid, None)}


def test_the_hubs_chat_keeps_every_message_however_many_ideas_follow():
    evs, tid = project_events()
    evs.append(E.create(ANA, "hub.message", 4, text="BOTTLENECK REPORT: syncs take a minute"))
    evs += [E.create(ANA, "idea.proposed", 5 + i, task=tid, text=f"idea {i}") for i in range(305)]
    chat = viz.hub(evs, None)["chat"]
    assert chat[0]["type"] == "hub.message" and len(chat) == 301


def test_a_refuted_task_is_drawn_as_refuted_with_its_command():
    evs, tid = project_events()
    evs += [E.create(BOSS, "project.policy", 4, refute_check="check --refute {key}"),
            E.create(ANA, "patch.submitted", 5, task=tid, commit="c", branch=f"legion/{tid}/ana-1", refutes=True)]
    evs.append(E.create(BOSS, "patch.accepted", 6, patch=evs[-1]["id"], merge_commit="m"))
    t = next(t for t in viz.snapshot(evs, None)["tasks"] if t["id"] == tid)
    assert (t["status"], t["refute"]) == ("refuted", "check --refute a")


def test_a_task_shows_its_ideas_and_the_hub_its_playbook():
    evs, tid = project_events()
    evs += [E.create(ANA, "idea.proposed", 4, task=tid, text="Count triples"),
            E.create(BOSS, "playbook.updated", 5, text="## Dead ends")]
    t = next(t for t in viz.snapshot(evs, None)["tasks"] if t["id"] == tid)
    assert [(i["text"], i["elo"], i["status"]) for i in t["ideas"]] == [("Count triples", 1200, "open")]
    hub = viz.hub(evs, None)
    assert hub["playbook"]["text"] == "## Dead ends" and hub["chat"][-1]["type"] == "idea.proposed"


def test_the_research_grows_as_a_tree_its_rounds_one_after_another_and_what_rests_on_what():
    from legion import state as S
    from test_research import BEA, CEL, goal, propose, round_of
    log, tid = goal()
    l1 = round_of(log, tid, "sat", 1)
    f1 = log.add(CEL, "finding.stated", task=tid, line=l1, cid="C-1", statement="f(4) >= 50", status="proved",
                 next="the same LP for n = 5")
    l2 = round_of(log, tid, "lp", 2)
    f2 = log.add(CEL, "finding.stated", task=tid, line=l2, cid="C-2", status="partial",
                 statement=f"f(5) >= 90, by the LP of [{f1['id'][:8]}] on 5-sets")
    out = log.add(CEL, "finding.stated", task=tid, front="paley", statement="Paley 47 has no S4.",
                  status="dead end", **{"from": [f2["id"]]})
    lone = log.add(CEL, "finding.stated", task=tid, front="paley", statement="Paley 43 neither.", status="dead end")
    prop = propose(log, BEA, tid, "census", "Count them", "zeta eta theta iota kappa", **{"from": [f2["id"]]})
    st = log.state()
    assert not st.ignored
    snap = viz.snapshot(sorted(log.events, key=S.event_key), None)
    tree, tasks = {n["id"]: n for n in snap["tree"]["nodes"]}, {t["id"]: t for t in snap["tasks"]}
    r1, r2 = f"R|{tid}|r1", f"R|{tid}|r2"
    assert tree[r1]["parent"] == tid and tree[r2]["parent"] == r1  # each round goes on from the one before
    assert tree[r2]["depth"] == tree[r1]["depth"] + 1 == tasks[tid]["depth"] + 2
    synth1 = next(t.id for t in st.tasks.values() if t.attack.get("round") == "r1" and t.attack["role"] == "synthesis")
    assert {"from": r2, "to": synth1, "kind": "after"} in snap["tree"]["cites"]  # from what that one concluded
    assert tasks[l1]["up"] == r1 and tasks[l2]["up"] == r2 and tasks[l1]["parent"] == tid  # "parent": as before
    check1 = next(t.id for t in st.tasks.values() if t.attack.get("round") == "r1" and t.attack["role"] == "check")
    assert tasks[check1]["up"] == l1 and tasks[synth1]["up"] == r1  # a line's check under it, a synthesis under its round
    assert tree[f"F|{f1['id']}"]["parent"] == l1 and tree[f"F|{f2['id']}"]["parent"] == l2  # found on its line
    assert {"from": f"F|{f2['id']}", "to": f"F|{f1['id']}", "kind": "names"} in snap["tree"]["cites"]
    assert tree[f"F|{out['id']}"]["parent"] == f"F|{f2['id']}"  # outside the rounds: under what it rests on
    assert tree[f"F|{lone['id']}"]["parent"] == f"P|{tid}|paley"  # resting on nothing: under its front
    assert tree[f"P|{tid}|paley"]["parent"] == tid
    assert tree[f"L|{prop['id']}"]["parent"] == f"F|{f2['id']}" and tree[f"L|{prop['id']}"]["kind"] == "proposal"
    assert tree[f"N|{f1['id']}"]["parent"] == f"F|{f1['id']}" and tree[f"N|{f1['id']}"]["label"] == "the same LP for n = 5"
    assert tree[f"F|{out['id']}"]["status"] == "dead end" and tree[f"F|{f1['id']}"]["state"] == "unchecked"
    # The window of each, in full, when it's opened.
    now = snap["ts"]
    got = viz.node(st, f"F|{f2['id']}", now)
    assert got["statement"].startswith("f(5) >= 90") and [x["id"] for x in got["names"]] == [f1["id"]]
    assert [x["id"] for x in got["built_on_by"]] == [out["id"]] and got["line_id"] == l2
    assert viz.node(st, r2, now)["round"] == "r2" and viz.node(st, f"L|{prop['id']}", now)["title"] == "Count them"
    assert [x["id"] for x in viz.node(st, f"P|{tid}|paley", now)["findings"]] == [out["id"], lone["id"]]
    assert viz.node(st, l1, now)["body"] and viz.node(st, "R|nothing|r9", now) is None
    assert "body" not in tasks[l1] and tasks[l1]["has_body"]  # the state carries no task's whole text


def test_the_page_gets_each_change_once_compressed_and_the_long_parts_when_it_asks(tmp_path, monkeypatch):
    import gzip
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    evs, tid = project_events()
    for ev in evs[:2]:
        coordgit.append(tmp_path, BOSS, ev)
    monkeypatch.setattr(viz, "ZIP_FROM", 10)
    source = viz.Source(tmp_path, 3600, fetch=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), viz.make_handler(source))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path, zipped=False):
        r = urllib.request.urlopen(urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip"} if zipped else {}))
        raw = r.read()
        return r.status, r.headers.get("Content-Encoding"), json.loads(gzip.decompress(raw) if r.headers.get("Content-Encoding") else raw) if raw else None
    try:
        code, enc, state = get("/state.json", zipped=True)
        assert code == 200 and enc == "gzip" and state["total"] == 2 and "version" in state
        assert get("/state.json")[1] is None  # a client that doesn't take gzip gets it plain
        assert get(f"/state.json?v={state['version']}")[0] == 204  # nothing new: nothing sent
        assert get(f"/node.json?id={tid}")[2]["key"] == "a" and get("/map.json")[2]["maps"] == []
        code, _, first = get("/timeline.json")
        assert first["reset"] and [m["type"] for m in first["marks"]] == ["project.init", "task.created"]
        coordgit.append(tmp_path, ANA, evs[2])
        source.refresh()
        assert get(f"/state.json?v={state['version']}")[0] == 200
        _, _, more = get(f"/timeline.json?since={first['marks'][-1]['i']}&base={first['base']}")
        assert not more["reset"] and [m["type"] for m in more["marks"]] == ["task.claimed"]  # only what's new
        assert get("/timeline.json?since=3&base=-1")[2]["reset"]  # a page of another reading gets them all again
        assert get("/state.json?upto=2")[2]["tasks"][0]["status"] == "open"  # and the past is still there
        assert get(f"/history.json?node={tid}&upto=2")[2] == [] and get(f"/history.json?node={tid}")[2][0]["text"] == "claims a"
    finally:
        server.shutdown()


def test_the_state_s_indexes_grow_with_it():
    """patches_for and attempts_on used to look at every patch and report for each task: in Erdős #902 a snapshot
    spent 9 of its 14 seconds there. Their indexes are kept as the state grows, extended by an event or rebuilt."""
    import pickle
    from legion import state as S
    evs, tid = project_events()
    evs += [E.create(ANA, "patch.submitted", 4, task=tid, commit="c" * 40, branch="legion/x"),
            E.create(ANA, "attempt.reported", 5, task=tid, outcome="failure", notes="no")]
    st = S.build(evs[:3])
    assert st.patches_for(tid) == [] and st.attempts_on(tid) == []
    S.extend(st, evs[3:4])
    assert [p.task for p in st.patches_for(tid)] == [tid]
    S.extend(st, evs[4:])
    assert [a["outcome"] for a in st.attempts_on(tid)] == ["failure"]
    again = pickle.loads(pickle.dumps(st))  # kept between commands without its indexes, which come back
    assert [p.task for p in again.patches_for(tid)] == [tid] and len(again.attempts_on(tid)) == 1


def test_the_viewer_reads_only_the_coords_no_other_contains_and_of_those_only_what_the_newest_lacks(tmp_path, monkeypatch):
    """Erdős #902's viewer listed every one of 95 coords whole, 57,000 files each: 55 s to start. 60 of them were
    merged into another, with nothing to show the other hasn't."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True).stdout.decode().strip()  # noqa: E731
    evs, tid = project_events()
    for ev in evs[:2]:
        coordgit.append(tmp_path, BOSS, ev)
    a = git("rev-parse", coordgit.REF)
    coordgit.append(tmp_path, ANA, evs[2])
    b = git("rev-parse", coordgit.REF)                      # a, and the claim
    git("update-ref", coordgit.REF, a)
    other = E.create(BOSS, "task.created", 3, key="b", title="B", zone=["b.py"], accept="true")
    coordgit.append(tmp_path, BOSS, other)                  # a, and task b: our coord, apart from b
    for peer, commit in (("bob", b), ("old", a)):           # old: contained in both, nothing of its own
        git("config", "--add", "legion.peer", peer)
        git("update-ref", f"{coordgit.PEERS}{peer}/coord", commit)
    reads = []
    for name in ("read_pairs", "blob_pairs"):
        real = getattr(coordgit, name)
        monkeypatch.setattr(coordgit, name, lambda *x, real=real, name=name: reads.append(name) or real(*x))
    memo = {}
    got = coordgit.view_pairs(tmp_path, fetch=False, memo=memo)
    assert sorted(ev["id"] for _, ev in got) == sorted(ev["id"] for ev in [*evs, other])  # each event once
    assert len(memo[" independent"][1]) == 2 and a not in memo[" independent"][1]
    whole = ["read_pairs", "blob_pairs"]  # read_pairs reads its blobs with blob_pairs
    assert reads == [*whole, "blob_pairs"]  # the newest whole, of the other one only what it adds
    reads.clear()
    assert len(coordgit.view_pairs(tmp_path, fetch=False, memo=memo)) == 4 and reads == []  # nothing moved
    assert len(coordgit.view_pairs(tmp_path, fetch=False, memo={})) == 4 and reads == [*whole, "blob_pairs"]
