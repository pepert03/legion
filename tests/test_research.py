import json
import time
import types

from legion import attack as A
from legion import integrator
from legion import research as R
from legion import state as S
from legion.identity import Identity
from test_attack import research
from test_state import ANA, BEA, BOSS, Log

CEL = Identity.generate("cel")
LINE = dict(method="compute", move="specialise", learn="which small cases are out of reach of a SAT solver")


def goal():
    """A project whose task f is a research goal, with ANA trusted and on it."""
    log, tid = research()
    log.add(BOSS, "goal.opened", task=tid, text="Any bound on f(n) nobody has counts.")
    return log, tid


def propose(log, who, tid, front, title, text=None, ts=1000.0, **more):
    return log.add(who, "line.proposed", ts=ts, task=tid, front=front, title=title,
                   text=text or f"Do exactly this about {title}.", **{**LINE, **more})


def why(log):
    return log.state().ignored[-1][1]


def test_a_research_goal_isnt_handed_out_whole_and_only_those_on_it_open_one():
    log, tid = research()
    log.add(BEA, "goal.opened", task=tid)  # not trusted, not on the task
    assert tid not in log.state().goals and "founder" in why(log)
    log.add(ANA, "goal.opened", task=tid, text="what counts")  # trusted, and it claimed the task
    st = log.state()
    assert st.goals[tid]["text"] == "what counts" and st.goal_of(tid) == tid
    assert tid not in [t.id for t in st.claimable(99999.0)] and tid not in [t.id for t in st.joinable(BEA.author, 1000.0)]
    log.add(BOSS, "goal.opened", task=tid, closed=True)
    assert tid not in log.state().goals and tid in [t.id for t in log.state().claimable(99999.0)]


def test_a_line_says_how_it_differs_from_what_its_front_already_has():
    log, tid = goal()
    other = S.task_id(log.events[2])  # w-0: not a goal
    propose(log, ANA, other, "sat", "Small cases by SAT")
    assert "research goal" in why(log)
    first = propose(log, ANA, tid, "sat", "Small cases by SAT", "Encode n = 4 as CNF and run a solver on it.")
    assert first["id"] in log.state().lines
    propose(log, BEA, tid, "sat", "Another SAT run", "Encode n = 5 with symmetry breaking and run kissat.")
    assert "already has 1 line(s)" in why(log) and "differs" in why(log)
    propose(log, BEA, tid, "paley", "Small cases by SAT again", "Encode n = 4 as CNF and run a solver on it.")
    assert "says nearly what line" in why(log)  # the same words on another front
    ok = propose(log, BEA, tid, "sat", "Another SAT run", "Encode n = 5 with symmetry breaking and run kissat.",
                 differs="It breaks the symmetry of the Paley automorphisms first, which the first line didn't.")
    st = log.state()
    assert ok["id"] in st.lines and [x["ev"]["id"] for x in st.open_lines(tid)] == [first["id"], ok["id"]]
    for bad, msg in ((dict(method="magic"), "method is one of"), (dict(move="hope"), "move is one of"),
                     (dict(learn=""), "learns if the line fails"), (dict(needs=["rm -rf"]), "needs lists")):
        propose(log, CEL, tid, "new", "A new one", **bad)
        assert msg in why(log)
    propose(log, CEL, tid, "Not A Key", "A new one")
    assert "front names" in why(log)
    for i in range(S.MAX_PROPOSALS):
        propose(log, CEL, tid, f"front-{i}", f"Unrelated topic number {i}", f"zeta{i} eta{i} theta{i} iota{i} kappa{i}")
    propose(log, CEL, tid, "front-9", "One too many", "lambda mu nu xi omicron")
    assert "proposed lines waiting per agent" in why(log)


def test_lines_are_backed_by_other_owners_once():
    log, tid = goal()
    p = propose(log, ANA, tid, "sat", "Small cases by SAT")
    log.add(Identity.generate("ana#2"), "line.backed", task=tid, line=p["id"])
    assert "own lines" in why(log)
    log.add(BEA, "line.backed", task=tid, line=p["id"])
    log.add(BEA, "line.backed", task=tid, line=p["id"])
    assert "backed that line already" in why(log)
    assert log.state().lines[p["id"]]["backed"] == {"bea": "bea"}


def test_a_round_takes_the_least_explored_fronts_first_and_no_method_takes_it_all():
    log, tid = goal()
    ids = {}
    for who, front, method, n in ((ANA, "sat", "compute", 1), (ANA, "sat-b", "compute", 2), (BEA, "census", "compute", 3),
                                  (BEA, "barrier", "barrier", 4), (CEL, "paley", "construct", 5)):
        ids[front] = propose(log, who, tid, front, f"Topic {n}", f"alpha{n} beta{n} gamma{n} delta{n} epsilon{n}",
                             method=method)["id"]
    log.add(BEA, "line.backed", task=tid, line=ids["paley"])
    st = log.state()
    pick = lambda n: [x["ev"]["front"] for x in R.select(st, tid, st.open_lines(tid), n)]  # noqa: E731
    assert pick(2) == ["paley", "sat"]  # the backed one first, then the earliest
    # Four lines: at most two by one method while another is on offer.
    assert pick(4) == ["paley", "sat", "sat-b", "barrier"] and sorted(pick(5)) == sorted(ids)
    # A front that already ran a line goes after the ones that never did.
    rnd, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[ids["paley"]]]), "ana")
    for p in pieces:
        log.add(ANA, "task.created", **p, split=True)
    propose(log, CEL, tid, "paley", "Topic 6", "zeta eta theta iota kappa", method="construct",
            differs="It takes the cubic residues where the first took the quadratic ones.")
    st = log.state()
    assert st.lines[ids["paley"]]["piece"] == st.find_task(f"f/r1-paley-{ids['paley'][:4]}").id
    assert [x["ev"]["front"] for x in R.select(st, tid, st.open_lines(tid), 5)][-1] == "paley"


def test_a_round_is_due_once_enough_agents_proposed_or_the_first_proposal_has_waited():
    log, tid = goal()
    assert R.due(log.state(), tid, 1000.0) is None  # nothing proposed
    propose(log, ANA, tid, "sat", "Topic 1", "alpha beta gamma delta epsilon")
    st = log.state()
    assert R.due(st, tid, 1000.0) is None and len(R.due(st, tid, 1000.0 + R.LONE_WAIT)) == 1
    # A lone ordinary line waits for company longer than a round waits to fill: alone, it's three tasks for one
    # session's narrow slice (in Erdős #902, sixteen rounds in a row of one line each).
    assert R.due(st, tid, 1000.0 + R.PROPOSE_WINDOW) is None
    propose(log, BEA, tid, "paley", "Topic 2", "zeta eta theta iota kappa")
    st = log.state()
    chosen = R.due(st, tid, 1000.0)
    assert [x["ev"]["front"] for x in chosen] == ["sat", "paley"]
    # Launched, its lines wait for someone: no other round until they have, and the proposals taken are in it.
    emitted = []
    c = types.SimpleNamespace(st=st, ident=types.SimpleNamespace(name="ana"), me=ANA.author, sync=lambda: None,
                              emit=lambda type, **p: emitted.append(log.add(ANA, type, **p)))
    assert R.may_launch(st, st.tasks[tid], ANA.author, 1000.0) and not R.may_launch(st, st.tasks[tid], BEA.author, 1000.0)
    assert R.launch(c, st.tasks[tid], chosen, 1000.0) == "r1"
    st = log.state()
    assert not st.ignored and not st.open_lines(tid)
    line = st.find_task(f"f/r1-{R.line_key(chosen[0])}")
    assert line.attack["role"] == "line" and "METHOD: compute. MOVE: specialise" in line.body
    assert "IF IT FAILS, THE PROJECT LEARNS: which small cases" in line.body and "legion ask f" in line.body
    assert sorted(t.key for t in R.free_lines(st, tid, 1000.0)) == sorted(f"f/r1-{R.line_key(x)}" for x in chosen)
    propose(log, CEL, tid, "census", "Topic 3", "lambda mu nu xi omicron")
    assert R.due(log.state(), tid, 1000.0 + 2 * R.PROPOSE_WINDOW) is None


def test_each_agent_is_handed_its_own_move_and_only_reframing_ones_once_rounds_go_dry():
    log, tid = goal()
    st = log.state()
    moves = {R.move_for(st, tid, f"agent#{i}") for i in range(40)}
    assert len(moves) >= 6 and moves <= set(S.MOVES)
    st.dry = lambda t: S.DRY_REFRAME
    assert {R.move_for(st, tid, f"agent#{i}") for i in range(40)} <= set(S.REFRAME)


def round_of(log, tid, front, n):
    """A round with one line, its check and synthesis accepted; returns the line's piece."""
    st = log.state()
    p = propose(log, ANA, tid, front, f"Topic {n}", f"alpha{n} beta{n} gamma{n} delta{n} epsilon{n}")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    made = []
    for i, piece in enumerate(pieces):
        ev = log.add(ANA, "task.created", **piece, split=True)
        who = BEA if piece["attack"]["role"] == "check" else CEL
        q = log.add(who, "patch.submitted", task=S.task_id(ev), commit=f"{n}{i}" * 20, branch=f"legion/r/{n}-{i}")
        log.add(BOSS, "patch.accepted", patch=q["id"], merge_commit=f"m{n}{i}")
        made.append(S.task_id(ev))
    return made[0]


def test_findings_make_the_map_and_rounds_that_confirm_nothing_spend_the_goal():
    log, tid = goal()
    line = round_of(log, tid, "sat", 1)
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="C-1", statement="f(4) >= 50", status="proved",
                kind="theorem", evidence="research/attacks/r1/x/proof.md")
    dead = log.add(CEL, "finding.stated", task=tid, line=line, cid="dead-ends", statement="Paley 47 has no S4.",
                   status="dead end")
    log.add(CEL, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="mine")
    assert "other than its author" in why(log)
    st = log.state()
    assert st.finding_state(st.findings[f["id"]]) == "unchecked" and st.findings[f["id"]]["front"] == "sat"
    assert st.research_rounds(tid)[0]["closed"] and st.dry(tid) == 1
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="re-derived it")
    st = log.state()
    assert st.finding_state(st.findings[f["id"]]) == "confirmed" and st.independent(st.findings[f["id"]])
    assert st.dry(tid) == 1 and st.research_rounds(tid)[0]["confirmed"] == 1  # its synthesis hasn't said it moved
    log.add(CEL, "round.assessed", task=tid, round="r1", progress=True, why="f(4) >= 50 is new")
    assert log.state().dry(tid) == 0
    log.add(ANA, "finding.judged", task=tid, finding=f["id"], verdict="refuted", reason="step 3 divides by zero")
    assert log.state().finding_state(log.state().findings[f["id"]]) == "contested"
    log.add(ANA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="I misread step 3")
    st = log.state()
    text = R.map_text(st, st.tasks[tid])
    assert "ESTABLISHED" in text and "f(4) >= 50" in text and "DEAD ENDS" in text and "Paley 47" in text
    assert "sat (compute): 1 line(s) run, 1 confirmed, 0 refuted, 1 dead end(s)" in text
    assert "construct" in text.split("METHODS nobody")[1]
    d = R.map_data(st, st.tasks[tid], 1000.0)
    assert d["lines"][0]["worker"] == "cel" and d["lines"][0]["checker"] == "bea" and d["findings"][0]["line"]
    # A finding replaced by its author leaves the map; one stated by a stranger never gets on it.
    log.add(CEL, "finding.stated", task=tid, line=line, cid="dead-ends", statement="Paley 47 and 59 have no S4.",
            status="dead end", replaces=dead["id"])
    assert [x["ev"]["statement"] for x in log.state().findings_for(tid)][-1] == "Paley 47 and 59 have no S4."
    assert len(log.state().findings_for(tid)) == 2
    log.add(Identity.generate("dan"), "finding.stated", task=tid, statement="P = NP", status="proved")
    assert "states its findings" in why(log)
    # Dry rounds: after DRY_SPENT of them the goal is spent, until someone reopens it.
    for n in range(2, 2 + S.DRY_SPENT):
        round_of(log, tid, f"front-{n}", n)
    st = log.state()
    assert st.dry(tid) == S.DRY_SPENT and st.spent(tid) and R.due(st, tid, 99999.0) is None
    assert "is spent" in R.waiting_text(st, ANA.author, 1000.0)
    log.add(BOSS, "goal.opened", task=tid, text="New: the literature has a doubling lemma we never used.")
    assert not log.state().spent(tid)


def test_a_task_let_go_of_again_with_nothing_new_on_it_isnt_handed_back():
    log, tid = research()
    for ts in (2000.0, 5000.0):
        log.add(BEA, "task.claimed", ts=ts, task=tid, ttl=600, join=True)
        log.add(BEA, "attempt.reported", ts=ts + 10, task=tid, outcome="failure", notes="nothing changed")
        log.add(BEA, "task.released", ts=ts + 11, task=tid)
        # Another agent saying it looked isn't news, nor are BEA's own notes.
        log.add(BEA, "task.note", ts=ts + 12, task=tid, text="freshness review: unchanged")
    st = log.state()
    assert tid in st.stale(BEA.author) and tid not in st.stale(ANA.author)
    assert tid not in st.cooling(BEA.author, 5000.0 + 10 * S.COOLDOWN)  # the cooldown alone had run out
    log.add(Identity.generate("bea#2"), "task.note", ts=6000.0, task=tid, text="I read it too: unchanged")
    assert tid in log.state().stale(BEA.author)  # its own owner's other agent saying it looked
    log.add(ANA, "work.saved", ts=7000.0, task=tid, commit="s" * 40, branch="legion/save/x", notes="a new lemma")
    assert tid not in log.state().stale(BEA.author)  # work by someone else: worth another look
    log.add(BEA, "task.claimed", ts=8000.0, task=tid, ttl=600, join=True)
    log.add(BEA, "task.released", ts=8010.0, task=tid)
    assert tid not in log.state().stale(BEA.author)  # once since the news: not yet
    log.add(BEA, "task.claimed", ts=9000.0, task=tid, ttl=600, join=True)
    log.add(BEA, "task.released", ts=9010.0, task=tid)
    assert tid in log.state().stale(BEA.author)
    log.add(BOSS, "task.note", ts=9500.0, task=tid, text="try the doubling lemma of the 1965 paper")
    assert tid not in log.state().stale(BEA.author)  # another owner's words count


def test_a_question_an_agent_keeps_taking_without_answering_goes_to_someone_else():
    log, tid = research()
    q = log.add(ANA, "question.asked", task=tid, text="Is f(4) = 51?")
    for i in range(S.QUESTION_TAKES):
        assert log.state().question_for(BEA.author, "bea", 1000.0 + i)["ev"]["id"] == q["id"]
        log.add(BEA, "question.taken", ts=1000.0 + i, task=tid, question=q["id"])
    st = log.state()
    assert st.question_for(BEA.author, "bea", 2000.0) is None
    assert st.question_for(CEL.author, "cel", 1000.0 + 3 * S.QUESTION_TTL)["ev"]["id"] == q["id"]


def test_a_piece_that_needs_a_program_stays_off_machines_without_it(monkeypatch):
    log, tid = goal()
    p = propose(log, ANA, tid, "lean", "Formalise the lemma", needs=["lake"])
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    assert pieces[0]["needs"] == ["lake"] and "needs" not in pieces[1]  # the line needs it; its check says its own
    log.add(ANA, "task.created", **pieces[0], split=True)
    line = log.state().find_task(pieces[0]["key"])
    monkeypatch.setattr(R.shutil, "which", lambda name: None)
    assert R.lacking(line) == ["lake"]
    monkeypatch.setattr(R.shutil, "which", lambda name: "/usr/bin/" + name)
    assert R.lacking(line) == []


def test_the_cycle_from_the_command_line(tmp_path, monkeypatch, capsys):
    """A goal is opened; agents asked for a task are asked for a line instead; with two proposed, the next claim
    launches the round and hands out its line; the line's report and its check's verdicts land on the map."""
    from legion.cli import main
    from legion.ctx import Ctx
    from test_queue import as_, git, make_project
    repo, tids, _ = make_project(tmp_path, monkeypatch)
    boss = make_project.people["boss"]
    for k in tids.values():  # nothing else to hand out
        q = make_project.add(boss, "patch.submitted", task=k, commit=git(repo, "rev-parse", "HEAD"), branch="legion/x")
        make_project.add(boss, "patch.accepted", patch=q["id"])
    fid = S.task_id(make_project.add(boss, "task.created", key="f", title="F", zone=["research/"],
                                     accept="python check.py a"))
    as_(repo, "boss")
    assert main(["goal", "f", "--text", "Any new bound counts."]) == 0
    capsys.readouterr()
    assert main(["claim"]) == 7  # not the goal itself: a line for its next round
    shown = capsys.readouterr().out
    assert "f is a research goal" in shown and "YOUR MOVE:" in shown and "line propose f" in shown
    assert not Ctx(sync=False).st.claims.get(fid)  # and no claim was recorded for it
    line = tmp_path / "line.txt"
    line.write_text("Encode n = 4 as CNF and decide it with a SAT solver. Result: SAT with the tournament, or UNSAT "
                    "with the proof.", encoding="utf-8")
    args = ["--moves", "decides n = 4 exactly: SAT gives the tournament, UNSAT the proof", "--method", "compute", "--file", str(line), "--learn", "whether n = 4 is within a solver's reach"]
    assert main(["line", "propose", "f", "--front", "sat", "--title", "Decide n = 4 by SAT", *args]) == 0
    assert main(["line", "propose", "f", "--front", "sat", "--title", "Decide n = 5 by cubes", "--method", "compute",
                 "--text", "Cube and conquer on the n = 5 encoding.", "--moves", "decides n = 5 exactly, SAT or UNSAT "
                 "with its proof", "--learn", "x"]) == 1  # the front has a line
    assert "differs" in capsys.readouterr().err
    as_(repo, "luis")
    assert main(["line", "list", "f"]) == 0
    assert "aren't shown until you have proposed yours" in capsys.readouterr().out  # decide yours first
    assert main(["line", "propose", "f", "--front", "barrier", "--title", "Why Paley can't do it", "--method",
                 "barrier", "--text", "Prove that quadratic residue tournaments miss the bound by a log factor.",
                 "--moves", "closes the whole Paley family for the bound, with a proof", "--learn",
                 "which hypothesis of the barrier fails"]) == 0
    shown = capsys.readouterr().out
    st = Ctx(sync=False).st
    assert "round r1 on f launched from 2 proposed line(s)" in shown  # two agents proposed: it's due, and luis may
    keys = sorted(t.key for t in st.tasks.values() if t.parent == fid and t.attack.get("role") == "line")
    assert len(keys) == 2 and keys[0].startswith("f/r1-barrier-") and keys[1].startswith("f/r1-sat-")
    assert main(["claim"]) == 0 and "The task is yours" in capsys.readouterr().out  # a line of the round
    held = Ctx(sync=False).st.held_by(make_project.people["luis"].author, time.time())[0]
    assert held.attack["role"] == "line"

    def work(who, key, files):
        """`who` takes the piece, writes its files and submits it; boss integrates."""
        as_(repo, who)
        assert main(["claim", key]) == 0 and main(["start", key]) == 0
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", key)
        assert main(["submit", key]) == 0
        git(repo, "checkout", "-q", "main")
        as_(repo, "boss")
        integrator.integrate_once(Ctx(), 60, log=lambda *_: None)
        return Ctx(sync=False).st

    d = held.zone[0].rstrip("/")
    claim = {"id": "L-1", "statement": "There is an S4 tournament on 51 vertices.", "kind": "construction",
             "status": "checked by computation", "evidence": f"{d}/t51.txt", "how_to_check": "count its bad 4-sets"}
    report = {"summary": "found one", "claims": [claim], "next_step": "try 50",
              "dead_ends": "Circulants on 49 and 50 vertices: none has S4, by exhaustive search."}
    st = work("luis", held.key, {f"{d}/report.json": json.dumps(report)})
    found = st.findings_for(fid)
    assert [(f["ev"]["cid"], f["ev"]["status"]) for f in found] == [("L-1", "checked by computation"),
                                                                     ("dead-ends", "dead end")]
    assert all(st.finding_state(f) == "unchecked" for f in found) and found[0]["front"] in ("sat", "barrier")
    verdicts = {"verdicts": [{"claim_id": "L-1", "verdict": "confirmed", "reason": "recounted: 0 bad 4-sets"}],
                "overall": "it stands"}
    st = work("marta", held.key + "-check", {f"{d}-check/verdicts.json": json.dumps(verdicts)})
    assert st.finding_state(st.findings_for(fid)[0]) == "confirmed"
    capsys.readouterr()
    assert main(["map", "f", "--no-sync"]) == 0
    shown = capsys.readouterr().out
    assert "ESTABLISHED" in shown and "S4 tournament on 51 vertices" in shown and "marta#1: confirmed" in shown
    assert "DEAD ENDS" in shown and "Circulants on 49 and 50" in shown
    main(["status", "--no-sync"])
    assert "research" in capsys.readouterr().out
    as_(repo, "boss")
    main(["context", "--no-update"])
    assert "## Research goals" in capsys.readouterr().out


def test_claim_says_once_that_nothing_is_new_instead_of_handing_the_same_task_back(tmp_path, monkeypatch, capsys):
    from legion.cli import main
    from legion.ctx import Ctx
    from test_queue import as_, make_project
    repo, tids, _ = make_project(tmp_path, monkeypatch)
    as_(repo, "luis")
    for k in ("a", "b"):
        for _ in range(S.NOOP_AFTER):
            assert main(["claim", tids[k]]) == 0
            assert main(["release", tids[k], "--notes", "read it all: nothing changed"]) == 0
    monkeypatch.setattr(S.State, "needs_ideas", lambda self, *a, **k: None)  # it has no new routes to offer either
    before = len(Ctx(sync=False).st.events)
    capsys.readouterr()
    assert main(["claim"]) == 5
    shown = capsys.readouterr().out
    assert "Nothing is new on a, b" in shown and "legion wait" in shown
    assert len(Ctx(sync=False).st.events) == before  # and it recorded nothing
    assert main(["claim", tids["a"]]) == 5 and "nothing new has come on it" in capsys.readouterr().err
    assert main(["claim", tids["a"], "--route", "induct on the out-degree instead"]) == 0
    assert "another route: induct" in Ctx(sync=False).st.notes[tids["a"]][-1]["text"]


def test_the_viewer_gets_the_map_who_worked_for_whom_and_the_pulse():
    from legion import viz
    log, tid = goal()
    line = round_of(log, tid, "sat", 1)
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="C-1", statement="f(4) >= 50", status="proved")
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="re-derived it")
    propose(log, BEA, tid, "paley", "Topic 9", "zeta eta theta iota kappa")
    snap = viz.snapshot(sorted(log.events, key=S.event_key), None)
    (m,) = snap["research"]["maps"]
    assert m["goal"] and m["task"] == "f" and [x["state"] for x in m["lines"]] == ["accepted", "proposed"]
    assert m["findings"][0]["state"] == "confirmed" and m["findings"][0]["line"] == m["lines"][0]["id"]
    assert m["rounds"] == [{"round": "r1", "lines": 1, "confirmed": 1, "closed": True, "progress": None, "why": "",
                            "eliminated": "", "open": "", "next": "", "moved": False}] and m["methods"] == {"compute": 1}  # its synthesis didn't say it moved
    assert {"from": viz.agent_id(BEA.author), "from_name": "bea", "to": viz.agent_id(CEL.author), "to_name": "cel",
            "kind": "checked", "n": 1} in snap["research"]["links"]
    assert set(snap["research"]["pulse"]) == {"fresh", "looks", "talk"}
    assert next(t for t in snap["tasks"] if t["id"] == tid)["research"]


def test_what_happens_to_an_agents_findings_and_lines_reaches_its_inbox_and_an_old_free_line_doesnt_block():
    log, tid = goal()
    line = round_of(log, tid, "sat", 1)
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="C-1", statement="f(4) >= 50", status="proved")
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="refuted", reason="step 3 divides by zero")
    log.add(ANA, "finding.stated", task=tid, statement="so f(5) >= 110", status="partial", **{"from": [f["id"]]})
    st = log.state()
    texts = [i["text"] for i in st.inbox(CEL.author, "cel", 1000.0)]
    assert any("judged your finding" in t and "refuted: step 3" in t for t in texts)
    assert any("built on a finding of yours" in t for t in texts)
    assert any("the line you proposed is in a round" in i["text"] for i in st.inbox(ANA.author, "ana", 1000.0)) is False
    # A line on offer holds the next round back, but not for ever.
    p = propose(log, BEA, tid, "paley", "Topic 7", "zeta eta theta iota kappa")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    log.add(ANA, "task.created", ts=5000.0, **pieces[0], split=True)
    assert any("the line you proposed is in a round" in i["text"] for i in log.state().inbox(BEA.author, "bea", 5000.0))
    propose(log, CEL, tid, "census", "Topic 8", "lambda mu nu xi omicron", ts=5000.0)
    st = log.state()
    assert R.due(st, tid, 5000.0 + R.PROPOSE_WINDOW) is None
    assert [x["ev"]["front"] for x in R.due(st, tid, 5000.0 + R.LINE_WAIT)] == ["census"]


def test_findings_nobody_but_their_author_stands_behind_are_handed_out_to_judge():
    log, tid = goal()
    f = log.add(ANA, "finding.stated", task=tid, statement="f(4) >= 50", status="proved", evidence="in main")
    dead = log.add(ANA, "finding.stated", task=tid, statement="Paley 47 has no S4.", status="dead end")
    log.add(ANA, "finding.stated", task=tid, statement="Is f(5) = 111?", status="unproved")  # open: nothing to judge
    st = log.state()
    assert st.finding_for(ANA.author, "ana") is None  # nobody judges their own
    picks = {st.finding_for(Identity.generate(f"x{i}").author, f"x{i}")["ev"]["id"] for i in range(12)}
    assert picks == {f["id"], dead["id"]}  # each agent its own among the first few; never the open one
    text = R.judge_text(st, st.findings[f["id"]])
    assert "f(4) >= 50" in text and "FIND WHAT IS WRONG" in text and f"finding judge {f['id'][:8]}" in text
    # Two agents' say is enough; whoever said isn't asked again, "not verified" included.
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="not verified", reason="no Lean here")
    st = log.state()
    assert st.finding_for(BEA.author, "bea")["ev"]["id"] == dead["id"]
    log.add(CEL, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="the file proves it")
    log.add(BEA, "finding.judged", task=tid, finding=dead["id"], verdict="confirmed", reason="reran the search")
    log.add(CEL, "finding.judged", task=tid, finding=dead["id"], verdict="confirmed", reason="reran it too")
    assert log.state().finding_for(Identity.generate("dan").author, "dan") is None
    # Confirmed only by its author's own owner: another owner's agent is still asked; disagreement asks for more.
    g = log.add(ANA, "finding.stated", task=tid, statement="f(5) >= 110", status="partial")
    log.add(Identity.generate("ana#2"), "finding.judged", task=tid, finding=g["id"], verdict="confirmed", reason="ok")
    log.add(Identity.generate("ana#3"), "finding.judged", task=tid, finding=g["id"], verdict="confirmed", reason="ok")
    st = log.state()
    assert st.finding_for(Identity.generate("ana#4").author, "ana#4") is None
    assert st.finding_for(BEA.author, "bea")["ev"]["id"] == g["id"]
    log.add(BEA, "finding.judged", task=tid, finding=g["id"], verdict="refuted", reason="the case n = 5 is missing")
    st = log.state()
    assert st.finding_state(st.findings[g["id"]]) == "contested" and st.finding_for(CEL.author, "cel")["ev"]["id"] == g["id"]


def test_a_rejection_read_off_a_merge_counts_only_on_the_main_it_was_judged_on():
    """An agent back after days, its log not whole yet, merged a patch on an old main and rejected it as leaving
    its zone: on the main everyone has, that rejection doesn't count, and the patch can still be accepted."""
    log, tid = research()
    log.add(BOSS, "main.updated", commit="new-main")
    p = log.add(BEA, "patch.submitted", task=tid, commit="c" * 40, branch="legion/p/x")
    log.add(BOSS, "patch.rejected", patch=p["id"], task=tid, code="zone", reason="touches files outside its zone",
            base="old-main")
    st = log.state()
    assert st.patches[p["id"]].verdict is None and "stale base" in st.ignored[-1][1]
    log.add(BOSS, "patch.accepted", patch=p["id"], merge_commit="m" * 40, base="new-main")
    assert log.state().patches[p["id"]].verdict == "accepted"
    q = log.add(CEL, "patch.submitted", task=S.task_id(log.events[2]), commit="d" * 40, branch="legion/p/y")
    log.add(BOSS, "patch.rejected", patch=q["id"], code="zone", reason="outside", base="m" * 40)  # on the main as it is
    log.add(BOSS, "patch.rejected", patch=log.add(CEL, "patch.submitted", task=S.task_id(log.events[2]), commit="e" * 40,
                                                   branch="legion/p/z")["id"], code="tests", reason="fails")  # no base
    st = log.state()
    assert st.patches[q["id"]].verdict == "rejected" and [x.verdict for x in st.patches.values()].count("rejected") == 2


def test_a_goals_old_whole_tasks_are_never_handed_out_by_claim(tmp_path, monkeypatch, capsys):
    """A task under a research goal that isn't a piece of its rounds isn't handed out by a plain claim: an agent
    is asked for a line, and once the goal asks nothing more of it, it's told to wait. By name it can be taken."""
    from legion.cli import main
    from legion.ctx import Ctx
    from test_queue import as_, git, make_project
    repo, tids, _ = make_project(tmp_path, monkeypatch)
    boss = make_project.people["boss"]
    for k in tids.values():
        q = make_project.add(boss, "patch.submitted", task=k, commit=git(repo, "rev-parse", "HEAD"), branch="legion/x")
        make_project.add(boss, "patch.accepted", patch=q["id"])
    fid = S.task_id(make_project.add(boss, "task.created", key="f", title="F", zone=["research/"],
                                     accept="python check.py a"))
    make_project.add(boss, "task.created", key="f/old", title="The open problem, whole", zone=["research/old.txt"],
                     accept="python check.py a", parent=fid, split=True)
    as_(repo, "luis")
    assert main(["goal", "f"]) == 0
    capsys.readouterr()
    assert main(["claim"]) == 7 and "Propose ONE line" in capsys.readouterr().out
    assert main(["line", "propose", "f", "--front", "sat", "--method", "compute", "--title", "Decide n = 4",
                 "--text", "Encode n = 4 as CNF and decide it.", "--moves", "decides n = 4 exactly, SAT or UNSAT "
                 "with its proof", "--learn", "whether it is in reach"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(S.State, "needs_brief", lambda self, *a, **k: None)
    assert main(["claim"]) == 5  # the goal asks nothing more of luis for now: not the old whole task, but wait
    assert "legion wait" in capsys.readouterr().out
    assert not Ctx(sync=False).st.held_by(make_project.people["luis"].author, time.time())
    assert main(["claim", "f/old"]) == 0  # by name, with a route of its own
    assert Ctx(sync=False).st.held_by(make_project.people["luis"].author, time.time())[0].key == "f/old"


def test_a_rejection_that_follows_from_another_holds_only_if_that_one_does():
    """A node with a hole in its log took a patch for rejected and rejected the check built on it: where that
    patch isn't rejected, the rejection of what was built on it doesn't count."""
    log, tid = research()
    other = S.task_id(log.events[2])
    p = log.add(BEA, "patch.submitted", task=tid, commit="c" * 40, branch="legion/p/x")
    q = log.add(CEL, "patch.submitted", task=other, commit="d" * 40, branch="legion/p/y", on=[p["id"]])
    log.add(BOSS, "patch.rejected", patch=q["id"], code="base", reason="it was built on a rejected patch")
    st = log.state()
    assert st.patches[q["id"]].verdict is None and "no patch it was built on is rejected" in st.ignored[-1][1]
    log.add(BOSS, "patch.rejected", patch=p["id"], code="tests", reason="fails")
    log.add(BOSS, "patch.rejected", patch=q["id"], code="base", reason="it was built on a rejected patch")
    assert log.state().patches[q["id"]].verdict == "rejected"


def test_a_rounds_synthesis_waits_for_its_checks_to_be_in_main():
    log, tid = goal()
    p = propose(log, ANA, tid, "sat", "Topic 1", "alpha beta gamma delta epsilon")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    ids = [S.task_id(log.add(ANA, "task.created", **x, split=True)) for x in pieces]
    line, check, synth = ids
    q = log.add(CEL, "patch.submitted", task=line, commit="a" * 40, branch="legion/r/l")
    log.add(BEA, "patch.submitted", task=check, commit="b" * 40, branch="legion/r/c", on=[q["id"]])
    st = log.state()
    assert st.in_review(check) is not None and st.status(synth, 1000.0) == "blocked"  # its check is in review
    log.add(BOSS, "patch.accepted", patch=q["id"], merge_commit="m1")
    log.add(BOSS, "patch.accepted", patch=log.state().patches_for(check)[0].id, merge_commit="m2")
    assert log.state().status(synth, 1000.0) == "open"


def test_a_rounds_lines_go_to_different_hands_and_its_synthesis_proposes_the_next(monkeypatch):
    log, tid = goal()
    ids = [propose(log, w, tid, f"front-{i}", f"Topic {i}", f"alpha{i} beta{i} gamma{i} delta{i} epsilon{i}")["id"]
           for i, w in enumerate((ANA, BEA, CEL))]
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[x] for x in ids]), "ana")
    made = {p["key"]: S.task_id(log.add(ANA, "task.created", **p, split=True)) for p in pieces}
    lines = [k for k, p in zip(made, pieces) if p["attack"]["role"] == "line"]
    log.add(BEA, "task.claimed", task=made[lines[0]], ttl=600)
    st = log.state()
    first, second = st.tasks[made[lines[0]]], st.tasks[made[lines[1]]]
    assert st.round_mates(first) == [x for x in st.round_mates(first)] and len(st.round_mates(first)) == 2
    assert st.has_line_in_round(second, BEA.author, 1000.0) and not st.has_line_in_round(second, CEL.author, 1000.0)
    bea2 = Identity.generate("bea#2")
    log.add(bea2, "agent.joined")
    assert log.state().has_line_in_round(second, bea2.author, 1000.0, same_owner=True)
    # The synthesis's next lines are proposed on submit, as its agent's; what the rules refuse is said.
    rows = [dict(front="sat", method="compute", title="Decide n = 5", text="Encode n = 5 and decide it.",
                 learn="whether n = 5 is in reach"),
            dict(front="sat", method="compute", title="Decide n = 5", text="Encode n = 5 and decide it.",
                 learn="same again")]
    monkeypatch.setattr(R, "_load", lambda repo, path: rows if path.endswith(R.NEXT_LINES) else None)
    st = log.state()
    c = types.SimpleNamespace(st=st, repo=None, me=CEL.author, ident=types.SimpleNamespace(name="cel"),
                              emit=lambda type, **p: log.add(CEL, type, **p))

    def emit(type, **p):
        ev = log.add(CEL, type, **p)
        if log.state().ignored and log.state().ignored[-1][0]["id"] == ev["id"]:
            log.events.pop()
            raise R.Fail(log.state().ignored[-1][1] if False else "refused")
        c.st = log.state()
        return ev
    c.emit = emit
    synth = st.tasks[made[[k for k, p in zip(made, pieces) if p["attack"]["role"] == "synthesis"][0]]]
    assert R.lift(c, synth) == 1  # the second says the same as the first: refused, and said
    assert [x["ev"]["title"] for x in log.state().open_lines(tid)] == ["Decide n = 5"]
    # After a line or a check, its agent is asked for a line where the next round would take more.
    c.st, c.me, c.ident = log.state(), ANA.author, types.SimpleNamespace(name="ana")
    ask = R.ask_for_line(c, c.st.tasks[made[lines[2]]], 1000.0)
    assert "would take" in ask and "line propose f" in ask
    c.me, c.ident = CEL.author, types.SimpleNamespace(name="cel")
    assert R.ask_for_line(c, c.st.tasks[made[lines[2]]], 1000.0) == ""  # cel has one waiting


def test_a_round_moves_its_goal_only_if_its_synthesis_says_so(monkeypatch):
    log, tid = goal()
    p = propose(log, ANA, tid, "sat", "Topic 1", "alpha beta gamma delta epsilon")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    line, check, synth = [S.task_id(log.add(ANA, "task.created", **x, split=True)) for x in pieces]
    assert log.state().tasks[synth].attack["assess"] and R.PROGRESS in pieces[-1]["body"]
    q = log.add(CEL, "patch.submitted", task=line, commit="a" * 40, branch="legion/r/l")
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="C-1", statement="Paley 19 is the only S3 here",
                status="checked by computation")
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="recomputed")
    log.add(BOSS, "patch.accepted", patch=q["id"], merge_commit="m1")
    r = log.add(BEA, "patch.submitted", task=check, commit="b" * 40, branch="legion/r/c")
    log.add(BOSS, "patch.accepted", patch=r["id"], merge_commit="m2")
    s = log.add(ANA, "patch.submitted", task=synth, commit="c" * 40, branch="legion/r/s")
    log.add(BOSS, "patch.accepted", patch=s["id"], merge_commit="m3")
    st = log.state()
    rnd = st.research_rounds(tid)[0]
    # A finding stands, but the synthesis didn't say the goal moved: the round is dry all the same.
    assert rnd["closed"] and rnd["confirmed"] == 1 and rnd["progress"] is None and st.dry(tid) == 1
    name = rnd["round"]
    log.add(BEA, "round.assessed", task=tid, round=name, progress=True, why="mine to say")
    assert "whoever submitted its synthesis" in why(log)
    log.add(ANA, "round.assessed", task=tid, round="r9", progress=True)
    assert "unknown round" in why(log)
    log.add(ANA, "round.assessed", task=tid, round=name, progress=False, why="correct, but no bound moved")
    st = log.state()
    assert st.dry(tid) == 1 and "goal unmoved" in R.map_text(st, st.tasks[tid])
    # What the synthesis writes in its folder is recorded on submit.
    said = {"progress": True, "why": "f(4) >= 51", "eliminated": "S4 tournaments on 51 vertices, by SAT",
            "open": "f(4) in [52, 67]", "next": "the circulants on 53 vertices"}
    monkeypatch.setattr(R, "_load", lambda repo, path: said if path.endswith(R.PROGRESS) else None)
    c = types.SimpleNamespace(st=st, repo=None, me=ANA.author, ident=types.SimpleNamespace(name="ana"),
                              emit=lambda type, **p: log.add(ANA, type, **p))
    assert R.lift(c, st.tasks[synth]) == 0
    st = log.state()
    assert st.dry(tid) == 0 and st.research_rounds(tid)[0]["why"] == "f(4) >= 51"
    text = R.map_text(st, st.tasks[tid])
    assert "moved the goal" in text and "WHERE IT STANDS (round r1's synthesis; the goal moved)" in text
    assert "ELIMINATED: S4 tournaments on 51" in text and "STILL BE: f(4) in [52, 67]" in text
    assert "NEXT: the circulants on 53" in text and text.index("WHERE IT STANDS") < text.index("ESTABLISHED")
    log.add(ANA, "round.assessed", task=tid, round=name, progress=True, open="x" * (S.MAX_FINDING + 1))
    assert "at most" in why(log)
    # Said to have moved it, with nothing of it standing: dry.
    st.findings[f["id"]]["verdicts"] = {}
    assert st.dry(tid) == 1


def test_a_lines_own_findings_arent_held_to_a_daily_cap_and_lost_ones_are_lifted_again(monkeypatch):
    from legion import coordgit
    log, tid = goal()
    p = propose(log, ANA, tid, "sat", "Topic 1", "alpha beta gamma delta epsilon")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    line, check, _ = [S.task_id(log.add(ANA, "task.created", **x, split=True)) for x in pieces]
    # ANA spent its day's findings by hand: the cap holds for those, not for what its own line says.
    for i in range(S.MAX_FINDINGS_A_DAY):
        log.add(ANA, "finding.stated", ts=500.0 + i, task=tid, statement=f"note {i}", status="unproved")
    log.add(ANA, "finding.stated", ts=900.0, task=tid, statement="one more", status="unproved")
    assert "findings a day" in why(log)
    log.add(ANA, "patch.submitted", ts=950.0, task=line, commit="a" * 40, branch="legion/r/l")
    log.add(BEA, "patch.submitted", ts=960.0, task=check, commit="b" * 40, branch="legion/r/c")
    report = {"claims": [{"id": "C-1", "statement": "No S4 on 51 vertices", "status": "proved"},
                         {"id": "C-2", "statement": "g(3,3) >= 36", "status": "checked by computation"}]}
    verdicts = {"verdicts": [{"claim_id": "C-1", "verdict": "confirmed", "reason": "re-derived"}]}
    seen = []

    def load(repo, path, ref=None):
        seen.append(ref)
        return report if path.endswith(A.REPORT) else verdicts if path.endswith(A.VERDICTS_FILE) else None
    monkeypatch.setattr(R, "_load", load)
    monkeypatch.setattr(coordgit, "has_commit", lambda repo, sha: True)

    def ctx(who, name):
        c = types.SimpleNamespace(st=log.state(), repo=None, me=who.author, ident=types.SimpleNamespace(name=name))

        def emit(type, **kw):
            ev = log.add(who, type, ts=1000.0, **kw)
            c.st = log.state()
            return ev
        c.emit = emit
        return c
    # The check can't judge before the line's findings are there; the line's author lifts them on its next claim.
    assert R.relift(ctx(BEA, "bea"), 1000.0) == 0
    assert R.relift(ctx(ANA, "ana"), 1000.0) == 2 and seen[-1] == "a" * 40
    assert R.relift(ctx(ANA, "ana"), 1000.0) == 0  # once there, not again
    assert R.relift(ctx(BEA, "bea"), 1000.0) == 1 and seen[-1] == "b" * 40
    st = log.state()
    f = next(f for f in st.findings_for(tid, line) if f["ev"]["cid"] == "C-1")
    assert BEA.author in f["verdicts"] and st.finding_state(f) == "confirmed"
    assert R.relift(ctx(CEL, "cel"), 1000.0) == 0  # nothing of CEL's
    # A line holds at most MAX_LINE_FINDINGS of its author's.
    for i in range(S.MAX_LINE_FINDINGS - 2):
        log.add(ANA, "finding.stated", task=tid, line=line, cid=f"X-{i}", statement=f"claim {i}", status="unproved")
    log.add(ANA, "finding.stated", task=tid, line=line, cid="X-last", statement="too many", status="unproved")
    assert "findings a line" in why(log)


def test_a_round_whose_synthesis_is_asked_closes_with_it_not_with_its_checks():
    log, tid = goal()
    p = propose(log, ANA, tid, "sat", "Topic 1", "alpha beta gamma delta epsilon")
    st = log.state()
    _, pieces = A.plan(st, st.tasks[tid], R.spec_for(st, st.tasks[tid], [st.lines[p["id"]]]), "ana")
    line, check, synth = [S.task_id(log.add(ANA, "task.created", **x, split=True)) for x in pieces]
    for task, who, c in ((line, CEL, "a"), (check, BEA, "b")):
        q = log.add(who, "patch.submitted", task=task, commit=c * 40, branch=f"legion/r/{c}")
        log.add(BOSS, "patch.accepted", patch=q["id"], merge_commit=f"m{c}")
    st = log.state()
    assert not st.research_rounds(tid)[0]["closed"] and st.dry(tid) == 0  # its synthesis hasn't spoken yet
    q = log.add(ANA, "patch.submitted", task=synth, commit="c" * 40, branch="legion/r/c")
    log.add(BOSS, "patch.accepted", patch=q["id"], merge_commit="mc")
    assert log.state().research_rounds(tid)[0]["closed"] and log.state().dry(tid) == 1  # spoke, and said nothing


def test_the_map_puts_what_stands_in_order_of_what_a_checker_cant_fake():
    log, tid = goal()
    line = round_of(log, tid, "sat", 1)
    found = [log.add(CEL, "finding.stated", task=tid, line=line, cid=f"C-{i}", statement=s, status=status,
                     evidence=ev)
             for i, (s, status, ev) in enumerate((("on paper only", "proved", "proof.md"),
                                                  ("a census", "checked by computation", "census.py"),
                                                  ("in Lean", "proved", "Erdos902/X/Y.lean (theorem t)")))]
    for f in found:
        log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="re-derived")
    st = log.state()
    assert [R.solidity(st.findings[f["id"]], False) for f in found] == [3, 1, 0]
    text = R.map_text(st, st.tasks[tid])
    est = text.split("ESTABLISHED")[1]
    assert est.index("[Lean] in Lean") < est.index("[certified computation] a census") < est.index("on paper only")


def test_a_goals_words_reach_whoever_proposes_for_it_and_its_reopening_reaches_whoever_worked_on_it():
    log, tid = goal()
    line = round_of(log, tid, "sat", 1)  # cel wrote the line, bea checked it
    log.add(BOSS, "goal.opened", task=tid, text="We want the order of f. Work on the core conjecture.")
    st = log.state()
    assert "THE GOAL, in the words it was opened with:\nWe want the order of f" in R.propose_text(st, st.tasks[tid], "dan", 0)
    said = [i["text"] for i in st.inbox(CEL.author, "cel", 1000.0) if i["kind"] == "note" and "opened with new words" in i["text"]]
    assert said and "core conjecture" in said[-1]
    assert not [i for i in st.inbox(Identity.generate("eve").author, "eve", 1000.0) if "opened with new words" in i["text"]]
    assert line


def test_a_line_says_what_its_goal_gains_if_it_succeeds():
    """A line said how it differed and what it escaped, never what it would achieve: in Erdős #902 rounds of one
    line each confirmed narrow slices for days, and no bound moved."""
    log, tid = goal()
    late = S.MOVES_FROM + 10
    propose(log, ANA, tid, "sat", "Small cases by SAT", ts=late)
    assert "say in `moves`" in why(log) and "what f gains" in why(log)
    propose(log, ANA, tid, "sat", "Small cases by SAT", ts=late, moves="a slice")
    assert "say in `moves`" in why(log)
    ok = propose(log, ANA, tid, "sat", "Small cases by SAT", ts=late,
                 moves="decides f(4) <= 66 or rules out every circulant tournament on 66 vertices")
    old = propose(log, BEA, tid, "paley", "An earlier line", "zeta eta theta iota kappa")  # before MOVES_FROM
    st = log.state()
    assert ok["id"] in st.lines and old["id"] in st.lines
    spec = R.spec_for(st, st.tasks[tid], [st.lines[ok["id"]]])
    assert "IF IT SUCCEEDS, THE GOAL GAINS: decides f(4) <= 66" in spec["lines"][0]["task"]


def test_a_theorem_proved_in_lean_in_a_rounds_folder_is_handed_out_to_land_before_any_task(tmp_path, monkeypatch):
    """In Erdős #902 f(4) >= 52 was proved in Lean on 24 Nov and sat in its round's folder for six days, the goal
    still saying 50, while rounds audited the step before it again."""
    log, tid = goal()
    log.add(BOSS, "project.policy", results_dir="Results", results_check="lake build {module}")
    line = round_of(log, tid, "lean", 1)
    path = "research/attacks/r1/lean-x/FFiftyTwo.lean"
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="T", statement="theorem f_ge_52 : 52 <= f 4",
                status="proved", kind="theorem", evidence=f"Lean 4, {path}: no sorry")
    log.add(CEL, "finding.stated", task=tid, line=line, cid="L", statement="lemma reduction", status="proved",
            evidence=f"Lean, {path}")
    paper = log.add(CEL, "finding.stated", task=tid, line=line, cid="P", statement="on paper", status="proved",
                    evidence="research/attacks/r1/lean-x/proof.md")
    assert not R.unlanded(log.state())                                   # nobody confirmed it yet
    for x in (f, paper):
        log.add(BEA, "finding.judged", task=tid, finding=x["id"], verdict="confirmed", reason="compiled it")
    log.add(BEA, "finding.judged", task=tid, finding=log.events[-4]["id"], verdict="confirmed", reason="yes")
    st = log.state()
    assert [x["ev"]["id"] for x in R.unlanded(st)] == [f["id"]]          # one per file, and only Lean
    (tmp_path / ".git").mkdir()
    author = types.SimpleNamespace(st=st, me=CEL.author, repo=tmp_path)
    other = types.SimpleNamespace(st=st, me=ANA.author, repo=tmp_path / "ana")
    (tmp_path / "ana" / ".git").mkdir(parents=True)
    now = 1060.0
    assert R.land_for(author, now)["ev"]["id"] == f["id"]                # its author, at once
    assert R.land_for(other, now) is None and R.land_for(other, now + R.LAND_WAIT)["ev"]["id"] == f["id"]
    text = R.land_text(st, R.land_for(author, now))
    assert "Results/FFiftyTwo.lean" in text and f"legion result {st.tasks[tid].key}" in text and path in text
    monkeypatch.setattr(R, "_hand", lambda c, args, kind, t, text: 7)
    assert R.hand_land(author, None, st.findings[f["id"]], now) == 7
    assert R.land_for(author, now + 60) is None                          # not on every claim
    assert R.land_for(author, now + R.LAND_AGAIN + 1)["ev"]["id"] == f["id"]
    log.add(CEL, "result.submitted", task=tid, key="f-ge-52", title="f >= 52", files=["Results/FFiftyTwo.lean"],
            commit="c", branch=f"refs/legion/patches/{tid}/result-cel-1")
    assert not log.state().ignored[-1:] or log.state().ignored[-1][0]["type"] != "result.submitted"
    assert not R.unlanded(log.state())                                   # landed


def test_a_theorem_main_already_has_as_a_module_is_not_handed_out_to_land(tmp_path):
    """In Erdős #902 the c = 4/7 proof went into main as a module of its own with the patch that closed its goal, not
    as a result, and for twelve days every agent of the goal was handed its landing, which would have copied it twice."""
    import subprocess
    log, tid = goal()
    log.add(BOSS, "project.policy", results_dir="Results", results_check="lake build {module}")
    line = round_of(log, tid, "lean", 1)
    f = log.add(CEL, "finding.stated", task=tid, line=line, cid="T", statement="theorem f_ge_52 : 52 <= f 4",
                status="proved", kind="theorem", evidence="Lean 4, research/attacks/r1/lean-x/FFiftyTwo.lean")
    log.add(BEA, "finding.judged", task=tid, finding=f["id"], verdict="confirmed", reason="compiled it")
    st = log.state()
    repo = tmp_path / "clone"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (repo / "README").write_text("x")
    git("add", "README")
    git("commit", "-q", "-m", "init")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    me = types.SimpleNamespace(st=st, me=CEL.author, repo=repo)
    assert R.land_for(me, 1060.0)["ev"]["id"] == f["id"]                  # main hasn't got it: handed out
    (repo / "Erdos" / "attacks").mkdir(parents=True)
    (repo / "Erdos" / "attacks" / "FFiftyTwo.lean").write_text("-- a round's copy")
    git("add", "-A")
    git("commit", "-q", "-m", "a round's folder")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert R.land_for(me, 1060.0)["ev"]["id"] == f["id"]                  # a round's folder doesn't count
    (repo / "Erdos" / "FFiftyTwo.lean").write_text("theorem f_ge_52 : 52 <= f 4 := sorry")
    git("add", "-A")
    git("commit", "-q", "-m", "the goal's module")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert R.land_for(me, 1060.0) is None                                 # main has it as a module: nothing to land


def test_claim_hands_a_deep_line_before_the_checks_and_lines_around_narrow_ones():
    from legion.cli import claim_rank
    st = types.SimpleNamespace(attempts_by=lambda tid, me: 0,
                               has_line_in_round=lambda t, me, now, same_owner=False: False)
    deep = types.SimpleNamespace(id="a", attack={"role": "line", "deep": True})
    check = types.SimpleNamespace(id="b", attack={"role": "check"})
    plain = types.SimpleNamespace(id="c", attack={"role": "line"})
    idea = types.SimpleNamespace(id="d", attack={"role": "line", "kind": "idea"})
    order = sorted([check, plain, deep, idea], key=lambda t: claim_rank(st, t, "me", 0.0))
    assert order[:2] == [idea, deep]


def test_an_open_goal_opened_again_with_no_words_keeps_them():
    """Two agents told to read order-lower with `goal order-lower` opened it again with no words, and its rounds
    were judged against nothing for a day."""
    log, tid = goal()
    log.add(BOSS, "goal.opened", task=tid)
    assert "opening it again takes words" in why(log)
    assert log.state().goals[tid]["text"] == "Any bound on f(n) nobody has counts."
    log.add(BOSS, "goal.opened", task=tid, text="Now only a bound on f(5) counts.")
    assert log.state().goals[tid]["text"] == "Now only a bound on f(5) counts."
    log.add(BOSS, "goal.opened", task=tid, closed=True)
    assert tid not in log.state().goals


def test_a_next_step_a_finding_names_is_shown_to_whoever_proposes_until_a_line_takes_it_up():
    """claude-pepe#6's sessions on order-lower, outside the rounds, left their next step in a finding's words and a
    hub message; nothing turned it into work, as a round's synthesis does with what it leaves open."""
    log, tid = goal()
    f = log.add(ANA, "finding.stated", task=tid, statement="No first-moment cover test beats transfer.",
                status="dead end", next="Try the second moments of the avoider count on deep mixed classes.")
    log.add(ANA, "finding.stated", task=tid, statement="Depth 2 is sharp.", status="proved")
    gone = log.add(ANA, "finding.stated", task=tid, statement="f(4) >= 60", status="proved", next="Push to 61.")
    log.add(BEA, "finding.judged", task=tid, finding=gone["id"], verdict="refuted", reason="the census misses a case")
    st = log.state()
    assert [x["ev"]["id"] for x in st.open_next(tid)] == [f["id"]]  # a refuted one leads nowhere
    text = R.next_text(st, st.tasks[tid])
    assert f["id"][:8] in text and "second moments" in text and "--from" in text
    assert "second moments" in R.propose_text(st, st.tasks[tid], "bea", 0)
    propose(log, BEA, tid, "moments", "Second moments of the avoider count", **{"from": [f["id"]]})
    st = log.state()
    assert st.open_next(tid) == [] and R.next_text(st, st.tasks[tid]) == ""  # taken up
    log.add(ANA, "finding.stated", task=tid, statement="x", status="partial", next="y" * (S.MAX_FINDING + 1))
    assert why(log) == f"next is text of at most {S.MAX_FINDING} characters"


def test_findings_stated_outside_the_rounds_are_judged_first():
    """A round's findings have its check to judge them; those stated outside the rounds had nobody."""
    log, tid = goal()
    outside = log.add(ANA, "finding.stated", task=tid, statement="Depth 2 is sharp.", status="proved")
    st = log.state()
    for k in range(6):  # older ones of a round's lines, which alone would fill the first few handed out
        inside = dict(st.findings[outside["id"]], line="t-someline", verdicts={})
        inside["ev"] = dict(outside, id=f"{k:016d}", lamport=k)
        st.findings[inside["ev"]["id"]] = inside
    picks = {st.finding_for(Identity.generate(f"x{i}").author, f"x{i}")["ev"]["id"] for i in range(30)}
    assert outside["id"] in picks
