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
7. **The goal is saved before its task.** Of two set with one ID at the same moment, one wins
   and the task is made from its record. The task came first at the start, and one caller's goal
   ran on the other's schedule. A policy that refuses the task has the goal deleted again. A goal
   whose task is missing gets one from the next look.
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
28. **An answer is about one call, with its arguments.** A yes about Ben's email said nothing of
    the one to Ada that was lost, and counted as an answer for it (the review of 2026-12-29).
29. **What the runtime keeps in a task's metadata starts with `omnicoreagent.`** The rest is
    the app's: a task that had a `goal_id` of its own was taken for a goal's.
30. **The rules for goals are left out of a policy's hash** when they are the built-in ones, so
    that a task saved under 0.8.2 still runs under the policy it was saved with.
31. **A goal that waits says for what** (`goal.reason`), whatever holds it, and a change of policy
    or a crash never leaves one that nobody can have go on.
32. **A goal's budget covers its named sub-agents**, as it covers spawned ones.
33. **What somebody stopped stays stopped.** The agent is refused the same goal in the same work,
    and hears of the stop. In other words it can't be told from new work.
34. **What a person said to a goal is on its record,** the latest 20. The conversation's window
    forgot it after a few wake-ups.
35. **Deleting is a person's right and a separate call** (`goals.delete`, `delete_all`). The
    agent has the conversation, so it is made where the agent is registered.
36. **Names are taken as given** in Python, where your own code is asking, and on a server
    without `identify=`.
37. **A lost call in other words is asked about again.** The model rarely repeats a call letter
    for letter: after a no, "Hello Ada" went out in place of "Hi Ada". Arguments are compared by
    value and by their words, and what other work shares with the lost call says nothing. It is
    a guess, told as one in the docs. Only a tool's `check` knows.
    A guess may cost a person a question, never drop work: where nobody is asked (`skip`), only
    the lost call and the first other one are refused, as on 0.8.2, and a check that said yes is
    asked about the next one too.
38. **One side goes on with a run that waited.** A client's `agent.resume` takes it back from the
    queue, or is told that a worker has it. Either one marks where the run stands for the other.
    That holds after a crash and a deadline as well, and a cancel in between ends the run.
39. **A deletion says what it left** (`GoalNotDeletedError`), and one goal that can't be deleted
    never keeps the others. Files that the agent made are its work, and stay.
40. **A no about a lost call lasts for a goal, and for one run of a plain task.** A recurring task
    does the same work again on purpose, and a no that lasted would end it for good.
41. **A client's try is a try.** When `agent.resume` of a background run fails or passes the
    deadline, the task's retry policy decides, as for a worker. It ended the run for good, where
    0.8.2 had retried (2026-12-30).
42. **A no can be taken back by a person, never by the agent** (`goals.settle_call`). Somebody has
    looked and says whether the lost call happened. That also ends `ask_always`, the mode that
    asks about every other call of the tool and guesses nothing.
43. **A run in which no tool call worked counts as failed** for `pause_after_failures`. One success
    clears it, so an agent that tries and finds another way is left alone.
44. **A stopped goal that is deleted leaves a hash of its outcome**, in the work it was set in. A
    person's stop held only as long as the record did. A person who asks to be forgotten
    leaves nothing, and in a conversation nothing is kept.
45. **What was done is told by the runtime, not by the agent's memory of it.** A goal's run is shown
    every call that worked in an earlier run after that run's last saved note. An hour with faults had 9 of 15,406 actions
    done twice: the note about them was lost to a dropped connection or a failed model, in runs that
    also completed (2026-12-30). A later note doesn't stand for an earlier one that wasn't saved.
46. **The outcome comes before the failures.** The checks run before a third failure stops a goal.
47. **Only a person ends a run for good.** A worker that is frozen, loses its lease or shuts down
    leaves the record `interrupted`.
48. **Saying what came of a lost call is an approval**, and over HTTP needs `can_approve`.
49. **One run at a time is the store's to keep.** The look for another active run and the write of
    the new one are one step: a row lock in SQL, a short hold on the task in MongoDB, a script in
    Redis. An hour with faults had 4 of 8,687 actions done twice, all by a schedule and a message
    that each queued a run within 5 ms (2026-12-30). Neither hold lasts. A server that freezes
    with a task in its hands costs the others a second each time it is that task's turn on
    PostgreSQL, and 5 seconds in all on MongoDB.
50. **An app's functions get threads of their own, and whatever they raise is an ordinary error.**
    A goal's check that hangs is not called again for that goal until it is back. A plain tool that
    hangs still uses the shared pool, as in 0.8: a tool needs a timeout of its own.
51. **What isn't shown is said.** A run is shown the latest notes, is told how many older ones there
    are, and can look in them (`goal_status(notes=)`). In a trial with one invitation a wake-up, the
    first ones were gone from view after ten, without a word, and went out again (2026-12-30).
52. **A deploy costs a plain task no more than a crash does.** Its run failed at a shutdown since 0.8,
    or started over. It goes on now, as a goal's does, with three exceptions. A run that a script executes
    itself, with no worker, ends as before: queued again, it had every later run of the script
    skipped. A run of an agent class with a `run` of the app's ends too: it charged a customer twice in a
    review. So does one without a record (2026-12-30).
53. **No answer is not an empty answer.** A memory store that couldn't be read gave a run an empty history, and
    the agent began from nothing. The run fails instead. The same holds for a run's record: it is
    known, not kept by this store, or unreadable just now, and only the last is waited for.
54. **Old tool results stay until somebody gives a number.** `retention_days` said 7 and removed nothing
    since the first version, so making the 7 work would delete results that people count on, for good.
    What can't be shown to be over, or to be this agent's, stays.
55. **A tool call's ID is the run's own.** Some models number their calls from zero in every answer. The
    record of an earlier `call_0` then stood for a later one, in 10 of 10 runs. A used ID gets a suffix.

### Learning (approved 2026-12-30)

56. **A lesson has to beat a test, and a person says yes.** Off until a developer gives a function that
    judges a run and a budget. `ask_a_person=False` leaves out the person, never the test.
57. **The test is one finished run, done again as practice.** A goal can't be run twice. Every tool call
    is answered from the saved ones before anything of it starts, and the executor refuses one that comes by
    another way. An agent object of its own runs it: in-memory records, no hooks, no trace.
58. **Better means more than luck gives.** Labels are swapped within each piece of work, in every way there is:
    p at most 0.05, and no work that always went right now always goes wrong. Simulated on this rule for an
    agent that is right 60% of the time on every piece, ten pieces twice each keep 2% of useless lessons and find 41% of
    those that add 25 points; 12% where some work always fails and the rest never does. Averages alone kept one
    useless lesson in three. The runs without a lesson are dropped once one has passed: a lucky set would pass the next too.
59. **Half of a test's work is work the lesson wasn't taken from.** Otherwise it learns the answers.
60. **Real runs are watched with a stricter bar** (0.01, looked at after 10, 20, 40, 80 and 160 runs), because each look is
    another chance for luck to take a good lesson back. Only the latest lesson is compared, with the runs that had all the
    others: on one bad afternoon all three lessons of a test agent were taken back at once.
61. **Lessons are kept in the task store, one record for each agent.** The design had files in the workspace. Servers share a
    database more often than a disk, and one record with a version can't be half written. The developer's own skills stay
    in the repository, and win when a name is the same.
62. **A run ends with the lessons it began with,** also after an undo or a restart: its record names them, with their versions.
63. **Never about a person.** Two users at least where runs have a user ID. Names, addresses, numbers and links from those
    runs are refused, as far as a rule can tell them. The runtime keeps run IDs and scores: who a run was for is read from
    its record, and no digest of a user ID is kept, since a guessed email address would match it.
64. **Words, no scripts.** What an agent writes as a program is the app's to review, as any code is.
65. **A lesson is written from what goes wrong with the lessons of today.** Older failures may be put right already. Each run
    is read once: shown the same six again, the model writes the same again, for the same money.
66. **A test belongs to the agent it began with,** and to all of its tools. After a deploy that changed the agent it starts over;
    without an MCP server it waits.
67. **Judging is nobody else's trouble.** Runs are judged after the answer was given, a few at a time, in no budget and no context of
    the run (`background/lesson_judging.py`). What was judged is kept until it's saved: a judge can cost money, and a store that
    was away had 200 runs judged again at each try. A record that can't be read or a judge that fails holds up no other run. A run
    that the judge itself makes isn't judged.
68. **The claim is given up in the step that saves the lesson.** Given up first, another server wrote a second one (2026-12-30).

## What a crash can leave, and what puts it right

| The process dies | Then |
|---|---|
| after the goal is saved, before its task is made | the next look makes the task |
| after a rejection, a resume or a new end date, before the schedule goes on | the next look has it go on |
| after some of the goals under one were resumed | the next resume brings back the rest |
| after the goal is saved, before its schedule is moved up | it wakes at its first regular check |
| during a run | the run is recovered from its checkpoint, as any background run |
| during a run, frozen or shut down and not killed | the same, by the next worker or by itself once it wakes. The run of a plain task too, except for a script without a worker or an app's own `run` |
| shut down while the memory can't be read | the run goes back to the queue, and the next worker waits for its record |
| shut down between taking a run and its agent's first step | it goes back to the queue as it was, with the answer a person gave. A client may finish it there |
| shut down, and the next server has another memory | the run starts over if it had changed nothing yet. Otherwise it fails and says why, also with retries left: from the first step it would repeat what it did |
| killed between taking a run and its agent's first step | that run fails, and the next wake-up does the work: a missing record could also mean another server's memory |
| after a call worked, before the agent recorded it | the next run is told of the call |
| after the agent has finished, or asked, before the run says so | the run is finished with that answer, or waits with that question |
| the deadline passes, or a worker shuts down, just after the agent has finished or asked | the same: the agent's record decides, not the attempt |
| the same, but the agent's class is the app's and does something after ours | the app's error or deadline counts: the run fails, or is retried if it had changed nothing |
| the record of an earlier run can't be read when a run starts | the run waits, and fails after 10 seconds; without it, the wake-up note could miss something that was done |
| the record can't be read when a run is tried again | the try waits, and fails after 10 seconds; it doesn't begin |
| an attempt fails before its first step | the run goes back to the queue with what it waited for |
| the memory can't be read when a run is taken back | the run waits for it. If only this run's record can't be read, the run fails and says so |
| during the test of a lesson | the next worker goes on from the last piece of work that was saved |
| after a run ended, before its score is saved | that run isn't learned from |
| after a run, before its goal is brought up to date | the next run reads the same record and runs the checks first |
| after a goal ends, before its schedule is paused | the next run sees that the goal is over, does not run, and pauses the schedule |
| after a stop is saved, before the runs are cancelled | a run is recovered, sees the stop when it is claimed, and does not run |
| after a goal is stopped, before those under it | the next look stops them, for the same stop |

## Order

Fixes; memory between runs; goals; one stop, before an agent can plan for itself; the
agent's own wake-ups and goals; telling the app; messages; pausing after failures.
