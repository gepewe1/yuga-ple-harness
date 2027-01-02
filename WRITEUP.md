# Never Score a Preventable Zero: A Verifier-First Harness Built and Measured on Free Infrastructure

## Summary

The cheapest points in long-horizon agent evaluation are the zeros you never
score. In PLE, a crash, a timeout without a `done` frame, or a deliverable
written to the wrong path scores 0.0 — the same as not attempting the task.
We built a small verifier-first harness around that observation: ground on
the workdir, force a deliverable/constraint checklist before acting, bound
context aggressively, verify before finishing, salvage a deliverable on
every exit path, and always end with a `done` frame so partial work grades.

We developed and measured it entirely on free infrastructure: GitHub Actions
runners (4 vCPU / 16 GB) and a hosted open-weight model (`glm-5.2` via an
OpenAI-compatible endpoint) for dev runs. Of the 29 public dev tasks, 13
completed with exported artifacts (the 12 `checks`-graded tasks plus
`foundation-strategy`); 2 `checks-judge` tasks produced no artifacts because
the external judge endpoint did not answer; 14 rubric/world tasks were not
run and score 0, stated plainly. Per-task scores, tokens and the mean over
all 29 tasks are recorded in `artifacts-summary.json` in the repository,
generated from the run's own `results.json` files at collection time.
[INSERT mean-over-29 from artifacts-summary.json before submitting.]

## System and architecture (Figure 1)

The harness is a WebSocket server (`serve.py`, protocol v1) and a single
agent loop (`agent.py`, original code, not a wrapped CLI agent). Five
phases: **Ground** lists the task workdir before the first model call.
**Plan** forces an explicit deliverable/constraint checklist extracted from
the instruction, including exact deliverable paths. **Act** runs the tool
loop over the evaluator bridge (`exec`, `read_file`, `write_file`, `http`
for task MCP servers), truncating tool outputs head-and-tail and digesting
old results so context growth is bounded. **Verify**: when the model calls
`finish`, a finish guard first checks that a new file exists at an exact
deliverable path; missing deliverables are rejected and the model is told
precisely what is absent. **Finish/salvage**: every exit path — done,
cancel, error, turn or time budget — ends with a `done` frame; if no
deliverable exists, salvage copies the best agent-written file to the exact
deliverable path (building a valid zip when the deliverable is a zip), so
partial work is graded instead of discarded. Every model call emits a
`usage` frame. Turn cap for dev runs was 30; the declared Stage-2 model is
`google-cloud/gemini-3.1-pro-preview`, while dev artifacts were generated
with `openai-compatible/glm-5.2`, switched back before committing, as the
rules allow.

## Failure analysis (Figure 3)

Our dev history is a catalogue of protocol failures, each fixed and
regression-tested with stub trajectories before the next run:

1. **Deliverable-path parsing.** Instructions name deliverables in markdown
   backticks (`` `output/submission.zip` ``). Our path extractor initially
   captured the trailing backtick, failed its own extension test, and
   discarded the path — so the finish guard and salvage silently never
   fired, and two probe runs exported empty artifacts despite the agent
   writing real work. Synthetic stub tests had passed because they lacked
   backticks. Fix: exclude backticks in both path regexes; stubs now use
   the original instruction text verbatim.
2. **Relative paths and stale stubs.** Deliverables named only relative to
   the workdir, and pre-existing stub files, both defeated naive existence
   checks. Fix: resolve relative paths against the workdir and require
   mtime newer than session start.
3. **Invalid salvage.** Copying a `.py` file renamed to `.zip` produces an
   ungradeable deliverable. Fix: salvage builds a valid zip archive.
4. **Model-protocol quirks.** Thought-signature echo requirements, 429/503
   responses and stalls on free-tier endpoints all appeared before any
   reasoning failure; the harness backs off and never hangs without a
   `done` frame. Cancel handling was verified to send `done` within 0.5 s
   during a 60 s model call.
5. **Judge unavailability (unfixed, external).** Both remaining
   `checks-judge` tasks (`lv-cable-sizing`, `eor-review-corrections`)
   failed three times — initial run, re-run, and a retry with a different
   judge model — with `judge_status='unavailable'` after three gradings
   each. Scores were recorded as 0.0 placeholders with no measurement and
   no artifacts exported. This is an endpoint failure, not a deliverable
   failure, and it is why this entry ships 13 tasks instead of 15. The
   provider account was subsequently restricted, so no further dev runs
   were attempted; we chose to submit the verified subset rather than
   chase the remaining two tasks.

After the backtick fix, the first re-probe exported a usable artifact, and
the full wave then completed 13 of 15 attempted tasks with zero protocol
failures in the harness itself.

## Engineering reasoning walkthrough

`seismic-diaphragm-shear` is representative. A licensed engineer would read
the design criteria, identify the governing (non-superseded) documents,
extract diaphragm geometry and loads, run the shear calculation, and
package five files into `output/submission.zip`. Our agent did the reading
and calculation work but, in early probes, spent its turn budget inspecting
documents and never wrote the deliverable — the classic long-horizon
failure of analysis without production. Three harness mechanisms now
counter it: the checklist names the zip and its contents up front; a
warning is injected at 50% of the turn budget if no deliverable exists at
the exact path; and salvage guarantees something gradeable exists even if
the model never calls `finish`. Domain skill still decides the score; the
harness decides whether that skill is measured at all.

## Cross-model results

Dev runs used one model family (`glm-5.2`, hosted, $0 promotional credits;
no paid calls). Early smoke tests also exercised Gemini free-tier models,
which exposed the thought-signature and quota behaviours above, but no
complete dev task was run on them, so we claim no cross-model comparison.
The declared Stage-2 model, `google-cloud/gemini-3.1-pro-preview`, was
chosen because the harness's protocol discipline (checklist, finish guard,
salvage) is model-agnostic and a stronger sponsored model should convert
more of the measured headroom into score.

## Efficiency and scaling (Figure 2)

Completed tasks took 4.5–28.9 minutes of job time each on free runners —
far below the 360-minute task limit — because the 30-turn cap and bounded
context keep trajectories short. The binding constraint was never compute;
it was deliverable production and, finally, judge availability. Headroom,
in order: a judge endpoint that answers (recovers 2 tasks), rubric/world
tasks on a 6 CPU / 16.25 GB slot (14 tasks, ~17 GB of images), a higher
turn cap for calculation-heavy tasks, and a second verification round.

## Limitations and next steps

This is a thin entry and says so: 13 of 29 dev tasks, one dev model, no
ablation at scale, and two tasks lost to an external judge outage. What it
does prove is that the protocol discipline holds end-to-end on real dev
tasks at $0: after the path-parsing fix, every attempted `checks` task
exported usable artifacts. Stage 2 will stress exactly what we could not
measure — MCP world tasks, six-hour horizons, judge-graded deliverables.
Next steps: full dev set on a properly sized slot, a reliable judge, a
second model family, and a verification ablation.
