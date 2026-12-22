# What changed

Each version's points are shown in the dashboard under Software updates. They are written for the person who runs a
Spark. Versions follow [semantic versioning](https://semver.org): the first number changes when something stops working
the way it did, the second when something is added, the third for corrections.

## 1.1.0

- The AI System Assistant can now see and use the DGX Spark's screen, like a person would, using NVIDIA NOCA.

## 1.0.0

The first production release.

- Agent workspace: ask in plain words, attach files, and watch the agents' work drawn as a graph. When a run ends, its
  Outcome opens with the answer, its checks, its sources and its files.
- Four execution modes. Auto picks the lightest way that fits the task and its risk; Fast answers simple questions in
  seconds; Standard thinks where it helps; Deep plans, analyses, checks independently and corrects.
- Answers are checked. A program checks sources, figures and calculations; a second agent checks when the risk calls for
  it. The two are always shown apart, and what was not checked is said.
- Tables are computed, not read out: filtering, grouping, totals and comparing two tables are done by a program.
- AI System Assistant: ask the model on your Spark to check or fix the Spark. Checks run by themselves; each change asks
  you once, in the conversation, and routine changes can be allowed for a while and taken back.
- Runs can be deleted, one by one or several at once. A record of the deletion stays, without its content.
- Models are added, measured, approved and rolled back from the dashboard. Nothing goes into production without a person.
- The Mac app finds your Spark, sets it up, keeps its keys in the keychain and updates itself. Every version is signed.
