# Updates

[Back to the documentation](README.md)

**Software updates…** in the gear menu is the one place for versions. It shows whether something newer is published, what
runs on the Spark and on your computer, and has one button. **Release notes** and **Version history** are views of the same
dialog; installing an earlier version is a **Roll back**.

- **You confirm every change.** The dialog shows each file that would change and what is running. The
  Spark then keeps a copy of the old files, checks that the new version starts, and puts the old files
  back if it does not (see [What an update does](#what-an-update-does)).
- **Only signed versions are accepted.** The dashboard carries the publisher's public key
  (`src/asaw/gateway/release_signers`). It checks the signature of each version and the SHA-256 of every
  file, before it offers a version and again before it copies one. Someone who could change this
  repository's releases still could not put code on your Spark. Your very first download is not covered by
  this: there you rely on GitHub and HTTPS.
- **The Spark never contacts GitHub.** Your computer downloads the version and sends it over SSH.
- **What GitHub sees** is an ordinary download request from your computer, with nothing about you or
  your Spark in it. The check runs every six hours while the dashboard is open. Turn off "Check for
  updates automatically" to ask only when you choose Check for updates.
- **Going back does not change the Spark's data.** The database stays as it is, so an older version may
  not show what a newer one stored. The dashboard on your computer stays at the newer version.
- **A dashboard that runs from a git clone** is treated as somebody's working copy. It is never
  replaced; **Sync from this computer**, under Advanced, sends that folder to the Spark.


## The Mac app

The app updates itself. When a new version is published, it downloads it and checks that the release is signed by
the publisher, that the app is signed by the same Apple developer and that Apple accepted it. It then restarts as that
version once the dashboard has not been used for ten minutes, or right away from **Update to Version …** in its menu
or **Software updates…** in the dashboard. If the new version does not start, the old app comes back by itself. Nothing
inside an app ever changes: the whole app is replaced. A test build, an app on the disk image and an app this user may
not change do not update themselves. This can be turned off under **Software updates…**.


## What an update does

A published version and a sync from a working copy go through the same steps. Nothing is copied before you confirm.

- **What is compared.** The same files an installation copies (the code, settings, scripts, tests
  and built-in examples), file by file, by content. Never `.env`, `var/`, `logs/`, `.venv/`,
  uploaded documents or reports: an update cannot touch the Spark's keys, database, runs,
  approvals, agent memory or model files.
- **What the confirmation shows.** Each file that would be replaced, added or removed. A file is
  removed only if an earlier copy from this computer put it there, it is unchanged since, and it no
  longer exists here; any other file that is only on the Spark stays. A file that was changed on
  the Spark since the last copy is marked: it is replaced by this computer's version and kept in
  the copy made before the update. Changed settings (`config/`) and a changed `pyproject.toml`
  (the Python packages are then installed again) are pointed out. If a run, a benchmark, an
  evaluation or a model load is under way, the dialog says so, and nothing is changed unless you
  tick "Stop it and update anyway".
- **What it does, on the Spark, in a session of its own** (a dropped connection does not stop it):
  looks again that nothing is running; keeps the files that are about to change in
  `var/updates/<id>/before.tgz` (the last five updates are kept); puts the new files in place;
  loads the new code once without starting it; stops the API that runs from that folder, starts it
  with `scripts/start.sh` and asks it for its status with the Spark's own key. The dashboard shows
  the step it is at and opens again by itself.
- **When a step fails** (the new code does not load, the packages cannot be installed, the API does
  not answer after the restart), the files from before are put back and the API is started again
  with them, so a bad update leaves the Spark as it was. The dashboard then shows what stopped it
  and what the Spark printed. A file that did not arrive intact, or a name outside the app's own
  folders, stops the update before anything is changed.
- **What is applied is what was shown.** The confirmation is good for one start, for ten minutes,
  and only while the same files still differ in the same way; otherwise the gateway asks you to
  look again. Every update is in `gateway.log` (planned, confirmed from which browser, started,
  finished or failed). Each Spark is updated from its own connection: switch to the other Spark and
  update it there.

To undo an update by hand, unpack `var/updates/<id>/before.tgz` over the app's folder on the Spark
and restart the API (`scripts/stop.sh && scripts/start.sh`); `before.json` next to it lists the
files that update added.
