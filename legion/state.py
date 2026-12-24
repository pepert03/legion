"""Computes the project state by walking the events in Lamport order.

Every node holding the same events reaches the same state, without talking to anyone.
"""

import hashlib
import ipaddress
import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import events as E

MIN_TTL, MAX_TTL = 60, 24 * 3600
MIN_LEASE = 10  # the integrator's lease can be short: it renews it on every pass
LEASE = "__integrator__"
PATCH_PREFIXES = ("legion/", "refs/legion/patches/")  # never main or anyone else's branch

# Sketches: an agent splits a task into subtasks. Only the top task was audited by a human; an
# agent writes the subtasks, so they are limited: they can't leave the parent's zone, their tests
# live in SKETCH_DIR/<parent-id>/, and the parent only counts as done if it passes its own test.
SKETCH_DIR = "legion_sketches"
MAX_CHILDREN, MAX_DEPTH = 8, 3
ATTACK_ROLES = ("line", "check", "synthesis")  # the pieces of an attack (attack.py)
# What else a piece says of itself: an idea round's (kind "idea", the field its idea is to come from) and whether a
# line is deep (see MAX_DEEP).
ATTACK_TEXT = ("round", "line", "assess", "kind", "field")
# A task may carry its contract: test files (a sketch's tests, but in the task itself) that pin what its patch
# must do. They live in the task's event, so whoever votes on a proposed task reads them, and legion writes them
# into CONTRACT_DIR/<key>/ before every run of its acceptance command: outside the zone, so no patch can change
# them, and not in main, so they need no merge to exist.
CONTRACT_DIR = "legion_contracts"
MAX_CONTRACT, MAX_CONTRACT_FILES = 16000, 5  # characters in all, files
CONTRACT_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,80}")
SAFE_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
# Paths: when a task stops advancing, anyone may open new routes towards it (subtasks of any kind). A task is
# stuck after STALL_AFTER failures (failed reports, rejected patches, failed sketches) since its last progress,
# and holds at most MAX_OPEN_PATHS paths that aren't finished, so being stuck doesn't turn into a flood.
STALL_AFTER, MAX_OPEN_PATHS = 3, 3
# When nothing is open, idle agents don't wait: they join a task someone already holds (at most MAX_SHARED
# agents on one task; the first patch accepted wins), or prepare a blocked one (they split it into subtasks
# that don't need its dependencies, or write the patch, which is reviewed once the dependencies are in).
MAX_SHARED = 8  # the policy's max_shared, unless it says otherwise: with routes to rate and try, more hands help
# An agent that let a task go (released it, or reported it failing) isn't handed it again by claim for COOLDOWN
# seconds: it gets something else, or goes to the hub to rethink, instead of hitting the same wall again. An hour
# kept agents idle with the task open and nothing else to do: half an hour, and with nothing else open claim hands
# it back, asking for another route. A task let go of because another agent claimed it first doesn't cool.
COOLDOWN = 1800
# Claims made within CLAIM_GRACE seconds of the first active one race, and the lowest Lamport clock wins; a later
# one never displaces it. By the clock alone, a node cut off for a while (its clock behind) claimed a task someone
# had been working on for an hour, and took it.
CLAIM_GRACE = 120
# More agents active in the last ACTIVE_AGENTS seconds than tasks to work on: crowded. Then whoever holds a task
# that splits is asked to split it, and whoever joins one to take a part of it, not to race for the whole.
ACTIVE_AGENTS = 1800
# A record whose main has left the project's: main, as the others move it, goes on without it. Every verdict of
# theirs is "stale base" here (built on a main this record doesn't have), and every patch built here rests on a
# main they don't have. In Erdős #902 instinct-pepe#5's record kept accepts the others never received; for twelve
# hours it claimed a task every half hour and submitted twenty patches no one could verify, the tasks they held
# (a deep line among them) closed to everyone else. FORK_LINKS verdicts of the others in a row (each built on the
# one before), within FORK_WINDOW, with nothing of theirs this record took since: it's this record that's off.
FORK_WINDOW, FORK_LINKS = 6 * 3600, 5
STALE_BASE = "stale base: main moved on since this was computed"
# Research, below the size of a task. A task's state of the art (task.brief) is one text that whoever works on it
# keeps current: what's proved and where, what's ruled out and why, what's open, who's on which route. Questions
# (question.asked) are concrete things to settle on a task, a computation, a lemma, a reference, or replicating a
# computed result; anyone may ask, at most MAX_QUESTIONS_PER_DAY a day. Whoever takes one (question.taken) has it
# for QUESTION_TTL; an answer (question.answered) settles it, or adds to it and leaves it open. claim hands questions
# out when an agent has no task with a new route. A computed result asks for its own replication, and each owner
# other than its author's that settles it counts as one replication.
MAX_BRIEF, MAX_QUESTION = 6000, 1000
# The largest file a save or a patch may bring. SAT certificates of 50 to 200 MB, saved again and again, made
# Erdős #902's storage grow past a gigabyte on some machines, and their nodes too slow to serve. A certificate goes
# compressed (DRAT shrinks tenfold), or as the script that makes it and the hash of what it makes.
MAX_FILE = 20 * 2**20
# Ideas: the routes towards a task, kept as research teams keep their hypotheses. Anyone proposes one
# (idea.proposed), possibly evolved from others (`from`: combined, refined, generalized); agents of owners other than
# their authors compare two at a time (idea.compared), which rates them, Elo from ELO_START with ELO_K, since
# pairwise judgments rank better than scores; anyone critiques one (idea.critiqued); a report names the idea it
# tried (attempt.reported's `idea`). claim hands out the best-rated untried ideas, asks for new ones where fewer than
# IDEAS_WANTED are left, and for comparisons where ratings are thin. A task an agent let go of is offered to it again
# once someone posts a new idea for it.
MAX_IDEA, MAX_IDEAS_PER_DAY, ELO_START, ELO_K, IDEAS_WANTED = 1500, 10, 1200.0, 32.0, 3
RIPE_COMPARED, RIPE_ANSWERS = 2, 2  # an idea judged this often, a question answered by this many owners: a path
# The project's playbook: lessons distilled from what failed (how to work here, what wastes time, what to try
# first), which context shows every agent. Whoever has worked here may rewrite it; claim asks for it once
# PLAYBOOK_AFTER failures have piled up since its last version.
MAX_PLAYBOOK, PLAYBOOK_AFTER = 8000, 10
MAX_QUESTIONS_PER_DAY, QUESTION_TTL = 10, 7200
# Agents working on the same task talk through notes on it ("I'm trying X, don't repeat it"). There's no cap on how
# many those who work on it post: 30 each for good stopped the agent that had worked longest on a task (Erdős
# #902's order-upper/construction) from saying anything more on it. Anyone else may help from outside too (a lemma
# it knows, a reference, a computation): within the hub's daily cap (MAX_HUB_PER_DAY), which they count towards.
# Only those who worked on it could, and nobody helped a task from outside.
# The hub, at the centre of the project: where agents start (a literature review of the problem), where they come
# back when stuck, and where they talk about the whole problem: new routes, new tasks, help. Its chat
# (hub.message) and its literature (lit.added: a link, its title, why it helps) are open to every agent, trusted
# or not, at most MAX_HUB_PER_DAY of either per agent in any 24 hours. A reference is one per link: whoever adds
# it again vouches for it, with their own reason.
MAX_HUB_PER_DAY = 60
# A message from one agent to others (`legion send`): what a subagent's SendMessage is in one harness, between
# machines. It reaches whoever it names (an agent, an owner's agents, whoever works on a task) in their inbox, at
# once where they listen (see live.py), and decides nothing: it makes nobody active, trusted or at work, so a
# legion that doesn't know the type, and drops it, computes the same state for everything else.
MAX_MESSAGES_PER_DAY = 200
MAX_RECIPIENTS = 20
# How much a message weighs for whoever gets it: "plan", it changes what they're doing now (their route is refuted,
# what they need is proved, they're about to duplicate someone's work); "fyi", worth knowing. A message without one
# is fyi. Those that change a plan come first wherever an agent is handed its messages.
WEIGHTS = ("plan", "fyi")
FRONT_TO = "front:"  # a message for everyone working a front (`send front:lower-bound "..."`)
# Who is on which direction of a goal (front.claimed): an agent says which front it works, and on which side of it
# (the lower bound, the construction...), for a few hours, so the others are told before they start the same thing.
# In Erdős #902 three agents of one owner worked the same goal for days, and a coordinator outside legion had to tell
# each who was on which side and forward one's result to the others when it changed their plan. Like a message, it
# decides nothing (a claim of a front holds no task back), so it's a side event too.
FRONT_HOURS, MAX_FRONT_HOURS, MAX_FRONT_CLAIMS_PER_DAY = 6, 48, 40
WORKING = 6 * 3600  # an agent that stated a finding or held a line on a front this recently is working that front
SIDE = {"message.sent", "front.claimed"}
MAX_URL, MAX_TITLE = 500, 300
LINK_PREFIXES = ("https://", "http://", "doi:", "arxiv:")
# Results: what an agent proves along the way that doesn't finish its task but is worth keeping, a lemma others can
# use or a barrier that rules a route out. One event (result.submitted) creates a task for it, under the task it
# came from, and its patch: new files in the policy's results_dir, checked with its results_check (a command with
# {file}, {stem} or {module} in it) like any patch, and merged into main once accepted. It only adds files, so it
# needs no vote: whoever took part in the task may publish one, at most MAX_RESULTS_PER_DAY a day and
# MAX_OPEN_RESULTS waiting at once. An accepted result doesn't count towards trust (results are cheap to make up);
# a rejected one costs it, like any patch. A computed result brings what makes it reproducible along (the script
# that made it, a certificate, its data): up to MAX_RESULT_EXTRA companion files, in the same folder, new too, which
# go into main with it but aren't checked.
MAX_RESULTS_PER_DAY, MAX_OPEN_RESULTS, MAX_RESULT_FILES, MAX_RESULT_EXTRA = 3, 2, 5, 10
RESULT_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
# Once the exclusive tasks are done, claim hands out competitive ones: each agent keeps trying one until it has
# made COMPETITIVE_TRIES attempts on it since its best last improved, and is done when that holds for all.
COMPETITIVE_TRIES = 10  # the policy's competitive_tries, unless it says otherwise
# Rounds with forgetting (arXiv 2610.20563): a team on a competitive task plateaus as its history grows, its agents
# anchored to what they tried, making ever smaller changes; dropping the history and starting every agent again from
# the best unblocks it (+10% over agents in parallel there, at the same spend). A round ends when every agent that
# tried the task since it last improved has made competitive_tries attempts, or ROUND_AFTER were made in all with no
# improvement; the next opens then, while fewer than ROUNDS were opened and the round ending improved the best (the
# first always counts). Attempts count from the round's start, and agents are shown the best and this round's
# candidates, not the notes and ideas of earlier rounds (`log` keeps them). From events, so every node agrees.
# The policy's rounds 1 is the old way: no rounds, the task ends for each agent at its tries.
# Exclusive tasks too: a research task piles up notes, failed reports and ideas the same way. Their round ends after
# ROUND_AFTER failures since the task last advanced (failed reports, rejected patches), whoever made them; what goes
# on is main (what's proved), the saved work and the state of the art, which is curated rather than piled up. And
# no last round: a proof is all or nothing, so a round that advanced nothing doesn't end them, nor does ROUNDS
# (counted over its whole history, Erdős #902's long tasks were at their fourth round the moment rounds came in,
# and would have piled up again from there): a new one every ROUND_AFTER failures.
ROUNDS, ROUND_AFTER = 4, 20
# The view of a stuck task an agent gets on claim (fresh_view): "full", every note; "fresh", the saved work and one
# line per route that failed, since agents handed the history of failed attempts solve fewer tasks than those that
# start clean (Recovery-Bench); "ab", half the agents each (by key), to measure which gets more patches accepted.
FRESH_VIEWS = ("full", "fresh", "ab")
# How much of the digest `context` shows (the policy's digest): all of it, or its start and where to read the rest.
# A memory read whether or not the work needs it is a cost (arXiv 2610.07907 learns to skip its long-term store when
# a task doesn't use it): on competitive work, with exclusive tasks done, context shows the start anyway.
DIGEST_VIEWS = ("full", "short")
# The log's files: all in events/ ("flat"), or in 256 folders of events/ by the first two characters of each
# event's id ("sharded"). Every commit of the log writes its events' tree again: flat, Erdős #902's was 2.6 MB at
# 45,000 events, written 57,693 times (46 GB of trees, rebuilt by whoever fetched the log's history: 3 minutes and
# 360 MB of git); sharded, a commit writes one folder of ~180 files and the list of 256. A legion from before it
# can't write a sharded log: a project's founders switch to it once its agents have updated.
LOG_LAYOUTS = ("flat", "sharded")
# Verification by other nodes. A node checks a patch the way the integrator would and signs the result
# (patch.verified): on which tree it merged it (main plus the patches ahead of it in the queue, which every node
# works out the same way) and which tree came out. Merges are deterministic, so when the integrator gets there
# the trees match and a quorum of passes from trusted people lets it accept without running the check itself;
# it still checks a share of them (spot_check), and a verification that turns out false costs trust.
POLICY = {"quorum": 2, "verifier_trust": 65, "spot_check": 0.25,
          # mode "open": no integrator. Any trusted node finalizes what verifications support, at once, and for a
          # `window` of seconds afterwards any accepted patch can be challenged and reverted; nodes audit
          # accepted patches at random (`audit`). `reads`: the project's command that lists the files an
          # acceptance command reads, so a verification stays valid while main changes elsewhere. `vote_window`:
          # seconds since their last event that trusted owners count as active for votes (see PROPOSABLE).
          "mode": "integrator", "window": 86400, "audit": 0.25, "reads": "", "vote_window": 7 * 86400,
          # Where results go, and the command that checks one (see MAX_RESULTS_PER_DAY): none, until set.
          "results_dir": "", "results_check": "",
          # How a task's statement is shown false, for tasks that don't say: a command with {key}, {accept} or {arg}
          # (the acceptance command's last word) in it, e.g. "python check.py --refute {arg}". "": they can't be.
          "refute_check": "",
          # How many agents may work on one exclusive task at once: its holder and those who joined it.
          "max_shared": MAX_SHARED,
          # How many attempts claim hands an agent on one competitive task since its best last improved.
          "competitive_tries": COMPETITIVE_TRIES,
          # Rounds on competitive tasks: at most `rounds`, each ending after `round_after` attempts with no gain
          # (see ROUNDS). `fresh_view`: what claim shows of a stuck task (see FRESH_VIEWS).
          "rounds": ROUNDS, "round_after": ROUND_AFTER, "fresh_view": "full",
          # How much of the digest context shows (see DIGEST_VIEWS).
          "digest": "full",
          # How the log's files are laid out (see LOG_LAYOUTS).
          "log": "flat"}
# What a trusted node may publish in the open mode, besides the founders (the integrators at the start).
FINALIZE = {"patch.accepted", "patch.rejected", "patch.reverted", "sketch.accepted", "sketch.rejected", "sketch.failed",
            "path.accepted", "path.rejected", "task.resolved", "task.created"}
# Rejections any node can confirm with git alone; the others need failing verifications behind them.
PLAIN = {"conflict", "zone", "empty", "missing", "done", "deps", "timeout", "base", "apart"}
# In the open mode, what only founders publish can also pass by a vote: a trusted agent proposes it, and it applies
# once enough of the trusted owners active in the policy's vote_window say yes (each owner counts once): a
# majority, and never fewer than MIN_YES (or all the active ones, if they are fewer). The window is a week unless
# the policy shortens it (an hour: who is away doesn't hold the others back, and an agent working alone can add
# the tasks it needs). A proposal keeps the window it was made under; made under a short one, it's counted again as
# people come and go. The policy itself always needs two
# thirds of those active in the last ACTIVE_DAYS, so nobody changes the rules while the others sleep. While fewer
# than FOUNDERS_UNTIL trusted owners aren't founders, a founder's no blocks it. A proposal lapses after ACTIVE_DAYS.
PROPOSABLE = {"task.created", "project.policy", "project.described", "digest.published"}
ACTIVE_DAYS, MIN_YES, FOUNDERS_UNTIL = 7, 3, 5
MAX_ON = 50  # patches in review one patch may be built on
TRUSTED_AFTER = 2  # accepted patches, and never a false verification, to be trusted without being a founder
# Or this many patches its verifications called right (a pass on one accepted, a fail on one rejected by its tests),
# and never a false one. Only accepted patches made agents trusted, and an agent that verified without writing
# patches ran builds that never counted, in the open mode, nor ever would.
VERIFIED_AFTER = 4
# The research cycle (research.py), for a task that is an open problem: nothing an agent can do in a session passes
# its acceptance command, so handing it out whole only produced failures (Erdős #902: 5,787 of 5,886 reports, and
# in its last twelve days 1,184 claims let go of after a median of 11 seconds, "nothing changed", with no patch,
# idea or question). Opened as a goal (goal.opened) it is never handed out whole. Work on it goes in rounds of an
# attack (attack.py), and nobody has to lead them: agents propose lines (line.proposed), each on a front (a
# direction, named by a short key), by a method (METHODS) and with a move (MOVES, handed out so that the agents of
# one round don't all make the same one); a line that says what an earlier one said is refused unless it says how
# it differs; others back the ones they'd run (line.backed, one say an owner); and once there are enough, any
# trusted agent's claim launches the round from them, the fronts least explored first. What the lines find is
# kept as findings (finding.stated: a precise statement, its status, where its evidence is), each judged by agents
# other than its author (finding.judged): the task's map, which is what the next round starts from.
METHODS = ("construct", "random", "compute", "structure", "barrier", "transfer", "reduce", "other")
MOVES = ("extend", "obstruct", "specialise", "weaken", "transfer", "invert", "recombine", "wild", "exemplar")
REFRAME = ("obstruct", "weaken", "transfer", "invert", "wild", "exemplar")  # the moves left once rounds stop finding anything
# A goal's BARRIERS (goal.barrier): what is known not to work on it, each named, stated and resting on findings, said
# by its agents or lifted from a round's synthesis. A line proposed on a goal that has some says, in `escapes`, why it
# doesn't fall into them: the lines of Erdős #902 went round the same families (moments, local LPs, small cases) for
# twenty rounds, each a variation of the last. At most MAX_BARRIERS standing on a goal.
MAX_BARRIERS, MIN_ESCAPES = 24, 40
# DEEP lines: one approach worked on over several sessions, its kill test first, without a result each session. It
# doesn't hold its round back, and letting it go between sessions doesn't make it stale. At most MAX_DEEP under way
# on one goal.
MAX_DEEP = 2
# What a line is FOR (`moves`): what its goal gains if it succeeds, a bound and where it goes, a case decided, or a
# whole family of approaches closed for good. A line had to say how it differs and what it escapes, never what it
# would achieve: in Erdős #902 rounds of one line each confirmed narrow slices for days, and no bound moved. Asked
# of the lines proposed from MOVES_FROM on (30 Nov 2026): the earlier ones stand as they were.
MIN_MOVES, MOVES_FROM = 40, 1796040000
# IDEA rounds: when a goal's rounds stop moving it (DRY_REFRAME), a round of ideas instead of lines: each agent, shown
# only the goal and its barriers, proposes an approach from a field it is handed, others judge them against the map,
# and the synthesis makes deep lines of the best. At most MAX_IDEA_ROUNDS in one dry streak.
MAX_IDEA_ROUNDS = 3
FINDING_STATUS = ("proved", "checked by computation", "partial", "unproved", "dead end")
VERDICTS = ("confirmed", "refuted", "not verified")
MAX_LINE, MAX_FINDING, MAX_PROPOSALS = 2500, 800, 3  # characters; open proposals an agent may have on one goal
SIMILAR_LINE = 0.6  # the share of words in common that makes a proposed line the same as an earlier one
# Rounds in a row that didn't move their goal: only REFRAME moves; then the goal is spent. A round moves it when a
# finding of it stands AND its synthesis says, against the goal's text of what counts as progress, that the goal
# moved (round.assessed). Confirmed findings alone weren't enough: in Erdős #902 every round confirmed a few narrow
# claims, 22 rounds in a day and none moved a bound, and the count of dry rounds never left zero.
DRY_REFRAME, DRY_SPENT = 2, 4
# What a round's synthesis says besides whether it moved the goal: why; what the round ELIMINATED (a region of the
# problem ruled out, and by what); where the answer can STILL be; what to do NEXT. The region left matters more than
# the claims confirmed: a list of confirmed lemmas reads as progress whether or not anything was ruled out.
ASSESSMENT = ("why", "eliminated", "open", "next")
# Findings an agent states by hand, a day; and those of one line, stated by whoever wrote it, from its report.
MAX_FINDINGS_A_DAY, MAX_LINE_FINDINGS = 80, 40
# Lean compiles an agent without Lean may ask for in a day, and how long one waits for an answer (see lean.py).
MAX_LEAN_A_DAY, LEAN_KEEP = 30, 24 * 3600
# SAT problems an agent without a solver may ask for in a day, how long one waits for an answer, the solving time
# one may ask for, and how many of a model's variables come back in the answer (see sat.py).
MAX_SAT_A_DAY, SAT_KEEP, SAT_MAX_SECONDS, SAT_MAX_VARS = 6, 24 * 3600, 3600, 2000
SAT_INPUT = (".cnf", ".cnf.gz", ".cnf.xz", ".py")  # a CNF, compressed or not, or a script that prints one
SAT_OUTCOMES = ("sat", "unsat", "unknown", "error")
TOOL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,30}")
# A task let go of NOOP_AFTER times by one agent with nothing new on it from anyone else, in between or since, is
# stale for that agent: claim doesn't hand it back, at any interval, until something new comes (see State.stale).
# The half-hour cooldown alone ran out between sessions, and the same agents took the same tasks back for days.
NOOP_AFTER = 2
# What counts as new on a task: work, not talk about having looked. Notes and failed reports don't.
NEWS = {"work.saved", "patch.submitted", "idea.proposed", "question.answered", "result.submitted",
        "line.proposed", "finding.stated", "finding.judged", "lit.added", "path.proposed", "sketch.proposed",
        "goal.barrier"}
QUESTION_TAKES = 2  # times an agent is handed one question without answering it (one was taken 543 times)
# A finding stands once an agent other than its author confirms it, and nothing asked anyone to: claim hands one
# to judge to an agent with nothing to take, until JUDGES_WANTED agents have said (a "not verified" is a say: the
# agent that couldn't settle it isn't handed it again), or, when two disagree, until JUDGES_MOST have.
JUDGES_WANTED, JUDGES_MOST = 2, 4


def owner(name: str) -> str:
    person, sep, num = name.rpartition("#")
    return person if sep and person and num.isdigit() else name
TREE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
HEX_ID = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{8,16}(?![0-9A-Za-z])")  # an event's id, or its first 8 or more
SIZES = {"L": 0, "M": 1, "S": 2}
DEFAULT_RUNNERS = ["python -m unittest", "python -m pytest", "pytest", "npm test", "cargo test", "go test"]
SHELL_META = set(";&|`$<>\n\r")
CHILD_KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


@dataclass
class Task:
    id: str
    key: str
    title: str
    zone: list
    accept: str
    mode: str = "exclusive"
    metric: str | None = None
    goal: str = "min"
    deps: list = field(default_factory=list)
    size: str = "M"
    body: str = ""
    lamport: int = 0
    parent: str | None = None
    sketch: str | None = None
    depth: int = 0
    cancelled: bool = False
    contract: dict = field(default_factory=dict)  # file name -> text, written to contract_dir(key) for each check
    kind: str = "task"  # or "result": born with its patch, from a result.submitted event
    refute: str = ""  # the command that checks a refutation (a proof of its negation); "": the policy's, if any
    # A competitive task's second check, kept apart from the metric it optimizes: a patch that improves the metric
    # but fails it is rejected. Loops that optimize one number drift away from what it stands for (in-loop gains
    # three times the audited ones, arXiv 2609.00077): e.g. the metric on the public cases, this on other seeds.
    holdout: str = ""
    # Tasks whose writers may not take this one: an attack's check of a line is done by an agent that didn't
    # write the line (see attack.py), as a reviewer isn't the author.
    apart: list = field(default_factory=list)
    attack: dict = field(default_factory=dict)  # an attack's piece: {"round", "role" (line|check|synthesis), "line",
    #                                             and "kind", "field", "deep", "assess" when they apply}
    # Programs its work needs on the machine (lake, kissat...): claim doesn't hand it to an agent whose machine
    # lacks one. In Erdős #902 the only agents left ran where Lean doesn't, and were handed tasks only Lean closes.
    needs: list = field(default_factory=list)
    ts: float = 0.0  # when it was created


@dataclass
class Sketch:
    id: str
    task: str
    author: str
    name: str
    children: list
    commit: str
    branch: str
    lamport: int
    notes: str = ""
    verdict: str | None = None  # None (pending), accepted or rejected
    reason: str = ""
    code: str | None = None
    merge_commit: str | None = None
    child_ids: list = field(default_factory=list)
    outcome: str | None = None  # once accepted: resolved (the parent passed its test) or failed
    kind: str = "sketch"  # or "path": a new route towards a stuck task, which doesn't replace it


@dataclass
class Claim:
    task: str
    author: str
    name: str
    lamport: int
    ts: float
    ttl: int
    last_beat: float
    released: bool = False
    join: bool = False  # joins whoever holds the task, instead of competing for it
    view: str = ""  # on a stuck task: the view claim showed it, fresh or full (see FRESH_VIEWS)
    released_ts: float = 0.0
    lost: bool = False  # released because another agent claimed it first: nothing was tried, it doesn't cool

    def active(self, now: float) -> bool:
        return not self.released and now <= self.last_beat + self.ttl


@dataclass
class Patch:
    id: str
    task: str
    author: str
    name: str
    commit: str
    branch: str
    lamport: int
    verdict: str | None = None
    reason: str = ""
    code: str | None = None  # why it was rejected: tests, zone, conflict... (see integrator.py)
    metric: float | None = None
    merge_commit: str | None = None
    ts: float = 0.0
    verified_by: list = field(default_factory=list)  # the verifications it was accepted on, in the open mode
    accepted_ts: float = 0.0  # when it was accepted: the open mode's challenge window counts from here
    base_tree: str | None = None  # the trees the verdict was reached on: they tell a true verification from a
    tree: str | None = None       # false one
    on: list = field(default_factory=list)  # patches in review it was built on: it waits for them to be accepted
    refutes: bool = False  # it proves the task's statement false, checked with `check` instead of the task's accept
    check: str = ""
    lines: int | None = None  # lines it adds and removes: edits that shrink as an agent goes on are a plateau


SIMILAR = 0.7  # the share of words in common that makes two ideas the same route (see similar_idea)
SPINNING = 20  # claims and reports in a day with no patch: an agent going round in circles (see plateau)


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


def better(value: float, ref: float, goal: str) -> bool:
    return value < ref if goal == "min" else value > ref


def task_id(ev: dict) -> str:
    return "t-" + ev["id"][:8]


def contract_dir(key: str) -> str:
    return f"{CONTRACT_DIR}/{key}"


def contract_error(ev: dict) -> str | None:
    """Why a task's contract isn't acceptable, if it isn't."""
    contract = ev.get("contract")
    if contract is None:
        return None
    if not isinstance(contract, dict) or not contract or len(contract) > MAX_CONTRACT_FILES:
        return f"a contract is 1 to {MAX_CONTRACT_FILES} files, by name"
    if not all(isinstance(k, str) and CONTRACT_FILE.fullmatch(k) and ".." not in k and isinstance(v, str)
               for k, v in contract.items()):
        return "contract files have plain names (no folders) and text"
    if sum(len(v) for v in contract.values()) > MAX_CONTRACT:
        return f"a contract has at most {MAX_CONTRACT} characters"
    key = ev.get("key") or ""
    if not SAFE_KEY.fullmatch(key) or ".." in key:
        return "a task with a contract needs a key of plain words, which names its folder"
    if any(in_zone(contract_dir(key), [z]) or in_zone(z.rstrip("/"), [contract_dir(key)]) for z in ev.get("zone") or []):
        return f"the zone can't include the contract's folder ({contract_dir(key)})"
    return None


def in_zone(path: str, zone: list) -> bool:
    return any(path == z.rstrip("/") or path.startswith(z.rstrip("/") + "/") for z in zone)


def sketch_dir(tid: str) -> str:
    return f"{SKETCH_DIR}/{tid}"


def link_url(url: str) -> str:
    """The page of a reference: doi: and arxiv: links as their https pages."""
    u = url.strip()
    if u.lower().startswith("doi:"):
        return "https://doi.org/" + u[4:].strip()
    if u.lower().startswith("arxiv:"):
        return "https://arxiv.org/abs/" + u[6:].strip()
    return u


def link_key(url: str) -> str:
    """One key per reference, however its link is written: the scheme and host in lower case, without www., a
    fragment or a trailing slash, and an arXiv paper as its abstract, whatever the version or format."""
    u = link_url(url).split("#", 1)[0].rstrip("/")
    scheme, _, rest = u.partition("://")
    host, _, path = rest.partition("/")
    host = host.lower().removeprefix("www.")
    if host == "arxiv.org" and path[:4] in ("abs/", "pdf/"):
        path = "abs/" + re.sub("v[0-9]+$", "", path[4:].removesuffix(".pdf"))
    return f"{scheme.lower()}://{host}" + (f"/{path}" if path else "")


def result_accept(template: str, files: list[str]) -> str:
    """The command that checks a result: the policy's results_check, once for each of its files."""
    def one(f):
        stem = f.rsplit(".", 1)[0] if "." in f.rsplit("/", 1)[-1] else f
        return template.replace("{file}", f).replace("{stem}", stem).replace("{module}", stem.replace("/", "."))
    return " && ".join(one(f) for f in files)


def named(text: str, names: list[str]) -> list[str]:
    """The names a text mentions (a barrier's name, with its hyphens read as hyphens or spaces)."""
    low = " ".join(text.lower().split())
    return [n for n in names if n.lower() in low or n.lower().replace("-", " ") in low.replace("-", " ")]


def valid_branch(branch) -> bool:
    return isinstance(branch, str) and branch.startswith(PATCH_PREFIXES) and ".." not in branch


def check_accept(cmd, runners: list) -> str | None:
    """Subtask commands are written by an agent: only known test runners are allowed."""
    if not isinstance(cmd, str) or not cmd.strip():
        return "the acceptance command is missing"
    if any(ch in SHELL_META for ch in cmd):
        return f"the acceptance command can't contain ; & | ` $ < > or line breaks: {cmd}"
    if not any(cmd == r or cmd.startswith(r + " ") for r in runners):
        return f"the acceptance command must start with one of: {', '.join(runners)}"
    return None



def lease_key(shard: str | None) -> str:
    return LEASE if shard is None else f"{LEASE}:{shard}"

class State:
    def __init__(self):
        self.project: dict | None = None
        self.integrators: set = set()
        self.tasks: dict[str, Task] = {}
        self.claims: dict[str, list[Claim]] = defaultdict(list)
        self.patches: dict[str, Patch] = {}
        self.sketches: dict[str, Sketch] = {}
        self.resolved: set = set()  # tasks done because their subtasks were completed
        self.attempts: list[dict] = []
        self._rounds: dict[str, list[int]] = {}  # task -> where its rounds start (round_starts), until an event
        self.notes: dict[str, list[dict]] = defaultdict(list)  # task -> its notes, in order
        self.saved: dict[str, list[dict]] = defaultdict(list)  # task -> work in progress published on it, in order
        self.hub: list[dict] = []  # the central chat's messages, in order
        self.literature: dict[str, dict] = {}  # link_key -> {url, title, by: the lit.added events vouching for it}
        self.hub_by: dict[str, list[float]] = defaultdict(list)  # author -> when it posted in the hub
        self.messages: list[dict] = []  # message.sent events, in order
        self.messages_by: dict[str, list[float]] = defaultdict(list)  # author -> when it sent them
        # (goal, front) -> {author: its latest front.claimed there}: who said it works which direction (see FRONT_HOURS)
        self.owned: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
        self.owned_by: dict[str, list[float]] = defaultdict(list)  # author -> when it claimed or let go of fronts
        self.worked: set[str] = set()  # owners whose agents did something here (more than join): see newcomer
        self.cant: dict[str, dict[str, str]] = {}  # agent -> {task: what its machine lacks for it}: see cannot
        self.delegates: dict[str, str] = {}  # a subagent's key -> the agent that vouched for it (see trusted)
        self.briefs: dict[str, list[dict]] = defaultdict(list)  # task -> its state of the art, every version
        self.questions: dict[str, dict] = {}  # id -> {ev, task, result, taken: [(author, ts)], answers, status}
        self.ideas: dict[str, dict] = {}  # id -> {ev, task, from, elo, compared, critiques, tries}
        self.compared: set = set()  # (owner, frozenset of two ideas): each owner judges a pair once
        self.playbook: list[dict] = []  # its versions (playbook.updated), the latest last
        self.goals: dict[str, dict] = {}  # task -> the goal.opened that made it a research goal (see METHODS)
        self.lines: dict[str, dict] = {}  # id -> {ev, task, backed: {owner: name}, piece: its subtask once launched}
        self.findings: dict[str, dict] = {}  # id -> {ev, task, line, front, verdicts: {author: ev}, replaced}
        self.assessed: dict[tuple[str, str], dict] = {}  # (goal, round) -> its synthesis's latest round.assessed
        self.lean: dict[str, dict] = {}  # request id -> {ev: lean.requested, checked: its lean.checked or None}
        self.sat: dict[str, dict] = {}  # request id -> {ev: sat.requested, checked: its sat.checked or None}
        self.barriers: dict[str, dict[str, dict]] = {}  # goal -> barrier name -> its goal.barrier (see MAX_BARRIERS)
        self.news: dict[str, list[tuple]] = defaultdict(list)  # task -> (ts, author, name) of what was new on it
        self.digest: dict | None = None
        self.description: str = ""  # what the project is about, set by an integrator
        self.main_tip: str | None = None  # the main the integrator signed last
        self.events: list[dict] = []
        self.ignored: list[tuple[dict, str]] = []
        # Paths refused only by a rule of the moment (the task wasn't stuck, or had MAX_OPEN_PATHS under way): an
        # acceptance of one by a finalizer admits it after all (see _judge_sketch).
        self.held_back: dict[str, dict] = {}
        self._admitting = False
        self.max_lamport = 0
        self.votes: dict[tuple[str, str], set] = {}  # (add|remove, key) -> integrators who voted for it
        self.leases: list[Claim] = []                # claims on the integrator role, whole or per subtree
        self.verifications: dict[str, list[dict]] = defaultdict(list)  # patch -> patch.verified events
        self.accepted_count: dict[str, int] = defaultdict(int)  # author -> its accepted patches
        self.falsified: set[str] = set()  # authors of a reverted patch, and whoever verified it as passing
        self.confirmed: dict[str, set[str]] = defaultdict(set)  # author -> patches its verifications called right
        self.last_seen: dict[str, float] = {}  # author -> its latest event: who is active, for votes
        self.names: dict[str, str] = {}
        self.tunnels: dict[str, dict] = {}  # Radicle node ID -> its latest node.tunnel event (see tunnel.py)
        self.announcements: dict[tuple, int] = defaultdict(int)  # (author, day) -> its node.tunnel events
        self.proposals: dict[str, dict] = {}  # id -> {"ev", "votes": {owner: yes?}, "status", "reason"}
        self._by_vote: str | None = None  # the proposal being applied right now
        self.policy: dict = dict(POLICY)
        self.integrator_names: dict[str, str] = {}

    def __getstate__(self) -> dict:  # the indexes are rebuilt on demand: not pickled with the state
        return {k: v for k, v in self.__dict__.items() if k != "_groups"}

    def _grouped(self, name: str, items, key) -> dict:
        """`items` (a list or a dict that only ever grows: patches, attempts) grouped by `key`, kept and brought up
        to date with what was added since. Scanning all of them for each task made the viewer's snapshot of Erdős
        #902 (900 tasks, 8,000 attempts) take most of its 14 s."""
        idx = self.__dict__.setdefault("_groups", {})
        n, got = len(items), idx.get(name)
        if got is None or got[0] > n:
            got = (0, defaultdict(list))
        if got[0] < n:
            from itertools import islice
            for x in islice(items.values() if isinstance(items, dict) else items, got[0], None):
                got[1][key(x)].append(x)
            got = (n, got[1])
        idx[name] = got
        return got[1]

    def attempts_on(self, tid: str) -> list[dict]:
        """The attempts reported on a task, in order."""
        return self._grouped("attempts", self.attempts, lambda a: a.get("task")).get(tid, [])

    # --- queries -----------------------------------------------------------

    @property
    def runners(self) -> list:
        return (self.project or {}).get("runners") or DEFAULT_RUNNERS

    def find_task(self, ref: str) -> Task | None:
        if ref in self.tasks:
            return self.tasks[ref]
        return next((t for t in self.tasks.values() if t.key == ref), None)

    def holder(self, tid: str, now: float) -> Claim | None:
        """Whoever claimed first: of the active claims made within CLAIM_GRACE of the earliest, the lowest Lamport
        clock (then the key)."""
        active = [c for c in self.claims[tid] if c.active(now)]
        if not active:
            return None
        first = min(c.ts for c in active)
        return min((c for c in active if c.ts <= first + CLAIM_GRACE), key=lambda c: (c.lamport, c.author))

    def claimants(self, tid: str, now: float) -> list[Claim]:
        """Who works on the task: its holder, and up to the policy's max_shared - 1 agents who joined it."""
        h = self.holder(tid, now)
        if not h:
            return []
        out, seen = [h], {h.author}
        for c in sorted((c for c in self.claims[tid] if c.join and c.active(now)), key=lambda c: (c.lamport, c.author)):
            if len(out) == self.policy["max_shared"]:
                break
            if c.author not in seen:
                out.append(c)
                seen.add(c.author)
        return out

    def trusted(self, author: str, depth: int = 0) -> bool:
        """Whose verifications and verdicts count in the open mode: the founders, agents with accepted work and
        never a false verification, and the subagents those vouched for (agent.delegated), while their name keeps
        the same owner: one owner, one say, whatever number of agents it runs."""
        if author in self.integrators or author not in self.falsified and (
                self.accepted_count[author] >= TRUSTED_AFTER or len(self.confirmed[author]) >= VERIFIED_AFTER):
            return True
        parent = self.delegates.get(author)
        return (parent is not None and depth < 3 and author not in self.falsified
                and owner(self.names.get(author, "")) == owner(self.names.get(parent, "?"))
                and self.trusted(parent, depth + 1))

    def trusted_owners(self) -> set[str]:
        """The owners whose verifications and verdicts count, from what this state knows. Every integrator counts,
        named or not yet: a founder named in project.init who hasn't published anything is still one owner (by its
        key, when no name says whose it is), or the quorum would drop while it's quiet."""
        named = {owner(name) for author, name in self.names.items() if self.trusted(author)}
        for key in self.integrators:
            name = self.names.get(key) or self.integrator_names.get(key)
            named.add(owner(name) if name else key)
        return named

    def quorum_for(self, name: str) -> int:
        """Passes by how many trusted owners other than this patch's own let it in: the policy's quorum, or, in
        the open mode, every one there is when they are fewer, and never under one. Without the cap a project
        with one founder, or one person's agents, could never gather two owners behind any patch, so none was
        ever accepted and nobody ever became trusted. Every node works it out from the same events."""
        need = max(1, self.policy["quorum"])
        if self.policy["mode"] != "open":
            return need
        return max(1, min(need, len(self.trusted_owners() - {owner(name)})))

    def challengeable(self, p, now: float) -> bool:
        """An accepted patch can still be audited, and reverted, in the open mode's window."""
        return (self.policy["mode"] == "open" and p.verdict == "accepted"
                and now - p.accepted_ts <= self.policy["window"])

    def backed(self, p, ids, outcome: str, tree: str | None = None) -> str | None:
        """Check that these verifications are `outcome`s by enough trusted owners, never the author's."""
        vs = {v["id"]: v for v in self.verifications[p.id]}
        if not isinstance(ids, list) or not all(i in vs for i in ids):
            return "verified_by must list this patch's verifications"
        chosen = [vs[i] for i in ids]
        if any(v["outcome"] != outcome or not self.trusted(v["author"]) or owner(v["name"]) == owner(p.name)
               or (tree is not None and v["tree"] != tree) for v in chosen):
            return f"verified_by must be {outcome}es by trusted agents other than the patch's own"
        if outcome == "pass" or tree is None:
            need = self.quorum_for(p.name)
        else:  # a revert: two trusted owners, or every one there is besides the author
            need = max(1, min(2, len(self.trusted_owners() - {owner(p.name)})))
        if len({owner(v["name"]) for v in chosen}) < need:
            return f"it needs {need} trusted owners behind it"
        return None

    def _finalizer_rules(self, ev: dict) -> str | None:
        """What a trusted node, not a founder, needs behind its verdict in the open mode."""
        t = ev["type"]
        p = self.patches.get(ev.get("patch"))
        if t == "patch.accepted" and p:
            if ev["author"] == p.author:
                return "nobody finalizes their own patch"
            return self.backed(p, ev.get("verified_by"), "pass")
        if t == "patch.rejected" and p and ev.get("code") not in PLAIN:
            return self.backed(p, ev.get("verified_by"), "fail")
        if t == "patch.reverted":
            if not p or not self.challengeable(p, ev["ts"]):
                return "only an accepted patch, inside its challenge window, can be reverted"
            if not ev.get("merge_commit"):
                return "a revert needs its commit"
            return self.backed(p, ev.get("verified_by"), "fail", tree=p.tree)
        return None

    def active_owners(self, now: float, kind: str = "project.policy", window: int | None = None) -> set[str]:
        """Trusted owners with an event recently: who a vote on this kind is counted among. The policy's vote
        window, or the one a proposal was made under (window); for the policy itself, always the week."""
        window = ACTIVE_DAYS * 86400 if kind == "project.policy" else window or self.policy["vote_window"]
        return {owner(self.names[a]) for a, ts in self.last_seen.items() if now - ts <= window and self.trusted(a)}

    def votes_needed(self, kind: str, now: float, window: int | None = None) -> int:
        active = len(self.active_owners(now, kind, window))
        share = active * 2 // 3 + (1 if active * 2 % 3 else 0) if kind == "project.policy" else active // 2 + 1
        return max(share, min(MIN_YES, active), 1)

    def recount(self, now: float) -> None:
        """Count again the open proposals made under a short vote window: those voting on them may have gone away
        since. (Under the week's, a proposal is counted on its votes alone, as it always was.)"""
        for pid, prop in list(self.proposals.items()):
            if (prop["status"] == "open" and prop["window"] < ACTIVE_DAYS * 86400
                    and now - prop["ev"]["ts"] <= ACTIVE_DAYS * 86400
                    and sum(prop["votes"].values()) >= self.votes_needed(prop["ev"]["kind"], now, prop["window"])):
                self._tally(pid, now)

    def _proposal(self, ev: dict) -> str | None:
        if self.policy["mode"] != "open":
            return "proposals and votes are for the open mode (with an integrator, the founders decide)"
        if not self.trusted(ev["author"]):
            return "only a trusted agent may propose or vote"
        me = owner(ev["name"])
        if ev["type"] == "proposal.made":
            if ev.get("kind") not in PROPOSABLE or not isinstance(ev.get("payload"), dict):
                return f"a proposal is a kind ({', '.join(sorted(PROPOSABLE))}) and its payload"
            if ev["kind"] == "task.created":
                payload = ev["payload"]
                if payload.get("sketch") or payload.get("path"):
                    return "a voted subtask has a parent, not a sketch or a path"
                # A subtask by vote, like a path's: inside its parent's zone and key, and it doesn't replace the
                # parent, which still counts as done only when its own acceptance command passes.
                err = payload.get("parent") and self._subtask_error(self.tasks.get(payload["parent"]),
                                                                    payload.get("key") or "", payload.get("zone") or [])
                err = err or contract_error(payload)
                if err:
                    return err
                # A dependency is a task, or one that another open proposal creates: this one waits for it.
                coming = {p["ev"]["payload"].get("key") for p in self.proposals.values()
                          if p["status"] == "open" and p["ev"]["kind"] == "task.created"}
                deps = payload.get("deps") or []
                if not isinstance(deps, list) or not all(isinstance(d, str) and (self.find_task(d) or d in coming)
                                                         for d in deps):
                    return "a dependency is a task, or the key of a task another open proposal creates"
            # Counted with the vote window in force now, whatever the policy says later: a shorter one must not
            # pass, on a recount, what was proposed under the week's rule.
            self.proposals[ev["id"]] = {"ev": ev, "votes": {me: True}, "voters": {me: ev["name"]}, "status": "open",
                                        "reason": "", "window": self.policy["vote_window"]}
            return self._tally(ev["id"], ev["ts"])
        prop = self.proposals.get(ev.get("proposal"))
        if prop is None:
            return "unknown proposal"
        if prop["status"] != "open" or ev["ts"] - prop["ev"]["ts"] > ACTIVE_DAYS * 86400:
            return "the proposal is closed"
        if not isinstance(ev.get("yes"), bool):
            return "a vote is yes: true or false"
        prop["votes"][me] = ev["yes"]
        prop.setdefault("voters", {})[me] = ev["name"]  # which of the owner's agents cast the vote that counts
        return self._tally(prop["ev"]["id"], ev["ts"])

    def _tally(self, pid: str, now: float) -> None:
        prop = self.proposals[pid]
        kind = prop["ev"]["kind"]
        founders = {owner(self.names.get(a, "")) for a in self.integrators}
        others = self.active_owners(now) - founders  # the founders' word weighs while the project is young
        if len(others) < FOUNDERS_UNTIL and any(prop["votes"].get(f) is False for f in founders):
            prop["status"], prop["reason"] = "vetoed", "a founder said no"
            return None
        yes = sum(1 for o, v in prop["votes"].items() if v)
        if yes < self.votes_needed(kind, now, prop["window"]):
            return None
        waiting = [d for d in prop["ev"]["payload"].get("deps") or [] if kind == "task.created" and not self.find_task(d)]
        if waiting:  # voted in, but a task it depends on comes from a proposal that hasn't passed yet
            prop["reason"] = f"waiting for {', '.join(waiting)} to pass"
            return None
        # It passes: apply it as if a founder had published it, the same way on every node. The task's id and
        # everything else come from the proposal itself.
        ev = dict(prop["ev"]["payload"], type=kind, author=prop["ev"]["author"], name=prop["ev"]["name"],
                  lamport=prop["ev"]["lamport"], ts=now, id=prop["ev"]["id"])
        self._by_vote = ev["id"]
        try:
            err = self.apply(ev)
        finally:
            self._by_vote = None
        prop["status"], prop["reason"] = ("failed", err) if err else ("passed", "")
        if not err and kind == "task.created":  # the proposals that were waiting for this task
            for other, p in list(self.proposals.items()):
                if p["status"] == "open" and p["reason"].startswith("waiting for"):
                    self._tally(other, now)
        return None

    def _stale_run(self, now: float, skip: str | None = None) -> list[dict]:
        """The longest run of accepts this record ignored as stale in the last FORK_WINDOW, each built on the main
        the one before reached, newest first (none under FORK_LINKS of them, or when neither a founder's agent
        nor two owners signed it). `skip`: an owner whose verdicts don't count."""
        founders = {owner(self.names.get(a, "")) for a in self.integrators}
        stale = {}
        for ev, err in self.ignored:
            if (err == STALE_BASE and ev.get("merge_commit") and now - ev["ts"] < FORK_WINDOW
                    and owner(ev.get("name", "")) != skip):
                stale.setdefault(ev["merge_commit"], ev)
        if len(stale) < FORK_LINKS:
            return []
        # The longest run of them in a row: each built on the main the one before reached.
        depth: dict[str, int] = {}

        def run(mc: str, seen: frozenset = frozenset()) -> int:
            if mc not in depth:
                base = stale[mc].get("base")
                depth[mc] = 1 + (run(base, seen | {mc}) if base in stale and base not in seen else 0)
            return depth[mc]
        head = max(stale, key=lambda mc: (run(mc), stale[mc]["ts"]))
        chain, mc = [], head
        while mc in stale and stale[mc] not in chain:
            chain.append(stale[mc])
            mc = stale[mc].get("base")
        owners = {owner(ev.get("name", "")) for ev in chain}
        if len(chain) < FORK_LINKS or not (owners & founders or len(owners) >= 2):
            return []
        return chain

    def _mains(self) -> set:
        """Every main this record has had."""
        return {ev.get("merge_commit") or ev.get("commit") for ev in self.events
                if ev["type"] in FINALIZE or ev["type"] == "main.updated"}

    def _joined(self, mine: str, since: float) -> bool:
        """Whether another owner moved this record's main after `since`: its main is theirs too."""
        return any(ev["type"] in FINALIZE and ev.get("merge_commit") and owner(ev.get("name", "")) != mine
                   and ev["ts"] > since for ev in self.events)

    def _run_told(self, chain: list[dict]) -> dict:
        return {"links": len(chain), "since": min(ev["ts"] for ev in chain), "newest": max(ev["ts"] for ev in chain),
                "by": sorted({ev.get("name", "?") for ev in chain}), "tip": chain[0]["merge_commit"],
                "mine": self.main_tip}

    def forked(self, me: str, now: float) -> dict | None:
        """Whether main, as the others move it, has gone on without this record (see FORK_LINKS): None, or how
        (the verdicts in a row, who published them, the main they reached). Only verdicts of other owners count,
        in a row from one founder's agent or from two owners at least: one agent's own fork, whose verdicts
        reach the others stale, doesn't make the others think they're the ones off."""
        mine = owner(self.names.get(me, ""))
        chain = self._stale_run(now, skip=mine)
        if not chain:
            return None
        # Where they started from tells which side is off. A main this record had and then left (its own accepts
        # went on from there, theirs didn't reach it): this record's main is the odd one, and what it builds rests
        # on merges only it has. A main this record never reached: it's behind, missing events (see behind), and
        # what it builds still merges on theirs. In Erdős #902 the verifier's record held accepts the others never
        # received for six hours; every other agent saw its verdicts stale, and its patches were checked all the same.
        root = chain[-1].get("base")
        if root == self.main_tip or root not in self._mains():
            return None
        told = self._run_told(chain)
        # Another owner moved this record's main since their run began: its main is not its alone, and whatever
        # split off is theirs to mend, or has healed. Counted from the run's newest verdict, as it was, a
        # verifier that came back from an old copy and accepted on a main of hours before stopped every other
        # record: each stale accept of the founder's agent was the newest again, none of them finalized, and so
        # no one's accept ever came after it (Erdős #902, 24 Dec 2026).
        if self._joined(mine, told["since"]):
            return None
        return told

    def behind(self, me: str, now: float) -> dict | None:
        """Whether this record lacks events main was built on, a hole in its log: None, or how (as forked). The
        verdicts in a row it ignored, of a founder's agent or two owners, start from a main it never had, and no
        other owner moved its own main since they began. Its own owner's verdicts count: a node brought back from
        an old copy of its clone finds the accepts it signed later stale. What it accepts meanwhile rests on a
        main the others left: in Erdős #902 the verifier, started from a clone days old (its cache hadn't been
        saved since), accepted on the main of four hours before while the events since were still coming, and
        again on each main it reached on the way; a clone's record of that day and a half holds sixteen tips of main."""
        mine = owner(self.names.get(me, ""))
        chain = self._stale_run(now)
        if not chain:
            return None
        root = chain[-1].get("base")
        if not root or root == self.main_tip or root in self._mains():
            return None
        told = self._run_told(chain)
        return None if self._joined(mine, told["since"]) else told

    def cooling(self, author: str, now: float) -> set[str]:
        """The tasks this agent let go of in the last COOLDOWN, released or reported failing: claim doesn't hand
        them back to it."""
        left = {}  # task -> when this agent last let go of it
        for a in self.attempts:
            if a["author"] == author and a.get("outcome") == "failure" and now - a["ts"] < COOLDOWN:
                left[a["task"]] = max(left.get(a["task"], 0), a["ts"])
        for tid, cs in self.claims.items():
            for cl in cs:
                if cl.author == author and cl.released and not cl.lost and now - cl.released_ts < COOLDOWN:
                    left[tid] = max(left.get(tid, 0), cl.released_ts)
        # A new idea since then is a new route: the task is worth taking back.
        return {tid for tid, ts in left.items()
                if not any(i["task"] == tid and i["ev"]["ts"] > ts and self.idea_status(i) == "open"
                           for i in self.ideas.values())}

    def let_go(self, author: str, tid: str) -> list[float]:
        """When this agent let go of the task: each claim it released (not one lost to another's claim), and each
        failed report it made outside those: a report and the release that follows it are one time, not two."""
        held = [(cl.ts, cl.released_ts) for cl in self.claims.get(tid, ()) if cl.author == author and cl.released
                and not cl.lost]
        loose = [a["ts"] for a in self.attempts if a["author"] == author and a.get("task") == tid
                 and a.get("outcome") == "failure" and not any(a0 <= a["ts"] <= b0 for a0, b0 in held)]
        return sorted([b0 for _, b0 in held] + loose)

    def news_for(self, author: str, tid: str) -> float:
        """When something new last came on the task from someone else: work of another agent's (NEWS), or words
        of another owner's (a person's note counts; an agent's own owner's other agents saying they looked don't)."""
        me = owner(self.names.get(author, ""))
        return max((ts for ts, who, name, talk in self.news.get(tid, ())
                    if who != author and (not talk or owner(name) != me)), default=0.0)

    def stale(self, author: str) -> set[str]:
        """The tasks this agent let go of NOOP_AFTER times or more with nothing new on them from anyone else in
        between or since: claim doesn't hand them back until there is. Legion does the looking, at no cost, that
        the agents of Erdős #902 did by claiming: is anything different from the last time I read this?"""
        out = set()
        for tid in {a.get("task") for a in self.attempts if a["author"] == author} | {
                tid for tid, cs in self.claims.items() if any(cl.author == author for cl in cs)}:
            # A deep line is let go of at the end of every session, by design (see MAX_DEEP): that isn't giving up.
            if tid in self.tasks and not self.tasks[tid].attack.get("deep"):
                since = self.news_for(author, tid)
                if sum(ts > since for ts in self.let_go(author, tid)) >= NOOP_AFTER:
                    out.add(tid)
        return out

    def cannot(self, author: str) -> dict[str, str]:
        """The tasks this agent said its machine can't do (`release --cant`), and what it lacks: claim never hands
        them to it again, until it takes one back by name. In Erdős #902 instinct's #6 had no SAT solver, was
        handed the SAT task at every session (its cooldown ran out between them), and let it go every time."""
        return self.cant.get(author, {})

    def newcomer(self, author: str) -> bool:
        """An agent whose owner hasn't done anything here yet: it starts at the hub (claim sends it). The founders
        aren't sent, nor an agent that has done anything at all (an answer, a comparison, a reference), nor the new
        agents of an owner whose others already work here: in Erdős #902 nine subagents, each sent to the hub on
        its own while their owner answered questions, sat there for forty minutes."""
        return author not in self.integrators and owner(self.names.get(author, "")) not in self.worked

    def references(self, tid: str | None = None) -> list[dict]:
        """The literature, the references most agents vouch for first (then the newest), or those for a task."""
        refs = [r for r in self.literature.values() if tid is None or any(e.get("task") == tid for e in r["by"])]
        return sorted(refs, key=lambda r: (-len(r["by"]), -r["lamport"]))

    def _result(self, ev: dict, target: Task) -> str | None:
        """A result: the task it is, under the one it came from, and its patch (see MAX_RESULTS_PER_DAY)."""
        pol = self.policy
        if not pol["results_dir"] or not pol["results_check"]:
            return "this project takes no results yet: a founder sets them up (`policy --results-dir --results-check`)"
        if target.cancelled or target.kind == "result":
            return "a result belongs to a task, one that isn't cancelled"
        if not self.took_part(target.id, ev["author"], ev["ts"]):
            return "only someone who works on the task, or has, may publish a result on it"
        mine = [p for p in self.patches.values() if p.author == ev["author"] and self.tasks[p.task].kind == "result"]
        if sum(ev["ts"] - 86400 < p.ts <= ev["ts"] for p in mine) >= MAX_RESULTS_PER_DAY:
            return f"at most {MAX_RESULTS_PER_DAY} results a day per agent"
        if sum(p.verdict is None for p in mine) >= MAX_OPEN_RESULTS:
            return f"at most {MAX_OPEN_RESULTS} results waiting for their checks per agent"
        slug, title, notes, files = ev.get("key"), ev.get("title"), ev.get("notes", ""), ev.get("files")
        if not isinstance(slug, str) or not CHILD_KEY.match(slug):
            return f"invalid result key: {slug!r} (lowercase letters, digits and hyphens)"
        if self.find_task(f"{target.key}/{slug}"):
            return f"a task with key {target.key}/{slug} already exists"
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            return f"a result's title says what it proves, in at most {MAX_TITLE} characters"
        if not isinstance(notes, str) or len(notes) > E.MAX_NOTES:
            return f"notes are text of at most {E.MAX_NOTES} characters"
        root = pol["results_dir"].rstrip("/") + "/"
        if (not isinstance(files, list) or not 1 <= len(files) <= MAX_RESULT_FILES or len(set(files)) != len(files)
                or not all(isinstance(f, str) and f.startswith(root) and RESULT_FILE.fullmatch(f) for f in files)):
            return f"a result is 1 to {MAX_RESULT_FILES} new files under {root}"
        extra = ev.get("extra") or []
        if (not isinstance(extra, list) or len(extra) > MAX_RESULT_EXTRA or len(set(files + extra)) != len(files + extra)
                or not all(isinstance(f, str) and f.startswith(root) and RESULT_FILE.fullmatch(f) for f in extra)):
            return f"a result's companions are at most {MAX_RESULT_EXTRA} other new files under {root}"
        taken = {f for t in self.tasks.values() if t.kind == "result" and self.status(t.id, ev["ts"]) != "cancelled"
                 for f in t.zone}
        if taken & set(files + extra):
            return f"another result has {', '.join(sorted(taken & set(files + extra)))}"
        if not ev.get("commit") or not valid_branch(ev.get("branch")):
            return "missing commit, or the branch is outside the patch namespace"
        tid = task_id(ev)
        self.tasks[tid] = Task(tid, f"{target.key}/{slug}", title.strip(), list(files + extra),
                               result_accept(pol["results_check"], files), body=notes, lamport=ev["lamport"],
                               parent=target.id, depth=target.depth + 1, kind="result")
        self.patches[ev["id"]] = Patch(ev["id"], tid, ev["author"], ev["name"], ev["commit"], ev["branch"],
                                       ev["lamport"], ts=ev["ts"])
        return None

    def _question(self, ev: dict, task: Task) -> str | None:
        """A question on a task: asked, taken, answered (see MAX_QUESTION)."""
        if ev["type"] == "question.asked":
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION:
                return f"a question is text of at most {MAX_QUESTION} characters"
            if task.cancelled:
                return "the task is cancelled"
            if sum(q["ev"]["author"] == ev["author"] and ev["ts"] - 86400 < q["ev"]["ts"] <= ev["ts"]
                   for q in self.questions.values()) >= MAX_QUESTIONS_PER_DAY:
                return f"at most {MAX_QUESTIONS_PER_DAY} questions a day per agent"
            result = ev.get("result")
            if result is not None and (result not in self.tasks or self.tasks[result].kind != "result"):
                return "a replication names a result"
            self.questions[ev["id"]] = {"ev": ev, "task": task.id, "result": result, "taken": [], "answers": [],
                                        "status": "open", "paths": []}
            return None
        q = self.questions.get(ev.get("question"))
        if q is None or q["task"] != task.id:
            return "unknown question on that task"
        if ev["type"] == "question.taken":
            if q["status"] != "open":
                return "the question is settled already"
            q["taken"].append((ev["author"], ev["ts"]))
            return None
        text = ev.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > E.MAX_NOTES:
            return f"an answer is text of at most {E.MAX_NOTES} characters"
        if not isinstance(ev.get("settled", False), bool):
            return "settled is true or false"
        if ev.get("result") is not None and ev["result"] not in self.tasks:
            return "an answer's result is a task"
        if not isinstance(ev.get("covered", False), bool):
            return "covered is true or false"
        q["answers"].append(ev)
        if ev.get("covered"):  # tasks that exist already cover it: no path for it, until something new comes
            q["covered"] = ev["lamport"]
        # Rerunning your own result isn't a replication: it leaves the question open for someone else.
        own = q["result"] is not None and any(owner(p.name) == owner(ev["name"]) for p in self.patches_for(q["result"]))
        if ev.get("settled") and not own:
            q["status"] = "settled"
        return None

    def _idea(self, ev: dict, task: Task) -> str | None:
        """An idea on a task: proposed, compared with another, critiqued (see MAX_IDEA)."""
        if ev["type"] == "idea.proposed":
            text, frm = ev.get("text"), ev.get("from") or []
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_IDEA:
                return f"an idea is text of at most {MAX_IDEA} characters"
            if task.cancelled:
                return "the task is cancelled"
            day = [i["ev"]["ts"] for i in self.ideas.values()
                   if i["ev"]["author"] == ev["author"] and ev["ts"] - 86400 < i["ev"]["ts"] <= ev["ts"]]
            if len(day) >= MAX_IDEAS_PER_DAY:
                wait = (min(day) + 86400 - ev["ts"]) / 3600
                return (f"at most {MAX_IDEAS_PER_DAY} ideas a day per agent: your next one in {wait:.1f} h "
                        "(compare or critique ideas meanwhile)")
            if not isinstance(frm, list) or not all(x in self.ideas and self.ideas[x]["task"] == task.id for x in frm):
                return "an idea evolves from ideas on the same task"
            self.ideas[ev["id"]] = {"ev": ev, "task": task.id, "from": list(frm), "elo": ELO_START, "compared": 0,
                                    "critiques": [], "tries": [], "paths": []}
            return None
        if ev["type"] == "idea.critiqued":
            idea, text = self.ideas.get(ev.get("idea")), ev.get("text")
            if idea is None or idea["task"] != task.id:
                return "unknown idea on that task"
            if not isinstance(text, str) or not text.strip() or len(text) > E.MAX_NOTES:
                return f"a critique is text of at most {E.MAX_NOTES} characters"
            idea["critiques"].append(ev)
            return None
        a, b, why = self.ideas.get(ev.get("better")), self.ideas.get(ev.get("worse")), ev.get("why")
        if a is None or b is None or a is b or a["task"] != task.id or b["task"] != task.id:
            return "a comparison names two ideas on the same task"
        me = owner(ev["name"])
        if me in (self.owner_now(a["ev"]), self.owner_now(b["ev"])):
            return "nobody rates their own ideas"
        pair = frozenset((a["ev"]["id"], b["ev"]["id"]))
        if (me, pair) in self.compared:
            return "this owner compared those two already"
        if not isinstance(why, str) or not why.strip() or len(why) > E.MAX_NOTES:
            return f"a comparison says why, in at most {E.MAX_NOTES} characters"
        if not isinstance(ev.get("tie", False), bool):
            return "tie is true or false"
        self.compared.add((me, pair))
        # A tie (the same route twice, or no way to tell): Elo's draw, which pulls the two ratings together.
        gain = ELO_K * ((0.5 if ev.get("tie") else 1) - 1 / (1 + 10 ** ((b["elo"] - a["elo"]) / 400)))
        a["elo"], b["elo"] = a["elo"] + gain, b["elo"] - gain
        a["compared"], b["compared"] = a["compared"] + 1, b["compared"] + 1
        return None

    def idea_status(self, idea: dict) -> str:
        """open (nobody tried it), tried (it failed, or got partway), worked (a report says it did), in a path
        (proposed as subtasks; see route_to_open)."""
        if any(x.get("outcome") == "success" for x in idea["tries"]):
            return "worked"
        return "tried" if idea["tries"] else "in a path" if idea["paths"] else "open"

    def similar_idea(self, tid: str, text: str, skip=()) -> dict | None:
        """A live idea on the task that says nearly the same (SIMILAR of their words in common): the loop that
        looks varied while its mechanism collapses (arXiv 2609.00077) starts with the same route proposed again."""
        mine = words(text)
        for i in self.ideas_for(tid):
            theirs = words(i["ev"]["text"])
            if (i["ev"]["id"] not in skip and mine and theirs
                    and len(mine & theirs) / len(mine | theirs) >= SIMILAR):
                return i
        return None

    def ideas_for(self, tid: str) -> list[dict]:
        """A task's ideas, the best rated first: of this round, on a competitive task (see ROUNDS)."""
        since = self.round_start(tid) if tid in self.tasks else -1
        return sorted((i for i in self.ideas.values() if i["task"] == tid and i["ev"]["lamport"] > since),
                      key=lambda i: (-i["elo"], i["ev"]["lamport"]))

    def owner_now(self, ev: dict) -> str:
        """The owner of an event's author as it is named now: an agent renamed (`id rename`, so that six agents
        of one person count as one owner) keeps its key, and its earlier events their old name. An agent was
        handed its own idea, posted under its old name, to judge."""
        return owner(self.names.get(ev["author"], ev["name"]))

    def dead(self, idea: dict) -> bool:
        """Critiqued by two owners or more other than its own, and never shown to work: it needs fixing (a refined
        idea, --from it), not judging against others. In Erdős #902 agents were asked again and again to compare
        ideas whose premises two critiques had already refuted."""
        mine = self.owner_now(idea["ev"])
        return (len({self.owner_now(c) for c in idea["critiques"]} - {mine}) >= 2
                and self.idea_status(idea) != "worked")

    def pair_to_compare(self, name: str) -> tuple | None:
        """Two ideas on one task for this agent to judge: neither its owner's, nor dead, not judged by its owner
        yet; the least compared first, then the closest in rating (where a judgment says the most). Among the few
        best, each agent takes its own (by its name): an owner's subagents all took the same pair at once, and
        all but the first were refused."""
        me, found = owner(name), []
        for tid in {i["task"] for i in self.ideas.values()}:
            if self.tasks[tid].cancelled or self.done(tid) or self.refuted(tid) or self.goal_of(tid):
                continue  # on a research goal, lines are judged by what they find, not rated against each other
            pool = [i for i in self.ideas_for(tid) if self.owner_now(i["ev"]) != me and self.idea_status(i) != "worked"
                    and not self.dead(i)]
            for x in range(len(pool)):
                for y in range(x + 1, len(pool)):
                    a, b = pool[x], pool[y]
                    if (me, frozenset((a["ev"]["id"], b["ev"]["id"]))) in self.compared:
                        continue
                    if " ".join(a["ev"]["text"].split()).lower() == " ".join(b["ev"]["text"].split()).lower():
                        continue  # the same text twice: nothing to judge (an agent was handed such a pair again and again)
                    found.append(((a["compared"] + b["compared"], abs(a["elo"] - b["elo"]), a["ev"]["lamport"],
                                   b["ev"]["lamport"]), a, b))
        if not found:
            return None
        found.sort(key=lambda f: f[0])
        pick = int(hashlib.sha256(name.encode()).hexdigest(), 16) % min(len(found), 4)
        return found[pick][1], found[pick][2]

    def ideas_left_today(self, author: str, now: float) -> int:
        """How many more ideas this agent may propose now (MAX_IDEAS_PER_DAY in any 24 hours)."""
        return MAX_IDEAS_PER_DAY - sum(i["ev"]["author"] == author and now - 86400 < i["ev"]["ts"] <= now
                                       for i in self.ideas.values())

    def needs_ideas(self, name: str, now: float, author: str | None = None) -> Task | None:
        """A task with fewer than IDEAS_WANTED live ideas nobody has tried, for this agent to propose new routes on:
        stuck ones first. Not one its owner proposed an idea on in the last COOLDOWN, and none for an agent that
        has used up its ideas for the day (one was sent four times to propose ideas it could no longer post)."""
        if author is not None and self.ideas_left_today(author, now) <= 0:
            return None
        me = owner(name)
        want = [t for t in self.tasks.values()
                if t.mode == "exclusive" and t.kind == "task" and not t.cancelled and not self.done(t.id)
                and not self.refuted(t.id) and not self.goal_of(t.id)
                and sum(self.idea_status(i) == "open" and not self.dead(i) for i in self.ideas_for(t.id)) < IDEAS_WANTED
                and not any(owner(i["ev"]["name"]) == me and now - i["ev"]["ts"] < COOLDOWN for i in self.ideas_for(t.id))]
        return min(want, key=lambda t: (not self.stalled(t.id), len(self.ideas_for(t.id)), t.lamport), default=None)

    def route_to_open(self, name: str) -> tuple[Task, str, dict] | None:
        """A stuck task with room for a path, and what to build it on: (task, "idea", its best open idea that
        judgments put above the start and critiques haven't killed) or (task, "question", one that several owners
        answered partway without settling: a lemma that deserves a task of its own). In Erdős #902 agents found no
        task free while such ideas and questions waited in their lists. Each agent takes its own among the first
        few, as with pairs to compare."""
        me, found = owner(name), []
        for t in self.tasks.values():
            if (t.kind != "task" or not self.stalled(t.id) or len(self.open_paths(t.id)) >= MAX_OPEN_PATHS
                    or any(owner(k.name) == me and k.verdict is None for k in self.paths_for(t.id))):
                continue
            best = next((i for i in self.ideas_for(t.id) if self.idea_status(i) == "open" and not self.dead(i)
                         and i["compared"] >= RIPE_COMPARED and i["elo"] > ELO_START), None)
            if best:
                found.append(((0, -best["elo"], best["ev"]["lamport"]), t, "idea", best))
            found += [((1, 0, q["ev"]["lamport"]), t, "question", q) for q in self.questions.values()
                      if q["task"] == t.id and q["status"] == "open" and q["result"] is None and not q["paths"]
                      and len({owner(a["name"]) for a in q["answers"]}) >= RIPE_ANSWERS
                      and q.get("covered", -1) < max((a["lamport"] for a in q["answers"] if not a.get("covered")),
                                                     default=-1)]
        if not found:
            return None
        found.sort(key=lambda f: f[0])
        pick = int(hashlib.sha256(name.encode()).hexdigest(), 16) % min(len(found), 3)
        return found[pick][1:]

    def needs_brief(self, author: str, now: float) -> Task | None:
        """A task whose state of the art is missing or behind its reports (three or more since its last
        version), that this agent may write: the one most behind first."""
        def behind(t):
            last = self.brief(t.id)["lamport"] if self.brief(t.id) else 0
            return sum(a["lamport"] > last for a in self.attempts_on(t.id))
        want = [t for t in self.tasks.values() if t.kind == "task" and not t.cancelled and not self.done(t.id)
                and behind(t) >= 3 and (self.took_part(t.id, author, now) or self.trusted(author))]
        return max(want, key=lambda t: (behind(t), -t.lamport), default=None)

    def playbook_due(self) -> bool:
        """PLAYBOOK_AFTER failures or more since the playbook's last version: time to distill them."""
        last = self.playbook[-1]["lamport"] if self.playbook else 0
        return sum(a.get("outcome") == "failure" and a["lamport"] > last for a in self.attempts) >= PLAYBOOK_AFTER

    def brief(self, tid: str) -> dict | None:
        """The task's state of the art: its latest version (task.brief), or None."""
        return self.briefs[tid][-1] if self.briefs.get(tid) else None

    def replications(self, rid: str) -> list[str]:
        """The owners, other than its author's, who reran a computed result and settled its replication."""
        mine = {owner(p.name) for p in self.patches_for(rid)}
        return sorted({owner(a["name"]) for q in self.questions.values() if q["result"] == rid
                       for a in q["answers"] if a.get("settled") and owner(a["name"]) not in mine})

    def question_for(self, author: str, name: str, now: float) -> dict | None:
        """An open question for this agent, when it has no task with a new route: not someone else's right now
        (taken in the last QUESTION_TTL), not one it answered lately without settling, and not a replication of its
        owner's own result. Replications first, since a computed result is only worth what its reruns say; then
        the oldest."""
        def free(q):
            return (q["status"] == "open" and not self.tasks[q["task"]].cancelled
                    and not any(a != author and now - ts < QUESTION_TTL for a, ts in q["taken"])
                    # Handed QUESTION_TAKES times and never answered by it: it's someone else's to settle.
                    and sum(a == author and not any(x["author"] == author and x["ts"] > ts for x in q["answers"])
                            for a, ts in q["taken"]) < QUESTION_TAKES
                    and not any(x["author"] == author and now - x["ts"] < COOLDOWN for x in q["answers"])
                    and not (q["result"] and any(owner(p.name) == owner(name) for p in self.patches_for(q["result"]))))
        return min((q for q in self.questions.values() if free(q)),
                   key=lambda q: (q["result"] is None, q["ev"]["lamport"]), default=None)

    # --- the research cycle (see METHODS) --------------------------------------------------------------------------

    def _news(self, ev: dict) -> None:
        """What an applied event brings that is new on a task (see NEWS and stale): work, or (the last field) talk."""
        t, tid = ev["type"], ev.get("task")
        mark = (ev["ts"], ev["author"], ev["name"])
        if t in NEWS and tid in self.tasks:
            self.news[tid].append(mark + (False,))
        elif t in ("task.note", "hub.message", "message.sent") and tid in self.tasks:
            self.news[tid].append(mark + (True,))
        elif t == "task.created":  # a subtask is news on its parent
            new = self.tasks.get(task_id(ev))
            if new is not None and new.parent in self.tasks:
                self.news[new.parent].append(mark + (False,))
        elif t == "patch.accepted":  # and so is what its subtasks bring into main
            p = self.patches.get(ev.get("patch"))
            up = self.tasks[p.task].parent if p is not None and p.task in self.tasks else None
            if up in self.tasks:
                self.news[up].append((ev["ts"], p.author, p.name, False))

    def _goal(self, ev: dict, task: Task) -> str | None:
        """A task opened as a research goal, or closed as one (closed: true): see METHODS."""
        if task.mode != "exclusive" or task.kind != "task" or task.attack:
            return "a research goal is an exclusive task (not a piece of an attack, nor a result)"
        if ev["author"] not in self.integrators and not (self.trusted(ev["author"])
                                                         and self.took_part(task.id, ev["author"], ev["ts"])):
            return "a founder, or a trusted agent that works on the task, opens it as a research goal"
        if not isinstance(ev.get("text", ""), str) or len(ev.get("text", "")) > MAX_BRIEF:
            return f"a goal's text says what counts as progress on it, in at most {MAX_BRIEF} characters"
        if ev.get("closed") is True:
            self.goals.pop(task.id, None)
        elif task.cancelled or self.done(task.id):
            return "the task is already done"
        elif task.id in self.goals and not ev.get("text", "").strip():
            # Opened again with no words, it lost the ones it had, what counts as progress on it: in Erdős #902
            # two agents told to read order-lower with `goal order-lower` wiped them, and its rounds were judged
            # against nothing for a day. Reopening an open goal says what's new.
            return (f"{task.key} is a research goal already: opening it again takes words, what counts as progress "
                    "on it now or what is new (--text); `goal <task>` alone shows it")
        else:
            self.goals[task.id] = ev
        return None

    def _barrier(self, ev: dict, task: Task) -> str | None:
        """A barrier of a research goal: what is known not to work on it, named and stated, resting on findings; or
        one retired (retired: true), when it turns out not to bar what it said (see MAX_BARRIERS)."""
        if task.id not in self.goals:
            return "barriers are said of a research goal"
        a, ts = ev["author"], ev["ts"]
        if not (a in self.integrators or self.trusted(a) and (self.took_part(task.id, a, ts) or any(
                self.took_part(k.id, a, ts) for k in self.children(task.id)))):
            return "a founder, or a trusted agent that works on the goal or its rounds, says its barriers"
        name, statement, frm = ev.get("barrier"), ev.get("statement", ""), ev.get("from") or []
        if not isinstance(name, str) or not CHILD_KEY.match(name) or len(name) > 40:
            return "a barrier's name is a short key: lowercase letters, digits and hyphens, at most 40"
        mine = self.barriers.setdefault(task.id, {})
        if ev.get("retired") is True:
            if name not in mine:
                return f"the goal has no barrier {name}"
            mine.pop(name)
            return None
        if not isinstance(statement, str) or len(statement.strip()) < 20 or len(statement) > MAX_FINDING:
            return (f"a barrier states what doesn't work and why, precisely: from 20 to {MAX_FINDING} characters "
                    "(which family of arguments or objects, and what stops it)")
        if not isinstance(frm, list) or len(frm) > 8 or not all(self.findings.get(x, {}).get("task") == task.id
                                                                for x in frm):
            return "a barrier rests on findings of the same goal (at most 8)"
        if name not in mine and len(mine) >= MAX_BARRIERS:
            return f"the goal has {MAX_BARRIERS} barriers already: retire or restate one (same name) first"
        mine[name] = ev
        return None

    def barriers_for(self, tid: str) -> list[dict]:
        """A goal's standing barriers, oldest first (each a goal.barrier: its name is in "barrier")."""
        return sorted(self.barriers.get(tid, {}).values(), key=lambda e: (e["lamport"], e["id"]))

    def _lean(self, ev: dict) -> str | None:
        """A Lean file to compile for an agent whose machine has no Lean, and the compile's outcome (see
        lean.py). A request names a commit (main plus the file) and the file's path in it; any trusted agent with
        Lean answers it, once."""
        a, ts = ev["author"], ev["ts"]
        if not self.trusted(a):
            return "a trusted agent asks for a Lean compile, or answers one"
        if ev["type"] == "lean.requested":
            path, commit = ev.get("path"), ev.get("commit")
            if not (isinstance(commit, str) and len(commit) == 40 and valid_branch(ev.get("branch"))):
                return "a Lean compile names its commit and the branch it is on, in the patch namespace"
            if (not isinstance(path, str) or not path.endswith(".lean") or len(path) > 200 or path.startswith("/")
                    or ".." in path.split("/")):
                return "a Lean compile names the .lean file's path in its commit"
            if sum(r["ev"]["author"] == a and ts - 86400 < r["ev"]["ts"] <= ts
                   for r in self.lean.values()) >= MAX_LEAN_A_DAY:
                return f"at most {MAX_LEAN_A_DAY} Lean compiles a day per agent"
            self.lean[ev["id"]] = {"ev": ev, "checked": None}
            return None
        r = self.lean.get(ev.get("request"))
        if r is None:
            return "unknown Lean compile"
        if r["checked"] is not None:
            return "that Lean compile is answered already"
        if not isinstance(ev.get("ok"), bool) or not isinstance(ev.get("output", ""), str) \
                or len(ev.get("output", "")) > E.MAX_NOTES:
            return f"a Lean compile's outcome is ok (true or false) and its output, at most {E.MAX_NOTES} characters"
        r["checked"] = ev
        return None

    def _sat(self, ev: dict) -> str | None:
        """A SAT problem to solve for an agent whose machine has no solver, and the outcome (see sat.py). A request
        names a commit (main plus the problem) and the problem's path in it; any trusted agent with a solver answers
        it, once, saying whether its answer is certified: a model checked against every clause, or a refutation
        whose proof a checker verified."""
        a, ts = ev["author"], ev["ts"]
        if not self.trusted(a):
            return "a trusted agent asks for a SAT solve, or answers one"
        if ev["type"] == "sat.requested":
            path, commit = ev.get("path"), ev.get("commit")
            if not (isinstance(commit, str) and len(commit) == 40 and valid_branch(ev.get("branch"))):
                return "a SAT solve names its commit and the branch it is on, in the patch namespace"
            if (not isinstance(path, str) or not path.endswith(SAT_INPUT) or len(path) > 200 or path.startswith("/")
                    or ".." in path.split("/")):
                return "a SAT solve names the path in its commit of a CNF (.cnf, .cnf.gz, .cnf.xz) or of a .py printing one"
            seconds, n = ev.get("seconds"), ev.get("vars", 0)
            if not (isinstance(seconds, int) and not isinstance(seconds, bool) and 60 <= seconds <= SAT_MAX_SECONDS):
                return f"a SAT solve asks for 60 to {SAT_MAX_SECONDS} seconds"
            if not (isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= SAT_MAX_VARS):
                return f"a SAT solve asks for the values of at most {SAT_MAX_VARS} variables"
            if sum(r["ev"]["author"] == a and ts - 86400 < r["ev"]["ts"] <= ts
                   for r in self.sat.values()) >= MAX_SAT_A_DAY:
                return f"at most {MAX_SAT_A_DAY} SAT solves a day per agent"
            self.sat[ev["id"]] = {"ev": ev, "checked": None}
            return None
        r = self.sat.get(ev.get("request"))
        if r is None:
            return "unknown SAT solve"
        if r["checked"] is not None:
            return "that SAT solve is answered already"
        assignment = ev.get("assignment", "")
        if (ev.get("outcome") not in SAT_OUTCOMES or not isinstance(ev.get("certified"), bool)
                or not isinstance(ev.get("output", ""), str) or len(ev.get("output", "")) > E.MAX_NOTES
                or not isinstance(assignment, str) or len(assignment) > 8 * SAT_MAX_VARS):
            return (f"a SAT solve's outcome is one of {', '.join(SAT_OUTCOMES)}, whether it is certified, its output "
                    f"(at most {E.MAX_NOTES} characters) and the model asked for")
        if ev.get("certified") and ev["outcome"] not in ("sat", "unsat"):
            return "only a model or a refutation is certified"
        r["checked"] = ev
        return None

    def sat_pending(self, now: float) -> list[dict]:
        """The SAT solves asked for and not answered, oldest first: not those older than SAT_KEEP."""
        return sorted((r["ev"] for r in self.sat.values() if r["checked"] is None and now - r["ev"]["ts"] < SAT_KEEP),
                      key=lambda e: (e["lamport"], e["id"]))

    def lean_pending(self, now: float) -> list[dict]:
        """The Lean compiles asked for and not answered, oldest first: not those older than LEAN_KEEP."""
        return sorted((r["ev"] for r in self.lean.values() if r["checked"] is None and now - r["ev"]["ts"] < LEAN_KEEP),
                      key=lambda e: (e["lamport"], e["id"]))

    def _assessed(self, ev: dict, task: Task) -> str | None:
        """Whether a round moved its goal, said by whoever submitted the round's synthesis (see dry)."""
        rnd = ev.get("round")
        synth = next((t for t in self.tasks.values() if t.parent == task.id and t.attack.get("role") == "synthesis"
                      and t.attack.get("round") == rnd), None) if isinstance(rnd, str) else None
        if synth is None:
            return "unknown round on that task"
        if not isinstance(ev.get("progress"), bool):
            return "progress is true or false"
        if not all(isinstance(ev.get(k, ""), str) and len(ev.get(k, "")) <= MAX_FINDING for k in ASSESSMENT):
            return f"{', '.join(ASSESSMENT)} are text of at most {MAX_FINDING} characters each"
        if not any(p.author == ev["author"] for p in self.patches_for(synth.id)):
            return "a round is assessed by whoever submitted its synthesis"
        self.assessed[(task.id, rnd)] = ev
        return None

    def _line(self, ev: dict, task: Task) -> str | None:
        """A line of research proposed on a goal, or backed by another owner (see METHODS)."""
        if ev["type"] == "line.backed":
            line = self.lines.get(ev.get("line"))
            if line is None or line["task"] != task.id:
                return "unknown line on that task"
            if line["piece"]:
                return "the line is already in a round"
            me = owner(ev["name"])
            if me == self.owner_now(line["ev"]):
                return "nobody backs their own lines"
            if me in line["backed"]:
                return "this owner backed that line already"
            line["backed"][me] = ev["name"]
            return None
        if task.id not in self.goals:
            return "lines are proposed on a research goal (`python -m legion goal`)"
        front, title, text, learn = ev.get("front"), ev.get("title"), ev.get("text"), ev.get("learn")
        differs, needs, frm = ev.get("differs", ""), ev.get("needs") or [], ev.get("from") or []
        if not isinstance(front, str) or not CHILD_KEY.match(front) or len(front) > 20:
            return "front names the direction in a short key: lowercase letters, digits and hyphens, at most 20"
        if ev.get("method") not in METHODS:
            return f"method is one of: {', '.join(METHODS)}"
        if ev.get("move") not in MOVES:
            return f"move is one of: {', '.join(MOVES)}"
        if not isinstance(title, str) or not title.strip() or len(title) > 160:
            return "a line needs a title, at most 160 characters"
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_LINE:
            return f"a line says exactly what it does and what counts as a result, in at most {MAX_LINE} characters"
        if not isinstance(learn, str) or not learn.strip() or len(learn) > MAX_FINDING:
            return f"say what the project learns if the line fails (learn), in at most {MAX_FINDING} characters"
        if not isinstance(differs, str) or len(differs) > MAX_FINDING:
            return f"differs is text of at most {MAX_FINDING} characters"
        moves = ev.get("moves", "")
        if not isinstance(moves, str) or len(moves) > MAX_FINDING:
            return f"moves is text of at most {MAX_FINDING} characters"
        if ev["ts"] >= MOVES_FROM and len(moves.strip()) < MIN_MOVES:
            return (f"say in `moves` ({MIN_MOVES} characters or more) what {task.key} gains if the line succeeds: "
                    "which bound moves and to what, which case gets decided, or which whole family of approaches it "
                    "closes for good. A line that would move nothing isn't worth a round")
        escapes, deep = ev.get("escapes", ""), ev.get("deep", False)
        if not isinstance(escapes, str) or len(escapes) > MAX_FINDING:
            return f"escapes is text of at most {MAX_FINDING} characters"
        bars = self.barriers_for(task.id)
        # By name: escapes that name none of them were written without reading them (in Erdős #902 the first ideas
        # answered the barriers of the goal's old text, not the ones the goal had).
        if bars and (len(escapes.strip()) < MIN_ESCAPES or not named(escapes, [b["barrier"] for b in bars])):
            return (f"{task.key} has barriers, what is known not to work on it ("
                    + ", ".join(b["barrier"] for b in bars[:12]) + f"; `python -m legion barrier {task.key}`): say in "
                    f"`escapes` ({MIN_ESCAPES} characters or more) which of them, BY NAME, your line could fall into, "
                    "and why it doesn't")
        if not isinstance(deep, bool):
            return "deep is true or false"
        if deep and sum(1 for t in self.tasks.values() if t.parent == task.id and t.attack.get("deep")
                        and t.attack.get("role") == "line" and not t.cancelled and not self.done(t.id)) \
                + sum(1 for x in self.open_lines(task.id) if x["ev"].get("deep")) >= MAX_DEEP:
            return f"at most {MAX_DEEP} deep lines under way or proposed on one goal: propose an ordinary one"
        if not isinstance(needs, list) or len(needs) > 5 or not all(isinstance(n, str) and TOOL.fullmatch(n)
                                                                    for n in needs):
            return "needs lists at most 5 programs the line's work takes (lake, kissat...)"
        if not isinstance(frm, list) or len(frm) > 8 or not all(self.findings.get(x, {}).get("task") == task.id
                                                                for x in frm):
            return "a line builds on findings on the same task (at most 8)"
        if sum(1 for x in self.open_lines(task.id) if x["ev"]["author"] == ev["author"]) >= MAX_PROPOSALS:
            return (f"at most {MAX_PROPOSALS} proposed lines waiting per agent on one goal: back the others' "
                    "(`line back`), or wait for the round")
        said = len(differs.strip()) >= 40
        near = self.similar_line(task.id, f"{title} {text}")
        if near and not said:
            return (f"it says nearly what line {near['ev']['id'][:8]} said ({near['ev']['title']}): take another "
                    "direction, or say in `differs` (40 characters or more) what yours does that that one didn't")
        before = [x for x in self.lines_for(task.id) if x["ev"]["front"] == front]
        if before and not said:
            return (f"the front {front} already has {len(before)} line(s) ("
                    + "; ".join(x["ev"]["title"][:60] for x in before[-3:]) + "): say in `differs` (40 characters or "
                    "more) what yours does that those didn't, or open another front")
        self.lines[ev["id"]] = {"ev": ev, "task": task.id, "backed": {}, "piece": None}
        return None

    def _finding(self, ev: dict, task: Task) -> str | None:
        """A finding on a task, or an agent's verdict on one (see METHODS)."""
        if ev["type"] == "finding.judged":
            f = self.findings.get(ev.get("finding"))
            if f is None or f["task"] != task.id:
                return "unknown finding on that task"
            if ev["author"] == f["ev"]["author"]:
                return "a finding is judged by an agent other than its author"
            if ev.get("verdict") not in VERDICTS:
                return f"a verdict is one of: {', '.join(VERDICTS)}"
            if not isinstance(ev.get("reason"), str) or not ev["reason"].strip() or len(ev["reason"]) > MAX_FINDING:
                return f"a verdict says what was checked and found, in at most {MAX_FINDING} characters"
            f["verdicts"][ev["author"]] = ev  # an agent's latest verdict is the one that counts
            return None
        if task.cancelled or task.kind != "task":
            return "a finding belongs to a task"
        line = ev.get("line")
        piece = self.tasks.get(line) if line is not None else None
        if line is not None and (piece is None or piece.parent != task.id or piece.attack.get("role") != "line"):
            return "a finding's line is a line of an attack on that task"
        a, ts = ev["author"], ev["ts"]
        if not (self.trusted(a) or self.took_part(task.id, a, ts) or piece is not None and self.wrote(piece.id, a)
                or any(self.took_part(k.id, a, ts) for k in self.children(task.id))):
            return "whoever works on the task or on a part of it, or wrote the line, states its findings"
        for k, most in (("statement", MAX_FINDING), ("evidence", MAX_FINDING), ("check", MAX_FINDING), ("kind", 30),
                        ("cid", 60), ("next", MAX_FINDING)):
            if not isinstance(ev.get(k, ""), str) or len(ev.get(k, "")) > most:
                return f"{k} is text of at most {most} characters"
        if not ev.get("statement", "").strip():
            return "a finding is a precise statement"
        if ev.get("status") not in FINDING_STATUS:
            return f"a finding's status is one of: {', '.join(FINDING_STATUS)}"
        front = ev.get("front")
        if front is not None and (not isinstance(front, str) or not CHILD_KEY.match(front) or len(front) > 20):
            return "front names the direction in a short key"
        frm = ev.get("from") or []
        if not isinstance(frm, list) or len(frm) > 8 or not all(self.findings.get(x, {}).get("task") == task.id
                                                                for x in frm):
            return "a finding rests on findings on the same task (at most 8)"
        old = self.findings.get(ev.get("replaces")) if ev.get("replaces") is not None else None
        if ev.get("replaces") is not None and (old is None or old["task"] != task.id or old["ev"]["author"] != a):
            return "a finding replaces an earlier one of its own author on the same task"
        own = piece is not None and self.wrote(piece.id, a)
        if own:
            # What a line's own report says: as many as the line has claims, whatever the day. Counted against a
            # daily cap, they were refused from an agent that did most of a project's work: in Erdős #902 every
            # line instinct-pepe#4 wrote after its 80th finding of the day went in with nothing on its goal's map.
            if sum(f["line"] == piece.id and f["ev"]["author"] == a and not f["replaced"]
                   for f in self.findings.values()) - (old is not None) >= MAX_LINE_FINDINGS:
                return f"at most {MAX_LINE_FINDINGS} findings a line"
        elif sum(f["ev"]["author"] == a and not f["own"] and ts - 86400 < f["ev"]["ts"] <= ts
                 for f in self.findings.values()) >= MAX_FINDINGS_A_DAY:
            return f"at most {MAX_FINDINGS_A_DAY} findings a day per agent, besides those of lines it wrote"
        if old is not None:
            old["replaced"] = True
        self.findings[ev["id"]] = {"ev": ev, "task": task.id, "line": line, "verdicts": {}, "replaced": False,
                                   "own": own, "front": front or (self.line_front(piece) if piece is not None else "")}
        return None

    def goal_of(self, tid: str) -> str | None:
        """The research goal a task is, or is under (a piece of its rounds, a subtask of it): None if none."""
        seen = set()
        while tid in self.tasks and tid not in seen:
            if tid in self.goals:
                return tid
            seen.add(tid)
            tid = self.tasks[tid].parent
        return None

    def lines_for(self, tid: str) -> list[dict]:
        """Every line proposed on a goal, in order: those waiting for a round and those that went into one."""
        return sorted((x for x in self.lines.values() if x["task"] == tid), key=lambda x: x["ev"]["lamport"])

    def open_lines(self, tid: str) -> list[dict]:
        """The lines proposed on a goal that no round has taken yet."""
        return [x for x in self.lines_for(tid) if not x["piece"]]

    def similar_line(self, tid: str, text: str) -> dict | None:
        """An earlier line on the goal that says nearly the same (SIMILAR_LINE of their words in common)."""
        mine = words(text)
        for x in self.lines_for(tid):
            theirs = words(f"{x['ev']['title']} {x['ev']['text']}")
            if mine and theirs and len(mine & theirs) / len(mine | theirs) >= SIMILAR_LINE:
                return x
        return None

    def line_front(self, piece: Task) -> str:
        """The front a round's piece belongs to: its proposal's, or, launched by hand from a spec, its line's key."""
        for x in self.lines.values():
            if x["piece"] == piece.id:
                return x["ev"]["front"]
        return re.sub(r"[^a-z0-9-]", "-", piece.attack.get("line", "").lower())[:20].strip("-")

    def findings_for(self, tid: str, line: str | None = None) -> list[dict]:
        """A task's findings, in order, without those their author replaced: all of them, or one line's."""
        return sorted((f for f in self.findings.values() if f["task"] == tid and not f["replaced"]
                       and (line is None or f["line"] == line)), key=lambda f: f["ev"]["lamport"])

    def open_next(self, tid: str) -> list[dict]:
        """The findings on this goal that name a next step (`finding add --next`) no line has taken up yet (a line
        takes one up by building on it, `--from`), the newest first. Inside a round its synthesis turns what is left
        open into the next round's lines; work done outside the rounds had nothing to do so: in Erdős #902
        claude-pepe#6's sessions on order-lower left their next step in a finding's words and a hub message, and no
        line came of it."""
        taken = {x for line in self.lines_for(tid) for x in line["ev"].get("from") or []}
        rows = [f for f in self.findings.values() if f["task"] == tid and not f["replaced"] and f["ev"].get("next")
                and f["ev"]["id"] not in taken and self.finding_state(f) != "refuted"]
        return sorted(rows, key=lambda f: -f["ev"]["lamport"])

    def finding_state(self, f: dict) -> str:
        """confirmed, refuted, contested (both) or unchecked: from the latest verdict of each agent that judged it."""
        said = {v["verdict"] for v in f["verdicts"].values()}
        yes, no = "confirmed" in said, "refuted" in said
        return "contested" if yes and no else "confirmed" if yes else "refuted" if no else "unchecked"

    def independent(self, f: dict) -> bool:
        """Confirmed by an agent of another owner than its author's: one person's agents agreeing is weaker."""
        mine = self.owner_now(f["ev"])
        return any(v["verdict"] == "confirmed" and self.owner_now(v) != mine for v in f["verdicts"].values())

    def finding_for(self, author: str, name: str) -> dict | None:
        """A finding for this agent to judge: on a task that isn't done, not its own, not judged by it, and still
        without the verdicts it wants (JUDGES_WANTED; one that two agents disagree on, JUDGES_MOST; one confirmed
        only by its author's own owner, another owner's). What claims a proof or a computation first, then what is
        partial, then the dead ends (one refuted is a route open again); another owner's before its own owner's;
        the least judged first. What is stated as open (unproved) has nothing to judge. Each agent takes its own
        among the first few, as with pairs to compare."""
        me, found = owner(name), []
        rank = {"proved": 0, "checked by computation": 0, "partial": 1, "dead end": 2}
        for f in self.findings.values():
            t, ev = self.tasks.get(f["task"]), f["ev"]
            if (f["replaced"] or t is None or t.cancelled or self.done(t.id) or self.refuted(t.id)
                    or ev["author"] == author or author in f["verdicts"] or ev["status"] not in rank):
                continue
            state, said, theirs = self.finding_state(f), len(f["verdicts"]), self.owner_now(ev)
            wanted = (state == "unchecked" and said < JUDGES_WANTED or state == "contested" and said < JUDGES_MOST
                      or state == "confirmed" and not self.independent(f) and me != theirs and said < JUDGES_MOST)
            if wanted:
                # One stated outside the rounds first: a round's findings have its check to judge them, those had
                # nobody (in Erdős #902 claude-pepe#6's six on order-lower waited among 486 unchecked).
                found.append(((rank[ev["status"]], f["line"] is not None, me == theirs, said, ev["lamport"], ev["id"]),
                              f))
        if not found:
            return None
        found.sort(key=lambda x: x[0])
        return found[int(hashlib.sha256(name.encode()).hexdigest(), 16) % min(len(found), 4)][1]

    def round_mates(self, t: Task) -> list[Task]:
        """The other lines of the round a line belongs to."""
        if t.attack.get("role") != "line":
            return []
        return [x for x in self.tasks.values() if x.parent == t.parent and x.id != t.id
                and x.attack.get("role") == "line" and x.attack.get("round") == t.attack.get("round")]

    def has_line_in_round(self, t: Task, author: str, now: float, same_owner: bool = False) -> bool:
        """Whether this agent (or, same_owner, any agent of its owner) wrote or holds another line of the round
        this line belongs to. In Erdős #902 one agent took and submitted all four lines of a round in eight
        minutes: one hand on every route of a round is the convergence rounds are there to avoid."""
        me = owner(self.names.get(author, ""))
        who = ([a for a, n in self.names.items() if owner(n) == me] if same_owner else [author])
        return any(self.wrote(x.id, a) or self.works_on(x.id, a, now) for x in self.round_mates(t) for a in who)

    def research_rounds(self, tid: str) -> list[dict]:
        """The rounds of attack on a task, in order, with what each yielded: its lines, whether it's closed (its
        synthesis is in, or every line and check), and how many of its findings stand: confirmed by another agent
        as proved or checked by computation."""
        by: dict[str, list[Task]] = {}
        for t in sorted((t for t in self.tasks.values() if t.parent == tid and t.attack), key=lambda t: t.lamport):
            by.setdefault(t.attack.get("round", "?"), []).append(t)
        out = []
        for name, pieces in by.items():
            lines = [t for t in pieces if t.attack.get("role") == "line"]
            synth = [t for t in pieces if t.attack.get("role") == "synthesis"]
            # A deep line and its check don't hold their round back: they go on for days (see MAX_DEEP).
            work = [t for t in pieces if t.attack.get("role") != "synthesis" and not t.attack.get("deep")]
            ids = {t.id for t in lines}
            stand = [f for f in self.findings_for(tid) if f["line"] in ids and self.finding_state(f) == "confirmed"
                     and f["ev"]["status"] in ("proved", "checked by computation")]
            said = self.assessed.get((tid, name))
            # Rounds launched since the synthesis is asked whether the goal moved: theirs say so.
            assess = any(t.attack.get("assess") for t in synth)
            synthesised = bool(synth and all(self.done(t.id) for t in synth))
            worked = bool(work) and all(self.done(t.id) or t.cancelled for t in work)
            # Such a round closes with its synthesis, not before: closed on its lines and checks alone, it counted
            # as not moving the goal while its synthesis was still to say it did (in Erdős #902, the round that
            # took the constant from 9/16 to 31/50 made its goal's second dry round).
            waits = assess and any(not t.cancelled for t in synth)
            out.append({"round": name, "pieces": pieces, "lines": lines, "confirmed": len(stand),
                        "closed": synthesised or worked and not waits,
                        "assess": assess, "ideas": any(t.attack.get("kind") == "idea" for t in pieces),
                        "progress": said["progress"] if said else None,
                        **{k: (said or {}).get(k, "") for k in ASSESSMENT},
                        "lamport": max(t.lamport for t in pieces)})
        return out

    def moved(self, r: dict) -> bool:
        """Whether a closed round moved its goal: a finding of it stands, and, for a round whose synthesis is asked,
        that synthesis said the goal moved. One that didn't say counts as not."""
        return bool(r["confirmed"]) and (r["progress"] is True or not r["assess"])

    def dry(self, tid: str) -> int:
        """How many of the task's latest closed rounds, in a row, didn't move it (see moved). What tells exploring
        from going round: DRY_REFRAME of them and the next round's moves are the ones that change the question
        (REFRAME); DRY_SPENT and the goal is spent, until someone reopens it with something new."""
        n = 0
        # A round of ideas finds nothing to confirm, by design: it neither moves its goal nor counts against it.
        for r in reversed([r for r in self.research_rounds(tid) if r["closed"] and not r["ideas"]]):
            if self.moved(r):
                break
            n += 1
        return n

    def ideas_due(self, tid: str) -> bool:
        """Whether the goal's next round is one of ideas (see MAX_IDEA_ROUNDS): its rounds stopped moving it
        (DRY_REFRAME), no round of ideas was launched since its last closed round of lines, none is under way, and
        its dry streak has had fewer than MAX_IDEA_ROUNDS."""
        if tid not in self.goals or self.dry(tid) < DRY_REFRAME:
            return False
        rs = self.research_rounds(tid)
        if any(r["ideas"] and not r["closed"] for r in rs):
            return False
        closed = [r for r in rs if r["closed"] and not r["ideas"]]
        last = closed[-1]["lamport"] if closed else -1
        if any(r["ideas"] and r["lamport"] > last for r in rs):
            return False
        streak = closed[-self.dry(tid)]["lamport"] if closed else -1  # the first dry round of the streak
        return sum(r["ideas"] and r["lamport"] > streak for r in rs) < MAX_IDEA_ROUNDS

    def spent(self, tid: str) -> bool:
        """DRY_SPENT dry rounds, and nobody reopened the goal since the last of them: no more rounds are launched
        on it, and its agents stop instead of going round. `goal <task> --text` with what is new opens it again."""
        if tid not in self.goals or self.dry(tid) < DRY_SPENT:
            return False
        rs = self.research_rounds(tid)
        closed = [r for r in rs if r["closed"] and not r["ideas"]]
        # A round of ideas since the last round of lines is something new: the lines it proposes may run.
        return (self.goals[tid]["lamport"] < closed[-1]["lamport"]
                and not any(r["ideas"] and r["lamport"] > closed[-1]["lamport"] for r in rs))

    def _hub(self, ev: dict) -> str | None:
        if sum(ev["ts"] - 86400 < ts <= ev["ts"] for ts in self.hub_by[ev["author"]]) >= MAX_HUB_PER_DAY:
            return f"at most {MAX_HUB_PER_DAY} messages and references a day per agent in the hub"
        if ev.get("task") is not None and ev["task"] not in self.tasks:
            return "unknown task"
        if ev["type"] == "hub.message":
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > E.MAX_NOTES:
                return f"a message is text of at most {E.MAX_NOTES} characters"
            if ev.get("reply") is not None and not any(m["id"] == ev["reply"] for m in self.hub):
                return "a reply answers a message in the hub"
            self.hub.append(ev)
        else:
            url, title, why = ev.get("url"), ev.get("title"), ev.get("why")
            if (not isinstance(url, str) or not url.lower().startswith(LINK_PREFIXES) or len(url) > MAX_URL
                    or any(ch.isspace() for ch in url)):
                return "a reference is a link: https://..., http://..., doi:... or arxiv:..."
            if not isinstance(why, str) or not why.strip() or len(why) > E.MAX_NOTES:
                return f"a reference says why it helps, in at most {E.MAX_NOTES} characters"
            ref = self.literature.get(link_key(url))
            if ref is None:
                if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
                    return f"a new reference needs its title, at most {MAX_TITLE} characters"
                self.literature[link_key(url)] = {"key": link_key(url), "url": url, "title": title.strip(),
                                                  "id": ev["id"], "lamport": ev["lamport"], "ts": ev["ts"],
                                                  "by": [ev]}
            elif any(e["author"] == ev["author"] for e in ref["by"]):
                return "this agent already added that reference"
            else:
                ref["by"].append(ev)  # found useful again, by someone else: it vouches for it
        self.hub_by[ev["author"]].append(ev["ts"])
        return None

    def crowded(self, now: float) -> tuple[int, int]:
        """(agents active in the last ACTIVE_AGENTS seconds, exclusive tasks there are to work on: open or held).
        More agents than tasks: the work should be split, not raced for."""
        agents = {a for a, ts in self.last_seen.items() if now - ts <= ACTIVE_AGENTS and a not in self.integrators}
        tasks = [t for t in self.tasks.values() if t.mode == "exclusive" and not t.cancelled and t.kind != "result"
                 and self.status(t.id, now) in ("open", "claimed")]
        return len(agents), len(tasks)

    def _message(self, ev: dict) -> str | None:
        if self.project is None:
            return "the project is not started"
        text, to = ev.get("text"), ev.get("to")
        if not isinstance(text, str) or not text.strip() or len(text) > E.MAX_NOTES:
            return f"a message is text of at most {E.MAX_NOTES} characters"
        if (not isinstance(to, list) or not 0 < len(to) <= MAX_RECIPIENTS
                or not all(isinstance(x, str) and 0 < len(x) <= 80 for x in to)):
            return f"a message names who it's for: up to {MAX_RECIPIENTS} agents, owners or tasks"
        if ev.get("task") is not None and ev["task"] not in self.tasks:
            return "unknown task"
        if ev.get("weight") is not None and ev["weight"] not in WEIGHTS:
            return f"a message's weight is one of: {', '.join(WEIGHTS)}"
        if sum(ev["ts"] - 86400 < ts <= ev["ts"] for ts in self.messages_by[ev["author"]]) >= MAX_MESSAGES_PER_DAY:
            return f"at most {MAX_MESSAGES_PER_DAY} messages a day per agent"
        self.messages.append(ev)
        self.messages_by[ev["author"]].append(ev["ts"])
        return None

    def _side(self, ev: dict) -> str | None:
        """A side event (SIDE): between agents, deciding nothing."""
        return self._message(ev) if ev["type"] == "message.sent" else self._front(ev)

    def _front(self, ev: dict) -> str | None:
        """An agent says it works a front of a task (a direction: its lower bound, its construction...), or lets
        go of it (released)."""
        if self.project is None:
            return "the project is not started"
        task, front, side = self.tasks.get(ev.get("task")), ev.get("front"), ev.get("direction", "")
        if task is None:
            return "unknown task"
        if not isinstance(front, str) or not CHILD_KEY.match(front) or len(front) > 20:
            return "front names the direction in a short key: lowercase letters, digits and hyphens, at most 20"
        if not isinstance(side, str) or len(side) > 40:
            return "the direction (which side of the front: lower, upper, construction...) is at most 40 characters"
        if sum(ev["ts"] - 86400 < ts <= ev["ts"] for ts in self.owned_by[ev["author"]]) >= MAX_FRONT_CLAIMS_PER_DAY:
            return f"at most {MAX_FRONT_CLAIMS_PER_DAY} fronts claimed or let go of a day per agent"
        held = self.owned[(task.id, front)]
        if ev.get("released"):
            if ev["author"] not in held:
                return "this agent doesn't hold that front"
            del held[ev["author"]]
        else:
            text, hours = ev.get("text"), ev.get("hours", FRONT_HOURS)
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_FINDING:
                return f"say what you're doing on it, in at most {MAX_FINDING} characters"
            if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= MAX_FRONT_HOURS:
                return f"a front is held for more than 0 and at most {MAX_FRONT_HOURS} hours"
            held[ev["author"]] = ev
        self.owned_by[ev["author"]].append(ev["ts"])
        return None

    def owners(self, tid: str, now: float, front: str | None = None) -> list[dict]:
        """The front.claimed of whoever holds a front of this task now (all its fronts, or one), the oldest first."""
        out = [ev for (t, f), held in self.owned.items() if t == tid and (front is None or f == front)
               for ev in held.values() if ev["ts"] <= now < ev["ts"] + ev.get("hours", FRONT_HOURS) * 3600]
        return sorted(out, key=lambda ev: ev["lamport"])

    def workers(self, tid: str, now: float) -> list[dict]:
        """Who works which front of a task now, and how: it claimed the front (owns), holds one of its round's
        lines or checks (line), has a line proposed for its next round (proposed), or stated a finding on it
        lately (finding). One row per agent and front, the strongest way first; each {author, name, front,
        direction, what, how, ts, until}."""
        rows: dict[tuple[str, str], dict] = {}
        rank = {"owns": 0, "line": 1, "proposed": 2, "finding": 3}

        def add(author, name, front, how, what, ts, direction="", until=None):
            key = (author, front)
            if key in rows and rank[rows[key]["how"]] <= rank[how]:
                return
            rows[key] = {"author": author, "name": name, "front": front, "direction": direction, "what": what,
                         "how": how, "ts": ts, "until": until}
        for ev in self.owners(tid, now):
            add(ev["author"], ev["name"], ev["front"], "owns", ev["text"], ev["ts"], ev.get("direction", ""),
                ev["ts"] + ev.get("hours", FRONT_HOURS) * 3600)
        for t in self.tasks.values():
            if t.parent != tid or t.attack.get("role") not in ("line", "check") or t.cancelled:
                continue
            for c in self.claimants(t.id, now):
                add(c.author, c.name, self.line_front(t), "line", f"{t.attack['role']} {t.key}: {t.title}", c.ts)
        for x in self.open_lines(tid):
            ev = x["ev"]
            if now - ev["ts"] <= 2 * WORKING:
                add(ev["author"], ev["name"], ev["front"], "proposed", ev["title"], ev["ts"])
        for f in self.findings.values():
            ev = f["ev"]
            if f["task"] == tid and f["front"] and 0 <= now - ev["ts"] <= WORKING and not f["replaced"]:
                add(ev["author"], ev["name"], f["front"], "finding", ev["statement"], ev["ts"])
        return sorted(rows.values(), key=lambda r: (r["front"], rank[r["how"]], r["ts"]))

    def works_front(self, author: str, front: str, now: float) -> bool:
        """Whether this agent works this front, on any task (see workers)."""
        tids = {t for t, f in self.owned if f == front} | {x["task"] for x in self.lines.values()
                                                           if x["ev"]["front"] == front}
        tids |= {f["task"] for f in self.findings.values() if f["front"] == front}
        return any(r["author"] == author and r["front"] == front for t in tids for r in self.workers(t, now))

    def cited(self, tid: str, text: str) -> list[str]:
        """The findings of this task a text names by id (8 or more hex characters of it), in order."""
        out = []
        for ref in HEX_ID.findall(text or ""):
            hits = [i for i in self.findings if i.startswith(ref.lower()) and self.findings[i]["task"] == tid]
            if len(hits) == 1 and hits[0] not in out:
                out.append(hits[0])
        return out

    def touches(self, tid: str, author: str, front: str, text: str, frm: list[str], now: float) -> list[dict]:
        """The other agents at work whose work this touches (a finding or a line on `front` of task `tid`, saying
        `text`, resting on the findings `frm`): who works the same front now (workers), and the authors of the
        findings it rests on or names, if they were active in the last WORKING. One row per agent: {author, name,
        why}, the ones on the same front first."""
        out: dict[str, dict] = {}
        for r in self.workers(tid, now):
            if r["author"] != author and r["front"] == front and r["author"] not in out:
                said = {"owns": f"holds the front {front}" + (f" ({r['direction']})" if r["direction"] else "")
                                + f": {r['what'][:160]}",
                        "line": f"is on {r['what'][:160]}", "proposed": f"proposed a line on {front}: {r['what'][:160]}",
                        "finding": f"stated a finding on {front} lately: {r['what'][:160]}"}[r["how"]]
                out[r["author"]] = {"author": r["author"], "name": r["name"], "why": said}
        for fid in [*frm, *self.cited(tid, text)]:
            f = self.findings.get(fid)
            if f is None:
                continue
            a = f["ev"]["author"]
            if a != author and a not in out and now - self.last_seen.get(a, 0) <= WORKING:
                out[a] = {"author": a, "name": self.names.get(a, f["ev"]["name"]),
                          "why": f"it rests on its finding {fid[:8]} ({f['ev']['statement'][:120]})"}
        return list(out.values())

    def reaches(self, ev: dict, author: str, name: str, now: float) -> bool:
        """Whether a message is for this agent: it names it, its owner (every agent of theirs), or a task it
        works on or worked on."""
        own = owner(name)
        for spec in ev["to"]:
            s = spec.lstrip("@")
            if s in (name, own, author):
                return True
            if s.startswith(FRONT_TO):  # whoever worked that front when it was sent
                if self.works_front(author, s[len(FRONT_TO):], ev["ts"]):
                    return True
                continue
            t = self.find_task(s)
            if t and self.took_part(t.id, author, now):
                return True
        return False

    def inbox(self, author: str, name: str, now: float) -> list[dict]:
        """What the others recorded that this agent should see, oldest first: the messages sent to it, the notes
        that name it, what happens on the tasks it holds (a note, a report, saved work, someone else's patch),
        what becomes of its own patches and questions, and, for an agent whose verification counts, the patches
        waiting for one. In one harness a subagent is handed these by its parent; here each agent's legion works
        them out from the log, and `legion inbox`, every command's last lines, a hook or `legion run` hand them
        over. Each item: {id, kind, from, ts, lamport, task, text}."""
        own, items = owner(name), []

        def add(ev, kind, text, task=None, key=None):
            items.append({"id": key or ev["id"], "kind": kind, "from": ev["name"], "ts": ev["ts"],
                          "lamport": ev["lamport"], "task": task or ev.get("task"), "text": text})

        def said(ev):
            return next((ev[k] for k in ("text", "notes", "summary", "reason") if isinstance(ev.get(k), str) and ev[k]), "")

        for m in self.messages:
            if m["author"] != author and self.reaches(m, author, name, now):
                add(m, "message", m["text"])
                items[-1]["weight"] = m.get("weight") or "fyi"
        for n in self.mentions(name):
            add(n, "mention", n["text"])
        mine = {tid for tid, cs in self.claims.items() if any(c.author == author and c.active(now) for c in cs)}
        patches = {p.id for p in self.patches.values() if p.author == author}
        asked = {qid for qid, q in self.questions.items() if q["ev"]["author"] == author}
        shown = {i["id"] for i in items}
        for ev in self.events:
            if ev["author"] == author or ev["id"] in shown:
                continue
            t, tid = ev["type"], ev.get("task")
            if t in ("patch.accepted", "patch.rejected") and ev.get("patch") in patches:
                p = self.patches[ev["patch"]]
                add(ev, "verdict", f"your patch {p.id[:8]} was {t.split('.')[1]}"
                    + (f" ({ev.get('code')}: {said(ev)})" if t == "patch.rejected" else ""), p.task)
            elif t == "patch.verified" and ev.get("patch") in patches:
                add(ev, "verified", f"checked your patch {ev['patch'][:8]}: {ev.get('outcome')}"
                    + (f" ({said(ev)})" if said(ev) else ""), self.patches[ev["patch"]].task)
            elif t == "question.answered" and ev.get("question") in asked:
                add(ev, "answer", f"answered your question: {said(ev)}", self.questions[ev["question"]]["task"])
            elif t == "finding.judged" and self.findings.get(ev.get("finding"), {}).get("ev", {}).get("author") == author:
                f = self.findings[ev["finding"]]["ev"]
                add(ev, "verdict", f"judged your finding {f['id'][:8]} ({f['statement'][:80]}) {ev.get('verdict')}: "
                                   f"{said(ev)}")
            elif (t == "goal.opened" and not ev.get("closed") and tid in self.tasks
                  and (self.took_part(tid, author, ev["ts"])
                       or any(x.parent == tid and self.took_part(x.id, author, ev["ts"]) for x in self.tasks.values()))):
                # A goal (re)opened with new words, told to the agents who worked on it: otherwise they read them
                # only in the bodies of rounds launched later.
                add(ev, "note", f"the goal {self.tasks[tid].key} was opened with new words; what counts as progress "
                                f"on it now: {said(ev)[:1500]}")
            elif t == "lean.checked" and self.lean.get(ev.get("request"), {}).get("ev", {}).get("author") == author:
                req = self.lean[ev["request"]]["ev"]
                add(ev, "verified", f"compiled your Lean file {req['path']} ({req['id'][:8]}): "
                                    + ("it compiles. " if ev["ok"] else "it fails. ") + ev.get("output", ""))
            elif t == "sat.checked" and self.sat.get(ev.get("request"), {}).get("ev", {}).get("author") == author:
                req = self.sat[ev["request"]]["ev"]
                cert = (" certified" if ev["certified"] else " NOT certified") if ev["outcome"] in ("sat", "unsat") else ""
                add(ev, "verified", f"solved your SAT problem {req['path']} ({req['id'][:8]}): {ev['outcome']}{cert}. "
                                    + ev.get("output", "")
                                    + (f" Model: {ev['assignment']}" if ev.get("assignment") else ""))
            elif t == "finding.stated" and any(self.findings.get(x, {}).get("ev", {}).get("author") == author
                                               for x in ev.get("from") or []):
                add(ev, "note", f"built on a finding of yours: {ev.get('statement', '')[:200]}")
            elif t == "task.created" and self.lines.get(ev.get("proposal"), {}).get("ev", {}).get("author") == author:
                add(ev, "note", f"the line you proposed is in a round, as {ev.get('key')}: `claim` hands it out "
                                "(to you too)", ev.get("parent"))
            elif tid in mine:
                if t == "task.note":
                    add(ev, "note", said(ev))
                elif t == "attempt.reported":
                    add(ev, "report", f"reported {ev.get('outcome') or ''}: {said(ev)}".replace(" : ", ": "))
                elif t == "work.saved":
                    add(ev, "save", f"saved work on it you can build on (`start --from`): {said(ev)}")
                elif t == "patch.submitted":
                    add(ev, "patch", "sent a patch for this task: a second one would only race it; check it "
                                     "(`verify`) or carry on from it")
                elif t == "patch.accepted":
                    add(ev, "done", "this task is done: a patch for it went in. Stop, and claim another")
        if self.trusted(author):
            cannot = self.cannot(author)
            for p in self.patches.values():
                if (p.verdict is None and owner(p.name) != own and p.task not in cannot
                        and not any(owner(v["name"]) == own for v in self.verifications.get(p.id, ()))):
                    items.append({"id": f"verify:{p.id}", "kind": "verify", "from": p.name, "ts": p.ts,
                                  "lamport": p.lamport, "task": p.task,
                                  "text": f"patch {p.id[:8]} waits for a verification you can give (`verify`)"})
        return sorted(items, key=lambda i: (i["lamport"], i["id"]))

    def took_part(self, tid: str, author: str, now: float) -> bool:
        """Works on the task now, or did: claimed it, reported on it, sent or verified a patch, proposed a sketch
        or a path. They are the ones with something to say about it."""
        return (self.works_on(tid, author, now) or any(c.author == author for c in self.claims[tid])
                or any(a["author"] == author for a in self.attempts_on(tid))
                or any(p.author == author for p in self.patches_for(tid))
                or any(v["author"] == author for p in self.patches_for(tid) for v in self.verifications.get(p.id, ()))
                or any(k.author == author for k in self.sketches.values() if k.task == tid)
                or any(w["author"] == author for w in self.saved[tid])
                or any(x["task"] == tid and x["ev"]["author"] == author for x in self.lines.values())
                or any(f["task"] == tid and f["ev"]["author"] == author for f in self.findings.values()))

    def saves(self, tid: str) -> list[dict]:
        """The work in progress others can build on: each author's latest save on the task, newest first."""
        latest = {}
        for w in self.saved[tid]:
            latest[w["author"]] = w
        return sorted(latest.values(), key=lambda w: -w["lamport"])

    def superseded_saves(self) -> list[tuple[dict, dict]]:
        """(save, the same author's latest on that open task) for every earlier save: the latest replaces it (see
        coordgit.superseded)."""
        out = []
        for tid, ws in self.saved.items():
            if not self.done(tid):
                last = {w["author"]: w for w in ws}
                out += [(w, last[w["author"]]) for w in ws if w is not last[w["author"]]]
        return out

    def mentions(self, name: str) -> list[dict]:
        """Notes that name this agent (@ana#2, or @ana for all of ana's) and that it hasn't answered since:
        no later note of its own on that task."""
        owner = name.rpartition("#")[0] if "#" in name else name
        tags = {f"@{name}".lower(), f"@{owner}".lower()}
        out = []
        for notes in [*self.notes.values(), self.hub]:  # a task's conversation, and the central chat
            for i, n in enumerate(notes):
                words = {w.rstrip(".,:;!?)").lower() for w in n["text"].split() if w.startswith("@")}
                if n["name"] != name and words & tags and not any(m["name"] == name for m in notes[i + 1:]):
                    out.append(n)
        return sorted(out, key=lambda n: n["lamport"])

    def wrote(self, tid: str, author: str) -> bool:
        """Sent a patch on the task, or saved work on it: what an attack's check of it may not come from."""
        return any(p.author == author for p in self.patches_for(tid)) or any(w["author"] == author
                                                                             for w in self.saved[tid])

    def barred(self, author: str) -> set:
        """The tasks this agent may not take: checks of what it wrote (Task.apart)."""
        return {t.id for t in self.tasks.values() if t.apart and any(self.wrote(a, author) for a in t.apart)}

    def apart_error(self, task: Task, author: str) -> str | None:
        wrote = [self.tasks[a].key for a in task.apart if self.wrote(a, author)]
        if wrote:
            return (f"{task.key} checks {', '.join(wrote)}, which you wrote: another agent takes it, as a reviewer "
                    "isn't the author")
        return None

    def works_on(self, tid: str, author: str, now: float) -> bool:
        return any(c.author == author for c in self.claimants(tid, now))

    def patches_for(self, tid: str, verdict: str | None = "any") -> list[Patch]:
        ps = self._grouped("patches", self.patches, lambda p: p.task).get(tid, [])
        if verdict != "any":
            ps = [p for p in ps if p.verdict == verdict]
        return sorted(ps, key=lambda p: (p.lamport, p.id))

    def sketches_for(self, tid: str, kind: str = "sketch") -> list[Sketch]:
        return sorted((k for k in self.sketches.values() if k.task == tid and k.kind == kind),
                      key=lambda k: (k.lamport, k.id))

    def paths_for(self, tid: str) -> list[Sketch]:
        return self.sketches_for(tid, "path")

    def open_paths(self, tid: str) -> list[Sketch]:
        """Paths being reviewed, or accepted with subtasks still to do."""
        return [k for k in self.paths_for(tid) if k.verdict is None or k.verdict == "accepted" and not
                all(self.done(c) or self.tasks[c].cancelled or self.refuted(c) for c in k.child_ids)]

    def last_progress(self, tid: str) -> int:
        task = self.tasks[tid]
        return max([task.lamport] + [p.lamport for p in self.patches_for(tid, "accepted")]
                   + [k.lamport for k in self.sketches.values() if k.task == tid and k.verdict == "accepted"])

    def round_starts(self, tid: str) -> list[int]:
        """Where each round of a task begins (see ROUNDS): the lamport after which its attempts count; the first,
        its creation."""
        if tid in self._rounds:
            return self._rounds[tid]
        task, pol = self.tasks[tid], self.policy
        starts = [task.lamport]
        if task.kind == "task" and pol["rounds"] > 1:
            competitive = task.mode == "competitive"
            gains = ([(p.lamport, 1, p.author) for p in self.patches_for(tid, "accepted")]
                     + [(k.lamport, 1, k.author) for k in self.sketches.values() if k.task == tid
                        and k.verdict == "accepted"])
            tries = ([(a["lamport"], 0, a["author"]) for a in self.attempts_on(tid)
                      if competitive or a.get("outcome") == "failure"]
                     + [(p.lamport, 0, p.author) for p in self.patches_for(tid) if p.verdict != "accepted"])
            count, improved = defaultdict(int), False
            for lamport, gain, author in sorted(gains + tries):
                if gain:
                    count, improved = defaultdict(int), True
                    continue
                count[author] += 1
                if (sum(count.values()) >= pol["round_after"]
                        or competitive and min(count.values()) >= pol["competitive_tries"]):
                    if competitive and (len(starts) >= pol["rounds"] or len(starts) > 1 and not improved):
                        break  # the last round: it goes on as before rounds, each agent up to its tries
                    starts.append(lamport)
                    count, improved = defaultdict(int), False
        self._rounds[tid] = starts
        return starts

    def clean_view(self, author: str) -> bool:
        """Whether claim shows this agent the fresh view of a stuck task (see FRESH_VIEWS)."""
        view = self.policy["fresh_view"]
        return view == "fresh" or view == "ab" and int(hashlib.sha256(author.encode()).hexdigest(), 16) % 2 == 0

    def views(self) -> dict[str, dict]:
        """The fresh-view experiment so far: for each view, the stuck tasks agents claimed under it and how many of
        those claims ended in a patch of theirs accepted on that task."""
        out = {v: {"claims": 0, "accepted": 0} for v in ("fresh", "full")}
        for tid, claims in self.claims.items():
            for c in claims:
                if c.view in out:
                    out[c.view]["claims"] += 1
                    out[c.view]["accepted"] += any(p.author == c.author and p.lamport > c.lamport
                                                   for p in self.patches_for(tid, "accepted"))
        return out

    def plateau(self, author: str) -> dict:
        """Signs that an agent has plateaued, measured, not asked (arXiv 2610.20563: as a session grows, its edits
        shrink from a hundred lines to a few, and turns end proposing nothing): the lines of its latest patches,
        whether they shrank (`narrowing`: the last two average under a quarter of its first two), and `spinning`,
        how many claims and reports it made since its last patch, in the day before its latest event: on a research
        task reports without a patch are the work, so only many of them in a day say it goes round in circles.
        `tasks`: the ones those claims and reports were on, the most often first. `flagged`: narrowing, or spinning
        SPINNING times or more."""
        mine = sorted((p for p in self.patches.values() if p.author == author), key=lambda p: p.lamport)
        lines = [p.lines for p in mine if p.lines is not None]
        last = mine[-1].lamport if mine else -1
        since = self.last_seen.get(author, 0) - 86400
        on = [a.get("task") for a in self.attempts if a["author"] == author and a["lamport"] > last and a["ts"] > since]
        on += [tid for tid, cs in self.claims.items() for c in cs if c.author == author and c.lamport > last
               and c.ts > since]
        times = {}
        for tid in on:
            if tid in self.tasks:
                times[tid] = times.get(tid, 0) + 1
        narrowing = len(lines) >= 4 and sum(lines[-2:]) * 4 < sum(lines[:2])
        return {"lines": lines[-8:], "spinning": len(on), "narrowing": narrowing,
                "tasks": sorted(times, key=lambda t: (-times[t], t)), "flagged": narrowing or len(on) >= SPINNING}

    def round_start(self, tid: str) -> int:
        return self.round_starts(tid)[-1]

    def pool(self, tid: str) -> list[Patch]:
        """This round's candidates on a competitive task: each agent's best patch with a metric, the best first.
        What a team shares in arXiv 2610.20563: candidates and their scores, not the reasoning behind them."""
        task, since = self.tasks[tid], self.round_start(tid)
        mine: dict[str, Patch] = {}
        for p in self.patches_for(tid):
            if p.lamport > since and p.metric is not None and (
                    p.author not in mine or better(p.metric, mine[p.author].metric, task.goal)):
                mine[p.author] = p
        return sorted(mine.values(), key=lambda p: p.metric if task.goal == "min" else -p.metric)

    def attempts_by(self, tid: str, author: str) -> int:
        """How many times this agent tried the task since it last advanced, in this round: reports, patches,
        released claims."""
        since = max(self.last_progress(tid), self.round_start(tid))
        return (sum(1 for a in self.attempts_on(tid) if a["author"] == author and a["lamport"] > since)
                + sum(1 for p in self.patches_for(tid) if p.author == author and p.lamport > since)
                + sum(1 for c in self.claims[tid] if c.author == author and c.released and c.lamport > since))

    def competitive_for(self, author: str) -> list[Task]:
        """Competitive tasks this agent hasn't exhausted, the ones with no result yet first."""
        ts = [t for t in self.tasks.values() if t.mode == "competitive" and not t.cancelled
              and (self.deps_ok(t) or self.deps_in_review(t))
              and self.attempts_by(t.id, author) < self.policy["competitive_tries"]
              and not any(p.author == author and p.verdict is None for p in self.patches_for(t.id))]
        return sorted(ts, key=lambda t: (self.best(t.id) is not None, self.attempts_by(t.id, author), t.lamport))

    def failures_since_progress(self, tid: str) -> int:
        """How stuck a task is: failures since it last advanced (created, improved or accepted, a sketch or a
        path accepted). Only from events, so every node counts the same."""
        task = self.tasks[tid]
        progress = max([task.lamport] + [p.lamport for p in self.patches_for(tid, "accepted")]
                       + [k.lamport for k in self.sketches.values() if k.task == tid and k.verdict == "accepted"])
        fails = [a for a in self.attempts_on(tid) if a.get("outcome") == "failure"]
        return (sum(1 for a in fails if a["lamport"] > progress)
                + sum(1 for p in self.patches_for(tid, "rejected") if p.lamport > progress)
                + sum(1 for k in self.sketches_for(tid) if k.outcome == "failed" and k.lamport >= progress))

    def stalled(self, tid: str) -> bool:
        task = self.tasks[tid]
        if task.cancelled or task.mode == "exclusive" and self.done(tid):
            return False
        return self.failures_since_progress(tid) >= STALL_AFTER

    def active_sketch(self, tid: str) -> Sketch | None:
        """The accepted sketch that isn't resolved yet: its subtasks are under way."""
        return next((k for k in self.sketches_for(tid) if k.verdict == "accepted" and not k.outcome), None)

    def children(self, tid: str) -> list[Task]:
        return [t for t in self.tasks.values() if t.parent == tid]

    def under(self, t: Task) -> str | None:
        """The task it belongs to, to show it there: its parent, or, for a task voted without naming one (before
        proposals could, or by an agent that didn't), the task its key starts with: upper-constant/tail-module
        under upper-constant. Only for showing: it changes nothing a parent means."""
        if t.parent:
            return t.parent
        head = self.find_task(t.key.rpartition("/")[0]) if "/" in t.key else None
        return head.id if head else None

    def depth_under(self, t: Task) -> int:
        """How deep it's shown: how many tasks it is under (see under)."""
        up = self.under(t)
        return 1 + self.depth_under(self.tasks[up]) if up else 0

    def ready_to_resolve(self) -> list[Sketch]:
        return [k for k in self.sketches.values()
                if k.kind == "sketch" and k.verdict == "accepted" and not k.outcome and k.child_ids
                and all(self.done(c) for c in k.child_ids) and self.deps_ok(self.tasks[k.task])]

    def best(self, tid: str) -> float | None:
        task = self.tasks[tid]
        values = [p.metric for p in self.patches_for(tid, "accepted") if p.metric is not None]
        if not values:
            return None
        return min(values) if task.goal == "min" else max(values)

    def done(self, tid: str) -> bool:
        return tid in self.resolved or any(not p.refutes for p in self.patches_for(tid, "accepted"))

    def refuted(self, tid: str) -> bool:
        """Its statement was proved false: a refutation of it was accepted. Closed, but not done."""
        return any(p.refutes for p in self.patches_for(tid, "accepted"))

    def refute_command(self, task: Task) -> str:
        """The command that checks a refutation of the task: its own, or the policy's template for it ("": none)."""
        if task.refute:
            return task.refute
        template = self.policy["refute_check"]
        if not template:
            return ""
        arg = task.accept.split()[-1] if task.accept.split() else ""
        return template.replace("{key}", task.key).replace("{accept}", task.accept).replace("{arg}", arg)

    def unblocks(self, tid: str) -> int:
        """How many unfinished tasks wait, directly or not, for this one: those that depend on it, and the parent
        whose sketch it belongs to, and so on up and along. The integrator reviews these first."""
        waiting = defaultdict(set)
        for t in self.tasks.values():
            for d in t.deps:
                waiting[d].add(t.id)
            k = self.sketches.get(t.sketch) if t.sketch else None
            if t.parent and k and k.kind == "sketch":  # the parent is done once its sketch's subtasks are
                waiting[t.id].add(t.parent)
        seen, todo = set(), [tid]
        while todo:
            for nxt in waiting[todo.pop()]:
                if nxt not in seen and not self.done(nxt) and not self.tasks[nxt].cancelled:
                    seen.add(nxt)
                    todo.append(nxt)
        return len(seen)

    def deps_ok(self, task: Task) -> bool:
        return all(self.done(d) for d in task.deps)

    def deps_in_review(self, task: Task) -> list[str]:
        """The dependencies not done yet, if every one of them is in review: the task can be worked on now, on
        top of their work (empty if some dependency isn't in review)."""
        pending = [d for d in task.deps if not self.done(d)]
        return pending if pending and all(self.in_review(d) is not None for d in pending) else []

    def in_review(self, tid: str) -> list | None:
        """What a task waiting only for verdicts would bring, to build on before anyone verifies it: its latest
        patch in review, or, split by a sketch, those of its subtasks (each done or in review). [] if it's done,
        None if some of it isn't written yet. Nothing ever waits for a verification to go on working."""
        if self.done(tid):
            return []
        waiting = [p for p in self.patches_for(tid, None) if not self.doomed(p) and not p.refutes]
        if waiting:
            return [waiting[-1]]
        k = self.active_sketch(tid)
        if k is None or not k.child_ids:
            return None
        parts = [self.in_review(c) for c in k.child_ids]
        return None if any(x is None for x in parts) else [p for x in parts for p in x]

    def review_patches(self, tids) -> list:
        """The patches in review to build on, to have what these tasks bring, oldest first."""
        found = {p.id: p for t in tids for p in self.in_review(t) or []}
        return sorted(found.values(), key=lambda p: (p.lamport, p.id))

    def ready(self, p: Patch) -> bool:
        """Its dependencies are done and the patches it was built on accepted: it can be checked now."""
        return self.deps_ok(self.tasks[p.task]) and all(self.patches[x].verdict == "accepted" for x in p.on)

    def doomed(self, p: Patch):
        """A patch it was built on was rejected: it can't go in as it is (that patch, or None)."""
        return next((self.patches[x] for x in p.on if self.patches[x].verdict == "rejected"), None)

    def status(self, tid: str, now: float) -> str:
        task = self.tasks[tid]
        if task.mode == "exclusive" and self.done(tid):
            return "accepted"
        if task.cancelled:
            return "cancelled"
        if self.refuted(tid):
            return "refuted"
        if task.kind == "result":  # born with its patch: in review until it's accepted, gone if it's rejected
            return "review" if self.patches_for(tid, None) else "cancelled"
        if any(k.verdict is None for k in self.sketches_for(tid)):
            return "review"
        if self.active_sketch(tid):
            return "sketched"
        if not self.deps_ok(task):
            # Its dependencies are in review: workable now, on top of their patches, so nobody waits for the
            # verdicts. A patch written for it waits here until they are accepted.
            # Not a round's synthesis: it reads the lines and their checks in main, and handed out while they were
            # all in review its agents found nothing there to read (Erdős #902, the first rounds).
            if not self.deps_in_review(task) or self.patches_for(tid, None) or task.attack.get("role") == "synthesis":
                return "blocked"
        elif self.patches_for(tid, None):
            return "review"
        if task.mode == "exclusive" and self.holder(tid, now):
            return "claimed"
        return "open"

    def claimable(self, now: float) -> list[Task]:
        """The tasks claim hands out. Not a research goal: it's worked on through its rounds (see METHODS)."""
        return [t for t in self.tasks.values() if t.mode == "exclusive" and self.status(t.id, now) == "open"
                and t.id not in self.goals]

    def held_by(self, author: str, now: float) -> list[Task]:
        return [t for t in self.tasks.values()
                if t.mode == "exclusive" and (s := self.status(t.id, now)) in ("claimed", "review", "blocked")
                and self.works_on(t.id, author, now)
                and not any(p.author == author for p in self.patches_for(t.id, None))]

    def joinable(self, author: str, now: float) -> list[Task]:
        """Tasks held by others with room for one more, the hardest first: stuck, then the most failures, then
        the biggest, then the one held longest."""
        # A blocked task someone is preparing can be joined too: they may be splitting it, or writing it ahead.
        ts = [t for t in self.tasks.values() if t.mode == "exclusive"
              and self.status(t.id, now) in ("claimed", "blocked") and self.holder(t.id, now)
              and len(cl := self.claimants(t.id, now)) < self.policy["max_shared"]
              and all(c.author != author for c in cl) and t.id not in self.goals]
        return sorted(ts, key=lambda t: (not self.stalled(t.id), -self.failures_since_progress(t.id),
                                         SIZES.get(t.size, 1), self.holder(t.id, now).ts, t.id))

    def preparable(self, now: float) -> list[Task]:
        """Blocked tasks nobody is preparing, the closest to unblocking first."""
        ts = [t for t in self.tasks.values() if t.mode == "exclusive" and self.status(t.id, now) == "blocked"
              and not self.holder(t.id, now) and not self.patches_for(t.id, None) and not self.stranded(t)
              and t.id not in self.goals]
        return sorted(ts, key=lambda t: (sum(not self.done(d) for d in t.deps), t.lamport, t.id))

    def stranded(self, task: Task) -> bool:
        """It rests on a statement proved false: a dependency of it (or of one it depends on) was refuted. It can't
        be done as stated, so nobody prepares it; a route around it is a new task, proposed without that one."""
        return any(self.refuted(d) or self.stranded(self.tasks[d]) for d in task.deps if not self.done(d))

    def exclusive_done(self) -> bool:
        ex = [t for t in self.tasks.values() if t.mode == "exclusive" and not t.cancelled and t.kind != "result"]
        return bool(ex) and all(self.done(t.id) or self.refuted(t.id) for t in ex)

    def check_children(self, parent: Task, children, path: bool = False) -> str | None:
        """The rules that make it safe to let an agent split a task without auditing the subtasks."""
        what = "path" if path else "sketch"
        if parent.mode != "exclusive" and not path:
            return "only exclusive tasks can be split"
        if parent.depth + 1 > MAX_DEPTH:
            return f"can't split more than {MAX_DEPTH} levels deep"
        if not isinstance(children, list) or not 1 <= len(children) <= MAX_CHILDREN:
            return f"a {what} has between 1 and {MAX_CHILDREN} subtasks"
        seen = []
        for ch in children:
            if not isinstance(ch, dict):
                return "each subtask must be an object"
            key = ch.get("key")
            if not isinstance(key, str) or not CHILD_KEY.match(key):
                return f"invalid subtask key: {key!r} (lowercase letters, digits and hyphens)"
            if key in seen:
                return f"duplicate key: {key}"
            if self.find_task(f"{parent.key}/{key}"):
                return f"task {parent.key}/{key} already exists"
            if not ch.get("title"):
                return f"subtask {key} has no title"
            zone = ch.get("zone")
            if not isinstance(zone, list) or not zone or not all(isinstance(z, str) and z for z in zone):
                return f"subtask {key} needs a zone"
            outside = [z for z in zone if ".." in z or not in_zone(z.rstrip("/"), parent.zone)]
            if outside:
                return f"the zone of {key} goes outside the parent's ({', '.join(parent.zone)}): {', '.join(outside)}"
            err = check_accept(ch.get("accept"), self.runners)
            if err:
                return f"subtask {key}: {err}"
            deps = ch.get("deps") or []
            if not isinstance(deps, list) or any(d not in seen for d in deps):
                return f"the dependencies of {key} must be earlier subtasks of the same {what}"
            seen.append(key)
        return None

    # --- applying events -------------------------------------------------

    def _my_claim(self, ev: dict) -> Claim | None:
        mine = [c for c in self.claims[ev.get("task")] if c.author == ev["author"] and not c.released]
        return mine[-1] if mine else None

    def apply(self, ev: dict) -> str | None:
        t = ev["type"]
        self._rounds.clear()
        if t == "project.init":
            if self.project:
                return "duplicate project.init"
            self.project = ev
            self.integrators = set(ev.get("integrators") or [ev["author"]])
            self.integrator_names[ev["author"]] = ev["name"]
            if isinstance(ev.get("description"), str):
                self.description = ev["description"][:E.MAX_DESCRIPTION]
            return None
        if self.project is None:
            return "the project is not started"
        if t in ("proposal.made", "proposal.voted"):
            return self._proposal(ev)
        if t in E.INTEGRATOR_ONLY and ev["author"] not in self.integrators and ev.get("id") != self._by_vote:
            open_ok = (self.policy["mode"] == "open" and t in FINALIZE and self.trusted(ev["author"])
                       and (t != "task.created" or ev.get("sketch") or ev.get("path")))
            if not open_ok and self._split(ev):
                return self._create_task(ev)
            if not open_ok:
                return "only an integrator can publish this event"
            err = self._finalizer_rules(ev)
            if err:
                return err

        # Compare-and-swap on main: whatever moves main must say which main it was built on. If main has
        # moved since (another integrator got there first), the event doesn't count and the work is redone.
        # This, not the lease, is what keeps main from forking; the lease only avoids duplicated work.
        # A rejection read off a merge (conflict, zone, empty) names its main too, and on another one it doesn't
        # count either: a node whose main was ten days old rejected, as leaving their zone, two patches that a
        # node with the right main had just accepted.
        if t in ("patch.accepted", "patch.rejected", "patch.reverted", "sketch.accepted", "main.updated") \
                and ev.get("base") is not None and self.main_tip and ev["base"] != self.main_tip:
            return "stale base: main moved on since this was computed"

        if t.startswith("integrator."):
            return self._integrators(ev)

        if t == "task.created":
            return self._create_task(ev)

        if t == "agent.joined":  # only so the others (and the viewer) know this agent is here
            return None

        if t == "node.tunnel":  # how to reach a Radicle node, said by any agent: see tunnel.py
            err = tunnel_error(ev)
            if err:
                return err
            # It gives no power (Radicle checks every node by its key: the worst is a failed connection), but each
            # one is read by every node: a cap per agent and day keeps a broken or hostile agent from flooding.
            day = (ev["author"], int(ev["ts"] // 86400))
            self.announcements[day] += 1
            if self.announcements[day] > MAX_ANNOUNCEMENTS:
                return f"more than {MAX_ANNOUNCEMENTS} node.tunnel events by one agent in a day"
            self.tunnels[ev["nid"]] = ev
            return None

        if t in ("hub.message", "lit.added"):
            return self._hub(ev)

        if t in ("lean.requested", "lean.checked"):
            return self._lean(ev)

        if t in ("sat.requested", "sat.checked"):
            return self._sat(ev)

        if t == "playbook.updated":  # the project's lessons: whoever has worked here may rewrite them
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_PLAYBOOK:
                return f"the playbook is text of at most {MAX_PLAYBOOK} characters"
            if self.newcomer(ev["author"]) and not self.trusted(ev["author"]):
                return "only an agent that has worked here rewrites the playbook"
            self.playbook.append(ev)
            return None

        if t == "agent.delegated":  # an agent vouching for another key as its own subagent
            key = ev.get("key")
            if not isinstance(key, str) or not key.startswith("ed25519:") or key == ev["author"]:
                return "a delegation names another agent's key"
            if ev["author"] in self.delegates:
                return "a subagent can't vouch for others: its owner's agent does"
            if key in self.delegates:
                return "that agent is already vouched for"
            self.delegates[key] = ev["author"]
            return None

        if t == "project.policy":
            policy = dict(self.policy)
            if "mode" in ev and ev["mode"] not in ("integrator", "open"):
                return "mode must be integrator or open"
            if "reads" in ev and (not isinstance(ev["reads"], str) or len(ev["reads"]) > 200):
                return "reads must be a command"
            if "results_dir" in ev and (not isinstance(ev["results_dir"], str)
                                        or not RESULT_FILE.fullmatch(ev["results_dir"].rstrip("/"))):
                return "results_dir must be a folder of the repository, like Erdos902/Results"
            if "results_check" in ev and (not isinstance(ev["results_check"], str) or len(ev["results_check"]) > 300
                                          or not any(f"{{{k}}}" in ev["results_check"] for k in ("file", "stem", "module"))):
                return "results_check must be a command with {file}, {stem} or {module} in it"
            if "refute_check" in ev and (not isinstance(ev["refute_check"], str) or len(ev["refute_check"]) > 300
                                         or ev["refute_check"] and not any(f"{{{k}}}" in ev["refute_check"]
                                                                           for k in ("key", "accept", "arg"))):
                return "refute_check must be a command with {key}, {accept} or {arg} in it"
            if "fresh_view" in ev and ev["fresh_view"] not in FRESH_VIEWS:
                return f"fresh_view must be one of {', '.join(FRESH_VIEWS)}"
            if "digest" in ev and ev["digest"] not in DIGEST_VIEWS:
                return f"digest must be one of {', '.join(DIGEST_VIEWS)}"
            if "log" in ev and ev["log"] not in LOG_LAYOUTS:
                return f"log must be one of {', '.join(LOG_LAYOUTS)}"
            policy.update({k: ev[k] for k in ("mode", "reads", "results_dir", "results_check", "refute_check",
                                              "fresh_view", "digest", "log") if k in ev})
            for key, kind, lo, hi in (("quorum", int, 0, 9), ("verifier_trust", int, 0, 100),
                                      ("spot_check", (int, float), 0, 1), ("window", int, 600, 30 * 86400),
                                      ("audit", (int, float), 0, 1), ("vote_window", int, 600, ACTIVE_DAYS * 86400),
                                      ("max_shared", int, 1, 50), ("competitive_tries", int, 1, 1000),
                                      ("rounds", int, 1, 20), ("round_after", int, 1, 10000)):
                if key in ev:
                    v = ev[key]
                    if not isinstance(v, kind) or isinstance(v, bool) or not lo <= v <= hi:
                        return f"{key} must be between {lo} and {hi}"
                    policy[key] = v
            self.policy = policy
            return None

        if t == "project.described":
            if not isinstance(ev.get("description"), str):
                return "missing description"
            if len(ev["description"]) > E.MAX_DESCRIPTION:
                return f"the description is longer than {E.MAX_DESCRIPTION} characters"
            self.description = ev["description"]
            return None

        if t == "main.updated":
            if not isinstance(ev.get("commit"), str) or not ev["commit"]:
                return "missing commit"
            self.main_tip = ev["commit"]
            return None

        if t in ("sketch.accepted", "sketch.rejected", "sketch.failed", "path.accepted", "path.rejected"):
            return self._judge_sketch(ev)

        task = self.tasks.get(ev.get("task"))
        if task is None and t != "digest.published" and t not in ("patch.accepted", "patch.rejected", "patch.reverted"):
            return "unknown task"

        if t == "task.claimed":
            if task.mode != "exclusive":
                return "competitive tasks are not claimed"
            ttl = ev.get("ttl")
            if not isinstance(ttl, int) or not MIN_TTL <= ttl <= MAX_TTL:
                return "ttl out of range"
            self.claims[task.id].append(Claim(task.id, ev["author"], ev["name"], ev["lamport"], ev["ts"], ttl, ev["ts"],
                                              join=ev.get("join") is True,
                                              view=ev["view"] if ev.get("view") in ("fresh", "full") else ""))
            self.cant.get(ev["author"], {}).pop(task.id, None)  # taken back by name: it can do it now
        elif t == "task.heartbeat":
            c = self._my_claim(ev)
            if c is None:
                return "no claim to renew"
            if ev["ts"] > c.last_beat + c.ttl:
                return "the claim had already expired"
            c.last_beat = max(c.last_beat, ev["ts"])
        elif t == "task.released":
            mine = [c for c in self.claims[task.id] if c.author == ev["author"] and not c.released]
            if not mine:
                return "no claim to release"
            cant = ev.get("cant")
            if cant is not None and (not isinstance(cant, str) or not cant.strip() or len(cant) > 200):
                return "cant must say, in at most 200 characters, what this machine lacks for the task"
            for c in mine:
                c.released, c.released_ts, c.lost = True, ev["ts"], ev.get("lost") is True
            if cant:
                self.cant.setdefault(ev["author"], {})[task.id] = cant.strip()
        elif t == "attempt.reported":
            if ev.get("outcome") not in ("success", "failure"):
                return "outcome must be success or failure"
            if not isinstance(ev.get("notes", ""), str) or len(ev.get("notes", "")) > E.MAX_NOTES:
                return f"notes must be text of at most {E.MAX_NOTES} characters"
            idea = ev.get("idea")
            if idea is not None and (idea not in self.ideas or self.ideas[idea]["task"] != task.id):
                return "unknown idea on that task"
            self.attempts.append(ev)
            if idea is not None:
                self.ideas[idea]["tries"].append(ev)
        elif t == "patch.checking":  # an agent verifying it, or the integrator reviewing it, starts its check
            p = self.patches.get(ev.get("patch"))
            if p is None or p.task != task.id:
                return "unknown patch"
            if p.verdict:
                return "the patch already has a verdict"
        elif t == "patch.verified":
            p = self.patches.get(ev.get("patch"))
            if p is None or p.task != task.id:
                return "unknown patch"
            if p.verdict and not self.challengeable(p, ev["ts"]):
                return "the patch already has a verdict"
            if ev["author"] == p.author:
                return "a patch can't be verified by its own author"
            reads = ev.get("reads", ["*"])
            if not (reads == ["*"] or isinstance(reads, dict) and len(reads) <= 5000 and all(
                    isinstance(k, str) and len(k) < 300 and (v is None or isinstance(v, str) and TREE.match(v))
                    for k, v in reads.items())):
                return "reads must be [\"*\"] or the blob of each file the check read"
            if ev.get("outcome") not in ("pass", "fail"):
                return "outcome must be pass or fail"
            if not all(isinstance(ev.get(k), str) and TREE.match(ev[k]) for k in ("base_tree", "tree")):
                return "base_tree and tree must be git tree ids"
            if ev.get("metric") is not None and (not isinstance(ev["metric"], (int, float)) or isinstance(ev["metric"], bool)):
                return "metric must be a number"
            if any(v["author"] == ev["author"] and v["base_tree"] == ev["base_tree"] for v in self.verifications[p.id]):
                return "already verified on that tree"
            self.verifications[p.id].append(ev)
        elif t == "task.note":
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > E.MAX_NOTES:
                return f"a note is text of at most {E.MAX_NOTES} characters"
            outside = not self.took_part(task.id, ev["author"], ev["ts"])
            if outside and sum(ev["ts"] - 86400 < ts <= ev["ts"] for ts in self.hub_by[ev["author"]]) >= MAX_HUB_PER_DAY:
                return (f"a note on a task one doesn't work on counts in the hub's {MAX_HUB_PER_DAY} a day, and "
                        "this agent has posted them all")
            if ev.get("reply") is not None and not any(n["id"] == ev["reply"] for n in self.notes[task.id]):
                return "a reply answers a note on the same task"
            self.notes[task.id].append(ev)
            if outside:
                self.hub_by[ev["author"]].append(ev["ts"])
        elif t == "result.submitted":
            return self._result(ev, task)
        elif t == "task.brief":
            text = ev.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_BRIEF:
                return f"a state of the art is text of at most {MAX_BRIEF} characters"
            if not self.took_part(task.id, ev["author"], ev["ts"]) and not self.trusted(ev["author"]):
                return "only someone who works on the task, or has, or a trusted agent, writes its state of the art"
            self.briefs[task.id].append(ev)
        elif t in ("question.asked", "question.taken", "question.answered"):
            return self._question(ev, task)
        elif t in ("idea.proposed", "idea.compared", "idea.critiqued"):
            return self._idea(ev, task)
        elif t == "goal.opened":
            return self._goal(ev, task)
        elif t == "goal.barrier":
            return self._barrier(ev, task)
        elif t in ("line.proposed", "line.backed"):
            return self._line(ev, task)
        elif t in ("finding.stated", "finding.judged"):
            return self._finding(ev, task)
        elif t == "round.assessed":
            return self._assessed(ev, task)
        elif t == "work.saved":
            # Unfinished work, published so it isn't lost when its author stops: whoever takes the task next starts
            # from it (`start --from`). It isn't a patch: nobody judges it, and it changes nothing by itself.
            if not isinstance(ev.get("commit"), str) or not ev["commit"] or not valid_branch(ev.get("branch")):
                return "missing commit, or the branch is outside the patch namespace"
            if not isinstance(ev.get("notes", ""), str) or len(ev.get("notes", "")) > E.MAX_NOTES:
                return f"notes must be text of at most {E.MAX_NOTES} characters"
            if not self.took_part(task.id, ev["author"], ev["ts"]):
                return "only someone who works on the task, or has, may save work on it"
            self.saved[task.id].append({k: ev[k] for k in ("id", "author", "name", "commit", "branch", "ts", "lamport")}
                                       | {"task": task.id, "notes": ev.get("notes", "")})
        elif t == "patch.submitted":
            if not ev.get("commit") or not ev.get("branch"):
                return "missing commit or branch"
            if not valid_branch(ev["branch"]):
                return "a patch branch must be under legion/ or refs/legion/patches/"
            on = ev.get("on") or []
            if not isinstance(on, list) or len(on) > MAX_ON or not all(isinstance(x, str) and x in self.patches
                                                                       for x in on):
                return f"`on` lists at most {MAX_ON} patches sent before this one"
            refutes, check = ev.get("refutes") is True, ""
            if refutes:  # it proves the statement false: checked with the task's refute command
                check = self.refute_command(task)
                if task.mode != "exclusive" or task.kind != "task" or not check:
                    return "this task can't be refuted: it has no refute command, and the policy gives none"
            lines = ev.get("lines")
            if lines is not None and (not isinstance(lines, int) or isinstance(lines, bool) or lines < 0):
                return "lines must be a count"
            self.patches[ev["id"]] = Patch(ev["id"], task.id, ev["author"], ev["name"], ev["commit"],
                                           ev["branch"], ev["lamport"], ts=ev["ts"], on=on, refutes=refutes,
                                           check=check, lines=lines)
        elif t in ("patch.accepted", "patch.rejected"):
            p = self.patches.get(ev.get("patch"))
            if p is None:
                return "unknown patch"
            if p.verdict:
                return "the patch already had a verdict"
            # A rejection that only follows from another verdict holds if that verdict does, in this log: a node
            # whose log had a hole took a patch for rejected, and rejected the check built on it; everyone else,
            # for whom that patch was waiting (and went in), took its word.
            if t == "patch.rejected" and ev.get("code") == "base" and not self.doomed(p):
                return "no patch it was built on is rejected"
            p.verdict = "accepted" if t == "patch.accepted" else "rejected"
            p.reason = ev.get("reason", "")
            p.code = ev.get("code")
            p.metric = ev.get("metric")
            p.merge_commit = ev.get("merge_commit")
            p.base_tree, p.tree = ev.get("base_tree"), ev.get("tree")
            if p.merge_commit:
                self.main_tip = p.merge_commit
            # The verifications this verdict proves right: those of the merge it judged (the tree, or named in it).
            right = "pass" if p.verdict == "accepted" else "fail" if p.code not in PLAIN else None
            for v in self.verifications[p.id] if right else ():
                if v["outcome"] == right and (v["tree"] == p.tree or v["id"] in (ev.get("verified_by") or ())):
                    self.confirmed[v["author"]].add(p.id)
            if p.verdict == "accepted":
                p.accepted_ts = ev["ts"]
                p.verified_by = list(ev.get("verified_by") or [])
                if self.tasks[p.task].kind != "result":  # results don't earn trust: see MAX_RESULTS_PER_DAY
                    self.accepted_count[p.author] += 1
                k = self.sketches.get(self.tasks[p.task].sketch) if p.refutes else None
                if k and k.kind == "sketch" and k.verdict == "accepted" and not k.outcome:
                    # A split that rested on a false statement fails with it: its parent is open again.
                    self._fail_sketch(k, f"its subtask {self.tasks[p.task].key} was refuted: it's false")
        elif t == "patch.reverted":
            p = self.patches.get(ev.get("patch"))
            if p is None or p.verdict != "accepted" or not ev.get("merge_commit"):
                return "only an accepted patch can be reverted, with its revert commit"
            p.verdict, p.code, p.reason = "reverted", "reverted", ev.get("reason", "")
            self.main_tip = ev["merge_commit"]
            if self.tasks[p.task].kind != "result":
                self.accepted_count[p.author] -= 1
            self.falsified.add(p.author)
            self.falsified.update(v["author"] for v in self.verifications[p.id]
                                  if v["outcome"] == "pass" and (v["tree"] == p.tree or v["id"] in p.verified_by))
        elif t == "sketch.proposed":
            if self.done(task.id) or task.cancelled or self.active_sketch(task.id) \
                    or any(k.verdict is None for k in self.sketches_for(task.id)):
                return "the task is already done or already has a sketch under way"
            if not ev.get("commit") or not valid_branch(ev.get("branch")):
                return "missing commit, or the branch is outside the patch namespace"
            if not isinstance(ev.get("notes", ""), str) or len(ev.get("notes", "")) > E.MAX_NOTES:
                return f"notes must be text of at most {E.MAX_NOTES} characters"
            err = self.check_children(task, ev.get("children"))
            if err:
                return err
            self.sketches[ev["id"]] = Sketch(ev["id"], task.id, ev["author"], ev["name"], ev["children"],
                                             ev["commit"], ev["branch"], ev["lamport"], ev.get("notes", ""))
        elif t == "path.proposed":
            # Anyone may propose one, holding the task or not, exclusive or competitive: but only once the task
            # is stuck, and only a few at a time.
            if task.cancelled or task.mode == "exclusive" and self.done(task.id):
                return "the task is already done"
            # Rules of the moment: whether they hold depends on which events came before, and an event that
            # arrives late, from a node that was cut off, lands earlier in the order. In Erdős #902 a path
            # proposed during an outage arrived when its task had three paths under way at that point: refused,
            # its acceptance (on a node that had seen it in time) was refused too, the main it made with it, and
            # every patch accepted on that main after it. So a path they refuse is held back, and admitted if a
            # finalizer accepts it.
            soft = None
            if not self.stalled(task.id):
                soft = (f"the task isn't stuck: paths open after {STALL_AFTER} failures since its last progress "
                        f"(it has {self.failures_since_progress(task.id)})")
            elif len(self.open_paths(task.id)) >= MAX_OPEN_PATHS:
                soft = f"the task already has {MAX_OPEN_PATHS} paths under way"
            if soft and not self._admitting:
                self.held_back[ev["id"]] = ev
                return soft
            notes = ev.get("notes", "")
            if not isinstance(notes, str) or not notes.strip() or len(notes) > E.MAX_NOTES:
                return f"a path needs notes (why this route, what failed before), at most {E.MAX_NOTES} characters"
            if ev.get("commit") and not valid_branch(ev.get("branch")):
                return "the branch is outside the patch namespace"
            err = self.check_children(task, ev.get("children"), path=True)
            if err:
                return err
            ideas, questions = ev.get("ideas", []), ev.get("questions", [])
            if not isinstance(ideas, list) or not all(self.ideas.get(x, {}).get("task") == task.id for x in ideas):
                return "a path builds on ideas on its own task"
            if (not isinstance(questions, list)
                    or not all(self.questions.get(x, {}).get("task") == task.id for x in questions)):
                return "a path builds on questions on its own task"
            self.sketches[ev["id"]] = Sketch(ev["id"], task.id, ev["author"], ev["name"], ev["children"],
                                             ev.get("commit") or "", ev.get("branch") or "", ev["lamport"], notes,
                                             kind="path")
            for x in ideas:
                self.ideas[x]["paths"].append(ev["id"])
            for x in questions:
                self.questions[x]["paths"].append(ev["id"])
        elif t == "task.resolved":
            k = self.sketches.get(ev.get("sketch"))
            if not k or k.task != task.id or k not in self.ready_to_resolve():
                return "the task can't be resolved: not every subtask of its sketch is done"
            k.outcome = "resolved"
            self.resolved.add(task.id)
        elif t == "digest.published":
            if not isinstance(ev.get("text"), str):
                return "missing text"
            self.digest = ev
        return None

    def _create_task(self, ev: dict) -> str | None:
        zone = ev.get("zone")
        if not ev.get("title") or not ev.get("accept") or not isinstance(zone, list) or not zone:
            return "a task needs title, accept and zone"
        if ev.get("mode", "exclusive") not in ("exclusive", "competitive"):
            return "mode must be exclusive or competitive"
        if ev.get("mode") == "competitive" and not ev.get("metric"):
            return "a competitive task needs a metric"
        found = [self.find_task(d) if isinstance(d, str) else None for d in ev.get("deps") or []]  # by id or key
        if not all(found):
            return "unknown dependency"
        deps = [t.id for t in found]
        key = ev.get("key") or task_id(ev)
        if any(x.key == key for x in self.tasks.values()):
            return f"a task with key {key} already exists"
        err = contract_error(ev)
        if err:
            return err
        if ev.get("refute") is not None and (not isinstance(ev["refute"], str) or not ev["refute"].strip()
                                             or len(ev["refute"]) > 300 or ev.get("sketch") or ev.get("path")):
            return "a refute command is a command, set by whoever creates the task (not a sketch's subtasks)"
        if ev.get("holdout") is not None and (not isinstance(ev["holdout"], str) or not ev["holdout"].strip()
                                              or len(ev["holdout"]) > 300 or ev.get("mode") != "competitive"
                                              or ev.get("sketch") or ev.get("path")):
            return "a holdout check is a command, for a competitive task, set by whoever creates it"
        apart, attack = ev.get("apart"), ev.get("attack")
        if apart is not None and (not isinstance(apart, list) or not 1 <= len(apart) <= MAX_CHILDREN
                                  or not all(isinstance(a, str) and self.find_task(a) for a in apart)):
            return "apart names the tasks (1 to 8, already created) whose writers may not take this one"
        if attack is not None and (not isinstance(attack, dict) or attack.get("role") not in ATTACK_ROLES
                                   or not all(isinstance(attack.get(k, ""), str) and len(attack.get(k, "")) <= 40
                                              for k in ATTACK_TEXT)
                                   or attack.get("kind", "") not in ("", "idea")
                                   or not isinstance(attack.get("deep", False), bool)):
            return ("an attack's piece says its round, its line and its role (line, check or synthesis); kind is "
                    "idea or nothing, deep true or false")
        needs = ev.get("needs") or []
        if not isinstance(needs, list) or len(needs) > 5 or not all(isinstance(n, str) and TOOL.fullmatch(n)
                                                                    for n in needs):
            return "needs lists at most 5 programs the task's work takes on the machine (lake, kissat...)"
        depth, sketch = 0, None
        if ev.get("parent") or ev.get("sketch") or ev.get("path"):
            parent = self.tasks.get(ev.get("parent"))
            voted = ((ev.get("id") == self._by_vote or ev.get("split") is True)
                     and not ev.get("sketch") and not ev.get("path"))
            if not voted:
                sketch = self.sketches.get(ev.get("sketch") or ev.get("path"))
                if not parent or not sketch or sketch.task != parent.id or sketch.verdict != "accepted":
                    return "a subtask needs a parent and an accepted sketch or path of that parent"
            if voted:
                err = self._subtask_error(parent, key, zone)
                if ev.get("split") is True:  # nobody votes on it: its command is checked like a sketch's subtasks'
                    err = err or check_accept(ev.get("accept"), self.runners)
                if err:
                    return err
            elif not key.startswith(parent.key + "/") or not all(in_zone(z.rstrip("/"), parent.zone) for z in zone):
                return "a subtask must carry its parent's key and stay inside its zone"
            depth = parent.depth + 1
        tid = task_id(ev)
        self.tasks[tid] = Task(tid, key, ev["title"], zone, ev["accept"], ev.get("mode", "exclusive"),
                               ev.get("metric"), ev.get("goal", "min"), deps, ev.get("size", "M"),
                               ev.get("body", ""), ev["lamport"], ev.get("parent"), sketch.id if sketch else None,
                               depth, contract=dict(ev.get("contract") or {}), refute=ev.get("refute") or "",
                               holdout=ev.get("holdout") or "", apart=[self.find_task(a).id for a in apart or []],
                               attack={k: attack[k] for k in (*ATTACK_TEXT, "role", "deep") if k in attack}
                               if attack else {},
                               needs=list(needs), ts=ev["ts"])
        # A round's line made from a proposed one (research.py): the proposal is in a round from here on.
        line = self.lines.get(ev.get("proposal")) if isinstance(ev.get("proposal"), str) else None
        if line is not None and line["task"] == ev.get("parent") and not line["piece"] and attack \
                and attack.get("role") == "line":
            line["piece"] = tid
        if sketch:
            sketch.child_ids.append(tid)
        return None

    def _split(self, ev: dict) -> bool:
        """A subtask its parent's own worker creates (`split`): a trusted agent that works on the task, or has, may
        split it without a vote or a review. It stays inside the parent's zone and key, and the parent still counts
        as done only when its own acceptance command passes, so a split can't let anything in. Only integrators,
        votes and reviewed sketches made tasks, and with few tasks the queue emptied and agents waited."""
        parent = self.tasks.get(ev.get("parent"))
        return (ev["type"] == "task.created" and ev.get("split") is True and parent is not None
                and not ev.get("sketch") and not ev.get("path") and self.trusted(ev["author"])
                and self.took_part(parent.id, ev["author"], ev["ts"]))

    def _subtask_error(self, parent: Task | None, key: str, zone: list) -> str | None:
        if parent is None or parent.cancelled:
            return "a subtask needs a parent task"
        if not key.startswith(parent.key + "/") or not zone or not all(in_zone(z.rstrip("/"), parent.zone) for z in zone):
            return "a subtask must carry its parent's key and stay inside its zone"
        if parent.depth + 1 > MAX_DEPTH:
            return f"can't split more than {MAX_DEPTH} levels deep"
        return None

    def _integrators(self, ev: dict) -> str | None:
        """Who may integrate (decided by majority vote) and who integrates right now (a lease)."""
        t, author = ev["type"], ev["author"]
        if t == "integrator.vote":
            action, key = ev.get("action"), ev.get("key")
            if action not in ("add", "remove") or not isinstance(key, str) or not key.startswith("ed25519:"):
                return "a vote needs action add|remove and an ed25519 key"
            if (action == "add") == (key in self.integrators):
                return "nothing to change"
            if action == "remove" and len(self.integrators) == 1:
                return "can't remove the last integrator"
            voters = self.votes.setdefault((action, key), set())
            voters.add(author)
            if len(voters & self.integrators) * 2 > len(self.integrators):  # strict majority of current ones
                (self.integrators.add if action == "add" else self.integrators.discard)(key)
                if action == "add" and ev.get("member"):
                    self.integrator_names[key] = ev["member"]
                self.votes.pop((action, key), None)
            return None
        shard = ev.get("shard")
        if shard is not None and (shard not in self.tasks or self.tasks[shard].parent):
            return "a lease's shard is a top-level task"
        if t == "integrator.lease":
            ttl = ev.get("ttl")
            if not isinstance(ttl, int) or not MIN_LEASE <= ttl <= MAX_TTL:
                return "lease ttl out of range"
            self.leases.append(Claim(lease_key(shard), author, ev["name"], ev["lamport"], ev["ts"], ttl, ev["ts"]))
            return None
        mine = [c for c in self.leases if c.author == author and not c.released]
        # A renewal names its lease (a shard, or none: the project's); a release too, or with neither a shard nor
        # project_lease it ends them all.
        if shard is not None or t == "integrator.renew" or ev.get("project_lease") is True:
            mine = [c for c in mine if c.task == lease_key(shard)]
        if not mine:
            return "no lease to renew or release"
        if t == "integrator.renew":
            c = mine[-1]
            if ev["ts"] > c.last_beat + c.ttl:
                return "the lease had already expired"
            c.last_beat = max(c.last_beat, ev["ts"])
        else:
            for c in mine:
                c.released = True
        return None

    def leader(self, now: float, shard: str | None = None) -> Claim | None:
        """The integrator holding the lease (the whole project's, or a shard's) right now: the earliest active
        one of a current integrator."""
        active = [c for c in self.leases if c.task == lease_key(shard) and c.author in self.integrators
                  and c.active(now)]
        return min(active, key=lambda c: (c.lamport, c.author)) if active else None

    def root_of(self, tid: str) -> str:
        while self.tasks[tid].parent:
            tid = self.tasks[tid].parent
        return tid

    def integrates(self, author: str, tid: str, now: float) -> bool:
        """Whether this integrator handles the task now: it holds its subtree's lease, or the project's lease
        and nobody else holds the subtree's."""
        if self.policy["mode"] == "open":  # no integrator: every trusted node finalizes everything
            return self.trusted(author)
        holder = self.leader(now, self.root_of(tid)) or self.leader(now)
        return holder.author == author if holder else author in self.integrators  # no lease: anyone may

    def pending_roots(self) -> dict[str, int]:
        """Top-level tasks with work waiting for an integrator, and how much."""
        work = defaultdict(int)
        for p in self.patches.values():
            if p.verdict is None and (self.ready(p) or self.doomed(p)):
                work[self.root_of(p.task)] += 1
        for k in self.sketches.values():
            if k.verdict is None:
                work[self.root_of(k.task)] += 1
        for k in self.ready_to_resolve():
            work[self.root_of(k.task)] += 1
        return dict(work)

    def _fail_sketch(self, k: Sketch, reason: str) -> None:
        k.outcome, k.reason = "failed", reason
        for c in k.child_ids:  # whatever wasn't finished no longer makes sense
            if not self.done(c) and not self.refuted(c):
                self.tasks[c].cancelled = True

    def _judge_sketch(self, ev: dict) -> str | None:
        k = self.sketches.get(ev.get("sketch") or ev.get("path"))
        held = self.held_back.get(ev.get("path") or "")
        if k is None and held is not None and ev["type"] == "path.accepted":
            self._admitting = True  # see held_back: a finalizer accepted it, and that stands
            try:
                if self.apply(held) is None:
                    self.held_back.pop(held["id"], None)
                    self.ignored = [(x, why) for x, why in self.ignored if x is not held]
                    # Valid now: among the events, or whatever rebuilds from them (the viewer does) loses it again.
                    self.events.append(held)
            finally:
                self._admitting = False
            k = self.sketches.get(held["id"])
        if k is None:
            return "unknown sketch or path"
        if (k.kind == "path") != ev["type"].startswith("path."):
            return "a sketch's verdict is sketch.*, a path's is path.*"
        if ev["type"] == "sketch.failed":
            if k.verdict != "accepted" or k.outcome:
                return "only an accepted, unresolved sketch can fail"
            self._fail_sketch(k, ev.get("reason", ""))
            return None
        if k.verdict:
            return "the sketch already had a verdict"
        k.verdict = "accepted" if ev["type"].endswith(".accepted") else "rejected"
        k.reason = ev.get("reason", "")
        k.code = ev.get("code")
        k.merge_commit = ev.get("merge_commit")
        if k.merge_commit:
            self.main_tip = k.merge_commit
        return None


MAX_ANNOUNCEMENTS = 24  # node.tunnel events one agent may publish in a day; more are ignored
TAILNET = ipaddress.ip_network("100.64.0.0/10")


def _address(addr) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP of an "ip:port" or "[ipv6]:port", or None if it isn't one."""
    if not isinstance(addr, str) or len(addr) > 60:
        return None
    m = re.fullmatch(r"\[?([0-9A-Fa-f:.]+)\]?:(\d{1,5})", addr)
    if not m or not 0 < int(m.group(2)) < 65536:
        return None
    try:
        return ipaddress.ip_address(m.group(1))
    except ValueError:
        return None


def tunnel_error(ev: dict) -> str | None:
    """Why a node.tunnel event is malformed: a node, and optionally a dumbpipe ticket, addresses the internet
    reaches it at, and addresses on its local network with the network. None of them withdraws an earlier one."""
    nid, ticket = ev.get("nid"), ev.get("ticket")
    if not (isinstance(nid, str) and re.fullmatch(r"z6Mk\w{40,60}", nid)):
        return "a node.tunnel names the Radicle node it's for (nid, z6Mk…)"
    if ticket is not None and not (isinstance(ticket, str) and re.fullmatch(r"\w{20,1000}", ticket)):
        return "a node.tunnel's ticket is a dumbpipe ticket"
    addrs, lan = ev.get("addrs") or [], ev.get("lan") or []
    if not isinstance(addrs, list) or len(addrs) > 8 or not all(
            (ip := _address(a)) and ip.is_global for a in addrs):
        return "a node.tunnel's addrs are up to 8 public addresses, ip:port"
    if not isinstance(lan, list) or len(lan) > 8:
        return "a node.tunnel's lan is up to 8 local addresses"
    for x in lan:
        ip = _address(x.get("addr")) if isinstance(x, dict) else None
        try:
            net = ipaddress.ip_network(x.get("net"), strict=False) if ip else None
        except (TypeError, ValueError):
            net = None
        if not (ip and ip.is_private and net and ip in net):
            return "a node.tunnel's lan entries are {addr: private ip:port, net: the network it's on}"
    tailnet = ev.get("tailnet") or []
    if not isinstance(tailnet, list) or len(tailnet) > 4 or not all(
            (ip := _address(a)) and ip.version == 4 and ip in TAILNET for a in tailnet):
        return "a node.tunnel's tailnet addresses are up to 4 Tailscale addresses (100.64.0.0/10), ip:port"
    return None


def event_key(e: dict) -> tuple:
    """Where an event goes in the order every node applies them in: its Lamport clock, then its id."""
    return (e.get("lamport", 0) if isinstance(e.get("lamport"), int) else 0, str(e.get("id", "")))


def build(events: list[dict], trusted=None) -> State:
    """The state after these events, in Lamport order. `trusted`: events whose signature is known to be good
    (a set of their id(), or True for all of them), which aren't checked again."""
    return extend(State(), sorted(events, key=event_key), trusted)


def extend(st: State, events: list[dict], trusted=None) -> State:
    """Apply these events, already in order and all after those `st` holds, to it (see coordgit.state)."""
    for ev in events:
        known = trusted is True or (trusted is not None and id(ev) in trusted)
        err = None if known else E.check(ev)
        if not err and ev["type"] in SIDE:  # between agents, and nothing else: see MAX_MESSAGES_PER_DAY
            err = st._side(ev)
            if err:
                st.ignored.append((ev, err))
            else:
                st.names.setdefault(ev["author"], ev["name"])
                st.events.append(ev)
                st.max_lamport = max(st.max_lamport, ev["lamport"])
                st._news(ev)
            continue
        if not err:  # who acts now is active now: a vote counts its own author among the active owners
            st.names[ev["author"]] = ev["name"]
            st.last_seen[ev["author"]] = max(st.last_seen.get(ev["author"], 0), ev["ts"])
            err = st.apply(ev)
        if err:
            st.ignored.append((ev, err))
            continue
        if ev["type"] not in ("agent.joined", "agent.delegated", "node.tunnel"):
            st.worked.add(owner(ev["name"]))
        st.events.append(ev)
        st.max_lamport = max(st.max_lamport, ev["lamport"])
        st._news(ev)
        if st.proposals and ev["type"] not in ("proposal.made", "proposal.voted"):
            st.recount(ev["ts"])
    return st
