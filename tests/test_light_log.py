"""A lighter log: its files in folders once the project says so (a commit writes ~100 times less git data), read in
either layout, merged across both; and events held in memory with their repeated strings shared."""
import subprocess
import sys

from legion import coordgit
from legion import events as E
from legion.identity import Identity
from test_state import BOSS, Log

ANA = Identity.generate("ana")


def repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    return path


def tree_paths(path, ref=coordgit.REF):
    out = subprocess.run(["git", "ls-tree", "-r", "--name-only", ref], cwd=path, capture_output=True, text=True).stdout
    return out.split()


def test_a_log_goes_sharded_when_the_project_says_and_reads_the_same_in_either_layout(tmp_path):
    a = repo(tmp_path / "a")
    evs = [E.create(ANA, "hub.message", i + 1, text=f"m{i}") for i in range(40)]
    for ev in evs[:20]:
        coordgit.append(a, ANA, ev)
    flat = tree_paths(a)
    assert all(p.count("/") == 1 for p in flat) and not coordgit.is_sharded(a, coordgit.rev(a, coordgit.REF))
    coordgit.note_layout(a, "sharded")  # what a state built under `policy --log sharded` notes
    for ev in evs[20:]:
        coordgit.append(a, ANA, ev)
    paths = tree_paths(a)
    head = coordgit.rev(a, coordgit.REF)
    assert all(p.count("/") == 2 for p in paths) and coordgit.is_sharded(a, head)
    assert {p.split("/")[1] for p in paths} == {coordgit.shard(E.filename(ev)) for ev in evs}
    assert sorted(e["id"] for e in coordgit.read_events(a)) == sorted(e["id"] for e in evs)
    assert set(coordgit.list_files(a, head)) == {E.filename(ev) for ev in evs}  # known by name, whatever the folder
    coordgit.note_layout(a, "flat")  # once sharded, a log stays so
    coordgit.append(a, ANA, E.create(ANA, "hub.message", 41, text="late"))
    assert coordgit.is_sharded(a, coordgit.rev(a, coordgit.REF))


def test_logs_in_both_layouts_merge_into_one_with_every_event_once(tmp_path):
    a, b = repo(tmp_path / "a"), repo(tmp_path / "b")
    mine = [E.create(ANA, "hub.message", i + 1, text=f"a{i}") for i in range(10)]
    theirs = [E.create(ANA, "hub.message", i + 100, text=f"b{i}") for i in range(10)]
    for ev in mine:
        coordgit.append(a, ANA, ev)
    coordgit.note_layout(b, "sharded")
    for ev in mine[:5] + theirs:  # five events both have
        coordgit.append(b, ANA, ev)
    subprocess.run(["git", "fetch", "-q", str(b), f"+{coordgit.REF}:refs/legion/peers/b/coord"], cwd=a, check=True,
                   capture_output=True)
    other = coordgit.rev(a, "refs/legion/peers/b/coord")
    assert set(coordgit.event_trees(a, [other])[other]) == {E.filename(ev) for ev in mine[:5] + theirs}
    coordgit.merge_coords(a, ANA, ["b"])
    head = coordgit.rev(a, coordgit.REF)
    assert coordgit.is_sharded(a, head)  # it builds on a sharded log: so is the merge
    names = [p.rsplit("/", 1)[1] for p in tree_paths(a)]
    assert len(names) == len(set(names)) == 20
    assert sorted(e["id"] for e in coordgit.read_events(a)) == sorted(e["id"] for e in mine + theirs)


def test_the_project_switches_its_log_by_policy():
    log = Log()
    log.add(BOSS, "project.init", project="p", integrators=[BOSS.author])
    assert log.state().policy["log"] == "flat"
    log.add(BOSS, "project.policy", log="folders")
    assert "log must be one of" in log.state().ignored[-1][1]
    log.add(BOSS, "project.policy", log="sharded")
    assert log.state().policy["log"] == "sharded"


def test_events_read_from_the_log_share_their_repeated_strings(tmp_path):
    a = repo(tmp_path / "a")
    for i in range(3):
        coordgit.append(a, ANA, E.create(ANA, "hub.message", i + 1, text=f"m{i}"))
    evs = coordgit.read_events(a)
    assert evs[0]["author"] is evs[1]["author"] is evs[2]["author"]
    assert evs[0]["type"] is sys.intern("hub.message")
    keys = [next(k for k in ev if k == "lamport") for ev in evs]
    assert keys[0] is keys[1] is keys[2]
