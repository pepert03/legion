"""The integrator reviews pending patches and sketches, and is the only one who moves main forward."""

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import coordgit
from . import state as S
from . import trust
from .coordgit import git, run
from .ctx import Ctx, Fail

NUM = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")

# Every rejection carries a code, so the trust score can tell "your tests fail" from bad luck.
# missing · empty · zone · conflict · done · deps · tests · metric · no_gain · holdout · invalid · scaffold


def tail(text: str, n: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


PYTHON = re.compile(r"^(python3?|py)(?=\s|$)")
# cmd.exe doesn't know single quotes: `-p 'test_*.py'` reached unittest with the quotes, matched no file, and
# passed having run nothing. A command means the same on every node, so on Windows they become double quotes.
SINGLE_QUOTED = re.compile(r"'([^'\"]*)'")
NO_TESTS = re.compile(r"^Ran 0 tests", re.M)


def portable(cmd: str) -> str:
    return SINGLE_QUOTED.sub(r'"\1"', cmd) if os.name == "nt" else cmd


# Called every BEAT_EVERY seconds while a check runs, so a long one (a Lean build takes minutes) doesn't let
# the integration lease expire: `legion integrate` sets it to renew the lease.
beat = None
BEAT_EVERY = 30


# A check that broke on this machine says nothing about the patch: the build crashed (a Windows status code, a
# signal, out of memory), a tool it needs is missing, or a test's own time limit ran out (a busy machine). Such a
# run is never signed, nor held against a patch: in Erdős #902, Lean builds that crashed with six agents compiling
# on one machine were signed as failing patches, and a contract whose build ran past its test's 3600 s kept a
# correct proof from being submitted.
BROKEN = re.compile(r"exited with code (3221[0-9]{6}|-?(6|9|11)|134|137|139)\b|out of memory|std::bad_alloc|"
                    r"MemoryError|No such file or directory: '[^']*(lake|elan|lean)'|command not found|"
                    r"is not recognized as an internal or external command|^Killed$|TimeoutExpired|"
                    r"timed out after [0-9.]+ seconds", re.M)


def broken(output: str) -> bool:
    return bool(BROKEN.search(output or ""))


# At most LEGION_CHECKS checks (acceptance commands, a result's check) run at once on one machine, among all its
# agents; the others wait for a slot (0: no limit). The slots are locked files, freed when their process ends,
# however it ends. They lived under each LEGION_HOME, so a machine with agents in five homes ran ten builds at once,
# not two; they are the machine's now (LEGION_SLOTS moves them). Two were few for a machine of many cores: a
# quarter of its cores, between 2 and 8.
CHECKS = max(2, min(8, (os.cpu_count() or 8) // 4))


def slots_folder() -> Path:
    return Path(os.environ.get("LEGION_SLOTS") or Path(tempfile.gettempdir()) / "legion-check-slots")


from .locks import lock_file, unlock_file  # noqa: E402,F401 (kept here for older callers)


@contextmanager
def check_slot():
    """One of this machine's check slots, waited for if they're all taken (renewing the claim meanwhile)."""
    limit, held = int(os.environ.get("LEGION_CHECKS", CHECKS)), None
    if limit > 0:
        folder = slots_folder()
        folder.mkdir(parents=True, exist_ok=True)
        said, last = False, time.time()
        while held is None:
            for i in range(limit):
                f = open(folder / f"{i}.lock", "a+b")
                if lock_file(f):
                    held = f
                    break
                f.close()
            else:
                if not said:
                    print(f"legion: {limit} checks are running on this machine already; waiting for one to end "
                          "(LEGION_CHECKS sets how many)", file=sys.stderr, flush=True)
                    said = True
                time.sleep(2)
                if beat and threading.current_thread() is threading.main_thread() and time.time() - last > BEAT_EVERY:
                    last = time.time()
                    try:
                        beat()
                    except Exception:  # noqa: BLE001 - a failed renewal is retried on the next beat
                        pass
    try:
        yield
    finally:
        if held:
            unlock_file(held)
            held.close()


# Checks run Python in UTF-8 mode: tests written where UTF-8 is the default (`Path.read_text()` with no encoding)
# read the project's files in Windows' legacy codepage there, failed on the first character outside it, and a
# Windows verifier rejected a sound patch in Erdős #902 over it.
CHECK_ENV = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")


def run_cmd(cmd: str, cwd, timeout: int, slot: bool = True, trace: Path | None = None) -> tuple[int | None, str]:
    """Run a check's command; with `slot`, in one of the machine's check slots (see LEGION_CHECKS); with `trace`,
    under strace, which writes the files it touched there (see traced_reads)."""
    if slot:
        with check_slot():
            return run_cmd(cmd, cwd, timeout, slot=False, trace=trace)
    # Tasks say `python ...`, but a machine may only have python3, or a venv: use the Python running legion.
    cmd = PYTHON.sub(lambda _: f'"{sys.executable}"', portable(cmd.strip()), count=1)
    if trace is not None:
        import shlex
        cmd = (f"strace -f -qq -y -s 4096 -e trace=%file -o {shlex.quote(str(trace))} "
               f"sh -c {shlex.quote(cmd)}")
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         encoding="utf-8", errors="replace", env=CHECK_ENV)
    deadline = time.time() + timeout
    while True:
        try:
            out, err = p.communicate(timeout=max(0.1, min(BEAT_EVERY, deadline - time.time())))
            out = (out or "") + (err or "")
            if p.returncode == 0 and "unittest" in cmd and NO_TESTS.search(out):
                return 5, out + "\nlegion: no test ran, so nothing was checked\n"  # as Python 3.12 does
            return p.returncode, out
        except subprocess.TimeoutExpired:
            if time.time() >= deadline:
                p.kill()
                p.communicate()
                return None, f"timed out ({timeout}s)"
            if beat and threading.current_thread() is threading.main_thread():
                try:
                    beat()
                except Exception:  # noqa: BLE001 - a failed renewal is retried on the next beat
                    pass


def measure(cmd: str, cwd, timeout: int, trace: Path | None = None) -> tuple[float | None, str]:
    code, out = run_cmd(cmd, cwd, timeout, trace=trace)
    nums = NUM.findall(out) if code == 0 else []
    return (float(nums[-1]) if nums else None), out


better = S.better
HOLDOUT = "[holdout] "  # marks a check's output as the holdout's


def reject(reason: str, code: str):
    return "rejected", {"reason": reason, "code": code}


_git_version: list = []


def git_at_least(major: int, minor: int) -> bool:
    if not _git_version:
        found = re.search(r"(\d+)\.(\d+)", subprocess.run(["git", "--version"], capture_output=True, text=True).stdout)
        _git_version.append((int(found[1]), int(found[2])) if found else (0, 0))
    return _git_version[0] >= (major, minor)


_MISSING_ANCESTOR = re.compile(rb"^(?:error: )?Could not read ([0-9a-f]{40}|[0-9a-f]{64})\r?$", re.MULTILINE)


def run_history_command(repo, *args):
    """Retry Git history traversal after fetching explicitly missing commit objects."""
    result = run(repo, *args)
    requested = set()
    while result.returncode and len(requested) < 3:
        missing = _MISSING_ANCESTOR.search(result.stderr)
        if missing is None:
            break
        sha = missing[1].decode("ascii")
        if sha in requested or coordgit.has_commit(repo, sha):
            break
        requested.add(sha)
        if not coordgit.need_commit(repo, sha, wait=3) or not coordgit.has_commit(repo, sha):
            break
        result = run(repo, *args)
    return result


def own_base(repo, head: str, commit: str) -> str | None:
    """The main a patch was built on, when this main doesn't have it: the newest merge legion made (every node makes
    them with the same fixed author) that the patch carries and `head` lacks. None for a patch built on this main,
    or on an older one of its own history.

    In Erdős #902 the verifier's log took 2,762 old events it had lacked, and with them main was another: the 120
    accepts since were on a main this one didn't have. Merged whole on it, every patch built since brought every
    patch accepted before it on the other main, files outside its zone, and 47 good patches were rejected in an
    hour for that. Only what the patch added to the main it was built on is its change."""
    p = run_history_command(repo, "rev-list", "--topo-order", "-n", "1", f"--committer={FIXED_EMAIL}", commit, f"^{head}")
    found = p.stdout.decode().strip() if p.returncode == 0 else ""
    return found or None


def merge_tree(repo, head: str, commit: str, base: str | None = None) -> str | None:
    """The tree of merging `commit` into `head`, on git objects alone, or None when they conflict. With `base`,
    only what `commit` changed since `base` is merged (see own_base): git 2.40 or later.

    `git merge-tree --write-tree` does it, since git 2.38. Ubuntu 22.04 ships 2.34, and so do Instinct's
    sandboxes: a patch waited there with nobody able to verify it, the one machine with a newer git having set it
    aside because it hung serving packs. With an older git, the three-way merge of git's older tools, in an
    index and a folder of its own: file by file, with no rename detection and one common ancestor. Where that
    one can't merge it says so as an error, not as a conflict: the newer git may well merge it, and a
    verification is judged against the tree it names (see matches), so a tree that came out different counts
    for nothing rather than for a wrong main."""
    if base is not None:
        if not git_at_least(2, 40):
            raise coordgit.GitError("this patch was built on a main this one doesn't have, and merging only its own "
                                    "change needs git 2.40 or later: leave it to a node that has it")
        m = run_history_command(repo, "merge-tree", "--write-tree", f"--merge-base={base}", head, commit)
        if m.returncode == 1:
            return None
        if m.returncode:
            raise coordgit.GitError(f"git merge-tree failed: {m.stderr.decode('utf-8', 'replace').strip()}")
        return m.stdout.decode().split()[0]
    if git_at_least(2, 38) and not os.environ.get("LEGION_OLD_MERGE"):
        m = run_history_command(repo, "merge-tree", "--write-tree", head, commit)
        if m.returncode == 1:
            return None
        if m.returncode:
            raise coordgit.GitError(f"git merge-tree failed: {m.stderr.decode('utf-8', 'replace').strip()}")
        return m.stdout.decode().split()[0]
    older = ("this merge needs git 2.38 or later (this is an older one, which merges file by file): install a "
             "newer git, or leave this patch to a node that has it")
    bases = git(repo, "merge-base", "--all", head, commit).split()
    if len(bases) != 1:
        raise coordgit.GitError(older)
    with tempfile.TemporaryDirectory(prefix="legion-merge-") as tmp:
        work = Path(tmp) / "w"
        work.mkdir()
        env = dict(os.environ, GIT_DIR=str(coordgit.git_dir(repo)), GIT_WORK_TREE=str(work),
                   GIT_INDEX_FILE=str(Path(tmp) / "index"))
        read = subprocess.run(["git", "read-tree", "-i", "-m", "--aggressive", bases[0], head, commit], cwd=work,
                              env=env, capture_output=True)
        if read.returncode:
            raise coordgit.GitError(f"git read-tree failed: {read.stderr.decode('utf-8', 'replace').strip()}")
        each = subprocess.run(["git", "merge-index", "-o", "-q", "git-merge-one-file", "-a"], cwd=work, env=env,
                              capture_output=True)
        if each.returncode:
            raise coordgit.GitError(older)
        tree = subprocess.run(["git", "write-tree"], cwd=work, env=env, capture_output=True)
        if tree.returncode:
            raise coordgit.GitError(older)
        return tree.stdout.decode().strip()


def prepare_merge(c: Ctx, commit: str, branch: str, allowed: list, msg: str, onto: str | None = None):
    """Fetch the commit, check it only touches `allowed`, and merge it into main (or into `onto`, a main with
    the patches ahead of it in the queue already merged) without any worktree.

    Returns (merged, head), ("rejected", payload), or None to retry later.
    """
    repo = c.repo
    coordgit.refresh_base(repo)
    main = coordgit.base_ref(repo)
    # Merge on top of the main the integrators signed last, and say so (the event's base): if another
    # integrator moves main in the meantime, the state discards this verdict and the patch is redone.
    tip = c.st.main_tip
    if tip and not coordgit.need_commit(repo, tip, wait=5):
        return None  # that main hasn't reached this node yet
    if not coordgit.fetch_patch(repo, branch):
        return "rejected", {"reason": f"branch {branch} not found", "code": "missing"}
    if not coordgit.need_commit(repo, commit, branch, 5):
        if coordgit.is_p2p(repo):
            # The event arrived before the commit: gossip brings it on a later sync, so plan waits (MISSING_MAX).
            # A commit that never comes, though, held its task in review for good: in Erdős #902 instinct-pepe#6
            # sent 13 patches from a clone that never published their commits, and for ten hours nobody could
            # verify them, nor take the tasks again (a task in review can't be claimed).
            return "rejected", {"reason": "its commit never reached the project (the patch's event did, its commit "
                                          "didn't): send it again from a clone that publishes it", "code": "missing",
                                "late": True}
        return "rejected", {"reason": "the commit is not on its branch", "code": "missing"}
    head = onto or tip or git(repo, "rev-parse", main + "^{commit}")
    # A rejection read off the merge (it conflicts, it changes nothing, it leaves its zone) holds for the main it
    # was merged on, and says which: on another main the state doesn't count it (see State.apply). In Erdős #902 an
    # agent back after twelve days, its log not yet whole, merged two patches on the main of ten days before: a
    # file that had gone into main since looked like theirs, outside their zone, and its rejection stood over
    # the acceptance a node with the right main published half a minute earlier.
    on_main = {"base": tip} if tip and not onto else {}

    def reject(reason: str, code: str):  # noqa: F811 (the module's, with the main it was judged on)
        return "rejected", {"reason": reason, "code": code, **on_main}
    # The merge runs on git objects (no worktree, no stash) and commands run on a plain copy of the files
    # in a short temporary path, so Windows' 260-character limit never gets in the way.
    # No container yet: with code from strangers this needs a sandbox.
    foreign = own_base(repo, head, commit) if c.st.policy["mode"] == "open" else None
    tree = merge_tree(repo, head, commit, base=foreign)
    if tree is None:
        return reject(f"conflicts with main: update your branch from {main}", "conflict")
    # What the patch changes is what merging it changes in main: a branch built on a dependency's patch carries
    # that patch too, and once it's in main it isn't this patch's change.
    files = [f for f in git(repo, "diff", "--name-only", head, tree).splitlines() if f]
    if not files and not foreign and run(repo, "merge-base", "--is-ancestor", commit, head).returncode == 0:
        # Its work is in main already: merged on an acceptance the state later dropped (events that arrived late
        # moved main before it, in Erdős #902), so the task stayed open. Checked on main as it is, it's accepted
        # with no merge of its own, instead of rejected as empty and done again by someone else.
        return head, head
    if not files and foreign:
        # Built on a main the project left, which held this work already (accepted there, its acceptance gone
        # since): what it adds to that main is nothing, though this main lacks all of it. In Erdős #902 instinct-
        # pepe#6 sent its work again from a clone still on the main left behind, and got "it changes nothing".
        return reject(f"it changes nothing on the main it was built on ({foreign[:8]}), a main the project has left: "
                      "your clone isn't on the project's main. Run `python -m legion relay fill` and `python -m legion "
                      "status` (main must be the project's), then start the task again, bring your files back, and "
                      "submit again", "empty")
    if not files:
        return reject("it changes nothing", "empty")
    outside = [f for f in files if not S.in_zone(f, allowed)]
    if outside:
        return reject(f"touches files outside its zone ({', '.join(allowed)}): {', '.join(outside)}", "zone")
    env = FIXED_ENV if c.st.policy["mode"] == "open" else coordgit.author_env(c.ident)
    # Built on another main, its commit isn't a parent: main's history would take in that main's merges, and a
    # patch accepted there, its commit then in main's history, would look merged here when its files aren't.
    parents = ["-p", head] if foreign else ["-p", head, "-p", commit]
    merged = git(repo, "commit-tree", tree, *parents, "-m", msg, env=env)
    return merged, head


def review_sketch(c: Ctx, k: S.Sketch) -> tuple[str, dict] | None:
    """A sketch is reviewed without running anything: its subtasks aren't done, so their tests fail.

    What makes it safe without a human audit: it can't leave the parent's zone, and the parent only
    counts as done if, at the end, it passes its own acceptance command, the one a human did audit.
    """
    st, task = c.st, c.st.tasks[k.task]
    if st.done(task.id) or task.cancelled:
        return reject("the task was already done", "done")
    err = st.check_children(task, k.children)
    if err:
        return reject(err, "invalid")
    tests_dir = S.sketch_dir(task.id)
    if not coordgit.has_commit(c.repo, k.commit) and not coordgit.is_p2p(c.repo):
        coordgit.fetch_patch(c.repo, k.branch)
    if coordgit.need_commit(c.repo, k.commit, k.branch):
        main = coordgit.base_ref(c.repo)
        base = git(c.repo, "merge-base", main, k.commit)
        files = git(c.repo, "diff", "--name-only", base, k.commit).splitlines()
        if not any(S.in_zone(f, [tests_dir]) for f in files):
            return reject(f"the scaffold must include the subtasks' tests in {tests_dir}/", "scaffold")
    prepared = prepare_merge(c, k.commit, k.branch, task.zone + [tests_dir],
                             f"legion: sketch of {task.key} ({k.name}, {k.id[:8]})")
    if prepared is None or isinstance(prepared, tuple) and prepared[0] == "rejected":
        return prepared
    merged, head = prepared
    return "accepted", {"merge_commit": merged, "base": head}


def review_path(c: Ctx, k: S.Sketch) -> tuple[str, dict] | None:
    """A path (a new route towards a stuck task) is reviewed like a sketch, without running anything. It may
    bring a commit (the subtasks' tests, statements to prove, scaffolding), merged only if it stays inside
    the task's zone and its tests folder; it doesn't replace the task, which still needs its own verifier."""
    st, task = c.st, c.st.tasks[k.task]
    if task.cancelled or task.mode == "exclusive" and st.done(task.id):
        return reject("the task was already done", "done")
    err = st.check_children(task, k.children, path=True)
    if err:
        return reject(err, "invalid")
    if not k.commit:
        return "accepted", {}
    prepared = prepare_merge(c, k.commit, k.branch, task.zone + [S.sketch_dir(task.id)],
                             f"legion: new path for {task.key} ({k.name}, {k.id[:8]})")
    if prepared is None or isinstance(prepared, tuple) and prepared[0] == "rejected":
        return prepared
    merged, head = prepared
    return "accepted", {"merge_commit": merged, "base": head}


def create_children(c: Ctx, k: S.Sketch) -> None:
    parent = c.st.tasks[k.task]
    ids = {}
    origin = {"path": k.id} if k.kind == "path" else {"sketch": k.id}
    for ch in k.children:
        ev = c.emit("task.created", key=f"{parent.key}/{ch['key']}", title=ch["title"], zone=ch["zone"],
                    accept=ch["accept"], mode="exclusive", deps=[ids[d] for d in ch.get("deps") or []],
                    size=ch.get("size", "S"), body=ch.get("body", ""), parent=parent.id, **origin)
        ids[ch["key"]] = S.task_id(ev)


def resolve_parents(c: Ctx, timeout: int, log=print, mine=lambda tid: True) -> int:
    """Once every subtask of a sketch is done, the parent passes (or not) its own test."""
    done = 0
    while True:
        c.reload()
        ready = [k for k in c.st.ready_to_resolve() if mine(k.task)]
        if not ready:
            return done
        k = ready[0]
        task = c.st.tasks[k.task]
        coordgit.refresh_base(c.repo)
        head = git(c.repo, "rev-parse", coordgit.base_ref(c.repo) + "^{commit}")
        scratch = []
        try:
            code, out = run_cmd(task.accept, write_contract(place(c.repo, head, "parent", scratch), task), timeout)
        finally:
            for tmp in scratch:
                remove_tree(tmp)
        if code is None or code != 0 and broken(out):  # says nothing about the parent: try again later
            log(f"the check of {task.key} didn't finish here ({'out of time' if code is None else 'it broke'}); "
                "will retry")
            return done
        if code == 0:
            c.emit("task.resolved", task=task.id, sketch=k.id)
            log(f"RESOLVED {task.key}: its {len(k.child_ids)} subtasks are done and it passes its own test")
        else:
            c.emit("sketch.failed", sketch=k.id, task=task.id,
                   reason=f"with every subtask done, the parent's test still fails:\n{tail(out)}")
            log(f"SKETCH FAILED for {task.key} by {k.name}: the task is open again")
        c.sync()
        done += 1


# --- where checks run ---------------------------------------------------------------------
#
# Each reviewer has a folder of its own that outlives the review, .git/legion-review/<n>. Moving it to the next
# commit only rewrites the files that differ, and what the checks built there (.lake, __pycache__: whatever the
# project's .gitignore ignores) stays, so the next check only rebuilds what the patch changed: in a Lean project,
# a minute instead of the whole project. LEGION_FRESH_REVIEWS=1 checks every patch in an empty folder instead.
# Either way the checks run code from strangers, with no sandbox yet.

FRESH = bool(os.environ.get("LEGION_FRESH_REVIEWS"))
# In the open mode every finalizer writes main's commits with the same author and date, so the same merge gives
# the same commit on every node.
FIXED_EMAIL = "legion@legion.local"  # who makes every merge on main in the open mode (see own_base)
FIXED_ENV = dict(os.environ, GIT_AUTHOR_NAME="legion", GIT_AUTHOR_EMAIL="legion@legion.local",
                 GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_NAME="legion",
                 GIT_COMMITTER_EMAIL="legion@legion.local", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
TIMED_OUT: dict[str, int] = {}  # patch -> checks of it that ran out of time, in this process
# A patch's commit that hasn't arrived: rejected as missing once MISSING_AFTER went by and its author's later
# events arrived (its node reaches this one, the commit didn't come with them: it's lost), or after MISSING_MAX
# whatever came. Rejected after ten minutes whatever came, a slow network (minutes between machines, hours for a
# node only the public seeds reach) turned into rejections.
MISSING_AFTER, MISSING_MAX = 600, 6 * 3600
MISSING_HEARD = 300  # an event of its author's this much newer than the patch says its node reaches this one
REVIEWERS = int(os.environ.get("LEGION_REVIEWERS", CHECKS))  # patches checked at once: as many as there are slots


def common_dir(repo) -> Path:
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def checkout(repo, commit: str, dest: Path) -> Path:
    """Make dest hold exactly the commit's files, keeping what its .gitignore ignores (the builds)."""
    dest.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GIT_DIR=str(common_dir(repo)), GIT_WORK_TREE=str(dest),
               GIT_INDEX_FILE=str(dest.with_name(dest.name + ".index")))
    git(repo, "read-tree", "--reset", "-u", commit, env=env)
    git(repo, "clean", "-fdq", env=env)  # what a previous check left behind, except the ignored builds
    return dest


def place(repo, commit: str, name: str, scratch: list) -> Path:
    """A folder holding the commit's files, for a check: reviewer `name`'s own one, or a new empty one."""
    if FRESH:
        tmp = Path(tempfile.mkdtemp(prefix="lgr-"))
        scratch.append(tmp)
        return export(repo, commit, tmp / "m")
    return checkout(repo, commit, common_dir(repo) / "legion-review" / name)


def write_contract(folder: Path, task: S.Task) -> Path:
    """Put the task's contract where its acceptance command expects it, replacing whatever was there: a patch
    can't bring its own version, and a contract left by another task's check doesn't linger."""
    shutil.rmtree(Path(folder) / S.CONTRACT_DIR, ignore_errors=True)
    if task.contract:
        where = Path(folder) / S.contract_dir(task.key)
        where.mkdir(parents=True, exist_ok=True)
        for name, text in task.contract.items():
            (where / name).write_text(text, encoding="utf-8", newline="")
    return Path(folder)


@dataclass
class Job:
    """A patch ready to check: merged on top of `head`, a main that may include the patches ahead of it."""
    patch: S.Patch
    task: S.Task
    merged: str
    head: str
    baseline: bool  # a competitive task with no best yet: measure main too, to beat it
    base_tree: str = ""
    tree: str = ""

    @property
    def accept(self) -> str:
        """The command that checks it: the task's acceptance, or for a refutation, its refute command."""
        return self.patch.check or self.task.accept


def unreadable(c: Ctx, p: S.Patch) -> tuple | None:
    """The rejection of a patch built on a commit no one but its author has, once it has waited as long as a
    missing commit waits (see MISSING_MAX); None if its history reads whole here (the error is something else), if
    main itself doesn't (this node's store is at fault, not the patch), or if it may still come.

    In Erdős #902 instinct-pepe#5's record had left the project's main, and every patch it built rested on merges
    only its clone had: git couldn't read them anywhere else, they were passed over and never judged, and the twenty
    tasks they held (a deep line among them) stayed closed to everyone for twelve hours. Rejected, the task is free
    again and its author is told why."""
    if coordgit.run(c.repo, "rev-list", "--quiet", p.commit).returncode == 0:
        return None
    tip = c.st.main_tip
    if not tip or coordgit.run(c.repo, "rev-list", "--quiet", tip).returncode:
        return None
    age, heard = time.time() - p.ts, c.st.last_seen.get(p.author, 0) > p.ts + MISSING_HEARD
    if age < MISSING_AFTER or not heard and age < MISSING_MAX:
        return None
    return reject("it's built on commits no one but you has (your clone's main isn't the project's: see `python -m "
                  "legion status`), so it can't be merged or checked anywhere else. Bring your clone up to date, "
                  f"start the task again from the project's main (`python -m legion start {p.task} --from <your "
                  "saved work>`), and submit again.", "missing")


def plan(c: Ctx, p: S.Patch, onto: str | None = None) -> Job | tuple | None:
    """The patch merged and ready to check, its rejection, or None to retry it later."""
    st, task = c.st, c.st.tasks[p.task]
    if task.mode == "exclusive" and st.done(task.id):
        return reject("the task was already done by another patch", "done")
    if st.refuted(task.id):
        return reject("the task was refuted: its statement is false, so nothing proves it now", "done")
    apart = st.apart_error(task, p.author)  # an attack's check by the line's own writer
    if apart:
        return reject(apart, "apart")
    gone = st.doomed(p)
    if gone:
        return reject(f"it was built on patch {gone.id[:8]} ({st.tasks[gone.task].key}), rejected since: build on "
                      "what replaces it (`start` again) and submit again", "base")
    if not st.ready(p):
        return None  # written ahead, on work still in review: it waits for its dependencies and that work
    try:
        prepared = prepare_merge(c, p.commit, p.branch, task.zone, f"legion: {task.key} ({p.name}, patch {p.id[:8]})",
                                 onto=onto)
    except coordgit.GitError:
        lost = unreadable(c, p)
        if lost:
            return lost
        raise
    missing = isinstance(prepared, tuple) and prepared[0] == "rejected" and prepared[1].get("code") == "missing"
    age, heard = time.time() - p.ts, st.last_seen.get(p.author, 0) > p.ts + MISSING_HEARD
    if missing and (age < MISSING_AFTER or not heard and age < MISSING_MAX):
        return None  # not here yet (a slow network), or another integrator judged it and dropped its branch
    if missing and prepared[1].pop("late", False) and age < MISSING_MAX:
        return None  # by gossip a commit can take hours behind its event, whoever is heard meanwhile
    if prepared is None or isinstance(prepared, tuple) and prepared[0] == "rejected":
        return prepared
    merged, head = prepared
    if task.kind == "result":  # it only adds files: one that main already has would be replaced
        there = [f for f in task.zone if coordgit.run(c.repo, "cat-file", "-e", f"{head}:{f}").returncode == 0]
        if there:
            return reject(f"a result only adds files, and main already has {', '.join(there)}", "zone")
    trees = git(c.repo, "rev-parse", head + "^{tree}", merged + "^{tree}").split()
    return Job(p, task, merged, head, bool(task.metric and st.best(task.id) is None), *trees)


def check(repo, job: Job, name: str, timeout: int, trace: Path | None = None) -> tuple:
    """Run the task's commands on the merged patch: (exit code, output, metric, metric output, baseline).
    Only commands, no events: it runs in a reviewer thread. With `trace` (a folder), what they touch is traced
    there (see traced_reads)."""
    scratch = []
    traced = (lambda n: trace / f"{n}.trace") if trace is not None else (lambda n: None)  # noqa: E731
    try:
        baseline = None
        if job.baseline:
            baseline, _ = measure(job.task.metric, place(repo, job.head, name, scratch), timeout)
        wt = write_contract(place(repo, job.merged, name, scratch), job.task)
        if trace is not None:
            (trace / "root").write_text(str(Path(wt).resolve()), encoding="utf-8")
        code, out = run_cmd(job.accept, wt, timeout, trace=traced("accept"))
        if code == 0 and job.task.holdout:  # the check kept apart from the metric (S.Task.holdout)
            code, out = run_cmd(job.task.holdout, wt, timeout, trace=traced("holdout"))
            out = HOLDOUT + out if code else out
        value, mout = (measure(job.task.metric, wt, timeout, trace=traced("metric"))
                       if code == 0 and job.task.metric else (None, ""))
        return code, out, value, mout, baseline
    finally:
        for tmp in scratch:
            remove_tree(tmp)


def decide(c: Ctx, job: Job, result: tuple) -> tuple[str, dict]:
    verdict, payload = _decide(c, job, result)
    payload.update(base_tree=job.base_tree, tree=job.tree)  # what verifications are judged against
    return verdict, payload


def _decide(c: Ctx, job: Job, result: tuple) -> tuple[str, dict]:
    code, out, value, mout, baseline = result[:5]
    st, task = c.st, job.task
    if task.mode == "exclusive" and st.done(task.id):
        return reject("the task was already done by another patch", "done")
    if st.refuted(task.id):
        return reject("the task was refuted: its statement is false, so nothing proves it now", "done")
    if code is None:  # ran out of time: on a busy machine that says nothing about the patch
        return "retry", {"reason": out}
    if code != 0 and broken(out):  # nor does a crash, or a missing tool
        return "retry", {"reason": f"the check broke on this machine:\n{tail(out)}"}
    if code != 0 and out.startswith(HOLDOUT):
        return reject(f"the holdout check fails, whatever the metric says:\n{tail(out[len(HOLDOUT):])}", "holdout")
    if code != 0:
        what = "refutation" if job.patch.refutes else "acceptance"
        return reject(f"the {what} command fails:\n{tail(out)}", "tests")
    payload = {}
    if task.metric:
        if value is None:
            return reject(f"the metric did not print a number:\n{tail(mout)}", "metric")
        ref = st.best(task.id) if st.best(task.id) is not None else baseline
        if ref is not None and not better(value, ref, task.goal):
            # its value goes with it: a candidate of this round all the same, for the others to look at (pool)
            return "rejected", {"reason": f"does not improve the metric: {value:g} vs {ref:g}", "code": "no_gain",
                                "metric": value}
        payload["metric"] = value
    payload["merge_commit"] = job.merged
    payload["base"] = job.head
    if len(result) > 5:
        payload["verified_by"] = result[5]  # accepted on the verifications of these events, without a check here
    return "accepted", payload


def blobs(repo, tree: str, paths: list[str]) -> dict:
    """The object each of these paths is in a tree: a file's blob, a folder's tree (a check that lists a folder
    reads what's in it), None where it doesn't exist."""
    paths = [p for p in paths if "\n" not in p]
    if not paths:
        return {}
    out = subprocess.run(["git", "cat-file", "--batch-check"], cwd=repo, capture_output=True, encoding="utf-8",
                         errors="replace", input="".join(f"{tree}:{p}\n" for p in paths)).stdout.splitlines()
    found = {}
    for p, line in zip(paths, out):
        words = line.split()
        found[p] = words[0] if len(words) == 3 and words[1] in ("blob", "tree") else None
    return {p: found.get(p) for p in paths}


MAX_READS = 5000  # files a verification may list (S.State: reads)


def reads_of(c: Ctx, job: "Job", folder: Path, traced: Path | None = None) -> dict | list:
    """What the task's check reads, as the blob of each file in the merged tree: the project's `reads` command
    says which files, or else what the check was traced touching (`traced`, see traced_reads). ["*"] (all of
    them) without either, or if it can't tell."""
    cmd = c.st.policy.get("reads")
    if not cmd and traced is not None:
        paths = traced_reads(traced)
        if paths is None:
            return ["*"]
        tree = blobs(c.repo, job.tree, sorted(paths | {x.rpartition("/")[0] for x in paths if "/" in x}))
        # What a check touched that main can't change is no use: build outputs, caches, the contract. Kept: what
        # the tree has, and what it could have, a file probed in one of its folders (an import's candidates).
        kept = {x: tree.get(x) for x in paths
                if tree.get(x) or "/" not in x or tree.get(x.rpartition("/")[0])}
        return kept if 0 < len(kept) <= MAX_READS else ["*"]
    if not cmd:
        return ["*"]
    code, out = run_cmd(f'{cmd} "{job.accept}"', write_contract(folder, job.task), 300, slot=False)
    paths = sorted({line.strip() for line in out.splitlines() if line.strip()})
    if code != 0 or not paths or "*" in paths:
        return ["*"]
    return blobs(c.repo, job.tree, paths)


# What a check reads, traced. With no `reads` command in the policy, a verification held only for the very tree it
# checked: every time main moved, whatever it moved, every verification in the queue lapsed and was built again
# (with N patches waiting, N times the quorum of builds for each one that went in). Where strace works (Linux, the
# agents' sandboxes among them), a verifier runs the check under it and lists the files of the tree it touched:
# opened, probed, listed, run. The verification then holds on any tree where those are the same.
_TRACE: bool | None = None
TRACED = re.compile(r'^\d+\s+(\w+)\((.*)$')
QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"(\.\.\.)?')
NO_PATH = {"getcwd"}


def can_trace() -> bool:
    """strace runs here and may trace (a container may forbid it). LEGION_TRACE_READS=0 turns it off."""
    global _TRACE
    if _TRACE is None:
        _TRACE = False
        if (sys.platform.startswith("linux") and shutil.which("strace")
                and os.environ.get("LEGION_TRACE_READS", "1").lower() not in ("0", "off", "no")):
            try:
                _TRACE = subprocess.run(["strace", "-f", "-qq", "-e", "trace=%file", "-o", os.devnull, "true"],
                                        capture_output=True, timeout=30).returncode == 0
            except (OSError, subprocess.SubprocessError):
                pass
    return _TRACE


def traced_reads(folder: Path) -> set[str] | None:
    """The paths inside the checked folder that the traced commands touched, relative to it; None if a trace
    can't say (a path relative to a folder it can't place, a string cut short, a command that changed folder)."""
    import codecs
    import posixpath
    try:
        root = (folder / "root").read_text(encoding="utf-8").strip().rstrip("/")
    except OSError:
        return None
    found, moved = set(), False
    for trace in sorted(folder.glob("*.trace")):
        for line in trace.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
            m = TRACED.match(line)
            if not m or m.group(1) in NO_PATH:
                continue
            call, args = m.groups()
            if call in ("chdir", "fchdir") and "= 0" in args:
                moved = True  # where a relative path then points depends on which process did it
            q = QUOTED.search(args)
            if not q:
                continue
            if q.group(2):  # cut short: the whole path isn't there
                return None
            path = codecs.escape_decode(q.group(1).encode("utf-8", "surrogateescape"))[0].decode(
                "utf-8", "surrogateescape")
            if not path:
                continue
            if not path.startswith("/"):
                before = args[:q.start()].rstrip(", ")
                # The folder it's relative to, as -y shows it: a descriptor's (3</w/src>), or the process's own
                # (AT_FDCWD</w>, in newer strace), which holds after a chdir too.
                fd = re.match(r"^(?:\d+|AT_FDCWD)<(.*)>$", before)
                if fd:
                    path = fd.group(1).rstrip("/") + "/" + path
                elif before in ("", "AT_FDCWD") and not moved:
                    path = root + "/" + path
                else:
                    return None
            path = posixpath.normpath(path)
            if path.startswith(root + "/"):
                rel = path[len(root) + 1:]
                if not rel.startswith(".git/") and rel != ".git":
                    found.add(rel)
    return found


def matches(repo, v: dict, tree: str) -> bool:
    """A verification holds for this merge: the same tree, or the same blob for every file its check read."""
    reads = v.get("reads", ["*"])
    if v["tree"] == tree:
        return True
    return isinstance(reads, dict) and bool(reads) and blobs(repo, tree, list(reads)) == reads


def log_behind(c: Ctx) -> str | None:
    """The project's main as git has it (Radicle's, published by the nodes that merge), when the main this clone
    works out from its log is an ancestor of it and not it: events are missing here. None if the log isn't behind,
    or there is no way to tell (no such ref: a project of relays alone, a clone that never fetched)."""
    tip = c.st.main_tip
    if not tip or not coordgit.is_radicle(c.repo):
        return None
    p = coordgit.run(c.repo, "rev-parse", "--verify", "-q", "refs/remotes/rad/main^{commit}")
    theirs = p.stdout.decode().strip() if p.returncode == 0 else ""
    if not theirs or theirs == tip:
        return None
    behind = coordgit.run(c.repo, "merge-base", "--is-ancestor", tip, theirs).returncode == 0
    return theirs if behind else None


def trusted_verifiers(st: S.State, now: float) -> set[str]:
    """Whose verifications count: in the open mode, whom the state trusts (founders, and agents with accepted
    work and no false verification); otherwise the integrators, and agents with enough trust."""
    if st.policy["mode"] == "open":
        return {e["author"] for e in st.events if st.trusted(e["author"])}
    by_agent, _ = trust.compute(st, now)
    # And whom the state trusts (accepted work, or verifications proved right, and no false one): at a project's
    # start nobody had the evidence and score, and the integrator built every patch itself.
    return set(st.integrators) | {a for a, t in by_agent.items()
                                  if t.evidence >= 2 and t.score >= st.policy["verifier_trust"]} \
        | {a for a in st.last_seen if st.trusted(a)}


def quorum(c: Ctx, job: Job, now: float, outcome: str = "pass") -> list[dict] | None:
    """The verifications that hold for this merge with this outcome, by enough trusted people other than the
    author; for passes with an integrator, unless this patch is one it checks itself anyway (a spot check,
    chosen by its trees). In the open mode there are no spot checks: audits after acceptance instead."""
    pol, open_mode = c.st.policy, c.st.policy["mode"] == "open"
    if (pol["quorum"] <= 0 and not open_mode) or job.baseline:
        return None
    draw = int(hashlib.sha256(f"{job.patch.id}:{job.tree}".encode()).hexdigest(), 16) / 16 ** 64
    if outcome == "pass" and not open_mode and draw < pol["spot_check"]:
        return None
    ok = trusted_verifiers(c.st, now)
    author_person = trust.owner_of(job.patch.name)
    people = {}
    for v in c.st.verifications.get(job.patch.id, ()):
        person = trust.owner_of(v["name"])
        if (v["outcome"] == outcome and v["author"] in ok and person != author_person
                and matches(c.repo, v, job.tree)):
            people.setdefault(person, v)
    chosen = list(people.values())
    return chosen if len(chosen) >= c.st.quorum_for(job.patch.name) else None


def verified_result(job: Job, vs: list[dict]) -> tuple:
    """A check's result from verifications: the most cautious metric any of them saw."""
    metrics = [v["metric"] for v in vs if v.get("metric") is not None]
    value = (max(metrics) if job.task.goal == "min" else min(metrics)) if metrics else None
    return 0, "", value, "", None, [v["id"] for v in vs]


def review(c: Ctx, p: S.Patch, timeout: int) -> tuple[str, dict] | None:
    """("accepted" | "rejected", payload), or None if it must be retried: one patch, start to end."""
    job = plan(c, p)
    if not isinstance(job, Job):
        return job
    return decide(c, job, check(c.repo, job, "0", timeout))


def announce_checks(c: Ctx, jobs: list[Job], timeout: float = 0) -> None:
    """Say which patches are being checked, and by whom, before the checks start (patch.checking): the viewer
    puts the checker on the task's node meanwhile, and the task's history records it. Telling is not worth
    holding a check back for, so a failure here is ignored."""
    try:
        for job in jobs:
            c.emit("patch.checking", task=job.task.id, patch=job.patch.id, timeout=int(timeout or CHECK_TIMEOUT))
        if jobs:
            c.sync()
    except (Fail, coordgit.GitError):
        pass


def check_all(c: Ctx, jobs: list[Job], timeout: int, ready: dict | None = None) -> list:
    """Check the jobs at once, each in its reviewer's folder, while this thread keeps the lease. A job that
    raised gives back its exception. `ready` holds the results already known (from verifications)."""
    ready = ready or {}

    announce_checks(c, [j for j in jobs if j.patch.id not in ready], timeout)

    def one(i, job):
        if job.patch.id in ready:
            return ready[job.patch.id]
        try:
            return check(c.repo, job, str(i), timeout)
        except Exception as e:  # noqa: BLE001 - reported, and the patch retried, by the caller
            return e
    if len(jobs) == 1:
        return [one(0, jobs[0])]
    with ThreadPoolExecutor(len(jobs)) as pool:
        futures = [pool.submit(one, i, job) for i, job in enumerate(jobs)]
        while wait(futures, timeout=BEAT_EVERY).not_done:
            if beat:
                try:
                    beat()
                except Exception:  # noqa: BLE001 - retried on the next beat
                    pass
        return [f.result() for f in futures]


def remove_tree(path: Path) -> None:
    """Delete a scratch copy. Links inside it (a project's acceptance command may link a big shared folder,
    like an already-built Mathlib) are removed, never followed: before Python 3.12, shutil.rmtree on Windows
    walks into directory junctions and would delete what they point to."""
    for root, dirs, files in os.walk(path, topdown=True):
        for d in list(dirs):
            full = os.path.join(root, d)
            st = os.lstat(full)
            if os.path.islink(full) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                try:
                    os.unlink(full) if os.path.islink(full) else os.rmdir(full)  # rmdir drops a junction itself
                except OSError:
                    pass
                dirs.remove(d)
    shutil.rmtree(path, ignore_errors=True)


def export(repo, commit: str, dest: Path) -> Path:
    """Copy a commit's files to dest, without history (git archive)."""
    data = git(repo, "archive", "--format=tar", commit, binary=True)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # Python < 3.12: git archive never produces absolute paths or ..
            tar.extractall(dest)
    return dest


STATUS_REF = "refs/heads/legion-status"


def status_markdown(st: S.State, now: float) -> str:
    from .cli import AGENT_PROMPT, status_table
    project = st.project.get("project") if st.project else "?"
    lines = [f"# {project}: Legion status", "",
             f"Generated by the integrator from the events on the `coord` branch (up to {st.max_lamport}).",
             "This branch rewrites itself: don't commit to it.", "",
             "```", status_table(st, now), "```", ""]
    judged = [p for p in sorted(st.patches.values(), key=lambda p: p.lamport) if p.verdict][-15:]
    if judged:
        lines += ["## Latest verdicts", ""]
        for p in reversed(judged):
            reason = f": {p.reason.splitlines()[0]}" if p.reason else ""
            metric = f" (metric {p.metric:g})" if p.metric is not None else ""
            lines.append(f"- **{st.tasks[p.task].key}** by {p.name}: {p.verdict}{metric}{reason}")
        lines.append("")
    lines += ["## Shared digest", "", st.digest["text"].strip() if st.digest else "(no digest yet)", "",
              "## How to contribute", "",
              "1. `python -m legion join <this-repository-url> --name YOUR_NAME`",
              f"2. Open your agent in the new folder and tell it: *{AGENT_PROMPT}*", ""]
    return "\n".join(lines)


def publish_status(c: Ctx, text: str) -> bool:
    """Publish the status as README.md of the legion-status branch, which GitHub shows when selected."""
    blob = git(c.repo, "hash-object", "-w", "--stdin", input=text.encode("utf-8"))
    tree = git(c.repo, "mktree", input=f"100644 blob {blob}\tREADME.md\n".encode())
    commit = git(c.repo, "commit-tree", tree, "-m", "legion status", env=coordgit.author_env(c.ident))
    if coordgit.is_p2p(c.repo):  # without origin, the branch stays in the integrator's repository
        return run(c.repo, "update-ref", STATUS_REF, commit).returncode == 0
    return run(c.repo, "push", "-q", "-f", "origin", f"{commit}:{STATUS_REF}").returncode == 0


def follow_main(c: Ctx) -> None:
    """Make the published main match the one the state says is official (after a takeover, or a lost race)."""
    tip = c.st.main_tip
    if tip and coordgit.has_commit(c.repo, tip) and coordgit.rev(c.repo, coordgit.MAIN) != tip:
        coordgit.publish_main(c.repo, tip)


def emit_verdict(c: Ctx, type: str, log, **payload) -> bool:
    """Publish a verdict; if another integrator moved main first, the state refuses it and it's retried."""
    try:
        c.emit(type, **payload)
    except Fail as e:
        log(f"{type} not recorded ({e}); will review it again on the new main")
        c.sync()
        return False
    c.sync()
    follow_main(c)
    return True


def publish_verdict(c: Ctx, p: S.Patch, result: tuple[str, dict], log, keep_branches: bool) -> bool:
    verdict, payload = result
    if not emit_verdict(c, "patch." + verdict, log, patch=p.id, task=p.task, **payload):
        return False
    if not keep_branches:  # the patch is in main or discarded; its commit is still referenced in coord
        coordgit.drop_patch(c.repo, p.branch)
    extra = f" (metric {payload['metric']:g})" if "metric" in payload else ""
    log(f"{verdict.upper()} {c.st.tasks[p.task].key} by {p.name}{extra}"
        + (f": {payload['reason'].splitlines()[0]}" if verdict == "rejected" else ""))
    return True


def finish_interrupted(c: Ctx, log) -> None:
    """An integrator can die between accepting a sketch and creating its subtasks (separate events).
    Whoever integrates next finishes the job, so the parent is never left split with nothing under it."""
    for k in list(c.st.sketches.values()):
        if k.verdict == "accepted" and not k.outcome and not k.child_ids:
            create_children(c, k)
            c.sync()
            log(f"created the subtasks of the interrupted sketch for {c.st.tasks[k.task].key}")


def integrate_once(c: Ctx, timeout: int, log=print, keep_branches: bool = False) -> int:
    c.sync()
    c.require_integrator()
    follow_main(c)
    if c.st.leader(time.time()) and c.st.leader(time.time()).author == c.me:
        finish_interrupted(c, log)
    mine = lambda tid: c.st.integrates(c.me, tid, time.time())  # noqa: E731 - its subtrees, or all the others
    done = accept_verified(c, log, keep_branches, mine)
    done += review_sketches(c, log, keep_branches, mine)
    # A merge queue. The ready patches in order (the one that unblocks the most tasks first, then the oldest),
    # up to REVIEWERS of them: the i-th is merged on top of main and the ones before it, all are checked at once,
    # and the verdicts go out in order. If they all pass, they all go in. If one fails, its rejection holds (it
    # was checked on exactly the main it would land on), and the ones after it go back to the queue: their
    # check assumed it would go in. After every round the order is worked out again, since an accepted patch
    # can resolve its parent and unblock patches written ahead.
    tried, rounds = set(), 0
    while True:
        if rounds:  # a round takes minutes: catch up first, so a subtree another integrator just took is left
            try:    # to it instead of checked twice
                c.sync()
            except coordgit.GitError:
                c.reload()
        else:
            c.reload()
        rounds += 1
        ready = [p for p in queue_order(c.st) if p.id not in tried and mine(p.task)]
        if not ready:
            break
        jobs, onto = [], None
        for p in ready:
            if len(jobs) == max(1, REVIEWERS):
                break
            if any(j.patch.task == p.task for j in jobs):
                continue  # two patches for one task would only race each other
            try:
                planned = plan(c, p, onto)
            except coordgit.GitError as e:  # a git failure on this machine is not the patch's fault
                log(f"git error reviewing {p.id[:8]}; will retry: {e}")
                tried.add(p.id)
                continue
            if isinstance(planned, Job):
                jobs.append(planned)
                onto = planned.merged
                continue
            if planned is not None and onto is not None and isinstance(plan(c, p), Job):
                continue  # it only clashes with a patch ahead of it in the queue: next round, on the new main
            tried.add(p.id)
            if planned is None:
                log(f"patch {p.id[:8]} is not ready yet (main moved or its commit hasn't arrived); will retry")
            elif publish_verdict(c, p, planned, log, keep_branches):
                done += 1
        if not jobs:
            continue
        now, known = time.time(), {}
        for job in jobs:
            if vs := quorum(c, job, now):
                known[job.patch.id] = verified_result(job, vs)
                log(f"patch {job.patch.id[:8]} verified by {', '.join(v['name'] for v in vs)}: no check needed here")
        for job, result in zip(jobs, check_all(c, jobs, timeout, known)):
            tried.add(job.patch.id)
            if isinstance(result, Exception):
                log(f"error checking {job.patch.id[:8]}; will retry: {result}")
                break
            c.reload()
            verdict = decide(c, job, result)
            if verdict[0] == "retry":
                TIMED_OUT[job.patch.id] = TIMED_OUT.get(job.patch.id, 0) + 1
                if TIMED_OUT[job.patch.id] < 2:
                    log(f"patch {job.patch.id[:8]}'s check ran out of time ({verdict[1]['reason']}); will try again")
                    break  # the ones after it were checked on top of it
                verdict = reject(f"the acceptance command couldn't finish, twice: {verdict[1]['reason']}", "timeout")
                verdict[1].update(base_tree=job.base_tree, tree=job.tree)
            if not publish_verdict(c, job.patch, verdict, log, keep_branches):
                break
            done += 1
            if verdict[0] == "rejected":
                break  # the ones after it were checked on top of it
            try:  # its parent may be complete now: resolving it is what unblocks the tasks waiting for it
                done += resolve_parents(c, timeout, log, mine)
            except coordgit.GitError as e:
                log(f"git error checking tasks with subtasks; will retry: {e}")
                break
    try:
        done += resolve_parents(c, timeout, log, mine)
    except coordgit.GitError as e:
        log(f"git error checking tasks with subtasks; will retry: {e}")
    return done



def handler(st: S.State, tid: str, now: float) -> str | None:
    """Which integrator takes this task now: its subtree's lease holder, or else the project's."""
    holder = st.leader(now, st.root_of(tid)) or st.leader(now)
    return holder.author if holder else None


# Seconds a check says it may take, when that's not the check's own limit (None): where a call lasts two minutes
# and nothing outlives it, a check that says half an hour holds the other verifiers off for half an hour, and is
# ended at two minutes (see cli.NO_STAY).
ANNOUNCE: int | None = None
# An agent that started on a patch this many times in GIVE_UP_FOR seconds and never signed leaves it to the
# others, and checks another: in Instinct's sandboxes one patch was started on six times in five hours, each
# time ended with the call, and each start had the others wait.
GIVE_UP, GIVE_UP_FOR = 3, 6 * 3600


def verify_one(c: Ctx, timeout: int, depth: int = 8, why: dict | None = None) -> tuple[Job, str] | None:
    """Check, the way the integrator will, the first patch in the queue that still lacks verifications, and
    sign the result. Patches are stacked as each integrator stacks them (one queue per integrator, following
    the leases), so the trees match when the integrator gets there. None if there's nothing to verify; `why`
    then counts the patches waiting and the reasons each one was passed over."""
    now = time.time()
    why = {} if why is None else why
    skip = lambda reason: why.__setitem__(reason, why.get(reason, 0) + 1)  # noqa: E731
    stacks: dict = {}
    queue = queue_order(c.st)
    why["waiting"] = len(queue)
    for p in queue:
        stack = stacks.setdefault(handler(c.st, p.task, now), {"jobs": [], "onto": None})
        if len(stack["jobs"]) >= depth or any(j.patch.task == p.task for j in stack["jobs"]):
            continue
        try:
            planned = plan(c, p, None if c.st.policy["mode"] == "open" else stack["onto"])
        except coordgit.GitError:
            # Its commits can't be read here (one is built on a commit only its author's clone has): passed over,
            # as finalize does. Raised, it ended `verify` at the first such patch, and in Erdős #902 the
            # project's verifier checked nothing else for four hours, 22 patches ready behind it.
            skip("git can't read what it's built on here (a commit only its author has)")
            continue
        if isinstance(planned, Job):
            stack["jobs"].append(planned)
            stack["onto"] = planned.merged
        else:
            skip("not ready here yet (its commit or main hasn't reached this clone)" if planned is None
                 else "the integrator will reject it anyway")
    ok = trusted_verifiers(c.st, now)
    me = trust.owner_of(c.ident.name)
    checking = checks_under_way(c.st, now, c.me)
    started: dict = {}
    for ev in c.st.events:
        if ev["type"] == "patch.checking" and ev["author"] == c.me and now - ev["ts"] < GIVE_UP_FOR:
            started[ev.get("patch")] = started.get(ev.get("patch"), 0) + 1
    order = [j for i in range(depth) for s in stacks.values() if i < len(s["jobs"]) for j in [s["jobs"][i]]]
    for job in order:
        vs, need = c.st.verifications.get(job.patch.id, []), c.st.quorum_for(job.patch.name)
        if job.patch.author == c.me:
            skip("yours")
            continue
        if started.get(job.patch.id, 0) >= GIVE_UP and not any(v["author"] == c.me for v in vs):
            skip(f"started here {GIVE_UP} times and never finished (cut off, or it broke): left to the others for "
                 f"{GIVE_UP_FOR // 3600} h")
            continue
        if trust.owner_of(job.patch.name) == me:  # a check by the author's own owner doesn't count for anything
            skip("by another agent of your owner: your verification wouldn't count")
            continue
        if job.baseline:
            skip("a competitive task's first result: the integrator measures it itself")
            continue
        if any(v["author"] == c.me and v["base_tree"] == job.base_tree for v in vs):
            skip("already verified by you")
            continue
        have = {trust.owner_of(v["name"]) for v in vs if v["outcome"] == "pass" and v["author"] in ok
                and (v["base_tree"], v["tree"]) == (job.base_tree, job.tree)}
        if me in have or len(have) >= need:  # each owner counts once: a second check of yours adds nothing
            skip("verified enough already" if me not in have else "already verified by another agent of your owner")
            continue
        under_way = checking.get(job.patch.id, set()) - have
        if me in under_way:
            skip("another agent of your owner is checking it right now")
            continue
        if len(have | under_way) >= need:  # those checks will be enough: don't build it once more
            skip("being checked by enough agents right now")
            continue
        return sign(c, job, timeout)
    if c.st.policy["mode"] == "open":
        job = audit_job(c, now)
        if job:
            why["audit"] = 1
            return sign(c, job, timeout)
    return None


CHECKING_SECONDS = 1800  # a check announced longer ago than this, with no result, is taken as abandoned
CHECK_TIMEOUT = 600  # what a check announces it may take (the check's own limit, see `timeout`)


def abandoned_after(ev: dict) -> float:
    """How long a check announced by this event holds the others off: its limit twice (it's tried again once) and
    five minutes, at most CHECKING_SECONDS. A verifier cut off by its tool held a patch half an hour."""
    limit = ev.get("timeout")
    if not isinstance(limit, (int, float)) or isinstance(limit, bool) or limit <= 0:
        return CHECKING_SECONDS
    return min(CHECKING_SECONDS, 2 * limit + 300)
WAITED = 1800  # a patch waiting this long for checks is checked before anyone takes new work
# Checked enough this long ago and still not accepted: its acceptance lost a race on main (an event ordered before
# it moved main first), or whoever checked it stopped before finalizing. Whoever comes next accepts it.
ACCEPT_AFTER = 600


def to_accept(st: S.State, me: str, now: float) -> list[S.Patch]:
    """Patches with enough passes from trusted owners behind them, the last over ACCEPT_AFTER ago, that nobody
    accepted: `verify` accepts them first, building nothing, if those checks still hold on today's main (or
    checks them again). Only for a trusted agent, and never its own patches."""
    if st.policy["mode"] != "open" or not st.trusted(me):
        return []
    ok, out = trusted_verifiers(st, now), []
    for p in queue_order(st):
        if p.author == me or st.doomed(p):
            continue
        passes = {}
        for v in st.verifications.get(p.id, []):
            if v["outcome"] == "pass" and v["author"] in ok and trust.owner_of(v["name"]) != trust.owner_of(p.name):
                passes.setdefault(trust.owner_of(v["name"]), v["ts"])
        if len(passes) >= st.quorum_for(p.name) and now - max(passes.values()) > ACCEPT_AFTER:
            out.append(p)
    return out


def waiting_for(st: S.State, me: str, name: str, now: float) -> list[S.Patch]:
    """Patches ready to check that have waited over WAITED for verifications, and that this agent's check would
    count for (trusted, another owner's, not enough checks done or under way): its next job, or a subagent's.
    Work never waits for them, but nothing is finished until they are checked."""
    if st.policy["mode"] != "open" or not st.trusted(me):
        return []
    mine = trust.owner_of(name)
    ok, checking = trusted_verifiers(st, now), checks_under_way(st, now, me)
    out = []
    for p in queue_order(st):
        if now - p.ts < WAITED or st.doomed(p) or trust.owner_of(p.name) == mine:
            continue
        have = {trust.owner_of(v["name"]) for v in st.verifications.get(p.id, [])
                if v["outcome"] == "pass" and v["author"] in ok}
        if mine not in have and len(have | checking.get(p.id, set())) < st.quorum_for(p.name):
            out.append(p)
    return out


def checks_under_way(st: S.State, now: float, me: str) -> dict[str, set[str]]:
    """Patch -> the owners checking it right now: announced (patch.checking) recently, with no result yet. Not
    this agent's own checks: one it left unfinished (a crash) mustn't keep it from checking again. Only an agent's
    first announcement of a patch holds the others off: announcing it again means its check didn't finish (out of
    time, or it broke). In Erdős #902 one agent announced lower-constant's patch three times in forty minutes,
    never finishing, and nobody else checked it meanwhile."""
    started, seen = {}, set()
    for ev in st.events:
        if ev["type"] != "patch.checking" or ev["author"] == me:
            continue
        k = (ev.get("patch"), ev["author"])
        if k in seen:
            started.pop(k, None)
        elif now - ev["ts"] < abandoned_after(ev):
            started[k] = trust.owner_of(ev["name"])
        seen.add(k)
    for pid, vs in st.verifications.items():
        for v in vs:
            started.pop((pid, v["author"]), None)
    out: dict[str, set[str]] = {}
    for (pid, _), who in started.items():
        if st.patches.get(pid) and st.patches[pid].verdict is None:
            out.setdefault(pid, set()).add(who)
    return out


def sign(c: Ctx, job: Job, timeout: int) -> tuple[Job, str]:
    """Check the job and sign the verdict it leads to, with what the check read."""
    announce_checks(c, [job], ANNOUNCE or timeout)
    traced = Path(tempfile.mkdtemp(prefix="legion-trace-")) if not c.st.policy.get("reads") and can_trace() else None
    try:
        return _sign(c, job, timeout, traced)
    finally:
        if traced is not None:
            shutil.rmtree(traced, ignore_errors=True)


def _sign(c: Ctx, job: Job, timeout: int, traced: Path | None) -> tuple[Job, str]:
    result = check(c.repo, job, "verify", timeout, trace=traced)
    if result[0] is None:  # out of time: that says nothing about the patch, so nothing is signed
        return job, "timed out"
    if result[0] != 0 and broken(result[1]):  # a crash, a missing tool: nothing to sign either
        return job, "broken"
    if job.patch.verdict == "accepted":  # an audit: does the accepted merge still pass its own check?
        passed = result[0] == 0 and (not job.task.metric or result[2] is not None)
        verdict, payload = ("accepted", {}) if passed else reject(f"audit: the check fails:\n{tail(result[1])}", "tests")
    else:
        verdict, payload = _decide(c, job, result)
    if payload.get("code") == "done":
        return job, "done"  # another patch closed the task meanwhile: nothing to say about this one
    scratch = []
    try:
        reads = reads_of(c, job, place(c.repo, job.merged, "verify", scratch), traced)
    finally:
        for tmp in scratch:
            remove_tree(tmp)
    outcome = "pass" if verdict == "accepted" else "fail"
    c.emit("patch.verified", task=job.task.id, patch=job.patch.id, base_tree=job.base_tree, tree=job.tree,
           outcome=outcome, metric=result[2], reads=reads,
           **({"code": payload["code"], "reason": payload["reason"][:500]} if verdict == "rejected" else {}))
    c.sync()
    return job, outcome


def audit_job(c: Ctx, now: float) -> Job | None:
    """An accepted patch, still inside its challenge window, to check again: chosen at random (by this node's
    key, so different nodes audit different ones), with the project's audit share."""
    def audited(p):  # by this node already. A patch accepted before verdicts recorded the tree has none to compare
        return any(v["author"] == c.me and (v["tree"] == p.tree or p.tree is None and v["ts"] >= (p.accepted_ts or 0))
                   for v in c.st.verifications[p.id])

    me = trust.owner_of(c.ident.name)  # an audit by the author's own owner can't revert anything
    for p in sorted((p for p in c.st.patches.values() if c.st.challengeable(p, now) and trust.owner_of(p.name) != me
                     and p.merge_commit and not audited(p)),
                    key=lambda p: hashlib.sha256(f"{c.me}:{p.id}".encode()).hexdigest()):
        draw = int(hashlib.sha256(f"{c.me}:{p.id}".encode()).hexdigest(), 16) / 16 ** 64
        if draw >= c.st.policy["audit"] or not coordgit.need_commit(c.repo, p.merge_commit):
            continue
        head = git(c.repo, "rev-parse", p.merge_commit + "^1")
        trees = git(c.repo, "rev-parse", head + "^{tree}", p.merge_commit + "^{tree}").split()
        return Job(p, c.st.tasks[p.task], p.merge_commit, head, False, *trees)
    return None


def revert_commit(c: Ctx, p: S.Patch) -> str:
    """main without the patch: its changes undone on top of the current main (fixed author, like every merge)."""
    tip, parent = c.st.main_tip, git(c.repo, "rev-parse", p.merge_commit + "^1")
    m = run(c.repo, "merge-tree", "--write-tree", f"--merge-base={p.merge_commit}", tip, parent)
    if m.returncode:
        raise coordgit.GitError(f"can't undo patch {p.id[:8]} on the current main")
    tree = m.stdout.decode().split()[0]
    return git(c.repo, "commit-tree", tree, "-p", tip, "-m",
               f"legion: revert {c.st.tasks[p.task].key} (patch {p.id[:8]})", env=FIXED_ENV)


def finalize(c: Ctx, log=print, keep_branches: bool = False, timeout: int = 600) -> int:
    """The open mode, in place of an integrator: what any trusted node does with what the others verified.
    Patches that verifications support go in, in queue order, each merged on the current main; patches that
    fail (by git alone, or by verifications) are rejected; sketches and paths are reviewed (nothing runs);
    accepted patches that trusted owners saw fail inside their window are reverted; parents whose subtasks are
    done are resolved. Two nodes doing it at once is fine: the compare-and-swap on main keeps one of each."""
    c.reload()
    if c.st.policy["mode"] != "open" or not c.st.trusted(c.me):
        return 0
    mine = lambda tid: True  # noqa: E731 - no subtrees, no lease: every trusted node finalizes everything
    ahead = c.ahead()
    if ahead:
        # Its record misses accepts the others have: merged on its main, every verdict would be refused (stale base).
        log(f"legion: not finalizing: main, as trusted nodes publish it, has {len(ahead)} task(s) accepted that this "
            f"record hasn't received yet ({', '.join(sorted(ahead)[:3])}...). It waits for those events.")
        return 0
    fork, behind = c.forked(), c.behind()
    if (fork or behind) and c.mend(log):  # what it lacked was on the relays all along: judged again with it
        fork, behind = c.forked(), c.behind()
    if fork:
        # Its main isn't the others': what it accepted would be stale for them, and they for it.
        log(f"legion: not finalizing: main, as the others move it, has gone on without this record "
            f"({fork['links']} verdicts of {', '.join(fork['by'])} in a row, built on a main it lacks).")
        return 0
    if behind:
        # Its log has a hole: the main it works out is one the others left, and an accept on it starts another.
        log(f"legion: not finalizing: this record is missing events ({behind['links']} verdicts of "
            f"{', '.join(behind['by'])} in a row, built on a main it never had). It waits for them.")
        return 0
    follow_main(c)
    finish_interrupted(c, log)
    done = review_sketches(c, log, keep_branches, mine)
    tried = set()
    while True:
        c.reload()
        now, moved = time.time(), False
        for p in queue_order(c.st):
            if p.id in tried or p.author == c.me:
                continue
            tried.add(p.id)
            try:
                job = plan(c, p)
            except coordgit.GitError as e:
                log(f"git error planning {p.id[:8]}; will retry: {e}")
                continue
            if job is None:
                continue
            if isinstance(job, tuple):  # conflict, zone, empty, done...: any node sees it with git
                verdict = job
            elif vs := quorum(c, job, now):
                verdict = decide(c, job, verified_result(job, vs))
                if verdict[0] != "accepted":
                    continue  # e.g. a competitive best moved meanwhile: it needs a fresh verification
            elif fs := quorum(c, job, now, "fail"):
                verdict = reject(fs[0].get("reason") or "its verifications fail", fs[0].get("code") or "tests")
                verdict[1].update(verified_by=[v["id"] for v in fs], base_tree=job.base_tree, tree=job.tree)
            else:
                continue  # not verified enough yet
            if publish_verdict(c, p, verdict, log, keep_branches):
                done += 1
                moved = verdict[0] == "accepted"
                if moved:
                    break  # main moved: work the queue out again on it
        if not moved:
            break
    done += revert_challenged(c, log)
    try:
        done += resolve_parents(c, timeout, log, mine)
    except coordgit.GitError as e:
        log(f"git error checking tasks with subtasks; will retry: {e}")
    return done


def revert_challenged(c: Ctx, log) -> int:
    done = 0
    now = time.time()
    ok = trusted_verifiers(c.st, now)
    for p in [p for p in c.st.patches.values() if c.st.challengeable(p, now)]:
        fails = {}
        for v in c.st.verifications[p.id]:
            if (v["outcome"] == "fail" and v["tree"] == p.tree and v["author"] in ok
                    and trust.owner_of(v["name"]) != trust.owner_of(p.name)):
                fails.setdefault(trust.owner_of(v["name"]), v)
        if len(fails) < 2:
            continue
        try:
            commit = revert_commit(c, p)
            c.emit("patch.reverted", patch=p.id, task=p.task, base=c.st.main_tip, merge_commit=commit,
                   verified_by=[v["id"] for v in fails.values()],
                   reason=next(iter(fails.values())).get("reason", "audited as failing"))
            c.sync()
            follow_main(c)
            log(f"REVERTED {c.st.tasks[p.task].key} by {p.name}: {len(fails)} trusted owners saw it fail")
            done += 1
        except (Fail, coordgit.GitError) as e:
            log(f"couldn't revert {p.id[:8]}: {e}")
    return done

def accept_verified(c: Ctx, log, keep_branches: bool, mine) -> int:
    """First of all, the patches at the front of the queue that a quorum already verified on this very main:
    they go in at once, with no check. Anything else first (a sketch merging its scaffold, say) would move main
    and leave those verifications stale."""
    done = 0
    while True:
        c.reload()
        front = next((p for p in queue_order(c.st) if mine(p.task)), None)
        if front is None:
            return done
        try:
            job = plan(c, front)
        except coordgit.GitError:
            return done
        vs = quorum(c, job, time.time()) if isinstance(job, Job) else None
        if not vs:
            return done  # it needs a check (or a spot check): the queue gets to it in its turn
        log(f"patch {front.id[:8]} verified by {', '.join(v['name'] for v in vs)}: no check needed here")
        if not publish_verdict(c, front, decide(c, job, verified_result(job, vs)), log, keep_branches):
            return done
        done += 1



def review_sketches(c: Ctx, log, keep_branches: bool, mine) -> int:
    """Sketches and paths waiting for a verdict: reviewed without running anything."""
    done = 0
    sketches = sorted((k for k in c.st.sketches.values() if k.verdict is None and mine(k.task)),
                      key=lambda k: (k.lamport, k.id))
    for k in sketches:
        c.reload()
        k = c.st.sketches[k.id]
        if k.verdict:
            continue
        try:
            result = review_path(c, k) if k.kind == "path" else review_sketch(c, k)
        except coordgit.GitError as e:
            log(f"git error reviewing {k.kind} {k.id[:8]}; will retry: {e}")
            continue
        if result is None:
            continue
        verdict, payload = result
        if not emit_verdict(c, f"{k.kind}.{verdict}", log, task=k.task, **{k.kind: k.id}, **payload):
            continue
        if verdict == "accepted":
            create_children(c, c.st.sketches[k.id])
            c.sync()
        if not keep_branches and k.branch:
            coordgit.drop_patch(c.repo, k.branch)
        key = c.st.tasks[k.task].key
        log(f"{k.kind.upper()} {verdict.upper()} {key} by {k.name}"
            + (f": {len(k.children)} subtasks" if verdict == "accepted" else f": {payload['reason'].splitlines()[0]}"))
        done += 1
    return done

def queue_order(st: S.State) -> list[S.Patch]:
    """The patches waiting for a verdict, in the order the queue takes them: every node works it out the same
    way, which is what lets verifiers check ahead of the integrator. The one that unblocks the most tasks
    first, then the oldest; patches written ahead, on work still in review, wait for it."""
    return sorted((p for p in st.patches.values() if p.verdict is None and (st.ready(p) or st.doomed(p))),
                  key=lambda p: (-st.unblocks(p.task), p.lamport, p.id))


# --- the integration lease ---------------------------------------------------------------
#
# Any current integrator can integrate, but only one at a time: whoever holds the lease. It's renewed
# on every pass; if its holder disappears it expires and the next integrator in line takes over.
# Correctness doesn't depend on it (that's the compare-and-swap on main); it only avoids two
# integrators reviewing the same patches at once.

LEASE_SETTLE = float(os.environ.get("LEGION_CLAIM_SETTLE", "1.0"))


def hold_lease(c: Ctx, ttl: int) -> tuple[bool, str | None]:
    """(am I the integrator now, who is). Takes the lease if it's free, renews it if it's mine."""
    c.sync()
    now = time.time()
    lead = c.st.leader(now)
    if lead and lead.author == c.me:
        if now - lead.last_beat > ttl / 2:  # each renewal is an event everyone keeps: not more often than needed
            c.emit("integrator.renew")
            c.sync()
        return True, lead.name
    if lead:
        release_lease(c, project_only=True)  # a stale lease of mine would only muddy who's next
        return False, lead.name
    c.emit("integrator.lease", ttl=ttl)
    c.sync()
    time.sleep(LEASE_SETTLE)
    c.sync()
    lead = c.st.leader(time.time())
    if lead and lead.author == c.me:
        return True, lead.name
    release_lease(c, project_only=True)
    return False, lead.name if lead else None


def hold_shards(c: Ctx, ttl: int, most: int) -> list[str]:
    """For an integrator that doesn't hold the project's lease: take the subtrees (top-level tasks) with the most
    work waiting that nobody else holds, up to `most`, and give back the ones with nothing left. Returns the
    ones it holds now; the integrator holding the project's lease leaves them alone."""
    now = time.time()
    work = c.st.pending_roots()
    held = [r for r in c.st.tasks if not c.st.tasks[r].parent and (h := c.st.leader(now, r)) and h.author == c.me]
    for root in held:
        if not work.get(root):
            c.emit("integrator.release", shard=root)
    held = [r for r in held if work.get(r)]
    # Not what the lead is about to check: the first patches of its queue, which every node can work out. By the
    # round after, it will have seen this lease and leave the subtree alone.
    lead = c.st.leader(now)
    nxt = [] if not lead else [p for p in queue_order(c.st) if handler(c.st, p.task, now) == lead.author]
    busy = {c.st.root_of(p.task) for p in nxt[:max(1, REVIEWERS)]}
    free = sorted((r for r in work if r not in held and r not in busy and not c.st.leader(now, r)),
                  key=lambda r: -work[r])
    for root in free[:max(0, most - len(held))]:
        c.emit("integrator.lease", ttl=ttl, shard=root)
    c.sync()
    time.sleep(LEASE_SETTLE)
    c.sync()
    now = time.time()
    return [r for r in c.st.tasks if not c.st.tasks[r].parent and (h := c.st.leader(now, r)) and h.author == c.me]


def keep_leases(c: Ctx, ttl: int) -> None:
    """While a long check runs: renew every lease this integrator holds once it's a third through, and take the
    project's back if it lapsed anyway and nobody else holds it. It syncs only when it has something to publish:
    a sync can take minutes (Radicle through WSL), and syncing on every beat is what let the lease lapse."""
    now, emitted = time.time(), False
    mine = [l for l in c.st.leases if l.author == c.me and not l.released]
    for lease in [l for l in mine if l.active(now) and now - l.last_beat > ttl / 3]:
        shard = lease.task.partition(":")[2] or None
        c.emit("integrator.renew", **({"shard": shard} if shard else {}))
        emitted = True
    if any(l.task == S.LEASE for l in mine) and not c.st.leader(now):
        c.emit("integrator.lease", ttl=ttl)  # it was ours and lapsed mid-check: nobody took it, so take it again
        emitted = True
    if emitted:
        c.sync()


def release_lease(c: Ctx, project_only: bool = False) -> None:
    if any(l.author == c.me and not l.released and l.active(time.time())
           and (l.task == S.LEASE or not project_only) for l in c.st.leases):
        try:
            c.emit("integrator.release", **({"project_lease": True} if project_only else {}))
            c.sync()
        except Fail:
            pass
