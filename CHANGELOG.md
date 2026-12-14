# Changelog

## 1.2.5

- **Restoring a folder picked on files.ir always reads the destination** - a restore-only job
  (Restore from files.ir) showed and restored an old copy of the folder: removing a job kept
  its state behind, and adding the same folder again gave the job the same id, so it found
  that old state and restored it instead of `_backup.json`. It now always reads the
  destination, and removing a job drops its stored state.

## 1.2.4

- **A restore no longer brings back an old copy of the folder** - files.ir can end up with two
  `_backup.json` entries in a folder when deleting the old one fails at the wrong moment (a
  500, a dropped connection). Pastoo kept whichever one came last in the listing, so a restore
  on the other PC could use a manifest weeks old and put back folders that had been moved
  since. It now always reads the newest entry, and a backup deletes leftover copies of
  `_backup.json` / `_index.txt` next to the new one.

## 1.2.3

- **The UI no longer opens in the browser by itself** - *Open Pastoo* opened a browser tab when
  the window was still starting (a second click on the tray icon was enough), because "no
  window found yet" was taken for "the window fell back to the browser". The window process
  now leaves a marker only when it really does fall back, and until a window appears the app
  simply waits for it.
- **The folder dialog in a browser tab** asks for the path in a prompt instead of an error.

## 1.2.2

The same folder on two PCs, and two fixes around closing the app.

- **Sync with the other PC** - a new button on each job: it asks the destination what changed
  since this PC's last backup and downloads only the bundles that hold it, so the folder here
  matches the folder on the other PC. Three lists are compared - what this PC knew, what is on
  its disk now, what the destination holds - so an edit made only here is left alone for the
  next backup to send, and an edit made on both PCs is a conflict rather than a lost change.
- **Nothing is overwritten silently** - a file both PCs changed is a question: keep this PC's
  copies (the next backup sends them) or take the other PC's copies; the version that loses is
  kept next to it as `name (conflict 2026-12-11 16-05-31).ext`.
- **Deletions are a question too** - a file deleted on the other PC is only reported; the app
  deletes it here only when you press the button. A second Sync with nothing to do costs one
  request and says the folder is already the same.
- **Sync runs in the History** - listed with the backups: how many files came in, how many
  were deleted here, and whether it failed.
- **Exit asks in the tray menu** - the Windows question box that appeared on *Exit* could come
  up behind other windows and swallow the clicks, so the app never closed. Now the first
  *Exit* warns that automatic backups stop and turns the item into *Exit anyway*; a second
  click within 30 seconds quits. A watchdog closes the app even if one of its threads hangs.
- **The window starts again when .NET is unhappy** - pythonnet's .NET Framework loader cannot
  always find its runtime assembly; the window then starts again with the .NET runtime (when
  `dotnet` is there), and if that fails the UI opens in the browser instead of leaving the app
  without a window.
- The window process is started from the data folder, not the program folder - with the
  program folder as the working directory pythonnet could not load its runtime at all.

## 1.2.1

Restore from a backup on any PC, and small steps around it.

- **Restore from files.ir** - on a new PC, pick one of your folders on files.ir and restore
  files from it; no existing job needed. The folder list shows only folders that really hold
  a Pastoo backup.
- **Carry on backing up** - after such a restore, give the folder the files are in now and
  the job continues from there: the next backup sends only what changed, instead of
  everything again.
- **Tick all / Untick all / Invert** in the restore tree, with a count of what is shown and
  chosen; they act on what the filter shows.
- **The Restore-from picker shows the size** of the folder you choose - how many files and
  how big its latest backup is (read for the chosen folder only).
- **A tray notification when a restore finishes** - how many files went back and where, or
  that it failed.
- **Restores in the History** - each restore is listed with the backups: what came back, how
  many files were already there, into which folder, and whether it failed.
- **Check the rest right after a restore** - a restored backup offers *Verify the backup
  now*, and *Check the backup* works on a PC that never backed that job up (it reads
  `_backup.json`).
- **Restore progress in percent** - the restore bar moves with the bytes downloaded, with
  the bundle count and the size next to it.
- **A faster "Restore from files.ir" list** - the folders are looked into a few at a time
  instead of one after another.
- **The API key stays with files.ir** - a download that redirects to the storage host no
  longer takes the `Authorization` header with it.
- Contract tests against a real local HTTP server for the files.ir API (answer shapes,
  paging, the download redirect, uploads, what headers go where).
- **A big file's restore carries on** - a file that goes up in parts (.parts) keeps the parts
  an interrupted restore already downloaded, and a leftover that does not check out is
  downloaded again.
- **A clear message for a backup from a newer Pastoo** - a `_backup.json` written by a newer
  version says so ("update Pastoo to open it") instead of a bare format number, in English
  and Persian.
- **Old versions kept to plan, even for a job that stopped changing** - retention is now
  enforced on the next run too (even when nothing changed, or after lowering keep_versions /
  keep_days), and empty `_versions` folders left behind by an interrupted backup are cleaned
  up. The Dashboard already shows how many old versions there are and how much space they take.
- **One small download first** - restore and *Check the backup* try the download server with
  a tiny request before starting, so an expired certificate or no network is one clear
  message instead of a failed bundle halfway through.
- **Faster restore and check** - up to four bundles download at the same time instead of one
  after another (files.ir takes a few seconds per request).
- `settings.json` is written again when Windows briefly locks it (a virus scanner or the
  indexer), instead of the save failing for no reason.
- **Less downloading** - `_backup.json` is read once per session instead of on every
  browse, version view and restore.
- The job's own skip rules are kept in `_backup.json`, so a job carried on from a restored
  backup keeps them.

## 1.2.0

- Automatic backups per job (daily at a time, or every N hours).
- A guard against mass deletion: an automatic backup stops for a look when it would delete
  or change a large share of the files at once.
- Persian interface (the window follows Windows, or set it in Settings).

## 1.1.0

- Incremental backups of folders to files.ir, in zip bundles.
- Restore files or folders from the latest backup or an old version.
- Check the backup: download bundles and compare every file's checksum.
