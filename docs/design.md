# Design of the dashboard

How the dashboard is meant to look and read, and why. Read this before changing a screen; the
rules are checked by eye, not by a test.

The page is one generated file. Its parts are in `src/asaw/ui/app/` (`css/`, `js/`, `icons.svg`,
`index.template.html`); `python3 scripts/build_ui.py` builds `src/asaw/ui/static/index.html`.

## Direction

A quiet operations console: the state of the Spark, the models and the runs is shown, not described.
One accent colour, one typeface, flat panels on a slightly darker page, whitespace instead of lines.
I look to Linear, Vercel, Notion and Apple's system apps for this: few words, clear hierarchy, detail
one step away.

## Rules

1. **A screen states; it does not explain.** Visible text is labels, values and at most one short
   line on a consequence. An explanation goes into a tooltip on the thing it explains, or into a
   closed "Details" section. Confirmation dialogs keep their consequences, in short sentences.
2. **Status is a shape and one word.** A tinted pill is kept for states that need a person
   (warning, waiting, held back, failed). Everything else is a mark and a word without a box.
3. **Few boxes.** Panels have no border and no rule under their title. Groups are separated by
   space. A table inside a panel starts on the panel's edge. Identifiers in tables are plain
   monospace text, without a chip behind them.
4. **Type.** Page title 24 px, key figure 28 px, figures 18 px, content 13 to 14 px, support
   12 px. Panel titles are 13 px and quiet: the content leads, not its label. A run's title is
   what it was asked to do.
5. **One filled button per page**, the action most people came for. Other buttons are outlined;
   rare or destructive ones are in a "more" menu. Releasing a held-back note, approving and other
   decisions with a cost are never the filled button.
6. **Where a figure comes from** (measured on the Spark, measured by the browser, an estimate, a
   configured limit) is in the figure's tooltip and is read to screen readers. An estimate is
   named as one in its column heading ("Est. memory").
7. **Empty parts take no room.** A panel with nothing to show is not drawn (no background tasks,
   nothing needing attention); an empty state is a title and at most one line.

## Four layers

Every screen and dialog sorts what it knows into four layers, and shows only the first by default.

1. **Default.** The state, the values and the one action that is due.
2. **Contextual help.** A sentence on what something is, in a tooltip (`tipped()`, `stTip()`, `hint()`,
   a control's `tip`). It opens on hover, on keyboard focus and on a tap.
3. **Details.** History, logs, files, hashes, steps: a closed `details()` section, a tab of a side
   panel, or a second view of the same dialog with a way back. Never a second dialog on top.
4. **Advanced.** Controls for engineers (syncing a working copy, automatic checks) sit under
   "Advanced details", behind the same permissions and confirmations as everything else.

Teaching is the guided tour's job (`js/60-tour.js`), so that working pages need no instructions.

## Decisions

- Overview leads with what needs attention as one list; next steps follow in the same list, quieter.
- Spark health: the Spark and its model lead; memory, GPU and disk are one panel; what the Spark can
  read of uploaded files is a row of checks; configuration and connection facts are closed sections.
- Discovery: the promotion path is one line of filters with counts. A scan's result table shows
  name, score, fit, publisher and the next step; the reasons are under "Details" in each row.
- Runs: one line per run (status mark, objective, id). A run's page shows its figures in one row;
  how it was started, hashes and routing details are closed sections. Verification is a row of
  checks; the server's own note on what "passed" covers stays visible, because it limits the claim.
- Agent memory: the filter carries the counts; a note's menu holds Edit, Disable and Delete.
- New run: the objective comes first and has the focus; the built-in example follows the form.
- **Agent workspace: the graph is the page**. It is a place to direct agents, not
  a chat.
  - The composer is one bar over the lower edge of the graph: files, text, more options, mode, send. It has room for a
    short paragraph and grows with its text, moves beside an open panel, and the graph is always fitted to the room it leaves. Send is the one filled button.
  - The result has no box of its own. The Outcome node shows the answer's first sentence and, unfolded, its checks,
    sources and files. Selecting it opens the complete result in the same side panel as every other step.
  - Names in square brackets in an answer lead to the source or the file.
  - When a run that is being watched ends, its Outcome is selected and the result opens on the right, so that
    a new user does not have to know where to look. With another step open, a notice offers "Open" instead; whoever is
    writing keeps the cursor.
  - The run picker names the request. The run's id is in the breadcrumb and in the tooltip.
- **Execution.** A run's page leads with the answer, then one card: the path, why, moves to a deeper path,
  and a table with time and tokens per step. A person's waiting time has its own figure and is never
  added to the agents' time. "Checked by program" and the AI check are separate marks and separate
  cards; an AI check that was not done is said, in neutral colour, with the reason. Never one "Verified".
- **Software updates** is the one place for versions (`js/28-versions.js`). The dialog shows a state,
  a version and one button. It checks when it opens, and "Check for updates" is always in reach. "What's new", "Version history" and "Advanced details" are views of the
  same dialog. Installing an earlier version is a rollback and is named so. Copying a working copy to
  the Spark is "Sync", under Advanced. What the dialog says comes from `swStatus()`:
  - a version counts as installed only when the Spark's files are exactly a published version, or its
    own version file names one (then it is a "Development build");
  - an older published version is never offered as an update to a build that names a newer one;
  - nothing is "Up to date" that was not verified; a failed check says "Couldn't check for updates".
- An update is confirmed once, with what happens to the running system (restart, what stays, what is
  running now). Files, steps and paths are under "Advanced details". Progress is one bar and the
  current step; the result is one dialog ("Update complete", or "Update failed" with what to do).
- **Welcome and tour.** A first visit is offered "Start guided tour" or "Free roam", once. The tour
  opens the real pages, dims them and points at one thing at a time. It is a modal layer: nothing
  underneath can be operated, and it sends no request. Help (top bar) has the tour, the tour of the
  current page, the topics and the keyboard shortcuts. Where a tour stands is kept with the
  preferences on this computer.
- Confirmations say what happens in at most three short lines, warnings first where there are any.
  Approver steps keep their own dialog and their reason field.
- Tooltips are reachable with the keyboard wherever the explanation exists nowhere else.
- **AI System Assistant: the conversation is the page**. Writing stays at the
  bottom; everything else happens in the thread, in the order it happened.
  - What the assistant did is one quiet line ("Ran 3 checks · 1.5 s"). Commands, output, exit codes and who decided are
    inside it, closed. A command at work shows its purpose, its time and the last line it wrote.
  - A change is decided once, where it stands: Allow once, Allow all for this session, Deny. No dialog repeats the
    question. The buttons are outlined (they have a cost); a destructive one is red. A password or token field stands in
    the same card, only when needed.
  - A permission for the session is never silent: a bar above the box says what holds, until when, and has Revoke.
    When something is asked about in spite of it, the card says why.
  - Typing while a command waits means "not this, but that". While it works, the send button is Stop.
  - An empty conversation offers four things worth asking, the first from the Spark's present state, and the latest talks.
  - The command log opens beside the conversation, in the side panel every other detail uses.
- **History** (`openHistory`) is one list for runs and conversations: by day, searchable, the current one marked, a bin
  at the end of each row that is quiet until the row is looked at.
- **Deleting a run** takes one confirmation that names what goes and what stays. What cannot be deleted now has a
  greyed bin that says why.

## Journeys

What a person comes to do, where it starts, and what they meet there. A new journey gets a row.

| Journey | Starts at | What it is |
|---|---|---|
| Connect to a Spark, switch | Connect screen; gear menu | List, status, one action |
| First sign-in, install, set up | Connect screen | Short hints, details on demand |
| Find your way | Sidebar, search, Help | Welcome, guided tour, page tours |
| Start a run | New run | Objective first, hints in tooltips |
| Ask, and choose how much work it gets | Agent workspace | A bar below the graph with a mode pill; the result opens from the Outcome node; Auto explains its choice on the run |
| Let a run use programs and web pages | The desktop button of the composer | One line for the sites it may open; the screen is a tab of the agent's step; one inline question, with the picture, where the run is watched |
| Give a run a tool it lacks | The question above the composer; Spark health | What is missing, from where, how large; add, go on without, stop |
| Watch and inspect a run | Agent workspace, Runs | Marks, one figures row, closed details |
| Decide an approval | Approvals | Evidence, two buttons, one dialog |
| Keep agent notes | Agent memory | Filter with counts, menu per note |
| Find and evaluate a model | Discovery | One action, path as filters; a dialog with two ways in, a name or a described need; up to three cards with one reason each |
| Promote, load, roll back a model | Model registry | What happens, in plain words |
| Read a model's profile | Cookbooks | One line, tooltips |
| Compare results, see routing | Benchmarks | Weights as a bar |
| See the Spark's state | Spark health | Figures, checks, closed details |
| Reach the Spark remotely | Tailscale | State first, details closed |
| Ask the Spark's model to check or fix the Spark | AI System Assistant | Conversation with folded work, one inline decision, a visible permission for the session |
| Let it use the Spark's programs | The Screen button of its composer | Three choices, one dialog for full control; a line with Watch and Stop while it is in use |
| Remove runs | Runs & traces, Agent workspace | A bin per row, Select for several, one confirmation, a record of deletions |
| Update, roll back, check versions | Software updates | One dialog, one action |
| Restart the Spark | Gear menu | Three short lines |
| Preferences | Gear menu | Appearance, refresh, the Spark, sign out |

## Before a change is done

- Every page works at 1440, 820 and 375 px without scrolling sideways, in both themes.
- Text and status colours have a contrast of at least 4.5 : 1 on every surface.
- Everything can be reached with the keyboard, explanations in tooltips included, and the browser console stays empty.
- No key or token is shown anywhere, and a decision that needs an approver still asks for one.
- The version logic of Software updates (`swStatus()`) passes `tests/unit/test_ui_logic.py`.

## Never

- A paragraph of instructions above a table or a form. Put it in the page's info hint.
- A badge for a state that needs nobody.
- A second filled button on a page.
- A figure without its unit, or an estimate shown as if it were measured.
- A new class name without checking that it is not in use.
- A second menu item or dialog for something a person thinks of as one thing.
- Paths, hashes, file counts or logs in the default view of a dialog.
- A feature without its place in the tour when it adds a page.
