"""legion viz: a local server that draws tasks, subtasks and agents as a live graph.

Read-only: it fetches what origin or the peers have, but never writes to the coord branch, so it can
stay open in the same repository an agent is working in.
"""

import bisect
import gzip
import json
import os
import socket
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import coordgit
from . import state as S
from . import trust

PAGE = Path(__file__).parent / "templates" / "viz.html"
CHECKING_SECONDS = 1800  # a check announced longer ago than this, with no result, is taken as abandoned
ACTIVE_SECONDS = 600  # an agent counts as active if it published something in the last 10 minutes
GONE_SECONDS = 7200   # and it leaves the graph after 2 hours without publishing, holding nothing
# Holding a claim but publishing nothing for this long: perhaps still working, perhaps stopped. The claim keeps the
# task until it expires; the viewer says so instead of showing it at work.
SILENT_SECONDS = 1800
REDRAW = 30  # seconds between drawings of the live state when no event came: the clock moves who's active


class Source:
    """A repository's events, and the state they make. A thread refreshes them every `interval` seconds, so
    fetching from peers (which can be slow) never delays a response to the page.

    Kept between refreshes: each coord's events (a coord that didn't move isn't read again), the state, which new
    events extend instead of rebuilding it (a rebuild only when one comes before those it holds), and the live
    snapshot, drawn once per change instead of on every request, with every answer about it (the hub, a node's
    history, the timeline) computed once per version and sent compressed. With Radicle it also keeps the node
    fetching from the network, as a command would: a viewer left open is the one thing that has to stay up to date.

    In Erdős #902 (57,000 events, 1,500 findings) the page took two and a half minutes to show anything, and every
    refresh read the 95 coords, rebuilt the state from scratch and drew it again: 16 MB a request, most of it the
    bodies of round pieces, each a copy of its goal's map."""

    def __init__(self, repo: Path, interval: float, fetch: bool):
        self.repo, self.interval, self.fetch = repo, interval, fetch
        self.events: list[dict] = []
        self.st: S.State | None = None  # the state of all of them
        self.last: tuple = (0, "")  # the order key of the latest event read (applied or not)
        self.memo: dict = {}  # see coordgit.view_pairs
        self.blobs: frozenset = frozenset()
        self.live: dict | None = None  # the snapshot of the latest events, drawn once per change
        self.version = 0  # moves with every drawing of the live state: what the page's answers are cached by
        self.answers: dict = {}  # (what, version) -> the answer's JSON, as sent
        self.replay: tuple | None = None  # (n, the state of the first n events): replaying steps on from it
        self.marks: tuple = ([], 0)  # (the timeline's marks, how many events they looked at)
        self.base = 0  # moves when the events are read again from scratch: the marks start over
        self.drawn = 0.0  # when: who's active or gone moves with the clock too, so it's redrawn every REDRAW s
        self.lock = threading.RLock()
        self.refresh()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def refresh(self) -> None:
        if self.fetch:
            from .transport import keep_fetching
            keep_fetching(self.repo)
        try:
            pairs = coordgit.view_pairs(self.repo, fetch=self.fetch, memo=self.memo)
        except coordgit.GitError:
            return  # keep showing the last thing that could be read
        blobs = frozenset(b for b, _ in pairs)
        if blobs != self.blobs:
            self._advance(pairs, blobs)
        elif time.time() - self.drawn < REDRAW:
            return
        with self.lock:  # drawing it fills the state's indexes (State._grouped): not while an answer reads it
            self.live = snapshot(self.events, None, st=self.st, research=False)
            self.drawn = time.time()
            self.version += 1
            self.answers = {}

    def _advance(self, pairs: list[tuple[str, dict]], blobs: frozenset) -> None:
        """The state with what's new among these events: extended, when it all comes after what it holds (the
        usual case: new events carry later clocks), or rebuilt."""
        new = sorted(((b, ev) for b, ev in pairs if b not in self.blobs), key=lambda p: S.event_key(p[1]))
        with self.lock:  # answers read this state
            if self.st is not None and self.blobs <= blobs and new and S.event_key(new[0][1]) > self.last:
                coordgit._extended(self.repo, self.st, new)
                self.last = S.event_key(new[-1][1])
            else:
                self.st = coordgit.build_state(self.repo, pairs)
                self.last = max((S.event_key(ev) for _, ev in pairs), default=(0, ""))
                self.replay, self.marks, self.base = None, ([], 0), self.base + 1  # what came before may differ
            self.events, self.blobs = self.st.events, blobs

    def _loop(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                self.refresh()
            except Exception:  # noqa: BLE001 (one failed read mustn't freeze the viewer for good)
                # It did: a refresh that raised killed this thread, and the page kept showing the same hour.
                import traceback
                traceback.print_exc()

    def get(self) -> list[dict]:
        return self.events

    def at(self, upto: int | None) -> tuple[list[dict], S.State]:
        """(the first `upto` events, their state): all of them and the live state, or a past moment's. A replay
        moves forward a step at a time, so the state of the moment before is extended, not built again. Call it
        holding the lock, and use what it gives under it."""
        events, st = self.events, self.st
        if upto is None or upto >= len(events) or st is None:
            return events, st if st is not None else S.build(events, trusted=True)
        upto = max(upto, 0)
        n, past = self.replay or (0, None)
        if past is None or n > upto:
            n, past = 0, S.State()
        S.extend(past, events[n:upto], trusted=True)  # already validated
        self.replay = (upto, past)
        return events[:upto], past

    def snapshot(self, upto: int | None) -> dict:
        with self.lock:
            if upto is None and self.live is not None:
                return self.live
            evs, st = self.at(upto)
            return snapshot(self.events, upto, st=st, research=False)

    def answer(self, what: str, upto: int | None, make) -> tuple[bytes, bytes]:
        """An answer (its JSON, and that compressed), made by `make(events, state)` for the moment `upto`: for the
        live state, once per version."""
        key = (what, self.version)
        with self.lock:
            if upto is None and key in self.answers:
                return self.answers[key]
            got = make(*self.at(upto))
            body = json.dumps(got, ensure_ascii=False, separators=(",", ":")).encode()
            out = (body, gzip.compress(body, 5) if len(body) > ZIP_FROM else b"")
            if upto is None:
                if len(self.answers) > 64:
                    self.answers.clear()
                self.answers[key] = out
            return out

    def timeline(self, since: int, base: int | None) -> dict:
        """The timeline's marks after `since`, or all of them for a page that holds those of another base (the
        events were read again from scratch, and an index may mean another event). Each event is looked at once:
        the timeline of Erdős #902 took 7 s, made again whenever an event came."""
        with self.lock:
            marks, n = self.marks
            if n < len(self.events):
                st = self.st if self.st is not None else S.build(self.events, trusted=True)
                marks = marks + [{"i": i + 1, **item(e, st)} for i, e in enumerate(self.events[n:], n)
                                 if e["type"] in TIMELINE_TYPES]
                self.marks = (marks, len(self.events))
            reset = base != self.base
            return {"base": self.base, "reset": reset, "marks": [m for m in marks if reset or m["i"] > since]}


ZIP_FROM = 2048  # bytes: a shorter answer goes as it is


def snapshot(events: list[dict], upto: int | None, st: S.State | None = None, research: bool = True) -> dict:
    """The state after the first `upto` events (or all of them, live), ready to draw. `st`: that state, already
    built (a recording builds it once, event by event); `research`: with the maps of the research goals."""
    from .cli import describe, event_text
    live = upto is None or upto >= len(events)
    evs = events if live else events[:max(upto, 0)]
    st = st if st is not None else S.build(evs, trusted=True)  # already validated by the Source
    now = time.time() if live else (evs[-1]["ts"] if evs else 0)

    tasks = []
    for t in st.tasks.values():
        status = st.status(t.id, now)
        working = st.claimants(t.id, now) if status in ("claimed", "review", "blocked") else []
        h = working[0] if working else None
        kids = st.children(t.id)
        tasks.append({"id": t.id, "key": t.key, "title": t.title, "status": status, "mode": t.mode,
                      # Where it's drawn: under its parent, or the task its key starts with (see State.under).
                      "depth": st.depth_under(t), "parent": st.under(t), "deps": t.deps, "size": t.size,
                      "research": t.id in st.goals,
                      "kind": t.kind, "replicated": st.replications(t.id) if t.kind == "result" else [],
                      "questions": sum(q["task"] == t.id and q["status"] == "open" for q in st.questions.values()),
                      "ideas": [{"id": i["ev"]["id"], "text": i["ev"]["text"][:600], "elo": round(i["elo"]),
                                 "status": st.idea_status(i), "by": i["ev"]["name"], "agent": agent_id(i["ev"]["author"]),
                                 "from": i["from"], "compared": i["compared"],
                                 "critiques": [{"name": x["name"], "text": x["text"][:400]} for x in i["critiques"]],
                                 "tries": [{"name": x["name"], "outcome": x["outcome"]} for x in i["tries"]]}
                                for i in st.ideas_for(t.id)],
                      "holder": h.author if h else None, "holder_name": h.name if h else None,
                      "working": [c.author for c in working],
                      # What it asks, in full, is fetched when it's opened (node.json): a round's piece carries its
                      # goal's whole map, and in Erdős #902 those made 13 of the 16 MB of every answer.
                      "best": st.best(t.id), "zone": t.zone, "accept": t.accept, "has_body": bool(t.body),
                      "refute": st.refute_command(t) if t.mode == "exclusive" and t.kind == "task" else "",
                      "children": len(kids), "children_done": sum(st.done(k.id) for k in kids),
                      "round": len(st.round_starts(t.id)) if t.mode == "competitive" else None})

    agents, said = {}, {}
    for ev in evs:
        a = agents.setdefault(ev["author"], {
            "id": agent_id(ev["author"]), "author": ev["author"], "name": ev["name"], "kinds": [], "models": [],
            "role": "integrator" if ev["author"] in st.integrators else "agent",
            "last_ts": 0, "holds": [], "done": [], "last": "", "last_type": "", "last_type_ts": 0,
            "stats": {"claims": 0, "patches": 0, "accepted": 0, "rejected": 0, "reports": 0, "sketches": 0}})
        a["name"] = ev["name"]
        a["last_ts"] = max(a["last_ts"], ev["ts"])
        if ev["type"] not in ROUTINE:
            said[ev["author"]] = ev  # its text is written once, for the last: one per event took most of a snapshot
            a["last_type"], a["last_type_ts"] = ev["type"], ev["ts"]
        for field, bucket in (("agent", "kinds"), ("model", "models")):
            if ev.get(field) and ev[field] not in a[bucket]:
                a[bucket].append(ev[field])
        counter = {"task.claimed": "claims", "patch.submitted": "patches", "attempt.reported": "reports",
                   "sketch.proposed": "sketches"}.get(ev["type"])
        if counter:
            a["stats"][counter] += 1
    for author, ev in said.items():
        agents[author]["last"] = event_text(ev, st)
    for p in st.patches.values():
        if p.verdict and p.author in agents:
            agents[p.author]["stats"][p.verdict] += 1
            if p.verdict == "accepted" and p.task not in agents[p.author]["done"]:
                agents[p.author]["done"].append(p.task)
    for t in tasks:
        for who in t["working"]:  # the holder, and whoever joined it
            if who in agents:
                agents[who]["holds"].append(t["id"])
    # Whoever is checking a patch (an agent verifying it, the integrator reviewing it) sits on its task too,
    # from patch.checking until its own verification, or the patch's verdict.
    checking = {}
    for ev in evs:
        t = ev["type"]
        if t == "patch.checking":
            checking[(ev["author"], ev.get("patch"))] = (ev.get("task"), ev["ts"])
        elif t == "patch.verified":
            checking.pop((ev["author"], ev.get("patch")), None)
        elif t in ("patch.accepted", "patch.rejected", "patch.reverted"):
            checking = {k: v for k, v in checking.items() if k[1] != ev.get("patch")}
    for (who, _), (tid, ts) in checking.items():
        if who in agents and now - ts < CHECKING_SECONDS:
            agents[who].setdefault("checking", []).append(tid)
            if tid not in agents[who]["holds"]:
                agents[who]["holds"].append(tid)
    # Competitive tasks aren't claimed: whoever has a patch there waiting for its verdict is working on it.
    for p in st.patches.values():
        if p.verdict is None and p.author in agents and st.tasks.get(p.task) and \
                st.tasks[p.task].mode != "exclusive" and p.task not in agents[p.author]["holds"]:
            agents[p.author]["holds"].append(p.task)
    by_agent, by_person = trust.compute(st, now)
    lead = st.leader(now)
    open_mode = st.policy["mode"] == "open"
    for a in agents.values():
        a["active"] = bool(a["holds"]) or now - a["last_ts"] < ACTIVE_SECONDS
        # In the hub: what it did last was talk or bring a reference there, lately. It sits at the centre then,
        # even if it holds a task (stuck, it came to ask), with a thread back to that task.
        kind, ts = a.pop("last_type"), a.pop("last_type_ts")
        a["at_hub"] = kind in HUB_TYPES and now - ts < ACTIVE_SECONDS
        a["owner"], a["number"] = split_name(a["name"])
        # Membership can change. In the open mode nobody integrates: the founders are agents like the rest.
        a["role"] = ("founder" if open_mode else "integrator") if a["author"] in st.integrators else "agent"
        a["trusted"] = st.trusted(a["author"]) if open_mode else None  # may finalize patches
        a["leader"] = bool(lead and lead.author == a["author"])
        # Offline: no claim, no lease, and silent for a while. A working agent holds a claim, so it stays.
        holds_lease = any(l.author == a["author"] and l.active(now) for l in st.leases)
        a["gone"] = not a["holds"] and not holds_lease and now - a["last_ts"] > GONE_SECONDS
        ends = [c.last_beat + c.ttl for tid in a["holds"] for c in st.claims.get(tid, ())
                if c.author == a["author"] and c.active(now)]
        a["silent"] = int(now - a["last_ts"]) if a["holds"] and now - a["last_ts"] > SILENT_SECONDS else None
        a["claim_ends"] = max(ends) if ends else None
        a["trust"] = None if a["role"] == "integrator" else (by_agent.get(a["author"]) or trust.Trust()).as_dict()
        a["plateau"] = st.plateau(a["author"])
    people = {}  # names are agents on computers now, not people: no per-person scores

    counts = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    last = []  # the latest 14 that aren't routine, written out: not every event, to keep 14
    for e in reversed(evs):
        if e["type"] not in ROUTINE:
            last.append(e)
            if len(last) == 14:
                break
    recent = [item(e, st) for e in reversed(last)]
    tree = research_tree(st, now)
    for t in tasks:  # where it hangs in the research tree (a round's piece: under its round), and how deep there
        t["up"] = tree["parents"].get(t["id"], t["parent"])
        t["depth0"] = t["depth"]
    _depths(tasks + tree["nodes"])
    return {"project": st.project.get("project") if st.project else None, "description": st.description,
            "research": research_view(st, evs, now) if research else {"maps": [], "links": [], "pulse": {}},
            "index": len(evs), "total": len(events), "live": live, "ts": now,
            "event": describe(evs[-1], st) if evs else "", "counts": counts,
            "tasks": tasks, "tree": {"nodes": tree["nodes"], "cites": tree["cites"]}, "agents": list(agents.values()), "people": people, "recent": recent,
            "mode": st.policy["mode"], "policy": {k: st.policy[k] for k in ("quorum", "window", "audit")},
            "hub": {"messages": len(st.hub), "literature": len(st.literature)}}


def research_view(st: S.State, evs: list[dict], now: float) -> dict:
    """What the map view draws: the map of every task worked on in rounds (the research goals first), who did
    something for whom (checked a finding, backed a line, answered a question, verified a patch), and the
    project's pulse over the last day: new work against tasks taken and let go of."""
    from . import research
    worked = {t.parent for t in st.tasks.values() if t.attack} | {f["task"] for f in st.findings.values()}
    shown = sorted((t for t in st.tasks.values() if (t.id in st.goals or t.id in worked) and not t.cancelled),
                   key=lambda t: (t.id not in st.goals, st.done(t.id), t.lamport))
    links: dict[tuple, int] = {}

    def link(a, b, kind):
        if a != b:
            links[(a, b, kind)] = links.get((a, b, kind), 0) + 1
    for f in st.findings.values():
        for v in f["verdicts"].values():
            link(v["author"], f["ev"]["author"], "checked")
    for q in st.questions.values():
        for a in q["answers"]:
            link(a["author"], q["ev"]["author"], "answered")
    for pid, vs in st.verifications.items():
        if pid in st.patches:
            for v in vs:
                link(v["author"], st.patches[pid].author, "verified")
    for ev in evs:
        if ev["type"] == "line.backed" and ev.get("line") in st.lines:
            link(ev["author"], st.lines[ev["line"]]["ev"]["author"], "backed")
    day = [e for e in evs if now - e["ts"] <= 86400]
    maps = [research.map_data(st, t, now) for t in shown]
    for m in maps:  # who holds which front (legion front claim), and until when
        m["held"] = [{"front": ev["front"], "direction": ev.get("direction", ""), "what": ev.get("text", ""),
                      "name": ev["name"], "agent": agent_id(ev["author"]),
                      "until": ev["ts"] + 3600 * ev.get("hours", S.FRONT_HOURS)} for ev in st.owners(m["id"], now)]
    return {"maps": maps,
            "links": [{"from": agent_id(a), "from_name": st.names.get(a, "?"), "to": agent_id(b),
                       "to_name": st.names.get(b, "?"), "kind": kind, "n": n}
                      for (a, b, kind), n in sorted(links.items(), key=lambda x: (-x[1], x[0]))[:40]],
            "pulse": {"fresh": sum(e["type"] in S.NEWS or e["type"] == "patch.accepted" for e in day),
                      "looks": sum(e["type"] == "task.released" and not e.get("lost") for e in day),
                      "talk": sum(e["type"] in ("task.note", "hub.message", "message.sent") for e in day)}}


def _short(text: str, n: int = 140) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


class _Ids:
    """A task's findings by the start of their id, as agents write them in a statement or its evidence ("improves
    [3fa2c9e1]"). One sorted list per task, searched by bisection: State.cited looks at every finding for every id,
    and the tree of Erdős #902 names a thousand of them."""

    def __init__(self, st: S.State):
        self.by: dict[str, list[str]] = {}
        for fid, f in st.findings.items():
            self.by.setdefault(f["task"], []).append(fid)
        for ids in self.by.values():
            ids.sort()

    def cited(self, tid: str, *texts: str) -> list[str]:
        ids, out = self.by.get(tid, []), []
        for text in texts:
            for ref in S.HEX_ID.findall(text or ""):
                ref = ref.lower()
                i = bisect.bisect_left(ids, ref)
                one = i < len(ids) and ids[i].startswith(ref) and not (i + 1 < len(ids) and ids[i + 1].startswith(ref))
                if one and ids[i] not in out:
                    out.append(ids[i])
        return out


def research_tree(st: S.State, now: float) -> dict:
    """The research as a tree that grows as it happens: each goal's rounds one after another, each round's lines
    branching off it, a line's check under it, and every finding, line proposed and open next step under what it
    came from. Besides the tree, `cites`: from a finding, line or next step to each earlier finding it rests on
    (`--from`) or names by id ("from", "names"), and from a round to the synthesis of the one before ("after"):
    what that concluded is where it started.

    Its nodes are the rounds' pieces, which are tasks (`parents` says where each one hangs), and nodes of the tree's
    own, with ids no task has: R|task|round (a round), F|id (a finding), L|id (a line no round took yet), N|id (a
    finding's next step, still open), P|task|front (a front, for what hangs on no line)."""
    nodes: list[dict] = []
    parents: dict[str, str] = {}  # a round's piece -> where it hangs
    cites: list[dict] = []
    ids = _Ids(st)
    by_task: dict[str, list] = {}
    for t in st.tasks.values():
        if t.attack and t.parent in st.tasks:
            by_task.setdefault(t.parent, []).append(t)
    worked = set(by_task) | {f["task"] for f in st.findings.values()} | {x["task"] for x in st.lines.values()}
    for tid in sorted((i for i in worked if i in st.tasks), key=lambda i: st.tasks[i].lamport):
        if st.tasks[tid].cancelled:
            continue
        fronts: dict[str, str] = {}

        def front(name: str) -> str:
            if name not in fronts:
                fronts[name] = f"P|{tid}|{name or '-'}"
                nodes.append({"id": fronts[name], "kind": "front", "goal": tid, "parent": tid,
                              "label": name or "(no front)", "front": name, "ts": 0})
            return fronts[name]

        # The rounds, one after another.
        rounds: dict[str, list] = {}
        for p in sorted(by_task.get(tid, []), key=lambda p: p.lamport):
            rounds.setdefault(p.attack.get("round", "?"), []).append(p)
        prev, synth = tid, []
        for name, pieces in rounds.items():
            rid = f"R|{tid}|{name}"
            said = st.assessed.get((tid, name)) or {}
            nodes.append({"id": rid, "kind": "round", "goal": tid, "parent": prev, "label": name,
                          "state": "done" if all(st.done(p.id) or p.cancelled for p in pieces) else "open",
                          "lines": sum(p.attack.get("role") == "line" for p in pieces),
                          "progress": said.get("progress"), "lamport": pieces[0].lamport})
            if synth:  # it goes on from the synthesis of the one before: what that concluded is where it started
                cites.append({"from": rid, "to": synth[-1].id, "kind": "after"})
            line_of = {p.attack.get("line", ""): p.id for p in pieces if p.attack.get("role") == "line"}
            for p in pieces:
                parents[p.id] = line_of.get(p.attack.get("line", ""), rid) if p.attack.get("role") == "check" else rid
            synth = [p for p in pieces if p.attack.get("role") == "synthesis" and not p.cancelled]
            prev = rid

        def resting(ev: dict, frm: list[str], *texts: str) -> tuple[list[str], set[str]]:
            """The earlier findings it rests on or names, in that order, and which of them it rests on."""
            frm = [i for i in frm if i in st.findings and i != ev["id"]]
            named = [i for i in ids.cited(tid, *texts) if i != ev["id"] and i not in frm]
            on = [i for i in frm + named if st.findings[i]["ev"]["lamport"] < ev["lamport"]
                  and not st.findings[i]["replaced"]]
            return on, set(frm)

        # The findings: under the line they were found on, else the latest earlier finding they rest on or name,
        # else their front.
        for f in st.findings_for(tid):
            ev = f["ev"]
            on, frm = resting(ev, list(ev.get("from") or []), ev.get("statement", ""), ev.get("evidence", ""))
            if f["line"] in st.tasks:
                up = f["line"]
            elif on:
                up = f"F|{on.pop()}"
            else:
                up = front(f["front"])
            nid = f"F|{ev['id']}"
            nodes.append({"id": nid, "kind": "finding", "goal": tid, "parent": up, "label": ev["statement"],
                          "status": ev["status"], "state": st.finding_state(f), "front": f["front"],
                          "by": ev["name"], "agent": agent_id(ev["author"]), "ts": ev["ts"]})
            cites += [{"from": nid, "to": f"F|{i}", "kind": "from" if i in frm else "names"} for i in on]
        # Lines proposed that no round took yet: under the finding they go on from, else their front.
        for x in st.open_lines(tid):
            ev = x["ev"]
            on, frm = resting(ev, list(ev.get("from") or []), ev.get("text", ""), ev.get("differs", ""))
            up = f"F|{on.pop()}" if on else front(ev["front"])
            nid = f"L|{ev['id']}"
            nodes.append({"id": nid, "kind": "proposal", "goal": tid, "parent": up, "label": ev["title"],
                          "front": ev["front"], "by": ev["name"], "agent": agent_id(ev["author"]),
                          "backed": len(x["backed"]), "ts": ev["ts"]})
            cites += [{"from": nid, "to": f"F|{i}", "kind": "from" if i in frm else "names"} for i in on]
        # The next steps findings name that no line took up yet.
        for f in st.open_next(tid):
            ev = f["ev"]
            nid = f"N|{ev['id']}"
            nodes.append({"id": nid, "kind": "next", "goal": tid, "parent": f"F|{ev['id']}", "label": ev["next"],
                          "front": f["front"], "by": ev["name"], "agent": agent_id(ev["author"]), "ts": ev["ts"]})
            cites += [{"from": nid, "to": f"F|{i}", "kind": "names"} for i in ids.cited(tid, ev["next"])
                      if i != ev["id"]]
    for n in nodes:
        n["label"] = _short(n["label"])
    shown = {n["id"] for n in nodes} | set(st.tasks)
    return {"nodes": nodes, "parents": parents,
            "cites": [c for c in cites if c["to"] in shown and c["from"] != c["to"]]}


def _depths(nodes: list[dict]) -> None:
    """Each node's depth: how many it hangs under."""
    up = {n["id"]: n.get("up", n["parent"]) for n in nodes}
    memo: dict[str, int] = {}
    for n in nodes:
        chain, i = [], n["id"]
        while i in up and i not in memo and i not in chain:
            chain.append(i)
            i = up[i]
        d = memo.get(i, -1) if i in up else -1
        for j in reversed(chain):
            d += 1
            memo[j] = d
        n["depth"] = memo.get(n["id"], 0)

def agent_id(author: str) -> str:
    return "a-" + author[8:20]


def split_name(name: str) -> tuple[str, int | None]:
    """'ana#2' -> ('ana', 2): the person who owns the agent and that agent's number."""
    person, sep, num = name.rpartition("#")
    return (person, int(num)) if sep and person and num.isdigit() else (name, None)


TIMELINE_TYPES = {"task.claimed", "patch.submitted", "patch.accepted", "patch.rejected", "patch.reverted", "sketch.proposed",
                  "sketch.accepted", "sketch.failed", "task.resolved", "task.created", "project.init", "agent.joined",
                  "path.proposed", "path.accepted", "result.submitted"}


ROUTINE = {"task.heartbeat", "integrator.renew"}  # renewals every few seconds: kept out of the activity feed
HUB_TYPES = {"hub.message", "lit.added"}  # what agents do in the hub, the centre of the project
# What the hub's chat shows besides its own messages: what's proposed, proved, asked and answered on the tasks.
RESEARCH = {"proposal.made", "result.submitted", "question.asked", "question.answered", "idea.proposed"}


def timeline(events: list[dict]) -> list[dict]:
    """The events that deserve a mark on the timeline (position = their index)."""
    st = S.build(events, trusted=True)  # already validated by the Source
    return [{"i": i + 1, **item(e, st)} for i, e in enumerate(events) if e["type"] in TIMELINE_TYPES]


def item(ev: dict, st: S.State, full: bool = False) -> dict:
    """An event ready for a timeline."""
    from .cli import event_text
    return {"id": ev["id"], "lamport": ev["lamport"], "ts": ev["ts"], "type": ev["type"], "name": ev["name"],
            "agent": agent_id(ev["author"]), "kind": ev.get("agent"), "task": ev.get("task"),
            "text": event_text(ev, st, full),
            **({"note": ev.get("text", ""), "reply": ev.get("reply")} if ev["type"] in ("task.note", "hub.message") else {}),
            **({"note": ev.get("why", ""), "url": S.link_url(ev.get("url", "")),
                "title": ev.get("title") or st.literature.get(S.link_key(ev.get("url", "")), {}).get("title", "")}
               if ev["type"] == "lit.added" else {}),
            **({"note": ev.get("notes", ""), "outcome": ev.get("outcome")} if ev["type"] == "attempt.reported" else {}),
            **({"note": ev.get("notes", "")} if ev["type"] == "work.saved" else {}),
            **({"note": ev.get("notes", ""), "title": ev.get("title", "")} if ev["type"] == "result.submitted" else {}),
            **({"note": ev.get("text", "")} if ev["type"] in ("task.brief", "question.asked", "idea.proposed",
                                                              "idea.critiqued", "playbook.updated") else {}),
            **({"note": ev.get("why", "")} if ev["type"] == "idea.compared" else {}),
            **({"result": ev.get("result")} if ev["type"] == "question.asked" else {}),
            **({"note": ev.get("text", ""), "question": ev.get("question"), "settled": bool(ev.get("settled"))}
               if ev["type"] == "question.answered" else {})}


def history(events: list[dict], node: str, upto: int | None, st: S.State | None = None) -> list[dict]:
    evs = events if upto is None else events[:max(upto, 0)]
    st = st if st is not None else S.build(evs, trusted=True)  # already validated by the Source
    if node.startswith("a-"):
        mine = [e for e in evs if agent_id(e["author"]) == node and e["type"] not in ROUTINE]
    else:
        patches = {p.id for p in st.patches.values() if p.task == node}
        mine = [e for e in evs if e.get("task") == node or e.get("patch") in patches  # a result: its own event too
                or e["type"] == "result.submitted" and S.task_id(e) == node]
    # The latest 80 events (short versions: a test's whole output doesn't fit in a timeline), and every note: a
    # task's conversation is read whole, so it doesn't share that budget.
    keep = {e["id"] for e in mine[-80:]} | {e["id"] for e in mine
                                             if e["type"] in ("task.note", "attempt.reported", "work.saved",
                                                              "task.brief", *RESEARCH, *HUB_TYPES)}
    return [item(e, st) for e in mine if e["id"] in keep]


def hub(events: list[dict], upto: int | None, st: S.State | None = None) -> dict:
    """The centre of the project: its chat (with the proposals, which are planned there) and its literature."""
    evs = events if upto is None else events[:max(upto, 0)]
    st = st if st is not None else S.build(evs, trusted=True)  # already validated by the Source
    # Every message the agents wrote there, and the latest 300 of the rest: in Erdős #902 ideas, questions and
    # references filled the 300 and pushed the agents' own messages out of the chat.
    rest = {e["id"] for e in [e for e in evs if e["type"] in (HUB_TYPES | RESEARCH) - {"hub.message"}][-300:]}
    chat = [item(e, st) for e in evs if e["type"] == "hub.message" or e["id"] in rest]
    refs = [{"id": r["id"], "url": S.link_url(r["url"]), "title": r["title"], "ts": r["ts"],
             "by": [{"name": e["name"], "agent": agent_id(e["author"]), "why": e["why"], "task": e.get("task"),
                     "ts": e["ts"]} for e in r["by"]]} for r in st.references()]
    return {"chat": chat, "literature": refs,
            "playbook": {"text": st.playbook[-1]["text"], "name": st.playbook[-1]["name"], "ts": st.playbook[-1]["ts"],
                         "versions": len(st.playbook)} if st.playbook else None}


def logo_dirs(repo: Path) -> list[Path]:
    """Where to look for logos, by priority: <repo>/.legion/logos, ~/.legion/logos (or LEGION_HOME),
    and the ones bundled with legion for agents missing from Lobe Icons (Muse, Instinct)."""
    from .identity import home
    return [repo / ".legion" / "logos", home() / "logos", Path(__file__).parent / "static" / "logos"]


LOGO_TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg"}


def node(st: S.State, nid: str, now: float) -> dict | None:
    """What a node's window shows, fetched when it's opened: a task's whole text and ideas, or a node of the
    research tree in full (see research_tree)."""
    if nid in st.tasks:
        t = st.tasks[nid]
        return {"kind": "task", "id": t.id, "key": t.key, "title": t.title, "body": t.body, "accept": t.accept,
                "zone": t.zone, "attack": t.attack,
                "refute": st.refute_command(t) if t.mode == "exclusive" and t.kind == "task" else "",
                "ideas": [{"id": i["ev"]["id"], "text": i["ev"]["text"], "elo": round(i["elo"]),
                           "status": st.idea_status(i), "by": i["ev"]["name"], "agent": agent_id(i["ev"]["author"]),
                           "from": i["from"], "compared": i["compared"],
                           "critiques": [{"name": x["name"], "text": x["text"]} for x in i["critiques"]],
                           "tries": [{"name": x["name"], "outcome": x["outcome"]} for x in i["tries"]]}
                          for i in st.ideas_for(t.id)]}
    kind, _, rest = nid.partition("|")

    def short(fid: str) -> dict:
        f = st.findings[fid]
        return {"id": fid, "node": f"F|{fid}", "statement": _short(f["ev"]["statement"], 200),
                "status": f["ev"]["status"], "state": st.finding_state(f), "by": f["ev"]["name"]}
    if kind in ("F", "N") and rest in st.findings:
        f = st.findings[rest]
        ev = f["ev"]
        line = st.tasks.get(f["line"]) if f["line"] else None
        frm = [i for i in ev.get("from") or [] if i in st.findings]
        named = [i for i in st.cited(f["task"], f"{ev['statement']} {ev.get('evidence', '')}")
                 if i not in frm and i != rest]
        later = [g["ev"]["id"] for g in st.findings_for(f["task"]) if rest in (g["ev"].get("from") or [])]
        return {"kind": "finding", "id": rest, "task": f["task"], "statement": ev["statement"],
                "status": ev["status"], "state": st.finding_state(f), "front": f["front"],
                "evidence": ev.get("evidence", ""), "next": ev.get("next", ""), "by": ev["name"],
                "agent": agent_id(ev["author"]), "ts": ev["ts"], "line": line.key if line else None,
                "line_id": line.id if line else None, "kind_": ev.get("kind", ""),
                "verdicts": [{"name": v["name"], "agent": agent_id(v["author"]), "verdict": v["verdict"],
                              "reason": v["reason"]} for v in f["verdicts"].values()],
                "rests_on": [short(i) for i in frm], "names": [short(i) for i in named],
                "built_on_by": [short(i) for i in later]}
    if kind == "L" and rest in st.lines:
        x = st.lines[rest]
        ev = x["ev"]
        return {"kind": "proposal", "id": rest, "task": x["task"], "title": ev["title"], "text": ev["text"],
                "front": ev["front"], "method": ev["method"], "move": ev["move"], "learn": ev["learn"],
                "differs": ev.get("differs", ""), "by": ev["name"], "agent": agent_id(ev["author"]), "ts": ev["ts"],
                "backed": sorted(x["backed"].values()),
                "rests_on": [short(i) for i in ev.get("from") or [] if i in st.findings]}
    if kind == "R":
        tid, _, name = rest.partition("|")
        r = next((r for r in st.research_rounds(tid) if r["round"] == name), None) if tid in st.tasks else None
        if r is None:
            return None
        return {"kind": "round", "task": tid, "round": name, "closed": r["closed"], "confirmed": r["confirmed"],
                "progress": r["progress"], **{k: r[k] for k in S.ASSESSMENT},
                "pieces": [{"id": p.id, "key": p.key, "title": p.title, "role": p.attack.get("role"),
                            "status": st.status(p.id, now),
                            "findings": len(st.findings_for(tid, p.id)) if p.attack.get("role") == "line" else 0}
                           for p in r["pieces"]]}
    if kind == "P":
        tid, _, name = rest.partition("|")
        name = "" if name == "-" else name
        if tid not in st.tasks:
            return None
        found = [f for f in st.findings_for(tid) if f["front"] == name]
        return {"kind": "front", "task": tid, "front": name,
                "owners": [{"name": ev["name"], "agent": agent_id(ev["author"]), "direction": ev.get("direction", ""),
                            "what": ev.get("text", ""), "until": ev["ts"] + 3600 * ev.get("hours", S.FRONT_HOURS)}
                           for ev in st.owners(tid, now, name)],
                "workers": [dict(r, agent=agent_id(r["author"])) for r in st.workers(tid, now) if r["front"] == name],
                "findings": [short(f["ev"]["id"]) for f in found[-40:]], "n_findings": len(found)}
    return None


def make_handler(source: Source):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # no line per request in the terminal
            pass

        def send(self, code: int, body: bytes, ctype: str, zipped: bytes = b"", headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            if zipped and "gzip" in self.headers.get("Accept-Encoding", ""):
                body = zipped
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def json(self, what: str, upto: int | None, make):
            body, zipped = source.answer(what, upto, make)
            self.send(200, body, "application/json", zipped)

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            num = lambda k: int(q[k][0]) if q.get(k) and q[k][0].lstrip("-").isdigit() else None  # noqa: E731
            upto = num("upto")
            if url.path == "/":
                self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/state.json":
                # The page asks with the version it holds: nothing new, nothing sent (in Erdős #902, 16 MB every
                # two and a half seconds).
                if upto is None and num("v") is not None and num("v") == source.version:
                    return self.send(204, b"", "application/json")
                if upto is None:
                    return self.json("state", None, lambda evs, st: dict(source.snapshot(None), version=source.version))
                self.json("state", upto, lambda evs, st: snapshot(source.events, upto, st=st, research=False))
            elif url.path == "/node.json" and q.get("id"):
                nid = q["id"][0]
                self.json(f"node {nid}", upto, lambda evs, st: node(st, nid, time.time() if upto is None
                                                                     else (evs[-1]["ts"] if evs else 0)))
            elif url.path == "/map.json":  # the maps of the research goals: only the map view asks for them
                self.json("map", upto, lambda evs, st: research_view(st, evs, time.time() if upto is None
                                                                      else (evs[-1]["ts"] if evs else 0)))
            elif url.path == "/history.json" and q.get("node"):
                nid = q["node"][0]
                self.json(f"history {nid}", upto, lambda evs, st: history(evs, nid, None, st=st))
            elif url.path == "/hub.json":
                self.json("hub", upto, lambda evs, st: hub(evs, None, st=st))
            elif url.path == "/timeline.json":
                body = json.dumps(source.timeline(num("since") or 0, num("base")), ensure_ascii=False).encode()
                self.send(200, body, "application/json", gzip.compress(body, 5) if len(body) > ZIP_FROM else b"")
            elif url.path == "/logos.json":  # which logo files exist, so missing ones aren't requested
                kinds = sorted({f.stem for d in logo_dirs(source.repo) if d.is_dir()
                                for f in d.iterdir() if f.suffix in LOGO_TYPES})
                self.send(200, json.dumps(kinds).encode(), "application/json")
            elif url.path.startswith("/logo/"):
                kind = url.path[len("/logo/"):]
                if not kind.replace("-", "").replace("_", "").isalnum():
                    return self.send(404, b"", "text/plain")
                for d in logo_dirs(source.repo):
                    for ext, ctype in LOGO_TYPES.items():
                        f = d / f"{kind}{ext}"
                        if f.is_file():
                            return self.send(200, f.read_bytes(), ctype)
                self.send(404, b"", "text/plain")
            else:
                self.send(404, b"not found", "text/plain; charset=utf-8")

    return Handler


class Server(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR (Python's default here) lets a second viewer bind a port that's already in use,
    # and requests then land on either one. Ask for the port exclusively, so a busy one is detected.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(repo: Path, port: int, interval: float, fetch: bool, open_browser: bool) -> int:
    source = Source(repo, interval, fetch)
    try:
        server = Server(("127.0.0.1", port), make_handler(source))  # this machine only
    except OSError:  # the port is taken (another viewer, perhaps): any free one will do
        server = Server(("127.0.0.1", 0), make_handler(source))
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Viewer for {repo} at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
