# Goals and control: work that lasts longer than one run

Status: approved in layers by the maintainer on 2026-12-29. Built as small pull
requests, shipped in one release. This records what was decided and why, for whoever
changes it next.

OmniCoreAgent is a runtime for any kind of agent. Nothing here is for one kind only: a
persistent agent, a support desk and a kitchen app use the same pieces, and an agent that
uses none of them works as before.

## What was missing

Found by building a small persistent agent on 0.8.2 (2026-12-29) as an outside developer
would. It took 83 lines of code of its own to carry one small goal safely through a crash.

| Gap | What happened |
|---|---|
| Lost actions are forgotten | An email went out, the process died, the next wake-up sent it again: 20 of 20 |
| No goal | Nothing held the target, the progress or the end |
| The agent can't plan its own wake-up | A tool that planned two more each time made 49 tasks in 8 seconds |
| No single stop | Everything was paused while a run was busy; 6 seconds later there were 5 runs |
| Messages get lost | A message to a busy task was recorded as skipped |
| Nobody is told | Each app had to write its own listener for a waiting question |
| Failures repeat quietly | A tool that hung sent 7 emails in 14 seconds, and the schedule went on |
| A wake-up doesn't know why it woke | Not told the trigger, the lateness, or that the last run failed |

## Decisions

1. **One entry point.** `manager.goals` sets a goal, shows what is done and what is left,
   and settles results, for your code, for a person (`created_by=`) and for the agent. The
   HTTP routes and the agent's tools call the same functions.
2. **The outcome judges the agent.** An outcome is a list of results, so "done" and "left"
   come from it and are not a sentence somebody wrote.
3. **Who decides is settled when the goal is set.** A check function where there is one;
   otherwise whoever set the goal accepts or rejects the evidence. Never the agent that
   works on it.
4. **The bar doesn't move by itself.** Only the person who set a goal, or your code, can
   change it. The earlier version stays on the record.
5. **A goal is its own record, not more fields on a task.** Task records refuse unknown
   fields, so a new field would break an older worker on the same database.
6. **Saves are version-checked.** A save succeeds only over the version that was read.
7. **The task is made before the goal is saved.** A policy that refuses the task leaves no
   goal behind. A task whose goal is missing runs nothing. A goal whose task is missing
   gets one from the next look.
8. **Plain tasks opt in** to memory between runs (`remember_between_runs=True`), so an
   upgrade changes no prompt and starts asking nobody.
9. **A stop is a saved mark, read where work starts.** Cancelling alone leaves a gap: a run
   in progress plans more work after everything was paused. So the mark is saved first, and
   read when a schedule is due, when a run is claimed, and before each tool call.
10. **An agent's stop is its own record.** On the agent's spec, the next start of the
   program would erase it, because it registers the agent again.
11. **A stop is never put to the policy.** A rule that asks about background work would
   leave the stop waiting for an answer.
12. **Stopping a goal stops the goals under it,** and so does its end. Resuming it brings back
   the ones its stop stopped, not one that was stopped on its own.
13. **One next wake-up, on the goal's record.** Not a task for each: a tool that made tasks
   made 49 in 8 seconds. The regular check stays, for an agent that forgets to ask.
14. **An agent sets goals only where your code lets it** (`creates_goals=`), and never judges
   them. It can't name a check either: it could pick an easy one.
15. **The number of open goals is counted for a whole piece of work**, a conversation, a task
   or everything under one goal. Counted for each goal, five under five would be 25.
16. **A goal set in background work waits for the shortest gap** before its first run.
   Otherwise an agent that stops one goal and sets another gets around the limit.
17. **The capability is `goal.wakeup.set`, not `background.wakeup.set`** as first designed:
   existing policies ask about `background.*`, and would ask a person at every wake-up.
18. **Failures are counted from the saved runs,** not in memory, so a restart doesn't start
   the count again. A resume does. A goal that keeps failing is `stopped`, not a second kind
   of pause, so there is one way to have it go on.
19. **News is saved before the state it is about,** and checked against that state when it is
   delivered. Saved after, a crash in between would lose it; one that turns out to be about
   nothing is dropped.
20. **Telling is not answering.** `on_attention` returns nothing that counts. An approval, a
   budget and a goal each have one call that records who decided.
21. **A run fetches its messages; nobody pushes them.** The sender doesn't need to know which
   run is live or in which process. The run reads the task's messages at each step boundary, puts
   their ids on its own record, and marks them as read after that.
22. **Words are never an answer.** A message can't approve, grant or accept, whatever it says.
   Otherwise an email that an agent forwards to itself could.
23. **No message queue-jumps.** The design had runs started by a person go first. That needs a new
   column on every store's runs table, so `workers=` does the job instead.
24. **A session belongs to the first user who uses it.** The runtime keeps the pair and nothing
   else about the person (the maintainer, 2026-12-29: managing each user's memory would turn a
   runtime into an application).
25. **Tools read the user from the run** (`run_context()`), never from an argument the model
   fills in.
26. **Over HTTP the app says who is asking**, with one function (`OmniServe(identify=)`).
    What a person reaches is one table, and a route missing from it is for staff, so a route
    added later is closed until somebody decides whose it is.
27. **Approving and setting goals are asked for** (`can_approve`, `can_set_goals`). The person
    a customer agent talks to is rarely who should approve its refunds, and a goal spends for
    weeks.
28. **Names are taken as given** in Python, where your own code is asking, and on a server
    without `identify=`.

## What a crash can leave, and what puts it right

| The process dies | Then |
|---|---|
| after the task is made, before the goal is saved | the task's run finds no goal and is not run |
| after the goal is saved, before its schedule is moved up | it wakes at its first regular check |
| during a run | the run is recovered from its checkpoint, as any background run |
| after a run, before its goal is brought up to date | the next run reads the same record and runs the checks first |
| after a goal ends, before its schedule is paused | the next run sees that the goal is over, does not run, and pauses the schedule |
| after a stop is saved, before the runs are cancelled | a run is recovered, sees the stop when it is claimed, and does not run |
| after a goal is stopped, before those under it | the next look stops them, for the same stop |

## Order

Fixes; memory between runs; goals; one stop, before an agent can plan for itself; the
agent's own wake-ups and goals; telling the app; messages; pausing after failures.
