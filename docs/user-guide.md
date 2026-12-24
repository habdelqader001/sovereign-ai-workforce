# User guide

[Back to the documentation](README.md)

This guide covers the daily work in the dashboard. For the first setup see [Installation](installation.md).

- [The pages](#the-pages)
- [Execution modes](#execution-modes)
- [Your own objective and documents](#your-own-objective-and-documents)
- [Self-correction and the agent memory](#self-correction-and-the-agent-memory)
- [Deleting runs](#deleting-runs)
- [AI System Assistant](#ai-system-assistant)
- [What is read of a document](#what-is-read-of-a-document)

## The pages

The pages are in the sidebar. Their addresses are stable, so a page, and the item selected in it, can be bookmarked
(for example `#workspace` or `#runs`).

| View | What it shows |
| --- | --- |
| Overview | What is active, what needs a decision, which models are registered, whether the Spark is healthy. |
| Agent workspace | The workflow graph is the page; the bar below it takes a request, its files and the execution mode. The Outcome node holds the complete result: answer, checks, sources and files. One run is drawn as a workflow (router → planner → agents → outcome) from its audit events; select a node to inspect its model calls, tools, checks and prompt. Follows a live run. |
| Runs & traces | Every job: the answer, the execution path and why it was taken, the time and tokens of each step, a waterfall of model calls, the audit events, verification, artifacts. |
| Agent memory | Short notes agents keep between runs, and a log of every change to them. |
| Approvals | Requests waiting for a human. Deciding asks you to confirm (or, when signed in directly with the API token, for the approver token). |
| Model registry | Models, lifecycle state, memory estimate, prompt profile status and latest benchmark; the model actions; side-by-side comparison. |
| Discovery & evaluation | Where each candidate stands on the promotion path, with its review flags. **Find a model** searches by name, or recommends models for a described use case. |
| Cookbooks & profiles | Sources with provenance, the compiled prompt per agent role, conventions, validation tests, versions and their differences. |
| Benchmarks & routing | Runs and trends, the measurements the router weighs, recent routing decisions, promotion advice. |
| Spark health | Memory, endpoint, GPU power and connection figures (each marked measured, estimate or configured), background tasks, read-only configuration. **Load** and **Unload** for the model; behind the gateway also whether the app on the Spark matches this computer's copy. |
| Tailscale | Whether this Spark is in a Tailscale network, and joining or leaving one. |
| AI System Assistant | A conversation with the production model, which checks and maintains the Spark. |

`Cmd/Ctrl + K` searches views, models, runs and commands; `?` lists the keyboard shortcuts. The gear
menu switches between dark and light and sets how often the status is refreshed: each refresh makes
the Spark gather memory, container and GPU figures, so a slower interval is lighter on the device.

## Execution modes

How much planning, thinking and AI checking a run gets. Choose it next to the request in the Agent
workspace, in **New run**, or with `ai-workforce tasks run --mode fast`.

| Mode | What happens | Who checks the answer |
| --- | --- | --- |
| **Auto** (default) | Picks one of the three below, and moves up when the work turns out to be harder. | As the path it takes. |
| **Fast** | One agent answers with tools, without thinking first. | A program. |
| **Standard** | One agent, thinking where the request needs it; a short plan when several things are asked. | A program, and a second agent when the risk or what a program could not check calls for it. |
| **Deep** | The full orchestration: plan, extraction, analysis, verification, report, corrections. | A program and a second agent, always. |

- **How Auto decides.** By rules, before any model is called: how the request is worded, how many
  things it asks for, how many documents there are and of what kind, and words that point to a
  consequence (paying, signing, a dispute). Nothing a document says takes part, so a document cannot
  talk a run into less checking. The reasons are on the run's page. A request that is not in English
  goes to Standard, because the rules read English only.
- **Moving up.** On Auto, a run goes from Fast to Standard and from Standard to Deep when the program's
  checks still fail after one repair, or when the agent says that the request needs a closer look. It
  keeps what it already read and computed. A mode you chose yourself is kept; what stays open is
  reported, and the run ends `completed_with_warnings`.
- **Calculations are done by a program.** `query_table` filters, sorts, groups and adds up the rows of
  a CSV file or a spreadsheet, matches the rows of two tables (`join`; rows without a partner are named)
  and works out differences and percentages (`compute`). The model writes the question and never copies the rows out. The result
  says how many rows it covers and warns when they mix kinds or states (a declined payment among
  approved ones).
- **Two kinds of check, never shown as one.** *Checked by program*: cited sources exist, every figure in
  the answer is in a document or in a computed result, the arithmetic was done by a tool, files load.
  It cannot tell whether the right question was answered, and says what it did not cover.
  *Independent AI check*: a second agent works the answer out again. When it was not done, the page
  says so and why.
- **Files only when asked for.** Fast and Standard answer on the page. A report or a file is written
  when the request asks for one; Deep always writes its report.
- **What a mode cannot change.** Tool permissions, the policy check of every tool call, budgets, the
  scan for injected instructions, human review and every approval are the same in all modes. In
  `config/policy.yaml`, `execution.minimum_mode` sets the lightest mode a run may use and
  `execution.independent_check_from_risk` the risk from which a second agent checks whatever the mode;
  a Fast run at that risk is raised to Standard.
- **Time.** The run's page shows the time agents worked, the time in model calls, the time in the queue
  and the time a person took to approve, each on its own.

`scripts/bench_execution.py` runs ten generated tasks with known answers against the loaded model, and
`--compare before.json after.json` puts two runs side by side.

## Your own objective and documents

In the Agent workspace, type a request and attach files. **More options** beside the paperclip, or **New run** on other
pages, also offers a "hold for review" option, a folder on the Spark and the built-in example. From the command line,
`ai-workforce tasks run --objective "..."` takes an objective but no documents.

- **Upload files or whole folders.** Drop them into the dialog or choose them; any kind of file is
  taken. They are sent when you start the run into `data/uploads/<upload id>/` on the Spark (folder
  mode 700, files 600), three at a time, large files in parts of 8 MB so that a dropped connection
  costs one part. The run is created only after every file has arrived; if one is refused, the run is
  not accepted or you close the dialog, the upload is removed again. From a folder, version-control
  data, dependency caches and operating-system litter (`.git`, `node_modules`, `__pycache__`,
  `.DS_Store` and the like) are left out, and the dialog says so.
- **How much can be uploaded follows from the disk**, not from a fixed number: an upload is taken
  as long as `uploads.keep_free_gb` (50) and `uploads.keep_free_percent` (5 % of the disk) stay
  free afterwards; the dialog shows the room that is left. Optional ceilings (`max_store_gb`,
  `max_file_gb`, `max_files`) are in `config/settings.yaml`; 0 means none. The upload of a run
  stays until you delete it on the Spark. An upload that never became a run's documents (the dialog
  was closed while the connection was down, say) is removed once it has not been touched for a week
  (`uploads.abandoned_after_hours`, 168; 0 keeps such uploads too). A run does not copy an uploaded
  file: it shares the bytes on disk (a hard link), so a 40 GB upload is stored once, and deleting
  the upload later does not take the file away from the run.
- **Or name a folder** that is already inside `data/` on the Spark: put files in `data/my_docs` and
  enter `my_docs`. Only the files directly in that folder are used (they are copied into the run);
  hidden files are not.
- A file is stored under an id the document tools accept: letters, digits, `.`, `_` and `-`, at most
  80. "Q3 report (final).pdf" becomes `Q3_report_final.pdf`, a file from a folder keeps its path
  (`src/api/app.py` becomes `src__api__app.py`), a second file of the same name gets `-2`. The
  name it came with is kept and shown beside the id; for code, the original folder tree is also
  laid out under `/data/_tree` in the sandbox.

- A free-text job gets two checks. Every file name its report cites in square brackets must be one of
  the job's documents (under its id or under the name it came with) or a file the job wrote, and
  every CSV or JSON file the job wrote must load (for a CSV: every row has as many fields as the
  header). A problem is listed on the job's page and the job ends `completed_with_warnings`.
  Figures, conclusions and what a written file says are not checked. The invoice-review example is
  the workflow with full verification.

## When a run lacks a tool

The run stops and asks, for example: *I can't open videos yet. I can add a video tool (ffmpeg).*

- **Add it and continue**: the tool is downloaded, tested, and stays for later runs. The wait does not count as run time.
- **Finish without it**: the answer says what is missing.
- **Stop**: the run ends.

A run can also ask to write a tool of its own. You see the code first. It works only in that run's own container, without
network, and is deleted with the run.

**Spark health**, **Tools for runs** lists the tools and adds or removes them. What a run could not do stands above its
answer, with a report to copy for a developer.

## Computer use

A preview. It is off until `desktop.enabled` is set in `config/settings.yaml` and the desktop's image is built with `src/asaw/desktop/image/build.sh`.

The screen button in the request bar gives a run a desktop of its own: a text editor, a spreadsheet, a writer and a browser. Name the web
sites it may open, or leave the line empty and it reaches none. The programs work on copies of your documents; a file you want
to keep is saved as a result of the run.

While it works, open the **Desktop agent** step and its **Screen** tab to see the screen after each step. When a step would send or
change something on a site, the run stops and asks above the request bar, with a picture of the screen: **Allow once**, **Allow on this
site** for the rest of the run, or **Deny**. Passwords are never filled in.

For figures in a spreadsheet or facts in a document no desktop is needed; the other tools are faster and exact. More in
[Computer use](computer-use.md).

## Self-correction and the agent memory

Two things a run with your own objective can be started with, in the New run dialog. The agent memory is
off unless you choose it. The number of correction rounds follows the execution mode unless you set it
(Deep has one, Standard one when a second agent checks, Fast none). The built-in example has its own
fixed checks and takes neither.

**Self-correction (0 to 3 rounds).** With one or more rounds, a check that finds problems sends the
work back instead of only reporting them.

- After a verification subtask the verifier gives its verdict as a list of findings: the claim, what
  is wrong with it, and the document or computation that shows it. In each round the executor
  reworks what was found (or the writer writes the report again, when it was the report that was
  checked), and the verifier checks the corrected results again.
- After the report, the two checks of a free-text job do the same: a CSV or JSON file that would not
  load is written again by the executor, and a report that cites documents the run does not have is
  written again by the writer, who is told the closest real document name for each wrong one. A new
  version is kept only when it is better and loses nothing: a new draft of the report must still
  have the figures and the correct citations the report had, and a file must still be there.
- Every check may use the rounds the run was given. A round starts only while a quarter of the run's
  time and token budgets is unused (`self_correction.min_budget_left`) and stops before it uses the
  last eighth, which is kept for the steps that follow. A round that breaks off (the kept share is
  reached, the model server fails) does not end the run: what was found stays open and the run goes
  on to its report.
- What the verifier still finds when the rounds are used is listed as open, and the run ends
  `completed_with_warnings`; so does a run whose verifier gave a verdict that could not be read. A
  run without rounds does not ask the verifier for findings at all: its "verification passed" means
  only that the citation and file checks found nothing. Keep that in mind when you compare a run
  with rounds to one without.
- The run's page shows under **Self-correction** what each check found, what every round did and
  what the rounds cost in time, model calls and tokens. Rework and re-check steps appear in the
  trace and in the workspace like any other step. **Runs of the same objective** puts the recent
  runs of one objective side by side, and **Run again…** opens the dialog with the same objective
  and settings, so the same task can be run with and without rounds. A model's answers vary from run
  to run: one pair of runs shows what happened, not what always happens.

**Agent memory (off, use notes, use and add notes).** Short notes kept on the Spark between runs
(in `var/asaw.sqlite`): a fact with the document it came from, a pitfall, a method that worked.

- *Use notes.* When the run starts, the notes that match its objective and the names of its
  documents (at most `agent_memory.recall_at_start`, 5) are given to the extractor and the executor,
  marked as data in the same way as text from a document. These two agents can look up more with
  the `recall_memory` tool. The planner, the verifier and the writer never see a note, so the check
  of the work stays independent of what was remembered.
- *Use and add notes.* In addition, when the run's checks have passed, a last step (the "memory
  keeper", whose only tools are the memory's) may save up to `agent_memory.max_writes_per_run` (3)
  notes with the `remember` tool. A run whose checks did not pass saves nothing.
- Notes are found by the words they share with a text, not by meaning: two shared words, or one
  file name or id. No model is involved, so a look-up can be explained. The **Agent memory** page
  of the dashboard has a "Try a look-up" box that shows which notes a text would bring up and which
  words matched.
- What may be stored is checked for agents and for you alike. A text that looks like a credential is
  refused. A text that reads like an instruction to an agent, or that carries a link or an e-mail
  address, or that has a word spelt with letters of two alphabets, is stored but held back: no run
  is given it until you have released it on the Agent memory page. The topic and the sources are
  checked with the text; a source can only be a document the run was given. The same note is not
  stored twice (the same words, in any order; a note that differs by a figure or a "not" is a
  different note), and a note you disabled is not saved again beside itself. A note has at most 600
  characters, the store at most 2,000 notes.
- These checks look for known wordings and shapes. They catch what is obvious and cannot catch
  every rewording. If you want to see every note before a run is given it, set
  `agent_memory.review_agent_notes: true`: then each note an agent saves waits on the Agent memory
  page until you release it.
- The Agent memory page lists every note with who saved it, from which run, its sources and how
  many runs were given it. You can add, edit, disable, enable, release and delete notes there. Its
  **Change log** lists every change and every refused write: when, what kind, by whom and from
  which run, with a hash of the text and never the text itself. (The run that wrote a note keeps
  the call, with the text, in its own audit trail like every other tool call.)
- A statement that rests on a note alone is cited as `[memory #12]`; the run's page shows which
  notes the run was given, which it looked up and which its report cites.
- From the command line: `ai-workforce memory list|add|show|edit|enable|disable|delete|recall|log`,
  and `ai-workforce tasks run --objective "..." --self-correction 2 --memory read_write`.
- `agent_memory.enabled: false` in `config/settings.yaml` switches the memory off for every run,
  whatever a run asks for; the notes can still be read and removed.

## Deleting runs

The bin at the end of a row in **Runs & traces** or in the workspace's list of runs deletes a run for good,
after one confirmation by the approver. **Select** chooses several.

- *Goes:* the record and its audit events, the run's folder (documents, files it wrote, model traces), the
  upload it was made from when no other run uses it, and what was read of its documents when no other run
  has them. A folder you placed under `data/` yourself is not touched.
- *Stays:* approval decisions, notes in the agent memory, and one line under **Deleted runs**: which run,
  when, by whom, how it had ended, how much was removed, and a SHA-256 of the record with its audit trail.
  The line says nothing of what the run was about.
- A run that is queued or working has to be cancelled first, and one that waits for an approver decided first.

## AI System Assistant

**System → AI System Assistant** lets the production model look after the Spark it runs on: ask it why
memory is high, to check the system's health, to find a bottleneck or to install something, and it
works it out with shell commands on the Spark. It needs the production model loaded; inference stays
on the Spark (the page says "Local" and names the model).

Every command it proposes is sorted before anything runs (`src/asaw/sysadmin/commands.py`):

- **Checks that only read** (`free`, `ps`, `df`, `docker ps`, `nvidia-smi` queries, `systemctl status`,
  `journalctl`, ...) run at once, as the app's account, with an environment that holds none of the
  app's keys. Their output goes back to the model as untrusted data.
- **Anything else** waits in the conversation: the model's reason, the exact command, and warnings when it
  reaches the internet, cannot be undone, can send data away or needs administrator rights. You decide
  there, once, with no second dialog: **Allow once**, **Allow all for this session** or **Deny**. Behind
  the gateway each click is a one-time approver confirmation for exactly that request, which the gateway
  logs; signed in directly, the approver token is typed beside the buttons. A command with `sudo` also
  asks for the account's password, which is used for that one command and is in no command line, file or
  log. Writing in the box while a command waits denies it and tells the model what to do instead.
- **Allow all for this session** covers *routine changes* in that conversation: installing and updating
  packages from the sources already set up, downloading, `docker pull`, `git clone`, starting or
  restarting an ordinary service, and read-only checks with `sudo`. It is a list of programs with their
  allowed options (`ROUTINE` in `commands.py`), because what the model reads on the way can carry text
  that tries to steer it. Anything that deletes, overwrites, stops, sends data away, runs a script or is
  simply not on the list is still asked about every time, and so is a password. The permission is shown
  above the box with its end and **Revoke**, lasts 60 minutes at most, is held in memory only (a restart
  ends it) and is logged when it is given, taken back or runs out. `config/policy.yaml`,
  `system_assistant`, shortens it or switches it off.
- **Never run:** reading files with passwords, keys or tokens (`.env`, `~/.ssh`, `/etc/shadow`, ...),
  printing the environment, interactive programs, erasing a disk, piping a download into a shell,
  stopping the model or API the assistant runs on, and changing its own rules (`config/policy.yaml`)
  or its log.

Output is cleaned of anything that looks like a secret before the model, the page or the log sees
it. Every command that ran, was declined or refused is appended to `var/sysadmin/actions.jsonl` with
who decided and how it ended; the page shows it under **Command log**. Conversations are listed by day,
can be searched, taken up again after a restart, and deleted; the log stays. One conversation works at a
time, at most 16 model steps per message, a read-only check at most a minute and a change at most an
hour. Treat allowing a command as running it yourself: read it first.

### The Spark's screen

The **Screen** button beside the message lets the assistant use the programs of the Spark, for what has no command. It is off in every
conversation until you turn it on.

| | What it does |
| --- | --- |
| **Ask me** | Looks and moves around freely. Each step that changes something waits for you, with a picture of the screen |
| **Full control** | An approver's decision, for 60 minutes. It works on the screen and runs commands without asking |

Some things do not depend on the level:

- **Asked about every time:** deleting, sending or paying, stopping, signing out or switching off, giving a program access.
- **Yours to type:** passwords. The assistant asks, you type it on the dashboard, and it goes into the field without the model seeing it.
- **Never done:** using this dashboard, keyrings and password managers, files with keys, and commands that are never run.

With full control the name on a button is all that tells a serious step from a harmless one. Most programs name their buttons well; one that does
not can lead to a step you would have wanted to be asked about. Give it when you can live with that, and use **Ask me** otherwise.

You need not log in at the Spark for it, and it cannot log in there for you.

While the screen is in use a line above the message says so. **Watch** shows it live and every step before; **Stop** takes it away at once.

If somebody is logged in to an X11 desktop with the app's account, and it is not locked, the assistant uses that screen and the same pointer. Otherwise
it gets a screen of its own in the Spark's memory, so it works on a Spark without a monitor. That one closes with everything on it when you turn it off or
after half an hour without use. It has no graphics card behind it: 3D programs such as Isaac Sim need a person's desktop.

The first time, the button offers to set it up. That takes a few minutes, about 500 MB of downloads and 2.7 GB of disk.
`system_assistant.screen` and `system_assistant.full_control` in `config/policy.yaml` switch either off for everyone.

## What is read of a document

Before the agents start, every document of a run is read on the Spark (the "Reader" step of a run):

| File | How it is read | What the agents get |
| --- | --- | --- |
| Text, Markdown, CSV, JSON, XML, logs, source code | as it is, in any encoding (UTF-16 and 8-bit text are converted) | the text; headings or the definitions in code as an outline; columns of a CSV, shape of a JSON |
| PDF | poppler (`pdftotext`), page by page | text per page with columns and tables kept aligned; title, author, dates |
| Scanned PDF, pages without a text layer | a picture of the page (`pdftoppm`), read by the vision model | the transcription, tables as Markdown tables |
| Photographs, screenshots, scans (PNG, JPEG, TIFF, WebP, GIF, BMP) | Pillow for size and camera notes, the vision model for the content | a description and all visible text |
| Word `.docx` | built-in reader | headings, numbered and bulleted lists, tables (also as CSV), links, footnotes, comments, properties |
| Excel `.xlsx` | built-in reader, row by row | every sheet with row numbers and column letters, dates and percentages as shown, each sheet as a CSV file |
| PowerPoint `.pptx` | built-in reader | each slide: title, bullets, tables, speaker notes |
| `.doc`, `.xls`, `.ppt`, `.rtf`, OpenDocument, `.xlsb` | LibreOffice converts, then as above | as above |
| ZIP, tar (`.gz`, `.bz2`, `.xz`), e-mail `.eml` | unpacked; each file or attachment becomes a document of its own | as its own type |
| HTML, EPUB, Jupyter notebooks | built-in readers | text with headings and tables; cells and their outputs |
| Videos (MP4, MOV, MKV, WebM, AVI) | ffmpeg takes up to 40 pictures over the length, the vision model says what each shows | what happens when, the length, where nothing moves, how many different pictures per second it shows; agents can look at any other moment. The sound is not transcribed |
| Anything else (audio, HEIC, 7z, RAR, iWork, programs, encrypted files) | kept as it is | listed as "not readable" |

- **The type is decided by the content**, the name only refines it: `scan.txt` that starts with
  `%PDF` is read as a PDF.
- **Which engine reads pictures** is decided per run. The router prefers an approved model whose
  profile has verified image input when a run has PDFs or pictures; that model transcribes pages
  and answers questions about what is visible (`view_document`). Without such a model a local OCR
  engine is used if one is installed (`sudo apt install tesseract-ocr`; none is installed by
  default). Without either, pictures are kept and the tools say that they could not be read.
  A run reads up to 60 pictures when it starts (20 per document) and up to 80 more when an agent
  asks for a page; the limits are under `ingest.pictures` in `config/settings.yaml`.
- **Large files are not cut off.** Text is read in pieces of any position (`read_document` with
  `offset`, or `page` for PDFs, slides and sheets) and all of it is indexed for full-text search
  (`search_documents`), so an agent finds the passage in a log of several gigabytes without reading
  through it (measured on this Spark: a 2.7 GB log was read in 4 s and indexed in 47 s with 53 MB of
  memory; a search then answers at once). A text file is its own text: nothing is copied. The limits
  that remain are in the settings (`ingest.index.max_text_mb_per_document`, 8 GB; the text taken
  from one document, `ingest.max_extracted_gb_per_document`, 8 GB; the time per file; what an
  archive may unpack to) and are stated in the run's record when one is hit. Reading stops, and
  says so, before the disk falls below the room that uploads also keep free.
- **What a parser read of a file is kept** by the file's content and kind (`var/ingest-cache`,
  20 GB by default), so the next run on the same PDF, Office file or picture does not parse it or
  have the model read its pages again. Text and code need no parser and are not kept there, nor is
  an archive: it is unpacked again, and its members are then found in the cache.
- **Tools for the agents:** `list_documents`, `describe_document` (type, pages or sheets, outline
  with positions, tables), `read_document`, `search_documents`, `view_document`; in the code
  sandbox the files are under `/data`, their extracted text and the CSV of each table under
  `/data/_extracted/<id>/`.
- The run's page lists every document with its type, size, hash, how much of it was read and
  anything that was not. Model calls that read pictures are audited like every other call; the
  trace records a picture by size and hash, not the picture itself.

Not done: sound is not transcribed; a password-protected file is not opened; pictures
inside Word and PowerPoint files are named in the text but only seen through `view_document`,
which shows a page as LibreOffice lays it out.
