"""Radicle transport, against a fake Radicle storage: a bare repository with one namespace per node."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from legion import coordgit
from legion import events as E
from legion import radicle
from legion.identity import Identity


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def network(tmp_path, monkeypatch):
    """Two nodes sharing one storage, the way two Radicle nodes see each other once they've replicated."""
    store = tmp_path / "storage"
    git(tmp_path, "init", "-q", "--bare", str(store))
    nodes = {}
    for name, nid in (("z6MkAlice", "z6MkAlice"), ("z6MkBob", "z6MkBob"), ("bob-2", "z6MkBob")):
        r = tmp_path / name
        git(tmp_path, "init", "-q", "-b", "main", str(r))
        git(r, "config", "user.name", nid)
        git(r, "config", "user.email", f"{nid}@x")
        radicle.enable(r, "rad:zTest")
        git(r, "config", "legion.nid", nid)
        nodes[name] = r

    def run(*args, repo=None, home=None, timeout=60, check=True, cwd=None):
        p = subprocess.run(list(args), cwd=cwd, capture_output=True, encoding="utf-8", timeout=timeout)
        if check and p.returncode:
            raise radicle.RadError(p.stderr)
        return p

    def publish(repo, who):  # what the rad remote does: the pushed refs land in the node's namespace
        nid = git(repo, "config", "legion.nid")
        for spec in radicle.publish_specs(repo, who):
            src, dest = spec.split(":")
            git(repo, "push", "-q", "--force", str(store), f"{src}:refs/namespaces/{nid}/{dest}")

    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "run", run)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store))
    monkeypatch.setattr(radicle, "network_sync", lambda repo, force=False, quick=False: True)
    monkeypatch.setattr(radicle, "kick_network_sync", lambda repo: True)
    fetched = []
    monkeypatch.setattr(radicle, "fetch_inline", lambda repo: fetched.append(repo) or True)
    nodes["fetched"] = fetched
    monkeypatch.setattr(radicle, "publish", publish)
    return nodes


def test_events_travel_through_the_storage(network):
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss = Identity.generate("boss")
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    coordgit.sync(alice, boss)
    coordgit.sync(bob, boss)
    assert [p.split("-")[1] for p in coordgit.peers(bob)] == ["kAlice"]  # <identity>-<end of node id>
    assert [e["type"] for e in coordgit.read_events(bob)] == ["project.init"]


def test_a_patch_republished_by_several_nodes_is_fetched_once(network):
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss = Identity.generate("boss")
    coordgit.append(bob, boss, E.create(boss, "project.init", 1, project="p"))
    (bob / "f.txt").write_text("x")
    git(bob, "add", "f.txt")
    git(bob, "commit", "-qm", "patch")
    git(bob, "update-ref", "refs/legion/patches/t-1/bob-1", "HEAD")
    coordgit.sync(bob, boss)
    coordgit.sync(alice, boss)  # alice now gossips bob's patch from her own namespace too
    coordgit.sync(bob, boss)  # would fail if both namespaces mapped onto the same local ref
    assert git(alice, "rev-parse", "refs/legion/patches/t-1/bob-1") == git(bob, "rev-parse", "HEAD")


def test_a_new_main_goes_out_with_the_command_that_published_it(network):
    """The push runs before the state says main moved: the sync pushes again, or a founder's `main publish`
    with no command after it would leave the commit on its own computer."""
    from legion.ctx import Ctx
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss = Identity.generate("boss")
    (alice / "f.txt").write_text("x")
    git(alice, "add", "f.txt")
    git(alice, "commit", "-qm", "main")
    tip = git(alice, "rev-parse", "HEAD")
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p", integrators=[boss.author]))
    coordgit.append(alice, boss, E.create(boss, "main.updated", 2, commit=tip))
    c = object.__new__(Ctx)
    c.repo, c.ident, c.unreachable = alice, boss, []
    c.sync()
    coordgit.sync(bob, boss)
    assert coordgit.state(bob).main_tip == tip
    assert coordgit.has_commit(bob, tip)  # bob can start from it without waiting for alice's next command


def test_host_path_is_unchanged_off_windows(monkeypatch):
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    assert radicle.host_path("/home/x/repo") == "/home/x/repo"


def test_a_converted_radicle_home_is_refused(monkeypatch):
    monkeypatch.setattr(radicle, "_native", {})
    monkeypatch.setenv("LEGION_RAD_NATIVE", "0")
    with pytest.raises(radicle.RadError, match="MSYS_NO_PATHCONV"):
        radicle.run("true", home="C:/Program Files/Git/home/legion/.radicle")


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """A Windows machine as legion sees it, with a fake Radicle build in ~/.radicle/bin, and every command it
    would run recorded instead."""
    calls = []
    monkeypatch.setattr(radicle, "IS_WINDOWS", True)
    monkeypatch.setattr(radicle, "_native", {})
    monkeypatch.delenv("LEGION_RAD_NATIVE", raising=False)
    monkeypatch.setattr(radicle, "NATIVE_BIN", tmp_path / "bin")
    monkeypatch.setattr(radicle, "_cfg", lambda repo, key: None)
    monkeypatch.setattr(radicle.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(radicle.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)) or
                        subprocess.CompletedProcess(cmd, 0, "", ""))
    return calls


def test_on_windows_a_native_build_runs_without_wsl(windows, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rad.exe").write_text("")
    assert radicle.native()
    radicle.run("rad", "self", home=str(tmp_path / "home"), cwd=tmp_path)
    cmd, kw = windows[-1]
    assert cmd == ["rad", "self"] and kw["cwd"] == tmp_path
    assert kw["env"]["RAD_HOME"] == str(tmp_path / "home") and kw["env"]["RAD_PASSPHRASE"] == ""
    assert kw["env"]["PATH"].startswith(str(tmp_path / "bin"))
    repo = tmp_path / "repo"
    assert radicle.host_path(repo) == str(repo)  # no /mnt/c: Radicle sees the path as it is
    radicle.rgit(repo, "push", "rad")
    assert windows[-1][0] == ["git", "-C", str(repo), "push", "rad"]


def test_on_windows_without_a_native_build_radicle_runs_in_wsl(windows, tmp_path):
    assert not radicle.native()
    radicle.run("rad", "self", home="/home/legion/.radicle")
    cmd, kw = windows[-1]
    assert cmd[:3] == ["wsl.exe", "-d", radicle.DEFAULT_DISTRO] and cmd[-2:] == ["rad", "self"]
    assert kw.get("env") is None


def test_the_setting_beats_what_is_on_the_path(windows, tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rad.exe").write_text("")
    monkeypatch.setattr(radicle, "_cfg", lambda repo, key: "false" if key == "legion.radnative" else None)
    assert not radicle.native("repo")  # a project that keeps WSL even with a Windows build around
    monkeypatch.setenv("LEGION_RAD_NATIVE", "1")
    monkeypatch.setattr(radicle, "_native", {})
    assert radicle.native("repo")


def test_a_project_set_up_with_wsl_stays_there_when_a_windows_build_appears(windows, tmp_path, monkeypatch):
    """Its node ID and its storage are the WSL node's: a native node would be another node altogether."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rad.exe").write_text("")
    monkeypatch.setattr(radicle, "_cfg", lambda repo, key: radicle.DEFAULT_DISTRO
                        if repo == "old" and key == "legion.wsl" else None)
    assert not radicle.native("old")
    assert radicle.native("new")


def test_a_native_node_config_is_read_and_written_as_a_file(windows, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rad.exe").write_text("")
    (tmp_path / "config.json").write_text('{"node": {"network": "main"}}', encoding="utf-8")
    radicle.configure_node(str(tmp_path), listen="0.0.0.0:8776")
    assert '"0.0.0.0:8776"' in (tmp_path / "config.json").read_text(encoding="utf-8")
    assert not windows  # neither cat nor wsl.exe
    with pytest.raises(radicle.RadError, match="absolute"):
        radicle.run("rad", "self", home="relative/home")


def test_a_native_node_that_wont_stop_is_killed(windows, tmp_path, monkeypatch):
    """`rad node stop` on Windows waited for a node that logged its shutdown and never exited."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rad.exe").write_text("")
    home = tmp_path / "home"
    (home / "node").mkdir(parents=True)
    killed = []

    def run(*args, **kw):
        if args[:3] == ("rad", "node", "start"):
            return subprocess.CompletedProcess(args, 0, "✓ Node started. (Process ID: (4242))\n", "")
        if args[:3] == ("rad", "node", "stop"):
            raise radicle.RadError("`rad node stop` timed out after 20s")
        return subprocess.CompletedProcess(args, 0, "", "")

    def proc(cmd, **kw):
        if cmd[0] == "taskkill":
            killed.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, '"radicle-node.exe","4242"' if cmd[0] == "tasklist" else "", "")

    running = iter([False, True])
    monkeypatch.setattr(radicle, "run", run)
    monkeypatch.setattr(radicle, "node_running", lambda repo=None, home=None: next(running, not killed))
    monkeypatch.setattr(radicle.subprocess, "run", proc)
    monkeypatch.setattr(radicle.time, "sleep", lambda s: None)
    radicle.ensure_node(home=str(home))
    assert (home / "node" / "legion-node.pid").read_text() == "4242"
    radicle.restart_node(str(home))
    assert killed == ["4242"]


def test_two_repositories_on_one_node_dont_overwrite_each_other(network):
    """Two agents on one computer share its Radicle node, but each publishes under its own identity."""
    bob, bob2, alice = network["z6MkBob"], network["bob-2"], network["z6MkAlice"]
    boss, b1, b2 = Identity.generate("boss"), Identity.generate("bob#1"), Identity.generate("bob#2")
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    coordgit.sync(alice, boss)
    coordgit.sync(bob, b1)
    coordgit.sync(bob2, b2)
    coordgit.append(bob, b1, E.create(b1, "task.heartbeat", 2, task="x"))
    coordgit.append(bob2, b2, E.create(b2, "task.heartbeat", 2, task="y"))
    coordgit.sync(bob, b1)
    coordgit.sync(bob2, b2)  # with one prefix per node, this push would hide bob's event
    coordgit.sync(alice, boss)
    assert {e.get("task") for e in coordgit.read_events(alice)} == {None, "x", "y"}
    assert len(radicle.publishers(alice)) == 3


def test_radicle_main_follows_the_official_main_and_never_goes_back(tmp_path, monkeypatch):
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "run", lambda *a, repo=None, home=None, timeout=60, check=True, cwd=None:
                        subprocess.run(list(a), cwd=cwd, capture_output=True, encoding="utf-8"))
    seed = tmp_path / "seed.git"
    git(tmp_path, "init", "-q", "--bare", str(seed))
    git(seed, "config", "receive.advertisePushOptions", "true")  # as Radicle's remote takes -o no-sync
    r = tmp_path / "r"
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.name", "x")
    git(r, "config", "user.email", "x@x")
    git(r, "remote", "add", "rad", str(seed))
    for n in (1, 2):
        (r / "f.txt").write_text(str(n))
        git(r, "add", "f.txt")
        git(r, "commit", "-qm", str(n))
    first, second = git(r, "rev-parse", "HEAD~1"), git(r, "rev-parse", "HEAD")
    git(r, "update-ref", "refs/legion/main", second)
    radicle.publish_main(r)
    assert git(seed, "rev-parse", "refs/heads/main") == second
    git(r, "update-ref", "refs/legion/main", first)  # a repository with an older view of main
    radicle.publish_main(r)  # refused quietly
    assert git(seed, "rev-parse", "refs/heads/main") == second
    assert radicle.main_spec(r) == []                # and not offered again until it moves


def test_judged_patches_are_never_fetched_or_published_again(tmp_path):
    import subprocess
    from legion import coordgit, radicle
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    for name in ("t-1/a-1", "t-2/b-1"):
        subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/legion/patches/{name}", "HEAD"], check=True)
    coordgit.prune_patches(repo, {"refs/legion/patches/t-1/a-1"})
    assert radicle.judged(repo) == {"refs/legion/patches/t-1/a-1"}
    assert radicle.publish_specs(repo, "me") == ["refs/legion/patches/t-2/b-1:refs/legion/patches/t-2/b-1"]
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/legion/patches/t-1/a-1", "HEAD"], check=True)
    assert radicle.publish_specs(repo, "me") == ["refs/legion/patches/t-2/b-1:refs/legion/patches/t-2/b-1"]


def test_tidy_packs_loose_objects_and_refs(tmp_path, monkeypatch):
    import subprocess
    from legion import radicle
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for i in range(6):
        (repo / f"f{i}").write_text(str(i))
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", str(i)],
                       check=True)
    monkeypatch.setattr(radicle, "LOOSE_OBJECTS", 5)
    radicle.tidy(repo)
    loose = subprocess.run(["git", "-C", str(repo), "count-objects"], capture_output=True, text=True).stdout.split()[0]
    assert loose == "0" and not list((repo / ".git" / "refs" / "heads").iterdir())


def test_many_refspecs_are_fetched_in_batches_a_command_line_can_hold():
    specs = [f"+refs/legion/patches/{i:040}:refs/legion/patches/{i:040}" for i in range(2000)]
    groups = radicle.batches(specs)
    assert len(groups) > 1 and sum(groups, []) == specs
    assert all(sum(len(s) + 1 for s in g) <= radicle.MAX_ARGS for g in groups)


def test_a_sync_pushes_only_the_patches_the_node_lacks(network):
    """Every patch pushed again on every sync took minutes from /mnt/c: only the new ones go."""
    bob = network["z6MkBob"]
    boss = Identity.generate("boss")
    coordgit.append(bob, boss, E.create(boss, "project.init", 1, project="p"))
    git(bob, "commit", "-q", "--allow-empty", "-m", "one")
    git(bob, "update-ref", "refs/legion/patches/t-1/bob-1", "HEAD")
    assert "refs/legion/patches/t-1/bob-1:refs/legion/patches/t-1/bob-1" in radicle.publish_specs(bob, "b")
    radicle.publish(bob, "b")
    git(bob, "commit", "-q", "--allow-empty", "-m", "two")
    git(bob, "update-ref", "refs/legion/patches/t-1/bob-2", "HEAD")
    assert radicle.publish_specs(bob, "b") == ["refs/legion/pub/*:refs/legion/pub/b/*",
                                               "refs/legion/patches/t-1/bob-2:refs/legion/patches/t-1/bob-2"]


def test_a_fetch_brings_only_what_changed(network, monkeypatch):
    """Fetching every ref again on every command took minutes from /mnt/c, even with nothing new."""
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss = Identity.generate("boss")
    coordgit.append(bob, boss, E.create(boss, "project.init", 1, project="p"))
    coordgit.sync(bob, boss)
    fetches = []
    real = radicle.rgit
    monkeypatch.setattr(radicle, "rgit", lambda repo, *args, **kw: fetches.append(args[0]) or real(repo, *args, **kw))
    radicle.fetch_all(alice)
    assert fetches.count("fetch") == 1      # bob's coord, new here
    fetches.clear()
    radicle.fetch_all(alice)
    assert fetches.count("fetch") == 0      # nothing changed: nothing fetched


def test_a_command_starts_the_network_fetch_in_the_background_and_doesnt_wait(tmp_path, monkeypatch):
    """`rad sync --fetch` took 45 s, twice when it failed, on every command: now it runs in a process of its own,
    once a minute at most, and the next command reads how it went."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    started = []
    monkeypatch.setattr(radicle, "spawn_detached", lambda cmd, cwd, log=None: started.append(cmd))
    assert radicle.kick_network_sync(repo) and len(started) == 1 and started[0][-1] == "netsync"
    assert radicle.kick_network_sync(repo) and len(started) == 1        # one is running: no second one
    monkeypatch.setattr(radicle, "node_running", lambda repo=None, home=None: True)
    monkeypatch.setattr(radicle, "network_sync", lambda repo, force=False, quick=False: False)
    assert radicle.run_network_sync(repo) is False                     # what the background process does
    assert radicle.kick_network_sync(repo) is False and len(started) == 1  # it failed just now: say so


def test_the_node_drops_what_this_clone_dropped(tmp_path, monkeypatch):
    """Every node kept every save and judged patch it ever published: 24,000 refs, and eleven seconds of each push
    in Radicle's helper going through them."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "update-ref", "refs/legion/patches/t-1/a-2", "HEAD")
    coordgit.prune_patches(repo, {"refs/legion/patches/t-1/a-1"})
    head = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(radicle, "node_patches", lambda repo: {"refs/legion/patches/t-1/a-1": head})
    assert radicle.publish_specs(repo, "me") == ["refs/legion/patches/t-1/a-2:refs/legion/patches/t-1/a-2",
                                                 ":refs/legion/patches/t-1/a-1"]


def test_a_push_doesnt_wait_for_the_seeds_and_one_process_announces(tmp_path, monkeypatch):
    """A push that synced waited ten seconds for the seeds' answer, twice per publish."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    pushed, started, announced = [], [], []
    monkeypatch.setattr(radicle, "rgit", lambda repo, *args, **kw: pushed.append(args))
    radicle._push(repo, ["+a:a"], strict=True)
    assert pushed == [("push", "-q", "-o", "no-sync", "rad", "+a:a")]
    monkeypatch.setattr(radicle, "spawn_detached", lambda cmd, cwd, log=None: started.append(cmd))
    radicle.kick_announce(repo)
    radicle.kick_announce(repo)                       # published again while it runs: it goes again, no second one
    assert started == [[radicle.sys.executable, "-m", "legion", "netsync", "--announce"]]

    monkeypatch.setattr(radicle, "run", lambda *args, **kw: announced.append(args))
    monkeypatch.setattr(radicle, "rid", lambda repo: "rad:z1")
    radicle.run_announce(repo)                        # what that process does: two rounds, the second for the kick
    assert len(announced) == 2 and announced[0][:3] == ("rad", "sync", "--announce")
    assert not radicle.netsync_status(repo, "announce")["running"] and len(started) == 1


def test_a_publish_is_one_push_and_splits_only_when_that_fails(tmp_path, monkeypatch):
    """Radicle's helper spends ten seconds and more on each push before it sends anything: a publish made four."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    pushed, refuse = [], []

    def rgit(repo, *args, **kw):
        pushed.append(args[5:])
        if len(args[5:]) > 1 and refuse:
            raise radicle.RadError("missing necessary objects")
    monkeypatch.setattr(radicle, "rgit", rgit)
    monkeypatch.setattr(radicle, "publish_specs", lambda repo, who: ["refs/legion/pub/*:refs/legion/pub/b/*",
                                                                    "p:p", ":q"])
    monkeypatch.setattr(radicle, "main_spec", lambda repo: ["refs/legion/main:refs/heads/main"])
    monkeypatch.setattr(radicle, "kick_announce", lambda repo: None)
    radicle.publish(repo, "b")
    assert pushed == [("+refs/legion/pub/*:refs/legion/pub/b/*", "+p:p", ":q", "refs/legion/main:refs/heads/main")]
    pushed.clear()
    refuse.append(1)
    git(repo, "config", "--unset", "legion.published")
    radicle.publish(repo, "b")                    # one patch it can't push: its own events still go out alone
    assert pushed[1] == ("+refs/legion/pub/*:refs/legion/pub/b/*",) and ("+p:p",) in pushed and (":q",) in pushed
    refused = radicle.RadError(" * [new reference]  refs/legion/pub/coord -> refs/legion/pub/b/coord\n"
                               " ! [rejected]       refs/legion/main -> main (non-fast-forward)\n")
    assert radicle.only_main_refused(refused)    # the node has a newer main: the rest went through, no second try
    assert not radicle.only_main_refused(radicle.RadError(
        str(refused) + " ! [remote rejected] p -> p (missing necessary objects)\n"))


def test_a_publish_with_nothing_new_pushes_nothing(tmp_path, monkeypatch):
    """Read-only commands paid 10 s to push refs the node already had."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    boss = Identity.generate("boss")
    coordgit.append(repo, boss, E.create(boss, "project.init", 1, project="p"))
    pushes = []
    monkeypatch.setattr(radicle, "rgit", lambda repo, *args, **kw: pushes.append(args[0]))
    monkeypatch.setattr(radicle, "publish_main", lambda repo: None)
    monkeypatch.setattr(radicle, "node_patches", lambda repo: {})
    monkeypatch.setattr(radicle, "kick_announce", lambda repo: None)
    radicle.publish(repo, "b")
    radicle.publish(repo, "b")
    assert pushes == ["push"]                                          # the second had nothing new
    git(repo, "update-ref", "refs/legion/pub/coord", git(repo, "commit-tree", "-m", "merged",
                                                            git(repo, "rev-parse", coordgit.REF + "^{tree}")))
    radicle.publish(repo, "b")
    assert pushes == ["push"]                                          # others' events merged in: nor that
    coordgit.append(repo, boss, E.create(boss, "agent.joined", 2))     # an event of its own: that goes out
    radicle.publish(repo, "b")
    assert pushes == ["push", "push"]


def test_one_process_per_machine_syncs_every_clone_so_commands_dont(network, tmp_path, monkeypatch):
    """Each command copied the storage's refs (6 s through WSL) and pushed (10-20 s), every agent on its own:
    now this machine's sync process does it for all its clones, and a command only reads and writes locally."""
    from legion import daemon, identity
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LEGION_NO_DAEMON")
    monkeypatch.setattr(daemon, "ASIDE", False)  # each push done before the next round, to read what it sent
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss, ana = Identity.generate("boss"), Identity.generate("ana")
    identity.bind(alice, boss)
    identity.bind(bob, ana)
    started = []
    monkeypatch.setattr(daemon, "start", lambda again=False: started.append(1))
    assert not daemon.serving(alice) and started == [1]          # not running: this command syncs, and starts it
    daemon.register(bob)
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    log = []
    daemon.run(rounds=2, log=log.append)
    assert [e["type"] for e in coordgit.read_events(bob)] == ["project.init"] and not log[1:]
    assert daemon.serving(bob) and started == [1]                # its beat is fresh: commands leave it the sync
    from legion.locks import lock_file, unlock_file
    with open(daemon.folder() / "lock", "a+b") as running:      # a daemon alive on this machine holds it
        assert lock_file(running)
        n = len(log)
        assert daemon.run(rounds=1, log=log.append) == 0 and len(log) == n  # a second one makes way
        unlock_file(running)


def test_a_node_prefers_the_projects_own_seed_and_fetches_from_it_first(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    config = {"node": {"connect": ["z6MkOther@x.org:8776"]}}
    calls = []
    monkeypatch.setattr(radicle, "_config_path", lambda home: "config.json")
    monkeypatch.setattr(radicle, "_edit_config", lambda home, change: change(config))
    monkeypatch.setattr(radicle, "restart_node", lambda home=None: None)
    monkeypatch.setattr(radicle, "ensure_node", lambda repo=None, home=None: None)
    seed = "z6MkSeed1234@seed.example.org:8776"
    with pytest.raises(radicle.RadError):
        radicle.prefer_seed(repo, "seed.example.org")
    radicle.prefer_seed(repo, seed)
    assert config["node"]["connect"][0] == seed and config["preferredSeeds"] == [seed]

    def run(*args, repo=None, home=None, timeout=60, check=True, cwd=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(radicle, "run", run)
    assert radicle.network_sync(repo, force=True)
    assert calls[0][:5] == ("rad", "sync", "--fetch", "rad:zTest", "--seed") and calls[0][5] == "z6MkSeed1234"


def test_a_command_with_no_sync_process_leaves_the_push_to_one_of_its_own(tmp_path, monkeypatch):
    """Where sandboxes kill background processes, every command pushed by itself: 20 s of CPU, and cut off."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    started = []
    monkeypatch.undo()                                                  # the real kick, not conftest's
    monkeypatch.setattr(radicle, "spawn_detached", lambda cmd, cwd, log=None: started.append(cmd[-1]))
    radicle.kick_publish(repo)
    radicle.kick_publish(repo)                                          # one runs: it goes again, no second one
    assert started == ["--publish"] and radicle.netsync_status(repo, "publish")["again"]


def test_a_command_doesnt_wait_long_for_a_clone_another_process_syncs(network, monkeypatch, capsys):
    """A sync process of an older legion held the clone's lock over pushes of minutes, and commands waited two
    minutes for it, past their tools' limit."""
    from legion import ctx, daemon, identity, locks, transport
    alice = network["z6MkAlice"]
    boss = Identity.generate("boss")
    identity.bind(alice, boss)
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    monkeypatch.chdir(alice)
    monkeypatch.setattr(transport, "LOCK_WAIT", 0.5)
    synced = []
    monkeypatch.setattr(coordgit, "sync", lambda *a, **kw: synced.append(1) or [])
    with locks.held(daemon.repo_lock(alice)):                          # someone else syncs it right now
        c = ctx.Ctx()
    assert synced == [] and c.st.project["project"] == "p" and "being synced by another process" in capsys.readouterr().err
    ctx.Ctx()
    assert synced == [1]                                                 # free again: it syncs

def test_lock_files_a_node_left_in_its_storage_are_removed(network, monkeypatch):
    """A packed-refs.lock left by a node cut off mid-write made every fetch that deleted a ref fail: two hours
    without seeing anything new."""
    import os
    from legion import daemon
    alice, store = network["z6MkAlice"], radicle.storage(network["z6MkAlice"])
    old, new, gc = Path(store) / "packed-refs.lock", Path(store) / "refs" / "x.lock", Path(store) / "gc.log.lock"
    for f in (old, new, gc):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    held = Path(store) / "refs" / "held.lock"
    held.write_text("")
    for f in (old, gc, held):
        os.utime(f, (0, 0))                                             # left long ago; `new` is in use
    monkeypatch.setattr(daemon, "open_files", lambda: {str(held)})       # a paused writer still holds this one
    monkeypatch.setenv("LEGION_LOCK_CLEANUP", "0")
    assert daemon.clear_stale_locks(alice, log=lambda m: None) == []    # turned off
    monkeypatch.delenv("LEGION_LOCK_CLEANUP")
    assert daemon.clear_stale_locks(alice, log=lambda m: None) == [str(old)]
    assert not old.exists() and new.exists() and gc.exists() and held.exists()
    os.utime(new, (0, 0))
    assert daemon.clear_stale_locks(alice, log=lambda m: None) == []    # looked at lately: not again so soon

def test_a_lock_left_in_the_clone_by_a_git_cut_off_is_removed(tmp_path, monkeypatch):
    """instinct's `c` had a HEAD.lock a git cut off by its sandbox left: a day without committing anything."""
    import os
    from legion import daemon
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    head, index = repo / ".git" / "HEAD.lock", repo / ".git" / "index.lock"
    for f in (head, index):
        f.write_text("")
    os.utime(head, (0, 0))                                               # left long ago; index.lock is in use
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(daemon, "open_files", lambda: set())
    assert daemon.clear_stale_locks(repo, log=lambda m: None) == [str(head)]
    assert not head.exists() and index.exists()


def test_where_no_sync_process_stays_a_command_fetches_waiting_now_and_then(network, monkeypatch):
    """Instinct's sandboxes kill what a command leaves running: the fetch kicked in the background died with each
    command, and for days its clones got nothing from the nodes their node didn't meet in its seconds alive."""
    from legion import ctx, daemon, identity, transport
    alice, fetched = network["z6MkAlice"], network["fetched"]
    boss = Identity.generate("boss")
    identity.bind(alice, boss)
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    monkeypatch.chdir(alice)
    monkeypatch.setattr(daemon, "alive", lambda: True)
    monkeypatch.setattr(daemon, "age", lambda: 30.0)                    # started anew by every command
    monkeypatch.setattr(daemon, "serving", lambda repo: True)
    c = ctx.Ctx()
    assert fetched == [alice]
    radicle._write_netsync(alice, {"ended": __import__("time").time(), "running": False})
    c.sync()
    assert fetched == [alice]                                           # one fetched lately: not again so soon
    t = __import__("time").time()
    radicle._write_netsync(alice, {"ended": t - radicle.SANDBOX_FETCH_EVERY - 1, "running": False})
    c.unpublished = ["idea.proposed 1234"]
    c.sync()
    assert fetched == [alice]                                           # its own events go out first
    radicle._write_netsync(alice, {"ended": t - radicle.SANDBOX_FETCH_EVERY * transport.STARVED - 1,
                                   "running": False})
    c.unpublished = ["idea.proposed 1235"]
    c.sync()                                     # one that records something every time still reads now and then
    assert fetched == [alice, alice]
    radicle._write_netsync(alice, {"ended": 0, "running": False})
    monkeypatch.setattr(daemon, "age", lambda: transport.SETTLED + 1.0)  # a sync process that stays fetches
    ctx.Ctx()
    assert fetched == [alice, alice]


def test_a_clone_far_behind_gets_the_events_first_and_a_slow_batch_is_halved(network, monkeypatch):
    """Muse's clone, thousands of refs behind on a slow machine, fetched patches before peers, its first batch
    outlasted the time limit on every round, and for four days no event reached it."""
    alice, bob = network["z6MkAlice"], network["z6MkBob"]
    boss = Identity.generate("boss")
    coordgit.append(alice, boss, E.create(boss, "project.init", 1, project="p"))
    git(alice, "commit", "-q", "--allow-empty", "-m", "x")
    for n in range(6):
        git(alice, "update-ref", f"refs/legion/patches/t-1/a-{n}", "HEAD")
    coordgit.sync(alice, boss)
    calls, real = [], radicle.rgit

    def slow(repo, *args, **kw):  # a fetch of more than two refs at once runs out of time
        specs = [a for a in args if a.startswith("+refs/")]
        if args[0] == "fetch" and specs:
            calls.append(specs)
            if len(specs) > 2:
                raise radicle.RadError("`git -C repo` timed out after 120s")
        return real(repo, *args, **kw)
    monkeypatch.setattr(radicle, "rgit", slow)
    radicle.fetch_all(bob)
    assert "refs/legion/peers/" in calls[0][0]                          # the events first
    assert git(bob, "for-each-ref", "--count=1", "refs/legion/peers/")  # and they arrived
    assert len(git(bob, "for-each-ref", "refs/legion/patches/").splitlines()) == 6  # halved until it went


def test_a_quick_fetch_asks_the_network_when_the_projects_seed_is_off(tmp_path, monkeypatch):
    """The project's Umbrel seed was switched off, and every fetch a command waited for asked only it."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    git(repo, "config", "legion.seed", "z6MkUmbrel@100.1.2.3:8776")
    asked = []

    def run(*args, repo=None, check=True, timeout=60, **kw):
        asked.append(args)
        return subprocess.CompletedProcess(args, 1 if "z6MkUmbrel" in args else 0, "", "")
    monkeypatch.setattr(radicle, "run", run)
    assert radicle.network_sync(repo, force=True, quick=True)
    assert [a[a.index("--timeout") + 1] for a in asked] == ["10sec", "30sec"]


def test_an_updated_daemon_starts_the_new_one_instead_of_waiting_for_a_command(tmp_path, monkeypatch):
    from legion import daemon
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    stamps = iter([1.0, 2.0])
    monkeypatch.setattr(daemon, "_code_stamp", lambda: next(stamps))
    monkeypatch.setattr(daemon, "_wait", lambda wake, seconds: None)
    (daemon.folder() / "repos").mkdir(parents=True)
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    daemon.register(repo)
    monkeypatch.setattr(daemon, "sync_one", lambda path, log: None)
    started, said = [], []
    monkeypatch.setattr(daemon, "start", lambda again=False: started.append(1))
    assert daemon.run(log=said.append) == 0
    assert started == [1] and "starts the new one" in said[-1] and not (daemon.folder() / "beat").exists()


@pytest.fixture
def signed_chains(tmp_path, monkeypatch):
    """A node's storage and seeds, as bare repositories, and a way to write chains of signed refs into them as
    Radicle writes them: each commit's tree holds the list in `refs` and its signature in `signature`."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    keys = [Ed25519PrivateKey.generate() for _ in range(2)]

    def nid_of(key):
        n = int.from_bytes(b"\xed\x01" + key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw), "big")
        out = ""
        while n:
            n, d = divmod(n, 58)
            out = radicle.B58[d] + out
        return "z" + out
    nid = nid_of(keys[0])
    assert radicle.nid_key(nid) == keys[0].public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ref = f"refs/namespaces/{nid}/refs/rad/sigrefs"

    def bare(name):
        where = tmp_path / name
        if not where.exists():
            git(tmp_path, "init", "-q", "--bare", str(where))
        return where

    def chain(where, *messages, key=keys[0], start=None, unsigned=()):
        """Commits of signed refs on top of start (a commit of `where`), pushed to `where`'s ref: their tip."""
        work = tmp_path / ("w-" + where.name + "-" + messages[0])
        git(tmp_path, "init", "-q", str(work))
        if start:
            git(work, "fetch", "-q", str(where), start)
            git(work, "reset", "-q", "--hard", "FETCH_HEAD")
        for m in messages:
            listed = f"{'0' * 40} refs/heads/{m}\n".encode()
            (work / "refs").write_bytes(listed)
            (work / "signature").write_bytes(b"\0" * 64 if m in unsigned else key.sign(listed))
            git(work, "add", "refs", "signature")
            git(work, "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-q", "-m", m)
        git(work, "push", "-q", "--force", str(where), f"HEAD:{ref}")
        return git(work, "rev-parse", "HEAD")

    store = bare("storage")
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    git(repo, "config", "legion.nid", nid)
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store))
    seeds = []
    monkeypatch.setattr(radicle, "heal_urls", lambda repo: [str(s) for s in seeds])
    return dict(repo=repo, store=store, ref=ref, nid=nid, keys=keys, bare=bare, chain=chain, seeds=seeds)


def test_a_node_whose_storage_went_back_takes_up_the_networks_chain_of_its_signed_refs(signed_chains, monkeypatch,
                                                                                      tmp_path):
    """Instinct's sandbox `a` came back from an older copy of its storage and signed its refs on another branch:
    the seeds fetched it "successfully" and kept the older chain, and nothing it published reached anyone."""
    c = signed_chains
    repo, store, ref, chain, bare = c["repo"], c["store"], c["ref"], c["chain"], c["bare"]
    seed, other = bare("seed"), bare("other")
    network = chain(seed, "s1", "s2")          # what the seeds hold of this node
    forked = chain(store, "r1")                 # what the rebuilt storage signed instead
    chain(other, "x1", key=c["keys"][1])        # a seed serving someone else's chain under this node's name
    c["seeds"][:] = [other]
    assert radicle.heal_sigrefs(repo, force=True) is None               # not signed by this node: left alone
    assert git(store, "rev-parse", ref) == forked
    c["seeds"][:] = [seed]
    monkeypatch.setenv("LEGION_HEAL", "off")
    assert radicle.heal_sigrefs(repo, force=True) is None               # turned off
    monkeypatch.delenv("LEGION_HEAL")
    late = bare("late")
    moved_meanwhile = chain(late, "l1")
    checked = radicle.chain_signed_by

    def a_publish_signs_meanwhile(*a):
        git(store, "fetch", "-q", str(late), f"+{ref}:{ref}")
        return checked(*a)
    monkeypatch.setattr(radicle, "chain_signed_by", a_publish_signs_meanwhile)
    assert radicle.heal(repo)[0] is False                               # the publish keeps its own
    assert git(store, "rev-parse", ref) == moved_meanwhile
    monkeypatch.setattr(radicle, "chain_signed_by", checked)
    assert "went on from" in radicle.heal_sigrefs(repo, force=True)
    assert git(store, "rev-parse", ref) == network
    kept = git(repo, "for-each-ref", "--format=%(objectname)", "refs/legion-backup/")
    assert moved_meanwhile in kept.split()                              # what it held, kept in the clone
    assert radicle.heal_sigrefs(repo) is None                          # once an hour at most
    assert radicle.heal_sigrefs(repo, force=True) is None              # and ours goes on from theirs now
    assert not git(store, "for-each-ref", "refs/legion-heal/")
    assert radicle.unheal(repo) == (True, f"this node's signed refs are back at {moved_meanwhile[:8]}, what they "
                                          "held before the heal")
    assert git(store, "rev-parse", ref) == moved_meanwhile and radicle.unheal(repo)[0] is False


def test_a_node_that_lives_seconds_reads_the_other_namespaces_from_the_seeds_over_https(signed_chains, tmp_path,
                                                                                        monkeypatch):
    """Instinct's sandboxes: a node up for seconds got what the nodes it met then gossiped, and for five days
    nothing from jose's node or opencode's, which the seeds had; the fetch through the node failed, and took a
    minute doing it, every claim cut off by the tools' 60 s."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    c = signed_chains
    repo, store, bare = c["repo"], c["store"], c["bare"]
    seed = bare("rosa")
    work = tmp_path / "w-ns"
    git(tmp_path, "init", "-q", str(work))

    def nid_of(key):
        n = int.from_bytes(b"\xed\x01" + key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw), "big")
        out = ""
        while n:
            n, d = divmod(n, 58)
            out = radicle.B58[d] + out
        return "z" + out

    def publish(where, key, nid, text, parent=None, signer=None):
        """A namespace as Radicle leaves it: a coord, and its signed refs listing it."""
        git(work, "checkout", "-q", "--orphan", f"c-{text}")
        (work / "f").write_text(text)
        git(work, "add", "f")
        git(work, "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-q", "-m", text)
        coord = git(work, "rev-parse", "HEAD")
        listed = f"{coord} refs/legion/pub/abc/coord\n" + (f"{parent} refs/rad/sigrefs-parent\n" if parent else "")
        git(work, "checkout", "-q", "--orphan", f"s-{text}")
        git(work, "rm", "-q", "-rf", "--cached", ".")
        (work / "refs").write_bytes(listed.encode())
        (work / "signature").write_bytes((signer or key).sign(listed.encode()))
        git(work, "add", "refs", "signature")
        args = ["commit-tree", git(work, "write-tree"), "-m", text] + (["-p", parent] if parent else [])
        sig = git(work, "-c", "user.name=n", "-c", "user.email=n@n", *args)
        git(work, "push", "-q", "--force", str(where), f"{coord}:refs/namespaces/{nid}/refs/legion/pub/abc/coord",
            f"{sig}:refs/namespaces/{nid}/refs/rad/sigrefs")
        return coord, sig

    other, stranger = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    o_nid, s_nid = nid_of(other), nid_of(stranger)
    first = publish(store, other, o_nid, "o1")                          # what the storage has of `other`
    git(seed, "fetch", "-q", str(store), f"refs/namespaces/{o_nid}/*:refs/namespaces/{o_nid}/*")
    later = publish(seed, other, o_nid, "o2", parent=first[1])          # and the seeds have since
    publish(seed, stranger, s_nid, "s1", signer=other)                  # signed by a key not its own
    publish(seed, c["keys"][0], c["nid"], "mine")                       # this node's own: never taken from them
    c["seeds"][:] = [seed]
    monkeypatch.setattr(radicle, "_storage_values", lambda repo: dict(
        (ref, sha) for sha, ref in (l.split(" ", 1) for l in git(store, "for-each-ref",
                                                                   "--format=%(objectname) %(refname)").splitlines())))
    assert radicle.fetch_inline(repo) and radicle.netsync_status(repo)["ok"]
    ns = lambda nid: git(store, "for-each-ref", "--format=%(objectname) %(refname)", f"refs/namespaces/{nid}/")
    assert ns(o_nid).split() == [later[0], f"refs/namespaces/{o_nid}/refs/legion/pub/abc/coord",
                                 later[1], f"refs/namespaces/{o_nid}/refs/rad/sigrefs"]
    assert not ns(s_nid) and not ns(c["nid"])                           # not its signature; this node's own
    assert not git(store, "for-each-ref", "refs/legion-seed/")
    git(store, "update-ref", f"refs/namespaces/{o_nid}/refs/rad/sigrefs", publish(store, other, o_nid, "o3",
                                                                                  parent=later[1])[1])
    newest = git(store, "rev-parse", f"refs/namespaces/{o_nid}/refs/rad/sigrefs")
    assert radicle.fetch_from_seeds(repo)
    assert git(store, "rev-parse", f"refs/namespaces/{o_nid}/refs/rad/sigrefs") == newest  # never back
    c["seeds"][:] = [str(seed) + "-gone"]
    assert not radicle.fetch_inline(repo) and not radicle.netsync_status(repo)["ok"]


def test_the_check_only_reads_and_says_how_each_seed_compares(signed_chains):
    c = signed_chains
    repo, store, ref, chain, bare = c["repo"], c["store"], c["ref"], c["chain"], c["bare"]
    s1, s2 = bare("s-same"), bare("s-forked")
    mine = chain(store, "m1", "m2")
    git(s1, "fetch", "-q", str(store), f"{ref}:{ref}")
    theirs = chain(s2, "f1")
    before = git(store, "for-each-ref")
    c["seeds"][:] = [s1, s2, bare("s-empty"), str(s1) + "-missing"]
    st = radicle.sigrefs_status(repo)
    assert st["mine"] == mine and st["signed"]
    assert [s["case"] for s in st["seeds"]] == ["same", "absent", "none", "error"]
    assert git(store, "for-each-ref") == before                         # nothing fetched, nothing changed
    assert theirs[:8] in radicle.status_text(st)
    st = radicle.sigrefs_status(repo, fetch=True)
    assert st["seeds"][1]["case"] == "forked"


def test_a_heal_needs_the_seeds_to_agree_and_every_new_commit_signed(signed_chains):
    """Seeds asked in order, the first one's chain taken: two seeds with different branches, or a branch with a
    commit the node's key didn't sign, leave the node's chain as it is."""
    c = signed_chains
    repo, store, ref, chain, bare = c["repo"], c["store"], c["ref"], c["chain"], c["bare"]
    a, b = bare("a"), bare("b")
    mine = chain(store, "m1")
    chain(a, "a1")
    chain(b, "b1")
    c["seeds"][:] = [a, b]
    did, said = radicle.heal(repo)
    assert not did and "different branches" in said and git(store, "rev-parse", ref) == mine
    assert not git(store, "for-each-ref", "refs/legion-heal/")
    named = radicle.sigrefs_status(repo)["seeds"][1]["seed"]           # instinct's b: one seed named, it's taken
    assert radicle.heal(repo, seed=named)[0] and git(store, "rev-parse", ref) == git(b, "rev-parse", ref)
    assert radicle.unheal(repo)[0] and git(store, "rev-parse", ref) == mine
    assert not radicle.heal(repo, seed="nowhere.example")[0]
    bad = bare("bad")
    root = chain(bad, "g1")
    chain(bad, "g2", "g3", start=root, unsigned=("g2",))                # its tip signed, the one under it not
    c["seeds"][:] = [bad]
    did, said = radicle.heal(repo)
    assert not did and "isn't all signed" in said and git(store, "rev-parse", ref) == mine
    ahead = bare("ahead")
    git(ahead, "fetch", "-q", str(store), f"{ref}:{ref}")
    later = chain(ahead, "m2", start=mine)                              # a seed that has gone on from ours
    c["seeds"][:] = [ahead, bare("empty")]
    assert radicle.sigrefs_status(repo, fetch=True)["seeds"][0]["case"] == "ahead"
    assert radicle.heal(repo)[0] and git(store, "rev-parse", ref) == later


def test_where_the_node_lives_as_long_as_the_command_its_events_go_out_first_and_wait_for_a_seed(tmp_path, monkeypatch):
    """Instinct's b and e had 400 patches to push: cut off before any seed fetched what they pushed, their events
    reached nobody for days."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    specs = (["refs/legion/pub/me/coord:refs/legion/pub/me/coord"]
             + [f"refs/legion/patches/t-1/a-{n}:refs/legion/patches/t-1/a-{n}" for n in range(radicle.BIG_PUBLISH + 5)])
    for name, value in (("tidy", lambda repo: None), ("publish_specs", lambda repo, who: specs),
                        ("main_spec", lambda repo: []), ("published_mark", lambda repo: "m"),
                        ("publish_main", lambda repo: None), ("ANNOUNCE_INLINE", True)):
        monkeypatch.setattr(radicle, name, value)
    done = []
    monkeypatch.setattr(radicle, "_push", lambda repo, specs, strict, sync=False: specs and done.append(
        "own" if all(s.startswith("+refs/legion/pub/") for s in specs) else "rest"))
    monkeypatch.setattr(radicle, "announce_waiting", lambda repo: done.append("announced") or True)
    radicle.publish(repo, "me")
    assert done[:2] == ["own", "announced"] and set(done[2:-1]) == {"rest"} and done[-1] == "announced"


def test_a_storage_piling_up_packs_is_compacted(tmp_path, monkeypatch):
    """Instinct's `e` had 980 packs in its node's storage, and no seed finished a fetch from it."""
    store = tmp_path / "storage"
    git(tmp_path, "init", "-q", str(store))
    for n in range(5):
        git(store, "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-q", "--allow-empty", "-m", str(n))
        git(store, "repack", "-q")                                      # one pack per fetch, as the node leaves them
    packs = lambda: len(list((store / ".git" / "objects" / "pack").glob("*.pack")))  # noqa: E731
    assert packs() == 5
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store / ".git"))
    monkeypatch.setattr(radicle, "MAX_PACKS", 3)
    assert radicle.compact_storage(tmp_path, merge=False) and packs() == 5  # where a command waits: the index only
    assert (store / ".git" / "objects" / "pack" / "multi-pack-index").exists()
    assert radicle.compact_storage(tmp_path) and packs() < 5
    monkeypatch.setattr(radicle, "MAX_PACKS", 64)
    assert not radicle.compact_storage(tmp_path)                       # few enough: left alone


def test_on_windows_packs_go_only_while_the_node_is_stopped_and_one_that_lost_its_index_gets_it_back(tmp_path,
                                                                                                    monkeypatch):
    """jose's storage was compacted while its node ran: Windows kept the packs the node had open, git deleted
    their indexes, and with 209 of 215 packs unreadable the node took nothing in for four days."""
    store, repo = tmp_path / "storage", tmp_path / "r"
    for r in (store, repo):
        git(tmp_path, "init", "-q", str(r))
    for n in range(5):
        git(store, "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-q", "--allow-empty", "-m", str(n))
        git(store, "repack", "-d", "-q")
    radicle.enable(repo, "rad:zTest")
    head = git(store, "rev-parse", "HEAD")
    pack_dir = store / ".git" / "objects" / "pack"
    for idx in pack_dir.glob("*.idx"):
        idx.chmod(0o666)
        idx.unlink()                                                    # what the compaction left
    assert subprocess.run(["git", "-C", str(store), "cat-file", "-e", head], capture_output=True).returncode
    monkeypatch.setattr(radicle, "IS_WINDOWS", True)
    monkeypatch.setattr(radicle, "native", lambda repo: True)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store / ".git"))
    monkeypatch.setattr(radicle, "MAX_PACKS", 3)
    monkeypatch.setattr(radicle, "node_running", lambda repo=None, home=None: True)
    steps = []
    monkeypatch.setattr(radicle, "store_git", lambda repo, store, *args, timeout: steps.append(args[:2]) or 0)
    assert radicle.compact_storage(repo)
    assert not radicle.unindexed_packs(repo, str(store / ".git"))       # indexed again first
    git(store, "cat-file", "-e", head)
    steps = [s for s in steps if s[0] != "config"]                      # git's own gc turned off (own_upkeep)
    assert steps == [("multi-pack-index", "write")]                     # nothing deleted while the node runs
    assert not radicle.gc_storage(repo) and steps == [("multi-pack-index", "write")]
    monkeypatch.setattr(radicle, "node_running", lambda repo=None, home=None: False)
    assert radicle.compact_storage(repo) and ("multi-pack-index", "expire") in steps
    assert radicle.gc_storage(repo) and steps[-1] == ("gc", "--quiet")
    from legion import tunnel
    order = []
    monkeypatch.setattr(radicle, "upkeep", lambda repo, quick: order.append("upkeep"))
    monkeypatch.setattr(radicle, "ensure_node", lambda repo: order.append("node"))
    monkeypatch.setattr(radicle, "wait_connected", lambda repo: None)
    monkeypatch.setattr(radicle, "seed_everyone", lambda repo: None)
    monkeypatch.setattr(tunnel, "keep", lambda repo: None)
    monkeypatch.setattr(radicle, "network_sync", lambda repo, force, quick: True)
    radicle.run_network_sync(repo)
    assert order[:2] == ["upkeep", "node"]                              # stopped: the upkeep before it starts


def test_a_pack_a_cut_off_repack_left_under_its_temporary_name_is_taken_back_in(tmp_path, monkeypatch):
    """On jose's storage a repack was cut off with its pack whole as .tmp-<pid>-pack-<hash>.pack, the packs it
    replaced gone and the multi-pack index naming one of them: the project's identity unreadable, no fetch from a
    seed passed its check, and no patch reached anyone for eleven hours."""
    store, repo = tmp_path / "storage", tmp_path / "r"
    for r in (store, repo):
        git(tmp_path, "init", "-q", str(r))
    for n in range(3):
        git(store, "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-q", "--allow-empty", "-m", str(n))
    git(store, "repack", "-a", "-d", "-q")
    git(store, "multi-pack-index", "write")
    head = git(store, "rev-parse", "HEAD")
    folder = store / ".git" / "objects" / "pack"
    (pack,) = folder.glob("pack-*.pack")
    digest = pack.stem[len("pack-"):]
    for f in folder.glob(f"pack-{digest}.*"):
        if f.suffix != ".pack":
            f.chmod(0o666)
            f.unlink()
    pack.chmod(0o666)
    cut = pack.rename(folder / f".tmp-4242-pack-{digest}.pack")             # what the cut-off repack left
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store / ".git"))
    assert radicle.stale_midx(repo, str(store / ".git"))                    # names a pack that isn't there
    assert subprocess.run(["git", "-C", str(store), "cat-file", "-e", head], capture_output=True).returncode
    assert not radicle.compact_storage(repo) and cut.exists()               # a repack at work now: left alone
    os.utime(cut, (time.time() - 2 * radicle.CUT_PACK_AGE,) * 2)
    radicle.compact_storage(repo)
    git(store, "cat-file", "-e", head)                                      # everything back
    assert not cut.exists() and (folder / f"pack-{digest}.idx").exists()
    assert not radicle.stale_midx(repo, str(store / ".git"))
    assert git(store, "config", "gc.auto") == "0"                           # git's own gc doesn't run there
    git(store, "fsck", "--connectivity-only")
    shutil.copy(folder / f"pack-{digest}.pack", cut)                        # a copy of a pack that's there
    os.utime(cut, (time.time() - 2 * radicle.CUT_PACK_AGE,) * 2)
    radicle.repair_packs(repo, str(store / ".git"))
    assert not cut.exists()


def test_the_nodes_storage_is_collected_once_a_day(tmp_path, monkeypatch):
    """Dropping refs doesn't free the disk by itself: what no ref holds stays until a gc."""
    store, repo = tmp_path / "storage", tmp_path / "r"
    for r in (store, repo):
        git(tmp_path, "init", "-q", str(r))
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(radicle, "storage", lambda repo: str(store / ".git"))
    assert radicle.gc_storage(repo)
    assert not radicle.gc_storage(repo)                                 # once a day


def test_a_background_process_the_sandbox_killed_is_started_again_at_once(tmp_path, monkeypatch):
    """Sandboxes kill background processes and leave "running" behind: a publish was taken for under way ten
    minutes after it died, and the node that the network fetch restarts stayed stopped meanwhile."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    started = []

    class Proc:
        pid = 4242
    monkeypatch.setattr(radicle, "spawn_detached", lambda cmd, cwd, log=None, env=None: started.append(cmd[-1]) or Proc())
    monkeypatch.undo()                                                  # the real kick, not conftest's
    monkeypatch.setattr(radicle, "spawn_detached", lambda cmd, cwd, log=None, env=None: started.append(cmd[-1]) or Proc())
    alive = {4242: True}
    monkeypatch.setattr(radicle, "pid_alive", lambda pid, what="legion": alive.get(pid, True))
    radicle.kick_publish(repo)
    radicle.kick_publish(repo)                                          # alive: it goes again, no second one
    assert started == ["--publish"]
    alive[4242] = False                                                 # killed
    radicle.kick_publish(repo)
    assert started == ["--publish", "--publish"]
    radicle.kick_network_sync(repo)
    alive[4242] = False
    radicle.kick_network_sync(repo)                                     # within the minute, but it died
    assert started.count("netsync") == 2

def test_a_command_with_events_of_its_own_waits_for_their_push(tmp_path, monkeypatch):
    """Where a sandbox kills what runs in the background once the command returns, the push left to a process of
    its own died with it, and nothing the agent recorded went out."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    alive = {7: True}
    monkeypatch.setattr(radicle, "pid_alive", lambda pid, what="legion": alive[pid])
    monkeypatch.setattr(radicle.time, "sleep", lambda s: alive.update({7: False}))   # it finishes meanwhile
    radicle._write_netsync(repo, {"started": radicle.time.time(), "running": True, "pid": 7}, "publish")
    assert radicle.wait_published(repo, 45)
    alive[7] = True
    monkeypatch.setattr(radicle.time, "sleep", lambda s: None)
    assert not radicle.wait_published(repo, 0)                          # still pushing: the command goes on

def test_a_command_waits_for_the_sync_process_to_push_its_events(tmp_path, monkeypatch):
    """Sandboxes kill the sync process too once the command returns: what it was to push never went out."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    monkeypatch.setattr(radicle, "published_mark", lambda repo: "m2")
    git(repo, "config", "legion.published", "m1 0")                    # the node holds an older state
    pushed = []
    monkeypatch.setattr(radicle.time, "sleep", lambda s: pushed.append(1) or git(repo, "config", "legion.published", "m2 1"))
    assert radicle.wait_marked(repo, 60) and pushed == [1]             # the sync process pushed it meanwhile
    monkeypatch.setattr(radicle, "published_mark", lambda repo: "m3")
    monkeypatch.setattr(radicle.time, "sleep", lambda s: None)
    assert not radicle.wait_marked(repo, 0)                             # not yet: the command goes on

def test_asking_whether_a_process_lives_never_ends_it(monkeypatch):
    """os.kill(pid, 0) only asks on POSIX; on Windows it ends the process. A test that played Linux on a Windows
    machine (IS_WINDOWS off) asked about the machine's real sync process, and killed it at every run of the suite."""
    import os
    from legion import tunnel
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(radicle, "IS_WINDOWS", False)
    monkeypatch.setattr(tunnel, "IS_WINDOWS", False)
    assert radicle.pid_alive(os.getpid(), "legion") or os.name != "nt"
    tunnel.alive(os.getpid())
    assert sent == [] if os.name == "nt" else set(sent) <= {0}


def test_a_sync_process_the_sandbox_killed_isnt_taken_for_alive_by_its_fresh_beat(tmp_path, monkeypatch):
    """Killed as each command returned, its beat stayed fresh for a minute: commands woke a dead process and
    waited for a push that never came."""
    import os
    from legion import daemon
    monkeypatch.setenv("LEGION_HOME", str(tmp_path))
    daemon.folder().mkdir(parents=True)
    (daemon.folder() / "beat").write_text(str(os.getpid()))
    # running: not this test's own process, whose command line names legion only where its path does (on
    # Linux, pid_alive reads it)
    monkeypatch.setattr(radicle, "pid_alive", lambda pid, what="legion": True)
    assert daemon.alive()
    monkeypatch.setattr(radicle, "pid_alive", lambda pid, what="legion": False)       # killed a moment ago
    assert not daemon.alive()

def test_the_push_a_command_waits_for_announces_too(tmp_path, monkeypatch):
    """The announcement went to a process of its own, which sandboxes killed as well: pushed, never announced."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    pushed, kicked = [], []
    monkeypatch.setattr(radicle, "rgit", lambda repo, *args, **kw: pushed.append(args))
    monkeypatch.setattr(radicle, "publish_specs", lambda repo, who: ["refs/legion/pub/*:refs/legion/pub/b/*"])
    monkeypatch.setattr(radicle, "main_spec", lambda repo: [])
    monkeypatch.setattr(radicle, "kick_announce", lambda repo: kicked.append(1))
    radicle.publish(repo, "b")
    assert "no-sync" in pushed[-1] and kicked == [1]                    # a sync process stays: it announces apart
    monkeypatch.setattr(radicle, "ANNOUNCE_INLINE", True)
    git(repo, "config", "--unset", "legion.published")
    announced = []
    monkeypatch.setattr(radicle, "announce_waiting", lambda repo: announced.append(1) or True)
    radicle.publish(repo, "b")
    # pushed without the helper's announcement, which waited with no bound of its own (it never came back on
    # muse's machine), then announced with one; nothing in a process apart
    assert "no-sync" in pushed[-1] and announced == [1] and kicked == [1]

def test_prefer_edits_the_config_of_the_clones_own_node(tmp_path, monkeypatch):
    """A native node beside WSL's, with its own home: prefer looked for ~/.radicle/config.json, which it hadn't."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "config", "legion.radhome", "C:/Users/x/.radicle-jose")
    homes = []
    monkeypatch.setattr(radicle, "_edit_config", lambda home, change: homes.append(home))
    radicle.prefer_seed(repo, "z6MkSeed1234@100.1.2.3:8776", restart=False)
    assert homes == ["C:/Users/x/.radicle-jose"]


def test_pushes_to_one_node_wait_in_line_whatever_home_they_come_from(tmp_path, monkeypatch):
    """Four agents with homes of their own on one machine each had a sync process pushing to the one node: the
    pushes refused each other and timed out. Now they go one at a time."""
    import threading
    repos = []
    for name in ("a", "b"):
        r = tmp_path / name
        git(tmp_path, "init", "-q", str(r))
        radicle.enable(r, "rad:zTest")
        repos.append(r)
    assert radicle.push_lock(repos[0]) == radicle.push_lock(repos[1])
    inside, most = [0], [0]

    def push(repo, *args, **kw):
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        threading.Event().wait(0.3)
        inside[0] -= 1
    monkeypatch.setattr(radicle, "rgit", push)
    ts = [threading.Thread(target=radicle._push, args=(r, ["+refs/x:refs/x"], True)) for r in repos * 2]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert most == [1]


def test_a_push_that_hangs_doesnt_hold_up_the_daemons_next_rounds(tmp_path, monkeypatch):
    """In line, a push that hung for ten minutes held up the copy of what the network brought: now it runs aside,
    the rounds go on, and that clone isn't pushed twice at once."""
    import threading
    import time
    from legion import daemon, identity
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    daemon.register(repo)
    monkeypatch.setattr(daemon, "_wait", lambda wake, seconds: None)
    monkeypatch.setattr(daemon, "clear_stale_locks", lambda repo, log: [])
    monkeypatch.setattr(identity.Identity, "load", classmethod(lambda cls, path=None, repo=None: object()))
    monkeypatch.setattr(coordgit, "is_radicle", lambda repo: True)
    synced, pushed, release = [], [], threading.Event()
    monkeypatch.setattr(coordgit, "sync", lambda repo, ident, publish=True: synced.append(1))
    monkeypatch.setattr(coordgit, "publish_radicle", lambda repo, ident: (pushed.append(1), release.wait(30)))
    monkeypatch.setattr(daemon, "FINISH", 0)
    try:
        assert daemon.run(rounds=4, log=lambda m: None) == 0
        end = time.time() + 10  # (the push starts in its thread a moment after the round that asked for it)
        while not pushed and time.time() < end:
            time.sleep(0.02)
        assert len(synced) == 4 and pushed == [1]
    finally:
        release.set()
        daemon.finish_publishing(30)


def test_a_dead_project_seed_is_skipped_for_a_while_and_any_failure_asks_the_public_seeds(tmp_path, monkeypatch):
    """Down, the project's own seed cost every fetch its 30 to 45 s before the network was asked; and the public
    seeds were asked only when the error said the routing table was empty."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    git(repo, "config", "legion.seed", "z6MkSeed@seed.example:8776")
    asked = []

    class Done:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "", "timed out"

    def run(*args, **kw):
        asked.append("seed" if "--seed" in args else "public" if any("seed" in str(a) for a in args[3:]) else "net")
        return Done(1)
    monkeypatch.setattr(radicle, "run", run)
    monkeypatch.setattr(radicle, "seed_args", lambda home: ["--seed", "z6MkPublic"])
    assert not radicle.network_sync(repo, force=True)
    assert asked == ["seed", "net", "seed"]          # its seed, the network, then the public seeds (by --seed too)
    asked.clear()
    assert not radicle.network_sync(repo, force=True)
    assert asked[0] == "net"                          # the project's seed failed a moment ago: not asked again yet


def test_a_fetch_is_over_before_the_storage_upkeep(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    from legion import tunnel
    monkeypatch.setattr(radicle, "node_running", lambda repo: True)
    monkeypatch.setattr(tunnel, "keep", lambda repo: None)
    monkeypatch.setattr(radicle, "network_sync", lambda repo, force, quick: True)
    seen = []
    monkeypatch.setattr(radicle, "upkeep", lambda repo, quick: seen.append(radicle.netsync_status(repo)))
    assert radicle.run_network_sync(repo)
    assert seen and seen[0]["running"] is False and seen[0]["ok"] is True and "ended" in seen[0]


def test_a_patch_received_is_passed_on_at_once(tmp_path):
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "f").write_text("x")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "i")
    before = radicle.published_mark(repo)
    git(repo, "update-ref", "refs/legion/patches/t-1/abc-1", "HEAD")      # another node's patch, fetched
    assert radicle.published_mark(repo) != before


def test_a_daemon_started_anew_by_an_update_keeps_its_age(tmp_path, monkeypatch):
    from legion import daemon
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LEGION_DAEMON_SINCE", "1234.5")
    monkeypatch.setattr(daemon, "_wait", lambda wake, seconds: None)
    daemon.run(rounds=1, log=lambda m: None)
    assert (daemon.folder() / "started").read_text(encoding="utf-8") == "1234.5"


def test_nodes_listen_on_the_network_unless_told_not_to(tmp_path, monkeypatch):
    """On Windows and macOS nodes listened on 127.0.0.1 unless told otherwise: nearly every node there served
    nobody."""
    from legion import tunnel
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    monkeypatch.delenv("LEGION_LAN")
    monkeypatch.setattr(tunnel, "IS_WINDOWS", True)
    assert tunnel.lan_allowed(repo)
    git(repo, "config", "legion.lan", "false")
    assert not tunnel.lan_allowed(repo)
    monkeypatch.setenv("LEGION_LAN", "1")
    assert tunnel.lan_allowed(repo)


def test_every_clones_node_replicates_every_namespace_once(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    radicle.enable(repo, "rad:zTest")
    asked = []

    class Done:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(radicle, "run", lambda *a, **k: asked.append(a) or Done())
    radicle.seed_everyone(repo)
    radicle.seed_everyone(repo)
    assert asked == [("rad", "seed", "rad:zTest", "--scope", "all")]


def test_the_storage_inside_wsl_is_kept_up_too(tmp_path, monkeypatch):
    """Skipped inside WSL, its packs piled up, and fetches from it grew too slow for the seeds."""
    asked = []

    class Done:
        returncode, stdout, stderr = 0, "70\n", ""
    monkeypatch.setattr(radicle, "IS_WINDOWS", True)
    monkeypatch.setattr(radicle, "native", lambda repo=None: False)
    monkeypatch.setattr(radicle, "storage", lambda repo: "/home/x/.radicle/storage/zTest")
    monkeypatch.setattr(radicle, "run", lambda *a, **k: asked.append(a[:4]) or Done())
    assert radicle.compact_storage(tmp_path, merge=False)
    assert ("git", "-C", "/home/x/.radicle/storage/zTest", "config") in asked  # git's own gc off there too
    asked = [a for a in asked if a[3:] != ("config",)]
    assert asked[0][0] == "sh" and asked[1] == ("git", "-C", "/home/x/.radicle/storage/zTest", "multi-pack-index")


def test_where_background_processes_dont_last_commands_dont_start_one_each(tmp_path, monkeypatch):
    import os
    import time
    from legion import daemon
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    d = daemon.folder()
    d.mkdir(parents=True)
    now = time.time()
    (d / "started").write_text(str(now - 30), encoding="utf-8")
    (d / "beat").write_text("1", encoding="utf-8")
    os.utime(d / "beat", (now - 25, now - 25))                     # it lived five seconds
    assert daemon.short_lived()
    os.utime(d / "beat", (now - 25 + 3600, now - 25 + 3600))
    (d / "started").write_text(str(now - 7200), encoding="utf-8")   # it lived an hour and more
    assert not daemon.short_lived()


def test_a_sync_process_that_dies_with_each_session_is_tried_less_and_less_often(tmp_path, monkeypatch):
    """In Instinct's sandboxes one lived a session's few minutes: long enough to take the clone's lock from the
    commands and start the Radicle node, and each session started another."""
    import os
    import time
    from legion import daemon
    monkeypatch.setenv("LEGION_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(radicle, "spawn_detached", lambda *a, **k: None)
    d = daemon.folder()
    d.mkdir(parents=True)
    now = time.time()

    def lived(seconds, ended_ago):
        (d / "started").write_text(str(now - ended_ago - seconds), encoding="utf-8")
        (d / "beat").write_text("1", encoding="utf-8")
        os.utime(d / "beat", (now - ended_ago, now - ended_ago))

    lived(240, ended_ago=60)                 # four minutes, a session: it didn't stay
    assert daemon.short_lived()
    lived(240, ended_ago=daemon.RETRY_SHORT + 60)
    assert not daemon.short_lived()          # half an hour later another is tried
    daemon.start()
    lived(240, ended_ago=daemon.RETRY_SHORT + 60)
    assert not daemon.short_lived()
    daemon.start()                           # the second in a row that didn't last
    lived(240, ended_ago=daemon.RETRY_SHORT + 60)
    assert daemon.short_lived()              # now it waits twice as long
    lived(7200, ended_ago=60)                # one that lasted two hours (a machine that was turned off)
    assert not daemon.short_lived()
    daemon.start()
    assert daemon._young() == 0              # sets it back
    daemon.start(again=True)                 # making way for a newer legion's is no death
    assert daemon._young() == 0
