# The dashboard: specification

The dashboard was rebuilt ([#624](https://github.com/bennischober/ShrinkRay/issues/624), the maintainer's decision of 2026-12-26) and replaced the old one in [#906](https://github.com/bennischober/ShrinkRay/issues/906). This file says what it shows. The old dashboard, its screenshots and the mockup's source remain in git history.

## What counts

When two of these disagree, the higher one wins:

1. The hard invariants in `AGENTS.md` and `docs/encode-decision.md`.
2. This file.

A design change counts once it is in this file. All film names in the examples are invented.

## Decided

- **Four pages**: Overview, Films (with a page per film), Originals, Settings. There is no Jobs page: what is running, what comes next and what finished last is on the Overview; what happened to one file is on its page.
- **The delete buttons are shown, disabled**, with the sentence "Deleting from the dashboard isn’t available yet. Until then, delete originals in your file manager." Enabling them is a separate product decision (invariants 1, 3 and 10). The working delete flow in the mockup's source in git history (`deleting`, "Delete permanently", "Cancel") is reference only. No request and no route stands behind the buttons.
- **Commands on screen are commands that exist today.** A new command is a separate product decision.
- **The typeface is Atkinson Hyperlegible Next**, self-hosted; its licence is `ui/public/atkinson-next-OFL.txt`.
- **The dashboard reports; it does not control** (invariant 10).

## Where this file departs from the mockup

The mockup and its screens are kept in git history. It was drawn before the code was checked against it. These points were found by reading the code, and this file is right where the mockup is not:

| The mockup | Here | Why |
|---|---|---|
| "Stopped: disk almost full … Conversion resumes automatically" (`TroublePhone`) | "Stopped: disk almost full" / "600.0 MB left. New films wait until at least 1.1 GB is free. ShrinkRay then goes on by itself.", only while the watcher waits for space. Too little space for one film is an error of that film. | Four things happen when space runs out. (1) Before each look for new films the watcher (`engine/watch.py`) checks the disk it writes to. Below 1 GB (1,024³ bytes, so 1.1 GB here) it takes no film, and it goes on by itself once there is space. It says so in the log and in `status.space_wait_free_bytes`. (2) Before a conversion `check_disk_space` (`engine/pipeline.py`) compares the free space with that film’s size: too little fails this film, and the next one is tried. (3) If less than 1 GB is left during a conversion, the film fails and the whole job ends ([#910](https://github.com/bennischober/ShrinkRay/issues/910)). (4) After a conversion in place, `stage` (`replace.py`) moves the finished version beside the film before the swap with a rename when both are on one filesystem, so the disk needs room for it once; across filesystems it copies, so the disk needs room for it twice, and neither (2) nor (3) checks for that. If the copy does not fit, the new version is not used and is removed from the working folder at once while the film stands, and the next film is tried ([#915](https://github.com/bennischober/ShrinkRay/issues/915)). After (2), (3) and (4) the film is not tried again by itself when space is free, and each is shown as the error of its film. 38 GB is far above the limit of the first case. |
| "Read error at 1:31:07 of 1:52:40" | "The file could not be converted." The raw text is under Technical details. | The only details of what went wrong are one text (`failures.newest[].error`). It has no position in the film. |
| "The incomplete output was discarded" and, as the first advice, to check the film (`FilmFailedPhone`) | No word about an output, and the cause under Technical details comes first. | The same error also covers a film whose conversion never started, and causes that have nothing to do with the film, such as a missing HandBrakeCLI. |
| "ShrinkRay retries when the file changes" | "ShrinkRay tries again when the file changes or after a restart." | The watcher skips a file it has seen until its size or time changes; the backlog at start takes every film that has no finished conversion. The second half needs `app.auto_backlog`, which the container turns on. |
| "ShrinkRay compared the new version with the original" and the history step "Compared with the original" | "ShrinkRay converted short pieces of this film as a test and compared them with the original." No such history step. | The score is measured on test pieces before the conversion (`search_quality`, mean over the pieces). The finished file is checked for size and tracks, not measured again. |
| "100 would be an exact copy" | "100 is the highest score." | VMAF does not promise 100 for an identical picture. |
| "Every smaller size it tried looked different from the original" | "No setting reached the required quality of 96." | That is what `target unreachable` means. |
| "Converting it now could spoil the picture" (HDR) | "ShrinkRay can’t measure the quality of an HDR film yet, so it leaves it alone." | That is the reason in `docs/encode-decision.md`, gate 1. |
| "It is too short. There is too little to gain from a few minutes of video", for a film of five minutes | "It is shorter than a minute and a half." | `MIN_ENCODE_SECONDS` is 90. |
| "testing a film takes half an hour to two hours, converting it one hour to most of a day", "By tomorrow: probably the first smaller film" | Left out. | No measurement supports them (invariant 12). |
| A time left for the test ("Less than an hour left") | Left out. | A test tries one setting after another until it finds the right one. How many it will need is not known before it ends. |
| A time left for the whole library ("Roughly 10 months left", "About 7 weeks: Every film looked at") | Left out. | How many of the waiting films will be converted or left alone is not known, a film takes seconds or most of a day accordingly, and pauses and the time window count into any past pace. |
| The restore command puts paths in double quotes | Single quotes, with `'` written as `'\''` | A name with `$`, a backtick or `"` would otherwise run or break in the operator's shell. |
| "No films found" / "The folder /media is empty" (`NoFilmsPhone`) | "No films listed" / "It looked through /media and has no film in its list." | The server only knows its list. A film the watcher skips is not in it ([#936](https://github.com/bennischober/ShrinkRay/issues/936)), and a watcher that did not start has not looked. |
| Rows with name and second half only (Originals) | each row also names the folder of its film | Films in different folders can have the same file name, and their originals would read the same ([#809](https://github.com/bennischober/ShrinkRay/issues/809) asks for the folder). |
| "Each one belongs to a film that already has a smaller version" (Originals) | "ShrinkRay kept each one when it put a smaller version in its place", and a group of its own for originals that may be the only copy | Somebody can delete or move the smaller version afterwards. The original is then the last copy, and the page must not advise deleting it. |
| The hint about another container name stands only on Settings | On every page that shows a command, once, under the first one | `docs/docker.md` names the container `shrinkray`, the README `shrinkray-app`, and Compose makes its own name. |

## Look

### Colours

| Name | Light | Dark | Used for |
|---|---|---|---|
| `bg` | `#FFFFFF` | `#141A20` | page, header, phone bar |
| `soft` | `#F1F2F4` | `#212930` | boxes, code, the "original" part of a bar |
| `line` | `#D3D7DB` | `#3A444D` | separators only, never the edge of a control |
| `ink` | `#141A20` | `#F4F1EC` | text, bar outlines, borders of buttons and inputs |
| `mut` | `#515A63` | `#AEB6BD` | second-rank text, borders of Copy buttons and unselected filters |
| `fill` | `#FFB347` | `#FFB347` | the filled part of a bar, always with an `ink` edge |
| `ok` | `#2E7D4F` | `#6CC08B` | the state dot |
| `err` | `#C62828` | `#FF8A80` | the state dot, the warning sign |

The same in both themes: the sidebar's selected row `#29323A`, its text `#C5CACF` (selected `#FFFFFF`), its selected icon `fill`, the error badge `#C62828` with `#FFFFFF`. The sidebar itself is `#141A20` in light and `#0D1216` in dark. The access-key page is always dark: page `#141A20`, code box `#0D1216`, borders `#66717B`, second-rank text `#C5CACF`, the button `#FFB347` with `#141A20`.

Text in `ink`, `mut` and `err` reaches at least 5:1 on `bg` and `soft` in both themes (computed from these values). `fill` on light `bg` is 1.8:1, so a bar is never recognisable by its fill alone: the outline carries it.

An estimate is hatched: `repeating-linear-gradient(135deg, fill 0 5px, transparent 5px 10px)` with a dashed `ink` edge. A measured size is solid.

### Type

Atkinson Hyperlegible Next, then `Verdana, sans-serif`; weights 400, 500, 600, 700; `font-variant-numeric: tabular-nums` everywhere. Code uses the browser's `monospace`.

| Size | Weight | Used for |
|---|---|---|
| 26 px, line height 1.04 to 1.15, letter spacing −0.01 to −0.02 em | 700 | the state sentence, page titles |
| 20 px, line height 1.1 to 1.25 | 700 | section headings |
| 19 px | 700 | the heading in a film's result box; "First estimate" |
| 18 px | 700 | the running film's name; the state line in the phone header of the other pages; input text (400) |
| 17 px, line height 1.45 | 400; 600 for buttons, labels and names; 700 for error headings | body |
| 16 px | 400 | the sentence under the state, status lines in lists, bar labels, technical details |
| 15 px | 400 | the second half of a file name, legends, the phone bar, the sidebar's state line, code in boxes |
| 14 px | 700 | the error badge |

The brand is 20 px in the sidebar, 19 px on a phone, 22 px on the access-key page.

### Space and shape

- Text column at most 760 px wide, running text at most 62 characters.
- Page padding: computer `40px 48px 56px` (the side rail carries the brand; no header); phone `28px 24px 36px`, header `12px 24px 14px`, on the Overview `16px 24px 0`.
- 40 px between sections, 18 px inside a page's first block, 12 to 16 px between a heading and its content. List rows have 10 px above and below and a 1 px `line` on top.
- Buttons and inputs: corners 4 px, height at least 44 px (search and key inputs 52 px), side padding 14 to 16 px, border 1.5 px `ink` (Copy: 1 px `mut`). A disabled button has a 1.5 px dashed `mut` border and `mut` text.
- Bars: space story 30 px, a film's sizes 26 px, quality 16 px, running film 14 px (corners 2 px), collection 12 px; border 1.5 px `ink`.
- Boxes have no border, no shadow and no rounded corners; code boxes have 4 px corners.
- Focus: 3 px outline in the current text colour, 3 px outside (4 px inside for the sidebar).

### Computer and phone

The phone layout applies below 760 px of width.

| | Computer | Phone |
|---|---|---|
| Navigation | sidebar, 220 px, icon and word, rows 48 px; selected: `#29323A` ground, amber icon, weight 700 | bar at the bottom, four words without icons, 54 px high, always visible; selected: 3 px line on top (`ink` light, `fill` dark), weight 700 |
| Error count | red badge on "Films", read out as "2 errors" | none; the state line in the header says it |
| State on the other pages | at the foot of the sidebar | second line of the header |
| Error block | label and text side by side, label column 132 px | label above text |
| Time left | right of "7% done" | on its own line when it does not fit |
| Originals row | text, "Copy path", "Delete" in one row | buttons under the text |

On a phone the Overview's header scrolls away; the header of the other pages stays.

### Behaviour

- The state sentence is the page's `h1` on the Overview; every other page has its own `h1`. The selected navigation entry has `aria-current="page"`.
- A list row is one control and one tab stop; its accessible name is its text. Its `title` is the full file name.
- A long name is cut with an ellipsis in lists and wraps on the film's page, anywhere if needed. In a list the cut is in the middle: the name's last 12 characters (half of a name shorter than 24) stay in sight, so that names which differ only there read differently. Where wide characters make even that end wider than three quarters of the room for the name, the end is cut at its beginning too. A cut never falls inside what reads as one character (a letter and its accent stay together). Names and paths are read from left to right with each right-to-left run isolated, so that a year, a resolution and an extension stay behind their title. A run goes from a title's first right-to-left letter to its last, with the digits and the brackets between them; a number it begins with belongs to it too, and so does a short number that ends the title (up to three digits, as of a sequel), but not one that belongs to what follows it, as in "5.1", a date or a Latin title behind it. A name that starts right to left, or one where right-to-left text would lie across or behind the cut, is not cut in the middle, and a title wider than the row is cut at its own end. Nothing scrolls sideways.
- A name is split at its first " - ": the part before it is the heading, the rest the second line. A name without " - " is all heading. The split is only for reading; nothing depends on it (invariant 2).
- "Copy" puts the text on the clipboard and then reads "Copied". It says so only when the browser did copy; otherwise the text is selected for the operator. Browsers offer the clipboard only on `https` and on `localhost`, and the usual address of a NAS is neither.
- Lists show 30 rows; "Show 30 more" adds 30.
- Search matches when every typed word is part of the file name (as "On every page" defines it), in any order, without regard to case or to how an accent is stored (composed or decomposed). The count is announced (`aria-live="polite"`).
- A page opens at its top, and the focus is on its heading. Going back to a list, by the browser's Back, by "All films" or by Escape on a film's page, restores the scroll position and the number of rows shown, and focuses the row, also when the film’s page was reloaded in between. "All films" goes back in history when the list is the page before.
- Every page has its own browser title: "Films · ShrinkRay", on a film's page "*file name* · ShrinkRay".
- There are no keyboard shortcuts beyond Escape on a film's page.
- Nothing moves except numbers and bar lengths; with `prefers-reduced-motion` they change without a transition.
- Colour never carries a meaning alone: every state has words.

### Words

| Say | Not |
|---|---|
| convert, converting | encode, transcode |
| test, testing, short pieces | probe, CRF search, sample |
| made smaller, smaller version | encoded, output |
| left alone | skipped |
| original | retained file, source |
| quality 96 out of 100 | VMAF 96 (only under Technical details) |
| errors | needs attention, failures |

CRF, VMAF and internal reasons appear only under Technical details. "Films" is the maintainer's word for the library. It is not exact for a library that also holds series, and nothing the server sends tells a film from an episode, so the dashboard cannot choose the word by itself; it stays "Films" unless this file changes.

Sizes: below 1 GB in MB with one decimal (a non-zero size below 0.05 MB as "< 0.1 MB"; free space is rounded down, so a non-zero free space below 0.1 MB also reads "< 0.1 MB"), below 1,000 GB whole GB, from there TB with one decimal; a no-break space before the unit; an estimate says "about" and "estimated" or "(estimate)". Numbers have a thousands comma. Times are the browser's local time (the server sends UTC): "today", "yesterday", then "19 Dec", with the year when it is not this year; with a clock time "25 Dec, 09:20".

## The pages

In the tables, **Source** names the field as `ui/src/lib/api.ts` types it: `status`, `jobs`, `failures` and `library` are parts of `/api/snapshot`, `movie` is `/api/movie`, `event` is the merged live event of `/api/events` for the running job. **State** is one of:

- **sent**: the field holds the value;
- **computed**: the browser works it out from sent fields;
- **partly**: sent, but wrong or absent in a case that is named;
- **missing**: the server does not send it. The page leaves the line out until it does. [#900](https://github.com/bennischober/ShrinkRay/issues/900) delivers it or removes it here.

### On every page

| Shown | Source | State |
|---|---|---|
| The state sentence | see the table of states | partly |
| Error count ("2 errors") | `failures.ids`, the `library` rows with `missing`, the failed runs (`failedRuns(jobs, status.roots)` in `api.ts`), the files and folders a finished run reports failed that no failure or library row names (`failedJobFiles(jobs, status.roots, { failures: failures.newest, library, unreadableFolders: status.unreadable_folders ?? [], unreadableFoldersAt: status.unreadable_folders_at ?? null })` in `api.ts`), and the folders the watcher could not list (`status.unreadable_folders`, [#935](https://github.com/bennischober/ShrinkRay/issues/935)). The badge on "Films" leaves the runs, those files and the folders out, because the Films page lists films | partly: a file with both a failure and `missing` counts once, but only the newest 100 failures carry a path ([#952](https://github.com/bennischober/ShrinkRay/issues/952)); a scan job's unreadable-folder message is suppressed when `status.unreadable_folders` already lists the folder, is settled once a watcher walk after the job's `finished_at` published the list without it (`status.unreadable_folders_at`), and otherwise counts once as that folder's entry, so one folder counts once ([#1040](https://github.com/bennischober/ShrinkRay/issues/1040)) |
| "Last contact 09:46" | the browser's own time of the last answered poll | computed |
| A film's file name: lists, headings, the film's page, `title`, search | the last part of the path: `library[].path`, `movie.file.path`, `event.file.path`, `failures.newest[].path`, `payload.paths` of a job for one film, `source_path` in Originals. **Never `name`**: `library[].name` and `movie.file.name` have no extension, and for a file with "title" or "_t0" in its name they hold the name of its folder (`get_name`, `engine/scan.py`) | computed |
| A film's size now | `library[].size`; on its page in the conversion bars and the original's wording; left out when it is empty | sent |

The last part is what follows the last `/`; in a path without `/` (a server on Windows), what follows the last `\`.

**Commands.** Every `docker` command this file has the dashboard show is for the container. `status.in_container` is `true` when the server found the file Docker or Podman puts in each container. Without it nothing proves either way, so the field is empty, never `false`. The page goes by the last status it got; a page that never got one treats the value as empty. While it is empty the page shows no `docker` command, nor the sentence about another container name. The access key page is the one exception: it never has a status, so it always shows its `docker` command. Elsewhere:

| Where | While `status.in_container` is empty |
|---|---|
| The command under an Overview state | left out together with its lead |
| "What to check", server answers with an error, step 3 | "If it stays, look at what ShrinkRay reports, on the server." |
| "What to check", no films, step 3 | "Can ShrinkRay read the folder? Look at it in a terminal on the server. It should list your films." |
| `docker restart shrinkray` under an error | the command is left out; the sentence that says to restart stays |
| Film not in its place | in place of the lead and the command: "To put the original back, on the server, take .shrinkray-original off the end of its name." The sentence about Technical details stays |
| The page of one film and Originals, bringing an original back | in place of the sentence that says to paste the command, or of "To bring it back:": "To bring it back, on the server, run shrinkray retained restore with the film’s path." When it may be the only copy: "To bring it back, on the server, run shrinkray retained restore with the film’s path. It puts the original back in the film’s place and keeps any file there as .shrinkray-previous (it refuses if that name is taken). ShrinkRay leaves the film alone until its bytes change." The sentences around it stay. |
| Originals, the box | the sentence that leads to the command and "The list also contains originals that may be the only copy." are left out; "Each original sits beside its film and has .shrinkray-original at the end of its name." stays while there are originals |
| Settings, under the heading | "Settings are read-only here. To change one, open `shrinkray setup` in a terminal on your server." |
| Settings, "Originals are kept until you delete them" | "This command lists them." and the command are left out |

### Overview

In this order: the state with the running film, a command if one helps, errors, the space story, how far the collection is, new in your folder, up next, finished last. A section without content is left out. With no contact, a server that answers with an error, no films or on the first day, the sections named in the table replace everything below the state. The errors stay above them on the first day and with no films, so that a failed run is never hidden.

#### States

| State | Sentence, then the line under it | Dot | Rest of the page | How the page knows | State of the data |
|---|---|---|---|---|---|
| Converting | "Converting" (elsewhere "Converting, 7% done") | ok | running film | `event.stage` `encode` | sent |
| Converting with errors | "Converting, 2 errors" / "Other films in the queue are not affected." (the second line is left out when one of the errors is a failed run) | ok | running film under the word "Converting", then errors | as above and the error count | partly ([#952](https://github.com/bennischober/ShrinkRay/issues/952)) |
| First day | "Testing film 1 of 412" | ok | running film, "No results yet", "New in your folder" | no film made smaller or left alone yet; `status.run`: film `done` + 1 of `total`, raised to the found line's count (`library` plus the copying files without a row) when that is larger | sent. The watcher’s jobs, one per film, count as one run, which grows while it finds films. A run that a restart resumes counts from 1 again. A film still being copied is counted once in the heading whether or not the run already lists it (a folder run does, a watcher run queues it later); the heading's "of N" never falls below the found line below |
| All done | "Idle, 412 of 412 done" / "Queue is empty. Last film finished 3 days ago." | ok | no running film, no "Up next" | no running or queued job, no film waiting; newest `library[].encode.encoded_at` | computed |
| Paused | "Paused since 25 Dec, 21:30" / "No films are converted until you resume." | mut | command | `status.paused_by` is `operator`; since when: `status.paused_since` | sent. Since when the flag file in the data folder was written; when that cannot be read the field is empty and the sentence is "Paused" |
| No contact | "No connection to server" / "Current status unknown. Last contact today at 09:46." | err | command, "What to check"; on a phone "Last contact 09:46" beside the brand; no numbers, no lists | no answered poll for longer than `STALE_AFTER_MS` (22 s, `connection.ts`), or none at all when "First load" ends, and the last attempt got no answer. A poll is answered when it brought a snapshot. Without any answered poll the line is only "Current status unknown." and "Last contact" is left out. Not `deriveConnection`'s `stale`: that is also true while only the live events are interrupted | computed |
| No films | "No films listed" / "ShrinkRay is running. It looked through /media and has no film in its list." While `status.first_scan_done` is false (only with a stopped watcher) the second sentence is "ShrinkRay has not finished looking through /media." After a failed run of the kind `scan` it is "ShrinkRay could not finish looking through /media." | err | errors, command, "What to check" | `library` is empty, and `status.first_scan_done` or `status.watcher` `stopped`; `status.roots`; `failedRuns` | sent. An empty list after the first scan does not mean an empty folder: a film the watcher skips (shorter than 90 s, or HandBrakeCLI not found) is not in the list, and no value says so ([#936](https://github.com/bennischober/ShrinkRay/issues/936)). The watcher gives a file that is still being copied no library row until it settles: `status.copying` names it, and the page shows it as a film in the Films list and under "New in your folder" ([#970](https://github.com/bennischober/ShrinkRay/issues/970)). A scan that catches it unfinished writes a stat-only row, which `status.copying` still marks as being copied. While the library is empty or every waiting film is being copied, the page says "Being copied" instead, and "All done" waits while a copy is arriving ([#945](https://github.com/bennischober/ShrinkRay/issues/945)). A folder that cannot be read keeps `status.first_scan_done` false, so the page stays at "Scanning", and an error block names it from `status.unreadable_folders` or from a finished scan job's unreadable-folder message when the list lacks it ([#935](https://github.com/bennischober/ShrinkRay/issues/935), [#1040](https://github.com/bennischober/ShrinkRay/issues/1040)); a folder that becomes unreadable after the first scan is reported in the same field on the next pass (within 4 minutes while the watcher is held back) ([#935](https://github.com/bennischober/ShrinkRay/issues/935)) |
| Disk almost full | "Stopped: disk almost full" / "600.0 MB left. New films wait until at least 1.1 GB is free. ShrinkRay then goes on by itself." | err | errors, then the action and the button of "Too little space" (see Errors) without the restart, also when no film has that error | `status.space_wait_free_bytes` has a number (the watcher waits for space) and no film is at work. No failure is recorded for it | sent: the free bytes on the disk the watcher checks (the first watched folder’s, or the output folder’s), as of its last look, at most a few minutes old. Shown rounded down, so that it never reaches the 1.1 GB it waits for. "By itself" is true for new films; the rest of a run that a full disk ended waits for a restart ([#910](https://github.com/bennischober/ShrinkRay/issues/910)) |

The commands:

| State | Lead | Command |
|---|---|---|
| Paused | "To resume, type this on your server and choose Resume:" | `docker exec -it shrinkray shrinkray setup` |
| No contact | "To start ShrinkRay again, type this on your server:" | `docker start shrinkray` |
| Server answers with an error (not drawn) | "To see what ShrinkRay reports, type this on your server:" | `docker logs --tail 50 shrinkray` |
| No films | "To see what is in the folder, type this on your server:" | `docker exec shrinkray ls /media` (the first of `status.roots`, quoted like the restore command) |

Under the first command of a page: "If your container has another name, use that in place of the first “shrinkray”." Without `status.in_container`, see "On every page".

**What to check**, no contact: 1. "Is your phone or computer on your home network?" 2. "Is the server switched on? Your other services on it should open too." 3. "If both are fine, start ShrinkRay again in a terminal on the server." Then: "Your films don’t depend on this page. An unfinished conversion never replaces a film. This page tries again by itself." Once a poll is answered, the state changes.

**What to check**, server answers with an error: 1. "Did ShrinkRay just start? Wait a minute. This page tries again by itself." 2. "Do you open this page through a reverse proxy? Then the error can come from the proxy because ShrinkRay is not running." 3. "If it stays, look at what ShrinkRay reports, with the command on this page." The two sentences below the list are "Your films don’t depend on this page. An unfinished conversion never replaces a film."

**What to check**, no films: 1. "Are your films really in /media? A different folder on the server may be connected under that name." 2. "Is the disk with your films switched on and connected?" 3. "Can ShrinkRay read the folder? Look at it in a terminal on the server with the command on this page. It should list your films." Then: "ShrinkRay looks again every few minutes. Once a film is in its list, this message disappears." (The watcher looks every 1 to 4 minutes.) With `status.watcher` `stopped` these two sentences are left out: nothing looks. With `status.encode_window` `closed` the first is "ShrinkRay does not look for new films until its time window opens. Settings shows the hours under “Time of day”."

#### States the mockup does not draw

The server has these too, and [#902](https://github.com/bennischober/ShrinkRay/issues/902) needs a sentence for each. They follow the same layout; the words are this file's.

| State | Sentence, then the line under it | Dot | How the page knows |
|---|---|---|---|
| First load | "Connecting" | mut | no poll has been answered yet, none has failed, and the page has waited less than 10 seconds; no number is shown. Not `connection.ts`'s `loading` alone: that lasts as long as there is no snapshot, also when every poll fails ([#811](https://github.com/bennischober/ShrinkRay/issues/811)) |
| Server answers with an error | "The server answers with an error" / "Error 502. Current status unknown. Last contact today at 09:46." The rest of the page is as with "No contact", with its own command and "What to check". | err | as "No contact", but the last attempt did get an answer: a status other than 200 and 401, or a 200 that is not a snapshot (then "The answer could not be read." in place of "Error 502."). "Last contact" is left out when there was none |
| Live events interrupted | the sentence of the state that applies, without a percent. Under the running film, in place of percent, bar, position and time left: "Live progress is interrupted. It comes back by itself." | as the state | polls are answered, but `eventsConnected()` is false (`progress.svelte.ts`). The note appears after 10 seconds, so that a page being opened does not flash it. What is running then comes from the poll, see "Which state is shown". That it comes back is true only if the page opens the stream again itself: after a status other than 200 the browser does not ([#811](https://github.com/bennischober/ShrinkRay/issues/811)) |
| Starting | "Starting" / "ShrinkRay is checking for interrupted work. This can take a few minutes." | mut | `status.starting` |
| Scanning | "Looking through your folder" | ok | `event.stage` `scan`, `event.run`; or `library` is empty, `status.first_scan_done` is false and the watcher is running and not held back (no pause, no closed time window, no wait for space) |
| Preparing | "Preparing" (with errors "Preparing, 2 errors") / "ShrinkRay is checking which films are next." | ok | a job of the kind `plan` or `encode` is running and has named no stage yet. It first walks the folder, and an `encode` job also checks every film that is already converted (`resolve_movies`, `finished_movies`); it sends no event during that time, which grows with the library. The stage `paused` without `status.paused_by` counts the same: the pause has ended and the next film has not begun. The rest of the page is as with "Nothing running, films waiting"; before the first result it is as on the first day, without the running film |
| Testing, later than the first day | "Testing" | ok | `event.stage` `decision`, `bars`, `samples` or `crf-search` |
| Last checks | "Finishing" | ok | `event.stage` `verify` or `swap` |
| Paused while a film is running | "Pausing after this film" | mut | `status.paused_by` (the operator or a manual encode) and a film at work |
| Outside the time window | "Waiting until 22:00" / "ShrinkRay converts films only between 22:00 and 06:00." | mut | `status.encode_window` `closed` and no film at work; `config.app.encode_window_start`, `encode_window_end` |
| Started by hand | "Waiting for a conversion you started yourself" | mut | `status.paused_by` is `manual_encode`, and no film at work |
| Not working | "Stopped" / "ShrinkRay can’t work on films. Restart it on the server." Reason under Technical details. | err | `status.worker` `stopped` and not `starting`; `worker_error` |
| Not watching | an error block: "New films are not noticed", "ShrinkRay stopped watching your folder. Restart it on the server." Reason under Technical details. | as the state | `status.watcher` `stopped` and not `starting`; `watcher_error` |
| Settings file not accepted | an error block: "Settings not applied", "ShrinkRay keeps using the previous settings." | as the state | `status.config_error` |
| Being copied | "Being copied" (with errors "Being copied, 2 errors") / "1 film is still being copied. Its turn comes once the copy is complete." | ok | `status.copying` is not empty, `library` is empty or every waiting film is named by `status.copying`, and no earlier state applies ([#945](https://github.com/bennischober/ShrinkRay/issues/945)) |
| Idle with errors | "Idle, 2 errors" | ok | as All done, with an error count |
| Nothing running, films waiting | "Idle, 555 of 2,999 done" / "2,444 films are waiting for their turn." With errors the sentence is "Idle, 2 errors". With a failed run of the kind `encode` the line under it is "2,444 films are waiting. The run that converts them failed." | ok | none of the other states applies |

#### Which state is shown

Several conditions can be true at once: a film goes on being converted after the time window has closed, for example. The page checks them in this order and shows the first that applies:

1. The server answers 401: the access key page.
2. First load. It ends with the first failed poll, or after 10 seconds without an answer.
3. No contact, or Server answers with an error. The last attempt decides which of the two.
4. Starting.
5. Not working.
6. **A film is at work**, that is, a job is running and its stage is `decision`, `bars`, `samples`, `crf-search`, `encode`, `verify` or `swap`. With `status.paused_by` the sentence is "Pausing after this film". Otherwise the stage decides: "Converting" (with errors "Converting, 2 errors"), "Finishing", or "Testing" (on the first day "Testing film 1 of 412"). A closed time window changes nothing here: it holds back new jobs and never stops the running one.
7. Paused by the operator. It comes before the time window, because the window's opening does not end it.
8. Started by hand.
9. Scanning. It comes before "No films", because an empty list says nothing until the first scan has ended (`status.first_scan_done`). While the watcher is held back it has not looked, so that the step of what holds it applies.
10. Preparing. It comes before the time window for the same reason as a film at work: the job is already running.
11. Disk almost full. It comes before "No films", because a film that arrives now is not in the list yet. It never meets a pause or a closed window: the server sends `status.space_wait_free_bytes` as empty during both.
12. Being copied, only while `status.copying` is not empty and every waiting film is being copied (or the library is empty). A catalogued film whose file is copied again counts as waiting, also when it has a result from before, and a stat-only row named by `status.copying` counts as being copied. An empty library that holds a file still arriving is not "No films", and an all-done library is not "All done" while a copy is arriving ([#945](https://github.com/bennischober/ShrinkRay/issues/945)).
13. No films, only once `status.first_scan_done` is true or the watcher is stopped. A stopped watcher that has not finished a scan says nothing about what the folder holds, see the table.
14. Outside the time window. It comes before "All done", because ShrinkRay does not look for new films while the window is closed.
15. All done, with errors "Idle with errors".
16. Nothing running, films waiting. No job is running here; a running one is in step 6, 9 or 10.

The error blocks "Not watching" and "Settings file not accepted" are not part of this order. They stand beside whichever state is shown from 4 on, like the errors of single films, but not where the state replaces the rest of the page. "No films" does not: it shows the two blocks above its errors.

The stage is `event.stage`, and it counts only while `jobs` holds that job as running. While the live events are interrupted, the stage comes from `jobs` alone (sent): a running row whose `payload.pipeline` is set belongs to one film, `payload.paths[0]`. Its kind `encode` means converting and includes the last checks; `decision` and `crf-search` mean testing. A running row of the kind `scan` means scanning. A running row of the kind `plan` or `encode` without `payload.pipeline` is the run over the folder (or the watcher’s one film); with no running row beside it that has `payload.pipeline`, it means preparing. Between two films or two steps a poll can meet the same picture for a moment, and the sentence is true then as well.

#### The running film

| Shown | Example | Source | State |
|---|---|---|---|
| Name, link to its page | Harbour Lights (2014) | `event.file.path` | sent |
| Bar and percent | 7% done | `event.encode.percent` | sent |
| Time left, end | About 7 hours left, until around 17:00 | `event.encode.eta_seconds`, or the measured pace (`encodeEta`) | computed; left out while unknown |
| Position in the film | 8 min 16 s of 1 h 58 min of film converted. | `event.encode.percent` × `library[].duration` | computed |
| Size | File size: 42 GB now, about 6 GB after conversion (estimate) | `library[].size`, `event.chosen.predicted_bytes` | sent; the whole-file estimate includes the copied audio and subtitles ([#778](https://github.com/bennischober/ShrinkRay/issues/778)) |
| Testing: one field per piece, "Test 3, piece 4 of 5" | | `event.probe.index`, `event.probe.sample`, `event.probe.samples` | sent while a test runs; how many tests there will be is not known |
| Testing: sign of life | Last sign of progress a few seconds ago. | the browser's time of the last event | computed |
| Testing: note | If the test saves less than 15%, the film is left alone. | `config.quality.min_saving_percent` | sent |

While `event.probe.sample` is empty (while the black bars are measured and the pieces are cut), the page shows no fields, with the sign of life.

#### Errors

"Errors (2)", then per error the warning sign, a title, and three labelled answers; the button "Show details" opens the film. The server's text stands under Technical details on the film's page, to which the actions below point; a block without a film page holds it itself. A failed run comes first, then the folders the watcher could not list, then the failure rows, then the files a finished run reported failed, then missing films. A film has one error entry, also when it has both a failure and `missing`; the order of the status lines under "Films" decides which.

| Error | Title | Error | File status | Action | Source | State |
|---|---|---|---|---|---|---|
| Conversion failed | "Conversion failed: Second Winter (2004)" | "The file could not be converted." | "Original unchanged." | "Look at the cause under Technical details first. If it is about the film itself, check that the film plays to the end, and replace it if it is damaged. ShrinkRay tries again when the file changes or after a restart." | `failures.newest[]`: `kind` `failed`, so every cause that no other row names, also a missing HandBrakeCLI or a failed test; `path`, `error`, `failed_at` | partly ([#952](https://github.com/bennischober/ShrinkRay/issues/952)) |
| Too little space | "Not enough disk space: Second Winter (2004)" | "38 GB free, up to 42 GB needed." | "Original unchanged." | "Free up disk space. 182 originals use 4.6 TB. The Originals page lists them, and you can delete them in your file manager." (without those that may be the only copy, see Originals) Button "See the originals". | `failures.newest[]`: `kind` `no_space`, with `free_bytes` and `needed_bytes`. Only the check before a conversion measures the two; when they are empty (the disk filled during the conversion, or the system reported a full disk) "There is no free space left." stands in their place | sent |
| Folder cannot be used (not drawn) | "Folder not usable: Second Winter (2004)" | "ShrinkRay could not use the folder it has to write to, so the conversion did not start." | "Original unchanged." | "Check that ShrinkRay may write to the folder named under Technical details. Then restart ShrinkRay. It tries the film again; a film being converted starts over." and `docker restart shrinkray` | `failures.newest[]`: `kind` `folder_unusable`, set when the working folder for the new version cannot be made beside the film, the folder’s lock cannot be taken (`engine/lock.py`) or a subfolder cannot be created in the output folder. The folder is the film’s own, or the one in the output folder | sent; with a full disk the kind is `no_space` instead. A new permission does not change the film, so nothing takes it up without the restart, which needs `app.auto_backlog` |
| Conversion not used (not drawn) | "New version not used: Second Winter (2004)" | "The conversion finished, but ShrinkRay did not use the new version." and the reason, see below | "ShrinkRay did not touch the film and does not keep the new version." | "ShrinkRay tries again when the file changes or after a restart." | `failures.newest[]`: `kind` `not_used`; the reason from `error`, see below | sent |
| Error after converting (not drawn) | "Error after converting: Second Winter (2004)" | "The conversion finished and the new version was saved. Then ShrinkRay reported an error." | "The film has been converted. If the new version took the original’s place, the original is kept beside it." | "Look at the cause under Technical details. Check that the film plays to the end, and do not delete its original before you have." | `failures.newest[]`: `kind` `after_replace`; `error` | sent |
| Film’s place is empty (not drawn) | "Film not in its place: Second Winter (2004)" | "ShrinkRay was interrupted while replacing the film, or could not finish." | "The film’s place is empty. Its original is kept beside it." With `empty_now` empty, see below. | "To put the original back, type this on your server:" and `docker exec shrinkray shrinkray retained recover --dir '<folder of the film>'`, then "If that does not help, Technical details say what stopped it and where the original is." | `failures.newest[]`: `path_empty` is `true` and `empty_now` is not `false`, see below | sent: `empty_now` is looked at on every poll. It is empty when the server cannot tell, for example when the folder is gone, or when neither an original nor a staging copy is beside the empty place |
| Film back in its place (not drawn) | "Replacing did not finish: Second Winter (2004)" | "ShrinkRay could not finish replacing the film and left its place empty for a while." | "A file is in the film’s place again. ShrinkRay cannot say whether it is the film as it was before." | "Check that the film plays to the end. If Technical details name an original or a copy, do not delete it before you have compared it with the film." | `failures.newest[]`: `path_empty` is `true` and `empty_now` is `false`, whatever the `kind` | sent |
| A run failed (not drawn) | by the kind of run, see below | see below | "Films it did not reach are unchanged." | "Look at the cause under Technical details, for example a folder that ShrinkRay may not write to. Once it is fixed, restart ShrinkRay; a film being converted starts over. If Settings says “After a restart: every unfinished film”, ShrinkRay then takes these films up again. If not, the run does not start again by itself." and `docker restart shrinkray` | `failedRuns(jobs, status.roots)`: `kind`, `payload.paths`, `error` | sent; the jobs hold the newest 100 finished runs. Starting again needs `app.auto_backlog`, which the container turns on; the action says so through the Settings title, so it holds with the setting off |
| Folder cannot be read (not drawn) | "Folder cannot be read: /media/Movies" | "ShrinkRay cannot list the folder '/media/Movies'." | "What it holds is not in the list." | "Check that the folder is there and that ShrinkRay may read it on the server." For a scan job's message, the same followed by "The error clears when ShrinkRay's next look through the folder can read it, or when a scan finishes without reporting the folder. If the watcher is stopped, restart ShrinkRay so it looks through the folder again. If Settings says “After a restart: every unfinished film”, a restart scans your folder again; if it says “After a restart: only new and changed films”, open shrinkray setup in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again." and `docker restart shrinkray` | `status.unreadable_folders`: the folders the watcher could not list in its last walk, one entry each; plus `failedJobFiles(jobs, status.roots, { failures: failures.newest, library, unreadableFolders: status.unreadable_folders ?? [], unreadableFoldersAt: status.unreadable_folders_at ?? null })`: an unreadable folder a finished scan job reports when the list does not already name it and no watcher walk after the job's `finished_at` has published the list without it ([#1040](https://github.com/bennischober/ShrinkRay/issues/1040)) | sent; updated on every full watch pass, also after the first scan, and while paused, outside the encode window or low on disk by a read-only walk every 4 minutes (not per poll or fs event); empty while the watcher is stopped. `status.unreadable_folders_at` is when the walk that published the list ran, `null` until a walk has run and while the watcher is stopped; a finished scan job's message shows while the watcher is stopped or before a walk after the job's `finished_at` has published the list, is suppressed when the list already names the folder, and is settled once `unreadable_folders_at` is after the job's `finished_at` without the folder, so when the folder becomes readable again the error clears on the watcher's next look; a newer finished scan settles it too. No film page, so no "Show details"; the folder is named in the title and the error, with the server's escaped odd bytes; a folder name with its own apostrophe is named without the prose quotes |
| A file a run reported failed (not drawn) | "Could not read: x.mkv", "Could not test: x.mkv" or "Conversion failed: x.mkv", by the kind of run | "ShrinkRay could not read the file, so it is not in your list." / "The file could not be tested." / "The file could not be converted." | "ShrinkRay did not change the file." | "Look at the cause under Technical details first. If it is about the film itself, check that the film plays to the end, and replace it if it is damaged. ShrinkRay tries it again when the file changes. If Settings says “After a restart: every unfinished film”, restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. If it says “After a restart: only new and changed films”, open `shrinkray setup` in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. The error clears when a scan finishes without reporting the file." and `docker restart shrinkray` | `failedJobFiles(jobs, status.roots, { failures: failures.newest, library, unreadableFolders: status.unreadable_folders ?? [], unreadableFoldersAt: status.unreadable_folders_at ?? null })`: the newest finished (`done`) `scan`, `plan` or `encode` run of each kind per folder — a scan's `result.errors` strings (read error, except the unreadable-folder message when `status.unreadable_folders` already lists that folder or when a watcher walk after the run's `finished_at` published the list without it (`status.unreadable_folders_at`); otherwise it is a folder entry, [#1040](https://github.com/bennischober/ShrinkRay/issues/1040)), a plan `plans[]` entry with `state` `error`, an encode `outcomes[]` entry with `state` `failed` (or a declined swap) — when no `failures` row or `library` row names the file; a run whose result the job list omitted (`result_omitted`, older than 512 KiB of newer same-kind results) is read as having none ([#1010](https://github.com/bennischober/ShrinkRay/issues/1010)) | computed; a scan folder message is suppressed while `status.unreadable_folders` names the folder and settles once a watcher walk after the job's `finished_at` published the list without it (`status.unreadable_folders_at`); a newer finished (`done`) run of the same kind whose folders cover the file settles it, and a newer finished (`done`) `scan` run whose folders cover the file settles it for every kind, because a scan reports every file it cannot read or hold and catalogues the rest (it also settles entries under a folder it could not enumerate, because the scan still treats the rows below an unreadable folder as missing, [#990](https://github.com/bennischober/ShrinkRay/issues/990)); a run that failed as a whole or was stopped (cancelled or interrupted) reports nothing and settles nothing; a file reported by several runs appears once from the newest one; a plan or encode result entry without a path is left out, while a scan message in neither form (except an unreadable-folder message, which is a folder entry) still appears without a name |
| A path that is not valid UTF-8 (not drawn) | "File name not valid: caf\udce9.mkv", or "Folder name not valid: Folder Film (2003).mkv" when only a folder in the path carries the escaped bytes | "The file’s name or one of its folders is not valid UTF-8, so ShrinkRay cannot handle it." | "ShrinkRay did not change the file." | "Rename the file or its folder to a valid UTF-8 name. If Settings says “After a restart: every unfinished film”, restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. If it says “After a restart: only new and changed films”, open `shrinkray setup` in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. The error clears when a scan finishes without reporting the file." and `docker restart shrinkray` | `failedJobFiles(...)` when its text is the server's exact `db.unstorable_message` form (`'<escaped path>': the path is not valid UTF-8, …`, [#876](https://github.com/bennischober/ShrinkRay/issues/876)) | computed, as above; a scan needs `app.auto_backlog`, which the container turns on; the action names both Settings titles, the setup screen's “Work the backlog on start” and the save step before restarting, so the operator can start a scan with the setting off |
| File missing | "File missing: Saltwater Road (1998)" | "File not found in /media since 26 Dec, 03:10." | "Unknown. The file was moved, renamed or deleted outside ShrinkRay." | "If this was not intended, locate or restore the file on the server." With an original that is still there: "Its original is still there and may be the only copy. Do not delete it. The film’s page shows how to bring it back."; where the row’s `new_version` is `other` or `there`, the last sentence is "The Originals page lists it." with the button "See the originals". The film’s own page leaves these out, because its section about the original stands below. | `library[].missing`, `missing_since`; the `/api/retained` row | sent; as old as the last scan |

**A run that failed as a whole** has no film, so neither `failures` nor `library` shows it: a folder that cannot be written to ends the run before its first film. With no Jobs page this block is the only place for it. It has no "Show details"; Technical details open in the block and hold `error` as the server wrote it. When a film was at work, that film has its own entry as well. The block leaves the list when a newer run of the same kind over the same folder has finished (`failedRuns`).

**A file a run reported failed** without a `failures` row and without a library row is derived from the job results in the browser (`failedJobFiles` in `ui/src/lib/api.ts`); the [#876](https://github.com/bennischober/ShrinkRay/issues/876) case is a file whose path sqlite cannot store, for which `db.record_failure` only logs. It has no film page, so "Show details" is left out and Technical details hold the run's text as written. A scan message is parsed for the file path in its two forms: the unreadable-file message (`A reading error occured in '<name>' at '<path>'. Exception: …`) and the unstorable-path message (`'<escaped path>': the path is not valid UTF-8…`); a message in neither form still appears without a name, except the server's unreadable-folder message (`Cannot list the folder '<path>': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`, issue #935), which names a folder, not a file: it is left out when `status.unreadable_folders` already lists that folder (compared in the same escaped form), settled when a watcher walk after the job's `finished_at` published the status list without it (`status.unreadable_folders_at`), and otherwise shows and counts once as that folder's "Folder cannot be read" entry, whose action names how it clears, also when the watcher is stopped ([#1040](https://github.com/bennischober/ShrinkRay/issues/1040)). A UI test pins the wording of the three server forms against `db.py` and `engine/scan.py`. These files count in the error count and the state sentence; the "Films" badge leaves them out. A newer finished (`done`) run of the same kind whose folders cover the file settles it, and a newer finished scan over its folder settles it for every kind: a scan reports every file it cannot read or hold and catalogues the rest, so after a rename the next scan clears the entries of all three kinds. A run that failed as a whole or was stopped (cancelled or interrupted) reports nothing and settles nothing. A finished scan also settles entries under a folder it could not enumerate, because the scan still treats the rows below an unreadable folder as missing ([#990](https://github.com/bennischober/ShrinkRay/issues/990)). The job list leaves out an older run's result (`result_omitted`) once newer runs of its kind and state hold 512 KiB, so such a run reports no files but still settles older entries ([#1010](https://github.com/bennischober/ShrinkRay/issues/1010)). Without `app.auto_backlog` a restart starts no scan, so the entries stay; the action tells the operator to open `shrinkray setup`, turn on “Work the backlog on start”, save and then restart; a restart scans the folder, tests the films and converts the unfinished ones, and the error clears when a scan finishes without reporting the file.

| `kind` | Title | Error |
|---|---|---|
| `scan` | "Looking through /media failed" | "ShrinkRay could not finish looking through the folder. New films may be missing here." |
| `plan` | "Testing the films in /media failed" | "The run ended before every film was tested." |
| `encode` | "Converting the films in /media failed" | "The run ended before every film had its turn." |

**The film’s place is empty** after an interrupted swap, or after one that failed halfway and could not be undone. "Original unchanged" may never be said then. Nor may "File missing": the next scan also sets `missing` on such a film, but ShrinkRay emptied the place, not somebody outside. The server sends it as `failures.newest[].path_empty`, and as `empty_now` whether the place is still empty. The rows of the table that are chosen by `kind` apply only to a failure whose `path_empty` is `false`. When `empty_now` is `false` a file is in the place again, and the entry is "Film back in its place", without the command, which does nothing to such a film.

When `empty_now` is empty the server cannot see now what is there, so the file status is "ShrinkRay left the film’s place empty. It cannot see now whether the film or its original is there." and the action "Check that the film’s folder is there, and look in it for the film. Technical details say what stopped ShrinkRay and where the original was." without the command; the title is then "Film may not be in its place: Second Winter (2004)". "Its original is kept beside it" is said only when `empty_now` is `true`.

With `empty_now` `true`, one such text has another file status, because no original is left: "only a staging copy remains". It says "The film’s place is empty. Beside it is one copy, ending in **.shrinkray-staging**, which may be the only one." and as action "Do not delete that copy. Technical details say how to check it and put it back." without the command. With `empty_now` empty it reads as any other such failure, and the action begins "Do not delete a copy ending in **.shrinkray-staging**."

Such an entry can outlive the film’s `library` row, which goes after repeated scans. "Show details" is then left out and Technical details open in the block.

The reason why a new version was not used is read from the same text, or from `encode.outcome_reason`:

| The text contains | Sentence |
|---|---|
| "the source changed during the encode" | The film’s file changed while it was being converted. |
| "output changed subtitle flags" | ShrinkRay could not keep the source’s subtitle default or forced flags. |
| "the encode failed verification" | The new version did not pass the final check, for example because a sound or subtitle track is missing. |
| "the output is not smaller" | The new version was not smaller. |
| "could not stage the output next to the source" and "No space left on device" | There was not enough free space to put it in the film’s place. If ShrinkRay had to copy the new version beside the film, it needed room for the new version twice. |
| "already exists; move or delete the retained original" | An older original is still beside the film, and ShrinkRay never overwrites an original. |
| anything else | no second sentence; the server's text is under Technical details |

**No room to put the new version in place** (the text with "could not stage the output next to the source" and "No space left on device") keeps the title "New version not used", because the conversion did finish. Its action is the one of "Too little space", with the button "See the originals", in place of "ShrinkRay tries again when the file changes or after a restart.", under Errors and in both boxes on the film’s page. It names no sizes: the text has none, and `free_bytes` and `needed_bytes` are sent only for `no_space`. The refused version is removed from ShrinkRay’s working folder at once while the film stands, and any staging copy beside it is discarded at once too, so it does not take its space from the films after it ([#915](https://github.com/bennischober/ShrinkRay/issues/915)).

**Subtitle flags could not be restored** ("output changed subtitle flags") keeps the title "New version not used", because the conversion did finish. When the server text also names "not enough disk space" (the restore’s own check), its action is that of "Too little space", with the button "See the originals", in place of "ShrinkRay tries again when the file changes or after a restart."; otherwise the action says to look at the cause under Technical details, that every try converts the film again without a result until it is fixed, and then to restart ShrinkRay (`docker restart shrinkray` in the container).

**After space is free**, a film that failed for lack of space is not taken up by itself, because freeing space does not change the film. For "Too little space" and for "No room to put the new version in place" the action therefore ends with "Then restart ShrinkRay. It tries the film again; a film being converted starts over." and `docker restart shrinkray`. Starting again needs `app.auto_backlog`, which the container turns on. The state "Disk almost full" leaves this out, because it goes on by itself.

**An older original in the way** has its own action, because "tries again" does not help: the film was made smaller once, another file was then put under its name, and ShrinkRay converts that file in full before the swap refuses ([#913](https://github.com/bennischober/ShrinkRay/issues/913)). Each retry ends the same way until the older original is gone from its place. In place of "ShrinkRay tries again when the file changes or after a restart.", under Errors and in both boxes on the film’s page:

- "Move the older original to another folder. Do not delete it before you have compared it with the film: it may be the only copy of the earlier version." and its path with "Copy path". The path is the film’s own path with `.shrinkray-original` at the end (computed); not the `/api/retained` row, which such an original need not have.
- "Then restart ShrinkRay. It converts the film again; a film being converted starts over." and `docker restart shrinkray`. Moving the original does not change the film, so the watcher does not take it up by itself. Starting again needs `app.auto_backlog`, which the container turns on.
- "Until then, every restart converts this film again without a result."

The file status is then "ShrinkRay did not touch the film and does not keep the new version." The refused swap removes the new version from ShrinkRay’s working folder and any staging copy it made beside the film at once while the film stands ([#915](https://github.com/bennischober/ShrinkRay/issues/915)). A copy ending in **.shrinkray-staging** can remain beside a present film after a crash between staging and the swap, which recovery discards, after a refused swap in the two-folder `--replace` form, which keeps it beside the source for recovery, or from an earlier run.

"Original unchanged" is not said here, because the film itself may have changed. A swap that failed halfway and could not be undone also ends with "(the encode is discarded)"; its `path_empty` is `true`, so it is "Film’s place is empty" or "Film back in its place", never "Conversion not used".

**A failure recorded before the server sent `kind`** has `kind` and `failed_at` empty. Unless it left the film’s place empty (`path_empty`, see above; the update to this database version also sets it for an older swap that failed halfway), it reads as "Conversion failed" without "Original unchanged", with the text under Technical details, until a new failure or a decision about the film replaces or removes it.

An error leaves the list when the server says it is settled. Nothing on the page dismisses it.

Only the newest 100 failures come with a path ([#952](https://github.com/bennischober/ShrinkRay/issues/952)). The count includes the older ones, and the line "12 older errors are not listed here." stands under the list. A failure of `kind` `swap_interrupted` whose `path_empty` is `false` reads like one without a `kind`: nothing says that the film is as it was.

#### The space story

| Shown | Example | Source | State |
|---|---|---|---|
| Heading | 214 films now take 2.1 TB instead of 5.4 TB | the films made smaller and not `missing`: how many, the sum of `library[].size`, the sum of `size` + `reclaimed_bytes` | computed |
| Before | 5.4 TB | as above | computed |
| On your disk today: smaller versions and originals | 6.7 TB | as above plus the originals of these films that are still there (see Originals) | computed |
| Once you delete the originals | 2.1 TB | the sum of `library[].size` | computed |
| Sentence, more than before | Right now these films take up 1.3 TB more than before, because ShrinkRay keeps the originals. The space becomes free only when you delete them. | as above | computed |
| Sentence, not more than before | ShrinkRay keeps the originals, so not all of the space is free yet. The space becomes free only when you delete them. | as above | computed |
| Sentence, no originals left | No originals of these films are left, so the space saved is free. | no original of these films is still there; originals of other films do not count | computed |
| Button | See the 182 originals (without originals: Originals) | as above | computed |

Legend: "Smaller versions", "Originals". The longest bar is the full width. With an output folder (`SHRINKRAY_WATCH_OUTPUT`, sent as `status.output_folder`) nothing is replaced and this story is wrong, and the section is left out then.

While the list of originals is not loaded, or one of these films’ originals could not be checked (`present` empty), the bar "On your disk today" and its sentence are left out, and the page says why: "Loading the list of originals.", "The list of originals could not be loaded." or "ShrinkRay could not check every original, so what is on your disk today is not shown." The operator deletes originals outside the dashboard, so the Overview also loads the list again when the page is looked at again, every five minutes while it is open, and when `status.space_wait_free_bytes` changes.

#### How far the collection is

| Shown | Example | Source | State |
|---|---|---|---|
| Heading and bar | 555 films done, 2,444 still waiting; at the end "412 of 412 films done" | `library` plus `status.copying`: done is every film that is not under Waiting (see Films); every film whose file is still being copied counts as waiting, whether or not it has a library row, so a film copied again leaves its earlier result until the copy is done | computed |
| Split | 214 films were made smaller and 341 were left alone. | `library[].encode.outcome` | sent |
| Split at the end | 159 were made smaller. 253 were left alone, because they would not have gained enough or can’t be converted, or because you kept the original, or because ShrinkRay couldn’t check the kept-original record. | as above | sent |

#### First day

"No results yet", then "ShrinkRay found 412 films, 10.6 TB in all. It takes them one at a time." (`library` plus `status.copying`, computed; a file still being copied without a library row counts as a film with no size yet; a stat-only library row named by `status.copying` is already in `library` with the size from its scan and is not counted twice), then the steps, then "First estimate, for this one film" with a hatched bar, then "New in your folder" with the same rows and status lines as later days ([#970](https://github.com/bennischober/ShrinkRay/issues/970)). The heading's "of N" is the larger of `status.run.total` and the found line's film count, so a film still being copied counts once whether or not the run lists it, and the heading never names fewer films than the found line.

| Shown | Source | State |
|---|---|---|
| Now: Testing the first film; "a film" in place of "the first film" once one has failed | the state, `status.run.done`, the errors | computed |
| 27 GB now, estimated 10 GB. How much the whole collection can shrink is still unknown. | `library[].size`, `event.chosen.predicted_bytes` | sent, but only once the film's test has ended; the block is left out before that |

#### The three lists

Each row: name, size now, second half of the name (for both see "On every page"), one status line (see Films).

| List | Rows | Button | Source | State |
|---|---|---|---|---|
| New in your folder | the newest arrivals, up to 3: "Seen today at 10:04, still being copied. Its turn comes once the copy is complete.", "Seen today at 09:12, waiting to be tested" | | `library[].first_seen`, `status.copying` | sent; films waiting to be tested or still being copied, newest `first_seen` first; while a film is still being copied, its date is `status.copying[].first_seen` (unless a library row's `first_seen` is `null`: unknown), so a film copied again is ranked and dated by this copy; a film already shown in "Up next" is left out, so no film stands in two lists; a film whose first sighting is unknown is left out, and a file still being copied has no size until it has a library row. A file the watcher later skips once its copy is complete (shorter than 90 s, or HandBrakeCLI not found) leaves the list and gets no library row ([#936](https://github.com/bennischober/ShrinkRay/issues/936)); a film page opened at its address then reads "Film not found" while the watcher is looking (while it is not looking, see "A link that leads nowhere"). Shown on the first day too, where no "Up next" is shown, so no film is left out ([#970](https://github.com/bennischober/ShrinkRay/issues/970)) |
| Up next | the next 3 | See all 2,444 waiting films (from 5 on) | queued `jobs`, oldest first | partly: a job for a folder names the folder, not the order of its films |
| Finished last | the last 3 made smaller or left alone | See all films | `library[].encode.encoded_at` | sent |

### Films

`h1` "Films", the field "Part of the file name", the filters with counts, the number found, the list.

Filters: All, Made smaller, Left alone, Waiting, and Errors only when there is one. The counts follow the search. Found: "54 films of 3,000. Showing the first 30."; without a search "3,000 films."; nothing found: "No file name contains “harb”. Try fewer letters." A film whose file the watcher is still copying is in Waiting here too (`status.copying`), also when it has a library row from an earlier result; a file without a row has no size until it has one ([#945](https://github.com/bennischober/ShrinkRay/issues/945)).

Apart from All, every film belongs to exactly one filter, the first that fits:

1. **Errors**: an open failure (also "Conversion not used" and "Film’s place is empty") or `missing`, even while the film is being tried again. This is the number on the badge; the error count in the state sentence adds the failed runs, the files a finished run reported failed and the folders the watcher could not list (see "Error count" under "On every page").
2. **Waiting**: the film is running, or its file is still being copied (`status.copying` names it).
3. **Made smaller**, **Left alone**: `encode.outcome` `applied`, `skipped`; **Left alone** also a `plan.skipped_reason` that is not `stale`. Where a film has a record and a plan, see below which counts.
4. **Waiting**: everything else. That includes `discarded` without an open failure (a conversion started by hand records none), because ShrinkRay takes such a film again.

"Done", here and on the Overview, is every film that is not under Waiting.

The order without a search is: running, errors, then newest result first, then waiting. The name and the size now come from the fields under "On every page".

| Status line | When | Source | State |
|---|---|---|---|
| Being converted, 7% done | running, `encode` | `event` | sent |
| Being tested | running, before that | `event` | sent |
| Made smaller yesterday, from 27 GB to 10 GB | `encode.outcome` `applied` | `library[].encode`: `encoded_at`, `input_size`, `output_size` | partly: a swap reads the new file at once; until then, or if that read fails, `encode` is empty and `size` is still the old one, after a failed read until the watcher has seen the new file. The film reads "Waiting to be tested" for so long ([#780](https://github.com/bennischober/ShrinkRay/issues/780)) |
| Left alone. *Reason.* | `encode.outcome` `skipped`; a test run without a conversion leaves only a plan | `library[].encode.outcome_reason`; `library[].plan.skipped_reason`, not when `stale` | sent |
| Waiting to be tested | none of the others | | computed; in "New in your folder" with `first_seen` when known: "Seen today at 09:12, waiting to be tested" |
| Seen today at 10:04, still being copied. Its turn comes once the copy is complete. | `status.copying` names the film, also when it has a library row | `status.copying[].first_seen`, `library[].first_seen` | sent; while a copy runs its date is `status.copying[].first_seen` (so a film copied again is not dated by its older first sighting); a library row's `first_seen` of `null` is unknown and is not filled from the copying stamp, so the line starts "Still being copied." |
| Conversion failed | an open failure | `failures.newest[].path` | partly: the newest 100 only; [#952](https://github.com/bennischober/ShrinkRay/issues/952), [#801](https://github.com/bennischober/ShrinkRay/issues/801) |
| Conversion finished, new version not used (not drawn) | an open failure of `kind` `not_used` with `path_empty` `false`; without an open failure, `encode.outcome` `discarded` | `failures.newest[]`, `library[].encode.outcome` | partly: as "Conversion failed" |
| Error after converting (not drawn) | an open failure of `kind` `after_replace` | `failures.newest[].kind` | partly: as "Conversion failed" |
| Not converted: folder not usable (not drawn) | an open failure of `kind` `folder_unusable` | `failures.newest[].kind` | partly: as "Conversion failed" |
| Film not in its place, original kept (not drawn); for "only a staging copy remains": Film not in its place, one copy kept | an open failure with `path_empty` and `empty_now` `true`, see Errors | `failures.newest[]`: `path_empty`, `empty_now`; `error` for the staging copy | partly: as "Conversion failed" |
| Film may not be in its place (not drawn) | an open failure with `path_empty` and an empty `empty_now` | `failures.newest[]`: `path_empty`, `empty_now` | partly: as "Conversion failed" |
| Replacing did not finish (not drawn) | an open failure with `path_empty` and `empty_now` `false` | `failures.newest[]`: `path_empty`, `empty_now` | partly: as "Conversion failed" |
| File missing | `missing` | `library[].missing` | sent |
| Not converted: not enough disk space (not drawn) | an open failure of `kind` `no_space` | `failures.newest[].kind` | partly: as "Conversion failed" |
| Another file is here now (not drawn) | `encode.outcome` `applied` with an `output_elsewhere`, and `size` is not the record's `input_size`; the film stays in the filter it was in | `library[].size`, `library[].encode` | sent; as old as the last scan |

When several lines fit, the first of these wins, in the list and on the film's page: being converted or tested; the open failure with `path_empty`, whatever its `empty_now`; file missing; still being copied; any other open failure, worded by its `kind` (`after_replace`, `not_used`, `no_space`, `folder_unusable`; every other one, also an empty `kind`, as failed); the newest `encode.outcome` or the plan; waiting to be tested. An empty place comes before "File missing" because a scan sets `missing` for it as well, and "moved, renamed or deleted outside ShrinkRay" would then be untrue. An open failure comes before the outcome because it can be newer: a conversion that fails writes no outcome, so an old `discarded` or `skipped` stays in the list.

Between `encode` and a `plan` that is not `stale`, as `recordStands` in `ui/src/lib/format.ts` decides it: a `discarded` record counts. An `applied` record counts while `size` is its `input_size` or `output_size`. A `skipped` record counts when it is as new as the plan (`encoded_at` against `created_at`), names the plan's `skipped_reason`, or is `output not smaller` at the plan's `crf`. Otherwise the plan counts: with a `skipped_reason` the film is Left alone, without one it is waiting to be tested. Without a record the plan counts in the same way.

The reasons. The second sentence is shown on the film's page, followed by "The film is unchanged and there is nothing to do." (`size unmeasured` follows with "The film is unchanged." instead, because its second sentence names remuxing with stream statistics tags as something to try). On a `target unreachable` skip with a lower-quality suggestion (below), the box ends with "The film is unchanged." followed by the suggestion instead, because there is something to do. When the configured saving limit differs from the plan's, the heading names the old limit and the box ends with the next step to have ShrinkRay test the film under the new limit, as under "The page of one film". For `operator kept original` and `kept-original check failed` only the reason's sentence is shown; the "The film is unchanged and there is nothing to do." closing is left out.

| Reason from the server | Line | On its page |
|---|---|---|
| `saving below minimum` | It would not get enough smaller | ShrinkRay replaces a film only when that saves at least 15%. |
| `size unmeasured` | ShrinkRay could not measure how much of it is audio and subtitles | Without that it cannot tell how much space a conversion would save, so it leaves the film alone. If the file is missing per-stream size or bitrate information, or its stream statistics tags are stale or inconsistent, remuxing it with a tool that writes stream statistics tags (for example mkvmerge) can make it measurable. |
| `no size gain`, `output not smaller` | It would not get smaller | A new version would be at least as big as this one. |
| `target unreachable` | It can’t get smaller without visibly losing quality | No setting reached the required quality of 96. |
| `hdr not supported` | It is an HDR film, which ShrinkRay can’t handle yet | ShrinkRay can’t measure the quality of an HDR film yet, so it leaves it alone. |
| `resolution too low`, with the default limit (`config.eligibility.min_source_width` 1920 and `min_source_height` 1080) | Its resolution is below Full HD, so there is too little to gain | Films like this have few pixels to save on. |
| `resolution too low`, with any other limit (not drawn) | Its resolution is below the limit in your settings | ShrinkRay leaves films below that resolution alone. |
| `source codec not a candidate` | It uses a video format that ShrinkRay doesn’t convert | It stays exactly as it is. |
| `already AV1 (the output format)` | It is already in the modern format that ShrinkRay produces | Converting it again would gain nothing. |
| `too short` | It is too short | It is shorter than a minute and a half. |
| `below min size` (not drawn) | It is smaller than the limit in your settings | ShrinkRay leaves films below that size alone. |
| `operator kept original` | You kept the original | ShrinkRay leaves the film alone until its bytes change. |
| `kept-original check failed` | ShrinkRay couldn’t check the kept-original record | ShrinkRay leaves the film alone until it can read the kept-original record. |

On a `target unreachable` skip with an unstale `movie.plan` whose `skipped_reason` is `target unreachable`, and `movie.plan.best_probe_vmaf` and `movie.plan.best_probe_crf` (built from the stored probes list, issue [#820](https://github.com/bennischober/ShrinkRay/issues/820)), the page adds after the first sentence: "The best test reached quality *95.87* out of 100, and no size was measured for that test." When the displayed two-decimal score is above 80, the box ends "The film is unchanged." followed by: "A required quality below *95.87* (for example 95.8) would let ShrinkRay test whether the film can get smaller; you can change the required quality in the terminal with shrinkray setup, then restart ShrinkRay with “Work the backlog on start” on." A stale plan's best-probe facts are not shown. No saving is shown on this path: no size was measured at that CRF. Technical details add `Best probe VMAF` and `Best probe CRF` on an unstale plan.

The numbers in the reasons, here and in every other text of this file, stand for the values in force, except where a plan records the settings it was decided under: a plan's skip reads its saving limit from `movie.plan.min_saving_percent` and its quality target from `movie.plan.target_vmaf`; without a plan they are `config.quality.min_saving_percent` (15) and `config.quality.target_vmaf` (96). The limits for the resolution are sent. A reason was recorded with the settings of its day; after a change to the saving limit, a plan's reason can name the old limit until ShrinkRay has tested the film again, and the film page's left-alone box names the old and the new limit when they differ: its heading is "Left alone. It did not get enough smaller at the 15% limit." and its text ends "The film is unchanged. To have ShrinkRay test it under the new limit, restart ShrinkRay with “Work the backlog on start” on." The tested-size bars are not shown when no tested saving below the applicable limit applies (for example an older plan without a stored limit whose measured saving is above the configured limit; that box also omits the saving sentence).

An unknown reason reads "Left alone." with the server's text under Technical details; it is never dropped.

### The page of one film

"All films" (back to the list, with search, filter and place kept), the name, its second half, the result box, sizes, quality, the original, the history, technical details (closed). A section without content is left out. While the data is not current the page says "The film shows once there is contact with the server."; when the server answers with an error, "The film shows once the server answers again." When `/api/movie` fails the page says "The film’s details could not be loaded."

| State | Box | Text |
|---|---|---|
| Made smaller | "63% smaller, replaced yesterday" | "The smaller version has taken the original’s place under the same name." |
| Made smaller into another folder (not drawn) | "63% smaller, finished yesterday" | "ShrinkRay put the smaller version in another folder. Your film is unchanged and in its place." Under it "Smaller version:" with its path (`output_elsewhere`) and "Copy path". Only while the film still has the size it was converted from. |
| Made into another folder, another file in the film’s place since (not drawn) | "Another file is here now" | "The file in the film’s place is not the one the smaller version was made from." Under it "Smaller version:" with its path and "Copy path". |
| Left alone | "Left alone. *Reason.*" | from the table above; with a tested size (`movie.plan.tested_size` of a `saving below minimum` plan): "It would only get about 8% smaller, and ShrinkRay replaces a film only when that saves at least 15%." The percent is rounded down, and a saving below 1% reads "less than 1%". The limit is the plan's (`movie.plan.min_saving_percent`, the threshold it was decided under); when the configured `config.quality.min_saving_percent` differs from it, the heading is "Left alone. It did not get enough smaller at the 15% limit." and the text says the limit was 15% then and is 5% now, and that the film has not been tested under the new limit yet: "Its last test found it would only get about 8% smaller, and ShrinkRay left it alone because the limit was 15% then. Your limit is now 5%, and the film has not been tested under it yet. The film is unchanged. To have ShrinkRay test it under the new limit, restart ShrinkRay with “Work the backlog on start” on." Without a tested size the text reads "ShrinkRay left it alone because the limit was 15% then. Your limit is now 5%, and the film has not been tested under it yet. The film is unchanged. To have ShrinkRay test it under the new limit, restart ShrinkRay with “Work the backlog on start” on." The tested-size bars are not shown when no tested saving below the applicable limit applies (for example an older plan without a stored limit whose measured saving is above the configured limit, where the box also omits the saving sentence). For `operator kept original` and `kept-original check failed` only the reason's sentence is shown (no "The film is unchanged and there is nothing to do."). |
| Failed | warning sign, "Conversion failed" | "The file could not be converted." Then File status and Action, as on the Overview. |
| Error after converting (not drawn) | warning sign, "Error after converting" | "The conversion finished and the new version was saved. Then ShrinkRay reported an error." Then File status and Action, as on the Overview. |
| Folder cannot be used (not drawn) | warning sign, "Folder not usable" | "ShrinkRay could not use the folder it has to write to, so the conversion did not start." Then File status, Action and command, as on the Overview. |
| Missing | warning sign, "File missing" | "File not found in /media since 26 Dec, 03:10." Then File status and Action. |
| Place empty (not drawn) | warning sign, "Film not in its place" | "ShrinkRay was interrupted while replacing the film, or could not finish." Then File status, Action and command, as on the Overview. With `empty_now` empty the box is titled "Film may not be in its place" and has no command. |
| Place was empty (not drawn) | warning sign, "Replacing did not finish" | "ShrinkRay could not finish replacing the film and left its place empty for a while." Then File status and Action, as on the Overview. |
| Not used, with an open failure (not drawn) | warning sign, "New version not used" | "The conversion finished, but ShrinkRay did not use the new version." and the reason. Then File status and Action, as on the Overview. |
| Not used, without an open failure (not drawn) | "New version not used" | The same sentence and reason, then "ShrinkRay did not touch the film. It tries again when the file changes or after a restart." With an older original in the way, or no room to put the new version in place, the last sentence is replaced by the action under Errors. |
| Converting | "Being converted, 7% done" | "About 7 hours left, until around 17:00. The film stays as it is until the new version is finished and checked." |
| Testing | "Being tested" | "ShrinkRay is looking for the smallest size that still looks the same. It may still decide to leave the film alone." |
| Being copied | "Still being copied" | "The file is still growing. ShrinkRay waits until the copy is complete." |
| Waiting | "Waiting to be tested" | "Its turn will come. Whether it can get smaller is unknown until it has been tested." (the second sentence is left out for a film with a current plan) |
| Finishing (not drawn) | "Being converted" | "The conversion is finishing." |

| Shown | Example | Source | State |
|---|---|---|---|
| Saving, day | 63% smaller, replaced yesterday | `movie.history[]`, the newest `applied`: `input_size`, `output_size`, `encoded_at` | sent |
| Bars of a film made smaller | Original 27 GB, Now 10 GB | as above | sent |
| Bars while running | Now 27 GB; After conversion about 10 GB, estimated | `movie.file.size`; `event.chosen.predicted_bytes` or `movie.plan.estimated_size` of a plan that encodes | sent |
| Bars of a film left alone after a test | Smallest size that still looked the same: about 3.7 GB, estimated; "about 8% smaller"; a tested saving below 1% reads "about the same size, estimated" | `movie.plan.tested_size` of a plan with `skipped_reason` `saving below minimum`, against `movie.file.size` | sent; empty on older records, for other skip reasons, and when no tested saving below the limit applies ([#946](https://github.com/bennischober/ShrinkRay/issues/946)) |
| Quality and its bar | Quality: 96.1 out of 100 | `movie.history[].vmaf` | sent; only for a film made smaller |
| Quality text | ShrinkRay converted short pieces of this film as a test and compared them with the original. 100 is the highest score. It aims for at least 96, which is meant to look the same to you. | `movie.history[].target_vmaf` of the newest `applied` row, else `config.quality.target_vmaf` | sent; if empty, the configured target stands in |
| Is the original there | Your original is still there / The original is no longer there | the `/api/retained` row with this `source_path`: `present` | sent; empty when the path cannot be read |
| Its text, not known (not drawn) | ShrinkRay could not check whether your original is still there. | `present` empty | sent |
| Its text, there | It takes up 27 GB beside the new version. To bring it back, paste this in a terminal on your server. It puts the original back in the film’s place and keeps the smaller version beside it as .shrinkray-previous. ShrinkRay leaves the film alone until its bytes change. | `size_before` | sent |
| Its text, there, when it may be the only copy (see Originals; not drawn) | It takes up 27 GB. The smaller version was not found, so this may be the only copy of the film. Do not delete it. To bring it back, paste this in a terminal on your server. It puts the original back in the film’s place and keeps any file there as .shrinkray-previous (it refuses if that name is taken). ShrinkRay leaves the film alone until its bytes change. With `new_version` empty the first two sentences are "It takes up 27 GB. ShrinkRay could not check the smaller version, so do not delete it before you have." | the row's `new_version` `gone`, or empty | sent |
| Its text, there, when another file is in the film’s place (see Originals; not drawn) | It takes up 27 GB. ShrinkRay does not know the file in the film’s place as the smaller version it made from it, so this may be the only copy of the earlier version. Do not delete it before you have compared the two. | the row's `new_version` `other` | sent; another file of exactly the same size is not noticed |
| Restored original (not drawn) | With `kept` true: "You restored the original", then "You restored the original; the smaller version is kept as <path> (<size>). ShrinkRay leaves the film alone until its bytes change." (with no aside: "…; no smaller version is kept aside."), and "Where the smaller version is" with its path when `aside_path` is set. With `kept` false (a hand restore, or a kept-original record that no longer matches the file): "The original is back in the film’s place", then "The original is back in place; no active kept-original record matches it, so ShrinkRay decides the film again and may replace it." and the aside sentence or "No smaller version is kept aside." | `restored`, `kept`, `aside_path`, `aside_size`, `size_after` | sent |
| Its text, gone | It was deleted or moved on the server. Unless you have a copy elsewhere, it can’t be brought back. | the row's `new_version` not `other` | sent |
| Its text, gone, when another file is in the film’s place (not drawn) | "The original is no longer beside the film", then "The film has the original’s size again, so the original was probably brought back." while `movie.file.size` is `size_before`, else "ShrinkRay does not know the file in the film’s place as the smaller version it made. It may be the original, brought back." Bringing an original back leaves its row, so the page does not say that it is lost | `present` false, `restored` false, `new_version` `other`, `size_before`, `movie.file.size` | sent; the size is as old as the last scan; a restored row takes the row above instead |
| Where it is | the path | `retained_path` | sent |
| Bring it back | `docker exec shrinkray shrinkray retained restore '<source_path>'` | the film’s path | computed; not offered for a path that is not valid UTF-8, nor when another file is in the film’s place |
| Delete button | Delete original (27 GB), disabled, with the sentence from "Decided"; left out when it may be the only copy or another file is in the film’s place | `size_before` | sent |

**Made smaller into another folder.** With `SHRINKRAY_WATCH_OUTPUT`, or after a conversion started by hand into another folder, ShrinkRay replaces nothing: the smaller version is in that folder, the film stays, and no original is kept aside. The page knows it from `movie.history[]` (sent): the newest `applied` row has an `output_elsewhere`. It is empty after a replacement, also after one that an old version recorded with its temporary `.shrinkray-` folder. Then:

- the section about the original is left out: no "still there", no "no longer there", no command and no Delete button;
- the bars read "Original 27 GB" and "Smaller version 10 GB" instead of "Now", because the film still has its old size;
- "unchanged" and the bars are shown only while `movie.file.size` equals the `input_size` of that row. When the two differ, another file has been put under the film’s name: the box is "Another file is here now", without the bars. This is as old as the last scan, and a file of the same size is never noticed. When one of the two sizes is empty they cannot be compared, and nothing is claimed either way: the box is "63% smaller, finished yesterday" with the path of the smaller version, without a sentence and without the bars. The operator may replace a film at any time, and no new result is recorded for it while the earlier smaller version is in the way, so the old row stays the newest;
- `output_state` of that row says whether the smaller version is still in the other folder. With `gone` "It is no longer there." stands under the path, with `other` "Another file is at that path now.", and with either there is no "Copy path" and no second sentence under the box. With `there` or empty (the path cannot be read) nothing is added;
- under Technical details "New format" is the fixed text AV1, because `movie.file.codec` is the format of the unchanged film.

The film’s line in the lists is "Made smaller yesterday, from 27 GB to 10 GB", beside a size now of 27 GB. Once the film’s size is no longer the one it was converted from, the line is "Another file is here now". `library[].encode.output_elsewhere` says that the smaller version is in another folder, and where.

**No `/api/retained` row for a film that was replaced.** No row never means "no longer there"; only a row whose `present` is false does. The section then says "ShrinkRay has no record of the original of this film. If it was kept, it is beside the film and has **.shrinkray-original** at the end of its name.", without a command and without a Delete button. If that row’s `output_file` is not its `source_file` either (it is empty, or it names a temporary folder: a conversion recorded by an old version), the page cannot tell a replacement from another folder: the box is then "63% smaller, finished yesterday" without a second sentence, above the same section. While the list of originals is not loaded, the section is left out; if it could not be loaded, it says "The list of originals could not be loaded."

**History**, oldest first, one line per event, each event once:

| Line | Source | State |
|---|---|---|
| Noticed in the folder. | `movie.file.first_seen`; for a film with no library row yet, `status.copying[].first_seen` | sent; left out when unknown (a film catalogued before the column) |
| Checked. Worth trying. / Checked. (`result.eligible` true / false) | the film's `decision` job that counts, see below: `finished_at` | partly: those rows are kept for 24 hours |
| Tested short pieces for 54 minutes. / Tested short pieces. (without a duration) | the film's `crf-search` job that counts, see below: `started_at`, `finished_at` | partly: 24 hours; after that the duration is **missing**. `movie.history[].probe_seconds` is 0 on a server, because the conversion reuses the test's result |
| The best size saved about 63%. (second sentence of the line above) | `movie.plan.estimated_size` against `movie.file.size` | partly: left out for a film left alone (a skip plan has `estimated_size` null) and once the film has been replaced; also when the plan has no estimate (an older record) |
| Started converting. Only while the film is being converted, and after a conversion that started and failed. Left out once the conversion has finished, because the next line then says it, and for a conversion that did not start: the job’s `result.skipped` is true (the folder cannot be used, or another encoder holds it), or its error (`error`, or `result.error`) begins with "not enough disk space" or contains "not found!" (a missing program). | the film's newest `encode` job (`payload.pipeline` set): `started_at`, `result`, `error` | partly: 24 hours |
| Converted the whole film in 6 hours 10 minutes. | `movie.history[]`: `encoded_at`, `encode_seconds` | sent |
| The new version was not used. *Reason.* (not drawn) | `movie.history[]`, `discarded`: `outcome_reason` | sent |
| Took the original’s place. The original was kept. | the `/api/retained` row: `created_at`; left out without one | sent |
| The smaller version was put in another folder. The film is unchanged. (not drawn; the second sentence only while `movie.file.size` is the row’s `input_size`; no line on the page of the smaller version itself, where `output_elsewhere` is the film’s own path) | `movie.history[]`, the `applied` row with an `output_elsewhere`: `encoded_at` | sent |
| Restored the original. ShrinkRay leaves it alone until its bytes change. | `movie.history[]`, a `skipped` row with `operator kept original`: `encoded_at` | sent |
| Decided to leave it alone. ShrinkRay tries again when it can read the kept-original record. | `movie.history[]`, a `skipped` row with `kept-original check failed`: `encoded_at` | sent |
| Decided to leave it alone. ShrinkRay looks at it again if the file changes. / Decided to leave it alone. ShrinkRay looks at it again if the file changes, or after a restart, which looks at every unfinished film again. (second form only while `config.app.auto_backlog` is on; any other skip reason) | `movie.history[]`, `skipped` (any other reason): `encoded_at`; `config.app.auto_backlog` | sent |
| Conversion failed. Original unchanged. / Conversion not started. Original unchanged. (not drawn; when "Started converting." is left out because it did not start). Only with an open failure, because a folder that is busy for a moment is none, and only for a failure whose `kind` is `failed`, `no_space` or `folder_unusable` and whose `path_empty` is `false`. With any other failure "Original unchanged" may not be true or is already said, and the line is left out. | `failures.newest[].failed_at` | sent for the failures in `failures.newest[]`, the newest 100, also for a film that failed before its conversion. A failure outside that list, or one recorded before the server sent `kind`, gets no line |
| File not found. | `movie.file.missing_since` | sent |

**Which test and which check count.** A film can have two `crf-search` and two `decision` jobs: the run that tests the library writes one of each, and the run that converts writes them again, although it only takes over the test's result.

- The test is the newest finished `crf-search` job whose `result.source` is `measured`. With `plan` or `cache` nothing was tested in that job, and its duration says nothing. If only such a job is left, the line has no duration, and its time is `result.measured_at` (left out when empty). If no job is left, the line has no duration either, and its time is `movie.plan.created_at`; it is left out when `movie.plan.probes` is empty or that time is. For a film ShrinkRay made, `movie.plan` is the test that led to it. Its `created_at` is when a stored test was measured, also when the resident app's own run had measured and stored it just before; where the conversion had no stored test to take over and measured by itself (a one-shot `shrinkray encode`, or a run that could not store its test), no time of the test was kept and `created_at` is the time of the conversion's record.
- The check is the newest `decision` job that finished before that test started. If the line of the test comes from a job or plan that measured nothing, a check that finished after the time of that line is a repetition and is left out. Without a line for a test, the newest `decision` job counts.

**Technical details**: File (`movie.file.path`); when it was last looked at (`movie.file.scanned_at`). The values of a conversion are shown only while the film reads as made smaller and not as "Another file is here now", like the quality: for a film made smaller the original’s codec, size and bitrate (`source_codec`, `input_size`, `input_bitrate` of the newest `applied` row); for a film made smaller New format AV1 (`movie.file.codec`), VMAF with its target, CRF (`movie.history[].crf`), Probes (`probe_count`); Skip reason in the server's words; on an unstale `target unreachable` plan also Best probe VMAF and Best probe CRF (`movie.plan.best_probe_vmaf`, `movie.plan.best_probe_crf`); the full error text of a failure, or, for a version that was not used and left no open failure, `encode.outcome_reason` ("Not used because"). These two show also while the film's record cannot be loaded. For a film made smaller also "Black bars: none" or "removed" (not drawn), from `movie.history[].black_bars` of the newest `applied` row (all zeros is "none"); left out when it is empty, which is a conversion recorded before the server kept it.

The plan payload also carries `tested_black_bars` (`[top, bottom, left, right]`, null when absent): the bars the test measured and would crop, a tested/would-crop result, never the record of what a conversion did. The page does not show it yet (see `docs/plan-reuse.md`).

### Originals

`h1` "182 originals take up 4.6 TB", without any "No originals". Then: "ShrinkRay kept each one when it put a smaller version in its place. Before you delete an original, open the new version and watch a few minutes: ShrinkRay may not have noticed if it is gone, and once you delete an original, you can’t go back to it."

The box: "Delete all originals", "Would free 4.6 TB. Deleting from the dashboard isn’t available yet. Until then, delete originals in your file manager.", the disabled button "Delete all originals (4.6 TB)", then "Each original sits beside its film and has **.shrinkray-original** at the end of its name. This lists all of them in a terminal and deletes nothing:" and `docker exec shrinkray shrinkray retained list`. Without originals only the last sentence and the command stay. While the list holds an original with a way back: "To bring one back, on the server, run `shrinkray retained restore` with the film’s path. It puts the original back and keeps the smaller version beside it as **.shrinkray-previous**; ShrinkRay leaves the film alone until its bytes change."

**An original may be the only copy** unless the `new_version` of its `/api/retained` row is `there`: `gone` (nothing is in the film’s place), `other` (**another file is in the film’s place**, or nothing records that the file there was made from this original, as for a file that was set aside in an output folder) or empty (the path cannot be read). The server looks at the disk on each request and sends one row per original. The page then does not advise deleting it:

- It stands in a group of its own above the others, "These may be the only copy", in both orders. Its line is "The smaller version was not found. Do not delete this original.", with `new_version` empty "ShrinkRay could not check the smaller version. Do not delete this original before you have." There is no quality, no "New version" and no "Delete"; "Copy path" stays, and "To bring it back:" with the `shrinkray retained restore` command from the film’s page. With another file in the film’s place the line is "ShrinkRay does not know the file in the film’s place as the smaller version it made from this original. Do not delete the original before you have compared the two.", and there is no command, because that file would be in its way.
- It counts in the heading, because it does take up the space, but not in "Would free", nor in the number and size on the button. With such an original the button reads "Delete 181 originals (4.5 TB)" instead of "all", and the box adds "Not counted: 1 original that may be the only copy." and, before the command, "The list also contains originals that may be the only copy."
- It is left out of the Overview's advice under "Too little space" and out of the space story.

A row whose `present` is empty counts nowhere. Its line is "ShrinkRay could not check this original.", with no "New version" and no "Delete", and with such a row the page never says "No originals"; where no other original is counted, the `h1` is "Originals". Unless its `new_version` is `there`, it stands in the group of those that may be the only copy. A row whose `present` is false is not listed among the originals. A row with `restored` true stands in a separate "Restored originals" section below the list, with "Smaller version kept as <aside_path>" and its size (`aside_size`), or "No smaller version is kept aside", and a Copy path button for the aside when one is present (read out as "Copy path of the smaller version of <name>"); a row whose `kept` is false adds "· No active kept-original record; ShrinkRay decides it again." The section intro names `.shrinkray-previous` and deleting it only when at least one shown row has an `aside_path`, otherwise it says "ShrinkRay put the original back at the film’s place; no smaller version is kept beside it." When no original is kept any more the `h1` is "1 original was restored" (or "N originals were restored"). `shrinkray retained list` also marks the row `restored`, says whether an active kept-original record matches the restored bytes, and names the aside file, which the operator deletes in their file manager. Below that group the other rows stand under "The others". The 30 rows of a list count both together.

While the list is loading the page says "Loading the list." under the `h1` "Originals". Without contact with the server it shows no list and says "The originals show once there is contact with the server."


Order: "Biggest first" (selected), "Oldest first". Each row: name, size, second half, the folder as "In /media/Little Bridge (1983)", "New version 15 GB, quality 96.4 of 100, replaced on 7 Dec", "Copy path", "Delete" (disabled; read out as "Delete the original of Little Bridge (1983)", with the sentence why). Where two listed originals have the same name, their "Delete" and "Copy path" are read out with the whole file name and the folder ("Delete the original of title_t00.mkv in /media/A"). The rows are not grouped by folder: they stand in the chosen order.

| Shown | Source (`/api/retained`) | State |
|---|---|---|
| How many, how much | rows with `present` `true`, the sum of `size_before` | sent |
| Is the new version there | `new_version` | sent; another file of exactly the same size is not noticed |
| Would free | the sum of `size_before` over the rows with `present`, without those that may be the only copy | computed |
| Name | the last part of `source_path` | computed |
| Folder | what stands before the last part of `source_path` | computed |
| Size, new version, day | `size_before`, `size_after`, `created_at` | sent |
| Quality | the film's `library[].encode.vmaf`, by `source_path` | computed; left out when the film has no conversion on record |
| Path to copy | `retained_path` | sent |
| Restored original | `restored`, `kept`, `aside_path`, `aside_size` | sent; listed in the "Restored originals" section |

A list that could not be loaded says "The list of originals could not be loaded." and never "No originals". It is loaded when the page is opened, again when the page is looked at again, every five minutes while it is open, after a reconnect and after a new conversion, and after a failed load every few seconds; a reload keeps the rows shown and the scroll position.

### Settings

`h1` "Settings", then "Settings are read-only here. To change one, open a terminal on your server, paste this command and press Enter. It opens the settings there. If your container has another name, use that in place of the first “shrinkray”." and `docker exec -it shrinkray shrinkray setup`.

| Heading | Text | Source | State |
|---|---|---|---|
| Pause | You pause and resume in the same place. The film being converted is finished first, then ShrinkRay waits until you resume. | | fixed text |
| Quality: at least 96 out of 100 | This is meant to look the same as the original. A lower number gives smaller films that may look worse. | `config.quality.target_vmaf` | sent |
| Smallest saving worth it: 15% | If a film would save less than this, ShrinkRay leaves it alone. | `config.quality.min_saving_percent` | sent |
| Your films are in /media | ShrinkRay looks here and in every folder inside it. This is the folder you connected when you set up the container. To use another one, change it there. | `status.roots` (there can be several) | sent |
| Originals are kept until you delete them | ShrinkRay never deletes an original by itself. You delete them in your file manager. This command lists them. (`docker exec shrinkray shrinkray retained list`) | | fixed text |

[#810](https://github.com/bennischober/ShrinkRay/issues/810) asks for more than the mockup draws. Under the command: "A change you save there applies from the next film, without a restart. “Work the backlog on start”, “Below-normal priority” and “File extensions” wait for the next start of ShrinkRay."

Same form, not drawn:

| Heading | Text | Source |
|---|---|---|
| Smallest file size: no limit / 2 GB | "No film is left alone only because its file is small." / "ShrinkRay leaves a smaller file alone." | `config.eligibility.min_source_size_gb`, the number `shrinkray setup` shows |
| Films are replaced in place / Smaller versions go to /output | "A smaller version takes its film’s place under the same name. The original is kept beside it." / "Your films stay as they are. This folder is set with SHRINKRAY_WATCH_OUTPUT where ShrinkRay is started." | `status.output_folder`, empty means in place |
| Time of day: any time / work starts from 22:00 to 06:00 | "No hours are set. The settings screen does not set them; that is done in the file config.json." / "New work begins only in these hours. A run that has already started goes on, also over further films. The settings screen does not change these hours; they are in the file config.json." | `config.app.encode_window_start`, `encode_window_end` |
| After a restart: every unfinished film / only new and changed films | "ShrinkRay takes up every film in the folder that has no finished conversion." / "ShrinkRay does not start over on the films it already knows. A conversion the restart interrupted is taken up again." | `config.app.auto_backlog` |
| ShrinkRay *version* | "The version that is running." | `status.version` |
| Data folder: /data | "Reports of failed jobs, conversions and quality measurements are in logs/ inside it. The running log is not written there; this command prints it." and `docker logs shrinkray`. Without `status.in_container`: "…; it goes to the terminal ShrinkRay runs in." | `status.data_folder`, as the server sees it: in a container, the path inside it |

A smallest saving of 0 reads "Smallest saving worth it: any", "No film is left alone because the saving is too small, as long as it gets smaller." Without `status.in_container` the folder's text ends "This is the folder it was started with. To use another one, start it with that folder." With `status.config_error` the block "Settings not applied" stands above the settings. A value is shown only while the data is current: without contact the page says "The settings show once there is contact with the server.", and a failed load says "The settings could not be loaded."

### A link that leads nowhere

An address the old dashboard used leads to its page: `#/library` to Films, `#/jobs` and `#/jobs/<id>` to the Overview, `#/retained` to Originals, `#/config` to Settings, `#/title/<path>` to `#/film/<path>` and `#/overview` to the Overview. `#/next` is not an address. Not drawn. An address under the dashboard that names no page shows `h1` "Page not found", "This address leads to no page." and the link "Go to the Overview". A film address whose percent-encoding is broken shows `h1` "Invalid link", "This address has a broken % code. Open the film from the Films list instead." and the link "Go to the Films"; a `%` that does not begin a percent-code is part of the path, so `#/title//media/100%.mkv` and `#/film//media/100%.mkv` lead to the film at `/media/100%.mkv`. Before the first list arrives (first load, also when the first attempt fails), a film's address shows the film's name and "Waiting for the server." Once a list has arrived, the address of a film that is not in it shows the link "All films", `h1` "Film not found" and "There is no film at this address. It may have been moved, renamed or removed." While the watcher is not looking or has not looked yet, the heading is "Film not listed" and the note says why: "ShrinkRay is starting. It lists the film again once it has looked through your folder.", "ShrinkRay stopped watching your folder. It lists the film again once it is running.", "ShrinkRay is paused. It lists the film again when you resume.", "ShrinkRay is waiting for a conversion you started yourself. It lists the film again when it continues.", "ShrinkRay is not looking for new films until its time window opens. It lists the film again then.", "ShrinkRay is waiting for free disk space. It lists the film again when it continues.", "ShrinkRay has not finished looking through your folder. It lists the film when it has.", "ShrinkRay is looking through your folder. It lists the film when it has finished." While there is no contact, the heading is "Film not listed" with "The film shows once there is contact with the server."; while the server answers with an error, "Film not listed" with "The film shows once the server answers again." A film still being copied leaves `status.copying` while the watcher is held back or stopped; while `status.watcher_looked_at` is unchanged since the dashboard last saw it in `status.copying` (the watcher has not finished another look), the heading stays "Film not listed" with "ShrinkRay is looking through your folder again. It lists the film when it has finished."; once a look finishes, the page shows the film again or "Film not found" ([#945](https://github.com/bennischober/ShrinkRay/issues/945)).

### The access key

Shown when the server answers 401, instead of the whole dashboard. Always dark, no navigation. `h1` "Enter your access key", "The key keeps other people on your network from seeing your films. This browser remembers it, so you only do this once.", the field "Access key", the button "Open the dashboard". Then "Don’t have the key?", "Type this in a terminal on your server. It prints the key. If you chose your own key when you set up ShrinkRay, use that one.", `docker exec shrinkray cat /data/token`.

The field is a password field and has the focus when the page appears and after a refused key. A key that is not accepted (not drawn): "This key was not accepted. Check that you copied all of it." under the field, tied to it with `aria-describedby`; the typed text stays, and a refused key is removed from the browser's storage. A key with a character outside printable ASCII is refused without a request, because the server cannot accept it. When the server gives no verdict on a key that was sent, the line there is "No connection to server. Try again." or "The server answers with an error. Try again."

The key is kept in `localStorage` (`shrinkray.token`); nothing on this page comes from the API.

## Left out on purpose

- Charts over time, speed figures and server load: they answer none of the operator's questions.
- Tick boxes in the list of originals.
- A savings forecast for films that have not been tested: it would be invented.
- A Jobs page, a queue to reorder, and any button that starts, stops or changes work.
- Deleting originals, for now (see "Decided").
- The database's path, memory use and the poll mode, and the old Overview's source and measured counts.
- The old dashboard's live probe table and chosen CRF/VMAF line while a film runs, the output bitrate and stale-plan warning on a film's page, and the Library's Saving column (actual and predicted); CRF, VMAF, the probe count and the source's codec, size and bitrate are under Technical details where a conversion is shown.

## Filled in here

The mockup leaves these open. Each has a default so that nobody waits; the maintainer changes one by changing this file.

- **Theme**: follows the device (`prefers-color-scheme`). There is no switch, because none is drawn.
- **Units**: 1 GB is 1,000,000,000 bytes, since the mockup goes from GB to TB at 1,000; sizes below 1 GB are shown in MB. `shrinkray retained list` divides by 1,024³ and writes GB, so its numbers differ from the dashboard's by about 7 % until [#803](https://github.com/bennischober/ShrinkRay/issues/803)'s "the words match" is settled (still open).
- **The sentences marked "not drawn"** in the tables above.
- **Order**: which state, status line and filter wins when several fit.
