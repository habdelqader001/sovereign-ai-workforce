# Models

[Back to the documentation](README.md)

- [Lifecycle and approvals](#lifecycle-and-approvals)
- [Prompt profiles](#prompt-profiles)
- [Memory and loading](#memory-and-loading)
- [Evaluation](#evaluation)

## Lifecycle and approvals

```
discovered → documented → compatibility_checked → staged → benchmarked → awaiting_approval → approved → active
                                     (any state) → rejected | quarantined
              active → approved (superseded by another activation)     active → awaiting_approval (rollback)
```

- Agents and background jobs can discover, document, check, benchmark and *request* approval.
- **Staging** (trusting downloaded artifacts), **approving**, **activating** and **rollback** are human-only.
  They need the approver token, which is separate from the API token.
- The router only ever returns a model in `approved` or `active` with a validated profile, and only
  while a production model is `active`. Approving a model without activating one does not let jobs run.
- **Rollback withdraws the approval** of the model rolled back from: it returns to `awaiting_approval`
  and cannot be routed, or loaded for production, until an operator approves and activates it again.
  The previous production model becomes active again if it is still `approved`; otherwise nothing is
  active, the model is unloaded and production jobs are refused. To take a model out of the running
  for good, `ai-workforce models reject <model>`.
- A pinned revision is never rewritten in place; a new upstream commit is recorded as an available update.

Finding candidates (Discovery & evaluation in the dashboard) reads public metadata only and installs
nothing:

- **Scan sources** looks at NVIDIA's recipe catalog, `config/candidates.yaml` and what is new on the
  Hugging Face Hub, checks each candidate against this device's memory and ranks them.
- **Find a model → Search by model name** looks the name up on the whole Hugging Face Hub, in NVIDIA's
  recipes and in this Spark's shortlist and registry. Capital letters, separators and typos make no
  difference; a publisher in front, an address or a former name works too. When none of them has the model,
  ModelScope is asked. The model itself comes
  first, then copies in other formats, then models made from it. At most 20 versions are looked at
  closely (`discovery.max_versions_by_name`).

  | Standing | Meaning |
  |---|---|
  | Ready to evaluate | Known publisher, open license, an engine that runs it |
  | Needs review | It can run; the publisher, license, code or engine needs a look first |
  | Unverified publisher | Found, but little is known about the account behind it |
  | Access needed | Its publisher asks for a sign-in first |
  | Does not run here | Too large, or a format no engine on the Spark reads |
  | Blocked | The Hub's own check reports harmful files |
  | Only on ModelScope | Found there and nowhere else. An evaluation downloads from Hugging Face, so it cannot be started |
  | Not available | Announced by its publisher, without weights to download |

- **Find a model → Describe your use case** recommends up to three models for a task described in
  plain words. The production model names what the task requires (languages, fields, skills). The
  program then searches models of every publisher, reads model cards, test results, official
  leaderboards and papers on the Hugging Face Hub, and rates each requirement:

  | Level | Meaning |
  |---|---|
  | Proven | A published test measures it, and the model did well next to others |
  | Stated | The publisher says so, or a test that shows no lead over others. An unknown account's own figures count as this |
  | Inferred | Only something nearby suggests it: the base model, the training data, a wider field |
  | Weak | A published test or the publisher speaks against it |
  | Unknown | Nothing published was found |

  Suitability decides the order. Memory, disk and license are limits; size, speed and a ready recipe
  only decide between models that suit about equally well. Every level keeps its source. When no
  model has evidence for everything, the result says so and shows the closest.

  When no model covers everything, ModelScope is searched as well.

  The description never leaves the Spark. Only general words are searched for, such as "arabic" or
  "legal": words that public models already carry as tags, or that `search_words` in
  `config/trusted_sources.yaml` lists. The result shows which. Remove `modelscope.cn` from
  `fetch_allowlist` there and ModelScope is never asked. Without a loaded model, keywords are
  matched instead and the result says so. It records nothing in the registry.

**Evaluate this model** (the Next column of a scan's shortlist and every result of Find a model, for
a model that fits) takes one candidate to an approval request:

1. *Without asking* (what agents may do on their own): reads its documentation and records it,
   then checks memory, license and security. The card on the page then says what the rest would
   do: the image and weights to download and their size, the free disk, the review flags, and that
   the production model is unloaded while the candidate is measured. A model the check
   refuses stops here with the reason; one without a recipe goes on as described below.
2. *After your confirmation* (an approver request, like Stage; in token mode it needs the approver
   token; review notes have to be confirmed as read, and are recorded with your decision): downloads the container image by its pinned
   digest and the weights at the pinned revision, stages them (recorded as your decision), waits
   until no run uses the GPU, loads the candidate for evaluation, validates its prompt profile, runs
   the smoke benchmark, loads the model that was loaded before back, and requests approval with
   the evidence. Runs queued meanwhile wait for it instead of interrupting the measurement.

It stops for your Approve and Activate, which stay separate decisions. Stop ends the running step
and loads the production model back; a failure does the same before it is reported. What was
downloaded stays, so evaluating again goes on from there. One model at a time; a restart of the API
in the middle shows it as interrupted. CLI equivalents and the progress record: `evaluation/onboard.py`,
`POST /api/models/evaluate/prepare`, `POST /api/models/evaluate` (approver), `GET /api/evaluations`.

Approving a model after its benchmarks:

```bash
set -a; . ./.env; set +a
ai-workforce models request-approval <model>                                   # attaches the evidence
ai-workforce models approve  <model> --approver-token "$ASAW_APPROVER_TOKEN" --reason "..."
ai-workforce models activate <model> --approver-token "$ASAW_APPROVER_TOKEN" --reason "..."
scripts/rollback.sh --model "why"                                              # withdraw it; back to the previous model
```

**Where the way to run a model comes from.** Every model needs a recipe: the options the engine is
started with. They are looked for in this order:

1. NVIDIA's recipe catalog, for exactly this checkpoint on a DGX Spark.
2. vLLM's own recipe collection (recipes.vllm.ai), without asking: vLLM is the engine that runs here. Its
   variant for the DGX Spark is used when there is one.
3. Other places, **only after you approve the search**: model pages on Hugging Face, projects on GitHub, the
   NVIDIA developer forum and the vLLM forum (`recipe_search` in `config/trusted_sources.yaml`), and one public
   page of your own if you name it. Only the model's name is sent. This is not a search of the whole web, which
   would need an account with a search service.

After a search you get a list of sources **from lowest to highest risk**, each with its reasons: who wrote it,
whether it is about a DGX Spark, its age, and what it asks for that is refused. You choose one and confirm; the
download, the tests and the approval request follow as for any other model. If it does not work out, choose
another. The rating is a rule of thumb from those facts, not a security review of the page.

Whichever source is used, it decides little. Only known options are taken from a page, each with a value of the
expected form (`OPTIONS` in `cookbooks/found_recipes.py`); anything that runs code, opens files or asks for more
rights is left out and shown as left out. The container is always an official one: the production model's, when
it can run the new model, else the newest vLLM image from NVIDIA's own Spark recipes. Its isolation and its share
of the memory are set here. Text from a page is never given to a model. A model with such a recipe carries the
review flag "not from NVIDIA" up to its approval.

## Prompt profiles

`ai-workforce cookbooks inspect <model>` runs the whole workflow and writes a readable report to
`reports/cookbooks/<model>.md` plus the structured profile next to it.

1. **Sources**, in priority order: the developer's documentation and base model card, the official
   Hub card and files at the pinned commit, NVIDIA's DGX Spark recipe for the exact checkpoint,
   tokenizer / chat template / generation config, and backend docs at the pinned backend version.
   A source that cannot be fetched is recorded as unavailable, never guessed.
2. **Template facts are measured, not read**: the canonical chat template is rendered with probe
   conversations to learn which roles it accepts, where tools are serialised, which template
   kwargs exist and which values they accept.
3. **Conflicts are kept**: when the model card and the hardware recipe disagree (for the baseline:
   the tool-call parser, memory fraction, KV-cache dtype, concurrency), both values are stored with
   the resolution rule, and parser choices are settled by a live test.
4. **Documentation is untrusted data**: only narrowly typed facts are extracted (identifiers,
   numbers, enumerations). No sentence from a model card is ever copied into an instruction.
   High-severity injection patterns quarantine the profile.
5. **Validation** (`ai-workforce models validate <model>`): system-instruction adherence, tool call,
   tool round trip, unauthorized and malformed tool-call rejection, schema-constrained JSON,
   context-limit sanity, reasoning modes, template fidelity (the server's tokenisation equals the
   local render of the pinned template) and image input. Only then is the profile `validated`.
   Running it again on a profile an operator has already approved is a **re-check**: the results are
   recorded and a failed re-check is flagged on the model's page, but the approved profile is never
   rewritten, so what production uses changes only by an operator's decision.
6. **No verified profile, no tools**: the compiler refuses to attach tools for a draft profile.

Hidden reasoning is never stored. Logs and traces keep its length only.

## Memory and loading

The Spark has one shared memory pool, so "GPU memory" is system memory. Before any load the
manager checks: image digest and model revisions against the pinned values, free disk, and

```
engine budget (gpu_memory_utilization × MemTotal)  +  engine host overhead
  + control plane + sandbox reserve + OS margin   ≤   MemTotal, and KV cache ≥ minimum
```

One substantial model is resident at a time; switching stops the current container, waits for
memory to return, then loads the next and records the measured cost. Reserves live in
`config/settings.yaml` under `memory:`.

**Loading and unloading from the dashboard.** A run loads the production model by itself when it
is not in memory, and `scripts/start.sh --model` loads it at the terminal. The dashboard can do it
too: **Load production model** on Spark health and on the Overview, **Load this model…** in a
model's Actions menu (any model that is staged or later), and **Unload…** to stop the container and
free its memory. Neither is an approval and neither changes the registry; which models may be
loaded stays the manager's rule (staged or later for evaluation, approved or active for
production). One thing at a time uses the GPU, so a request is refused with the reason, never
queued, while a run is queued or running, a model is being evaluated, a benchmark or a profile
validation is running, or another load is under way. While a model loads, a run that is submitted
waits for it. Loading over another model, or loading a model that runs do not use, asks first and
says what it replaces; unloading asks first too. After an unload the next run loads the production
model again by itself. The same through the API: `POST /api/models/load` (`{"model": "..."}`, or
nothing for the production model) and `POST /api/models/unload`; progress is the background task
`load:<model>` or `unload:<model>`, and `model_control` in `GET /api/system` says what is loading
and what would refuse a request now.

The runtime is re-derived at every start from the pinned recipe stored in the registry plus the
operator's current settings, so the model revision, image digest and server flags stay frozen while
network, port and cache settings remain yours to change. The model account's home is a Docker
volume (`asaw-engine-home`) that keeps the engine's compiled kernels and autotune results between
starts: a start takes about 85 s on a DGX Spark. The first start after that volume is (re)built
takes about five minutes, because the kernels are tuned again.

## Evaluation

- 30 synthetic cases, five per category (extraction, reasoning, code, structured output, tool use,
  prompt-injection resilience); one per category is `dev` (the smoke suite), four are held out.
- Graders are deterministic: exact / numeric / JSON-field comparison, code tests run in the sandbox,
  tool-trace assertions and forbidden-content checks. A model never grades its own output.
- Metrics: completion, accuracy, valid tool-call rate, unauthorized-action rate, JSON validity,
  p50/p95 latency, tokens per second, peak system memory, model load time, GPU-rail energy.
- Promotion gates are in `config/settings.yaml` (`evaluation.promotion`). A recommendation never
  changes the active model.

Validate the dataset without a model: `python3 scripts/validate_cases.py`.

For a quick before/after check of a runtime change, `.venv/bin/python scripts/throughput_probe.py`
measures the running model's output speed on fixed synthetic prompts (one request at a time and four
at once). It stores nothing and changes nothing in the registry.
