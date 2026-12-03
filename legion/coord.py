"""Agents coordinating among themselves on a goal: who is on which front, which side of it each one holds, and
telling the ones whose work a result touches.

In Erdős #902 three agents worked one goal for days, and a coordinator outside legion relayed between them: it told
each one who held the lower bound and who the construction, forwarded one's result to another when it changed that
one's plan, and warned them when two were about to do the same thing. These are the pieces that let them do it
themselves:

- `front <goal>` shows who works which front now, and how (it holds the front, a round's line on it, a line proposed
  for it, a finding stated on it lately); `front <goal> claim <front> --direction lower --what "..."` says which side
  this agent takes, for a few hours (State.owners), so the others are warned before they start the same thing.
- `send <agent | @owner | task | front:NAME> "..." --plan` marks a message as one that changes its readers' plan:
  those come first, and are said so, wherever an agent is handed its messages (status, context, the inbox).
- `finding add` names the other agents at work whose fronts or findings the new finding touches, and `--tell` sends
  it to them.
"""

import time

from . import state as S
from .ctx import Ctx, Fail

HOW = {"owns": "holds it", "line": "on a round's line", "proposed": "line proposed", "finding": "finding lately"}
RECENT = 24 * 3600  # the messages status shows: the ones that reached this agent in the last day


def _until(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def who_text(st: S.State, goal: S.Task, me: str, now: float, most: int = 24) -> str:
    """Who works which front of a goal now, a line each, the fronts held first: "" if nobody does."""
    rows = st.workers(goal.id, now)
    if not rows:
        return ""
    out = [f"WHO IS ON WHAT on {goal.key} (`python -m legion front {goal.key}`; before you start on a front someone "
           "holds, talk to them: `python -m legion send <name> \"...\"`):"]
    for r in rows[:most]:
        side = f" [{r['direction']}]" if r["direction"] else ""
        you = " (you)" if r["author"] == me else ""
        until = f", until {_until(r['until'])}" if r.get("until") else ""
        out.append(f"  {r['front']}{side}: {r['name']}{you}, {HOW[r['how']]}{until}: {_cut(r['what'], 140)}")
    if len(rows) > most:
        out.append(f"  … and {len(rows) - most} more")
    return "\n".join(out)


def _cut(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def messages_for(st: S.State, author: str, name: str, now: float, within: float = RECENT) -> list[dict]:
    """The messages that reached this agent in the last `within` seconds, those that change its plan first, the
    newest first within each."""
    rows = [i for i in st.inbox(author, name, now) if i["kind"] == "message" and now - i["ts"] <= within]
    return sorted(rows, key=lambda i: (i.get("weight") != "plan", -i["lamport"]))


def for_you_text(st: S.State, author: str, name: str, now: float, most: int = 8) -> str:
    rows = messages_for(st, author, name, now)
    if not rows:
        return ""
    out = ["MESSAGES FOR YOU (last 24 h; those that change your plan first. `python -m legion send <name> \"...\"` "
           "answers one):"]
    for i in rows[:most]:
        mark = "CHANGES YOUR PLAN" if i.get("weight") == "plan" else "fyi"
        task = st.tasks.get(i.get("task"))
        out.append(f"  [{mark}] {i['from']}{f' on {task.key}' if task else ''}, {time.strftime('%d %b %H:%M', time.localtime(i['ts']))}: "
                   f"{_cut(i['text'], 300)}")
    if len(rows) > most:
        out.append(f"  … and {len(rows) - most} more (`python -m legion inbox --all`)")
    return "\n".join(out)


def goals_text(st: S.State, me: str, now: float) -> str:
    """Who is on what, for every open research goal somebody works now."""
    from . import research
    return "\n\n".join(x for x in (who_text(st, g, me, now) for g in research.open_goals(st, me)) if x)


def overlap_text(st: S.State, goal: S.Task, me: str, front: str, now: float) -> str:
    """The warning for an agent about to work a front others hold or work: "" if nobody else does."""
    rows = [r for r in st.workers(goal.id, now) if r["front"] == front and r["author"] != me]
    if not rows:
        return ""
    names = ", ".join(sorted({r["name"] for r in rows}))
    return (f"WATCH OUT: {front} on {goal.key} is already worked by "
            + "; ".join(f"{r['name']} ({HOW[r['how']]}"
                        + (f", {r['direction']}" if r["direction"] else "")
                        + f": {_cut(r['what'], 120)})" for r in rows[:4])
            + f". Before you go on, make sure you're not doing the same thing: tell them what you'll do "
            f"(`python -m legion send {rows[0]['name']} \"...\"`), or take another side or front. {names} "
            "can see what you record.")


def touch_text(st: S.State, goal: S.Task, me: str, rows: list[dict], fid: str, told: bool) -> str:
    """After a finding: whose work it touches, and how to tell them."""
    if not rows:
        return ""
    who = "\n".join(f"  {r['name']}: {r['why']}" for r in rows)
    names = " ".join(r["name"] for r in rows)
    if told:
        return f"It touches the work of other agents at work, and was sent to them:\n{who}"
    return (f"It touches the work of other agents at work:\n{who}\nIf it changes what they're doing (it refutes "
            f"their route, proves what they need, or does what they're about to do), tell them now: `python -m legion "
            f"send {names.replace(' ', ',')} \"finding {fid[:8]}: ...what it means for you\" --plan` (without --plan "
            "if it's only worth knowing); `finding add ... --tell` does it as you record one.")


def cmd_front(args):
    from .cli import out
    c = Ctx(sync=not args.no_sync and args.action != "list")
    t, now = c.task(args.task), time.time()
    if args.action == "list":
        rows = c.st.workers(t.id, now)
        out(args, {"task": t.key, "workers": rows},
            who_text(c.st, t, c.me, now, 10**6)
            or f"Nobody works a front of {t.key} now. `python -m legion front {t.key} claim <front> --direction "
               "<side> --what \"...\"` says which you take.")
        return 0
    if not args.front:
        raise Fail(f"`python -m legion front {t.key} {args.action} <front> ...`", 2)
    front = args.front
    if args.action == "release":
        if c.me not in c.st.owned.get((t.id, front), {}):
            raise Fail(f"you don't hold the front {front} of {t.key}", 3)
        c.emit("front.claimed", task=t.id, front=front, released=True)
        c.sync()
        print(f"You let go of the front {front} of {t.key}.")
        return 0
    what = (args.what or "").strip()
    if not what:
        raise Fail("say what you'll do on it: --what \"...\" (the others read it before they start on it)", 2)
    side = (args.direction or "").strip()
    same = [ev for ev in c.st.owners(t.id, now, front) if ev["author"] != c.me
            and (not side or not ev.get("direction") or ev.get("direction") == side)]
    if same and not args.share:
        ev = same[0]
        raise Fail(f"{ev['name']} holds the front {front}"
                   + (f" ({ev['direction']})" if ev.get("direction") else "")
                   + f" of {t.key} until {_until(ev['ts'] + ev.get('hours', S.FRONT_HOURS) * 3600)}: "
                   f"{_cut(ev['text'], 200)}\nTake another side (--direction) or front, or agree with them first "
                   f"(`python -m legion send {ev['name']} \"...\"`) and take it with --share.", 3)
    warn = overlap_text(c.st, t, c.me, front, now)
    c.emit("front.claimed", task=t.id, front=front, text=what, hours=args.hours,
           **({"direction": side} if side else {}))
    c.sync()
    print(f"You hold the front {front}{f' ({side})' if side else ''} of {t.key} for {args.hours:g} h: whoever "
          "proposes a line, claims or states a finding on it is told it's yours. Renew it the same way; "
          f"`python -m legion front {t.key} release {front}` lets go of it.")
    if warn:
        print(warn)
    return 0


def add_parser(sub) -> None:
    s = sub.add_parser("front", help="who works which front of a goal now; claim a direction so the others know "
                                     "(`help talk`)")
    s.add_argument("task", help="the goal")
    s.add_argument("action", nargs="?", default="list", choices=["list", "claim", "release"])
    s.add_argument("front", nargs="?", help="the front: a short key, as lines and findings name them")
    s.add_argument("--direction", help="which side of it you take: lower, upper, construction...")
    s.add_argument("--what", help="what you'll do on it, in a sentence or two")
    s.add_argument("--hours", type=float, default=S.FRONT_HOURS, help=f"how long you hold it (at most "
                                                                       f"{S.MAX_FRONT_HOURS}; default {S.FRONT_HOURS})")
    s.add_argument("--share", action="store_true", help="take it although another agent holds the same side")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-sync", action="store_true")
    s.set_defaults(func=cmd_front)
