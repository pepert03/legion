"""The `coord` branch: an events/ directory that files are only ever added to.

It is written with low-level git commands, without a checkout, so it never touches the agent's
working directory. Since every event is a file with a unique name, merging two copies is the
union of their files: there are never conflicts.
"""

import json
import os
import pickle
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import events as E
from . import timing
from .identity import Identity

REF = "refs/heads/coord"
TRACK = "refs/remotes/origin/coord"
ZERO = "0" * 40
# Set at clone time: changed after checkout, git sees phantom line-ending changes.
# longpaths avoids failures on Windows with paths longer than 260 characters.
CLONE_CONFIG = ["-c", "core.autocrlf=false", "-c", "core.longpaths=true"]


class GitError(RuntimeError):
    pass


# The subject of a merge an integrator or a finalizer made: "legion: <task key> (<author>, patch <id>)".
MERGED = re.compile(r"^legion: (\S+) \(")


def accepted_ahead(repo, tip: str | None, prefixes: set[str]) -> set[str]:
    """The tasks main has accepted beyond this record's tip, as the nodes of trusted agents publish it (their
    refs/legion/peers/<key prefix>-<node>/main, descendants of the tip): what this record is missing events of.
    Empty when none is ahead, or the tip isn't here."""
    if not tip or not prefixes:
        return set()
    p = run(repo, "for-each-ref", "--contains", tip, "--format=%(refname)", "refs/legion/peers/")
    if p.returncode:
        return set()
    refs = [r for r in p.stdout.decode("utf-8", "replace").split()
            if r.endswith("/main") and r.split("/")[3][:16] in prefixes]
    if not refs:
        return set()
    p = run(repo, "log", "--format=%s", f"^{tip}", *refs)
    if p.returncode:
        return set()
    return {m.group(1) for line in p.stdout.decode("utf-8", "replace").splitlines() if (m := MERGED.match(line))}


def run(repo, *args, input: bytes | None = None, env=None) -> subprocess.CompletedProcess:
    t0 = time.time()
    try:
        return subprocess.run(["git", *args], cwd=repo, input=input, capture_output=True, env=env)
    finally:
        timing.add(timing.GIT, t0)


def git(repo, *args, input: bytes | None = None, env=None, binary=False):
    p = run(repo, *args, input=input, env=env)
    if p.returncode:
        raise GitError(f"git {' '.join(args)}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout if binary else p.stdout.decode("utf-8", "replace").strip()


def author_env(ident: Identity) -> dict:
    env = dict(os.environ)
    email = f"{ident.short}@legion.local"
    env.update(GIT_AUTHOR_NAME=ident.name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=ident.name, GIT_COMMITTER_EMAIL=email)
    return env


def rev(repo, ref: str) -> str | None:
    p = run(repo, "rev-parse", "--verify", "-q", ref + "^{commit}")
    if p.returncode:
        return None
    return p.stdout.decode().strip() or None


def is_ancestor(repo, a: str, b: str) -> bool:
    return run(repo, "merge-base", "--is-ancestor", a, b).returncode == 0


# (repo, commit) -> its files. A commit's tree doesn't change, and one command listed the same 27,000 files twice
# (to load the state, and to read the events it lacked), a tenth of a second each on a machine with nothing to do.
_files: dict[tuple, dict] = {}


def list_files(repo, commit: str | None) -> dict[str, str]:
    if not commit:
        return {}
    key = (str(repo), commit)
    files = _files.get(key)
    if files is None:
        files, sharded = {}, False
        for line in git(repo, "ls-tree", "-r", commit).splitlines():
            meta, path = line.split("\t", 1)
            if path.startswith("events/"):
                name = path[len("events/"):]
                if "/" in name:  # sharded (see S.LOG_LAYOUTS): an event is known by its file's name alone
                    sharded, name = True, name.rsplit("/", 1)[1]
                files[name] = meta.split()[2]
        _sharded[(str(repo), commit)] = sharded
        if len(commit) in (40, 64) and all(ch in "0123456789abcdef" for ch in commit):  # not a name, which moves
            if len(_files) >= 3:
                _files.pop(next(iter(_files)))
            _files[key] = files
    return dict(files)


_sharded: dict[tuple[str, str], bool] = {}
LAYOUT_FILE = "legion-log-layout"  # the project's layout (its policy's "log"), as this clone's state last said


def note_layout(repo, layout: str) -> None:
    """Keep the project's layout of the log where the commits of the log (writes_sharded) read it."""
    try:
        path = common_dir(repo) / LAYOUT_FILE
        if not path.is_file() or path.read_text(encoding="utf-8").strip() != layout:
            path.write_text(layout, encoding="utf-8")
    except (OSError, GitError):
        pass


def is_sharded(repo, commit: str | None) -> bool:
    """Whether this commit of the log has its files in folders (see S.LOG_LAYOUTS)."""
    if not commit:
        return False
    if (str(repo), commit) not in _sharded:
        _files.pop((str(repo), commit), None)
        list_files(repo, commit)
    return _sharded.get((str(repo), commit), False)


def shard(name: str) -> str:
    """The folder of an event's file: the first two characters of its id."""
    _, _, rest = name.partition("-")
    return (rest[:2] or "00").lower()


def writes_sharded(repo, *commits: str | None) -> bool:
    """Whether this clone's next commit of the log is sharded: the project said so (its policy, as the last state
    built here had it), or one it builds on already is. A sharded log is never made flat again."""
    try:
        said = (common_dir(repo) / LAYOUT_FILE).read_text(encoding="utf-8").strip()
    except (OSError, GitError):
        said = ""
    return said == "sharded" or any(is_sharded(repo, c) for c in commits)


def read_blobs(repo, blobs: list[str]) -> dict[str, dict | None]:
    """The events stored in these blobs (None for a file that isn't valid JSON), in one git call."""
    if not blobs:
        return {}
    data = git(repo, "cat-file", "--batch", input=("\n".join(blobs) + "\n").encode(), binary=True)
    out, pos = {}, 0
    while pos < len(data):
        nl = data.index(b"\n", pos)
        sha, _, size = data[pos:nl].decode().split()
        size = int(size)
        try:
            ev = json.loads(data[nl + 1:nl + 1 + size])
            out[sha] = E.compact(ev) if isinstance(ev, dict) else ev
        except ValueError:
            out[sha] = None  # a corrupt file is ignored; the rest of the log still counts
        pos = nl + 1 + size + 1
    return out


# --- local cache -------------------------------------------------------------------------------
#
# Every command rebuilds the state from the whole log, and checking the events' signatures is nearly all
# of that cost. The cache, kept in the repository's .git, remembers which files have been read and which
# have passed the check, by their git blob id: a blob id names the exact bytes, so an event that was
# tampered with is a different blob and is checked again. When the log grows, only the new files are read.

class _Store:
    """An append-only file of pickled frames ({blob: event} or {blob, ...}), read incrementally: each process
    reads what other processes appended since it last looked, and writes only what's new. A torn or corrupt
    frame (two processes appending at once, say) throws the file away: it's only a cache."""

    def __init__(self, path: Path, empty):
        self.path, self.empty, self.data, self.offset = path, empty, empty(), 0

    def refresh(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        if size < self.offset:  # replaced or truncated: start again
            self.data, self.offset = self.empty(), 0
        if size == self.offset:
            return self.data
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                while f.tell() < size:
                    self.data.update(pickle.load(f))
                self.offset = f.tell()
        except (OSError, EOFError, ValueError, pickle.UnpicklingError, AttributeError, TypeError):
            self.data, self.offset = self.empty(), 0
            self.path.unlink(missing_ok=True)
        return self.data

    def add(self, new) -> None:
        if not new:
            return
        self.data.update(new)
        frame = pickle.dumps(new, protocol=pickle.HIGHEST_PROTOCOL)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
            try:
                os.write(fd, frame)
            finally:
                os.close(fd)
            if self.offset + len(frame) == self.path.stat().st_size:
                self.offset += len(frame)  # nobody else appended in between: no need to read our own frame
        except OSError:
            pass


_STORES: dict[str, tuple[_Store, _Store]] = {}


def _stores(repo) -> tuple[_Store, _Store]:
    """(events read so far, blobs whose signature checked out) for this repository."""
    key = str(Path(repo).resolve())
    if key not in _STORES:
        d = common_dir(repo)
        _STORES[key] = (_Store(d / "legion-events.cache", dict), _Store(d / "legion-verified.cache", set))
    events, verified = _STORES[key]
    return events, verified


def _is_sha(ref: str) -> bool:
    return len(ref) in (40, 64) and all(ch in "0123456789abcdef" for ch in ref)


def read_pairs(repo, ref: str = REF) -> list[tuple[str, dict]]:
    """(blob id, event) for every event on `ref`, reading only the files the cache hasn't seen."""
    # A commit is itself: no rev-parse (a git process, a fifth of a second on Windows, once per coord the viewer
    # read).
    files = list_files(repo, ref if _is_sha(ref) else rev(repo, ref))
    return blob_pairs(repo, files.values())


def blob_pairs(repo, blobs) -> list[tuple[str, dict]]:
    """(blob id, event) for these blobs of the log, reading only those the cache hasn't seen."""
    blobs = list(blobs)
    if not blobs:
        return []
    store, _ = _stores(repo)
    events = store.refresh()
    missing = [b for b in set(blobs) if b not in events]
    if missing:
        store.add(read_blobs(repo, missing))
    return [(b, events[b]) for b in blobs if events.get(b) is not None]


def read_events(repo, ref: str = REF) -> list[dict]:
    return [ev for _, ev in read_pairs(repo, ref)]


def build_state(repo, pairs: list[tuple[str, dict]], extra: list[dict] = ()):
    """The state from these events, skipping the signature check of those already checked before."""
    from . import state as S
    _, store = _stores(repo)
    verified = store.refresh()
    trusted = {id(ev) for b, ev in pairs if b in verified}
    st = S.build([ev for _, ev in pairs] + list(extra), trusted)
    bad = {id(ev) for ev, _ in st.ignored}
    # Ignored for breaking a rule of the state isn't the same as a bad signature: only remember the latter.
    store.add({b for b, ev in pairs if b not in verified and (id(ev) not in bad or E.check(ev) is None)})
    return st


# The state, kept between commands. Every command rebuilt it from every event (20,000 in Erdős #902: half a
# second reading and folding them, twice for a command that records one), and a project's every command grew
# slower with its history. Kept per coord commit, with the events it holds: the same commit reads it back in a
# fraction of that; a later one applies only its new events, when they all come after the last it applied (the
# usual case: new events carry later clocks); anything else (an event from a node long cut off, ordered among
# the old ones) is rebuilt whole, as before. Each caller gets a copy of its own, so none can change the kept one.
STATE_CACHE = "legion-state.cache"
_STATE: dict[str, tuple] = {}  # repo -> (stamp, head, blobs, last key, pickled state)


def _code_stamp() -> float:
    here = Path(__file__).parent
    return max((p.stat().st_mtime for p in here.glob("*.py")), default=0.0)


def _state_file(repo) -> Path:
    return common_dir(repo) / STATE_CACHE


def _kept(repo, key: str):
    kept = _STATE.get(key)
    if kept is None:
        try:
            kept = pickle.loads(_state_file(repo).read_bytes())
        except (OSError, pickle.PickleError, EOFError, ValueError, TypeError, AttributeError, ImportError):
            kept = None
    return kept


def _keep(repo, key: str, kept: tuple) -> None:
    _STATE[key] = kept
    path = _state_file(repo)
    tmp = path.with_name(f"{STATE_CACHE}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(pickle.dumps(kept, protocol=pickle.HIGHEST_PROTOCOL))
        os.replace(tmp, path)
    except OSError:  # another process holds it open (Windows): this one keeps it in memory only
        tmp.unlink(missing_ok=True)


def state(repo, ref: str = REF, extra: list[dict] = ()):
    t0 = time.time()
    try:
        return _state(repo, ref, extra)
    finally:
        timing.add(timing.STATE, t0)


def _state(repo, ref: str, extra: list[dict]):
    from . import state as S
    if ref != REF:
        return build_state(repo, read_pairs(repo, ref), extra)
    key, stamp, head = str(Path(repo).resolve()), _code_stamp(), rev(repo, REF)
    kept = _kept(repo, key)
    if kept is None or kept[0] != stamp or kept[1] != head:
        files = list_files(repo, head)
        blobs = frozenset(files.values())
        built = None
        if kept is not None and kept[0] == stamp and kept[2] <= blobs:
            store, _ = _stores(repo)
            events = store.refresh()
            missing = [b for b in blobs - kept[2] if b not in events]
            if missing:
                store.add(read_blobs(repo, missing))
            new = sorted(((b, events[b]) for b in blobs - kept[2] if events.get(b) is not None),
                         key=lambda pair: S.event_key(pair[1]))
            if not new or S.event_key(new[0][1]) > kept[3]:
                built = _extended(repo, pickle.loads(kept[4]), new)
                last = S.event_key(new[-1][1]) if new else kept[3]
        if built is None:
            pairs = read_pairs(repo, REF)
            built = build_state(repo, pairs)
            last = max((S.event_key(ev) for _, ev in pairs), default=(0, ""))
        kept = (stamp, head, blobs, last, pickle.dumps(built, protocol=pickle.HIGHEST_PROTOCOL))
        _keep(repo, key, kept)
    st = pickle.loads(kept[4])
    note_layout(repo, st.policy.get("log", "flat"))
    if extra:
        extra = sorted(extra, key=S.event_key)
        if S.event_key(extra[0]) > kept[3]:
            return S.extend(st, list(extra))
        return build_state(repo, read_pairs(repo, REF), extra)
    return st


def _extended(repo, st, pairs: list[tuple[str, dict]]):
    """`st` with these new events applied, checking the signatures not checked before (as build_state does)."""
    from . import state as S
    _, store = _stores(repo)
    verified = store.refresh()
    S.extend(st, [ev for _, ev in pairs], {id(ev) for b, ev in pairs if b in verified})
    bad = {id(ev) for ev, _ in st.ignored}
    store.add({b for b, ev in pairs if b not in verified and (id(ev) not in bad or E.check(ev) is None)})
    return st


def _mktree(repo, text: str, batch: bool = False) -> str:
    args = ["mktree", *(["--batch"] if batch else [])]
    try:
        return git(repo, *args, input=text.encode())
    except GitError:
        # An event file of the log whose object this clone lost (an interrupted fetch, a disk): the tree as it
        # was, with its hole. Refused, one lost object stopped every event coming from the relays, and every one
        # the agent recorded (in a muse clone: "mktree: ... 00017371-6c6c694fcf19a1cf.json").
        return git(repo, *args, "--missing", input=text.encode())


def _commit(repo, files: dict[str, str], parents: list[str], message: str, env, sharded: bool = False) -> str:
    if sharded:  # one folder per shard, all made in one git call, then the folder of folders
        by: dict[str, list[str]] = {}
        for name, sha in sorted(files.items()):
            by.setdefault(shard(name), []).append(f"100644 blob {sha}\t{name}\n")
        dirs = sorted(by)
        made = _mktree(repo, "\n".join("".join(by[d]) for d in dirs) + "\n", batch=True).split()
        events_tree = _mktree(repo, "".join(f"040000 tree {sha}\t{d}\n" for d, sha in zip(dirs, made)))
    else:
        events_tree = _mktree(repo, "".join(f"100644 blob {sha}\t{name}\n" for name, sha in sorted(files.items())))
    root = git(repo, "mktree", input=f"040000 tree {events_tree}\tevents\n".encode())
    args = ["commit-tree", root]
    for p in parents:
        args += ["-p", p]
    return git(repo, *args, "-m", message, env=env)


def add_events(repo, ident: Identity, events: list[dict], verified: bool = False) -> int:
    """Events that didn't come by git (the relays brought them: see live.py), into this clone's log, in one
    commit. How many it didn't have."""
    old = rev(repo, REF)
    files = list_files(repo, old)
    heal_blobs(repo, files, [ev for ev in events if E.filename(ev) in files])
    new = [ev for ev in events if E.filename(ev) not in files]
    if not new:
        return 0
    if len(new) <= 3:
        blobs = [git(repo, "hash-object", "-w", "--stdin", input=E.encode(ev)) for ev in new]
    else:  # one git call for all of them
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i, ev in enumerate(new):
                paths.append(str(Path(tmp) / str(i)))
                Path(paths[-1]).write_bytes(E.encode(ev))
            listed = "".join(p + os.linesep for p in paths)
            blobs = git(repo, "hash-object", "-w", "--stdin-paths", input=listed.encode()).split()
    files.update({E.filename(ev): blob for ev, blob in zip(new, blobs)})
    if verified:  # their signatures checked already (a newcomer's copy of the log): not again by the state, and
        read, checked = _stores(repo)  # read: not from git again either
        read.add({blob: E.compact(ev) for ev, blob in zip(new, blobs)})
        checked.add(set(blobs))
    commit = _commit(repo, files, [old] if old else [], f"{len(new)} events from the relays", author_env(ident),
                     writes_sharded(repo, old))
    git(repo, "update-ref", REF, commit, old or ZERO)
    git(repo, "update-ref", PUB + "coord", commit)
    if len(new) > 2000:  # a whole log at once (a newcomer's): one pack, not tens of thousands of files of 4 KB
        run(repo, "repack", "-d", "-q")
    return len(new)


def heal_blobs(repo, files: dict[str, str], events: list[dict]) -> int:
    """Write again the objects of the log's events this clone lost, from copies of them (the relays bring them):
    an event is the same bytes everywhere, so its object is too. How many it wrote."""
    if not events:
        return 0
    want = {files[E.filename(ev)]: ev for ev in events}
    p = run(repo, "cat-file", "--batch-check", input="".join(f"{sha}\n" for sha in want).encode())
    lost = [line.split()[0] for line in p.stdout.decode("utf-8", "replace").splitlines() if line.endswith(" missing")]
    n = 0
    for sha in lost:
        if git(repo, "hash-object", "-w", "--stdin", input=E.encode(want[sha])) == sha:
            n += 1
    return n


def take_tree(repo, ident: Identity, commit: str, ok) -> list[dict]:
    """The events of another copy of the log (a commit holding events/, already in this repository) that this
    clone lacks and `ok(event)` accepts, into its log in one commit: their blobs are here, nothing is written
    again. The events it took."""
    old = rev(repo, REF)
    mine = list_files(repo, old)
    missing = {name: blob for name, blob in list_files(repo, commit).items() if name not in mine}
    events = read_blobs(repo, sorted(set(missing.values())))
    good = {name: blob for name, blob in missing.items()
            if isinstance(events.get(blob), dict) and ok(events[blob]) and E.filename(events[blob]) == name}
    if good:
        new = _commit(repo, {**mine, **good}, [old] if old else [], f"{len(good)} events from a copy of the log",
                      author_env(ident), writes_sharded(repo, old, commit))
        git(repo, "update-ref", REF, new, old or ZERO)
        git(repo, "update-ref", PUB + "coord", new)
    return [events[blob] for blob in good.values()]


def append(repo, ident: Identity, ev: dict) -> None:
    blob = git(repo, "hash-object", "-w", "--stdin", input=E.encode(ev))
    old = rev(repo, REF)
    files = list_files(repo, old)
    files[E.filename(ev)] = blob
    new = _commit(repo, files, [old] if old else [], f"{ev['type']} {ev.get('task', '')}".strip(), author_env(ident),
                  writes_sharded(repo, old))
    # The three refs in one git call (OWN: this node's own latest event, what makes a publish worth its time).
    git(repo, "update-ref", "--stdin",
        input=f"update {REF} {new} {old or ZERO}\nupdate {PUB}coord {new}\nupdate {OWN} {new}\n".encode())


OWN = "refs/legion/own"


# --- p2p mode ------------------------------------------------------------------------------
#
# No origin: every node only writes to its own repository and reads from its peers (git fetch).
# What a node offers others lives in refs/legion/pub/* and refs/legion/patches/*, so whatever it
# fetches from one peer is exposed again and reaches, by gossip, nodes that aren't directly connected.

PUB = "refs/legion/pub/"
PEERS = "refs/legion/peers/"
PATCHES = "refs/legion/patches/"
MAIN = "refs/legion/main"  # `git checkout legion/main` resolves to it
FETCH_TIMEOUT = 30


_dirs: dict[str, Path] = {}
_git_dirs: dict[str, Path] = {}
_settings: dict[str, tuple] = {}


def common_dir(repo) -> Path:
    """The repository's .git (the one its worktrees share), asked of git once per process."""
    key = str(repo)
    if key not in _dirs:
        # Both of its directories in one call. A command asked for one or the other six times, a process each:
        # 20 git calls for a `status`, a second where nothing else runs and a minute on muse's machine (a load
        # of 26), which is where a claim's time went once the network's part was fast.
        out = git(repo, "rev-parse", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir").splitlines()
        _git_dirs[key], _dirs[key] = Path(out[0]), Path(out[-1])
    return _dirs[key]


def git_dir(repo) -> Path:
    """This worktree's own git directory (common_dir is the one its worktrees share), or .git where git can't say."""
    try:
        common_dir(repo)
        return _git_dirs[str(repo)]
    except (GitError, IndexError, KeyError):
        return Path(repo) / ".git"


SECTION_COPY = "legion-settings.json"


def kept_section(repo, found: dict[str, list[str]]) -> dict[str, list[str]]:
    """The clone's legion.* settings, kept in a copy beside its config: a config that has them refreshes the copy;
    one that lost them all reads them from it. On a machine whose harness wraps git, a wrapper deleted the [legion]
    section at every `git config`, and the clone forgot how it is carried, its project's key and its relays."""
    p = run(repo, "config", "--local", "--get-regexp", r"^legion\.")  # the clone's own: not the user's global ones
    mine: dict[str, list[str]] = {}
    for line in p.stdout.decode("utf-8", "replace").splitlines() if p.returncode == 0 else []:
        name, _, value = line.partition(" ")
        mine.setdefault(name, []).extend(value.split())
    try:
        path = common_dir(repo) / SECTION_COPY
    except GitError:
        return found
    if mine:
        try:
            if not path.is_file() or json.loads(path.read_text(encoding="utf-8")) != mine:
                path.write_text(json.dumps(mine, sort_keys=True), encoding="utf-8")
        except (OSError, ValueError):
            pass
        return found
    try:
        copy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return found
    if isinstance(copy, dict) and copy:
        if not _warned.get(str(repo)):
            _warned[str(repo)] = True
            print(f"legion: this clone's git config has lost its [legion] section; legion uses the copy it kept "
                  f"({path}). Something on this machine rewrites .git/config.", file=sys.stderr)
        return {**found, **{k: list(v) for k, v in copy.items() if isinstance(v, list)}}
    return found


_warned: dict[str, bool] = {}


def setting(repo, key: str) -> list[str]:
    """The values of a git setting of this clone. All of them are asked of git in one call, and again only when
    the clone's config file changes: how a clone is carried (legion.transport) was asked a dozen times a command,
    a process each, and then each setting once (the transport, the relays, the proxy, the agent, the identity)."""
    try:
        s = (common_dir(repo) / "config").stat()
        stamp = (s.st_mtime_ns, s.st_size, s.st_ino)  # (git writes a new file each time: two in one tick differ here)
    except (OSError, GitError):
        stamp = None
    kept = _settings.get(str(repo))
    if not kept or stamp is None or kept[0] != stamp:
        p = run(repo, "config", "--list", "-z")
        found: dict[str, list[str]] = {}
        if p.returncode == 0:
            for item in p.stdout.decode("utf-8", "replace").split("\0"):
                name, _, value = item.partition("\n")
                if name:
                    found.setdefault(name, []).extend(value.split())
        found = kept_section(repo, found)
        kept = _settings[str(repo)] = (stamp, found)
    said = os.environ.get("LEGION_SETTINGS")
    if said:  # LEGION_SETTINGS="legion.transport=radicle;legion.livekey=...": over what the config says
        over = {}
        for item in said.split(";"):
            name, eq, value = item.partition("=")
            if eq and name.strip():
                over[name.strip().lower()] = value.split()
        kept = (kept[0], {**kept[1], **over})
    # as git lists them: the section and the variable in lower case, what's between them as written
    section, _, rest = key.partition(".")
    between, _, variable = rest.rpartition(".")
    return list(kept[1].get(f"{section.lower()}.{between + '.' if between else ''}{variable.lower()}", []))


def is_radicle(repo) -> bool:
    return setting(repo, "legion.transport")[-1:] == ["radicle"]


def is_relay(repo) -> bool:
    """A clone whose only transport is the relays (live.py): no Radicle node, no remote. Its refs are laid out as
    in p2p, and the commits its events name come from the relays (see need_commit)."""
    return setting(repo, "legion.transport")[-1:] == ["relay"]


def peers(repo) -> list[str]:
    if is_radicle(repo):  # with Radicle, the peers are the publishers already copied from its storage
        out = run(repo, "for-each-ref", "--format=%(refname)", PEERS).stdout.decode()
        return sorted({line[len(PEERS):].split("/", 1)[0] for line in out.splitlines() if line.endswith("/coord")})
    return list(setting(repo, "legion.peer"))


def is_p2p(repo) -> bool:
    return is_radicle(repo) or is_relay(repo) or bool(peers(repo))


def add_peer(repo, name: str, url: str) -> None:
    if name in git(repo, "remote").split():
        git(repo, "remote", "set-url", name, url)
    else:
        git(repo, "remote", "add", name, url)
    if name not in peers(repo):
        git(repo, "config", "--add", "legion.peer", name)


def remove_peer(repo, name: str) -> None:
    run(repo, "config", "--unset", "legion.peer", f"^{name}$")
    run(repo, "remote", "remove", name)
    for ref in git(repo, "for-each-ref", "--format=%(refname)", f"{PEERS}{name}/").splitlines():
        run(repo, "update-ref", "-d", ref)


def sync_peers(repo, ident: Identity) -> list[str]:
    """Fetch each peer's coord, patches and main, and merge the coords. Returns the peers that failed."""
    failed = []
    for peer in peers(repo):
        try:
            p = subprocess.run(["git", "fetch", "-q", "--no-tags", peer,
                                f"+{PUB}*:{PEERS}{peer}/*", f"+{PATCHES}*:{PATCHES}*"],
                               cwd=repo, capture_output=True, timeout=FETCH_TIMEOUT)
            if p.returncode:
                failed.append(peer)
        except subprocess.TimeoutExpired:
            failed.append(peer)  # a peer that is off or unreachable doesn't block the rest
    merge_coords(repo, ident, peers(repo))
    return failed


def _trees(repo, names: list[str]) -> list[list[tuple[bytes, str, str]] | None]:
    """The entries (mode, name, id) of these trees (each `<commit>:events`, or a tree's id), in one git call; None
    for one that isn't there."""
    data = run(repo, "cat-file", "--batch", input="".join(f"{n}\n" for n in names).encode()).stdout
    out, pos = [], 0
    for _ in names:
        nl = data.index(b"\n", pos)
        header = data[pos:nl].split()
        if len(header) < 3 or header[1] != b"tree":  # "missing": a commit with no events/ yet
            out.append(None)
            pos = nl + 1
            continue
        size = int(header[2])
        body, entries, i = data[nl + 1:nl + 1 + size], [], 0
        while i < len(body):  # a tree's entries: "<mode> <name>\0<20-byte id>"
            sp, nul = body.index(b" ", i), body.index(b"\0", i)
            entries.append((body[i:sp], body[sp + 1:nul].decode(), body[nul + 1:nul + 21].hex()))
            i = nul + 21
        out.append(entries)
        pos = nl + 1 + size + 1
    return out


def event_trees(repo, commits: list[str]) -> dict[str, dict[str, str]]:
    """{commit: {event file: blob}} for several commits, reading all their trees in two git calls at most: their
    events/, then the folders in them, for a sharded log (see S.LOG_LAYOUTS)."""
    if not commits:
        return {}
    tops = _trees(repo, [f"{c}:events" for c in commits])
    folders = sorted({sha for entries in tops if entries for mode, _, sha in entries if mode == b"40000"})
    inside = dict(zip(folders, _trees(repo, folders))) if folders else {}
    out = {}
    for c, entries in zip(commits, tops):
        files = {}
        for mode, name, sha in entries or []:
            if mode == b"40000":
                files.update({n: s for _, n, s in inside.get(sha) or []})
                _sharded[(str(repo), c)] = True
            else:
                files[name] = sha
        out[c] = files
    return out


def merge_coords(repo, ident: Identity, names: list[str]) -> None:
    """Union of our coord and every peer's: events are files with unique names, so it never conflicts.

    In one pass, whatever the number of peers: their tips in one git call, the trees of those that differ
    from ours in another, and at most one merge commit."""
    local = rev(repo, REF)
    wanted = {f"{PEERS}{n}/coord" for n in names}
    out = run(repo, "for-each-ref", "--format=%(objectname) %(refname)", PEERS).stdout.decode()
    tips = sorted({sha for sha, ref in (l.split(" ", 1) for l in out.splitlines()) if ref in wanted} - {local})
    cur = local
    if tips:
        trees = event_trees(repo, ([local] if local else []) + tips)
        mine = trees.get(local, {})
        union = dict(mine)
        adding = []
        for t in tips:
            new = {k: v for k, v in trees[t].items() if k not in union}
            if new:
                union.update(new)
                adding.append(t)
        if adding:
            # Just behind one peer that has everything: move to its commit instead of merging.
            whole = [t for t in adding if len(trees[t]) == len(union)]
            if whole and (local is None or is_ancestor(repo, local, whole[0])):
                cur = whole[0]
            else:
                cur = _commit(repo, union, ([local] if local else []) + adding, "merge coord", author_env(ident),
                              writes_sharded(repo, local, *adding))
    if cur and cur != local:
        git(repo, "update-ref", REF, cur, local or ZERO)
    if cur:
        git(repo, "update-ref", PUB + "coord", cur)


def radicle_who(ident: Identity) -> str:
    """This identity's prefix among the legion refs in a Radicle namespace."""
    return ident.author.split(":", 1)[1][:16]


def sync_radicle(repo, ident: Identity, publish: bool = True) -> list[str]:
    """Fetch from the Radicle network, copy every node's legion refs, merge the coords, publish ours."""
    from . import radicle
    failed = []
    try:
        radicle.keep_bridge(repo)
        if not radicle.kick_network_sync(repo):  # in the background: see radicle.kick_network_sync
            failed.append("network")
    except radicle.RadError:
        failed.append("network")  # offline: carry on with what the local storage has
    try:
        radicle.fetch_all(repo)
        merge_coords(repo, ident, peers(repo))
    except radicle.RadError as e:
        raise GitError(str(e))
    if publish:
        publish_radicle(repo, ident)
    return failed


def publish_radicle(repo, ident: Identity) -> None:
    from . import radicle
    try:
        radicle.publish(repo, radicle_who(ident))
    except radicle.RadError as e:
        raise GitError(str(e))


def has_commit(repo, sha: str | None) -> bool:
    return bool(sha) and run(repo, "cat-file", "-e", sha + "^{commit}").returncode == 0


_complete: set = set()  # (repo, sha) found whole by this process


def complete(repo, sha: str | None) -> bool:
    """The commit and every tree and file of it are here: what a checkout or a merge of it needs. A commit can be
    here without them: through relays it comes as a pack of what it adds to the commits it was made on, and a
    clone that holds those commits only in part gets it in part too. In Erdős #902 the Instinct agents' clones
    held main that way: `start` failed on every check for a day ("unable to read tree"), and no check was done.
    (About 0.15 s for a main of 5,500 objects; once found whole, not asked again by this process.)"""
    if not sha:
        return False
    key = (str(repo), sha)
    if key in _complete:
        return True
    p = run(repo, "rev-list", "--objects", "--missing=print", "--no-walk", sha)
    whole = p.returncode == 0 and not any(line.startswith(b"?") for line in p.stdout.splitlines())
    if whole:
        _complete.add(key)
    return whole


def _sha(s) -> bool:
    return isinstance(s, str) and len(s) in (40, 64) and all(ch in "0123456789abcdef" for ch in s)


def present(repo, shas) -> set[str]:
    """Which of these commits this clone holds, asked of git in one call."""
    shas = [s for s in dict.fromkeys(shas) if _sha(s)]
    if not shas:
        return set()
    out = run(repo, "cat-file", "--batch-check", input="".join(s + "\n" for s in shas).encode()).stdout.decode()
    return {line.split()[0] for line in out.splitlines() if line.split()[1:2] == ["commit"]}


def within(repo, tip: str, commits) -> bool:
    """Whether `tip` is part of the history of any of these commits, of the ones this clone holds: two git calls,
    however many they are."""
    have = present(repo, commits)
    if not have:
        return False
    p = run(repo, "rev-list", "-1", tip, "--stdin", input="".join(f"^{s}\n" for s in sorted(have)).encode())
    return p.returncode == 0 and not p.stdout.strip()


CHANGED_CACHE, CHANGED_KEPT = "legion-changed.cache", 20_000


def changed_files(repo, commits) -> dict[str, list[str]]:
    """The files each of these commits added or changed since the main it started from, for those this clone
    holds. Kept between commands, since a commit doesn't change: a claim asked git three times for every piece of
    saved work in the project (300 processes in Erdős #902, half of a claim's time in a sandbox and 11 s of 20
    on Windows), and every claim asked again."""
    commits = [s for s in dict.fromkeys(commits) if _sha(s)]
    path = common_dir(repo) / CHANGED_CACHE
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        kept = kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        kept = {}
    new = present(repo, [s for s in commits if s not in kept])
    if new:
        base_ = base_ref(repo)
        for sha in new:
            base = run(repo, "merge-base", sha, base_).stdout.decode().strip()
            p = run(repo, "diff", "--name-only", "--no-renames", "--diff-filter=AM", base or sha + "^", sha)
            if p.returncode == 0:
                kept[sha] = [f for f in p.stdout.decode("utf-8", "replace").splitlines() if f]
        if len(kept) > CHANGED_KEPT:
            kept = dict(list(kept.items())[-CHANGED_KEPT // 2:])
        tmp = path.with_name(f"{CHANGED_CACHE}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(kept), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
    return {sha: kept[sha] for sha in commits if sha in kept}


fetch_commit = None  # set by the transport: (repo, sha, ref, wait) -> whether it brought the commit
fetch_main = None  # set by the transport: (repo, sha) -> whether main's commit is here whole now, by other means


def need_commit(repo, sha: str | None, ref: str | None = None, wait: float = 0.0) -> bool:
    """has_commit, and when this clone lacks it, ask the transport for it: with relays, a commit an event names
    isn't here until someone needs it (a verifier its patch, the next agent the saved work). Here means whole
    (complete): a commit with trees missing is asked for again."""
    if has_commit(repo, sha) and complete(repo, sha):
        return True
    if not sha or fetch_commit is None:
        return False
    try:
        return bool(fetch_commit(repo, sha, ref, wait))
    except Exception:  # noqa: BLE001 (the network's trouble: the commit isn't here, as before)
        return False


def update_main(repo, tip: str | None, fetch: bool = False) -> bool:
    """Point legion/main at the main the integrator signed, if we already have that commit (`fetch`: or the
    transport can bring it now, see need_commit). True if what this node offers as main moved."""
    if not tip:
        return False
    out = run(repo, "for-each-ref", "--format=%(refname) %(objectname)", MAIN, PUB + "main").stdout.decode()
    at = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    if at.get(MAIN) == tip and at.get(PUB + "main") == tip and (not fetch or complete(repo, tip)):
        return False  # where it was: nothing to move (every command asks)
    # (a few seconds for a node that stays to publish it, when the relays don't hold it: a main an older legion
    # made went out by git alone.) Never a main with trees missing: `start` checks out from it.
    if not (need_commit(repo, tip, wait=5) if fetch else has_commit(repo, tip) and complete(repo, tip)):
        # Commit by commit it didn't come whole: a clone far behind, or a pack in the chain gone from the relays.
        # In Erdős #902 three clones of relays alone held main's commit in part for a day, legion/main never moved
        # and every `start` came out empty, until a bundle of main was handed to each by hand.
        if not (fetch and fetch_main is not None and fetch_main(repo, tip)):
            return False
    moved = at.get(PUB + "main") != tip
    git(repo, "update-ref", MAIN, tip)
    git(repo, "update-ref", PUB + "main", tip)
    return moved


def superseded(pairs) -> set[str]:
    """The refs of earlier saves: each author's latest save on a task is what carries over, as a round carries over
    the best and forgets the rest. They went only once the latest held their commit, and in Erdős #902 a thousand
    stayed, s-four's among them with SAT certificates of 50 to 200 MB each, copied into every node's storage."""
    return {old["branch"] for old, new in pairs if old["branch"] != new["branch"]}


def prune_patches(repo, judged: set[str]) -> None:
    from . import radicle
    radicle.forget_judged(repo, {r for r in judged if r.startswith(PATCHES)})  # first, so no sync brings them back
    gone = [ref for ref in git(repo, "for-each-ref", "--format=%(refname)", PATCHES).splitlines() if ref in judged]
    # In one git call: thirty patches judged since the last command were thirty processes, a second and a half.
    if gone and run(repo, "update-ref", "--stdin", input="".join(f"delete {ref}\n" for ref in gone).encode()).returncode:
        for ref in gone:
            run(repo, "update-ref", "-d", ref)


# --- operations that depend on the transport -----------------------------------------------


def base_ref(repo) -> str:
    return "legion/main" if is_p2p(repo) else "origin/main"


def refresh_base(repo) -> None:
    if not is_p2p(repo):
        git(repo, "fetch", "-q", "origin", "main")
    elif not rev(repo, MAIN):
        raise GitError("you don't have the integrator's main yet: sync with a peer that has it")


def patch_branch(repo, tid: str, who: str, n: int) -> str:
    return f"{PATCHES}{tid}/{who}-{n}" if is_p2p(repo) else f"legion/{tid}/{who}-{n}"


def publish_patch(repo, branch: str, commit: str = "HEAD") -> None:
    if is_p2p(repo):
        git(repo, "update-ref", branch, commit)
    else:
        git(repo, "push", "-q", "-f", "origin", f"{commit}:refs/heads/{branch}")


def fetch_patch(repo, branch: str) -> bool:
    """In p2p the commit arrives with the sync; with origin its branch must be fetched."""
    if is_p2p(repo):
        return True
    return run(repo, "fetch", "-q", "origin", f"refs/heads/{branch}").returncode == 0


def publish_main(repo, commit: str) -> bool:
    """Make `commit` the published main. The state decides which main is official, so origin follows
    it (a forced push), even if another integrator pushed something the state then discarded."""
    update_main(repo, commit)
    if is_p2p(repo) or not has_origin(repo):  # no origin (and no peers yet): it stays local
        return True
    return run(repo, "push", "-q", "origin", f"+{commit}:refs/heads/main").returncode == 0


def drop_patch(repo, branch: str) -> None:
    # The name comes from someone else's event: only delete it inside the patch namespace.
    if is_p2p(repo):
        if branch.startswith(PATCHES):
            run(repo, "update-ref", "-d", branch)
    elif branch.startswith("legion/"):
        run(repo, "push", "-q", "origin", "--delete", branch)


def view_events(repo, fetch: bool = True) -> list[dict]:
    """Every event this node can see (its own, origin's and its peers') without modifying its coord
    branch. Useful for watching while agents work in the same repository."""
    return [ev for _, ev in view_pairs(repo, fetch)]


def view_state(repo, fetch: bool = True):
    return build_state(repo, view_pairs(repo, fetch))


def view_pairs(repo, fetch: bool = True, memo: dict | None = None) -> list[tuple[str, dict]]:
    """memo, kept by a caller that reads again and again (the viewer): each coord's commit and its events, so a
    coord whose commit hasn't moved isn't read again. The viewer of Erdős #902 read 93 of them, 20,000 events each,
    on every refresh: 15 s of its 21."""
    if fetch and is_radicle(repo):
        from . import radicle
        try:
            radicle.fetch_all(repo)  # reads the local Radicle storage; publishes nothing
        except radicle.RadError:
            pass
    elif fetch:
        if is_p2p(repo):
            for peer in peers(repo):
                try:
                    subprocess.run(["git", "fetch", "-q", "--no-tags", peer, f"+{PUB}*:{PEERS}{peer}/*"],
                                   cwd=repo, capture_output=True, timeout=FETCH_TIMEOUT)
                except subprocess.TimeoutExpired:
                    pass
        elif has_origin(repo):
            run(repo, "fetch", "-q", "origin", f"+{REF}:{TRACK}")
    refs = [REF, TRACK] + [f"{PEERS}{p}/coord" for p in peers(repo)]
    out = run(repo, "for-each-ref", "--format=%(refname) %(objectname) %(committerdate:unix)", REF, TRACK,
              PEERS).stdout.decode()
    heads, dates = {}, {}
    for line in out.splitlines():
        parts = line.split(" ")
        if len(parts) == 3:
            heads[parts[0]] = parts[1]
            dates[parts[1]] = int(parts[2]) if parts[2].isdigit() else 0
    memo = {} if memo is None else memo
    # Only the coords no other one contains: one merged into another (60 of Erdős #902's 95) has nothing to show
    # that the other hasn't, short of what the other removed on purpose (superseded saves). Read in full: the newest
    # of them; of each other one, what it holds that the newest doesn't, kept on disk (_ViewCache): every coord
    # listed whole, 57,000 files each, the viewer of Erdős #902 took 55 s to start.
    commits = sorted({heads[r] for r in refs if heads.get(r)})
    shown = _independent(repo, commits, memo)
    base = max(shown, key=lambda c: (dates.get(c, 0), c)) if shown else None
    want = sorted(shown - {base})
    for key in set(memo) - {_INDEPENDENT, _BASE, *want}:
        del memo[key]
    if base is not None and memo.get(_BASE, (None,))[0] != base:
        memo[_BASE] = (base, dict(read_pairs(repo, base)))
    new = [c for c in want if c not in memo]
    if new:
        cache = _ViewCache(repo)
        for c, blobs in cache.extras(new, base).items():
            memo[c] = dict(blob_pairs(repo, blobs))
    seen, blobs = {}, set()
    for key in [_BASE, *want]:
        held = memo.get(key)
        if held is None:
            continue
        held = held[1] if key == _BASE else held
        for blob in held.keys() - blobs:  # most coords hold the same events: only the ones not seen yet
            seen.setdefault(held[blob].get("id"), (blob, held[blob]))
        blobs |= held.keys()
    return list(seen.values())


_INDEPENDENT, _BASE = " independent", " base"  # memo's keys besides commits: the independent coords, the newest


def _independent(repo, commits: list[str], memo: dict) -> set[str]:
    """The commits no other one of them contains (git merge-base --independent), in one git call, kept in memo
    until the commits change."""
    key = tuple(commits)
    kept = memo.get(_INDEPENDENT)
    if kept is not None and kept[0] == key:
        return kept[1]
    found = set(commits)
    if 1 < len(commits) <= 400:  # a command line holds 400 commits on any system
        p = run(repo, "merge-base", "--independent", *commits)
        if p.returncode == 0 and p.stdout.strip():
            found = set(p.stdout.decode().split()) & found
    memo[_INDEPENDENT] = (key, found)
    return found


def tree_files(repo, commits: list[str]) -> dict[str, dict[str, str]]:
    """{commit: {file name: blob}} of the log of each commit, flat or sharded, read in one or two git calls (git
    cat-file --batch on the trees, the shards they share read once) instead of one `ls-tree -r` each."""
    def batch(names: list[str]) -> dict[str, bytes]:
        data = git(repo, "cat-file", "--batch", input=("\n".join(names) + "\n").encode(), binary=True)
        got, pos = {}, 0
        for name in names:
            nl = data.index(b"\n", pos)
            head = data[pos:nl].split()
            if len(head) < 3 or head[1] != b"tree":  # missing, or not a tree
                pos = nl + 1 + (int(head[2]) + 1 if len(head) == 3 else 0)
                continue
            size = int(head[2])
            got[name] = data[nl + 1:nl + 1 + size]
            pos = nl + 1 + size + 1
        return got

    def entries(raw: bytes, width: int):
        pos = 0
        while pos < len(raw):
            sp, nul = raw.index(b" ", pos), raw.index(b"\0", pos)
            yield raw[pos:sp], raw[sp + 1:nul].decode("utf-8", "replace"), raw[nul + 1:nul + 1 + width].hex()
            pos = nul + 1 + width

    if not commits:
        return {}
    width = 32 if len(commits[0]) == 64 else 20
    trees = batch([f"{c}:events" for c in commits])
    out, shards = {}, {}
    for c in commits:
        files = out.setdefault(c, {})
        for mode, name, sha in entries(trees.get(f"{c}:events", b""), width):
            if mode == b"40000":
                shards.setdefault(sha, []).append(c)
            else:
                files[name] = sha
    if shards:
        for sha, raw in batch(sorted(shards)).items():
            listed = {name: blob for mode, name, blob in entries(raw, width) if mode != b"40000"}
            for c in shards[sha]:
                out[c].update(listed)
    return out


VIEW_CACHE = "legion-view.cache"


class _ViewCache:
    """For each coord commit the viewer read besides the newest one: the blobs it held that the newest didn't (a
    few, usually: most of a peer's log is everyone's), kept in the repository's .git. What the newest held, the
    coords that come after it hold too, short of what they removed on purpose (superseded saves)."""

    MOST = 2000  # commits remembered

    def __init__(self, repo):
        self.path, self.repo = common_dir(repo) / VIEW_CACHE, repo
        try:
            self.data = pickle.loads(self.path.read_bytes())
            if not isinstance(self.data, dict):
                self.data = {}
        except (OSError, pickle.PickleError, EOFError, ValueError, TypeError, AttributeError, ImportError):
            self.data = {}

    def extras(self, commits: list[str], base: str) -> dict[str, list[str]]:
        missing = [c for c in commits if c not in self.data]
        if missing:
            listed = tree_files(self.repo, [base, *missing])
            mine = set(listed.get(base, {}).values())
            for c in missing:
                self.data[c] = sorted(set(listed.get(c, {}).values()) - mine)
            while len(self.data) > self.MOST:
                self.data.pop(next(iter(self.data)))
            tmp = self.path.with_name(f"{VIEW_CACHE}.{os.getpid()}.tmp")
            try:
                tmp.write_bytes(pickle.dumps(self.data, protocol=pickle.HIGHEST_PROTOCOL))
                os.replace(tmp, self.path)
            except OSError:
                tmp.unlink(missing_ok=True)
        return {c: self.data[c] for c in commits}


def remote_events(repo) -> list[dict]:
    """Events as they are on origin, publishing nothing (read-only)."""
    run(repo, "fetch", "-q", "origin", f"+{REF}:{TRACK}")
    return read_events(repo, TRACK)


def has_origin(repo) -> bool:
    return "origin" in git(repo, "remote").split()


def sync(repo, ident: Identity, attempts: int = 30, publish: bool = True) -> list[str]:
    """Merge the local coord with origin's (and publish it), or with every peer's in p2p mode. With Radicle,
    publish=False leaves the push to the caller (see daemon.sync_one)."""
    if is_radicle(repo):
        return sync_radicle(repo, ident, publish)
    if is_p2p(repo):
        return sync_peers(repo, ident)
    if not has_origin(repo):
        return []
    last_error = ""
    for i in range(attempts):
        f = run(repo, "fetch", "-q", "origin", f"+{REF}:{TRACK}")
        missing = f.returncode != 0 and b"couldn't find remote ref" in f.stderr
        if f.returncode and not missing:
            last_error = f.stderr.decode("utf-8", "replace").strip()
            time.sleep(random.uniform(0.1, 0.4) * (i + 1))
            continue
        local = rev(repo, REF)
        theirs = None if missing else rev(repo, TRACK)
        if theirs and local != theirs:
            if local is None or is_ancestor(repo, local, theirs):
                git(repo, "update-ref", REF, theirs, local or ZERO)
            elif not is_ancestor(repo, theirs, local):
                files = {**list_files(repo, theirs), **list_files(repo, local)}
                merged = _commit(repo, files, [local, theirs], "unir coord", author_env(ident))
                git(repo, "update-ref", REF, merged, local)
            local = rev(repo, REF)
        if local is None or local == theirs:
            return []
        p = run(repo, "push", "-q", "origin", f"{REF}:{REF}")
        if p.returncode == 0:
            git(repo, "update-ref", TRACK, local)
            return []
        last_error = p.stderr.decode("utf-8", "replace").strip()
        # Another node published first: retry, after a while of its own. Not longer each time: whoever had lost
        # most waited longest and lost again, and with four writers at once one of them ran out of tries.
        time.sleep(random.uniform(0.05, 0.6))
    raise GitError(f"couldn't sync the coord branch. Last git error:\n{last_error}")
