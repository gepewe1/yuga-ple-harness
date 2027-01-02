# yuga-ple-harness

A verifier-first agent harness for Physical-Engineering's Last Exam (PLE),
built for the Kaggle hackathon "Agent Harness on Physical-Engineering's
Last Exam". Declared Stage-2 model: `google-cloud/gemini-3.1-pro-preview`.

## Design in one paragraph

Most preventable losses in long-horizon agent evaluation are not reasoning
failures but protocol failures: crashes, timeouts without a `done` frame,
and malformed deliverables scoring 0.0. This harness is built to never
score a preventable zero: it grounds on the workdir before the first model
call, forces an explicit deliverable/constraint checklist, bounds context
by truncating tool outputs and digesting old results, runs an independent
verification pass (fresh context) against the instruction before finishing
with one repair round, and ends every exit path — done, cancel, error,
budget — with a `done` frame and summary so partial deliverables grade.

## Architecture

- `serve.py` — WebSocket server, serve protocol v1, `0.0.0.0:$PORT`,
  16 MiB frames, accepts within the 120 s limit.
- `agent.py` — ground → plan → act → verify → finish loop over the
  evaluator bridge (`exec`, `read_file`, `write_file`, `http` for task MCP
  servers). Reports a `usage` frame per model call; reserves the last
  120 s of the task budget for finishing.
- `model.py` — `openai` transport (evaluation, evaluator-injected
  endpoint) and `gemini-native` transport (host development only, $0
  free tier; never used by the submitted container).

## Development setup (honest scope)

Dev-set artifacts in this repo were generated for 13 of the 29 public dev
tasks (the 12 `checks`-graded tasks plus `foundation-strategy`), run on
free GitHub Actions runners (4 vCPU / 16 GB) with a hosted open-weight
model (`glm-5.2`) through an OpenAI-compatible endpoint. Two
`checks-judge` tasks exported no artifacts because the external judge
endpoint did not answer (`judge_status='unavailable'`); 14 rubric/world
tasks were not run and score 0. `artifacts-summary.json` records per-task
scores and the mean over all 29 tasks. No paid model calls were used.

## License

MIT.
