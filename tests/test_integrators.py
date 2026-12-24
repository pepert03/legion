from legion import events as E
from legion import state as S
from legion.identity import Identity

A, B, C, D = (Identity.generate(f"integrator#{i}") for i in range(1, 5))
AGENT = Identity.generate("ana#1")


class Log:
    """Events created once, with an increasing Lamport clock and a controllable ts."""

    def __init__(self):
        self.events = []

    def add(self, who, type, ts=1000.0, **payload):
        ev = E.create(who, type, len(self.events) + 1, **payload)
        ev = dict(ev, ts=ts)  # pin ts, then sign again
        body = E.canonical(E._body(ev))
        import hashlib
        ev["id"] = hashlib.sha256(body).hexdigest()[:16]
        ev["sig"] = who.sign(body)
        self.events.append(ev)
        return ev

    def state(self):
        return S.build(self.events)


def project():
    log = Log()
    log.add(A, "project.init", project="p", integrators=[A.author])
    log.add(A, "main.updated", commit="m0")
    return log


def test_one_integrator_adds_another_alone_then_majority_is_needed():
    log = project()
    log.add(A, "integrator.vote", action="add", key=B.author, member="integrator#2")
    assert log.state().integrators == {A.author, B.author}  # 1 of 1 is a majority
    log.add(A, "integrator.vote", action="add", key=C.author)
    assert C.author not in log.state().integrators          # 1 of 2 is not
    log.add(B, "integrator.vote", action="add", key=C.author)
    assert C.author in log.state().integrators              # 2 of 2


def test_agents_cannot_vote_and_the_last_integrator_stays():
    log = project()
    log.add(AGENT, "integrator.vote", action="add", key=AGENT.author)
    log.add(A, "integrator.vote", action="remove", key=A.author)
    st = log.state()
    assert st.integrators == {A.author}
    assert {why for _, why in st.ignored} == {"only an integrator can publish this event",
                                              "can't remove the last integrator"}


def test_removed_integrator_loses_its_powers():
    log = project()
    log.add(A, "integrator.vote", action="add", key=B.author)
    log.add(A, "integrator.vote", action="remove", key=B.author)
    log.add(B, "integrator.vote", action="remove", key=B.author)  # B votes for its own removal: 2 of 2
    log.add(B, "task.created", key="t", title="t", zone=["x"], accept="true")
    st = log.state()
    assert st.integrators == {A.author} and not st.tasks


def test_lease_expires_and_a_backup_takes_over():
    log = project()
    log.add(A, "integrator.vote", action="add", key=B.author)
    log.add(A, "integrator.lease", ts=1000.0, ttl=30)
    log.add(B, "integrator.lease", ts=1001.0, ttl=30)
    st = log.state()
    assert st.leader(1010).author == A.author  # the earlier lease wins while it lives
    assert st.leader(1031).author == B.author  # A went quiet: B's lease is the one left
    log.add(A, "integrator.renew", ts=1040.0)  # too late: an expired lease isn't revived
    assert log.state().leader(1041) is None  # both expired: nobody integrates until someone takes it
    assert log.state().ignored[-1][1] == "the lease had already expired"


def test_clean_release_hands_over_at_once():
    log = project()
    log.add(A, "integrator.vote", action="add", key=B.author)
    log.add(A, "integrator.lease", ts=1000.0, ttl=60)
    log.add(B, "integrator.lease", ts=1001.0, ttl=60)
    log.add(A, "integrator.release", ts=1002.0)
    assert log.state().leader(1003).author == B.author


def test_two_integrators_accepting_at_once_cannot_fork_main():
    log = project()
    log.add(A, "integrator.vote", action="add", key=B.author)
    t1 = S.task_id(log.add(A, "task.created", key="a", title="a", zone=["a"], accept="true"))
    t2 = S.task_id(log.add(A, "task.created", key="b", title="b", zone=["b"], accept="true"))
    p1 = log.add(AGENT, "patch.submitted", task=t1, commit="c1", branch="legion/a/1")["id"]
    p2 = log.add(AGENT, "patch.submitted", task=t2, commit="c2", branch="legion/b/1")["id"]
    # Both integrators merged onto m0 without seeing each other.
    log.add(A, "patch.accepted", patch=p1, merge_commit="m1", base="m0")
    log.add(B, "patch.accepted", patch=p2, merge_commit="m2", base="m0")
    st = log.state()
    assert st.main_tip == "m1"                       # the first one wins
    assert st.patches[p2].verdict is None            # the second stays pending, to be redone on m1
    assert st.ignored[-1][1] == "stale base: main moved on since this was computed"
    log.add(B, "patch.accepted", patch=p2, merge_commit="m3", base="m1")
    assert log.state().main_tip == "m3"


def test_payload_cannot_overwrite_the_header():
    import pytest
    with pytest.raises(ValueError):
        E.create(A, "integrator.vote", 1, action="add", key=B.author, name="someone else")


def test_scratch_copies_are_removed_without_following_links(tmp_path):
    import os
    import subprocess
    from legion.integrator import remove_tree
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "precious.txt").write_text("keep me")
    scratch = tmp_path / "scratch"
    (scratch / ".lake").mkdir(parents=True)
    link = scratch / ".lake" / "packages"
    if os.name == "nt":  # a junction, as check.py makes
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(shared)], check=True, capture_output=True)
    else:
        link.symlink_to(shared, target_is_directory=True)
    assert (link / "precious.txt").exists()
    remove_tree(scratch)
    assert not scratch.exists()
    assert (shared / "precious.txt").read_text() == "keep me"


def test_a_long_check_keeps_the_lease_beating(monkeypatch):
    from legion import integrator
    beats = []
    monkeypatch.setattr(integrator, "BEAT_EVERY", 0.2)
    monkeypatch.setattr(integrator, "beat", lambda: beats.append(1))
    code, out = integrator.run_cmd('python -c "import time; time.sleep(1); print(42)"', ".", 30)
    assert (code, out.strip()) == (0, "42") and len(beats) >= 3
    code, out = integrator.run_cmd('python -c "import time; time.sleep(5)"', ".", 1)
    assert code is None and "timed out" in out


def fork_project():
    """Main m0, an integrator A (the founder), another integrator E of another owner, and seven tasks with a patch."""
    E5 = Identity.generate("eve#5")
    log = project()
    log.add(A, "integrator.vote", action="add", key=E5.author)
    patches = []
    for i in range(7):
        t = S.task_id(log.add(A, "task.created", key=f"t{i}", title="t", zone=[f"f{i}"], accept="true"))
        patches.append(log.add(AGENT, "patch.submitted", task=t, commit=f"c{i}", branch=f"legion/t{i}/1")["id"])
    return log, E5, patches


def test_a_record_whose_main_left_the_others_knows_it():
    """E's record holds an accept no one else received (m0 -> e1): the founder's verdicts, five in a row from m0,
    are all stale there. It's E's main that's off: what E builds rests on e1, which no one else has."""
    log, E5, patches = fork_project()
    own = log.add(E5, "patch.accepted", ts=1000.0, patch=patches[0], merge_commit="e1", base="m0")
    base = "m0"
    for i in range(1, 6):
        log.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    st = log.state()
    assert st.main_tip == "e1"
    f = st.forked(E5.author, 1100.0)
    assert f and f["links"] == 5 and f["tip"] == "a5" and f["mine"] == "e1" and f["by"] == ["integrator#1"]
    assert st.forked(E5.author, 1000.0 + S.FORK_WINDOW + 10) is None  # long ago: not now
    # The founder's record, without E's accept, has nothing stale: nothing off.
    log.events.remove(own)
    assert log.state().main_tip == "a5" and log.state().forked(A.author, 1100.0) is None


def test_a_record_behind_the_others_is_not_forked_and_one_agents_fork_doesnt_move_the_others():
    log, E5, patches = fork_project()
    # The founder built on e1, which this record never received: it's behind (missing events), not off.
    base = "e1"
    for i in range(1, 6):
        log.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    st = log.state()
    assert st.main_tip == "m0" and st.forked(AGENT.author, 1100.0) is None
    # E's own fork, five accepts in a row reaching a record that went on without them: E alone isn't enough to
    # tell the others they're the ones off.
    log2, E5, patches = fork_project()
    log2.add(A, "patch.accepted", ts=999.0, patch=patches[0], merge_commit="a0", base="m0")
    log2.events.insert(len(log2.events) - 1, log2.events.pop())  # still after the patches, before E's below
    base = "m0"
    for i in range(1, 6):
        log2.add(E5, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"e{i}", base=base)
        base = f"e{i}"
    st = log2.state()
    st.integrators.discard(E5.author)  # a trusted agent of the open mode, not a founder
    assert st.main_tip == "a0" and st.forked(AGENT.author, 1100.0) is None
    st.integrators.add(E5.author)  # a founder's agent's verdicts do say it
    assert st.forked(AGENT.author, 1100.0)


def test_a_fork_heals_once_the_others_main_reaches_the_record():
    log, E5, patches = fork_project()
    log.add(E5, "patch.accepted", ts=1000.0, patch=patches[0], merge_commit="e1", base="m0")
    base = "m0"
    for i in range(1, 6):
        log.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    assert log.state().forked(E5.author, 1100.0)
    log.add(A, "patch.accepted", ts=1050.0, patch=patches[6], merge_commit="a6", base="e1")  # on E's main again
    assert log.state().forked(E5.author, 1100.0) is None


def test_a_founders_agent_alone_on_an_old_main_doesnt_stop_a_record_another_owner_builds_on():
    """The founder's agent, back from an old copy of its clone, accepts five in a row from m0 while E's e1 is
    main here. E went on accepting on it since: this record's main is E's too, and it isn't the one that's off.
    Counted from the newest stale verdict, no accept ever came after it once every record stopped accepting."""
    log, E5, patches = fork_project()
    log.add(E5, "patch.accepted", ts=1000.0, patch=patches[0], merge_commit="e1", base="m0")
    base = "m0"
    for i in range(1, 6):
        log.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    assert log.state().forked(AGENT.author, 1100.0)  # no one but E on e1 since, and E was first: off
    log.add(E5, "patch.accepted", ts=1003.0, patch=patches[6], merge_commit="e2", base="e1")
    st = log.state()
    assert st.main_tip == "e2" and st.forked(AGENT.author, 1100.0) is None
    assert st.forked(E5.author, 1100.0)  # for E its own accepts say nothing: no one else built on its main


def test_a_record_with_a_hole_in_its_log_knows_it_is_behind():
    log, E5, patches = fork_project()
    # The founder built on e1, which this record never received.
    base = "e1"
    for i in range(1, 6):
        log.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    st = log.state()
    b = st.behind(AGENT.author, 1100.0)
    assert st.main_tip == "m0" and st.forked(AGENT.author, 1100.0) is None
    assert b and b["links"] == 5 and b["tip"] == "a5" and b["mine"] == "m0" and b["by"] == ["integrator#1"]
    assert st.behind(AGENT.author, 1000.0 + S.FORK_WINDOW + 10) is None  # long ago: not now
    # Its own verdicts count: the founder's node, back from an old copy, finds what it signed later stale.
    assert st.behind(A.author, 1100.0) and st.forked(A.author, 1100.0) is None
    # Another owner moved this record's main since: it isn't this record alone that lacks e1.
    log.add(E5, "patch.accepted", ts=1003.0, patch=patches[6], merge_commit="x1", base="m0")
    assert log.state().main_tip == "x1" and log.state().behind(AGENT.author, 1100.0) is None
    # With the event it lacked, nothing is stale: neither behind nor off.
    whole, E5, patches = fork_project()
    whole.add(E5, "patch.accepted", ts=1000.0, patch=patches[0], merge_commit="e1", base="m0")
    base = "e1"
    for i in range(1, 6):
        whole.add(A, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"a{i}", base=base)
        base = f"a{i}"
    st = whole.state()
    assert st.main_tip == "a5" and st.behind(AGENT.author, 1100.0) is None and st.forked(AGENT.author, 1100.0) is None
    # One agent that isn't a founder's, five in a row on a main no one has: not enough to say so.
    lone, E5, patches = fork_project()
    base = "e1"
    for i in range(1, 6):
        lone.add(E5, "patch.accepted", ts=1000.0 + i, patch=patches[i], merge_commit=f"e{i + 1}", base=base)
        base = f"e{i + 1}"
    st = lone.state()
    st.integrators.discard(E5.author)
    assert st.behind(AGENT.author, 1100.0) is None


def test_a_record_behind_finalizes_nothing_and_first_takes_what_the_relays_hold():
    import types
    from legion import integrator
    said, asked = [], []
    how = {"links": 5, "by": ["integrator#1"], "tip": "a5", "mine": "m0", "since": 1001.0, "newest": 1005.0}
    c = types.SimpleNamespace(st=types.SimpleNamespace(policy={"mode": "open"}, trusted=lambda a: True),
                              me="ed25519:aa", reload=lambda: None, ahead=lambda: set(), forked=lambda: None,
                              behind=lambda: how, mend=lambda log: asked.append(1) and False)
    assert integrator.finalize(c, log=said.append) == 0
    assert asked == [1] and "missing events" in said[0] and "integrator#1" in said[0]


def test_a_record_thats_off_reads_the_relays_copies_of_the_log_now_but_not_at_every_command(tmp_path, monkeypatch):
    import types
    from legion import ctx, live
    reads, loads = [], []
    monkeypatch.setattr(live, "enabled", lambda repo: True)
    monkeypatch.setattr(live, "folder", lambda repo: tmp_path)
    monkeypatch.setattr(live, "keep_whole", lambda repo, ident, log, force=False: reads.append(force) or 3)
    c = types.SimpleNamespace(repo=tmp_path, ident=None, reload=lambda: loads.append(1))
    assert ctx.Ctx.mend(c, print) is True and reads == [True] and loads == [1]
    assert ctx.Ctx.mend(c, print) is False and reads == [True] and loads == [1]  # asked a moment ago
    monkeypatch.setattr(live, "enabled", lambda repo: False)
    (tmp_path / "mended-at").unlink()
    assert ctx.Ctx.mend(c, print) is False and reads == [True]  # a clone that doesn't use the relays
