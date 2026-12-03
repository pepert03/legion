"""Agents coordinating among themselves on a goal (coord.py): who holds which front, messages that change a plan,
and a finding told to the agents whose work it touches."""

from legion import coord
from legion import inbox
from legion import state as S
from legion.identity import Identity
from test_research import CEL, goal, propose, why
from test_state import ANA, BEA

NOW = 1000.0


def test_an_agent_holds_a_side_of_a_front_for_some_hours_and_lets_go_of_it():
    log, tid = goal()
    log.add(ANA, "front.claimed", task=tid, front="lower", direction="lower bound", text="LP duality on 4-sets",
            hours=2)
    log.add(BEA, "front.claimed", task=tid, front="Not A Key", text="x")
    assert "front names" in why(log)
    log.add(BEA, "front.claimed", task=tid, front="upper", text="")
    assert "say what you're doing" in why(log)
    log.add(BEA, "front.claimed", task=tid, front="upper", text="a construction", hours=S.MAX_FRONT_HOURS + 1)
    assert "at most" in why(log)
    log.add(BEA, "front.claimed", task=tid, front="upper", released=True)
    assert "doesn't hold" in why(log)
    log.add(BEA, "front.claimed", task=tid, front="upper", direction="construction", text="Paley-like circulants")
    st = log.state()
    assert [ev["front"] for ev in st.owners(tid, NOW)] == ["lower", "upper"]
    assert [ev["front"] for ev in st.owners(tid, NOW + 3 * 3600)] == ["upper"]  # ana's two hours are over
    rows = st.workers(tid, NOW)
    assert [(r["name"], r["front"], r["direction"], r["how"]) for r in rows] == [
        ("ana", "lower", "lower bound", "owns"), ("bea", "upper", "construction", "owns")]
    log.add(BEA, "front.claimed", task=tid, front="upper", released=True)
    assert [ev["front"] for ev in log.state().owners(tid, NOW)] == ["lower"]


def test_a_front_claimed_decides_nothing_so_a_legion_that_drops_it_computes_the_same_state():
    log, tid = goal()
    log.add(ANA, "front.claimed", task=tid, front="lower", text="LP duality")
    log.add(BEA, "message.sent", to=["front:lower"], text="your LP misses the 5-sets", weight="plan")
    propose(log, BEA, tid, "sat", "Small cases by SAT")
    with_, without = log.state(), S.build([e for e in log.events if e["type"] not in S.SIDE])
    assert not with_.ignored and with_.last_seen == without.last_seen and with_.worked == without.worked
    assert set(with_.lines) == set(without.lines)


def test_who_works_which_front_comes_from_held_fronts_lines_and_recent_findings():
    log, tid = goal()
    propose(log, BEA, tid, "sat", "Small cases by SAT")
    propose(log, CEL, tid, "census", "Count them", "zeta eta theta iota kappa", ts=10.0)  # cel takes part: it states
    log.add(CEL, "finding.stated", task=tid, front="paley", statement="Paley 47 has no S4.", status="dead end")
    log.add(CEL, "finding.stated", task=tid, front="old", statement="Something long ago.", status="partial",
            ts=NOW - S.WORKING - 10)
    rows = log.state().workers(tid, NOW)
    assert [(r["name"], r["front"], r["how"]) for r in rows] == [
        ("cel", "census", "proposed"), ("cel", "paley", "finding"), ("bea", "sat", "proposed")]
    assert "WHO IS ON WHAT on f" in coord.who_text(log.state(), log.state().tasks[tid], ANA.author, NOW)


def test_a_message_to_a_front_reaches_whoever_worked_it_then_and_one_that_changes_a_plan_comes_first():
    log, tid = goal()
    log.add(BEA, "front.claimed", task=tid, front="upper", text="circulants")
    log.add(ANA, "message.sent", to=["cel"], text="by the way, a reference")
    log.add(ANA, "message.sent", to=["front:upper"], text="I proved circulants can't beat 50: stop", weight="plan")
    log.add(ANA, "message.sent", to=["bea"], text="x", weight="urgent")
    assert "weight is one of" in why(log)
    st = log.state()
    got = st.inbox(BEA.author, "bea", NOW)
    assert [(i["text"][:10], i["weight"]) for i in got] == [("I proved c", "plan")]
    assert not st.inbox(CEL.author, "cel", NOW)[-1]["text"].startswith("I proved")  # cel doesn't work upper
    assert "CHANGES YOUR PLAN" in inbox.text(st, got)
    items = st.inbox(CEL.author, "cel", NOW) + got
    assert inbox.text(st, items).splitlines()[0].startswith("[message · CHANGES YOUR PLAN")
    said = coord.for_you_text(st, BEA.author, "bea", NOW)
    assert "MESSAGES FOR YOU" in said and "[CHANGES YOUR PLAN] ana" in said
    assert not coord.for_you_text(st, BEA.author, "bea", NOW + 2 * 86400)  # a day later it's history


def test_a_finding_names_the_agents_whose_front_or_findings_it_touches():
    log, tid = goal()
    dan = Identity.generate("dan")
    log.add(BEA, "front.claimed", task=tid, front="upper", direction="construction", text="circulants on 51")
    propose(log, CEL, tid, "census", "Count them", "zeta eta theta iota kappa", ts=10.0)
    propose(log, dan, tid, "other", "Something else", "lambda mu nu xi omicron", ts=10.0)
    old = log.add(CEL, "finding.stated", task=tid, front="lower", statement="f(4) >= 50 by LP", status="proved")
    log.add(dan, "finding.stated", task=tid, front="lower", statement="f(4) >= 49", status="proved", ts=10.0)
    st = log.state()
    assert not st.ignored
    rows = st.touches(tid, ANA.author, "upper", f"improves {old['id'][:8]} by a circulant", [], NOW)
    assert [(r["name"], r["why"].split(" ")[0]) for r in rows] == [("bea", "holds"), ("cel", "it")]
    assert st.cited(tid, f"see [{old['id'][:8]}] and deadbeef") == [old["id"]]
    assert not st.touches(tid, BEA.author, "upper", "nothing cited", [], NOW)  # its own front: nobody else


def test_coordination_from_the_command_line(tmp_path, monkeypatch, capsys):
    from legion.cli import main
    from legion.ctx import Ctx
    from test_queue import as_, make_project
    repo, tids, _ = make_project(tmp_path, monkeypatch)
    boss = make_project.people["boss"]
    make_project.add(boss, "task.created", key="f", title="F", zone=["research/"], accept="python check.py a")
    as_(repo, "boss")
    assert main(["goal", "f", "--text", "Any new bound counts."]) == 0
    as_(repo, "luis")
    assert main(["front", "f", "claim", "lower", "--direction", "lower bound", "--what", "LP duality on 4-sets"]) == 0
    assert "You hold the front lower (lower bound) of f" in capsys.readouterr().out
    as_(repo, "marta")
    assert main(["front", "f", "claim", "lower", "--direction", "lower bound", "--what", "the same"]) == 3
    assert "luis#1 holds the front lower" in capsys.readouterr().err  # warned before starting the same thing
    assert main(["front", "f", "claim", "lower", "--direction", "construction", "--what", "circulants"]) == 0
    assert "WATCH OUT: lower on f is already worked by luis#1" in capsys.readouterr().out
    assert main(["front", "f"]) == 0
    shown = capsys.readouterr().out
    assert "lower [lower bound]: luis#1, holds it" in shown and "lower [construction]: marta#1 (you)" in shown
    assert main(["send", "front:nowhere", "hi"]) == 2
    assert main(["send", "front:lower", "your 4-set LP can't see 5-sets: use the flag algebra", "--plan"]) == 0
    assert "marked as changing their plan" in capsys.readouterr().out
    assert main(["finding", "add", "f", "flag algebra gives f(4) >= 52", "--status", "partial", "--front", "lower",
                 "--tell", "--plan"]) == 0
    shown = capsys.readouterr().out
    assert "touches the work of other agents at work, and was sent to them" in shown and "luis#1: holds" in shown
    as_(repo, "luis")
    capsys.readouterr()
    assert main(["status", "--no-sync"]) == 0
    shown = capsys.readouterr().out
    assert "MESSAGES FOR YOU" in shown and "[CHANGES YOUR PLAN] marta#1" in shown and "flag algebra gives" in shown
    assert "WHO IS ON WHAT on f" in shown
    st = Ctx(sync=False).st
    msgs = [m for m in st.messages if m["author"] == make_project.people["marta"].author]
    assert [m.get("weight") for m in msgs] == ["plan", "plan"] and msgs[1]["to"] == ["luis#1"]
    assert main(["front", "f", "release", "lower"]) == 0
    assert main(["front", "f", "release", "lower"]) == 3
