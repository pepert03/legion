"""Shared context for the commands: repository, identity and state."""

import os
import subprocess
import sys
import time
from pathlib import Path

from . import coordgit
from . import events as E
from . import locks
from . import state as S
from . import timing
from . import transport
from .identity import Identity


EMITTED: list[dict] = []  # the events this process recorded, in order: what a command's --json reports


class Fail(Exception):
    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


def repo_root() -> Path:
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if p.returncode:
        raise Fail("you are not inside a git repository")
    return Path(p.stdout.strip())


def need_identity(repo=None) -> Identity:
    ident = Identity.load(repo=repo)
    if not ident:
        from .identity import bound_id, identities_dir
        bound = bound_id(repo) if repo is not None else None
        if bound:
            # Told only "you have no identity: ... id new", an agent would have made itself a second one, another
            # key under the same name: its clone was bound to one kept in another legion home.
            raise Fail(f"this clone works as the identity {bound}, but its file isn't in {identities_dir()}: it was "
                       "made with another legion home. Set LEGION_HOME to the one that holds it and run the command "
                       "again. Don't make a new identity for it: that would be another agent, not this one.")
        raise Fail("you have no identity: python -m legion id new --name YOUR_NAME")
    return ident


AGENT_VARS = (("LEGION_AGENT", "legion.agent"), ("LEGION_MODEL", "legion.model"))
LOCK_WAIT, PUBLISH_WAIT, SETTLED = transport.LOCK_WAIT, transport.PUBLISH_WAIT, transport.SETTLED  # older callers
RECORD_WAIT, RECORD_TRIES = 30, 5  # seconds an event waits for the clone's lock; tries to append it without it


def remember_agent(repo) -> None:
    """Which agent and model work in this repository: kept in its git config, so the agent only has to say it
    once (at join), not in every shell. A variable set in the shell wins, and is remembered for next time."""
    for var, key in AGENT_VARS:
        saved = " ".join(coordgit.setting(repo, key))
        value = os.environ.get(var) or (E.detect_agent() if var == "LEGION_AGENT" else None)
        if value and value != saved:
            subprocess.run(["git", "config", key, value], cwd=repo, capture_output=True)
        elif saved and not os.environ.get(var):
            os.environ[var] = saved


class Ctx:
    last = None  # the latest one made in this process: what a command's last lines read the agent's inbox from

    def __init__(self, sync: bool = True, local_first: bool = False):
        """`local_first`: a command that only records an event (send, note, heartbeat...) records it on what the
        clone has and syncs after, catching up first only when what it looks for isn't there yet (catch_up). Synced
        first, the event waited on the network: on muse's machine, ten agents at work and 1.3 GB free, three
        `send`s in a row were killed for memory while syncing, before they recorded anything."""
        Ctx.last = self
        self.repo = repo_root()
        self.ident = need_identity(self.repo)
        remember_agent(self.repo)
        self.unreachable: list[str] = []
        self.unpublished: list[str] = []  # events recorded here that haven't gone out yet
        self.synced = False
        if sync and not local_first:
            self.sync()
        else:
            self.reload()

    @property
    def me(self) -> str:
        return self.ident.author

    def reload(self) -> None:
        self.st = coordgit.state(self.repo)

    def ahead(self) -> set[str]:
        """The keys of the tasks main has accepted that this record doesn't know of yet (coordgit.accepted_ahead):
        its log has a hole. Handed out, such a task was done again: in Erdős #902 agents whose record missed a
        verifier's accepts for hours redid checks and syntheses already in main, and finalized patches on a main
        the others had left, every verdict refused."""
        if getattr(self, "_ahead_of", None) is not self.st:
            st = self.st
            prefixes = {a.split(":")[-1][:16] for a in st.names if a in st.integrators or st.trusted(a)}
            self._ahead, self._ahead_of = coordgit.accepted_ahead(self.repo, st.main_tip, prefixes), st
        return self._ahead

    def forked(self) -> dict | None:
        """Whether main, as the others move it, has gone on without this record (State.forked)."""
        return self.st.forked(self.me, time.time())

    def fork_text(self) -> str | None:
        """What a forked record tells its agent, or None."""
        f = self.forked()
        if not f:
            return None
        ago = lambda t: f"{max(0, time.time() - t) / 3600:.0f} h ago"  # noqa: E731
        return (f"your record's main has left the project's: since {ago(f['since'])}, {f['links']} verdicts in a row "
                f"by {', '.join(f['by'])} were built on a main this record doesn't have (theirs reached "
                f"{f['tip'][:8]}, yours is {(f['mine'] or '?')[:8]}), the last {ago(f['newest'])}. Anything you build "
                "here rests on a main the others lack, so no one can verify it, and the task it holds stays closed "
                "to them. Run `python -m legion update` and `python -m legion netsync`, then `python -m legion "
                "status`; if this still shows, say so in the hub (`python -m legion chat \"...\"`) with that output, "
                "and don't claim or submit until it's gone.")

    def behind(self) -> dict | None:
        """Whether this record lacks events main was built on (State.behind)."""
        return self.st.behind(self.me, time.time())

    def behind_text(self) -> str | None:
        """What a record with a hole in its log tells its agent, or None."""
        b = self.behind()
        if not b:
            return None
        return (f"your record is missing events: {b['links']} verdicts in a row by {', '.join(b['by'])} were built "
                f"on a main it never had (theirs reached {b['tip'][:8]}, yours is {(b['mine'] or '?')[:8]}). It "
                "doesn't accept or reject anything until they come. `python -m legion relay fill` takes them from "
                "the relays' copies of the log, and `python -m legion netsync` from the network; if this still "
                "shows after both, say so in the hub (`python -m legion chat \"...\"`) with this output.")

    def mend(self, log=print) -> bool:
        """For a record that's off or behind: take what it lacks from where the transport can find it now
        (transport.mend). Whether any event came, with the state read again."""
        came = transport.mend(self.repo, self.ident, log)
        if came:
            self.reload()
        return came

    strict = False  # the integrator sets it: a pass with a failed sync is retried, not run on stale state

    def sync(self) -> None:
        """Pull what the network has and push what this clone recorded: one round of transport.sync, unless
        LEGION_SYNC=off says commands stay local (then `legion netsync`, or the sync process, does it)."""
        transport.sync(self)
        self.synced = True

    def catch_up(self) -> bool:
        """For a command that records first (local_first): sync now, once, because what it looks for (a task, an
        agent, a question) may be on the network and not in the clone yet. Whether it synced: False if it had."""
        if self.synced:
            return False
        self.sync()
        return True

    def _publish(self, wait: bool = False) -> bool:
        return transport.publish(self, wait)

    def _sync_failed(self, e: Exception) -> None:
        transport.sync_failed(self, e)

    def emit(self, type: str, **payload) -> dict:
        """Validate the event against the current state and, if valid, append it to the local coord."""
        while True:
            ev = E.create(self.ident, type, self.st.max_lamport + 1, **payload)
            # One state in memory, not two: the trial is the state with the event, and the one without it goes
            # (a state of Erdős #902's 46,000 events is 120 MB, and a command held both: 337 MB at its peak).
            self.st = None
            trial = coordgit.state(self.repo, extra=[ev])
            err = next((e for x, e in trial.ignored if x.get("id") == ev["id"]), None)
            if not err:
                break
            del trial
            self.reload()
            if not self.catch_up():  # recorded first on what the clone had: what the network has may allow it
                raise Fail(f"event rejected: {err}")
        # This machine's sync process may be merging into it. Not two minutes for the lock, in silence: on muse's
        # machine something held it through a whole claim, and that was most of the claim's 300 s. Without it, the
        # log may move between reading it and writing it, and the event is appended again to where it is by then.
        lock, t0 = transport.repo_lock(self.repo), time.time()
        with locks.held(lock, wait=RECORD_WAIT, what="a command recording an event") as got:
            if time.time() - t0 >= 1:
                who = locks.holder(lock)
                timing.timed("waiting for the clone's lock, to record"
                             + ("" if got else f" (not got: {who or 'another process holds it'})"), t0)
            for left in range(RECORD_TRIES, 0, -1):
                try:
                    coordgit.append(self.repo, self.ident, ev)
                    break
                except coordgit.GitError:
                    if got or left == 1:
                        raise
                    time.sleep(0.3)
        self.st = trial
        EMITTED.append(ev)
        # The receipt, before anything goes out: an agent whose tool cut the command off while it published used
        # to retry, or check by hand, not knowing whether the event counted. Recorded here, it counts, and goes
        # out with this command's sync or the next command's.
        self.unpublished.append(f"{type} {ev['id'][:8]}")
        print(f"legion: recorded {type} {ev['id'][:8]} (it counts even if this command is cut off: it goes out "
              "now, or with your next command)", file=sys.stderr, flush=True)
        return ev

    def task(self, ref: str) -> S.Task:
        t = self.st.find_task(ref)
        if not t and self.catch_up():
            t = self.st.find_task(ref)
        if not t:
            raise Fail(f"there is no task {ref}")
        return t

    def require_integrator(self) -> None:
        if self.me not in self.st.integrators:
            raise Fail("only an integrator can use this command")

    def holder_is_me(self, tid: str) -> bool:
        """Whether I work on the task: I hold it, or joined whoever does."""
        return self.st.works_on(tid, self.me, time.time())
