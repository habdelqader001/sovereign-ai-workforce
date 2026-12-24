# Updates

[Back to the documentation](README.md)

**Software updates…** in the gear menu shows what is new and what is installed. An earlier version is a **Roll back**.

- **You confirm every change to the Spark.** The dialog shows each file that would change.
- **Only signed versions are accepted.** The signature and every file's SHA-256 are checked before anything is copied. Your
  very first download is not covered: there you rely on GitHub and HTTPS.
- **The Spark never contacts GitHub.** Your computer downloads the version and sends it over SSH.
- **GitHub sees only a download request**, nothing about you or your Spark. The check runs every six hours and
  when you open **Software updates…**; you can turn it off.
- **Rolling back keeps the Spark's data.** An older version may not show what a newer one stored.
- **A git clone is never replaced.** **Sync from this computer**, under Advanced, sends it to the Spark.

## The Mac app and the Windows app

The app updates itself once the dashboard has not been used for ten minutes, or right away from its menu. It accepts only a
release signed by the publisher and, if the app itself is signed, an app signed by the same one. If the new version does not
start, the old one comes back. You can turn this off under **Software updates…**.

Test builds, and an app an administrator installed for everybody, do not update themselves.

## What an update does

1. **Compares** the app's files. Keys, the database, runs, documents, approvals, memory and models are never touched.
2. **Shows** what would be replaced, added or removed, and marks files that were changed on the Spark. If something is
   running, nothing happens unless you tick "Stop it and update anyway".
3. **Keeps a copy** of the old files in `var/updates/<id>/before.tgz` (the last five), puts the new ones in place and
   restarts the API. A dropped connection does not stop it.
4. **Goes back** to the old files if the new version does not start, and shows why.

A confirmation is good for one start within ten minutes. Every update is in `gateway.log`.

To undo an update by hand, unpack `before.tgz` over the app's folder on the Spark and run
`scripts/stop.sh && scripts/start.sh`. `before.json` next to it lists the files the update added.
