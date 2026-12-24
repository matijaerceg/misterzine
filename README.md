# MisterZine: MiSTer FPGA catalogue and release tracker

An automated release database for **MiSTer FPGA** cores, and the public site it powers:

**[MiSTer FPGA Core & Arcade Tracker](https://misterzine.fyi/releases/)**,
a searchable, sortable tracker of every public MiSTer console, computer, and utility core
plus every public arcade title (1,000+ rows), with real debut dates back to **2017**,
shipped-update dates, screenshots, hardware photos, and RSS feeds. It refreshes itself
**four times a day** via GitHub Actions with no manual steps.

The database answers two questions:

- **Retrospective:** which titles exist, when did each core *debut* on MiSTer, and when
  was it last updated? (Real dates going back to 2017.)
- **Going forward:** what's *new or updated* since the last check, with a date stamp?

Everything the site shows is also available as plain JSON (see [Exports](#exports)).
User-visible site changes are logged in [CHANGELOG.md](CHANGELOG.md).

## The site (`docs/` → GitHub Pages)

A single dependency-free page (vanilla JS, self-hosted fonts, no trackers beyond a
privacy-friendly [GoatCounter](https://misterzine.goatcounter.com/) hit counter whose
dashboard is public, linked as "Traffic Stats" in the header).

**The table**
- One row per core or arcade title: 896 arcade, 69 computer, 44 console, 12 other
  (1,021 rows, all but a handful carrying a real dated debut).
- Sortable columns, multi-select Type / Source / Genre filters (every box starts
  checked; uncheck to hide), a Year range, and **type-anywhere search**: stray
  keystrokes go straight into the search box. Search ignores accents. The Source
  filter names the downloader database behind each row, so unchecking MiSTer
  Distribution shows exactly what a stock update_all does not deliver.
- Default sort is **Build Date**, newest first; the Title column stays pinned while
  scrolling horizontally; every column header explains itself on hover.
- **Type** reads `Arcade, <genre>` for arcade titles, one of fifteen genres (Shoot 'em up,
  Run 'n gun, Beat 'em up, Fighting, Platformer, Arena shooter, Fixed shooter, Rail shooter,
  Light gun, Racing, Maze, Puzzle, Sports, Tabletop & quiz, Other) derived from MAME
  catver.ini's genre and subgenre with hand pins for the sets catver files oddly) and
  `Console core` / `Computer core` / `Other core` for cores.
- **Core** links every row to its GitHub repository.
- Console/computer rows carry their hardware maker (Nintendo/Sega/Commodore/...) and the
  original hardware's release year (**Original Year**), from hand-verified maps in
  `misterzine.py`.
- **Opt-in columns** via the Columns dropdown: Genre, ROM Name (MAME setname), and the
  arcade metadata set (Resolution, Rotation, Players, Controls, Flip) from the curated
  [MiSTer Arcade Database](https://github.com/Toryalai1/MiSTer_ArcadeDatabase). Titles MAD
  hasn't catalogued yet show provisional gray values from MAME, explicit core
  launch-file metadata, and reviewed documentation. MAD replaces each fallback
  automatically once it supplies that field.
- Arcade titles are written the way humans write them, from MAME's descriptions
  ("Pac-Man", "Street Fighter II: The World Warrior"), not raw MRA filenames; discarded
  alternate names stay searchable.

### View presets

The **View preset** menu beside Columns applies sorting, columns and grouping
together. Standard presets follow MZ Arcade's browsing names: Build date, MiSTer
debut, A–Z, Manufacturer, Original year and Core. Cabinet setup brings
rotation, video signal, players and controls together. **Available presets** lets
each browser hide standard choices and opt into genre shortcuts.

Sorting Title, Manufacturer, Original Year, FPGA Core, Source or Genre shows the
corresponding sections. Build Date, MiSTer Debut and Changed on MZ group by the
selected date, using today, yesterday, Monday-based weeks, calendar months and
older years. The current heading stays beneath the column labels while scrolling.
Manufacturer sections combine first-company credits and corporate suffixes using
the app's rules. Core sections show implementations individually under multi-game
cores, with single-game cores and non-arcade systems gathered separately. These
sections are display headings; they never change catalogue identities or links.

Search and filters remain in place when applying a display preset. Genre presets
also select their named genre. The Favorites tab and star filter show saved entries. Manual display changes show
**modified**; **Reset preset** reapplies that preset. Presets and their adjustments
are remembered locally. Shared links carry the actual columns and grouping, remain
temporary across reloads, and can revert to the recipient's saved view. Collection
tabs retain their own display during in-page navigation.

Definitions and grouping helpers live in `docs/releases/view-presets.js`, with
presentation in `view-presets.css` and integration in `index.html`. Run
`node --test tools/view_presets.test.js` for grouping/validation checks and
`python tools/test_view_presets.py --url http://127.0.0.1:11176/releases/` against
a local static preview for Firefox interaction and responsive checks.

### Provisional arcade metadata

MAD remains authoritative per field. Before MAD covers a game, current MAME
supplements the legacy mame2003-plus cache; explicit MRA metadata can fill gaps,
while existing legacy descriptions and hand-reviewed corrections are preserved.
The `specs` command checks the latest official MAME release and derives a slim
cache only when that release changes. `enrich-mra` saves launch-file specs by
source and full path, so identically named files cannot cross-contaminate cores.

Resolution accepts explicit MRA scan classes (15/24/31 kHz) or entries in
`data/provisional_specs.json`, which records the reviewed sets and evidence.
Pixel dimensions, screenshots and MAME presentation timings never imply a scan
class. Flip remains MAD-only. MRA button totals that include Coin/Start or other
system controls are rejected, and absent button counts are not interpreted as
zero. Dedicated Mahjong panels retain their special-control description.

The public feed keeps the existing `prov` array and adds `prov_src`, a map from
provisional field names to source URLs (newline-separated when a description
combines sources). Both markers disappear per field when MAD supplies it.

**The detail panel**
- Arcade games with fan patches from [Arcade Patches](https://arcadepatches.com/) by strygo
  (translations, restorations, enhanced editions, CPS+ arranged soundtracks) list them in a
  Patches section, and a Patches filter narrows the list. Data field `pt` (type `t`, title
  `n`, subtitle `s`, version `v`, date `d`, page `u`, patched setname `sn`); the patched
  setnames also join `family_sets`. Neo Geo NG+ is not mapped yet.
- Every row opens a panel: arcade titles show self-hosted native-resolution screenshots
  (title / snap / in-game, ~920 titles covered); console and computer cores show a photo
  of the actual hardware (127 systems, in a deliberately lo-fi 16-color dithered style).
- Three dates side by side: **MiSTer debut**, **Latest update** (newest shipped build),
  and **Latest commit** (repo activity).
- Click-to-copy ROM/core names, per-system notes, and a "Report a problem" link
  (prefilled GitHub issue).
- **Every entry has a shareable deep link** (e.g. `releases/#pacman` opens Pac-Man's
  panel); a 🔗 button copies it, and the browser Back gesture closes the panel on mobile.
- Esc closes, arrow keys walk rows, a Theme menu with 17 palettes (Unit-01 by default).
- A **Launch button** that starts the game or core on your own MiSTer (see below).
- **Favorites** (star any row) live in the browser, or follow you across devices when you
  **sign in** with Google or GitHub (see below).

### Launch on your MiSTer

Every launchable entry's panel has a "▶ Launch on MiSTer" button that starts it on real
hardware: arcade entries launch the actual game (the `.mra` must be on your SD card),
console/computer entries load the core. There are two ways to connect a MiSTer, and
you can save several devices of either kind; the **My MiSTer(s)** button in the header
(and the ▾ chevron next to any Launch button) adds and removes them.

**Through Zaparoo** (works from anywhere, in every browser, with a real answer back):

1. On the MiSTer, install [Zaparoo Core](https://zaparoo.org/docs/platforms/mister/)
   2.17 or newer (it is in `update_all`'s MiSTer Extensions / Zaparoo repo) and run it
   once from the Scripts menu so it starts on boot.
2. Link it to a free [Zaparoo Online](https://online.zaparoo.com) account (Core's
   Settings > Online shows a code to approve on the website), then switch on
   **Remote control** in the same Settings > Online screen. Free accounts can remote
   control one device at a time; pick it on Zaparoo Online.
3. On Zaparoo Online, open Account > User API and create a key with the
   `devices:launch` and `read:devices` scopes. Copy it right away (it is shown once).
4. On the site, open My MiSTer(s), choose "Through Zaparoo", paste the key and click
   Find devices, then add your MiSTer from the list.

Clicking Launch then sends the request through Zaparoo's cloud to your MiSTer and the
button tells you what happened: launched, not found on that SD card, the MiSTer is
offline, or busy. The key stays in your browser's local storage; misterzine never sees
it and the site has no server of its own.

**On this network** (no account, works while you are on the same network):

1. On the MiSTer, install and run **Remote** from
   [MiSTer Extensions (mrext)](https://github.com/wizzomafizzo/mrext): available in
   `update_all` (MiSTer Extensions repo), then Scripts > `remote`. It starts a small web
   service on port 8182 and offers to keep itself running after reboots.
2. On the site, open My MiSTer(s), choose "On this network", and add your MiSTer's
   address (hostname or IP; `mister.local` works on a stock setup, and the port
   defaults to 8182). Give it a name if you have several.
3. Click Launch. On Chrome and Edge the request goes out silently after a one-time
   "devices on your network" permission; other browsers flash a small window for a
   second while the request is handed to the MiSTer (a web page can't quietly talk to
   a local device there, so the brief window *is* the request).

Notes for the network method:

- Android 16/17 (Pixels first) added a "local network" permission per app, and until
  your browser has it, launches fail silently. Launch once from a regular browser tab
  and tap Allow when Android asks about finding and connecting to nearby devices. If
  you use the site as an installed home-screen app, do that first launch in the
  regular browser: the permission prompt never appears inside the installed app, it
  just fails quietly. If no prompt appears at all, grant it manually under Android
  Settings > Apps > your browser > Permissions > Local network (or Nearby devices).
  (Or connect through Zaparoo instead, which needs no network permission at all.)
- On desktop and in regular browser tabs the launch window closes itself and returns
  you to the tracker. In an installed home-screen app on Firefox it cannot (the
  system freezes the tracker page while the launch window is up), so the window
  stays with a note; press back to return. The game launches either way.
- Device addresses live only in your browser's local storage; nothing is sent anywhere
  except to your own MiSTer, on your own network.

A few systems are launchable only through Zaparoo (it knows more MiSTer cores than
Remote does, for example Neo Geo Pocket, Virtual Boy, Apple IIgs and ao486), so a row
may show a Launch button for one saved device and not another. Picking a device from
the ▾ chevron launches on it and makes it the default.
- Launching a game you don't have on the SD card fails politely: the flashed tab shows
  Remote's error text before closing.
- Console/computer launches need that core installed on the MiSTer. A brief
  "no core found" flash means it isn't: Remote checks the actual core files on every
  launch, and `http://<mister-ip>:8182/api/systems` lists exactly which systems are
  launchable on your device. Installing the core (e.g. via `update_all` with the main
  MiSTer distribution enabled) makes it work immediately, no rescan needed.
- Known limitation: if your cores come from the DB9/SNAC fork (an `update_all` option
  for DB9 controller support), console/computer launches will always fail with
  "no core found". Those builds use renamed core files (like
  `SNES_20260611_22baeda_DB9.rbf`) that Remote cannot match to a system, and there is
  no workaround short of also installing the official cores. Arcade launches are not
  affected.
- Works from a phone on the same wifi too.

### MisterZine Frontend (the tracker on the MiSTer itself)

The same tracker also runs on the MiSTer, from the main menu, as
[MisterZine Frontend](https://github.com/matijaerceg/misterzine-on-device) (its own repo;
the site's [/frontend/](https://misterzine.fyi/frontend/) page is the landing page for it).
It consumes this site's published files directly: `releases/meta.json` (freshness hash),
`releases/data.json` (rows, same keys as the web table) and the PNGs under `images/`.
**Those files are a contract now.** Binaries on SD cards do not update with the site, so
field names, date formats, row keys and image file names must stay stable: add fields
freely, never rename or remove one without a deprecation period.

For arcade games it finds on the card that the catalogue does not list, the Frontend asks
a separate image service, `images.misterzine.fyi/snap/<setname>.png`, a Cloudflare Worker
over an R2 bucket seeded from the progettoSNAPS packs; source and setup in
[`images/`](images/). `docs/images` is unchanged by it.

### Accounts (favorites that follow you)

Favorites work without an account: stars are saved in the browser, and the star menu's
backup link restores them anywhere. Signing in ("Sign in" in the header, Google or
GitHub, no password) makes the same favorites follow you across browsers and devices:

- The first sign-in adds whatever the browser already had starred to the account. After
  that, every star is saved to the account as you click it; a star that could not be
  saved (offline) reverts and says so.
- Signing out keeps a copy in that browser. Deleting the account (on `/account/`) removes
  everything from the service immediately.
- Google and GitHub sign-ins are separate accounts; there is no linking.

The account service is a small Cloudflare Worker with a D1 database, source in
[`api/`](api/). It stores the provider's user id, the email the provider passes along,
the list of starred entry keys, and which site notice the account last closed (so a
closed notice stays closed on every device). Nothing else: no names, no saved MiSTers,
no Zaparoo keys. The [privacy page](https://misterzine.fyi/privacy/) is the user-facing version.

**RSS feeds** (last 30 days / 100 items, autodiscoverable from the page or via the
header's "RSS" link; items deep-link to the entry on the site):
- `docs/releases/feed.xml`: all changes (new + updated)
- `docs/releases/feed-new.xml`: new cores & games only
- `docs/releases/feed-updates.xml`: shipped updates only

### Date semantics (the part people get wrong)

- **MiSTer Debut** is when the core first appeared on MiSTer: the first commit of its
  per-core GitHub repo, hand-verified where repo history lies. A brand-new core not yet
  dated falls back to its `_YYYYMMDD` filename build date, shown grayed.
- **Last Updated** is the newest **shipped build**: the dated file `update_all` actually
  delivers (filename suffix for cores, the referenced core `.rbf`'s date for arcade
  rows). It is deliberately *not* the repo's latest commit, which often lands before or
  without a shipped build; that shows separately in the panel as "Latest commit".
- A Last Updated stamp carries a **day, not a clock**, but the site refreshes four times
  a day. So inside one date, rows are ordered by the refresh that first shipped them
  (`b`, the batch counter): what arrived at 18:12 sits above what has been showing since
  06:12, rather than slotting alphabetically into it. Assigned once per row and never
  revised, so a date's order is settled the moment it is published.

## How it stays fresh

`.github/workflows/update.yml` runs **four times a day** (00/06/12/18 UTC at :12):

1. `snapshot`: fetch the three upstream DBs, diff against the last snapshot, log dated
   `new`/`updated`/`removed` events.
2. `enrich-mra`: year/manufacturer/rbf/setname for any new arcade titles.
3. `repos` / `core-repos` / `jtcores` / `coinop`: incremental repo crawls for debut and
   last-update dates. Each crawl skips every repo not pushed since its last crawl, so a
   typical day costs a handful of API calls (non-fatal on hiccups).
4. `genre`, `patches`, `mad`, `specs`: refresh genre, fan patches, arcade metadata, and
   provisional specs.
5. `export` + `export-web`: regenerate the JSON exports and the static site.
6. Commit and push only if the published outputs actually changed (a quiet run publishes
   nothing). Pages serves `main /docs`, so the push *is* the deploy.

New arcade titles even get screenshots auto-backfilled from libretro-thumbnails on the
daily run; the higher-quality progettoSNAPS pass is a manual local step (see
[Images](#the-image-pipeline-tools)).

## The twenty-one sources (all public)

What the tracker lists and what takes a source off it is stated on the site's
[listing policy](https://misterzine.fyi/listing-policy/) page (`docs/listing-policy/`); the
"Currently off the tracker" and "Previously off the tracker" lists there are hand-maintained
alongside `DELISTED_SOURCES`.

1. **MiSTer Distribution**: `Distribution_MiSTer/db.json.zip` (official, all systems)
2. **JTcores (public)**: `jtcores_mister/jtbindb.json.zip` (Jotego's cores; Patreon betas
   are listed but labeled, see below)
3. **Coin-Op Collection**: `Distribution-MiSTerFPGA` `db` branch (public arcade cores)
4. **MeatCores (Meathax)**: `meathax/meatcores` `db` branch, arcade rows only (opt-in: no
   update_all toggle, users add the `[meathax/meatcores]` section to downloader.ini by hand).
   Off the site from 2026-10-21 to 2026-11-21. Source links point at `meathax/meatsauce`.
5. **rmCores (rmonic79)**: `rmonic79/rmcores` `db` branch (opt-in like MeatCores, section
   `[rmonic79/rmcores]`). Not new games: rmonic79's cores ship upstream through
   MiSTer-devel, and this db carries the same cores rebuilt with CRT Adjust / V-Size on the
   analog output and a pause overlay, under an `rm` rbf prefix so both builds coexist on one
   card. Each rm row is a deliberate second listing of a game the Distribution already has.
6. **Slop Cores (TheJesusFish)**: `TheJesusFish/Slop-Core` `db` branch (opt-in like MeatCores,
   section `[TheJesusFish/Slop-Core]`). His own words: "vibe coded, MAME-based" cores. New
   games in no other db: six Toaplan v2 boards (Batsugun, Dogyuun, FixEight, Ghox, Grind
   Stormer, Knuckle Bash) and Incredible Technologies 32-bit (BloodStorm, Street Fighter:
   The Movie, Time Killers). One `Arcade-<Core>_MiSTer` repo per core under his account.
7. **kuzecores (kuzearcade)**: `kuzearcade/kuzecores` `db` branch (opt-in like MeatCores,
   section `[kuzearcade/kuzecores]`), published 2026-09-19 after we asked. So far one core
   family, `Arcade-NMK16_MiSTer`: four bitstreams covering 97 MAME sets of the NMK16 68000
   boards (GunNail, Macross, Macross II, Thunder Dragon 1 and 2, Rapid Hero, Bombjack Twin,
   Power Instinct, Task Force Harrier, the Afega line). His repo says "Claude assisted". The
   MRAs sit in the db repo; the rbfs are `external_files.csv` entries pinned to a commit of
   the core repo, named `Arcade-NMK16_<family>_<date>.rbf` against `<rbf>NMK16_<family>`
   in the MRAs (MiSTer's prefix rule resolves them).
8. **blahm1d**: `https://mister.blahm1d.com/db.json.zip` (opt-in like MeatCores, section
   `[blahm1d]`). The db and every file it lists are
   served from a Cloudflare R2 bucket, so `enrich-mra` downloads his MRAs by the db's own
   file URLs. Its releases and source archives are in `blahm1d/MiSTer-cores`. Midway Y, T, X and Wolf Unit, Cruis'n USA,
   NARC, Exidy 440, Gladiator, The Legend of Kage (bootleg) and Night Slashers, all in
   `_Arcade/_blahm1d/` with the extra region sets under its `_alternatives`. Each game
   first shipped as a free-tier Patreon post, which is where the frozen debut dates come
   from. Tags are plain strings with no `tag_dictionary`. The db seeded with a subfolder
   per core and Night Slashers' region sets side by side, and was rebuilt flat minutes
   later: `snapshot` pairs an MRA whose bytes reappear at a new path as a move (dates,
   key and Updated kept, no feed events), and export-web still folds side-by-side region
   sets for this source should they come back. On 2026-10-09 the folder became
   `_Blahm1d` and every file gained a ` [blahm1d]` suffix; the MRA download matches the
   folder case-blind.
9. **bazset**: `bazset/MiSTer_BAZSET` `db` branch (opt-in like MeatCores, section
   `[bazset/MiSTer_BAZSET]`), opened 2026-10-01. Taito boards (Chase H.Q., Night Striker,
   S.C.I., Rainbow Islands, Volfied, Superman, Gigandes, the Asuka & Asuka family), Kaneko's
   B.Rap Boys and Bonk's Adventure, Namco's Ordyne, Gottlieb's Krull and Comad's
   strip-puzzle games on his EXPRO-02 core. MRAs in `_Arcade/_BAZSET/`, rbfs in the db repo;
   six cores also have a `<Game>-FPGA` repo. About half the games double another db's core
   (same-game labels apply). The db also ships the MAME ROM zips via `external_files.csv`;
   those are support files, never rows. Each game first shipped as a beta post on his
   Patreon (free-member posts), which is where the frozen debut dates come from.
10. **rossops (Sega Y Board)**: `rossops/Arcade-SegaYBoard_MiSTer` `main` branch (opt-in,
   section `[rossops/Arcade-SegaYBoard_MiSTer]`), since 2026-08-27. One core, six games:
   Galaxy Force II, Power Drift, G-LOC Air Battle, G-LOC R360, Rail Chase, Strike Fighter.
   The db lives in the core repo and points each file at `releases/` by its own url.
   The same author's X Board core went into the Distribution as a MiSTer-devel fork, so
   this source is in `DISTRIBUTION_TAKES_OVER`: once the Distribution ships one of its
   games (same MAME setname, or same family and base title), export-web lists only the
   Distribution row, which keeps the earlier debut and inherits the row's deep-link key.
11. **Ongo**: `OngoGablogian/MiSTer_Ongo` `db` branch (opt-in; add
   `[OngoGablogian/MiSTer_Ongo]` to downloader.ini). The source combines community arcade
   and non-arcade files. The catalogue keeps arcade MRAs and shipped arcade core bitstreams;
   it skips other systems, scripts, ROM payloads, support files and Cave practice-ROM MRAs.
   Nested VS System, Cave CV1000 and Taito F3 releases remain eligible when their MRA names a
   core included in the same database. The website hides Ongo listings already covered by
   another source (same ROM set, or same game and family); the original row takes over the
   hidden row's key (deep links and stars) and, when Ongo's copy is the same build, its panel
   says Ongo ships it too. Kyle Lester's cores are the exception: Ongo is their only
   distribution, so their rows always show. The shared catalogue feed retains every Ongo row
   so on-device app behavior is unchanged.
12. **theypsilon Unofficial Distribution**: `theypsilon/Unofficial_Distribution_MiSTer` `main`
   branch. Its arcade MRAs are tracked alongside the main Distribution; the other systems
   remain represented by their primary source.
13. **TomSVR**: `TomSVR-Mister/TomSVR-Arcade-Cores` `db` branch (opt-in, section
   `[TomSVR-Mister/TomSVR-Arcade-Cores]`), since 2026-10-19. Unofficial cores for small
   1990s boards (ESD, Yun Sung, Playmark, Gaelco's Splash!, Comad and others), built on
   JTFRAME from the MAME drivers with AI assistance; not Jotego cores. 18 undated
   `TomSVR_<core>.rbf` files and 114 MRAs in `_Arcade/_TomSVR/`, every regional and
   revision set side by side, which export-web folds to one row per game. The db carries
   no tags, so its rows have no favorites-export filter term. A few Comad games double
   bazset's EXPRO-02 core (same-game labels apply).
14. **decoryah**: `decoryah/MiSTer_decoryah` `db` branch (opt-in, section
   `[decoryah/MiSTer_decoryah]`), since 2026-10-19. His own cores from 12 repos: Metro, Taito L
   System, IGS PGM2, Konami's Violent Storm, Metamorphic Force, Monster Maulers and Gaiapolis,
   Kaneko's Heavy Unit and others. Every file entry carries its own url into a core repo, so
   the MRAs are fetched from the db (like blahm1d's). MRAs sit in `_Arcade/_Decoryah/_<Core>/`
   with every regional set side by side (folded to one row per game). No tags.
15. **ppriest**: `ppriest/MiSTer_ppriest` `db` branch (opt-in, section
   `[ppriest/MiSTer_ppriest]`), since 2026-10-19. His own cores from 11 repos: Seta,
   PlayChoice-10, Konami GX, Bally/Sente, Jaleco Mega System 32, Eolith, Vamphalf/Limenko,
   Hyper Neo Geo 64 and others; same db layout as decoryah's, MRAs flat in `_Arcade/` with
   `_alternatives`. No tags. MiSTer-devel adopted his Fuuki and Psikyo cores, so it is in
   `DISTRIBUTION_TAKES_OVER` (as are decoryah, Gm0rk and Rodimus Cores).
16. **Gm0rk**: `Gm0rk/Gm0rkCores` `db` branch (opt-in, section `[Gm0rk/Gm0rkCores]`), since
   2026-10-19. Atari G1, Atari G42, Incredible Technologies 8-bit, Midway Y-Unit and
   Midway T-Unit. Each core has its own MRA folder under `_Arcade/_Gm0rkCores/`.
17. **jlrh**: `jlrh/jlrh-misterfpga-db` `db` branch (opt-in, section
   `[jlrh/jlrh-misterfpga-db]`), since 2026-10-21. His "FF" cores from 11 family repos:
   Konami, Gaelco, Seibu, SNK, Tecfri, Technos, Cidelsa, Video System, Inder/Dinamic and
   Taito's Operation Wolf. Classic db: the MRAs and rbfs are committed on `main`, MRAs flat
   in `_Arcade/` with `_alternatives`, real per-core tags. Sunset Riders and World Rally ship
   two mainline sets each (`SIBLING_VARIANT_SOURCES` folds them).
18. **shmupfan**: `shmupfan/Distribution` `main` branch (opt-in, section `[shmupfan]`), since
   2026-10-21. 1945k III, Dooyong, DEC-8, Tecmo 16-bit and Taito G-NET (alpha) cores, one
   repo each. The db is a plain `db.json`, not zipped (`_db_json` reads both); every file
   entry carries its own url into a core repo, so the MRAs are fetched from the db. MRAs
   flat in `_Arcade/` with `_alternatives`, no tags.
19. **asturur**: `asturur/Mister-cores` `db` branch (opt-in, section `[asturur/Mister-cores]`),
   since 2026-10-25. Four JTFRAME cores built from the jotego/jtcores `andrea-cores` branch,
   not yet hardware verified so not in jtbindb: jtpspike (Power Spikes, Turbo Force, Karate
   Blazers, Aero Fighters as alternatives only, pinned in `ORPHAN_ALTERNATIVES`), jtf1grpr,
   jtsysfl (Final Lap R, Speed Racer) and jtroundu. MRAs and rbfs committed on `main`, MRAs
   flat in `_Arcade/` with `_alternatives`, no tags. Ongo shipped the same games from
   2026-09-16 and 2026-09-23 under other core names, which is where their debuts come from;
   the site folds Ongo's copies into these rows.
20. **Rodimus Cores**: `RodimusFVC/Rodimus_MiSTer_DB` `db` branch (opt-in, section `[RodimusFVC/Rodimus_MiSTer_DB]`), since 2026-11-16. RodimusFVC's own builds, many named `_TestBuild`: whole board families in one core (Galaxian, Space Invaders, Sega VIC Dual, Exidy, Universal, Gottlieb, Williams, Sega G80 and others), plus the Frotz interactive fiction core and Kodak's VCR game Isaac Asimov's Robots, one Other row each (the Infocom story MGLs are not listed). Everything installs under `_RodimusCores/` instead of the SD root: `SOURCE_PATH_MAPS` reads his paths in the usual `_Arcade/` shape and `sd_path` maps them back for the exported `mra` (the launch path). `_artwork` and `Not Working` MRAs are skipped. Every file entry carries its own url into a core repo, so the MRAs are fetched from the db. No tags. He also maintains Distribution cores, so it is in `DISTRIBUTION_TAKES_OVER`: about 290 of his 477 games are listed only under the Distribution, which keeps the earlier of the two debuts.
21. **smojeFPGA**: `smojeFPGA/MiSTer_smojeFPGA` `db` branch (opt-in, section `[smojeFPGA/MiSTer_smojeFPGA]`), since 2026-12-24. One core, NYNY, for Sigma Enterprises' New York! New York! board (New York! New York!, its Gottlieb set as an alternative, and Waga Seishun no Arcadia), GPL-3.0 source in `smojeFPGA/Arcade-NYNY_MiSTer`. Account, core and db were all created 2026-12-24; the developer asked for the listing through the feedback form that day. MRAs and the rbf committed on `main`, MRAs flat in `_Arcade/` with `_alternatives`, real per-core tags. Debuts frozen to 2026-12-24 (`SMOJEFPGA_FROZEN_DATES`).

Debuts for these seven are frozen per MRA (`*_FROZEN_DATES`): the day the MRA was first
committed where it is served from, but not before the core's first public build (Gm0rk's
core repos published GitHub releases two weeks before his db existed; jlrh's Gaelco games
were public from 2026-06-20, a month before his current db). None of jlrh, shmupfan or asturur is
in `DISTRIBUTION_TAKES_OVER`: that rule hides a row whenever the Distribution ships the
same game, even on another core (the Distribution's own Detana!! Twin Bee would hide
jlrh's).

All twenty-one publish the same `{timestamp, files{path:{hash,size}}}` format, so one parser
handles them.

Jotego and Coin-Op also publish Patreon early-access entries in their databases.
The tracker lists them with alpha/beta badges and excludes them from public-release
feeds. Access normally follows the database's default exclusion tags. For Coin-Op,
`snapshot` matches official core files to the release folders of the projects and branches on the MiSTer wiki. It caches the results by file and hash, retries unresolved matches, and flags competing matches for review. Community feeds can identify a publisher's core project directly in the binary's download URL.

`snapshot` also checks untagged launch files for an active `coinopkey.zip` requirement:
the October 2026 CPS1 batch omitted the upstream status tags (issue #15). These checks
use the database's exact file URLs and content hashes; results are cached in
`data/cache/coinop_access.json`. Unreadable or mismatched files stop the snapshot
instead of being treated as public. When both the tag and key requirement disappear,
the entry becomes public and is announced without changing its original debut date.

## Why it's built this way (important)

The obvious plan, "diff the git history of `db.json.zip`", **does not work**. All three
DB files are force-squashed (each lives in exactly one commit), and the Distribution repo
also wholesale-recommits its core files, so per-file git lineage is destroyed.

The **only** source of true historical MiSTer release dates is the **per-core GitHub
repos** (`MiSTer-devel/Arcade-*` for arcade, `MiSTer-devel/<core>_MiSTer` for
console/computer/other). Each repo's *first commit* is that core's MiSTer debut, and that
history is intact going back to 2017. So:

- **Retrospective dates** come from crawling those ~160 arcade repos (`repos` command)
  and the console/computer/other per-core repos (`core-repos` command).
- **The current catalog** comes from the 3 `db.json.zip` files (`snapshot` command).
- **Going-forward dates** come from snapshotting those DBs and diffing hashes over time.

> **Why `core-repos` matters:** console/computer/other cores ship as a single `.rbf`
> whose filename carries a `_YYYYMMDD` *build-date* suffix, **not** a debut date. An
> upstream mass rebuild restamps dozens of old cores with the same recent date (e.g. C64
> once looked like a 2026 release). `core-repos` replaces that with the real first-commit
> debut. Cores whose repo doesn't follow the `<core>_MiSTer` naming (odd repo names, or
> no repo at all) are pinned in the hand-verified `CORE_FROZEN_DATES` table in
> `misterzine.py`: looked up once and frozen so they can never drift to look newly
> released. The same principle applies everywhere: displayed dates never inflate to make
> old items look new (Jotego's Feb-2023 monorepo migration and wave rebuilds that touch
> every `.rbf` are both filtered out).

Jotego and Coin-Op keep their history elsewhere, and both are backfilled too:

- **Jotego** (`jtcores` command): cores live in the `jotego/jtcores` monorepo under
  `cores/<name>/`. Each folder's first/last commit gives debut + last-update. Titles map
  via the MRA `<rbf>` (`jt<name>.rbf` → `cores/<name>`). Dated back to ~2019.
- **Coin-Op** (`coinop` command): its `develop` branch tags releases in commit messages
  (`"Snow Bros. Release 20260611"`), parsed straight into title + date. Back to 2024.

Current dated coverage: **999 arcade titles** carry a real debut date (529 via
MiSTer-devel repos, 253 Jotego, 144 Coin-Op, the rest hand-verified), spanning
**2017 → today**. Every console/computer/other core has a real debut date too.

### Known rough edges
- A few MRAs share one MAME setname across genuinely different games (e.g. the `btime`
  conversions), so those rows can't be fully disambiguated for titles/screenshots.
- Jotego enrichment uses the top-level MRAs; deep `_alternatives/` variants are skipped.

## Commands

```bash
python misterzine.py snapshot     # fetch DBs, diff vs last snapshot, log dated events
python misterzine.py enrich-mra   # add year/manufacturer/rbf/setname from MRA XML
python misterzine.py repos        # MiSTer-devel arcade repo dates (incremental)
python misterzine.py core-repos   # console/computer/other core debut dates (incremental)
python misterzine.py jtcores      # Jotego dates from the jtcores monorepo (incremental)
python misterzine.py coinop       # Coin-Op dates from develop commit messages
python misterzine.py genre        # arcade genre from MAME catver.ini's genre/subgenre (joined on setname)
python misterzine.py patches      # fan patches from Arcade Patches (strygo), per-row `pt`
python misterzine.py mad          # arcade rotation/resolution/players/controls from MAD
python misterzine.py specs        # provisional specs from legacy/current MAME
python misterzine.py mame-meta    # derive committed mame_meta.json.gz from the raw MAME DAT (local pass)
python misterzine.py export       # write JSON/JSONL exports from the db
python misterzine.py export-web   # write the static site (docs/) for GitHub Pages
python misterzine.py stats        # database summary
python misterzine.py build        # snapshot + export + stats (--with-repos adds all date backfills)
```

Cold-start setup (full retrospective from an empty `data/`):

```bash
python misterzine.py build --with-repos   # snapshot + all four date backfills + export
python misterzine.py enrich-mra           # year/manufacturer/rbf/setname
python misterzine.py jtcores              # re-run: the rbf join can now attach Jotego dates
python misterzine.py genre                # needs setname from enrich-mra
python misterzine.py mad
python misterzine.py specs
python misterzine.py export-web
```

(`enrich-mra` must run before the Jotego join can match titles by `rbf` and before
`genre`/`mad`/`specs` can match by `setname`, hence the ordering.)

## Exports

| Export | What it is |
|---|---|
| `data/exports/arcade.json` | ~1,000 unique arcade titles, deduped across sources, with `year`, `manufacturer`, `rbf`, `setname`, `genre`, MiSTer `release_date`, `last_update`, source repo. |
| `data/exports/catalog.json` | Every current "release unit" across all 3 DBs (~2,000): arcade MRAs (including alternatives) + console/computer/other cores. |
| `data/exports/arcade_release_history.json` | ~160 arcade core repos with first-commit (debut) + last-commit dates: the raw retrospective timeline. |
| `data/exports/timeline.jsonl` | Append-only log of dated `new`/`updated`/`removed` events. |
| `data/misterzine.sqlite` | The database behind all of the above; query it directly. |

Example record (`arcade.json`):

```json
{
  "title": "Eeek! (Pac-Man Conversion)",
  "year": "1984", "manufacturer": "Epos Corporation",
  "rbf": "pacman", "setname": "eeekkp", "genre": "Platformer",
  "release_date": "2017-11-09T05:49:26Z",
  "last_update": "2026-06-26T06:12:21Z",
  "repo": "MiSTer-devel/Arcade-Pacman_MiSTer"
}
```

## The image pipeline (`tools/`)

Arcade screenshots are self-hosted at native resolution under
`docs/images/{title,snap,ingame}/`, keyed by MAME setname:

- `tools/build_manifest.py`: resolve title + snap + one in-game shot per arcade title,
  deterministically against [progettoSNAPS](https://www.progettosnaps.net/) packs, using
  the MAME DAT's `cloneof` to fall back to the parent set; libretro-thumbnails
  display-name matching backfills titles with no setname.
- `tools/fetch_images.py`: download and extract only the needed PNGs.
- `tools/fetch_system_photos.py`: console/computer hardware photos from Wikimedia
  Commons for `docs/images/systems/` (background-removed, alpha-trimmed, scaled to
  164px; full color).
- `docs/mask.js`: the CRT shadow-mask effect drawn over screenshots and hardware
  photos in the browser is the slot mask from Timothy Lottes' RVM (Retro Video
  Monitor) shader, released into the public domain under the Unlicense; ported here
  to canvas and rendered at the viewer's native device pixels.
- `data/cache/image_manifest.json` (committed) ties images to rows and records misses so
  runs don't re-resolve them.
- `tools/seed_r2.py`: fills the image service's R2 bucket with the whole snap and title
  packs by setname (see [`images/README.md`](images/README.md)); a manual local step
  like the progettoSNAPS pass, rerun on a pack version bump.

The daily CI job auto-fetches libretro shots for brand-new titles (progettoSNAPS can't
run on Actions); the native-res progettoSNAPS pass stays a manual local step.

## Data model (`misterzine.sqlite`)

- `sources`: the 3 DBs and their last-seen timestamps.
- `catalog`: one row per (source, path) release unit: system, title, hash, year,
  manufacturer, rbf, setname, genre, repo, release_date, last_update,
  first_seen/last_seen/last_changed.
- `arcade_repos` / `core_repos`: per-core repo crawl results (first_commit = debut,
  last_commit, commit count).
- `jt_cores` / `coinop_releases`: the Jotego and Coin-Op date backfills.
- `core_files`: dated shipped files per core, harvested at snapshot (feeds the site's
  Last Updated column).
- `events`: dated change log (the going-forward feed; feeds the RSS).
- `row_batches`: per deep-link key, which refresh run first shipped that row's current
  Last Updated value (the site's within-date arrival order).

## Layout

```
misterzine.py            # the tool (stdlib only; uses `gh` or GH_TOKEN for the API)
.github/workflows/
  update.yml             # the 4x-daily refresh + publish job
tools/                   # image pipeline (manifest build, fetchers, matching)
data/
  misterzine.sqlite      # the database (committed)
  badges.json            # retired Hardware Verified trial entries (dormant; see below)
  exports/               # JSON/JSONL outputs (committed)
  cache/                 # gitignored except: image_manifest.json,
                         #   ArcadeDatabase.csv (MAD fallback),
                         #   mame_meta.json.gz, mame2003_specs.json.gz,
                         #   mame_current_specs.json.gz, mra_specs.json
                         #   (committed so CI builds match local ones)
  snapshots/<source>/    # timestamped DB snapshots (diff inputs; gitignored)
  repos/                 # sparse Distribution clone for MRA metadata (gitignored)
LICENSE                  # MIT (code); see License section for data and images
docs/                    # the site, served by GitHub Pages from main /docs
  index.html             # redirect to /releases/
  fonts/  images/        # self-hosted Roboto + all screenshots/photos
  releases/
    index.html           # the app (single file, vanilla JS)
    data.json            # one slim record per row
    meta.json            # build stamp (staleness checks)
    feed*.xml            # the three RSS feeds
  badge/index.html       # notice that the Hardware Verified trial was retired
CHANGELOG.md             # user-visible site changes
```

## Hardware Verified (retired)

A trial seal for arcade cores, from 2026-10-07 to 2026-10-14, now retired. Its entries
are kept, unused, in `data/badges.json` (one entry per row with `reason` and pinned evidence
`links`). Nothing reads it any more: `export-web` no longer adds an `hv` field to
`data.json` and no longer publishes `releases/badges.json`.

## Release feed

The release feed includes an optional numeric `buttons` field for arcade games.
Zero means a confirmed zero-button count; an absent field means unknown. The
readable `ctl` description also preserves explicit zero counts, and `spc`
contains separately recorded special controls such as paddles and spinners.
`prov` identifies fallback values, including `buttons` when applicable. Curated
Arcade Database values take precedence, including zero. Check this contract with
`python -m unittest test_controls`.

## License

- **Code** (`misterzine.py`, `tools/`, the site's HTML/CSS/JS): [MIT](LICENSE).
- **Data** (`docs/releases/data.json`, `meta.json`, the RSS feeds, and everything under
  `data/exports/`): the [MiSTerZine Catalogue Licence](LICENSE-CATALOGUE), also served at
  <https://misterzine.fyi/releases/LICENSE.txt>. It is the CC BY 4.0 terms plus one
  condition, source neutrality: anyone who reuses the catalogue must treat entries the
  same whatever database they come from and whether or not they are installed, must not
  hide or single out entries by default on either basis, and may not distribute a subset
  chosen that way. Filters for those are fine as long as they are off by default and the
  user seeks them out; setup flows may not suggest them. Credit
  "MisterZine by Matija Erceg" and, where practical, link to <https://misterzine.fyi>.
  Versions published before 2026-09-17 stay CC BY 4.0. Note the data is not a versioned
  API: fields may be added or renamed without notice, so consume it defensively.

  **Why the catalogue has a neutrality condition.** MisterZine exists so that anyone can
  see every core the MiSTer ecosystem has produced, whichever database publishes it and
  whether or not their own MiSTer has it. I have put many days of work into gathering and
  checking that picture, and its value rests on it striving to be complete. What someone
  has installed usually reflects the defaults they started with, not a survey of
  everything available, so a catalogue view that starts from "what's installed" quietly
  inherits those defaults and stops doing the job. The condition asks one thing of
  software that builds on the catalogue: start from the whole catalogue, and let the user
  narrow it, rather than narrowing it for them. It does not restrict what anyone builds
  from their own data, and versions published before 2026-09-17 stay plain CC BY 4.0.
- **Images** (game screenshots, hardware photos) remain
  the property of their respective owners and are hosted for informational purposes; no
  license is granted for them. Fonts are Roboto (Apache License 2.0); the CRT mask in
  `docs/mask.js` is ported from Timothy Lottes' public-domain RVM shader (Unlicense).
