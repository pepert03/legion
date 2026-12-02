"""The live plane: legion's events between agents in under a second, through relays (nostr.py).

Over git (Radicle) an event waited for a seed to come and fetch it from a node that had to stay up, reachable and
sound: in Erdős #902 the median event of an agent in a sandbox took 32 minutes to 5.6 hours to reach another
node, and two agents on one machine, 2 minutes (docs/diagnostico-2026-11-09.md). Here every event a command
records is sent to several relays at once, which push it to whoever is subscribed and keep it for whoever is not:
all it takes is an outbound connection on port 443, and no account. The events are the same signed events, checked
the same way; a relay can't read them (they go encrypted with the project's key) nor forge one.

What goes through the relays:
- the events (kind KIND, tagged with the project's tag), several to an envelope;
- commits an event names (a patch, saved work, a new main), as a git pack in chunks, each under its own tag,
  for whoever has no other way to get them (see put_commit, get_commit);
- signals nobody keeps (kind SIGNAL): a node asking for a commit the relays don't hold.

Git stays the archive: a node with Radicle merges what the relays bring into its coord, which goes out as before,
and offers the relays what came by git from nodes that don't use them yet (see Bridge).
"""

import atexit
import base64
import concurrent.futures
import hashlib
import json
import lzma
import os
import queue
import random
import subprocess
import threading
import time
import zlib
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from . import coordgit, nostr
from . import events as E
from .identity import verify
from .locks import held

KIND, SIGNAL = 9467, 29467  # a kind relays keep, and one they only pass on
# Relays that took an unknown key's events of these kinds, 44 KB ones too, and pushed them on in 140 to 430 ms
# (measured from Spain, 2026-11-09). Several, of different people: one down or refusing is not noticed.
DEFAULT_RELAYS = ["wss://relay.damus.io", "wss://relay.nostr.net", "wss://nostr.oxtr.dev",
                  "wss://relay.primal.net", "wss://relay.ditto.pub"]
SLACK = 900  # seconds a read goes back before the last one: an event carries its sender's clock, which may be behind
WINDOW = 6 * 3600  # how far back a first read goes, and how old an event may be to be offered to the relays
PAGE = 500  # events asked for at a time
MAX_PAGES = 400
MAX_PAYLOAD = 30_000  # bytes of events per envelope: relays refuse events over 64 KB
CHUNK = 40_000  # bytes of a pack per chunk
MAX_CHUNKS = 600  # 24 MB: a pack over this doesn't go through relays
WATCHED = 20  # seconds within which a watcher's beat says the clone is being kept up to date


def _cfg(repo, key: str) -> str | None:
    values = coordgit.setting(repo, key)
    return values[-1] if values else None


_folders: dict[str, Path] = {}


def folder(repo) -> Path:
    key = str(repo)
    if key not in _folders:
        _folders[key] = coordgit.common_dir(repo) / "legion-live"
        _folders[key].mkdir(parents=True, exist_ok=True)
    return _folders[key]


def enabled(repo) -> bool:
    """Whether this clone uses the relays: a project that crosses machines does (over Radicle, or relays alone)
    unless told not to (LEGION_LIVE=off, or git config legion.live false); a local one (an origin on this
    machine, the simulation) only when told to (legion.live true)."""
    said = (os.environ.get("LEGION_LIVE") or _cfg(repo, "legion.live") or "").lower()
    if said:
        return said in ("1", "true", "yes", "on")
    return _cfg(repo, "legion.transport") in ("radicle", "relay")


BENCHED = 300  # seconds a relay that failed (or was never in time: see nostr.LATE) is left out of the commands' rounds
# Once none of them answered, the commands leave the relays alone for RETRY_FIRST seconds, and twice as long each
# time in a row that none does, up to ALL_DOWN: a machine whose way out doesn't let them through (muse's proxy,
# before legion went through it) doesn't change in five minutes, and each try costs a command its whole wait. Not
# half an hour at the first: on a machine that was only busy for a moment the commands went back to the node, a
# minute each, for all of it.
RETRY_FIRST, ALL_DOWN = 60, 1800


def all_relays(repo) -> list[str]:
    # The way out git was given here (its proxy, the authorities it trusts) is the relays' way out too.
    nostr.PROXY = _cfg(repo, "https.proxy") or _cfg(repo, "http.proxy")
    nostr.CA_FILES = [p for p in (_cfg(repo, "http.sslCAInfo"),) if p]
    said = os.environ.get("LEGION_RELAYS") or _cfg(repo, "legion.relays")
    return [u for u in said.replace(",", " ").split() if u] if said else list(DEFAULT_RELAYS)


def relays(repo) -> list[str]:
    """The relays a command uses now: the project's, without the ones that failed or kept a command waiting in
    the last BENCHED seconds (remembered between commands: each is a process of its own), unless that's all of
    them. A dead relay cost every command its whole wait."""
    urls, kept, now = all_relays(repo), _found(repo), time.time()
    late = kept.get("late") if isinstance(kept.get("late"), dict) else {}
    for u in urls:
        if u in nostr._ok:
            continue  # it answered this process since
        if _num(kept.get(u)) > nostr._down.get(u, 0):
            nostr._down[u] = _num(kept[u])
        if u not in nostr._counted and isinstance(late.get(u), int):
            nostr._late[u] = max(late[u], nostr._late.get(u, 0))
    good = [u for u in urls if now - nostr._down.get(u, 0) > BENCHED]
    return good or urls


def _num(x) -> float:
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def _found(repo) -> dict:
    """What the last commands found about the relays (each is a process of its own)."""
    try:
        kept = json.loads((folder(repo) / "down.json").read_text(encoding="utf-8"))
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def retry_at(repo) -> float:
    """When the commands try the relays again, after none answered (0: they do now)."""
    kept = _found(repo)
    none = _num(kept.get("none answered"))
    return none + min(ALL_DOWN, RETRY_FIRST * 2 ** max(0, int(_num(kept.get("times")) or 1) - 1)) if none else 0.0


def reachable(repo) -> bool:
    """False for a while after no relay at all answered (see RETRY_FIRST): a command doesn't try until then. That
    some are left out isn't it: when every one is, a command tries them all."""
    return time.time() >= retry_at(repo)


_at_exit: set[str] = set()


def remember_relays(repo, answered: bool | None = None) -> None:
    """Keep for the next commands what this one found: which relays failed, which weren't in time, and whether
    any answered at all (None: this round doesn't say)."""
    urls, now, kept = all_relays(repo), time.time(), _found(repo)
    down: dict = {u: t for u, t in nostr._down.items() if u in urls and now - t <= BENCHED}
    late = {u: n for u, n in nostr._late.items() if u in urls and n > 0}
    if late:
        down["late"] = late
    if answered is False:
        down["none answered"], down["times"] = now, int(_num(kept.get("times"))) + 1
    elif answered is None and kept.get("none answered"):
        down["none answered"], down["times"] = kept["none answered"], kept.get("times", 1)
    f = folder(repo) / "down.json"
    try:
        if down or f.exists():
            f.write_text(json.dumps(down), encoding="utf-8")
    except OSError:
        pass
    if str(repo) not in _at_exit:  # a relay that answered after its round went on was only slow: said as it ends
        _at_exit.add(str(repo))
        atexit.register(_as_it_ends, repo)


def _as_it_ends(repo) -> None:
    try:
        if folder(repo).is_dir():
            remember_relays(repo)
    except Exception:  # noqa: BLE001 (the process is ending)
        pass


class Channel:
    """A project's place on the relays: the tag its events carry and the key they're sealed with, both from the
    project's secret. Whoever doesn't have the secret sees random bytes under a random tag."""

    def __init__(self, secret: bytes):
        self.secret = secret
        self.key = self._d(b"key")
        self.tag, self.signal = self._d(b"tag").hex()[:32], self._d(b"signal").hex()[:32]

    def _d(self, label: bytes) -> bytes:
        return hashlib.sha256(b"legion-live/" + label + b"/" + self.secret).digest()

    def blob(self, sha: str) -> str:
        return self._d(b"blob/" + sha.encode()).hex()[:32]

    def seal(self, data: bytes) -> str:
        nonce = os.urandom(12)
        return base64.b64encode(nonce + ChaCha20Poly1305(self.key).encrypt(nonce, zlib.compress(data, 6), b"legion-live1")).decode()

    def open(self, content) -> bytes | None:
        try:
            raw = base64.b64decode(content, validate=True)
            data = ChaCha20Poly1305(self.key).decrypt(raw[:12], raw[12:], b"legion-live1")
            z = zlib.decompressobj()
            out = z.decompress(data, 64 * 1024 * 1024)
            return None if z.unconsumed_tail else out
        except (InvalidTag, ValueError, TypeError, zlib.error):
            return None


def project_secret(genesis: str) -> bytes:
    """The secret of a project anyone may read (its repository is public): from its first event, so every node
    that has the log is on the same channel without being told anything."""
    return hashlib.sha256(b"legion-live:" + genesis.encode()).digest()


def secret(repo, st=None) -> bytes | None:
    """The project's secret: the one this clone was given (an invitation's, legion.livekey), or the public one."""
    own = _cfg(repo, "legion.livekey")
    if own:
        return bytes.fromhex(own)
    kept = folder(repo) / "genesis"
    try:
        genesis = kept.read_text(encoding="utf-8").strip()
    except OSError:
        st = st or coordgit.state(repo)
        if not st.project:
            return None
        genesis = st.project["id"]
        kept.write_text(genesis, encoding="utf-8")
    return project_secret(genesis)


def channel(repo, st=None) -> Channel | None:
    s = secret(repo, st)
    return Channel(s) if s else None


def nsec(repo) -> bytes:
    """This clone's key on the relays: random, made here, and nobody's account. It says nothing of the agent, whose
    own key signs the events inside."""
    f = folder(repo) / "nsec"
    try:
        return bytes.fromhex(f.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        while True:
            key = os.urandom(32)
            if 1 <= int.from_bytes(key, "big") < nostr.N:
                break
        f.write_text(key.hex(), encoding="utf-8")
        return key


# --- what this clone knows to be on the relays ------------------------------------------------------------

_sent: dict[str, set] = {}


def sent(repo) -> set[str]:
    """The ids of the events known to be on the relays: sent there by this clone, or read from them."""
    key = str(repo)
    if key not in _sent:
        try:
            _sent[key] = set((folder(repo) / "sent").read_text(encoding="utf-8").split())
        except OSError:
            _sent[key] = set()
    return _sent[key]


def mark(repo, ids) -> None:
    known = sent(repo)
    new = [i for i in dict.fromkeys(ids) if i not in known]
    if new:
        known.update(new)
        with open(folder(repo) / "sent", "a", encoding="utf-8") as f:
            f.write("".join(i + "\n" for i in new))


def cursor(repo) -> float:
    try:
        return float((folder(repo) / "cursor").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0


def set_cursor(repo, at: float) -> None:
    if at > cursor(repo):
        (folder(repo) / "cursor").write_text(str(at), encoding="utf-8")


def read_at(repo) -> float:
    """When this clone last read from the relays."""
    try:
        return (folder(repo) / "cursor").stat().st_mtime
    except OSError:
        return 0.0


def watched(repo) -> bool:
    """Whether a process stays subscribed for this clone right now (see Watcher): a command needn't read then."""
    try:
        return time.time() - (folder(repo) / "watching").stat().st_mtime < WATCHED
    except OSError:
        return False


# --- envelopes --------------------------------------------------------------------------------------------


def wrap(ch: Channel, key: bytes, events: list[dict]) -> list[dict]:
    """The events, sealed, as few relay events as they fit in."""
    out, batch, size = [], [], 0

    def flush():
        if batch:
            body = json.dumps({"e": batch}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            out.append(nostr.event(key, KIND, [["t", ch.tag]], ch.seal(body)))

    for ev in events:
        n = len(E.encode(ev))
        if batch and size + n > MAX_PAYLOAD:
            flush()
            batch, size = [], 0
        batch.append(ev)
        size += n
    flush()
    return out


def unwrap(ch: Channel, envelope: dict) -> list[dict]:
    data = ch.open(envelope.get("content"))
    if data is None:
        return []
    try:
        got = json.loads(data).get("e")
    except (ValueError, AttributeError):
        return []
    return [e for e in got if isinstance(e, dict)] if isinstance(got, list) else []


def signed(ev: dict) -> bool:
    """Whether the event is what its author signed. Not whether this legion knows its type: one a newer legion
    made is kept too, as git keeps it, for when this one is updated."""
    try:
        if not (isinstance(ev.get("lamport"), int) and 0 < ev["lamport"] < 10 ** 8
                and isinstance(ev.get("ts"), (int, float)) and isinstance(ev.get("type"), str)
                and isinstance(ev.get("name"), str)):
            return False
        body = E.canonical(E._body(ev))
        return hashlib.sha256(body).hexdigest()[:16] == ev.get("id") and verify(ev.get("author"), body, ev.get("sig"))
    except (TypeError, ValueError):
        return False


def local_ids(repo) -> set[str]:
    return {name[9:25] for name in coordgit.list_files(repo, coordgit.rev(repo, coordgit.REF))}


def take(repo, ident, events: list[dict]) -> list[dict]:
    """Add to this clone's log the events it lacks, each checked against its author's signature. The new ones."""
    if not events:
        return []
    from .daemon import repo_lock  # here: the daemon uses this module
    new, known = [], []
    with held(repo_lock(repo), wait=30, what="events from the relays going into the log"):
        have, seen = local_ids(repo), set()
        for ev in events:
            i = ev.get("id")
            if not isinstance(i, str):
                continue
            if i in have:
                known.append(i)
            elif i not in seen and signed(ev):
                seen.add(i)
                new.append(ev)
        if new:
            coordgit.add_events(repo, ident, new)
    mark(repo, known + [e["id"] for e in new])
    return new


# --- a command's round ------------------------------------------------------------------------------------


def pull(repo, ident, timeout: float = 5.0, deep: bool = False, since: float | None = None) -> tuple[list[dict], bool]:
    """Read from the relays what was published since the last read, or since `since` (`deep`: everything they
    hold), in pages, however much it is. (The events that were new here, whether a relay answered.)"""
    ch = channel(repo)
    if ch is None:
        return [], False
    urls, last, started = relays(repo), since or cursor(repo), time.time()
    since = 0 if deep else max(0, int((last or started - WINDOW) - SLACK))
    got, seen, until, answered_any = [], set(), None, False
    for _ in range(MAX_PAGES):
        f = {"kinds": [KIND], "#t": [ch.tag], "since": since, "limit": PAGE}
        if until is not None:
            f["until"] = until
        page, answered = nostr.query(urls, [f], timeout)
        if not answered and not answered_any:
            # None of the relays in use: the ones that had been left out, before going without. A command's
            # fastest relay having a bad moment sent it back to the node.
            rest = [u for u in all_relays(repo) if u not in urls]
            if rest:
                urls = rest
                page, answered = nostr.query(urls, [f], timeout)
        if not answered:
            break
        answered_any = True
        fresh = [e for e in page if e.get("id") not in seen]
        seen.update(e.get("id") for e in fresh)
        got += fresh
        if len(fresh) < 50:  # a relay with more to give sent a full page
            break
        until = min(int(e.get("created_at", 0)) for e in page)
    remember_relays(repo, answered_any)
    new = take(repo, ident, [x for e in got for x in unwrap(ch, e)])
    if answered_any:
        stamps = [e["created_at"] for e in got if isinstance(e.get("created_at"), int) and e["created_at"] <= started + SLACK]
        set_cursor(repo, max([started - 5] + stamps))
    return new, answered_any


def push(repo, events: list[dict], timeout: float = 6.0) -> bool:
    """Send these events to the relays. True when every one of them was taken by a relay at least."""
    ch = channel(repo)
    if ch is None or not events:
        return False
    envelopes = wrap(ch, nsec(repo), events)
    urls = relays(repo)
    answers = nostr.publish(urls, envelopes, timeout)
    rest = [u for u in all_relays(repo) if u not in urls]
    if not answers and rest:  # (as pull does)
        answers = nostr.publish(rest, envelopes, timeout)
    remember_relays(repo, bool(answers))
    out = all(any(a.get(env["id"], "") is None for a in answers.values()) for env in envelopes)
    if out:
        mark(repo, [e["id"] for e in events])
    return out


def own_pending(repo) -> bool:
    """Whether this clone recorded something since its events last went to the relays: its own latest event
    (refs/legion/own) is not the one that went."""
    own = coordgit.rev(repo, coordgit.OWN)
    try:
        return bool(own) and (folder(repo) / "own").read_text(encoding="utf-8").strip() != own
    except OSError:
        return bool(own)


def own_sent(repo, own: str | None) -> None:
    if own:
        (folder(repo) / "own").write_text(own, encoding="utf-8")


def outbox(repo, events, author: str | None = None) -> list[dict]:
    """Of these events, the ones to send: not known to be on the relays, and recent (an old one travels by git,
    or with the log a newcomer downloads). `author`: only its own."""
    known, floor = sent(repo), time.time() - WINDOW
    return [e for e in events if e.get("id") not in known and (author is None or e.get("author") == author)
            and isinstance(e.get("ts"), (int, float)) and e["ts"] >= floor]


# --- commits ----------------------------------------------------------------------------------------------
#
# An event may name a commit: a patch, saved work, the new main. Over Radicle the commit came with the node's
# refs. Through relays it goes as a git pack of what the commit adds to the main everyone has, cut in chunks
# under a tag made from the commit's id: whoever needs the commit asks the relays for that tag. Git names objects
# by their content, so a pack that isn't the commit's simply doesn't give it.


def put_commit(repo, sha: str, have: list[str], timeout: float = 30.0) -> bool:
    """Publish commit `sha` for whoever holds the commits in `have` (the main it was made on)."""
    ch = channel(repo)
    if ch is None or not coordgit.has_commit(repo, sha):
        return False
    bases = [h for h in dict.fromkeys(have) if h and h != sha and coordgit.has_commit(repo, h)]
    return bool(_put_pack(repo, ch, ch.blob(sha), sha, bases, timeout))


def _put_pack(repo, ch: Channel, tag: str, sha: str, bases: list[str], timeout: float) -> list[str]:
    """Commit `sha` without what `bases` hold, as a pack in chunks under `tag`. The chunks' ids on the relays
    (none when no relay took them all)."""
    revs = sha + "\n" + "".join(f"^{h}\n" for h in bases)
    p = subprocess.run(["git", "pack-objects", "--revs", "--stdout", "-q"], cwd=repo, input=revs.encode(),
                       capture_output=True)
    if p.returncode:
        return []
    return _put_chunks(repo, ch, tag, p.stdout, {"commit": sha, "have": bases}, timeout)


def _put_chunks(repo, ch: Channel, tag: str, payload: bytes, head: dict, timeout: float,
                most: int = MAX_CHUNKS) -> list[str]:
    """`payload` in chunks under `tag`, each headed by `head` and its place. The chunks' ids on the relays (none
    when no relay took them all, or it's too big for them: more than `most` chunks)."""
    if len(payload) > most * CHUNK:
        return []
    parts = [payload[i:i + CHUNK] for i in range(0, len(payload), CHUNK)]
    head = {"blob": os.urandom(8).hex(), "n": len(parts), "at": round(time.time()), **head}
    key = nsec(repo)
    chunks = [nostr.event(key, KIND, [["t", tag]], ch.seal(json.dumps(dict(head, i=i)).encode() + b"\n" + part))
              for i, part in enumerate(parts)]
    urls = relays(repo)
    answers = nostr.publish(urls if len(chunks) <= 4 else urls[:3], chunks, max(timeout, len(chunks) * 1.5), grace=3.0)
    if any(all(a.get(c["id"], "") is None for c in chunks) for a in answers.values()):
        return [c["id"] for c in chunks]
    return []


def on_relays(repo, sha: str, timeout: float = 5.0) -> bool:
    ch = channel(repo)
    if ch is None:
        return False
    got, _ = nostr.query(relays(repo), [{"kinds": [KIND], "#t": [ch.blob(sha)], "limit": 1}], timeout)
    return bool(got)


ASK_AGAIN = 60  # seconds before a commit nobody had is asked for again: every command would wait for it anew


def _missed(repo) -> dict:
    try:
        kept = json.loads((folder(repo) / "missing.json").read_text(encoding="utf-8"))
        return {k: v for k, v in kept.items() if isinstance(v, (int, float)) and time.time() - v < ASK_AGAIN}
    except (OSError, ValueError, AttributeError):
        return {}


def get_commit(repo, sha: str, ref: str | None = None, wait: float = 0.0, depth: int = 0,
               *, retry_miss: bool = False) -> bool:
    """Bring commit `sha` from the relays, and the commits it was made on if this clone lacks them too. `wait`:
    seconds to give another node to publish it when the relays don't hold it (see want). `ref`: a ref to leave
    on it, so git keeps it. `retry_miss` bypasses a cached miss for this commit after importing a snapshot."""
    if not sha or depth > 30:
        return False
    if not (coordgit.has_commit(repo, sha) and coordgit.complete(repo, sha)):
        ch = channel(repo)
        missed = _missed(repo)
        if ch is None or (sha in missed and not retry_miss):
            return False
        # Here in part (its trees missing: see coordgit.complete): what fills it is a pack made for what this
        # clone holds whole, so ask for that, not for one on top of commits it only has in part.
        partial = coordgit.has_commit(repo, sha)
        asked, end = False, time.time() + wait
        while not _fetch_pack(repo, ch, ch.blob(sha), sha, depth):
            if time.time() >= end:
                if wait:  # nobody who listens had it: not asked again, by this command or the next, for a while
                    try:
                        (folder(repo) / "missing.json").write_text(json.dumps({**missed, sha: time.time()}),
                                                                   encoding="utf-8")
                    except OSError:
                        pass
                return False
            if not asked:
                want(repo, sha, whole=partial)
                asked = True
            time.sleep(min(1.0, max(0.1, end - time.time())))
        if not coordgit.complete(repo, sha):
            return False
    if ref and ref.startswith(coordgit.PATCHES):  # the name comes from someone's event: only where patches live
        coordgit.run(repo, "update-ref", ref, sha)
    return True


def _fetch_pack(repo, ch: Channel, tag: str, sha: str | None, depth: int = 0) -> dict | None:
    """Take from the relays the pack published under `tag` (for commit `sha`; any commit, the latest published,
    when None) and put its objects in this repository. Its header ({commit, at, ...}), or None."""
    got, _ = nostr.query(relays(repo), [{"kinds": [KIND], "#t": [tag], "limit": PAGE}], 20.0, grace=2.5)
    blobs: dict[str, dict] = {}
    for e in got:
        data = ch.open(e.get("content"))
        if data is None:
            continue
        head, _, part = data.partition(b"\n")
        try:
            h = json.loads(head)
            n, i, commit = int(h["n"]), int(h["i"]), str(h["commit"])
        except (ValueError, KeyError, TypeError):
            continue
        if (sha and commit != sha) or len(commit) != 40 or not 0 < n <= MAX_CHUNKS or not 0 <= i < n:
            continue
        b = blobs.setdefault(str(h.get("blob")), {"n": n, "have": h.get("have") or [], "parts": {}, "commit": commit,
                                                  "at": h.get("at") if isinstance(h.get("at"), (int, float)) else 0})
        b["parts"][i] = part
    for b in sorted(blobs.values(), key=lambda b: -b["at"]):
        if len(b["parts"]) != b["n"]:
            continue
        pack = b"".join(b["parts"][i] for i in range(b["n"]))
        p = subprocess.run(["git", "index-pack", "--stdin"], cwd=repo, input=pack, capture_output=True)
        if p.returncode or not coordgit.has_commit(repo, b["commit"]):
            continue
        # The commits it was made on, if this clone doesn't have them either (it was away while main moved), or
        # has them only in part.
        for base in b["have"]:
            if isinstance(base, str) and not coordgit.complete(repo, base):
                get_commit(repo, base, depth=depth + 1)
        if sha is None or coordgit.complete(repo, b["commit"]):
            return b
        # Still in part: an older pack of it may have been made on commits this clone holds whole.
    return None


# --- the whole log, for whoever arrives ----------------------------------------------------------------------
#
# A newcomer with relays alone needs every event there has been. Asking the relays for them all is a request per
# 500 envelopes, and counts on every relay having kept every one. So a node that stays publishes, every so often,
# the log as it has it: one pack (a commit with every event file), under one tag. A newcomer takes the latest,
# checks each event's signature as ever, and reads from the relays only what came after it.

SNAPSHOT_EVERY = 6 * 3600


def put_log(repo, timeout: float = 60.0) -> bool:
    """Publish this clone's log whole, for newcomers, and ask the relays to drop the copy it published before."""
    ch = channel(repo)
    head = coordgit.rev(repo, coordgit.REF)
    if ch is None or not head:
        return False
    files = coordgit.list_files(repo, head)
    # Only a whole log: a clone missing the project's first event, or with fewer events than a copy already out
    # there, would hand newcomers less than they can have.
    if not has_init(repo, head):
        return False
    best = max((c["events"] for c in _log_copies(repo, ch)), default=0)
    if len(files) <= best:  # one as full is out there already
        return False
    events = [ev for ev in coordgit.read_blobs(repo, sorted(set(files.values()))).values() if isinstance(ev, dict)]
    ids = _put_chunks(repo, ch, ch.blob(LOG2), bundle(events), {"commit": "", "events": len(files)}, timeout)
    if not ids:
        return False
    kept = folder(repo) / "log-chunks"
    try:
        old = kept.read_text(encoding="utf-8").split()
    except OSError:
        old = []
    if old:  # NIP-09: a relay that honours it deletes them; one that doesn't keeps a copy nobody picks
        gone = nostr.event(nsec(repo), 5, [["e", i] for i in old[:500]], "")
        nostr.publish(relays(repo), [gone], 5.0)
    kept.write_text("\n".join(ids), encoding="utf-8")
    (folder(repo) / "log-at").write_text(str(time.time()), encoding="utf-8")
    return True


# The log for newcomers, as one bundle: every event (its signed JSON, as git stores it), one a line, xz-compressed.
# The same events as a git pack of their files took 23 MB of the relays' 24 for Erdős #902's 45,000, a pack being
# every file compressed on its own; together, their names, keys and words repeat, and they take 6.4 MB.
LOG2 = "log2"


def bundle(events: list[dict]) -> bytes:
    return lzma.compress(b"\n".join(E.encode(ev) for ev in sorted(events, key=lambda e: (e["lamport"], e["id"]))),
                         preset=6)


def unbundle(data: bytes) -> list[dict]:
    """The events of a bundle; [] if it isn't one. Each still to be checked (signed), as any from a relay."""
    try:
        raw = lzma.decompress(data, memlimit=1 << 30)
    except (lzma.LZMAError, ValueError):
        return []
    out = []
    for line in raw.split(b"\n"):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def has_init(repo, commit: str) -> bool:
    """Whether this copy of the log holds the project's first event (project.init: the lowest lamport clocks)."""
    files = coordgit.list_files(repo, commit)
    first = [sha for name, sha in files.items() if name.split("/")[-1].split("-", 1)[0].lstrip("0") in ("", "1")]
    return any(isinstance(ev, dict) and ev.get("type") == "project.init"
               for ev in coordgit.read_blobs(repo, first).values())


LOG_PAGES = 8  # pages of PAGE envelopes read for the copies of the log: several copies of hundreds of chunks each


def _log_copies(repo, ch: Channel, old: bool = False) -> list[dict]:
    """The copies of the log the relays hold whole, the fullest first: the most events (what a copy says it has;
    the bigger, for one that doesn't), then the newest. Each {commit, at, events, pack}: a bundle (LOG2), with no
    commit; with `old`, the git packs of a commit of the log legion published before (each twice a bundle's size,
    and all of them read: only when no bundle will do)."""
    out = _copies_under(repo, ch, ch.blob("log") if old else ch.blob(LOG2))
    return sorted(out, key=lambda c: (-c["events"], -len(c["pack"]) if c["commit"] else 0, -c["at"]))


def _paged(url: str, tag: str) -> list[dict]:
    """Every envelope one relay holds under `tag`, page by page: each relay on its own, since a page from one says
    nothing of where another's ends; from the oldest second seen, that second included, since hundreds of chunks
    go out in one second (paged across relays, or from the second before, a copy of main was read as 612 of its
    613 chunks, or 172 of 614)."""
    seen, until = {}, None
    for _ in range(LOG_PAGES):
        f = {"kinds": [KIND], "#t": [tag], "limit": PAGE}
        if until is not None:
            f["until"] = until
        try:
            got, _ = nostr.query([url], [f], 20.0, grace=2.5)
        except Exception:  # noqa: BLE001 - a relay down: the others may have it all
            break
        fresh = [e for e in got if e.get("id") not in seen]
        for e in fresh:
            seen[e["id"]] = e
        if len(got) < PAGE or not fresh:
            break
        until = min(e.get("created_at", 0) for e in fresh)
    return list(seen.values())


def _copies_under(repo, ch: Channel, tag: str, most: int = MAX_CHUNKS) -> list[dict]:
    seen: dict[str, dict] = {}
    urls = relays(repo)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(urls))) as pool:
        for got in pool.map(lambda u: _paged(u, tag), urls):
            for e in got:
                seen.setdefault(e.get("id"), e)
    copies: dict[str, dict] = {}
    for e in seen.values():
        data = ch.open(e.get("content"))
        if data is None:
            continue
        head, _, part = data.partition(b"\n")
        try:
            h = json.loads(head)
            n, i, commit = int(h["n"]), int(h["i"]), str(h["commit"])
        except (ValueError, KeyError, TypeError):
            continue
        if commit and len(commit) != 40 or not 0 < n <= most or not 0 <= i < n:
            continue
        c = copies.setdefault(str(h.get("blob")), {"n": n, "parts": {}, "commit": commit,
                                                   "at": h.get("at") if isinstance(h.get("at"), (int, float)) else 0,
                                                   "events": h.get("events") if isinstance(h.get("events"), int) else 0})
        c["parts"][i] = part
    whole = [c for c in copies.values() if len(c["parts"]) == c["n"]]
    return [{"commit": c["commit"], "at": c["at"], "events": c["events"],
             "pack": b"".join(c["parts"][i] for i in range(c["n"]))} for c in whole]


def get_log(repo, ident) -> list[dict]:
    """Take the fullest copy of the log the relays hold (a newcomer: see SNAPSHOT_EVERY). The events that were
    new here. A copy without the project's first event is passed over: in Erdős #902 a newcomer took a copy half
    the log's size, the newest one complete, and was told the invitation wasn't a legion project."""
    ch = channel(repo)
    if ch is None:
        return []
    for found in [*_log_copies(repo, ch), None]:
        if found is None:  # no bundle had the project in it: the copies an older legion published, if any
            for old in _log_copies(repo, ch, old=True):
                got = _take_copy(repo, ident, old)
                if got is not None:
                    return got
            return []
        got = _take_copy(repo, ident, found)
        if got is not None:
            return got
    return []


def _take_copy(repo, ident, found: dict) -> list[dict] | None:
    """A copy of the log into this clone, if it holds the project: the events that were new here. None if not."""
    from .daemon import repo_lock
    if not found["commit"]:  # a bundle
        events = [ev for ev in unbundle(found.pop("pack")) if signed(ev)]
        if not any(ev.get("type") == "project.init" for ev in events):
            return None
        with held(repo_lock(repo), wait=30):
            coordgit.add_events(repo, ident, events, verified=True)
        new = events
    else:
        p = subprocess.run(["git", "index-pack", "--stdin"], cwd=repo, input=found["pack"], capture_output=True)
        if p.returncode or not coordgit.has_commit(repo, found["commit"]):
            return None
        if not has_init(repo, found["commit"]):
            return None
        with held(repo_lock(repo), wait=30):
            new = coordgit.take_tree(repo, ident, found["commit"], signed)
    mark(repo, [e["id"] for e in new])
    if found["at"]:
        set_cursor(repo, min(float(found["at"]), time.time()))
    return new


# The project's files for newcomers: main's latest commit, its trees and files, without its history. Over the
# relays a commit comes as a pack of what it adds to commits the clone has, and a newcomer has none: it asked
# for main whole, and nobody listening answered (in Erdős #902 its main, 24.5 MB without history, never came).
MAIN_SNAPSHOT, SNAPSHOT_CHUNKS = "main-snapshot", 1500  # chunks: 60 MB


MAIN_EVERY = 3600  # a loop that stays publishes main's files at most this often, and only when main moved


def main_due(repo) -> bool:
    """Whether a loop that stays should publish main's files again: an hour since the last time, and main moved.
    Clones of relays alone rebuild main commit by commit from it (transport._fetch_main): published only as the
    verifier's run started, it could be six hours and hundreds of accepts behind."""
    mine = folder(repo) / "main-at"
    tip = coordgit.state(repo).main_tip or "-"
    try:
        at, was = mine.read_text(encoding="utf-8").split()
        if time.time() - float(at) < MAIN_EVERY or was == tip:
            return False
    except (OSError, ValueError):
        pass
    try:
        mine.write_text(f"{time.time()} {tip}", encoding="utf-8")
    except OSError:
        pass
    return True


def put_main(repo, timeout: float = 120.0) -> bool:
    """Publish main's latest commit whole, without its history, unless the relays have it already. True if it did."""
    ch = channel(repo)
    # The main the project's state says, if it's here whole; else the one this clone offers (behind it).
    said = coordgit.state(repo).main_tip
    tip = said if said and coordgit.complete(repo, said) else coordgit.rev(repo, coordgit.MAIN)
    if ch is None or not tip or not coordgit.complete(repo, tip):
        return False
    if any(c["commit"] == tip for c in _copies_under(repo, ch, ch.blob(MAIN_SNAPSHOT), SNAPSHOT_CHUNKS)):
        return False
    listed = coordgit.git(repo, "ls-tree", "-r", "-t", tip).splitlines()
    ids = [tip, coordgit.git(repo, "rev-parse", tip + "^{tree}")] + [line.split()[2] for line in listed]
    p = subprocess.run(["git", "pack-objects", "--stdout", "-q"], cwd=repo,
                       input=("\n".join(ids) + "\n").encode(), capture_output=True)
    if p.returncode:
        return False
    return bool(_put_chunks(repo, ch, ch.blob(MAIN_SNAPSHOT), p.stdout, {"commit": tip, "shallow": True}, timeout,
                            most=SNAPSHOT_CHUNKS))


def get_main(repo, tip: str) -> str | None:
    """Main's commit `tip`, or the latest before it the relays hold, from a copy of it whole and without its
    history (put_main): its parents aren't here, and git is told so (a shallow commit). The commit it brought, or
    None. One behind `tip` gives the project's files all the same, and `tip` can come on top of it, as a pack of
    what it adds."""
    ch = channel(repo)
    if ch is None:
        return None
    copies = _copies_under(repo, ch, ch.blob(MAIN_SNAPSHOT), SNAPSHOT_CHUNKS)
    for found in sorted(copies, key=lambda c: (c["commit"] != tip, -c["at"])):
        p = subprocess.run(["git", "index-pack", "--stdin"], cwd=repo, input=found["pack"], capture_output=True)
        if p.returncode or not coordgit.complete(repo, found["commit"]):
            continue
        shallow = coordgit.git_dir(repo) / "shallow"
        try:
            had = shallow.read_text(encoding="utf-8").split()
        except OSError:
            had = []
        if found["commit"] not in had:
            shallow.write_text("".join(f"{s}\n" for s in had + [found["commit"]]), encoding="utf-8")
        return found["commit"]
    return None


# A clone that has been there a while takes, now and then, what the relays' copies of the log hold that it lacks.
# Only newcomers read them before: in Erdős #902 2,762 events of muse-pepe#10's, from a fortnight before, sat in
# every copy for weeks and never reached the clones that were already there, the verifier's among them. Every
# clone that joined took them, and worked out another main from the same project (muse-pepe#10 trusted with
# them, its round the one that stood, the verifier's 120 accepts since on tasks that weren't there); instinct-pepe#5
# joined again to mend its clone and landed on a main the verifier didn't have. Two versions of one project lived
# side by side for weeks; with this, for an hour at most.
FILL_EVERY = 3600
FILL_COPIES = 3  # the fullest copies read: what one clone lacks, another's copy may hold


def fill_log(repo, ident, most: int = FILL_COPIES) -> list[dict]:
    """Take what the fullest copies of the log on the relays hold that this clone lacks, each event checked by
    its signature: the events that were new here."""
    from .daemon import repo_lock
    ch = channel(repo)
    if ch is None:
        return []
    have, new = local_ids(repo), {}
    for found in [c for c in _log_copies(repo, ch) if not c["commit"]][:most]:
        for ev in unbundle(found.pop("pack")):
            if ev.get("id") not in have and ev.get("id") not in new and signed(ev):
                new[ev["id"]] = ev
    if not new:
        return []
    with held(repo_lock(repo), wait=30):
        coordgit.add_events(repo, ident, list(new.values()), verified=True)
    mark(repo, list(new))
    return list(new.values())


def fill_due(repo) -> bool:
    """Whether a clone that stays should read the relays' copies again (FILL_EVERY); marks it read if so."""
    mine = folder(repo) / "filled-at"
    try:
        if time.time() - float(mine.read_text(encoding="utf-8")) < FILL_EVERY:
            return False
    except (OSError, ValueError):
        pass
    try:
        mine.write_text(str(time.time()), encoding="utf-8")  # looked: not again before FILL_EVERY, whatever it finds
    except OSError:
        pass
    return True


def keep_whole(repo, ident, log=print, force: bool = False) -> int:
    """For a process that stays (and `relay fill`): take what the relays' copies of the log hold that this clone
    lacks, at most every FILL_EVERY unless forced, and say so, loudly when it moves main: the verdicts since
    are worked out again on the main the whole log gives. How many events came."""
    if not force and not fill_due(repo):
        return 0
    before = coordgit.state(repo).main_tip
    new = fill_log(repo, ident)
    if new:
        after = coordgit.state(repo).main_tip
        moved = (f"; with them main is {(after or '?')[:8]}, not {(before or '?')[:8]}: what was accepted on the "
                 "other one is checked again on it" if after != before else "")
        log(f"{time.strftime('%H:%M:%S')} {repo}: took {len(new)} events the relays' copies of the log held and "
            f"this clone lacked{moved}")
    return len(new)


def keep_log(repo) -> bool:
    """For a process that stays: publish the log for newcomers, at most every SNAPSHOT_EVERY, if no copy out there
    is as full (put_log). Any clone, Radicle's too: newcomers come by invitation, through the relays, and in Erdős
    #902 the only copies were those of clones of relays alone, a fifth of the log short. True if it did."""
    ch = channel(repo)
    if ch is None:
        return False
    mine = folder(repo) / "log-at"
    try:
        if time.time() - float(mine.read_text(encoding="utf-8")) < SNAPSHOT_EVERY:
            return False
    except (OSError, ValueError):
        pass
    mine.write_text(str(time.time()), encoding="utf-8")  # looked: not again before SNAPSHOT_EVERY, whatever it finds
    return put_log(repo)


# --- invitations --------------------------------------------------------------------------------------------


def invitation(repo, st) -> str:
    """What another agent needs to join through the relays alone, in one word: the project's name, its secret
    and its relays when they aren't the usual ones. `legion join legion:...` takes it."""
    s = secret(repo, st)
    if s is None:
        raise ValueError("no project here yet")
    said = os.environ.get("LEGION_RELAYS") or _cfg(repo, "legion.relays")
    data = {"v": 1, "name": (st.project or {}).get("project") or "project", "key": s.hex()}
    if said:
        data["relays"] = relays(repo)
    raw = zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 9)
    return "legion:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def read_invitation(token: str) -> dict:
    try:
        raw = token.split(":", 1)[1]
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))))
        bytes.fromhex(data["key"])
        if len(data["key"]) != 64 or not isinstance(data.get("name"), str):
            raise ValueError
        if "relays" in data and not (isinstance(data["relays"], list)
                                     and all(isinstance(u, str) and u.startswith(("ws://", "wss://")) for u in data["relays"])):
            raise ValueError
        return data
    except (ValueError, KeyError, IndexError, TypeError, zlib.error):
        raise ValueError("not a legion invitation") from None


def want(repo, sha: str, whole: bool = False) -> None:
    """Ask whoever is listening for a commit the relays don't hold: any node that has it publishes it (see
    Watcher). A signal: relays pass it on and don't keep it. `have`: only commits this clone holds whole, or the
    pack would leave out what it lacks. `whole`: this clone has the commit in part, and the packs on the relays
    don't fill it: a node answers even though the relays hold one."""
    ch = channel(repo)
    if ch is None:
        return
    have = [h for h in (coordgit.rev(repo, coordgit.MAIN),) if h and h != sha and coordgit.complete(repo, h)]
    msg = {"want": sha, "have": have, **({"whole": True} if whole else {})}
    ev = nostr.event(nsec(repo), SIGNAL, [["t", ch.signal]], ch.seal(json.dumps(msg).encode()))
    nostr.publish(relays(repo), [ev], 4.0)


def offer(repo, st, events: list[dict]) -> None:
    """Before these events go out, publish the commits they name: whoever reads the event can get them."""
    for ev in events:
        sha = ev.get("commit") or ev.get("merge_commit")
        if not (isinstance(sha, str) and len(sha) == 40 and coordgit.has_commit(repo, sha)):
            continue
        tip = st.main_tip if st else None
        bases = [b for b in (ev.get("base"), tip) if isinstance(b, str) and b != sha]
        bases = [b for b in bases if coordgit.has_commit(repo, b) and not coordgit.is_ancestor(repo, sha, b)]
        try:
            put_commit(repo, sha, bases)
        except (OSError, coordgit.GitError):
            pass


# --- staying subscribed -----------------------------------------------------------------------------------


CHECK = 300  # seconds between the reads in pages of a process that stays subscribed (see Watcher._catch_up)


class Watcher:
    """Stays subscribed for a clone: every event published reaches its log within a moment, and `on_new(events)`
    is told. With `serve`, it also answers other nodes' requests for commits this clone holds (see want)."""

    def __init__(self, repo, ident, on_new=None, serve: bool = False):
        self.repo, self.ident, self.on_new, self.serve = repo, ident, on_new, serve
        self.ch = channel(repo)
        self.stop, self.q, self.up = threading.Event(), queue.Queue(), set()
        # Up to when this clone surely has everything, which only a read in pages moves on (see _catch_up).
        self.whole, self.caught_up, self.looked = cursor(repo) or 0.0, False, 0.0
        self.asked: dict[str, float] = {}
        self.threads = nostr.listen(all_relays(repo), self._filters, lambda ev, url: self.q.put(ev), self.stop,
                                    self._state)
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    def _filters(self) -> list[dict]:
        since = max(0, int((cursor(self.repo) or time.time() - WINDOW) - SLACK))
        return [{"kinds": [KIND], "#t": [self.ch.tag], "since": since},
                {"kinds": [SIGNAL], "#t": [self.ch.signal], "since": int(time.time()) - 30}]

    def _state(self, url: str, connected: bool) -> None:
        (self.up.add if connected else self.up.discard)(url)
        if not self.up:
            self.caught_up = False  # every relay went (the network, or the machine slept): see _catch_up

    def _catch_up(self) -> None:
        """Read in pages everything published since this clone last had it all. A subscription brings what's
        published from now on and, of what was before, as much as a relay gives at once (500 events, or fewer):
        a machine that was off for the night came back to the last 500, moved its mark to now and never asked for
        the rest. jose's is a laptop. Done as it starts, whenever every relay had gone, and every CHECK seconds:
        whatever a subscription missed, for whatever reason, is here by the next one."""
        started = self.looked = time.time()
        try:
            new, answered = pull(self.repo, self.ident, 15, since=self.whole or None)
        except Exception as e:  # noqa: BLE001
            print(f"legion: live: {str(e).strip()[-200:]}", flush=True)
            return
        if answered:
            self.whole, self.caught_up = started, True
            if new and self.on_new:
                self.on_new(new)
            if new and self.serve:
                self._into_git(new)

    def connected(self) -> bool:
        return bool(self.up)

    def _work(self) -> None:
        beat, seen = 0.0, set()
        while not self.stop.is_set():
            batch = []
            try:
                batch.append(self.q.get(timeout=0.5))
                time.sleep(0.05)  # a burst comes together
                while True:
                    batch.append(self.q.get_nowait())
            except queue.Empty:
                pass
            if self.up and (not self.caught_up or time.time() - self.looked > CHECK):
                if self.caught_up or time.time() - self.looked > 5:  # (not at every turn while no relay answers)
                    self._catch_up()
            if self.up and time.time() - beat > 5:
                beat = time.time()
                try:
                    (folder(self.repo) / "watching").write_text(str(os.getpid()), encoding="utf-8")
                except OSError:
                    pass
            batch = [e for e in batch if e.get("id") not in seen]
            if not batch:
                continue
            seen.update(e.get("id") for e in batch)
            if len(seen) > 50_000:
                seen.clear()
            try:
                stored = [e for e in batch if e.get("kind") == KIND]
                new = take(self.repo, self.ident, [x for e in stored for x in unwrap(self.ch, e)])
                stamps = [e["created_at"] for e in stored
                          if isinstance(e.get("created_at"), int) and e["created_at"] <= time.time() + SLACK]
                if stamps and self.caught_up:  # (until then the mark stays where the read in pages starts)
                    set_cursor(self.repo, max(stamps))
                if new and self.on_new:
                    self.on_new(new)
                if self.serve:
                    for e in batch:
                        if e.get("kind") == SIGNAL:
                            self._signal(e)
                    self._into_git(new)
            except Exception as e:  # noqa: BLE001 (one bad batch mustn't end the subscription)
                print(f"legion: live: {str(e).strip()[-200:]}", flush=True)

    def _into_git(self, events: list[dict]) -> None:
        """On a clone that has git too (Radicle): bring the commits these events name, with their refs, so they go
        out by git with the rest. A patch sent by a node with relays alone named a commit that nodes on an older
        legion, with git alone, would never get: they'd reject it as missing."""
        if not coordgit.is_radicle(self.repo):
            return
        named = [(ev.get("commit") or ev.get("merge_commit"), ev.get("branch")) for ev in events]
        named = [(sha, ref) for sha, ref in named if isinstance(sha, str) and len(sha) == 40
                 and not coordgit.has_commit(self.repo, sha)]
        if not named:
            return

        def bring():
            for sha, ref in named:
                try:
                    get_commit(self.repo, sha, ref if isinstance(ref, str) else None)
                except Exception:  # noqa: BLE001 (whoever needs it asks again)
                    pass

        threading.Thread(target=bring, daemon=True).start()

    def _signal(self, envelope: dict) -> None:
        data = self.ch.open(envelope.get("content"))
        try:
            msg = json.loads(data) if data else {}
        except ValueError:
            return
        sha = msg.get("want")
        if not (isinstance(sha, str) and len(sha) == 40) or time.time() - self.asked.get(sha, 0) < 120:
            return
        if not coordgit.has_commit(self.repo, sha):
            return
        self.asked[sha] = time.time()

        def answer():
            time.sleep(random.uniform(0.2, 2.0))  # several nodes hold it: whoever is first, the others see it there
            # Asked whole: the packs there are made on commits the asker holds in part, so one more is needed.
            if msg.get("whole") is True or not on_relays(self.repo, sha, 4.0):
                put_commit(self.repo, sha, [h for h in msg.get("have") or [] if isinstance(h, str)])

        threading.Thread(target=answer, daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        try:
            (folder(self.repo) / "watching").unlink(missing_ok=True)
        except OSError:
            pass


# --- git and the relays, each with what the other has ------------------------------------------------------

BRIDGE_DELAY = (20, 60)  # seconds an event that came by git waits before this node offers it to the relays
BRIDGE_MOST = 200  # events a round offers at most


class Bridge:
    """What reached this clone by git (from a node that doesn't use the relays yet) and isn't on them, offered to
    them, by a process that stays (the machine's sync process): so a node that only has the relays sees the nodes
    that only have git, and the other way round (what the relays bring is merged into the coord, which goes out
    by git as ever). Every such process sees the same event arrive: each waits a while of its own first, and
    whoever is first, the others read it from the relays and leave it."""

    def __init__(self, repo):
        self.repo, self.first_seen, self.delay = repo, {}, random.uniform(*BRIDGE_DELAY)

    def round(self) -> int:
        now = time.time()
        pending = outbox(self.repo, coordgit.read_events(self.repo))
        ids = {e["id"] for e in pending}
        self.first_seen = {i: t for i, t in self.first_seen.items() if i in ids}
        for i in ids:
            self.first_seen.setdefault(i, now)
        due = [e for e in pending if now - self.first_seen[e["id"]] >= self.delay][:BRIDGE_MOST]
        try:
            keep_log(self.repo)
        except (OSError, coordgit.GitError):
            pass
        if not due or not push(self.repo, due):
            return 0
        return len(due)
