#!/usr/bin/env python3
"""
misterzine - a release database for MiSTer FPGA cores (arcade-focused).

Builds and maintains a local database of MiSTer releases from three angles:

  1. catalog  - the *current* set of titles across the four public DBs
                (MiSTer Distribution, JTcores public, Coin-Op Collection,
                MeatCores).
  2. repos    - the *retrospective* real release dates, mined from the
                per-core GitHub repos (MiSTer-devel/Arcade-*), whose first
                commit == the core's MiSTer debut (history goes back years).
  3. snapshot - the *going-forward* engine: snapshots each DB and diffs hashes
                against the previous snapshot to log dated new/updated events.

Why this shape: the db.json.zip files themselves are force-squashed (1 commit),
so their git history is useless for backfill. The per-core repos are the only
source of true historical MiSTer release dates.  See README.md.

Stdlib only. Uses the `gh` CLI just to borrow an auth token for the GitHub API.
"""

import argparse
import datetime as dt
import email.utils
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
import zipfile
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from arcade_specs import merge_specs, parse_mra_specs, parse_current_specs
from core_projects import MSX_PROJECTS, refresh_official

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SNAPDIR = DATA / "snapshots"
EXPORTDIR = DATA / "exports"
CACHEDIR = DATA / "cache"
DBPATH = DATA / "misterzine.sqlite"
DOCSDIR = ROOT / "docs"

# --- Sources --------------------------------------------------------------

SOURCES = [
    {
        "id": "distribution_mister",
        "name": "MiSTer Distribution",
        "db_url": "https://raw.githubusercontent.com/MiSTer-devel/Distribution_MiSTer/main/db.json.zip",
    },
    {
        "id": "jtbindb",
        "name": "JTcores (public)",
        "db_url": "https://raw.githubusercontent.com/jotego/jtcores_mister/main/jtbindb.json.zip",
    },
    {
        "id": "coinop",
        "name": "Coin-Op Collection",
        "db_url": "https://raw.githubusercontent.com/Coin-OpCollection/Distribution-MiSTerFPGA/db/db.json.zip",
    },
    {
        # Meathax's arcade cores (Sega System 32 / Multi 32 / System 24, SSV,
        # NARC, Do's Castle HW, ...). A standard downloader db (generated from
        # theypsilon's DB-Template, same as Coin-Op) but NOT toggleable inside
        # update_all's settings UI — users opt in by adding the [meathax/meatcores]
        # section to downloader.ini by hand; update_all then delivers it.
        "id": "meathax",
        "name": "MeatCores (Meathax)",
        "db_url": "https://raw.githubusercontent.com/meathax/meatcores/db/db.json.zip",
    },
    {
        # rmonic79's "rm" builds. NOT new games: his cores ship upstream
        # through MiSTer-devel (Night Slashers, Seibu Cup Soccer, Raiden, the
        # Darius line, ...) and this db carries the same cores rebuilt with
        # two sys/ framework features MiSTer-devel won't take: CRT Adjust /
        # V-Size on the analog output (HDMI untouched) and a pause overlay.
        # Different rbf name (rmNightSlashers) so both builds coexist on one
        # card; MRAs nest under _Arcade/_rmCores/ with an "rm " title prefix.
        # Same opt-in model as MeatCores: no update_all toggle, users hand-add
        # the [rmonic79/rmcores] section to downloader.ini. Every rm row is
        # therefore a deliberate second listing of a game the Distribution
        # already has -- the Source chip and the panel's opt-in note say so.
        "id": "rmcores",
        "name": "rmCores (rmonic79)",
        "db_url": "https://raw.githubusercontent.com/rmonic79/rmcores/db/db.json.zip",
    },
    {
        # TheJesusFish's "Slop-Core": his own words, "vibe coded, MAME-based
        # MiSTer FPGA cores". NEW games, none in any other db (Toaplan v2
        # boards: Batsugun, Dogyuun, FixEight, Ghox, Grind Stormer, Knuckle
        # Bash; and Incredible Technologies 32-bit: BloodStorm, Street
        # Fighter: The Movie, Time Killers). Standard DB-Template db, MRAs at
        # the _Arcade root, one repo per core under github.com/TheJesusFish.
        # Same opt-in model as MeatCores: no update_all toggle, users hand-add
        # the [TheJesusFish/Slop-Core] section to downloader.ini.
        "id": "slopcore",
        "name": "Slop Cores (TheJesusFish)",
        "db_url": "https://raw.githubusercontent.com/TheJesusFish/Slop-Core/db/db.json.zip",
    },
    {
        # kuzearcade's db, published 2026-09-19 after we asked (his issue #6).
        # First core family: Arcade-NMK16_MiSTer, the NMK16 68000 boards
        # (GunNail, Macross, Macross II, Thunder Dragon 1+2, Rapid Hero,
        # Bombjack Twin, Power Instinct, Task Force Harrier, the Afega line),
        # four bitstreams / 97 MAME sets, his repo says "Claude assisted".
        # NEW games bar two: Coin-Op also ships Black Heart and Thunder
        # Dragon (Patreon-gated there, free here). Standard DB-Template db;
        # the MRAs live in the db repo, the rbfs are external_files.csv
        # entries pinned to a commit of the core repo, so the shipped file is
        # Arcade-NMK16_<family>_<date>.rbf while the MRAs tag <rbf>NMK16_<family>
        # (MiSTer's prefix rule; _resolve_shipped_rbf handles it). Same opt-in
        # model as MeatCores: users hand-add [kuzearcade/kuzecores].
        "id": "kuzecores",
        "name": "kuzecores (kuzearcade)",
        "db_url": "https://raw.githubusercontent.com/kuzearcade/kuzecores/db/db.json.zip",
    },
    {
        # blahm1d's cores: the Midway boards (Y Unit, T Unit, X Unit, Wolf
        # Unit, Cruis'n USA), Williams' NARC, Exidy 440, Taito's Gladiator,
        # The Legend of Kage (bootleg) and Data East's Night Slashers. The
        # db.json.zip and its files are served from Cloudflare R2, so enrich-mra
        # downloads the MRAs by the db's own URLs. The same builds and sources
        # are published in blahm1d/MiSTer-cores. Tags are plain strings with no
        # tag_dictionary; the per-core one ('wolfunit') is the filter term.
        # Same opt-in model as MeatCores: users hand-add the [blahm1d]
        # section to downloader.ini.
        "id": "blahm1d",
        "name": "blahm1d",
        "db_url": "https://mister.blahm1d.com/db.json.zip",
    },
    {
        # bazset's cores, opened 2026-10-01 (announced on his Patreon as
        # "Downloader INI File"): Taito boards (Chase H.Q., Night Striker,
        # Rainbow Islands, Volfied, Superman, the Asuka & Asuka family, ...),
        # Kaneko (B.Rap Boys, Bonk's Adventure), Namco's Ordyne, Gottlieb's
        # Krull, and Comad's strip-puzzle games on his EXPRO-02 core. Many
        # double a game the Distribution, Jotego, rmCores or kuzecores
        # already ship as another core. Standard DB-Template db; MRAs nest
        # under _Arcade/_BAZSET/, rbfs live in the db repo. It also ships the
        # MAME ROM zips (external_files.csv, archive.org links); only the
        # MRA rows are listed. Same opt-in model as MeatCores: users hand-add
        # [bazset/MiSTer_BAZSET] (or drop in his downloader ini).
        "id": "bazset",
        "name": "bazset",
        "db_url": "https://raw.githubusercontent.com/bazset/MiSTer_BAZSET/db/db.json.zip",
    },
    {
        # rossops' Sega Y Board core (Galaxy Force II, Power Drift, G-LOC,
        # Rail Chase, Strike Fighter), a db of its own in the core repo since
        # 2026-08-27, rebuilt by hand with tools/make_db.py. Files sit under
        # releases/ and the db names each one by its own url (base_files_url
        # + path 404s). The same author's X Board core was forked into
        # MiSTer-devel, so this one may follow: DISTRIBUTION_TAKES_OVER hides
        # each game here once the Distribution ships it. Same opt-in model as
        # MeatCores: users hand-add [rossops/Arcade-SegaYBoard_MiSTer].
        "id": "rossops",
        "name": "rossops (Sega Y Board)",
        "db_url": "https://raw.githubusercontent.com/rossops/Arcade-SegaYBoard_MiSTer/main/db.json.zip",
    },
    {
        # TomSVR's unofficial cores, released 2026-10-19 (his GitHub issue
        # #14 asked for them): small 1990s boards (ESD, Yun Sung, Playmark,
        # Gaelco's Splash!, Comad, Paradise, NMG5, ...), 18 cores and 114
        # MRAs. Built on JTFRAME with jotego's chip modules, board logic from
        # the MAME drivers, developed with AI assistance (his README says
        # so); not jotego cores, hence the TomSVR_ rbf names. Undated rbfs
        # (TomSVR_esd.rbf), like Jotego's. Every regional/revision set sits
        # beside the mainline MRA in _Arcade/_TomSVR/ (no _alternatives), so
        # export-web folds them (SIBLING_VARIANT_SOURCES). The MRAs and the
        # db live on the repo's `db` branch. Several Comad games double
        # bazset's EXPRO-02 core. Same opt-in model as MeatCores: users
        # hand-add [TomSVR-Mister/TomSVR-Arcade-Cores].
        "id": "tomsvr",
        "name": "TomSVR",
        "db_url": "https://raw.githubusercontent.com/TomSVR-Mister/TomSVR-Arcade-Cores/db/db.json.zip",
    },
    {
        # decoryah's own cores (first builds 2026-10-03): Metro, Taito L
        # System, IGS PGM2, Konami's Violent Storm / Metamorphic Force /
        # Monster Maulers / Gaiapolis, Kaneko's Heavy Unit and others, 12 core
        # repos. A GitHub DB-Template db (build_db.py + config.json on main,
        # db.json.zip on the `db` branch): every file entry carries its own
        # url pinned to a commit of the core repo, MRAs install to
        # _Arcade/_Decoryah/_<Core>/ with every regional/revision set side by
        # side (SIBLING_VARIANT_SOURCES), plus MAME ROM zips (games/mame,
        # support files). No tags. Ongo mirrors his PGM2 build. Opt-in:
        # users hand-add [decoryah/MiSTer_decoryah].
        "id": "decoryah",
        "name": "decoryah",
        "db_url": "https://raw.githubusercontent.com/decoryah/MiSTer_decoryah/db/db.json.zip",
    },
    {
        # ppriest's own cores (first builds 2026-09-10): Seta, PlayChoice-10,
        # Konami GX, Bally/Sente SAC-1, Vamphalf/Limenko, Eolith, Jaleco
        # MegaSystem 32, Hyper Neo Geo 64 and others, 11 core repos. Same
        # DB-Template layout as decoryah's (per-file urls into the core
        # repos' releases/), MRAs flat in _Arcade/ with _alternatives, MAME
        # ROM zips, no tags. MiSTer-devel adopted his Fuuki and Psikyo cores
        # (they left this db), so DISTRIBUTION_TAKES_OVER watches it. Ongo
        # mirrors nearly all of it. Opt-in: [ppriest/MiSTer_ppriest].
        "id": "ppriest",
        "name": "ppriest",
        "db_url": "https://raw.githubusercontent.com/ppriest/MiSTer_ppriest/db/db.json.zip",
    },
    {
        # Gm0rk's cores (first builds 2026-09-26): Atari GT/G1 (Hydra, Pit
        # Fighter), Atari G42 (Road Riot 4WD, Guardians of the 'Hood) and
        # Incredible Technologies 8-bit (Golden Tee Golf, Capcom Bowling,
        # Hot Shots Tennis, ...). Classic downloader db: base_files_url into
        # Gm0rk/Gm0rkCores, MRAs in per-core folders under _Arcade/_Gm0rkCores/,
        # real tags. Each core repo published GitHub releases before the db
        # existed (2026-10-11). Opt-in: [Gm0rk/Gm0rkCores].
        "id": "gm0rk",
        "name": "Gm0rk",
        "db_url": "https://raw.githubusercontent.com/Gm0rk/Gm0rkCores/db/db.json.zip",
    },
    {
        # jlrh's (José Luis Rodríguez, forum name jose_82) "FF" cores, first
        # builds 2026-06-20: Konami (Mystic Warriors, Xexex, Asterix, Sunset
        # Riders, WEC Le Mans, ...), Gaelco, Cidelsa, Seibu, SNK, Tecfri,
        # Technos, Taito (Operation Wolf), Video System and Inder/Dinamic,
        # 11 family repos. Classic downloader db: base_files_url into
        # jlrh/jlrh-misterfpga-db, which commits the rbfs as well as the MRAs
        # (external_files.csv is empty). MRAs flat in _Arcade/ with
        # _alternatives, an "(FF ...)" qualifier in every file name, real
        # per-core tags (arcadeffxexex). Not in DISTRIBUTION_TAKES_OVER: the
        # Distribution's own Detana!! Twin Bee is another core of the same
        # game, and that rule would hide his. Opt-in: [jlrh/jlrh-misterfpga-db].
        "id": "jlrh",
        "name": "jlrh",
        "db_url": "https://raw.githubusercontent.com/jlrh/jlrh-misterfpga-db/db/db.json.zip",
    },
    {
        # shmupfan's cores, first builds 2026-09-30: 1945k III, Dooyong,
        # DEC8, Tecmo16 and Taito G-NET (alpha), one repo each. The db is a
        # PLAIN db.json on main (not zipped, so _db_json), every file entry
        # carrying its own url pinned to a core repo commit (releases/), so
        # the MRAs come from the db like decoryah's. MRAs flat in _Arcade/
        # with _alternatives, no tags, db_id "shmupfan". Opt-in: [shmupfan].
        "id": "shmupfan",
        "name": "shmupfan",
        "db_url": "https://raw.githubusercontent.com/shmupfan/Distribution/main/db.json",
    },
    {
        # asturur's (Andrea's) JTFRAME cores, a repo of his own since
        # 2026-10-23: Video System's Power Spikes board (Power Spikes, Turbo
        # Force, Karate Blazers, Aero Fighters), F-1 Grand Prix, Namco
        # System FL (Final Lap R, Speed Racer) and Round Up 5. Built from
        # the jotego/jtcores `andrea-cores` branch, not yet hardware
        # verified, so they are not in jtbindb; his README says they move
        # into jtcores once they are. Ongo carried every game but Round Up
        # 5 from 2026-09-16 (pspike, f1grpr) and 2026-09-23 (XNSYSTEMFL)
        # under other core names; this db is the author's own, so the site
        # shows these rows and folds Ongo's copies. Standard DB-Template
        # db (db.json.zip on `db`), MRAs and rbfs committed on main, MRAs
        # flat in _Arcade/ with _alternatives, no tags. Aero Fighters ships
        # only as alternatives (ORPHAN_ALTERNATIVES lists it). Opt-in:
        # [asturur/Mister-cores].
        "id": "asturur",
        "name": "asturur",
        "db_url": "https://raw.githubusercontent.com/asturur/Mister-cores/db/db.json.zip",
    },
    {
        # RodimusFVC's cores, a db of his own since 2026-10-22 ("Rodimus
        # Cores" forum thread): whole board families in one core each
        # (Galaxian, Space Invaders, Sega VIC Dual, Exidy, Universal, Sega
        # G80, Williams, ...), plus test builds of cores he also maintains
        # in MiSTer-devel (BluePrint, Qix, DECO Cassette, Kyugo, Pole
        # Position, SNK 6502, Vastar, UPL, Laserdisc), the Frotz
        # interactive-fiction core and a VCR board game (Robots). Standard
        # DB-Template db, every file carrying its own url pinned to a commit
        # of one of ~35 core repos (releases/). It installs to a top folder
        # of its own, _RodimusCores/, not _Arcade/: SOURCE_PATH_MAPS reads
        # it in the _Arcade/ shape. Undated *_TestBuild.rbf files beside
        # dated ones. No tags. Most of its games are Distribution games, so
        # DISTRIBUTION_TAKES_OVER lists only the rest. Opt-in:
        # [RodimusFVC/Rodimus_MiSTer_DB] (or his drop-in ini).
        "id": "rodimus",
        "name": "Rodimus Cores",
        "db_url": "https://raw.githubusercontent.com/RodimusFVC/Rodimus_MiSTer_DB/db/db.json.zip",
    },
    {
        # smojeFPGA's db, public since 2026-12-24 (the developer asked for
        # the listing through the site's feedback form the same day): one
        # core, NYNY, for Sigma Enterprises' New York! New York! board
        # (nyny, the Gottlieb set as an alternative, and Waga Seishun no
        # Arcadia). GPL-3.0 source in smojeFPGA/Arcade-NYNY_MiSTer; the
        # README says it was written with AI assistance and tested over
        # HDMI only. Standard DB-Template db (db.json.zip on `db`), MRAs
        # and the rbf committed on main, MRAs flat in _Arcade/ with
        # _alternatives, real per-core tags (arcadenyny). None of its games
        # is in another db. Opt-in: [smojeFPGA/MiSTer_smojeFPGA].
        "id": "smojefpga",
        "name": "smojeFPGA",
        "db_url": "https://raw.githubusercontent.com/smojeFPGA/MiSTer_smojeFPGA/db/db.json.zip",
    },
    {
        # Ongo's community database. It aggregates arcade MRAs and core builds
        # alongside other system databases, ROM payloads, scripts and extras;
        # only arcade MRA files and the shipped _Arcade/cores bitstreams are
        # part of this catalogue. It is an opt-in downloader section.
        "id": "ongo",
        "name": "Ongo",
        "db_url": "https://raw.githubusercontent.com/OngoGablogian/MiSTer_Ongo/db/db.json.zip",
    },
    {
        "id": "theypsilon_unofficial_distribution",
        "name": "theypsilon Unofficial Distribution",
        "db_url": "https://raw.githubusercontent.com/theypsilon/Unofficial_Distribution_MiSTer/main/unofficialdb.json.zip",
    },
]

# Sources tracked only in part: source id -> the systems we list. A source
# absent from this map is tracked in full.
#
# Meathax's db also carries "MiSTer Frontier" hybrid cores: a stub .rbf whose
# only job is to wake a background daemon that runs an ARM Linux binary on the
# HPS (NBlood, OpenBOR, ...), shipped alongside the daemon, its installer and
# the game binaries. Those are software ports, not FPGA cores, and this is a
# tracker of FPGA core releases — so only his arcade rows are listed.
SOURCE_SYSTEMS = {
    # MacLC also ships here; keep the existing official system listing.
    "theypsilon_unofficial_distribution": {"arcade"},
    "meathax": {"arcade"},
}

# Ongo's large aggregate db needs a path-level allowlist: its arcade folder
# also contains playlists and other support files. Cave practice-ROM MRAs are
# tools for games, not standalone release entries.
SOURCE_PATH_FILTERS = {
    "ongo": lambda path: (
        path.replace("\\", "/").lower().startswith("_arcade/")
        and (path.lower().endswith(".mra") or
             (path.replace("\\", "/").lower().startswith("_arcade/cores/")
              and path.lower().endswith(".rbf")))
        and "practice roms/" not in path.replace("\\", "/").lower()
    ),
}

# Sources taken off the site: {source id: rbf prefix}. None today (meathax
# was off 2026-10-21 to 2026-11-21, as {"meathax": "meathax_"}). Snapshots keep
# tracking a delisted source, so catalog, events and row_keys stay intact and
# only export-web skips its rows. Reinstating is deleting the entry: keys,
# debut dates and visitors' stars come back unchanged, and no feed item
# replays (feeds only list exported rows). The value is the rbf prefix
# aggregator dbs give the source's cores (Ongo ships Meathax_SegaSystem32 and
# friends): those copies leave too, or the site would show them in place of
# the hidden originals (source-visibility.js only hid them as duplicates).
DELISTED_SOURCES = {}


def _alternative_path(path):
    """True for an MRA filed as a regional/revision alternative. MiSTer's
    folder is _alternatives; meathax's Taito F3 set uses _alternative."""
    return re.search(r"/_alternatives?/", path.replace("\\", "/"), re.I) is not None


def delisted_row(row):
    """True for a row of a delisted source, or another db's copy of its cores."""
    if row["source_id"] in DELISTED_SOURCES:
        return True
    rbf = (row["rbf"] or "").lower()
    return any(rbf.startswith(prefix) for prefix in DELISTED_SOURCES.values())

# Dbs that ship a game's regional/revision sets as sibling MRAs instead of
# filing the extras under _Arcade/_alternatives/. The site lists each game
# once, so export-web folds them the way it drops alternatives
# (fold_sibling_variants). blahm1d seeded Night Slashers' Japan, Korea and
# Over Sea sets side by side; his 2026-09-25 rebuild moved Japan and Korea
# into _alternatives, which leaves the fold idle, but it stays in case a
# later rebuild puts them back. TomSVR and decoryah ship every set side by
# side; jlrh ships Sunset Riders' 2- and 4-player sets and two World Rally
# checksum sets in _Arcade/. meathax ships a second launcher of one game on
# the same core (a Twin Stick or 15kHz variant of Ikari Warriors, Guerrilla
# War, NARC and others) beside the plain one.
SIBLING_VARIANT_SOURCES = {"blahm1d", "ongo", "tomsvr", "decoryah", "jlrh", "meathax"}

# Opt-in dbs whose games may move into the MiSTer Distribution later
# (MiSTer-devel forked rossops' X Board core and ppriest's Fuuki and Psikyo
# cores). Once the Distribution ships one of their games, export-web lists
# only the Distribution's row (distribution_takeovers); nothing to do by hand.
# RodimusFVC commits to MiSTer-devel's own repos of nine of his cores, and
# most of his db's games already ship there (owner's call 2026-11-16: the
# Distribution's row wins).
DISTRIBUTION_TAKES_OVER = {"rossops", "decoryah", "ppriest", "gm0rk", "rodimus"}

# Sources added on the very day their first games came out. A first import
# is normally a silent seed (old games, no events, so nothing in the feeds);
# for these the first import IS the release, so it is logged as 'new' like
# any later addition. Inert once the source has catalog rows.
DEBUT_SEED_SOURCES = {"smojefpga"}

# Dbs that install outside _Arcade/. RodimusFVC's lives in a top folder of
# its own: _RodimusCores/_Arcade/ for the MRAs and _RodimusCores/cores/ for
# their rbfs (MiSTer finds a game's core in the cores/ folder beside its
# _Arcade/), plus _InteractiveFiction/ and _VCR/. Every reader of a db
# (_load_db) maps his paths onto the _Arcade/ shape the pipeline knows, so
# classify(), core_files, enrich-mra and the rename pairing all work
# unchanged; the export maps an arcade row's path back (sd_path), because
# the launch-on-MiSTer button opens the real file. Files that map to None
# are not part of the catalogue: his _artwork/ folder (the same games again,
# with artwork switched on), his "Not Working" folder, the Infocom MGLs that
# launch Frotz and the VCR MRA that launches Robots. Frotz and Robots are
# listed as Other cores, from their rbfs.
SOURCE_INSTALL_ROOTS = {"rodimus": "_RodimusCores/"}
RODIMUS_OTHER_CORES = {"frotz", "robots"}


def _rodimus_path(path):
    """RodimusFVC's install path in the pipeline's _Arcade/ shape, or None."""
    root = SOURCE_INSTALL_ROOTS["rodimus"]
    p = path.replace("\\", "/")
    if not p.lower().startswith(root.lower()):
        return None
    rest = p[len(root):]
    low = rest.lower()
    if low.endswith(".rbf"):
        name = rest.rsplit("/", 1)[-1]
        if core_name(title_from_path(name)).lower() in RODIMUS_OTHER_CORES:
            return "_Other/" + name
        return "_Arcade/" + rest if low.startswith("cores/") else None
    if low.startswith("_arcade/") and low.endswith(".mra"):
        sub = low[len("_arcade/"):]
        if sub.startswith(("_artwork/", "not working/")):
            return None
        return "_Arcade/" + rest[len("_arcade/"):]
    return None


SOURCE_PATH_MAPS = {"rodimus": _rodimus_path}


def sd_path(source_id, path):
    """The SD-card path a catalog path installs to: the catalog path itself,
    except for a db that installs under a root of its own (SOURCE_INSTALL_ROOTS),
    whose arcade paths were read in the _Arcade/ shape."""
    root = SOURCE_INSTALL_ROOTS.get(source_id)
    p = (path or "").replace("\\", "/")
    if root and p.lower().startswith("_arcade/"):
        return root + p
    return path

# Games MiSTer ships ONLY as an _Arcade/_alternatives MRA (the core authors
# carry a regional set and no mainline one). export-web drops alternatives, so
# these had no row, and the on-device app showed them as bare "Local" rows.
# Each entry passed the 2026-09-30 review of every db's alternatives: it
# installs from a db we crawl and its core ships in that same db; its setname
# is a MAME game (no hacks, systems or BIOS); no served row shares its
# setname, MAME parent or family; every ROM zip its MRA names is in the Arcade
# ROMs db update_all installs; and the owner approved it. Each is listed like
# any arcade row, but yields its clean title to an existing row (export-web),
# so a late listing never retitles a game already on the site. Keyed
# (source_id, catalog path):
#   setname, rbf -- from the MRA, pinned because enrich-mra reads only the
#     top-level MRAs;
#   debut -- the game's first MiSTer appearance, from the repo history;
#   listed -- the day the row joined the site. The feeds skip its events from
#     before then, so an old game getting a row is never announced as news.
# Distribution packs its alternatives into the mra_alternatives archive rather
# than listing them as db files, so fetch_db reads that archive's summary for
# its entries here (_archived_orphans).
ORPHAN_ALTERNATIVES = {
    # Midway's own two-player cocktail game, not Taito's Part II (MAME:
    # "Space Invaders II (Midway, cocktail)", no parent). Shipped as
    # releases/Space Invaders II (Midway, cocktail).mra in the core repo's
    # first commit (MiSTer-devel/Arcade-SpaceInvaders_MiSTer ba6f59ce), moved
    # to MRA-Alternatives_MiSTer 2021-06-04. Launch-tested on the MisterPi.
    ("distribution_mister",
     "_Arcade/_alternatives/_Space Invaders/Space Invaders Part II (Midway, Cocktail).mra"):
        {"setname": "invad2ct", "rbf": "spaceinvaders", "debut": "2020-12-24", "listed": "2026-10-01"},
    # first public jtbin commit of the MRA (jotego/jtbin ffbbc188; the
    # jttwin16 MRAs entered jtbin 2024-12-31, no earlier Cue Brick path)
    ("jtbindb", "_Arcade/_alternatives/_Cuebrick/Cue Brick (Japan).mra"):
        {"setname": "cuebrickj", "rbf": "jttwin16", "debut": "2025-01-24", "listed": "2026-10-01"},
    # Coin-Op's "ALPHA68K 20221116" release (85126a11, as _Super Baseball
    # Champion/, renamed the next day), alongside Gang Wars and Sky Adventure
    ("coinop", "_Arcade/_alternatives/_Super Champion Baseball/Super Champion Baseball (Japan).mra"):
        {"setname": "sbasebalj", "rbf": "alpha68k", "debut": "2022-11-16", "listed": "2026-10-01"},
    # Rule 4 relaxed 2026-10-14: a game whose only served rows run on another
    # core gets its own row (kuzecores serves the parents, avspirit and edf,
    # on Arcade-JalecoMS1BCD; these two run on Coin-Op's Mega System 1).
    # Reported by Gadget on the misterfpga.org thread. Debuts are Coin-Op's
    # first (beta) commits, the convention its other Mega System 1 rows use.
    # Both launch-tested on the MisterPi from the parent zips Update All
    # installs (avspirit.zip, edf.zip are merged sets).
    ("coinop", "_Arcade/_alternatives/_Avenging Spirit/Phantasm (Japan).mra"):
        {"setname": "phantasm", "rbf": "megasys1_a", "debut": "2023-07-08", "listed": "2026-10-14"},
    ("coinop", "_Arcade/_alternatives/_E.D.F. - Earth Defense Force/E.D.F. -  Earth Defense Force (Japan, Prototype).mra"):
        {"setname": "edfp", "rbf": "megasys1_a", "debut": "2024-01-01", "listed": "2026-10-14"},
    # asturur ships Aero Fighters only as alternatives (his README lists it
    # as a jtpspike game); jlrh's row is the other core. Debut is Ongo's
    # first commit of the same alternatives folder (2026-09-16), the day
    # the pspike build went public.
    ("asturur", "_Arcade/_alternatives/_Aero Fighters/Aero Fighters (Taiwan - Japan, set 1).mra"):
        {"setname": "aerofgtb", "rbf": "jtpspike", "debut": "2026-09-16", "listed": "2026-10-25"},
}

# GitHub org + name prefix where the retrospective arcade release dates live.
ARCADE_REPO_ORG = "MiSTer-devel"
ARCADE_REPO_PREFIX = "Arcade-"

UA = "misterzine/0.1 (+https://github.com/MiSTer-devel)"


# --- small helpers --------------------------------------------------------

def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def iso_z(s):
    """Normalize an ISO-8601 UTC timestamp to the trailing-Z form so values
    from GitHub (…Z) and now_iso() (…+00:00) compare lexically."""
    return (s or "").replace("+00:00", "Z")


def epoch_to_iso(ts):
    try:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).replace(microsecond=0).isoformat()
    except Exception:
        return None


def log(*a):
    print(*a, file=sys.stderr, flush=True)


_token_cache = None


def gh_token():
    global _token_cache
    if _token_cache is None:
        # Prefer an env token (GitHub Actions sets GITHUB_TOKEN; we also honour
        # GH_TOKEN) so the pipeline authenticates in CI without `gh auth login`.
        tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        if not tok:
            try:
                tok = subprocess.check_output(["gh", "auth", "token"], text=True).strip()
            except Exception:
                tok = ""
        _token_cache = tok
    return _token_cache


# Prefer certifi's CA bundle when it's installed: some local Python builds carry
# a trust store too old for the modern Let's Encrypt chain (adb.arcadeitalia.net,
# letsencrypt.org, ...). Absent certifi (e.g. bare CI python) None falls back to
# the platform default, which is current there anyway.
try:
    import ssl as _ssl
    import certifi as _certifi
    _SSL_CONTEXT = _ssl.create_default_context(cafile=_certifi.where())
except ImportError:
    _SSL_CONTEXT = None


def http_get(url, headers=None, want_headers=False, retries=3):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60, context=_SSL_CONTEXT) as r:
                body = r.read()
                if want_headers:
                    return body, dict(r.headers)
                return body
        except urllib.error.HTTPError as e:
            last = e
            # respect secondary rate limit / abuse
            if e.code in (403, 429):
                wait = 2 ** attempt * 3
                log(f"  rate-limited ({e.code}), sleeping {wait}s")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            time.sleep(2 ** attempt)
    raise last


def gh_api(path, want_headers=False):
    url = "https://api.github.com" + path if path.startswith("/") else path
    headers = {"Accept": "application/vnd.github+json"}
    tok = gh_token()
    if tok:
        headers["Authorization"] = "Bearer " + tok
    body, hdrs = http_get(url, headers=headers, want_headers=True)
    data = json.loads(body) if body else None
    return (data, hdrs) if want_headers else data


# --- DB layer -------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, name TEXT, db_url TEXT,
    last_timestamp INTEGER, last_timestamp_iso TEXT, last_fetch TEXT
);
CREATE TABLE IF NOT EXISTS catalog (
    source_id TEXT, path TEXT, system TEXT, kind TEXT, title TEXT,
    hash TEXT, size INTEGER,
    year TEXT, manufacturer TEXT, rbf TEXT, setname TEXT, genre TEXT,
    repo TEXT, release_date TEXT, last_update TEXT,
    first_seen TEXT, last_seen TEXT, last_changed TEXT,
    PRIMARY KEY (source_id, path)
);
CREATE TABLE IF NOT EXISTS arcade_repos (
    repo TEXT PRIMARY KEY, core TEXT, html_url TEXT,
    first_commit TEXT, last_commit TEXT, commits INTEGER, crawled_at TEXT
);
CREATE TABLE IF NOT EXISTS core_repos (
    repo TEXT PRIMARY KEY, core TEXT, html_url TEXT,
    first_commit TEXT, last_commit TEXT, commits INTEGER, crawled_at TEXT
);
CREATE TABLE IF NOT EXISTS jt_cores (
    folder TEXT PRIMARY KEY, rbf TEXT,
    first_commit TEXT, last_commit TEXT, commits INTEGER, crawled_at TEXT
);
CREATE TABLE IF NOT EXISTS coinop_releases (
    title TEXT PRIMARY KEY, release_date TEXT, commit_date TEXT
);
CREATE TABLE IF NOT EXISTS core_files (
    source_id TEXT, path TEXT, rbf TEXT, build_date TEXT, hash TEXT, changed TEXT,
    PRIMARY KEY (source_id, path)
);
CREATE TABLE IF NOT EXISTS events (
    ts TEXT, source_id TEXT, path TEXT, title TEXT, system TEXT,
    event_type TEXT, hash TEXT
);
CREATE TABLE IF NOT EXISTS row_keys (
    source_id TEXT, path TEXT, k TEXT UNIQUE, assigned_at TEXT,
    PRIMARY KEY (source_id, path)
);
CREATE TABLE IF NOT EXISTS row_batches (
    k TEXT PRIMARY KEY, updated TEXT, batch INTEGER, stamped_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_catalog_title ON catalog(title);
"""


def _ensure_columns(con):
    """Add columns introduced after the original schema to a pre-existing DB.

    CREATE TABLE IF NOT EXISTS won't alter an already-created table, so add new
    columns idempotently (the ALTER no-ops/raises if the column already exists).
    """
    for table, col, decl in [("catalog", "setname", "TEXT"),
                             ("catalog", "genre", "TEXT"),
                             ("catalog", "beta", "INTEGER DEFAULT 0"),
                             ("catalog", "gate", "TEXT"),
                             ("core_files", "download_repo", "TEXT"),
                             ("arcade_repos", "is_fork", "INTEGER"),
                             ("arcade_repos", "parent_owner", "TEXT")]:
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass  # column already present


def connect():
    DATA.mkdir(exist_ok=True)
    con = sqlite3.connect(DBPATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _ensure_columns(con)
    return con


# --- classification -------------------------------------------------------

def classify(path):
    """Return (system, kind, is_release_unit) for a db file path."""
    p = path.replace("\\", "/")
    low = p.lower()
    if low.startswith("_arcade/") and low.endswith(".mra"):
        return "arcade", "title", True
    if low.startswith("_arcade/"):
        return "arcade", "support", False  # cores/, mra alts, hbmame, etc.
    if low.startswith("_console/") and low.endswith(".rbf"):
        return "console", "core", True
    if low.startswith("_computer/") and low.endswith(".rbf"):
        return "computer", "core", True
    if low.startswith("_other/") and low.endswith(".rbf"):
        return "other", "core", True
    if low.startswith("_console/"):
        return "console", "support", False
    if low.startswith("_computer/"):
        return "computer", "support", False
    return "support", "support", False


def tracked_path(source_id, path):
    """False for db entries a partly-tracked source ships that we don't list."""
    path_filter = SOURCE_PATH_FILTERS.get(source_id)
    if path_filter is not None and not path_filter(path):
        return False
    allowed = SOURCE_SYSTEMS.get(source_id)
    return allowed is None or classify(path)[0] in allowed


def tracked_files(source_id, files):
    """Filter a snapshot's path->meta map down to what this source is tracked
    for. Applied to BOTH sides of the snapshot diff so an untracked path is
    simply invisible: it never seeds a row, and it never looks 'removed'."""
    if source_id not in SOURCE_SYSTEMS and source_id not in SOURCE_PATH_FILTERS:
        return files
    return {p: m for p, m in files.items() if tracked_path(source_id, p)}


def purge_untracked(con, source_id):
    """Sweep rows a source shipped before we narrowed what we track (or that
    landed from an interleaved run of an older build). Idempotent, and cheap
    enough to run every snapshot — the filter above keeps it a no-op."""
    if source_id not in SOURCE_SYSTEMS:
        return 0
    gone = set()
    for table in ("catalog", "events", "row_keys"):
        gone |= {r[0] for r in con.execute(
            f"SELECT DISTINCT path FROM {table} WHERE source_id=?", (source_id,))
            if not tracked_path(source_id, r[0])}
    for table in ("catalog", "events", "row_keys"):
        con.executemany(f"DELETE FROM {table} WHERE source_id=? AND path=?",
                        [(source_id, p) for p in sorted(gone)])
    return len(gone)


def title_from_path(path):
    stem = Path(path.replace("\\", "/")).name
    for ext in (".mra", ".rbf"):
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
            break
    return stem


def norm_key(title):
    """Loose normalized key for joining titles across sources / to repos."""
    t = title.lower()
    t = re.sub(r"\(.*?\)|\[.*?\]", "", t)        # drop (World ...) [hash] etc.
    t = re.sub(r"[^a-z0-9]+", "", t)
    return t


def _retitle_key(title):
    """Strict rename-pairing key: punctuation-insensitive but variant-keeping.
    "Jungle King Japan" and "Jungle King (Japan)" must pair, while "Game (US)"
    and "Game (World)" must not — so unlike norm_key, parenthesized content
    stays in the key. A trailing build stamp is not part of the name
    (blahm1d seeded RevX_09132026.mra), so it is dropped and an MRA restamped
    with a later date pairs with the old one. A rename that keeps the bytes
    (his rebuild made that file Revolution X.mra) pairs by hash in snapshot."""
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"_\d{8}$", "", title).lower())


# --- fetch + normalize ----------------------------------------------------

def _gate_terms(d):
    """Map each Patreon-gate filter term in the db's default_options.filter to
    its tag id, e.g. {"jtbeta": 128, "coinop-collection-beta": 101}.

    A downloader db hides paywalled cores from non-patrons by shipping a
    default filter that negates a tag ("[MiSTer] !jtbeta",
    "[MiSTer] !coinop-collection-beta !coinop-collection-alpha"); patrons
    override the filter and unlock the core with a per-device key. The gate is
    therefore defined by the filter, not by tag names: Coin-Op's dictionary
    also holds 'arcadealpha68k' (the Alpha68k core), which any name-based
    "contains alpha" rule would wrongly paywall. Dictionary keys drop the
    hyphens the filter terms keep, so match on a normalised spelling."""
    filt = (d.get("default_options") or {}).get("filter") or ""
    td = d.get("tag_dictionary", {}) or {}
    norm = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
    by_norm = {norm(k): v for k, v in td.items()}
    gates = {}
    for tok in filt.split():
        if tok.startswith("!") and len(tok) > 1:
            tid = by_norm.get(norm(tok[1:]))
            if tid is not None:
                gates[tok[1:]] = tid
    return gates


def _archived_orphans(source_id, d):
    """{path: file entry} for this source's ORPHAN_ALTERNATIVES entries that
    its db ships inside an archive (Distribution's mra_alternatives) instead of
    as plain files, read from the archive's summary file (a zipped json whose
    entries have db.json's file shape: hash, size, tags against the same
    tag_dictionary). Only the pinned paths are taken: the other
    alternatives would never be shown, and ingesting a thousand of them would
    only grow the catalog. A summary that fails to load maps each wanted path
    to None; cmd_snapshot then carries the catalog's last values forward, so a
    blip never reads as the game leaving the db."""
    wanted = {p for sid, p in ORPHAN_ALTERNATIVES
              if sid == source_id and p not in d.get("files", {})}
    if not wanted:
        return {}
    out = {}
    try:
        for arc in (d.get("archives") or {}).values():
            url = (arc.get("summary_file") or {}).get("url")
            if not url:
                continue
            raw = http_get(url)
            if raw[:2] == b"PK":
                z = zipfile.ZipFile(BytesIO(raw))
                raw = z.read(z.namelist()[0])
            listed = json.loads(raw).get("files", {})
            for p in wanted & set(listed):
                out[p] = listed[p]
    except Exception as e:
        log(f"  {source_id}: archive summary unreadable ({e}); keeping the last values")
        return {p: None for p in wanted}
    return out


def _db_json(raw):
    """A downloader db's JSON from its download: most dbs ship db.json.zip,
    but shmupfan's db_url is a plain db.json (the downloader takes both)."""
    if raw[:2] == b"PK":
        z = zipfile.ZipFile(BytesIO(raw))
        raw = z.read(z.namelist()[0])
    return json.loads(raw)


def _load_db(source):
    """A source's db, its file paths in the _Arcade/ shape every reader
    expects (SOURCE_PATH_MAPS; files that map to None are dropped)."""
    d = _db_json(http_get(source["db_url"]))
    remap = SOURCE_PATH_MAPS.get(source["id"])
    if remap:
        files = {}
        for path, meta in d.get("files", {}).items():
            mapped = remap(path)
            if mapped:
                files[mapped] = meta
        d["files"] = files
    return d


def _coinop_key_gates(d, tagged):
    """Catch Coin-Op MRAs that load a supporter key but lack the db gate tag.

    Read the exact files named by the db (its base URL pins a commit), before
    snapshot records events. Cache by path + content hash, including negative
    results, so CI only downloads changed MRAs. A failed download, bad XML or
    hash mismatch aborts the snapshot: unknown access must not become public.
    Explicit db tags retain their alpha/beta stage; this fallback is beta.
    """
    import xml.etree.ElementTree as ET

    cache_path = CACHEDIR / "coinop_access.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    wanted = {p: m for p, m in d.get("files", {}).items()
              if classify(p)[:2] == ("arcade", "title") and p not in tagged}

    def inspect(item):
        path, meta = item
        digest = meta.get("hash")
        previous = cache.get(path, {})
        if digest and previous.get("hash") == digest and isinstance(previous.get("key_required"), bool):
            return path, previous
        url = meta.get("url")
        if not url and d.get("base_files_url"):
            url = d["base_files_url"].rstrip("/") + "/" + urllib.parse.quote(path, safe="/")
        if not url or not digest:
            raise ValueError(f"Coin-Op access check: missing URL or hash for {path}")
        raw = http_get(url)
        if hashlib.md5(raw).hexdigest() != digest:
            raise ValueError(f"Coin-Op access check: content hash mismatch for {path}")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            raise ValueError(f"Coin-Op access check: invalid MRA {path}") from e
        # Parse active XML, not comments or mentions in descriptions. Other
        # sources' keys and filenames containing 'beta' imply nothing here.
        required = any(name.strip().lower() == "coinopkey.zip"
                       for rom in root.iter("rom")
                       for name in rom.get("zip", "").split("|"))
        return path, {"hash": digest, "key_required": required}

    with ThreadPoolExecutor(max_workers=8) as pool:
        checked = dict(pool.map(inspect, wanted.items()))
    # Only publish the new cache after every required file has been checked.
    CACHEDIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(checked, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                          encoding="utf-8")
    return {path: "coinop-collection-beta" for path, meta in checked.items() if meta["key_required"]}


def core_download_repo(url):
    """A project explicitly named in a binary download URL from the publisher."""
    match = re.fullmatch(
        r"https://(?:raw\.githubusercontent\.com/([\w.-]+/[\w.-]+)/[^?#]+|"
        r"github\.com/([\w.-]+/[\w.-]+)/(?:raw/|releases/download/)[^?#]+)\.rbf(?:\?[^#]*)?",
        url or "", re.I)
    return (match[1] or match[2]) if match else None


def fetch_db(source):
    """Download a db.json.zip, return (ts, {path: {hash,size}}, {path: gate}, gates).

    gates is {filter term: tag id} for every gate the db declares
    (_gate_terms); the third value maps each gated path to its term. The
    difference between "the source freed everything" and "the tag key moved
    and we are about to mass-graduate 20 rows by accident" is whether the
    term is still declared (see cmd_snapshot's guard).

    Patreon-gated cores ship in the public db but need a key to run
    (Jotego's jtbeta.zip; Coin-Op's per-device licence), so they're
    effectively paywalled. Since 2026-07-16 these are INGESTED and listed
    (labeled on the site) rather than dropped - the returned map tells
    cmd_snapshot which rows to flag. When a core graduates to free, the
    source removes the tag (and Coin-Op's key requirement); the row's flag clears, its gated-debut date stays
    (no recency inflation), and the graduation logs a 'new' event so the
    feeds announce it going public."""
    log(f"  fetching {source['name']} ...")
    d = _load_db(source)
    if source["id"] == "distribution_mister":
        try:
            refresh_official(d, CACHEDIR / "official_core_projects.json", http_get, log)
        except Exception as exc:
            # Publish releases during an upstream outage. Export only reuses
            # cached project matches whose file path AND hash still agree.
            log(f"::warning::Official project lookup incomplete; keeping previous evidence: {exc}")
    gates = _gate_terms(d)
    by_id = {tid: term for term, tid in gates.items()}
    files = {}
    gated = {}
    for path, meta in d.get("files", {}).items():
        for tid in meta.get("tags", []):
            if tid in by_id:
                gated[path] = by_id[tid]
                break
        files[path] = {"hash": meta.get("hash"), "size": meta.get("size")}
        if path.lower().startswith("_arcade/cores/") and path.lower().endswith(".rbf"):
            repo = core_download_repo(meta.get("url"))
            if repo:
                files[path]["download_repo"] = repo
    if source["id"] == "coinop":
        gated.update(_coinop_key_gates(d, gated))
    for path, meta in _archived_orphans(source["id"], d).items():
        files[path] = meta and {"hash": meta.get("hash"), "size": meta.get("size")}
    if gated:
        per = Counter(gated.values())
        log("    " + ", ".join(f"{n} {t}" for t, n in sorted(per.items())) + " (Patreon-gated) files flagged")
    return d.get("timestamp"), files, gated, gates


# These projects now ship the same filename stem. Keep the catalogue names that
# their existing dates, feeds and favorites use. The SD path stays verbatim.
SHARED_CORE_PROJECTS = {
    ("_Computer", "MSX"): {
        "MiSTer-devel/MSX_MiSTer": "MSX",
        "MiSTer-devel/MSX1_MiSTer": "MSX1",
    },
}


def identify_shared_cores(files, old_files):
    cache = CACHEDIR / "official_core_projects.json"
    evidence = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    official = evidence.get("files", {})
    names = evidence.get("msx_projects")
    msx_titles = {name: MSX_PROJECTS[node][0] for node, name in (names or {}).items() if node in MSX_PROJECTS}
    held = set()
    for path, meta in list(files.items()):
        directory, _, filename = path.rpartition("/")
        if not filename.lower().endswith(".rbf"):
            continue
        title = title_from_path(filename)
        stem = core_name(title)
        projects = SHARED_CORE_PROJECTS.get((directory, stem))
        if projects is None:
            continue
        if names is not None:
            projects = msx_titles
        digest, owners = official.get(path, (None, []))
        if digest != meta.get("hash") or len(owners) != 1 or owners[0] not in projects:
            log(f"::warning::Holding unverified shared core {path} for review")
            held.update(projects.values())
            del files[path]
            continue
        meta["catalog_title"] = projects[owners[0]] + title[len(stem):]
    if held:
        # Keep the last confirmed edition until its replacement can be identified.
        confirmed = {core_name(meta["catalog_title"]) for meta in files.values() if meta.get("catalog_title")}
        for path, meta in old_files.items():
            title = meta.get("catalog_title") or title_from_path(path)
            if path.startswith("_Computer/") and core_name(title) in held - confirmed:
                files.setdefault(path, meta)


def latest_snapshot(source_id):
    sd = SNAPDIR / source_id
    if not sd.exists():
        return None
    snaps = sorted(sd.glob("*.json"))
    if not snaps:
        return None
    return json.loads(snaps[-1].read_text(encoding="utf-8"))


def catalog_files(con, source_id):
    """Reconstruct the previous {path: {'hash': ...}} baseline from the committed
    catalog table. Used when no snapshot file is present — e.g. a fresh checkout
    on CI, where data/snapshots/ is gitignored but the sqlite (which carries the
    last-seen hash per path) IS committed. Without this the diff engine would see
    no prior state, re-seed every run, and never log a going-forward event."""
    rows = con.execute(
        "SELECT path, hash, title, size FROM catalog WHERE source_id=?", (source_id,)
    ).fetchall()
    return {r["path"]: {"hash": r["hash"], "catalog_title": r["title"], "size": r["size"]} for r in rows}


def write_snapshot(source_id, timestamp, files):
    sd = SNAPDIR / source_id
    sd.mkdir(parents=True, exist_ok=True)
    stamp = str(int(timestamp) if timestamp else int(time.time()))
    path = sd / f"{stamp}.json"
    path.write_text(json.dumps({"timestamp": timestamp, "files": files}), encoding="utf-8")
    return path


# --- command: snapshot (going-forward diff engine) ------------------------

def cmd_snapshot(args):
    con = connect()
    total_events = 0
    selected_source = getattr(args, "source", None)
    for source in SOURCES:
        if selected_source and source["id"] != selected_source:
            continue
        ts, files, gated, gates = fetch_db(source)
        # an archived orphan whose summary failed to load: last crawl's values
        for path in [p for p, meta in files.items() if meta is None]:
            row = con.execute("SELECT hash, size FROM catalog WHERE source_id=? AND path=?",
                              (source["id"], path)).fetchone()
            if row:
                files[path] = {"hash": row["hash"], "size": row["size"]}
            else:
                del files[path]
        files = tracked_files(source["id"], files)
        swept = purge_untracked(con, source["id"])
        if swept:
            log(f"  {source['name']}: purged {swept} untracked row(s)")
        prev = latest_snapshot(source["id"])
        ts_iso = epoch_to_iso(ts) or now_iso()

        # Patreon-gated bookkeeping (jtbeta, coinop-collection-beta/alpha).
        # Gated rows are listed (labeled) since 2026-07-16, so instead of
        # purging we track the flag across snapshots:
        # - graduated: was gated, still shipped, tag gone -> now public. Flag
        #   clears via upsert_catalog below; log it as a 'new' event (it IS newly
        #   public - that's the release feed readers care about). The row itself
        #   persists, so its gated-debut date never inflates to graduation day.
        # - vanished: was gated, no longer in the db at all (pulled upstream).
        #   Purge the row like the old filter did - a paywalled core that even
        #   patrons no longer receive has no business on the site - and stay
        #   quiet: no 'removed' event for something that was never public.
        beta_set = set(gated)
        prev_gate = {r["path"]: r["gate"] for r in con.execute(
            "SELECT path, gate FROM catalog WHERE source_id=? AND beta=1", (source["id"],))}
        prev_beta = set(prev_gate)
        # Tripwire, per gate term: the flag is derived from the db's filter and
        # tag dictionary, so if a source ever renames or restructures a term
        # the lookup quietly yields nothing, EVERY row badged with it
        # "graduates" in one crawl, and the feeds announce a wave of releases
        # that never happened. A genuine mass-graduation is possible but has
        # never occurred (they trickle out one core at a time), so treat a
        # total collapse of any one term as a schema change and stop rather
        # than publish it. Per term, because Coin-Op declares two: its alpha
        # tier emptying legitimately must not be masked by its beta tier, nor
        # vice versa. Clearing it is deliberate: confirm against the live db,
        # then either fix the lookup or, if the source really did free them
        # all, run the snapshot once with MZ_ALLOW_BETA_COLLAPSE=1.
        if not os.environ.get("MZ_ALLOW_BETA_COLLAPSE"):
            live_terms = set(gated.values())
            for term, n_prev in Counter(prev_gate.values()).items():
                # term None = rows flagged before the gate column existed;
                # they answer to whichever term the db declares now
                if term in live_terms or (term is None and live_terms):
                    continue
                raise SystemExit(
                    f"GATE TAG COLLAPSE ({source['id']}/{term}): {n_prev} rows carried "
                    "this gate last crawl, none do now. "
                    + ("The db no longer declares the term in default_options.filter "
                       "or tag_dictionary, so it was renamed or moved; fix fetch_db"
                       if term not in gates else
                       "The term still exists but no file carries its tag")
                    + ". Refusing to mass-graduate them (it would announce "
                      f"{sum(1 for p, t in prev_gate.items() if t == term and p in files)} "
                      "false 'new' releases in the feeds). "
                      "Set MZ_ALLOW_BETA_COLLAPSE=1 if this is real.")
        graduated = (prev_beta & set(files)) - beta_set
        for path in prev_beta - set(files):
            con.execute("DELETE FROM catalog WHERE source_id=? AND path=?",
                        (source["id"], path))

        con.execute(
            "INSERT INTO sources(id,name,db_url,last_timestamp,last_timestamp_iso,last_fetch) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "last_timestamp=excluded.last_timestamp, last_timestamp_iso=excluded.last_timestamp_iso, "
            "last_fetch=excluded.last_fetch",
            (source["id"], source["name"], source["db_url"], ts, ts_iso, now_iso()),
        )

        if prev is not None:
            old_files = prev["files"]
            seed = False
        else:
            # No snapshot file on disk (fresh CI checkout — snapshots/ is
            # gitignored). Fall back to the committed catalog table so the diff
            # still works; only a genuinely empty catalog is a true first seed.
            old_files = catalog_files(con, source["id"])
            seed = not old_files and source["id"] not in DEBUT_SEED_SOURCES
        # An on-disk snapshot predating a SOURCE_SYSTEMS narrowing still lists
        # the untracked paths; drop them so they can't read as 'removed'.
        old_files = tracked_files(source["id"], old_files)
        if source["id"] == "distribution_mister":
            identify_shared_cores(files, old_files)
        events = []

        for path, meta in files.items():
            system, kind, is_unit = classify(path)
            if not is_unit:
                continue
            old = old_files.get(path)
            if path in beta_set:
                # Patreon-gated: listed on the site but never announced — the
                # feeds speak only of things every reader can download.
                etype = None
            elif path in graduated:
                etype = "new"  # tag dropped: newly public, whatever the hash did
            elif old is None and (source["id"], path) in ORPHAN_ALTERNATIVES:
                # first crawl of a pinned archive entry: an old game the
                # catalog only now reads, not a release
                etype = None
            elif old is None:
                etype = "seed" if seed else "new"
            elif old.get("hash") != meta.get("hash"):
                etype = "updated"
            else:
                etype = None
            if etype:
                events.append((ts_iso, source["id"], path, meta.get("catalog_title") or title_from_path(path), system, etype, meta.get("hash")))

        # removals (only meaningful after seed). Skip paths that were beta:
        # a vanished beta file is purged above, and a "removed" event for
        # something that was never public would misrepresent the history.
        if not seed:
            for path in old_files:
                if path not in files and path not in prev_beta:
                    system, kind, is_unit = classify(path)
                    if not is_unit:
                        continue
                    # On CI there is no snapshots/ dir, so old_files falls back
                    # to the catalog — which keeps rows for vanished paths.
                    # Without this guard the same removal re-logs every run.
                    last = con.execute(
                        "SELECT event_type FROM events WHERE source_id=? AND path=? "
                        "ORDER BY ts DESC, rowid DESC LIMIT 1",
                        (source["id"], path)).fetchone()
                    if last and last["event_type"] == "removed":
                        continue
                    events.append((ts_iso, source["id"], path, old_files[path].get("catalog_title") or title_from_path(path), system, "removed", None))

        # upsert catalog rows for everything currently present
        upsert_catalog(con, source["id"], files, ts_iso, seed, gated)
        # A missing access label may have announced this exact keyed MRA in
        # an earlier crawl (Coin-Op CPS1, #15). Retract those false events so
        # they cannot reappear when the game later becomes public. Preserve
        # older, different revisions: a public game can genuinely enter beta.
        if source["id"] == "coinop":
            con.executemany(
                "DELETE FROM events WHERE source_id=? AND path=? AND hash=? "
                "AND event_type IN ('new','updated')",
                [(source["id"], p, files[p]["hash"]) for p in gated if p in files],
            )
        events += upsert_core_files(con, source["id"], files, ts_iso)

        # A core rebuild renames its rbf (PDP1_20190101.rbf -> PDP1_20260702.rbf),
        # which the diff sees as new+removed and upsert_catalog as a brand-new row
        # — leaving the stale row behind (the export SELECTs the whole catalog, so
        # the site would show the core twice) and stamping today as the new row's
        # release_date (recency inflation). Treat it as a rename instead: carry
        # the old row's debut/first_seen onto the new row, then drop the old row.
        # MRA retitles ("Jungle King Japan" -> "Jungle King (Japan)") are the
        # same rename in title-row clothing, but norm_key drops parenthesized
        # content so it can't pair them; match on a key that keeps it. Only
        # paths NEW this snapshot are rename candidates — an established row
        # must never have its dates overwritten by a colliding removed one.
        # An MRA whose bytes reappear at a new path was moved, not released
        # (blahm1d flattened his per-core folders and renamed
        # RevX_09132026.mra to Revolution X.mra, identical content): pair it
        # by hash first, whatever its name, and log nothing for the pair, so
        # the feeds never announce a folder reshuffle as a wave of new games.
        moved = set()
        if not seed:
            current = {}
            new_titles = {}
            new_by_hash = {}
            for path in files:
                system, kind, is_unit = classify(path)
                if is_unit and kind == "core":
                    title = files[path].get("catalog_title") or title_from_path(path)
                    current.setdefault((system, core_name(title)), path)
                elif is_unit and kind == "title" and path not in old_files:
                    new_titles.setdefault((system, _retitle_key(title_from_path(path))), path)
                    if files[path].get("hash"):
                        new_by_hash.setdefault((system, files[path]["hash"]), path)
            for path in old_files:
                if path in files or path in prev_beta:
                    continue
                system, kind, is_unit = classify(path)
                if not is_unit:
                    continue
                if kind == "core":
                    title = old_files[path].get("catalog_title") or title_from_path(path)
                    new_path = current.get((system, core_name(title)))
                elif kind == "title":
                    h = old_files[path].get("hash")
                    new_path = new_by_hash.get((system, h)) if h else None
                    if new_path:
                        moved.update((path, new_path))
                    else:
                        new_path = new_titles.get((system, _retitle_key(title_from_path(path))))
                else:
                    continue
                old_row = con.execute(
                    "SELECT release_date, first_seen, last_changed FROM catalog WHERE source_id=? AND path=?",
                    (source["id"], path)).fetchone()
                if new_path and old_row:
                    # release_date is copied verbatim (even NULL: an undated old
                    # row means the true debut is unknown, not "today")
                    con.execute(
                        "UPDATE catalog SET release_date=?, first_seen=? WHERE source_id=? AND path=?",
                        (old_row["release_date"], old_row["first_seen"], source["id"], new_path))
                    if path in moved:
                        # same bytes: nothing shipped, so Updated must not move
                        con.execute(
                            "UPDATE catalog SET last_changed=? WHERE source_id=? AND path=?",
                            (old_row["last_changed"], source["id"], new_path))
                    con.execute("DELETE FROM catalog WHERE source_id=? AND path=?",
                                (source["id"], path))
                    # Deep-link key follows the row across the rename; on a
                    # conflict the stale entry stays and the export's adoption
                    # rule reclaims it.
                    con.execute(
                        "UPDATE OR IGNORE row_keys SET path=? WHERE source_id=? AND path=?",
                        (new_path, source["id"], path))

        if moved:
            events = [e for e in events if not (e[2] in moved and e[5] in ("new", "removed"))]
            log(f"  {source['name']}: {len(moved) // 2} MRA(s) moved or renamed, content unchanged")
        if not seed:
            con.executemany(
                "INSERT INTO events(ts,source_id,path,title,system,event_type,hash) VALUES(?,?,?,?,?,?,?)",
                events,
            )
        write_snapshot(source["id"], ts, files)
        kind_counts = {}
        for e in events:
            kind_counts[e[5]] = kind_counts.get(e[5], 0) + 1
        log(f"  {source['name']}: {'SEED' if seed else 'diff'} -> {kind_counts or 'no changes'}")
        total_events += 0 if seed else len(events)

    con.commit()
    con.close()
    log(f"snapshot done. {total_events} new dated events logged.")


def upsert_catalog(con, source_id, files, ts_iso, seed, gated=None):
    """gated: {path: gate term} from fetch_db. beta=1 for any gated row keeps
    every downstream test on `beta` working; `gate` carries which term."""
    gated = gated or {}
    for path, meta in files.items():
        system, kind, is_unit = classify(path)
        if not is_unit:
            continue
        title = meta.get("catalog_title") or title_from_path(path)
        gate = gated.get(path)
        beta = 1 if gate else 0
        row = con.execute(
            "SELECT hash, first_seen FROM catalog WHERE source_id=? AND path=?",
            (source_id, path),
        ).fetchone()
        if row is None:
            # A title first seen via the going-forward diff (not the initial
            # seed) is genuinely debuting now, so its detection time IS its real
            # MiSTer release date — stamp it. Seed-time inserts leave it NULL so
            # the retrospective repo crawls supply the true historical debut and
            # old undated titles are never inflated to the cold-build date.
            # (Beta rows keep this stamp through graduation: their debut is
            # when patrons first got them, not when the tag came off.)
            release_date = None if seed else ts_iso
            con.execute(
                "INSERT INTO catalog(source_id,path,system,kind,title,hash,size,release_date,first_seen,last_seen,last_changed,beta,gate) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, path, system, kind, title, meta.get("hash"), meta.get("size"),
                 release_date, ts_iso, ts_iso, ts_iso, beta, gate),
            )
        else:
            changed = row["hash"] != meta.get("hash")
            con.execute(
                "UPDATE catalog SET hash=?, size=?, system=?, kind=?, title=?, last_seen=?, beta=?, gate=?, "
                "last_changed=CASE WHEN ? THEN ? ELSE last_changed END WHERE source_id=? AND path=?",
                (meta.get("hash"), meta.get("size"), system, kind, title, ts_iso, beta, gate,
                 changed, ts_iso, source_id, path),
            )


def upsert_core_files(con, source_id, files, ts_iso):
    """Track the _Arcade/cores/*.rbf files (classify() marks them 'support',
    so they never reach the catalog). Their date-suffixed filenames carry the
    shipped build date — what update_all actually delivers — which the export
    joins onto arcade rows via each MRA's rbf. Jotego ships undated rbfs
    (jt1942.rbf); record when a file's hash changes anyway, but NOT as a
    column signal — every Jotego release wave rebuilds all ~74 binaries
    bit-differently, so `changed` marks "a release wave landed" (useful for a
    future feed), not "this core changed". The table mirrors the current db;
    removed/renamed paths are pruned (a rebuild renames the dated file, and
    the new row carries the new date).

    Returns a list of 'updated' event tuples: a dated rbf replacing an older
    dated build of the same core (SDGundamPS_20260514 -> SDGundamPS_20260714)
    is a shipped arcade core update the main diff can't see — the .mra files
    are untouched, so without this the site's Last Updated column moves but
    the feeds say nothing (GitHub issue #1). Keying on the filename RENAME,
    never the hash, keeps Jotego wave rebuilds out by construction: their
    undated rbfs change hash in place and must stay silent."""
    seen = set()
    events = []
    for path, meta in files.items():
        low = path.replace("\\", "/").lower()
        if not (low.startswith("_arcade/cores/") and low.endswith(".rbf")):
            continue
        seen.add(path)
        stem = title_from_path(path)
        row = con.execute(
            "SELECT hash, download_repo FROM core_files WHERE source_id=? AND path=?",
            (source_id, path)).fetchone()
        if row is None:
            rbf, bdate = core_name(stem).lower(), core_build_date(stem)
            prev = con.execute(
                "SELECT build_date FROM core_files WHERE source_id=? AND rbf=? "
                "AND path<>? AND build_date IS NOT NULL",
                (source_id, rbf, path)).fetchone()
            if bdate and prev and prev["build_date"] != bdate:
                events.append((ts_iso, source_id, path, stem, "arcade",
                               "updated", meta.get("hash")))
            con.execute(
                "INSERT INTO core_files(source_id,path,rbf,build_date,hash,download_repo) VALUES(?,?,?,?,?,?)",
                (source_id, path, rbf, bdate, meta.get("hash"), meta.get("download_repo")))
        elif row["hash"] != meta.get("hash") or row["download_repo"] != meta.get("download_repo"):
            con.execute(
                "UPDATE core_files SET changed=CASE WHEN hash IS NOT ? THEN ? ELSE changed END, "
                "hash=?, download_repo=? WHERE source_id=? AND path=?",
                (meta.get("hash"), ts_iso, meta.get("hash"), meta.get("download_repo"), source_id, path))
    stale = [r["path"] for r in con.execute(
        "SELECT path FROM core_files WHERE source_id=?", (source_id,)) if r["path"] not in seen]
    con.executemany("DELETE FROM core_files WHERE source_id=? AND path=?",
                    [(source_id, p) for p in stale])
    return events


# --- command: repos (retrospective release dates) -------------------------

_org_repos_cache = None


def list_org_repos():
    """All public repos in ARCADE_REPO_ORG, keyed by lowercased name (GitHub
    repo lookups are case-insensitive; some repos vary the _MiSTer suffix case).
    One paginated listing serves both the arcade and console/computer crawls,
    and each repo object's pushed_at lets them skip repos untouched since the
    last crawl."""
    global _org_repos_cache
    if _org_repos_cache is not None:
        return _org_repos_cache
    repos = {}
    page = 1
    while True:
        data, hdrs = gh_api(
            f"/orgs/{ARCADE_REPO_ORG}/repos?per_page=100&page={page}&type=public", want_headers=True
        )
        if not data:
            break
        for r in data:
            repos[r["name"].lower()] = r
        link = hdrs.get("Link", "")
        if 'rel="next"' not in link:
            break
        page += 1
    _org_repos_cache = repos
    return repos


def list_arcade_repos():
    return [
        r for r in list_org_repos().values()
        if r["name"].startswith(ARCADE_REPO_PREFIX) and not r.get("archived", False)
    ]


def repo_commit_bounds(full_name, path=None):
    """Return (first_commit_iso, last_commit_iso, commit_count) using the Link trick.

    Optionally scope to a path (e.g. a core's folder in a monorepo).
    """
    suffix = f"&path={path}" if path else ""
    data, hdrs = gh_api(f"/repos/{full_name}/commits?per_page=1{suffix}", want_headers=True)
    if not data:
        return None, None, 0
    last_iso = data[0]["commit"]["committer"]["date"]
    # find last page number from Link header
    link = hdrs.get("Link", "")
    m = re.search(r'[?&]page=(\d+)[^>]*>;\s*rel="last"', link)
    count = int(m.group(1)) if m else 1
    if count <= 1:
        return last_iso, last_iso, 1
    oldest = gh_api(f"/repos/{full_name}/commits?per_page=1&page={count}{suffix}")
    first_iso = oldest[0]["commit"]["committer"]["date"] if oldest else last_iso
    return first_iso, last_iso, count


def cmd_repos(args):
    con = connect()
    log("listing arcade core repos ...")
    repos = list_arcade_repos()
    log(f"  found {len(repos)} {ARCADE_REPO_PREFIX}* repos")
    if args.limit:
        repos = repos[: args.limit]
    crawled = {
        r["repo"]: r["crawled_at"]
        for r in con.execute("SELECT repo, crawled_at FROM arcade_repos").fetchall()
    }
    skipped = 0
    for i, r in enumerate(repos, 1):
        full = r["full_name"]
        # incremental: a repo's first/last commit can't change without a push,
        # so skip anything not pushed since we last crawled it (--force overrides)
        prev = crawled.get(full)
        if prev and not getattr(args, "force", False) and iso_z(r.get("pushed_at")) <= iso_z(prev):
            skipped += 1
            continue
        try:
            first, last, count = repo_commit_bounds(full)
        except Exception as e:
            log(f"  [{i}/{len(repos)}] {full}: ERROR {e}")
            continue
        core = r["name"].replace("_MiSTer", "")
        con.execute(
            "INSERT INTO arcade_repos(repo,core,html_url,first_commit,last_commit,commits,crawled_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET "
            "first_commit=excluded.first_commit, last_commit=excluded.last_commit, "
            "commits=excluded.commits, crawled_at=excluded.crawled_at",
            (full, core, r["html_url"], first, last, count, now_iso()),
        )
        if i % 20 == 0 or i == len(repos):
            con.commit()
            log(f"  [{i}/{len(repos)}] {full}  debut={first[:10] if first else '?'}  updated={last[:10] if last else '?'}")
    if skipped:
        log(f"  skipped {skipped} repos unchanged since last crawl")
    con.commit()
    _sweep_fork_parents(con, repos)
    con.commit()
    join_repos_to_catalog(con)
    apply_frozen_arcade_core_dates(con)
    con.commit()
    con.close()
    log("repos crawl done.")


def _sweep_fork_parents(con, repos):
    """Record which MiSTer-devel arcade repos are GitHub forks and who owns the
    fork parent. The parent owner is the core's actual author (e.g. rmonic79
    behind MiSTer-devel/Arcade-BoogieWings_MiSTer) and feeds _core_label when a
    same-game collision needs a per-core qualifier. is_fork comes free from the
    org listing already fetched; the parent owner costs one API call per fork,
    once (NULL rows retry next run). Fail-soft: a missed lookup just leaves the
    label to fall back, never blocks the crawl."""
    for r in repos:
        con.execute("UPDATE arcade_repos SET is_fork=? WHERE repo=?",
                    (1 if r.get("fork") else 0, r["full_name"]))
    todo = [row["repo"] for row in con.execute(
        "SELECT repo FROM arcade_repos WHERE is_fork=1 AND parent_owner IS NULL")]
    for full in todo:
        try:
            data = gh_api(f"/repos/{full}")
            owner = ((data or {}).get("parent") or {}).get("owner", {}).get("login")
        except Exception as e:
            log(f"  fork-parent lookup failed for {full}: {e}")
            continue
        if owner:
            con.execute("UPDATE arcade_repos SET parent_owner=? WHERE repo=?",
                        (owner, full))
            log(f"  fork parent: {full} -> {owner}")


# MRA <rbf> core names that don't normalize to their repo's core name
# (abbreviations/spelling differences). Maps normalized <rbf> -> normalized repo
# core name. The _MiSTer-suffix case bug is handled by _repo_key, not here.
# Also consulted for the TITLE fallback: a second game in a repo named for a
# different game matches neither by rbf (none captured) nor by its own title
# (Space Demon lives in Arcade-SpaceFirebird).
ARCADE_RBF_ALIASES = {
    "taitosj": "taitosystemsj",   # Arcade-TaitoSystemSJ
    "atarisys1": "atarisystem1",  # Arcade-Atari-system1
    "atarisys2": "atarisystem2",  # Arcade-AtariSystem2
    "sdgundamps": "gundamsd",     # Arcade-GundamSD
    "ataritetris": "atetris",     # Arcade-ATetris
    "rshnatk": "rushnattack",     # Arcade-RushnAttack
    "spacedemon": "spacefirebird",  # Arcade-SpaceFirebird (shared hardware)
    "arcadesegaxboard": "segaxboard",  # MRA rbf carries the Arcade- prefix
}


def _repo_key(name):
    """Normalized join key for a repo core name, tolerant of a trailing _MiSTer
    suffix that appears as _MISTer/_Mister in some repos and slips past a
    case-sensitive strip (e.g. Arcade-Arkanoid_MISTer)."""
    k = norm_key(name)
    if k.endswith("mister"):
        k = k[: -len("mister")]
    return k


# Since this date, cmd_snapshot has stamped detection day as release_date on
# every row first seen via the diff, making that the row's real debut. Any
# backfill that derives dates from a CORE-level signal (repo first commit,
# frozen folder date) must not overwrite the per-title debut of a row first
# seen after this epoch: a new game landing on a long-established core would
# inherit the core's years-old date (how Operation Wolf, shipped 2026-07-24 on
# jtrastan, displayed 2022). Rows renamed by the snapshot keep their original
# first_seen, so retrospectively-dated old rows stay eligible for backfill.
DETECTION_EPOCH = "2026-07-16"


def join_repos_to_catalog(con):
    """Attach repo release dates to arcade catalog rows.

    Match priority: the MRA <rbf> core name (most reliable), then the title.
    Rows first seen after DETECTION_EPOCH keep their own debut (the repo's
    first commit describes the CORE, not a game added to it later); the repo
    link and last_update still attach.

    Distribution rows only: the title fallback strips parentheses, so a
    third-party row for a game a MiSTer-devel repo also implements would
    title-match the wrong project (Coin-Op's "Boogie Wings (USA, v1.7...)"
    once landed on rmonic79's Arcade-BoogieWings). jtbindb rows are joined by
    cmd_jtcores, coinop rows by join_coinop_to_catalog.
    """
    repos = con.execute("SELECT repo, core, first_commit, last_commit FROM arcade_repos").fetchall()
    by_key = {}
    for r in repos:
        key = _repo_key(r["core"].replace("Arcade-", ""))
        by_key.setdefault(key, r)  # first wins
    n = 0
    for row in con.execute(
        "SELECT source_id, path, title, rbf FROM catalog "
        "WHERE system='arcade' AND source_id='distribution_mister'"
    ).fetchall():
        r = None
        if row["rbf"]:
            rk = norm_key(row["rbf"])
            r = by_key.get(rk) or by_key.get(ARCADE_RBF_ALIASES.get(rk, ""))
        if r is None:
            tk = _repo_key(row["title"])
            r = by_key.get(tk) or by_key.get(ARCADE_RBF_ALIASES.get(tk, ""))
        if r:
            con.execute(
                "UPDATE catalog SET repo=?, last_update=?, "
                "release_date=CASE WHEN first_seen < ? OR release_date IS NULL "
                "THEN ? ELSE release_date END "
                "WHERE source_id=? AND path=?",
                (r["repo"], r["last_commit"], DETECTION_EPOCH, r["first_commit"],
                 row["source_id"], row["path"]),
            )
            n += 1
    log(f"  joined {n} arcade titles to a core repo (release dates attached)")


# Multi-game arcade cores that have NO per-core repo to date from (so the rbf
# join above can't reach them). Every title on the core debuts when the core
# does, so we pin one known public-availability date per <rbf>. Keyed by the
# normalized <rbf>. Dates are hand-verified (MiSTer forums / RetroRGB / repo).
ARCADE_CORE_FROZEN_DATES = {
    "stv":        "2025-02-14",  # Sega ST-V (Titan) — public in Saturn core Feb 2025
    "sms":        "2021-08-30",  # Sega System E arcade support added to SMS core
    "skysmasher": "2026-05-01",  # rmonic79 Arcade_SkySmasher v1.0, May 2026
    "jtngp":      "2024-06-16",  # Jotego NeoGeo Pocket core
}


def apply_frozen_arcade_core_dates(con):
    """Date repo-less multi-game arcade cores from ARCADE_CORE_FROZEN_DATES.

    Only fills rows still missing a date, keyed by the normalized <rbf>, so it
    never overrides a date a real repo/Coin-Op match already supplied.
    """
    n = 0
    for row in con.execute(
        "SELECT source_id, path, rbf FROM catalog "
        "WHERE system='arcade' AND rbf IS NOT NULL AND release_date IS NULL"
    ).fetchall():
        d = ARCADE_CORE_FROZEN_DATES.get(norm_key(row["rbf"]))
        if d:
            con.execute(
                "UPDATE catalog SET release_date=? WHERE source_id=? AND path=?",
                (d, row["source_id"], row["path"]),
            )
            n += 1
    if n:
        log(f"  pinned {n} titles on repo-less cores to a frozen debut date")


# --- command: core-repos (debut dates for console/computer/other cores) ---

# Hand-mapped overrides where the catalog core name doesn't equal the repo base
# name (repo = MiSTer-devel/<base>_MiSTer). Add entries here as misses surface.
CORE_REPO_OVERRIDES = {
    # "CatalogCoreName": "RepoBaseName",
    "GBA2P": "GBA",            # 2-player variant ships from the base core repo
    "GameGear2P": "SMS",       # Game Gear lives in the SMS core
    "Gameboy2P": "Gameboy",
    "Minimig": "Minimig-AGA",  # Amiga
    "Ti994a": "TI-99_4A",
    "RX78": "RX-78",
    "PC6001": "PC-6001",
    "PC8001": "PC-8001",
    "GameOfLife": "Life",
    "Studio-II": "StudioII",  # rbf is Studio-II, repo is StudioII_MiSTer
    "MacIIcx": "MacSE30",      # IIcx and SE/30 cores build from one source tree
    "XL1200": "Symbolics-XL1200",  # rbf is XL1200, repo is Symbolics-XL1200_MiSTer
}

# Hand-verified MiSTer debut dates for cores the repo crawl can't reach via the
# `<core>_MiSTer` convention (repos under odd names, or no repo at all). These are
# FROZEN: each is the first-commit date of the core's real repo (or, for NeoGeo
# Pocket, its public beta release), looked up once and pinned so the displayed
# date never drifts as upstream rebuilds the core. Source repo noted per line.
CORE_FROZEN_DATES = {
    "SAMCoupe":      "2017-06-13",  # MiSTer-devel/SAM-Coupe_MiSTer first commit
    "Intellivision": "2019-09-02",  # MiSTer-devel/Intv_MiSTer first commit
    "AY-3-8500":     "2020-01-04",  # MiSTer-devel/AY-3-8500-MiSTer first commit
    "EpochGalaxyII": "2020-07-28",  # MiSTer-devel/EpochGalaxy2_MiSTer first commit
    "Ondra_SPO186":  "2021-10-18",  # MiSTer-devel/OndraSPO186_MiSTer first commit
    "Homelab":       "2022-12-15",  # MiSTer-devel/Homelab-MiSTer first commit
    "NeoGeoPocket":  "2024-01-05",  # public beta release (Time Extension/RetroRGB)
    "SCV":           "2024-07-24",  # MiSTer-devel/SuperCassetteVision_MiSTer first commit
    "Atari5200":     "2017-10-08",  # ships from the Atari800 core (Atari800_MiSTer debut)

    # --- corrections: repos exist & are crawled, but the first-commit date is
    # wrong because the repo carries imported/WIP/pre-MiSTer history, was forked
    # from another core, or prunes old releases. The value below is the build-date
    # suffix of the EARLIEST surviving `<core>_YYYYMMDD.rbf` in the repo's git
    # history (immune to both imported history and release pruning), verified by
    # blobless-cloning each repo. These override the crawled date.
    "Minimig":       "2017-06-15",  # repo had pre-MiSTer Minimig history back to 2011
    "Ti994a":        "2018-05-27",  # repo recycled from ColecoVision (early commits are CV)
    "C128":          "2022-05-20",  # forked from C64_MiSTer (carried C64's 2017 history)
    "Atari7800":     "2021-04-17",  # imported history dated 2019
    "MSX1":          "2022-01-05",  # forked from MSX
    "SuperVision":   "2022-06-11",  # imported history dated 2020
    "TRS-80":        "2020-05-22",  # repo also holds the older ht1080z core (2019)
    "PSX":           "2022-05-11",  # long WIP; first public build 2022-05 (commits from 2021)
    "PC88":          "2022-01-07",  # WIP commits from 2021
    "VC4000":        "2021-09-14",  # WIP commits from early 2021
    "ChannelF":      "2021-10-26",  # WIP commits from early 2021
    "CDi":           "2025-02-14",  # WIP commits from 2024
    "VT52":          "2024-11-14",  # WIP commits from Sep 2024
    "Altair8800":    "2018-11-13",  # WIP commits from Aug 2018
    "NeoGeo":        "2019-09-07",  # first release ~7 weeks after first commit
    "Jaguar":        "2026-05-26",  # years of WIP; actually launched May 2026
    "GameAndWatch":  "2026-05-10",  # new core; repo had imported dev history from 2023
    "Tamagotchi":    "2026-05-15",  # new core; repo had imported dev history from 2023
    "MacIIcx":       "2026-10-12",  # ships from the SE/30 repo; IIcx core itself arrived Oct 2026
    "PC8001":        "2026-11-16",  # repo carries private dev history from 2026-11-03; went public 2026-11-15, in Distribution 2026-11-16
    "XL1200":        "2026-12-06",  # repo carries dev history from 2026-10-29; went public 2026-11-26, in Distribution 2026-12-06
    "P2000T":        "2026-12-03",  # repo carries dev history from 2026-11-24; went public 2026-12-02, in Distribution 2026-12-03
    "EXL100":        "2026-12-03",  # repo carries dev history from 2026-11-18; went public 2026-12-02, in Distribution 2026-12-03
    "PCAT-286":      "2026-12-19",  # repo carries dev history from 2026-09-09; MiSTer-devel repo created 2026-10-18, in Distribution 2026-12-19
    "PCFX":          "2026-12-03",  # repo carries dev history from 2025-11-22; MiSTer-devel repo created 2026-10-18, in Distribution 2026-12-03
    "COSMAC-VIP":    "2026-12-23",  # repo carries dev history from 2026-11-07; MiSTer-devel repo created 2026-12-23, in Distribution 2026-12-23
    "Laser500":      "2026-11-24",  # new core; repo (created 2026-11-24) carries the MiST core's history from 2022
}


def core_name(title):
    """Core name = the .rbf stem with the `_YYYYMMDD` build-date suffix stripped."""
    return _CORE_DATE_RE.sub("", title or "").rstrip("_ ")


SPARCSTATION = "SunSparcStation20"
SPARC_BUILD = re.compile(r"SunSparcStation20(?:_(\d+)mhz)?", re.I)
MACPPC7300 = "MacPPC7300"
MACPPC7300_BUILD = re.compile(r"MacPPC7300(_?OC)?", re.I)  # the 100 MHz file was _OC until 2026-12-20, then OC
IBMRS6K7248 = "IBMRS6K7248"
IBMRS6K7248_BUILD = re.compile(r"IBMRS6K7248(_90MHz)?", re.I)  # only the 90 MHz file shipped until 2026-12-31

# One machine shipped as several rbf builds: the site and RSS show it once,
# with a build picker. machine -> (rbf pattern, repo, build label, the core
# whose arrival was the machine's debut; later builds announce as updates).
BUILD_FAMILIES = {
    SPARCSTATION: (SPARC_BUILD, "MiSTer-devel/SunSparcStation20_MiSTer",
                   lambda m: f"{m[1]} MHz" if m[1] else "Standard", SPARCSTATION),
    MACPPC7300: (MACPPC7300_BUILD, "MiSTer-devel/MacPPC7300_MiSTer",
                 lambda m: "100 MHz" if m[1] else "70 MHz", "MacPPC7300_OC"),
    IBMRS6K7248: (IBMRS6K7248_BUILD, "MiSTer-devel/IBMRS6K7248_MiSTer",
                  lambda m: "90 MHz" if m[1] else "70 MHz", "IBMRS6K7248_90MHz"),
}


def build_family(core):
    """(machine, repo, build label) when `core` is one build of a BUILD_FAMILIES machine."""
    for machine, (pattern, repo, label, _first) in BUILD_FAMILIES.items():
        m = pattern.fullmatch(core or "")
        if m:
            return machine, repo, label(m)
    return None


def core_repo_base(title, source_id=None):
    """Repo base name for a console/computer/other core title.

    The catalog title is the .rbf stem (e.g. `C64_20260603`); strip the
    `_YYYYMMDD` build-date suffix to get the core name, which maps to the
    per-core repo `MiSTer-devel/<core>_MiSTer`.
    """
    core = core_name(title)
    if source_id == "distribution_mister" and build_family(core):
        return build_family(core)[0]
    return CORE_REPO_OVERRIDES.get(core, core)


def apply_frozen_core_dates(con):
    """Set release_date from CORE_FROZEN_DATES for cores the crawl can't reach.

    These hand-verified debut dates win for their cores regardless of any
    build-date suffix, and never change on re-export (the values are pinned in
    code), so old cores can't drift to look newly released.
    """
    n = 0
    for row in con.execute(
        "SELECT source_id, path, title FROM catalog WHERE system IN ('console','computer','other')"
    ).fetchall():
        d = CORE_FROZEN_DATES.get(core_name(row["title"]))
        if d:
            con.execute(
                "UPDATE catalog SET release_date=? WHERE source_id=? AND path=?",
                (d, row["source_id"], row["path"]),
            )
            n += 1
    if n:
        log(f"  applied {n} frozen core debut dates")


def cmd_core_repos(args):
    con = connect()
    rows = con.execute(
        "SELECT DISTINCT title,source_id FROM catalog WHERE system IN ('console','computer','other')"
    ).fetchall()
    # de-dupe by repo base name (a core can appear under multiple sources)
    bases = {}
    for r in rows:
        base = core_repo_base(r["title"], r["source_id"])
        if base:
            bases.setdefault(base, r["title"])
    bases = dict(sorted(bases.items()))
    if args.limit:
        bases = dict(list(bases.items())[: args.limit])
    log(f"crawling {len(bases)} console/computer/other core repos ...")
    org = list_org_repos()
    crawled = {
        r["repo"]: r["crawled_at"]
        for r in con.execute("SELECT repo, crawled_at FROM core_repos").fetchall()
    }
    hit = miss = skipped = 0
    for i, base in enumerate(bases, 1):
        # resolve the real repo name from the org listing (case-insensitive,
        # like GitHub's own repo lookup — some repos spell the suffix _MISTer)
        meta = org.get(f"{base}_MiSTer".lower())
        if meta is None:
            # not in the org: either it never existed (the old code burned a
            # 404 here every run) or it went private/archived-and-hidden —
            # keep any previously-crawled row, there's nothing new to fetch
            miss += 1
            continue
        # keep the constructed name as the storage key (what earlier crawls
        # wrote); GitHub's API accepts it case-insensitively either way
        full = f"{ARCADE_REPO_ORG}/{base}_MiSTer"
        prev = crawled.get(full)
        if prev and not getattr(args, "force", False) and iso_z(meta.get("pushed_at")) <= iso_z(prev):
            hit += 1
            skipped += 1
            continue
        try:
            first, last, count = repo_commit_bounds(full)
        except Exception as e:
            log(f"  [{i}/{len(bases)}] {full}: ERROR {e}")
            continue
        if not first:
            miss += 1
            continue
        hit += 1
        con.execute(
            "INSERT INTO core_repos(repo,core,html_url,first_commit,last_commit,commits,crawled_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET "
            "first_commit=excluded.first_commit, last_commit=excluded.last_commit, "
            "commits=excluded.commits, crawled_at=excluded.crawled_at",
            (full, base, f"https://github.com/{full}", first, last, count, now_iso()),
        )
        if i % 20 == 0 or i == len(bases):
            con.commit()
            log(f"  [{i}/{len(bases)}] {full}  debut={first[:10]}  updated={last[:10] if last else '?'}")
    con.commit()
    join_core_repos_to_catalog(con)
    apply_frozen_core_dates(con)
    con.commit()
    con.close()
    log(f"core repos crawl done. {hit} resolved, {miss} unresolved.")


def join_core_repos_to_catalog(con):
    """Attach per-core repo debut dates to console/computer/other catalog rows."""
    repos = con.execute("SELECT repo, core, first_commit, last_commit FROM core_repos").fetchall()
    by_base = {r["core"]: r for r in repos}
    n = 0
    for row in con.execute(
        "SELECT source_id, path, title FROM catalog WHERE system IN ('console','computer','other')"
    ).fetchall():
        r = by_base.get(core_repo_base(row["title"], row["source_id"]))
        if r:
            con.execute(
                "UPDATE catalog SET repo=?, release_date=?, last_update=? WHERE source_id=? AND path=?",
                (r["repo"], r["first_commit"], r["last_commit"], row["source_id"], row["path"]),
            )
            n += 1
    log(f"  joined {n} console/computer/other titles to a core repo (debut dates attached)")


# --- command: enrich-mra (year / manufacturer from MRA XML) ---------------

# Repos that ship the MRA XML for a given source (for year/manufacturer/rbf).
# 4th field: the folder holding the mainline MRAs (meathax nests his under a
# vendor subfolder; everyone else uses the _Arcade root).
MRA_REPOS = [
    ("theypsilon_unofficial_distribution", "theypsilon/Unofficial_Distribution_MiSTer", "main", "_Arcade"),
    ("distribution_mister", "MiSTer-devel/Distribution_MiSTer", "main", "_Arcade"),
    ("jtbindb", "jotego/jtcores_mister", "main", "_Arcade"),
    # Coin-Op keeps db.json.zip on the `db` branch but the MRAs live on
    # `develop`; parsing them fills the rbf (Core column), setname, year and
    # manufacturer for the ~57 Coin-Op rows that used to have none — the
    # blank rbf was why their Core cell fell back to the repo-name label
    # "Distribution-MiSTerFPGA".
    ("coinop", "Coin-OpCollection/Distribution-MiSTerFPGA", "develop", "_Arcade"),
    ("meathax", "meathax/meatcores", "main", "_Arcade/_Meatcores"),
    ("rmcores", "rmonic79/rmcores", "main", "_Arcade/_rmCores"),
    ("slopcore", "TheJesusFish/Slop-Core", "main", "_Arcade"),
    ("kuzecores", "kuzearcade/kuzecores", "main", "_Arcade"),
    # Read blahm1d's MRAs directly from the downloader feed, all in
    # _Arcade/_blahm1d/ since his 2026-09-25 rebuild (it seeded with a
    # subfolder per core; _db_hosted_mras flattens either layout). Matched
    # case-blind: the folder became _Blahm1d on 2026-10-09.
    ("blahm1d", None, None, "_Arcade/_blahm1d"),
    ("bazset", "bazset/MiSTer_BAZSET", "main", "_Arcade/_BAZSET"),
    # the db installs them to _Arcade/, but the repo keeps them in releases/
    ("rossops", "rossops/Arcade-SegaYBoard_MiSTer", "main", "releases"),
    # Ongo's main branch carries MRAs at the root and in nested system folders.
    ("ongo", "OngoGablogian/MiSTer_Ongo", "main", "_Arcade"),
    # main holds the core sources; the released MRAs are only on `db`
    ("tomsvr", "TomSVR-Mister/TomSVR-Arcade-Cores", "db", "_Arcade/_TomSVR"),
    # decoryah's and ppriest's MRAs live in a dozen core repos each; their
    # dbs pin every file's url, so the MRAs come from the db like blahm1d's
    # (decoryah's per-core subfolders flatten; ppriest's _alternatives too).
    ("decoryah", None, None, "_Arcade/_Decoryah"),
    ("ppriest", None, None, "_Arcade"),
    ("gm0rk", "Gm0rk/Gm0rkCores", "main", "_Arcade/_Gm0rkCores"),
    # the db is built from main, where the MRAs (and the rbfs) are committed
    ("jlrh", "jlrh/jlrh-misterfpga-db", "main", "_Arcade"),
    # per-file urls into five core repos' releases/, like ppriest's
    ("shmupfan", None, None, "_Arcade"),
    ("asturur", "asturur/Mister-cores", "main", "_Arcade"),
    # per-file urls into ~35 core repos' releases/; paths read in the
    # _Arcade/ shape (SOURCE_PATH_MAPS), alternatives included
    ("rodimus", None, None, "_Arcade"),
    ("smojefpga", "smojeFPGA/MiSTer_smojeFPGA", "main", "_Arcade"),
]


def _db_hosted_mras(source_id, mradir):
    """Download the MRAs a db serves under mradir by its own per-file urls,
    for a source with no single git repo behind it; returns the local dir holding
    them flat under mradir (the enrich loop globs one level, and keys MRAs
    by file name). Files are kept by hash, so a warm cache refetches only
    what changed and a dropped MRA leaves the folder."""
    source = next(s for s in SOURCES if s["id"] == source_id)
    d = _load_db(source)
    outdir = DATA / "repos" / source_id / mradir
    outdir.mkdir(parents=True, exist_ok=True)
    want, urls = {}, {}
    for path, meta in d.get("files", {}).items():
        # case-blind: blahm1d renamed _blahm1d to _Blahm1d on 2026-10-09
        if not (path.lower().startswith(mradir.lower() + "/") and path.lower().endswith(".mra")):
            continue
        name = path.rsplit("/", 1)[-1]
        if name in want:
            log(f"  {source_id}: two MRAs named {name}; keeping {want[name][0]}")
            continue
        want[name] = (path, meta)
    for old in outdir.glob("*.mra"):
        if old.name not in want:
            old.unlink()
    fetch = []
    for name, (path, meta) in want.items():
        dest = outdir / name
        urls[name] = meta.get("url") or ""
        if dest.exists() and hashlib.md5(dest.read_bytes()).hexdigest() == meta.get("hash"):
            continue
        if not urls[name]:
            log(f"  {source_id}: {path} has no url in the db; skipped")
            continue
        fetch.append((dest, urls[name]))
    # CI starts with an empty folder every run, and RodimusFVC's db alone
    # serves ~1,600 MRAs (alternatives included): fetch in parallel
    with ThreadPoolExecutor(max_workers=8) as pool:
        for dest, raw in zip((f[0] for f in fetch), pool.map(lambda f: http_get(f[1]), fetch)):
            dest.write_bytes(raw)
    log(f"  {source_id}: {len(want)} MRAs from the db ({len(fetch)} downloaded)")
    return DATA / "repos" / source_id, urls


def _sparse_arcade_clone(full_name, branch, mradir="_Arcade", sparse_paths=None):
    """Blobless sparse clone of a repo's MRA folder; returns the local dir."""
    name = full_name.split("/")[-1]
    repodir = DATA / "repos" / name
    if not (repodir / ".git").exists():
        repodir.parent.mkdir(parents=True, exist_ok=True)
        scope = f"{mradir}/*.mra" if sparse_paths is None else f"{len(sparse_paths)} db MRAs"
        log(f"cloning {full_name} (blobless, sparse {scope}) ...")
        subprocess.check_call([
            "git", "clone", "--filter=blob:none", "--no-checkout", "--depth", "1",
            "--single-branch", "-b", branch,
            f"https://github.com/{full_name}", str(repodir),
        ])
        # Non-cone pattern: only top-level MRAs. Skips nested dirs like
        # _Arcade/_alternatives/_M.I.A./ whose trailing-dot names are illegal on NTFS.
        if sparse_paths is None:
            patterns = [f"/{mradir}/*.mra"]
        else:
            patterns = _sparse_checkout_patterns(sparse_paths)
        subprocess.run(["git", "-C", str(repodir), "sparse-checkout", "set", "--no-cone", "--stdin"],
                       input="\n".join(patterns) + "\n", text=True, check=True)
        # protectNTFS=false lets checkout proceed past NTFS-illegal paths in
        # excluded subdirs (e.g. _alternatives/_M.I.A./); sparse skips writing them.
        subprocess.check_call(["git", "-C", str(repodir), "-c", "core.protectNTFS=false", "checkout"])
    else:
        # Refresh a cached clone. Distribution force-pushes (rewrites history),
        # so --ff-only aborts and would silently leave a stale checkout missing
        # newly-added MRAs. On failure, wipe and re-clone so enrichment always
        # sees the current MRAs. (On CI the dir never exists, so this is only for
        # a warm cache, e.g. local runs.)
        pull = subprocess.run(["git", "-C", str(repodir), "pull", "--ff-only"])
        if pull.returncode != 0:
            log(f"  {full_name}: ff-only pull failed (force-push?); re-cloning fresh")
            _rmtree_force(repodir)
            return _sparse_arcade_clone(full_name, branch, mradir, sparse_paths)
        if sparse_paths is not None:
            patterns = _sparse_checkout_patterns(sparse_paths)
            subprocess.run(["git", "-C", str(repodir), "sparse-checkout", "set", "--no-cone", "--stdin"],
                           input="\n".join(patterns) + "\n", text=True, check=True)
    return repodir


def _sparse_checkout_patterns(paths):
    """Make exact sparse-checkout patterns, quoting glob characters in names."""
    return ["/" + re.sub(r"([\\*?\[\]])", r"\\\1", p.replace("\\", "/").lstrip("/"))
            for p in paths]


# Git-cloned sources whose MRAs sit in subfolders of their MRA folder. The
# others clone and read one level only (Distribution's nested
# _alternatives/_M.I.A./ is illegal on NTFS); these check out exactly the MRAs
# their db ships, read every level, and join by full path, since Slop Cores
# ships "Sorcer Striker.mra" both in _Slop Cores/ and in its _alternatives/.
# A one-level read leaves the rows with no core (UNREAD MRA in the log):
# bazset's _CVS/ games (2026-10-31), Slop Cores' move into _Slop Cores/ (2026-10-27).
NESTED_MRA_SOURCES = {"ongo", "bazset", "slopcore", "gm0rk", "meathax"}


def _mra_metadata_key(source_id, repo_path):
    path = repo_path.replace("\\", "/")
    return path if source_id in NESTED_MRA_SOURCES else Path(path).name


def _mra_catalog_key(source_id, catalog_path):
    path = catalog_path.replace("\\", "/")
    return path if source_id in NESTED_MRA_SOURCES else Path(path).name


def _mra_specs_key(source_id, repo_path, mradir):
    path = repo_path.replace("\\", "/")
    return path if source_id in NESTED_MRA_SOURCES else f"{mradir}/{Path(path).name}"


def _db_mra_paths(source_id):
    """A source's current MRA paths from its db, within its tracked scope."""
    source = next(s for s in SOURCES if s["id"] == source_id)
    d = _load_db(source)
    return sorted(p for p in d.get("files", {})
                  if p.lower().endswith(".mra") and tracked_path(source_id, p))


# MAME BIOS sets an MRA may name as its <setname> while the game's own set
# rides in the ROM zip list instead: ppriest's PlayChoice-10 MRAs switched to
# <setname>playch10</setname> with zip="pc_bfght.zip|playch10.zip" (Ongo still
# carries the older per-game setnames). Every such row would share one
# setname, so screenshots, genres and same-game matching would all collapse.
BIOS_SETNAMES = {"playch10"}


def _game_setname(setname, zips):
    """The game's MAME set for an MRA: its <setname>, unless that is a BIOS
    (BIOS_SETNAMES) and its ROM zips name exactly one other set, then that
    set. Several (ppriest's "PlayChoice-10 (three channels)" loads three
    games) means the MRA really is the BIOS, so it keeps the BIOS set."""
    if not setname or setname.lower() not in BIOS_SETNAMES:
        return setname
    games = {stem for z in zips for stem in
             (re.sub(r"\.zip$", "", n.strip(), flags=re.I) for n in z.split("|"))
             if stem and stem.lower() not in BIOS_SETNAMES}
    return games.pop() if len(games) == 1 else setname


def _rmtree_force(path):
    """rmtree that survives Windows' read-only .git pack files: on a permission
    error, clear the read-only bit and retry so the delete actually completes
    (a plain rmtree leaves a half-removed dir that breaks the next clone)."""
    def on_error(func, p, exc_info):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=on_error)


def cmd_enrich_mra(args):
    """Parse MRA XML from each source's repo to add year/manufacturer/rbf.

    Done per-source so identically-named MRAs in different sources (e.g. a
    MiSTer-devel '1942' vs a Jotego '1942') don't clobber each other's rbf.
    """
    import xml.etree.ElementTree as ET

    con = connect()
    grand = 0
    mra_specs = local_mra_specs()
    selected_source = getattr(args, "source", None)
    for source_id, full_name, branch, mradir in MRA_REPOS:
        if selected_source and source_id != selected_source:
            continue
        if full_name is None:
            # a one-person host: an outage skips this source for the run
            # (its rows keep the last enrichment) instead of failing CI
            try:
                repodir, mra_urls = _db_hosted_mras(source_id, mradir)
            except Exception as e:
                log(f"  {source_id}: MRA download failed ({e}); rows keep their last enrichment")
                continue
        else:
            sparse_paths = _db_mra_paths(source_id) if source_id in NESTED_MRA_SOURCES else None
            repodir, mra_urls = _sparse_arcade_clone(
                full_name, branch, mradir, sparse_paths=sparse_paths), {}
        meta = {}
        source_specs = {}
        mra_folder = repodir / mradir
        mras = (mra_folder.rglob("*.mra") if source_id in NESTED_MRA_SOURCES
                else mra_folder.glob("*.mra"))
        for mra in mras:
            relpath = mra.relative_to(repodir).as_posix()
            key = _mra_metadata_key(source_id, relpath)
            spec_key = _mra_specs_key(source_id, relpath, mradir)
            spec = parse_mra_specs(mra.read_text(encoding="utf-8", errors="ignore"),
                mra_urls.get(mra.name) or
                f"https://github.com/{full_name}/blob/{branch}/" +
                urllib.parse.quote(relpath, safe="/"))
            if spec:
                source_specs[spec_key] = spec
            try:
                root = ET.parse(mra).getroot()
                def gx(tag):
                    el = root.find(tag)
                    return el.text.strip() if el is not None and el.text else None
                zips = [el.get("zip") for el in root.iter("rom") if el.get("zip")]
                meta[key] = {"year": gx("year"), "manufacturer": gx("manufacturer"),
                                  "rbf": gx("rbf"), "setname": _game_setname(gx("setname"), zips)}
            except Exception:
                # Some upstream MRAs are not well-formed XML (e.g. "--" inside a
                # comment, which is illegal). Skipping left setname NULL forever
                # (Ocean to Ocean, 2026-08), so fall back to flat-tag regexes.
                try:
                    txt = mra.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                def gr(tag):
                    m = re.search(r"<%s>\s*([^<]+?)\s*</%s>" % (tag, tag), txt)
                    return m.group(1) if m else None
                zips = re.findall(r'<rom\b[^>]*\bzip="([^"]+)"', txt)
                meta[key] = {"year": gr("year"), "manufacturer": gr("manufacturer"),
                                  "rbf": gr("rbf"), "setname": _game_setname(gr("setname"), zips)}
        n = 0
        for row in con.execute(
            "SELECT path FROM catalog WHERE system='arcade' AND source_id=?", (source_id,)
        ).fetchall():
            m = meta.get(_mra_catalog_key(source_id, row["path"]))
            if m:
                con.execute(
                    "UPDATE catalog SET year=?, manufacturer=?, rbf=?, setname=? WHERE source_id=? AND path=?",
                    (m["year"], m["manufacturer"], m["rbf"], m["setname"], source_id, row["path"]),
                )
                n += 1
        log(f"  {source_id}: enriched {n} titles from {len(meta)} MRAs")
        # A row with no rbf shows no core and never folds into a core batch on
        # the site. Alternatives drop at export and a delisted source is hidden.
        unread = [r["path"] for r in con.execute(
            "SELECT path FROM catalog WHERE system='arcade' AND source_id=? "
            "AND (rbf IS NULL OR rbf='') AND lower(path) LIKE '%.mra' "
            # a title the source has since dropped has no MRA left to read
            "AND COALESCE(last_seen, '') >= COALESCE("
            "(SELECT MAX(last_seen) FROM catalog WHERE source_id=?), '') "
            "ORDER BY path",
            (source_id, source_id)) if not _alternative_path(r["path"])]
        if unread and source_id not in DELISTED_SOURCES:
            log(f"  UNREAD MRA: {source_id}: {len(unread)} rows got no core from an MRA "
                f"(e.g. {unread[0]}) - MRAs in a subfolder? see NESTED_MRA_SOURCES")
        grand += n
        mra_specs[source_id] = source_specs
        # Persist completed sources independently if a later clone fails.
        CACHEDIR.mkdir(parents=True, exist_ok=True)
        MRA_SPECS_JSON.write_text(json.dumps(mra_specs, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")), encoding="utf-8")
    con.commit()
    con.close()
    log(f"enrich-mra done: {grand} arcade titles enriched.")


# --- command: jtcores (Jotego release dates from monorepo folders) --------

JT_REPO = "jotego/jtcores"


def jt_public_cores():
    """Read jtbindb and return folder names (jt<name>.rbf -> <name>)."""
    raw = http_get(SOURCES[1]["db_url"])  # jtbindb
    z = zipfile.ZipFile(BytesIO(raw))
    d = json.loads(z.read(z.namelist()[0]))
    cores = {}
    for path in d.get("files", {}):
        name = Path(path).name.lower()
        if name.startswith("jt") and name.endswith(".rbf"):
            rbf = name[:-4]            # jtcps1
            folder = rbf[2:]          # cps1
            cores[folder] = rbf
    return cores


def cmd_jtcores(args):
    con = connect()
    cores = jt_public_cores()
    log(f"jtcores: {len(cores)} public cores to date from {JT_REPO}/cores/*")
    items = sorted(cores.items())
    if args.limit:
        items = items[: args.limit]
    # incremental: one pushed_at check on the monorepo gates the whole folder
    # crawl — no push since the last crawl means no folder's bounds moved. A
    # core newly graduated to public (jtbindb change, not a jtcores push) can
    # still appear without a push, so never-crawled folders are always fetched.
    last_crawl = con.execute("SELECT MAX(crawled_at) FROM jt_cores").fetchone()[0]
    if last_crawl and not getattr(args, "force", False):
        meta = gh_api(f"/repos/{JT_REPO}")
        if iso_z(meta.get("pushed_at")) <= iso_z(last_crawl):
            known = {r["folder"] for r in con.execute("SELECT folder FROM jt_cores").fetchall()}
            skipped = sum(1 for f, _ in items if f in known)
            items = [(f, r) for f, r in items if f not in known]
            log(f"  {JT_REPO} unchanged since last crawl — skipping {skipped} known folders")
    for i, (folder, rbf) in enumerate(items, 1):
        try:
            first, last, count = repo_commit_bounds(JT_REPO, path=f"cores/{folder}")
        except Exception as e:
            log(f"  [{i}/{len(items)}] {folder}: ERROR {e}")
            continue
        if count == 0:
            continue
        con.execute(
            "INSERT INTO jt_cores(folder,rbf,first_commit,last_commit,commits,crawled_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(folder) DO UPDATE SET "
            "first_commit=excluded.first_commit, last_commit=excluded.last_commit, "
            "commits=excluded.commits, crawled_at=excluded.crawled_at",
            (folder, rbf, first, last, count, now_iso()),
        )
        if i % 20 == 0 or i == len(items):
            con.commit()
            log(f"  [{i}/{len(items)}] {rbf}  debut={first[:10] if first else '?'}  updated={last[:10] if last else '?'}")
    con.commit()
    join_jt_to_catalog(con)
    apply_jt_frozen_dates(con)
    con.commit()
    con.close()
    log("jtcores crawl done.")


def join_jt_to_catalog(con):
    """Attach Jotego dates to arcade catalog rows whose rbf is jt<folder>.

    Undated rows get repo + debut + last_update. Rows already dated BY A
    PREVIOUS JT JOIN (repo points at the monorepo) get only last_update
    refreshed — debuts stay frozen while the "latest update" signal tracks the
    daily crawl. Rows dated by another source keep that source's dates."""
    jt = {r["folder"]: r for r in con.execute("SELECT * FROM jt_cores").fetchall()}
    n = m = 0
    for row in con.execute(
        "SELECT source_id, path, rbf, release_date, last_update, repo FROM catalog "
        "WHERE system='arcade' AND rbf IS NOT NULL"
    ).fetchall():
        rbf = row["rbf"].lower()
        folder = rbf[2:] if rbf.startswith("jt") else rbf
        r = jt.get(folder)
        if not r:
            continue
        if row["release_date"] is None:
            debut = JT_CORE_FROZEN_DATES.get(folder, r["first_commit"])
            con.execute(
                "UPDATE catalog SET repo=?, release_date=?, last_update=? WHERE source_id=? AND path=?",
                (JT_REPO + f" (cores/{folder})", debut, r["last_commit"],
                 row["source_id"], row["path"]),
            )
            n += 1
        elif (row["source_id"] == "jtbindb" and rbf == (r["rbf"] or "").lower()
              and (row["repo"] or "").lower().startswith("mister-devel/")):
            # An old title match can point a dated Jotego row at another port.
            # Keep its per-game debut; only the maintainer's current folder dates activity.
            if row["last_update"]:
                # The displayed date came from the other port. Correct that baseline
                # without marking the repair as a newly shipped build.
                con.execute(
                    "UPDATE row_batches SET updated=?, stamped_at=MAX(stamped_at, ?) "
                    "WHERE updated=? AND k IN "
                    "(SELECT k FROM row_keys WHERE source_id=? AND path=?)",
                    (r["last_commit"][:10], r["last_commit"], row["last_update"][:10],
                     row["source_id"], row["path"]))
            con.execute(
                "UPDATE catalog SET repo=?, last_update=? WHERE source_id=? AND path=?",
                (JT_REPO + f" (cores/{folder})", r["last_commit"], row["source_id"], row["path"]))
            m += 1
        elif (row["repo"] or "").startswith(JT_REPO):
            con.execute(
                "UPDATE catalog SET last_update=? WHERE source_id=? AND path=?",
                (r["last_commit"], row["source_id"], row["path"]),
            )
            m += 1
    log(f"  joined {n} Jotego arcade titles to release dates; refreshed last_update on {m}")


# The jtcores monorepo dates a core by the first commit that touched its
# cores/<folder>/ path — but Jotego MERGED dozens of long-standing standalone
# cores into that folder layout in a big Feb-2023 reorg (and the GitHub commits
# API doesn't follow the rename), so every pre-existing core inherited a bogus
# 2023-02-04/05/12/15 "debut". The monorepo did NOT preserve those cores' own
# history on merge, so the real dates come from the surviving archived standalone
# repos (created_at) or Jotego's documented public-release announcements. The
# folder date is wrong in BOTH directions: too-new for old cores merged in, and
# too-OLD for cps3 (its dev folder predates the actual 2026 release by 3 years).
# Each entry below is frozen to the core's real first MiSTer appearance; basis +
# confidence noted per line. Folders deliberately left at their ~Feb-2023 monorepo
# date because that IS ~their real debut: s18, outrun, shanon (Sega, ~2023 dev),
# karnov/contra/castle (public early Feb 2023), bubl (Taito, ~2023).
JT_CORE_FROZEN_DATES = {
    # Capcom CPS
    "cps1":  "2020-01-12",  # jtcps repo created_at (CPS1 origin); HIGH
    "cps15": "2020-01-12",  # CPS1.5 = same CPS1 hardware/core; HIGH
    "cps2":  "2021-01-29",  # CPS2 public beta ("CPS2 is here!", RetroRGB); HIGH
    "cps3":  "2026-06-10",  # JTCPS3 first release (SF III / Red Earth), Jun 2026; HIGH
    # Sega System 16
    "s16":   "2022-01-17",  # jts16 repo created_at (public Mar 2022); HIGH
    "s16b":  "2022-01-17",  # System 16B = same jts16 core; HIGH
    # Konami pre-/System-1 wave — jtkicker repo (2021-11-13) = dev origin of the
    # wave; individual games went public across 2022. Anchored to the earliest
    # (anti-inflation). MEDIUM for the non-kicker members.
    "kicker": "2021-11-13", "track": "2021-11-13", "mikie": "2021-11-13",
    "roc":    "2021-11-13", "sbaskt": "2021-11-13", "pinpon": "2021-11-13",
    "yiear":  "2021-11-13", "labrun": "2021-11-13", "roadf":  "2021-11-13",
    "comsc":  "2021-11-13", "flane":  "2021-11-13", "mx5k":   "2021-11-13",
    # Data East DEC0 — public April 2022 batch (Robocop/Bad Dudes/Heavy Barrel/
    # Midnight Resistance/Sly Spy/Hippodrome). HIGH (batch), MEDIUM per-title.
    "cop":    "2022-04-08", "ninja": "2022-04-08",
    "midres": "2022-04-08", "slyspy": "2022-04-08",
    # Technos — public Dec 2 2022 batch. HIGH for dd/dd2/kunio, MEDIUM kchamp.
    "dd":   "2022-12-02", "dd2": "2022-12-02",
    "kunio": "2022-12-02", "kchamp": "2022-12-02",
    # Singles
    "rastan": "2022-04-01",  # Taito Rastan, beta Apr 2022; MEDIUM
    "vigil":  "2022-07-01",  # Irem Vigilante, public Jul 2022; HIGH
    "pang":   "2022-08-05",  # Mitchell Pang!, public Aug 5 2022; HIGH
    "kiwi":   "2022-11-12",  # Taito New Zealand Story, beta Nov 12 2022; HIGH
    # Folders opened long before the core first shipped (the cps3 pattern):
    # dated by the first jotego/jtbin commit of mister/jt<folder>.rbf, beta
    # ships included (jtbin carries the betas, e.g. X-Men's MRA needs
    # jtbeta.zip). jtbin's history starts at its 2024-05-17 squash (ce875275);
    # xmen and twin16 are absent from that snapshot and from every later tree
    # until these dates. Checked 2026-10-01; HIGH.
    "xmen":    "2024-10-11",  # Konami X-Men (folder 2023-07-03)
    "twin16":  "2024-12-31",  # Devil World; Vulcan Venture 2025-01-17 (folder 2023-08-27)
    "flstory": "2024-12-14",  # The FairyLand Story family (folder 2024-05-18)
    "rungun":  "2025-11-07",  # Run and Gun (folder 2025-07-18)
}


def apply_jt_frozen_dates(con):
    """Override the bogus Feb-2023 jtcores-monorepo-migration dates with each
    Jotego core's real debut from JT_CORE_FROZEN_DATES. Unlike the other frozen
    helpers this REPLACES the existing value (the migration date is wrong, not
    merely missing), keyed by the monorepo folder (rbf = jt<folder>).

    Rows first seen after DETECTION_EPOCH are excluded: their detection day IS
    their real debut, and a new game shipping on a long-established core must
    not inherit that core's date (Operation Wolf landed on jtrastan 2026-07-24
    and was dragged back to the folder's 2022 debut this way)."""
    n = 0
    for folder, debut in JT_CORE_FROZEN_DATES.items():
        cur = con.execute(
            "UPDATE catalog SET release_date=? WHERE system='arcade' AND lower(rbf)=? "
            "AND first_seen < ?",
            (debut, "jt" + folder, DETECTION_EPOCH),
        )
        n += cur.rowcount
    if n:
        log(f"  corrected {n} Jotego arcade titles off the Feb-2023 migration date")


# Patreon-beta MRAs already in beta when the site started listing them
# (2026-07-16). The catalog stamps detection day as release_date for rows first
# seen via the diff — right for future betas, but these predate the feature, so
# their true beta-ship dates are pinned here: the first commit touching
# mra/<name>.mra in jotego/jtbin (the bin repo with real history;
# jtcores_mister's is force-squashed). Harvested 2026-07-16 via the commits API
# Link-rel=last trick; the API's path filter doesn't follow renames, so a
# renamed MRA could be older than shown (acceptable: never newer). Keyed by
# catalog path so the pin survives graduation (row and path persist; only the
# tag comes off). Future betas need no entry — detection day IS their debut.
JT_BETA_FROZEN_DATES = {
    # Jotego's first 1942 MiSTer beta, 2019-02-07 UTC (Patreon post 24512580).
    "_Arcade/1942 (Revision B).mra": "2019-02-07",
    "_Arcade/Caliber 50 (Ver. 1.01).mra": "2026-03-13",
    "_Arcade/Double Dribble.mra": "2026-07-05",
    "_Arcade/Golfing Greats (World, version L).mra": "2025-09-12",
    "_Arcade/Gradius III (World, version R).mra": "2026-05-16",
    "_Arcade/JoJo's Venture (Asia 990128, NO CD).mra": "2026-06-21",
    "_Arcade/Lightning Fighters (World).mra": "2025-06-27",
    # Not pre-feature: this one's detection-day debut (its real jtbin ship
    # date) was clobbered by apply_jt_frozen_dates' folder stamp (jtrastan ->
    # 2022-04-01) before that helper learned to skip post-epoch rows; the pin
    # heals the stored value.
    "_Arcade/Operation Wolf (World, rev 2, set 1).mra": "2026-07-24",
    "_Arcade/Premier Soccer (ver EAB).mra": "2026-01-02",
    "_Arcade/Red Earth (Asia 961121, NO CD).mra": "2026-06-12",
    "_Arcade/Street Fighter III 2nd Impact Giant Attack (Asia 970930, NO CD).mra": "2026-06-28",
    "_Arcade/Street Fighter III New Generation (Asia 970204, NO CD, BIOS set 1).mra": "2026-06-12",
    "_Arcade/Sunset Riders (4 Players ver EAC).mra": "2024-07-27",
    "_Arcade/Teenage Mutant Ninja Turtles Turtles in Time (4 Players ver UAA).mra": "2026-03-13",
}


def apply_jt_beta_frozen_dates(con):
    """Pin the pre-feature beta rows' debut to their real beta-ship date.
    Must run AFTER apply_jt_frozen_dates: that helper stamps every row of a
    listed folder unconditionally (the cps3 entry would drag the CPS3 betas
    to the folder's 2026-06-10 date), and this per-title pin wins."""
    n = 0
    for path, debut in JT_BETA_FROZEN_DATES.items():
        cur = con.execute(
            "UPDATE catalog SET release_date=? WHERE source_id='jtbindb' AND path=?",
            (debut, path),
        )
        n += cur.rowcount
    if n:
        log(f"  pinned {n} Patreon-beta debut dates (jtbin first-commit)")


# --- command: coinop (Coin-Op release dates from commit messages) ---------

COINOP_REPO = "Coin-OpCollection/Distribution-MiSTerFPGA"
# Coin-Op commit subjects look like "<Title> Release|Update|Beta|Alpha YYYYMMDD".
# Beta/Alpha are often a game's first public appearance, so they count as debuts;
# we keep the EARLIEST date per title. Some commits bundle several games
# ("Hachoo!, E.D.F, In Your Face Beta ...") so the title part is split.
COINOP_RE = re.compile(r"^(.+?)\s+(?:Release|Update|Beta|Alpha)\s+(\d{8})", re.IGNORECASE)
COINOP_SPLIT = re.compile(r"\s*(?:,|/|&|\band\b)\s*", re.IGNORECASE)


def cmd_coinop(args):
    con = connect()
    log(f"coinop: scanning {COINOP_REPO}@develop commit messages ...")
    page = 1
    found = {}
    while True:
        data, hdrs = gh_api(
            f"/repos/{COINOP_REPO}/commits?sha=develop&per_page=100&page={page}", want_headers=True
        )
        if not data:
            break
        for c in data:
            msg = c["commit"]["message"].splitlines()[0]
            m = COINOP_RE.match(msg)
            if m:
                ymd = m.group(2)
                cdate = c["commit"]["committer"]["date"]
                try:
                    dt.datetime.strptime(ymd, "%Y%m%d")
                    rel_date = f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}"
                except ValueError:
                    # Subject has malformed date digits (e.g. "Diet Go Go
                    # Release 202060801", 9 digits, which sliced to the
                    # impossible 2020-60-80). The commit day is the shipping
                    # day, so use it instead.
                    rel_date = cdate[:10]
                    log(f"  bad date {ymd!r} in {msg!r}; using commit day {rel_date}")
                for raw in COINOP_SPLIT.split(m.group(1).strip()):
                    title = raw.strip(" !")
                    key = norm_key(title)
                    if len(key) < 4:
                        continue
                    # keep the EARLIEST date per title (a game's MiSTer debut)
                    if key not in found or rel_date < found[key][0]:
                        found[key] = (rel_date, cdate, title)
        if 'rel="next"' not in hdrs.get("Link", ""):
            break
        page += 1
    for key, (rel_date, cdate, title) in found.items():
        con.execute(
            "INSERT INTO coinop_releases(title,release_date,commit_date) VALUES(?,?,?) "
            "ON CONFLICT(title) DO UPDATE SET release_date=excluded.release_date, commit_date=excluded.commit_date",
            (title, rel_date, cdate),
        )
    log(f"  parsed {len(found)} dated Coin-Op releases")
    join_coinop_to_catalog(con)
    con.commit()
    con.close()
    log("coinop backfill done.")


# Debut dates for Coin-Op games that the commit-message parser can't reach
# (added in dateless bulk commits or under a system name). Derived objectively
# from each MRA's first-add commit in the Coin-Op repo git history (blobless
# clone + `git log --diff-filter=A`), which is the game's debut in the
# distribution; the ~2022-09-22 cluster is the repo's initial import seed (the
# armedf/terracresta cores were already built by then, so those games were
# genuinely playable). Frozen here so they never drift. Keyed by game name.
COINOP_FROZEN_DATES = {
    'Armed F': '2022-09-22',
    'Armed Police Batrider': '2025-03-31',
    'Battle Bakraid - Unlimited Version': '2025-03-31',
    'Battle Garegga': '2023-09-10',
    'Chouji Meikyuu Legion': '2022-09-22',
    'Crazy Climber 2': '2022-09-22',
    "Demon's World - Horror Story": '2023-06-10',
    'Gang Wars': '2022-11-16',
    'Hellfire': '2023-05-22',
    'Hishou Zame': '2025-12-14',
    'Iga Ninjyutsuden': '2023-09-23',
    'Ikari III - The Rescue': '2022-10-19',
    'Kid no Hore Hore Daisakusen': '2022-09-22',
    'Kozure Ookami': '2022-09-22',
    'Kyukyoku Tiger': '2025-12-14',
    'Mahou Daisakusen': '2025-03-31',
    'Out Zone': '2022-09-22',
    'P.O.W. - Prisoners of War': '2022-09-28',
    'Paddle Mania': '2023-03-30',
    'Pipi & Bibis - Whoopee!!': '2022-12-25',
    'Prehistoric Isle in 1930': '2022-09-25',
    'Rally Bike - Dash Yarou': '2023-06-02',
    'Rod-Land': '2023-05-13',
    'SAR - Search And Rescue': '2022-09-28',
    'Same! Same! Same!': '2023-05-26',
    'Sei Senshi Amatelass': '2022-09-22',
    'Shippu Mahou Daisakusen': '2025-03-31',
    'Sky Adventure': '2022-11-16',
    'Sky Soldiers': '2022-12-23',
    'Soldam': '2023-05-19',
    'Street Smart': '2022-09-28',
    'Tatakae! Big Fighter': '2022-09-22',
    'Teenage Mutant Ninja Turtles - Turtles in Time': '2025-04-17',
    'Terra Cresta': '2022-09-22',
    'Terra Force': '2022-09-22',
    'The Lord of King': '2023-07-01',
    'The Next Space': '2023-03-30',
    'Time Soldiers': '2022-12-23',
    'Truxton - Tatsujin': '2022-09-22',
    'Truxton II - Tatsujin Oh': '2022-09-22',
    'Vimana': '2023-05-26',
    'Zero Wing': '2023-05-22',
}
_COINOP_FROZEN_NORM = {norm_key(k): v for k, v in COINOP_FROZEN_DATES.items()}


def join_coinop_to_catalog(con):
    """Attach Coin-Op release dates to coinop catalog titles by normalized prefix."""
    # Every coinop row links Coin-Op's own distribution repo (their cores have
    # no per-core public repos); the date joins below only refine dates.
    con.execute("UPDATE catalog SET repo=? WHERE source_id='coinop'", (COINOP_REPO,))
    rels = con.execute("SELECT title, release_date, commit_date FROM coinop_releases").fetchall()
    # index by normalized key; release titles are the short/canonical form.
    # Sort keys longest-first so the most specific release name wins (e.g.
    # "snowbros2" is preferred over "snowbros" for "Snow Bros. 2 ...").
    by_key = {norm_key(r["title"]): r for r in rels}
    keys = sorted(by_key, key=len, reverse=True)
    n = 0
    for row in con.execute(
        "SELECT source_id, path, title FROM catalog WHERE source_id='coinop'"
    ).fetchall():
        ck = norm_key(row["title"])
        match = None
        for rk in keys:
            # catalog title carries region/version suffixes the release name lacks,
            # so match if either is a prefix of the other (min length guards noise).
            if ck == rk or ck.startswith(rk) or (rk.startswith(ck) and len(ck) >= 5):
                match = by_key[rk]
                break
        if match:
            con.execute(
                "UPDATE catalog SET repo=?, release_date=?, last_update=? WHERE source_id=? AND path=?",
                (COINOP_REPO, match["release_date"], match["commit_date"],
                 row["source_id"], row["path"]),
            )
            n += 1
        elif _COINOP_FROZEN_NORM.get(ck):
            con.execute(
                "UPDATE catalog SET repo=?, release_date=? WHERE source_id=? AND path=?",
                (COINOP_REPO, _COINOP_FROZEN_NORM[ck], row["source_id"], row["path"]),
            )
            n += 1
    log(f"  joined {n} Coin-Op titles to release dates")


# --- opt-in third-party dbs: repo links + frozen debut dates ---------------
# MeatCores and rmCores are standard downloader dbs with no MiSTer-devel repo
# behind their rows, so join_repos_to_catalog can't link or date them. Each
# gets: its distribution repo, an optional per-core repo map (lowercased MRA
# rbf -> repo), and frozen import debuts for the rows that were seeded after
# their games had already shipped (see MEATHAX_FROZEN_DATES for the recipe).

MEATHAX_REPO = "meathax/meatcores"
class _SharedSourceRepo(dict):
    """A core -> repo map whose misses resolve to one shared source repo."""

    def __init__(self, shared, exceptions):
        super().__init__(exceptions)
        self.shared = shared

    def get(self, key, default=None):
        return super().get(key, self.shared)


# Meathax publishes every core's source in one repo, a folder per core
# (meathax/meatsauce/cores); the per-core repos linked here until 2026-10
# (s32, s24, SVV, narc, mrdo, Bucky) are gone. Keyed by lowercased MRA rbf;
# only a core whose source lives elsewhere needs an entry.
MEATHAX_CORE_REPOS = _SharedSourceRepo("meathax/meatsauce", {
    "arcade-battletoads": "meathax/BattletoadsMain",
})

# Debut dates for the meatcores initial import (2026-08-26 seed): the source
# was added to misterzine after these games shipped, so their seed rows carry
# no detection-day date. Derived objectively from each mainline MRA's
# first-add commit in meathax/meatcores@main (git log --follow --diff-filter=A,
# normalized to UTC dates; mined 2026-08-26) — the day update_all could first
# deliver the game. Frozen here so they never drift; titles added after this
# import need no entry (their detection-day stamp IS the debut).
MEATHAX_FROZEN_DATES = {
    "American Soccer.mra": "2026-08-07",
    "Do! Run Run.mra": "2026-08-07",
    "Dyna Gear.mra": "2026-08-07",
    "Farmers Rebellion.mra": "2026-08-07",
    "Golden Axe The Revenge of Death Adder.mra": "2026-08-07",
    "Holosseum.mra": "2026-08-07",
    "Ikki.mra": "2026-08-07",
    "Indoor Soccer.mra": "2026-08-07",
    "Jumping Jack.mra": "2026-08-07",
    "Kick Rider.mra": "2026-08-07",
    "Mr. Do! vs. Unicorns.mra": "2026-08-07",
    "Mr. Do's Castle.mra": "2026-08-07",
    "Mr. Do's Wild Ride.mra": "2026-08-07",
    "NARC.mra": "2026-08-07",
    "Spider-Man The Videogame.mra": "2026-08-07",
    "Super Pierrot.mra": "2026-08-07",
    "Yellow Cab.mra": "2026-08-07",
    "Bonanza Bros.mra": "2026-08-09",
    "Crack Down.mra": "2026-08-09",
    "Bucky O'Hare.mra": "2026-08-12",
    "Arabian Fight.mra": "2026-08-15",
    "Dark Edge.mra": "2026-08-15",
    "Alien3 The Gun.mra": "2026-08-17",
    "Burning Rival.mra": "2026-08-17",
    "Jurassic Park.mra": "2026-08-17",
    "Rad Rally.mra": "2026-08-17",
    "Slip Stream.mra": "2026-08-17",
    "Super Visual Football European Sega Cup.mra": "2026-08-17",
    "Super Visual Soccer Sega Cup.mra": "2026-08-17",
    "The J.League 1994.mra": "2026-08-17",
    "Change Air Blade.mra": "2026-08-19",
    "Drift Out '94 - The Hard Order.mra": "2026-08-19",
    "Storm Blade.mra": "2026-08-19",
    "Twin Eagle II - The Rescue Mission.mra": "2026-08-19",
    "Ultra X Weapons - Ultra Keibitai.mra": "2026-08-19",
    "Vasara 2.mra": "2026-08-19",
    "Vasara.mra": "2026-08-19",
    "OutRunners.mra": "2026-08-23",
    "Hard Dunk.mra": "2026-08-24",
    "Stadium Cross.mra": "2026-08-24",
    "Title Fight.mra": "2026-08-24",
    "SegaSonic The Hedgehog.mra": "2026-08-25",
}


RMCORES_REPO = "rmonic79/rmcores"
# Per-core source repos under github.com/rmonic79, keyed by lowercased rbf
# (the MRA's for arcade rows, the core name for console rows). His naming is
# rm_<Title>_MiSTer or rm-<Title>_MiSTer for his arcade cores; his builds of
# Distribution console cores are GitHub forks named rm<Core>_MiSTer.
RMCORES_CORE_REPOS = {
    "rmpowerspikes": "rmonic79/rm_PowerSpikes_MiSTer",
    "rmnightslashers": "rmonic79/rm_NightSlashers_MiSTer",
    "rmseibucupsoccer": "rmonic79/rm-SeibuCupSoccer_MiSTer",
    "rmgalivan": "rmonic79/rm-Galivan_MiSTer",
    "rmtaitoasuka": "rmonic79/rm-TaitoAsuka_MiSTer",
    "rmboogiewings": "rmonic79/rm-BoogieWings_MiSTer",
    "rmraiden": "rmonic79/rm-Raiden_MiSTer",
    "rmneogeo": "rmonic79/rmNeoGeo_MiSTer",
    "rmfmtownsiimx": "rmonic79/rm-FMTownsIIMX_MiSTer",
}
# Debut dates for the rmcores initial import (2026-09-12 seed), mined the
# same way as MEATHAX_FROZEN_DATES: each mainline MRA's first-add commit in
# rmonic79/rmcores@main, UTC date. The db itself was created 2026-08-31.
RMCORES_FROZEN_DATES = {
    "rm Night Slashers (Korea Rev 1.3, DE-0397-0 PCB).mra": "2026-08-31",
    "rm Seibu Cup Soccer (set 1).mra": "2026-09-11",
}

SLOPCORE_REPO = "TheJesusFish/Slop-Core"
# Per-core source repos under github.com/TheJesusFish, keyed by lowercased
# MRA rbf. He follows the MiSTer-devel naming (Arcade-<Core>_MiSTer), one
# repo per core; ITech32 is the multi-game one.
SLOPCORE_CORE_REPOS = {
    "batsugun": "TheJesusFish/Arcade-Batsugun_MiSTer",
    "dogyuun": "TheJesusFish/Arcade-Dogyuun_MiSTer",
    "fixeight": "TheJesusFish/Arcade-FixEight_MiSTer",
    "ghox": "TheJesusFish/Arcade-Ghox_MiSTer",
    "grindstormer": "TheJesusFish/Arcade-GrindStormer_MiSTer",
    "itech32": "TheJesusFish/Arcade-ITech32_MiSTer",
    "knucklebash": "TheJesusFish/Arcade-KnuckleBash_MiSTer",
}
# Debut dates for the Slop-Core initial import (2026-09-18 seed), mined the
# same way as MEATHAX_FROZEN_DATES: each mainline MRA's first-add commit in
# TheJesusFish/Slop-Core@main (GitHub commits API, path-filtered, oldest
# commit), UTC date.
SLOPCORE_FROZEN_DATES = {
    "Batsugun.mra": "2026-07-17",
    "Dogyuun.mra": "2026-08-08",
    "Grind Stormer.mra": "2026-08-29",
    "FixEight.mra": "2026-09-03",
    "Ghox (Joystick).mra": "2026-09-03",
    "Knuckle Bash.mra": "2026-09-03",
    "BloodStorm (v2.22).mra": "2026-09-04",
    "Street Fighter - The Movie (v1.12).mra": "2026-09-04",
    "Time Killers (v1.32).mra": "2026-09-04",
}

KUZECORES_REPO = "kuzearcade/kuzecores"
# Keyed by lowercased MRA rbf tag (no Arcade- prefix): the four NMK16
# bitstreams come out of one repo; each later core gets its own
# Arcade-<Core>_MiSTer repo (Sand Scorpion, 2026-09-20).
KUZECORES_CORE_REPOS = {
    "nmk16_afega": "kuzearcade/Arcade-NMK16_MiSTer",
    "nmk16_gunnail": "kuzearcade/Arcade-NMK16_MiSTer",
    "nmk16_macross2": "kuzearcade/Arcade-NMK16_MiSTer",
    "nmk16_raphero": "kuzearcade/Arcade-NMK16_MiSTer",
    "sandscrp": "kuzearcade/Arcade-SandScrp_MiSTer",
}
# Debut dates for the kuzecores initial import (2026-09-19 seed). The db
# repo is a day old, so its own history says nothing; the games were public
# before it as manual downloads from the core repo's releases/ folder, and
# that is where these come from: each parent MRA's first-add commit in
# kuzearcade/Arcade-NMK16_MiSTer@master (GitHub commits API, path-filtered,
# oldest commit), UTC date. Post-import titles need no entry.
KUZECORES_FROZEN_DATES = {
    "GunNail (28th May. 1992).mra": "2026-09-09",
    "Rapid Hero (NMK).mra": "2026-09-09",
    "Super Spacefortress Macross II - Chou-Jikuu Yousai Macross II.mra": "2026-09-09",
    "Thunder Dragon 2 (9th Nov. 1993).mra": "2026-09-09",
    "Acrobat Mission.mra": "2026-09-11",
    "Bio-ship Paladin.mra": "2026-09-11",
    "Black Heart.mra": "2026-09-11",
    "Bombjack Twin (set 1).mra": "2026-09-11",
    "Hacha Mecha Fighter (19th Sep. 1991, protected, set 1).mra": "2026-09-11",
    "Koutetsu Yousai Strahl (World).mra": "2026-09-11",
    "Nouryoku Koujou Iinkai.mra": "2026-09-11",
    "Power Instinct (USA).mra": "2026-09-11",
    "Saboten Bombers (set 1).mra": "2026-09-11",
    "Super Spacefortress Macross - Chou-Jikuu Yousai Macross.mra": "2026-09-11",
    "Task Force Harrier.mra": "2026-09-11",
    "Thunder Dragon (8th Jan. 1992, unprotected).mra": "2026-09-11",
    "US AAF Mustang (25th May. 1990).mra": "2026-09-11",
    "Vandyke (Japan).mra": "2026-09-11",
    "Bubble 2000.mra": "2026-09-12",
    "Guardian Storm (horizontal, not encrypted).mra": "2026-09-12",
    "Mang-Chi.mra": "2026-09-12",
    "Pop's Pop's.mra": "2026-09-12",
    "Spectrum 2000 (vertical, Korea).mra": "2026-09-12",
    "Stagger I (Japan).mra": "2026-09-12",
    "Tom Tom Magic.mra": "2026-09-12",
    "Air Attack (set 1).mra": "2026-09-14",
    "Dolmen.mra": "2026-09-14",
    "Many Block.mra": "2026-09-14",
    "Puzzle World.mra": "2026-09-14",
    "S.S. Mission.mra": "2026-09-14",
    "Twin Action.mra": "2026-09-14",
}

# Debut dates for the blahm1d initial import (2026-09-25 seed). The db went
# up on 2026-09-14, but every game was a download
# before that: each one first shipped as an attachment to a free-tier post on
# his Patreon (patreon.com/blahm1d, the posts API's published_at plus the
# attachment upload time), UTC date. Commits of OngoGablogian/MiSTer_Ongo,
# which repackaged each drop within hours, confirm every date as an upper
# bound. A game keeps the day it first shipped even when it moved cores
# later (Smash T.V. started on its own rbf, now on Y Unit; Mortal Kombat II
# first ran on the plain T Unit rbf, the DCS one came 2026-08-27). Night
# Slashers' rbf is byte-identical to the v1.4 build of a Night Slashers core
# published on its own, whose v1.0 went public 2026-07-02 with all three
# region MRAs; that is its debut. Post-import titles need no entry.
BLAHM1D_FROZEN_DATES = {
    "Night Slashers (Korea Rev 1.3, DE-0397-0 PCB).mra": "2026-07-02",
    "Night Slashers (Japan Rev 1.2, DE-0397-0 PCB).mra": "2026-07-02",
    "Night Slashers (Over Sea Rev 1.2, DE-0397-0 PCB).mra": "2026-07-02",
    "NBA Hangtime (L1.3).mra": "2026-07-20",
    "The Legend of Kage (bootleg set 1).mra": "2026-07-21",
    "Ultimate Mortal Kombat 3.mra": "2026-07-22",
    "Smash T.V. (rev 8.00).mra": "2026-07-22",
    "Rampage World Tour.mra": "2026-07-22",
    "Mortal Kombat 3 (rev 2.1).mra": "2026-07-28",
    "NHL Open Ice - 2 on 2 Challenge (rev 1.21).mra": "2026-07-28",
    "WWF WrestleMania (rev 1.30 08-10-95).mra": "2026-07-28",
    "NBA Maximum Hangtime (L1.03 06-09-97).mra": "2026-07-28",
    "Gladiator (US).mra": "2026-07-30",
    "Ougon no Shiro (Japan).mra": "2026-07-30",
    "Narc (rev 7.00).mra": "2026-07-31",
    "Judge Dredd (rev TA1 7-12-92, location test).mra": "2026-08-08",
    "Mortal Kombat (rev 5.0 T-Unit 03-19-93).mra": "2026-08-08",
    "NBA Jam (rev 3.01 4-07-93).mra": "2026-08-08",
    "NBA Jam Tournament Edition (rev 4.0 3-23-94).mra": "2026-08-08",
    "Mortal Kombat II (rev L3.1).mra": "2026-08-08",
    "Trog (rev LA5 3-29-91).mra": "2026-08-08",
    "Total Carnage (rev LA1 03-10-92).mra": "2026-08-29",
    # the Y Unit post's original attachment was replaced, so these six rest
    # on its 20:11 UTC publish time; the repackage landed 2026-09-06
    "High Impact Football (rev LA5 02-15-91).mra": "2026-09-05",
    "Super High Impact (rev LA2 10-22-91).mra": "2026-09-05",
    "Strike Force (rev 1 02-25-91).mra": "2026-09-05",
    "Saurian Front (proto v5.0 08-07-90).mra": "2026-09-05",
    "Mortal Kombat (rev 4.0 09-28-92, Y-Unit).mra": "2026-09-05",
    "Terminator 2 - Judgment Day (rev LA4 08-03-92).mra": "2026-09-05",
    "Chiller.mra": "2026-09-07",
    "Catch-22.mra": "2026-09-07",
    "Cheyenne.mra": "2026-09-07",
    "Clay Pigeon.mra": "2026-09-07",
    "Combat.mra": "2026-09-07",
    "Crackshot.mra": "2026-09-07",
    "Crossbow.mra": "2026-09-07",
    "Hit 'n Miss.mra": "2026-09-07",
    "Showdown.mra": "2026-09-07",
    "Top Secret.mra": "2026-09-07",
    "Who Dunit.mra": "2026-09-07",
    "RevX_09132026.mra": "2026-09-14",
    "Cruis'n USA (rev L4.4).mra": "2026-09-24",
}

BAZSET_REPO = "bazset/MiSTer_BAZSET"
# Keyed by lowercased MRA rbf tag: the cores he keeps in a public repo of
# their own (named <Game>-FPGA). The rest live only in the db repo.
BAZSET_CORE_REPOS = {
    "chase_hq_bazset": "bazset/Chase.HQ-FPGA",
    "gigandes_bazset": "bazset/Gigandes-FPGA",
    "rainbowislands_bazset": "bazset/Rainbow-Islands-FPGA",
    "rainbowislands_bazset._20261008": "bazset/Rainbow-Islands-FPGA",
    "superman_bazset": "bazset/Superman-FPGA",
    "volfied": "bazset/Volfied-FPGA",
}
# Debut dates for the bazset initial import (2026-10-10 seed). The db went
# up on 2026-10-01, but every game was a download before that: each first
# shipped as the rbf + MRA attachment of a beta post on his Patreon
# (patreon.com/bazset, campaign 16535534; free-member posts), and the date
# is that post's published_at, UTC. The posts API lists them logged out
# (titles and dates, not the bodies). Fantasia had its own core on
# 2026-09-22; the other EXPRO-02 games came with the platform core two days
# later (the b05 post lists every MRA). Post-import titles need no entry.
BAZSET_FROZEN_DATES = {
    "Rainbow Islands (World, rev 2, set 1).mra": "2026-08-05",
    "Rainbow Islands - Extra Version.mra": "2026-08-06",
    "Volfied (World, rev 1).mra": "2026-08-07",
    "Superman.mra": "2026-08-18",
    "Gigandes (World).mra": "2026-09-06",
    "Krull.mra": "2026-09-11",
    "Bonze Adventure (World).mra": "2026-09-18",
    "U.N. Defense Force - Earth Joker (US-Japan, set 1).mra": "2026-09-19",
    "Galmedes (Japan).mra": "2026-09-19",
    "Asuka & Asuka (World).mra": "2026-09-20",
    "Cadash (World).mra": "2026-09-20",
    "Maze of Flott (Japan).mra": "2026-09-20",
    "Fantasia (940429 PCB, set 1).mra": "2026-09-22",
    "Miss Mister World '96 (Nude, bazset).mra": "2026-09-24",
    "New Fantasia (1995 copyrigh).mra": "2026-09-24",
    "Pocket Gals V.I.P (set 1).mra": "2026-09-24",
    "Super Miss World.mra": "2026-09-24",
    "Super Model.mra": "2026-09-24",
    "Super Model II.mra": "2026-09-24",
    "WOW New Fantasia (Explicit).mra": "2026-09-24",
    "Zip & Zap (Explicit).mra": "2026-09-24",
    "Ordyne (Japan, English Version).mra": "2026-09-30",
    "Chase HQ (World).mra": "2026-10-01",
    "Night Striker (World).mra": "2026-10-05",
    "B.Rap Boys (World).mra": "2026-10-06",
    "SCI (World).mra": "2026-10-08",
    "Bonk's Adventure (World).mra": "2026-10-10",
    "Continental Circus (World).mra": "2026-10-10",
}

ROSSOPS_REPO = "rossops/Arcade-SegaYBoard_MiSTer"
# Debut dates for the rossops initial import (2026-10-14 seed): the day each
# MRA was first committed to releases/ of the core repo, which is also where
# the db points (UTC). Galaxy Force II went up with the db on 2026-08-27
# (attract mode only until v1.1.0); the other five came together in v1.1.0.
ROSSOPS_FROZEN_DATES = {
    "Galaxy Force II.mra": "2026-08-27",
    "G-LOC Air Battle.mra": "2026-08-29",
    "G-LOC R360.mra": "2026-08-29",
    "Power Drift.mra": "2026-08-29",
    "Rail Chase.mra": "2026-08-29",
    "Strike Fighter.mra": "2026-08-29",
}

TOMSVR_REPO = "TomSVR-Mister/TomSVR-Arcade-Cores"
# Debut dates for the TomSVR initial import (2026-10-19 seed): every MRA
# went public at once with the db and the v2026.10.1 release (both
# 2026-10-19, UTC). Nothing was playable earlier: the builds-* branches
# held bare jt-named rbfs with no MRAs. Post-import titles need no entry.
TOMSVR_FROZEN_DATES = dict.fromkeys((
    "7 Ordi (Korea) [TomSVR].mra",
    "Big Twin [TomSVR].mra",
    "Bomb Kick (set 1) [TomSVR].mra",
    "Bomb Kick (set 2) [TomSVR].mra",
    "Bubble Pong Pong [TomSVR].mra",
    "Cannon Ball (Yun Sung, horizontal) [TomSVR].mra",
    "Cannon Ball (Yun Sung, vertical) [TomSVR].mra",
    "Deluxe 4 U (ver. 0107, 07-01-2000) [TomSVR].mra",
    "Deluxe 5 (ver. 0107, 07-01-2000, set 1) [TomSVR].mra",
    "Deluxe 5 (ver. 0107, 07-01-2000, set 2) [TomSVR].mra",
    "Deluxe 5 (ver. 0107, 07-01-2000, set 3) [TomSVR].mra",
    "Double Point (Dong Bang Electron, bootleg_) [TomSVR].mra",
    "Double Point [TomSVR].mra",
    "Excelsior (set 1) [TomSVR].mra",
    "Excelsior (set 2) [TomSVR].mra",
    "Fantasia II (1998) [TomSVR].mra",
    "Fantasia II (Explicit) [TomSVR].mra",
    "Fantasia II (Less Explicit) [TomSVR].mra",
    "Fantasy '95 [TomSVR].mra",
    "Funny Bubble (Comad version) [TomSVR].mra",
    "Funny Bubble [TomSVR].mra",
    "Gals Hustler (set 1) [TomSVR].mra",
    "Gals Hustler (set 2) [TomSVR].mra",
    "Gals Pinball [TomSVR].mra",
    "Garogun Seroyang (Korea) [TomSVR].mra",
    "Gumbo [TomSVR].mra",
    "Head Panic (ver. 0117, 17-01-2000) [TomSVR].mra",
    "Head Panic (ver. 0315, 15-03-2000) [TomSVR].mra",
    "Head Panic (ver. 0615, 15-06-1999) [TomSVR].mra",
    "Head Panic (ver. 0702, 02-07-1999) [TomSVR].mra",
    "Head Panic (ver. 8.30) [TomSVR].mra",
    "Honey Doll [TomSVR].mra",
    "Hot Blocks - Tetrix II (set 1) [TomSVR].mra",
    "Hot Blocks - Tetrix II (set 2) [TomSVR].mra",
    "Hot Blocks - Tetrix II (set 3) [TomSVR].mra",
    "Hot Mind (Hard Times hardware, set 1) [TomSVR].mra",
    "Hot Mind (Hard Times hardware, set 2) [TomSVR].mra",
    "Hot Night [TomSVR].mra",
    "Hot Pinball [TomSVR].mra",
    "Jumping Pop (Nics) [TomSVR].mra",
    "Jumping Pop (set 1) [TomSVR].mra",
    "Jumping Pop (set 2) [TomSVR].mra",
    "Komo Como (Topmar, bootleg) [TomSVR].mra",
    "Las Vegas Girl (Girl '94) [TomSVR].mra",
    "Mad Ball V2.0 (With Nudity) [TomSVR].mra",
    "Mad Ball V2.0 [TomSVR].mra",
    "Mad Donna (Tuning, set 1) [TomSVR].mra",
    "Magic Bubble (Adult, YS-0211) [TomSVR].mra",
    "Magic Bubble (Adult, YS1302 set 1) [TomSVR].mra",
    "Magic Bubble (Adult, YS1302 set 2) [TomSVR].mra",
    "Magic Bubble [TomSVR].mra",
    "Magix - Rock (no copyright message) [TomSVR].mra",
    "Magix - Rock [TomSVR].mra",
    "Miss Bingo [TomSVR].mra",
    "Miss Bubble II [TomSVR].mra",
    "Miss Puzzle (Clone of Gumbo) [TomSVR].mra",
    "Miss Puzzle (Nudes, less explicit) [TomSVR].mra",
    "Miss Puzzle (Nudes, more explicit) [TomSVR].mra",
    "Miss Puzzle [TomSVR].mra",
    "Miss World '96 (Nude) (C-3000A PCB, set 1) [TomSVR].mra",
    "Miss World 2002 (Daigom license) [TomSVR].mra",
    "Miss World 2002 [TomSVR].mra",
    "Multi 5 - New Multi Game 5 (set 1) [TomSVR].mra",
    "Multi 5 - New Multi Game 5 (set 2, censored) [TomSVR].mra",
    "Multi 5 - New Multi Game 5 (set 3, earlier) [TomSVR].mra",
    "Multi Champ (Korea, older) [TomSVR].mra",
    "Multi Champ (World, older) [TomSVR].mra",
    "Multi Champ (World, ver. 2.5) [TomSVR].mra",
    "Multi Champ (World, ver. 9.6) [TomSVR].mra",
    "Multi Champ Deluxe (ver. 0106, 06-01-2000) [TomSVR].mra",
    "Multi Champ Deluxe (ver. 1114, 14-11-1999) [TomSVR].mra",
    "Multi Champ Deluxe (ver. 1126, 26-11-1999) [TomSVR].mra",
    "New Splash (ver. 1.4, Korea, set 1) [TomSVR].mra",
    "New Splash (ver. 1.4, Korea, set 2) [TomSVR].mra",
    "Painted Lady (ver. 1.3, North America) [TomSVR].mra",
    "Paparazzi [TomSVR].mra",
    "Paradise (Escape) [TomSVR].mra",
    "Paradise (set 1) [TomSVR].mra",
    "Paradise (set 2) [TomSVR].mra",
    "Paradise 2 Deluxe [TomSVR].mra",
    "Paradise Deluxe [TomSVR].mra",
    "Penky (Italian) [TomSVR].mra",
    "Penky [TomSVR].mra",
    "Perestroika Girls (Fuuki license) [TomSVR].mra",
    "Perestroika Girls [TomSVR].mra",
    "Pocket Gals V.I.P. (set 2) [TomSVR].mra",
    "Puzzle Club (Yun Sung, set 1) [TomSVR].mra",
    "Puzzle Club (Yun Sung, set 2) [TomSVR].mra",
    "Rock Tris [TomSVR].mra",
    "Search Eye (English, Korean) [TomSVR].mra",
    "Search Eye (English, Korean, Japanese, Italian) [TomSVR].mra",
    "Search Eye Plus V2.0 [TomSVR].mra",
    "Shocking (Korea, set 1) [TomSVR].mra",
    "Shocking (Korea, set 2) [TomSVR].mra",
    "Shocking [TomSVR].mra",
    "Splash! (ver. 1.0, World) [TomSVR].mra",
    "Splash! (ver. 1.1, World) [TomSVR].mra",
    "Splash! (ver. 1.2, World) [TomSVR].mra",
    "Splash! (ver. 1.3, Korea) [TomSVR].mra",
    "Splash! (ver. 1.3, North America) [TomSVR].mra",
    "Splash! (ver. 1.3, World) [TomSVR].mra",
    "Tang Tang (ver. 0526, 26-05-2000, set 1) [TomSVR].mra",
    "Tang Tang (ver. 0526, 26-05-2000, set 2) [TomSVR].mra",
    "Target Ball '96 [TomSVR].mra",
    "Target Ball (With Nudity) [TomSVR].mra",
    "Target Ball [TomSVR].mra",
    "The Return of Lady Frog (set 1) [TomSVR].mra",
    "The Return of Lady Frog (set 2) [TomSVR].mra",
    "Torus [TomSVR].mra",
    "WOW New Fantasia (Explicit) [TomSVR].mra",
    "Wonder Stick (set 1) [TomSVR].mra",
    "Wonder Stick (set 2, censored) [TomSVR].mra",
    "Zero Zone [TomSVR].mra",
    "Zip & Zap (Less Explicit) [TomSVR].mra",
), "2026-10-19")

DECORYAH_REPO = "decoryah/MiSTer_decoryah"
# Debut dates for the decoryah initial import (2026-10-19 seed): the day
# each MRA was first committed to its core repo (where the db's url
# points; renames followed), or the core's first build if that came
# later, UTC. Post-import titles need no entry.
DECORYAH_FROZEN_DATES = {
    "Gaiapolis (Japan ver JAF).mra": "2026-10-03",
    "Gaiapolis (USA ver UAF).mra": "2026-10-03",
    "Gaiapolis (World ver EAF).mra": "2026-10-03",
    "American Horseshoes (US).mra": "2026-10-05",
    "Cachat (Japan).mra": "2026-10-05",
    "Catt (Japan).mra": "2026-10-05",
    "Champion Wrestler (World).mra": "2026-10-05",
    "Cuby Bop (Japan, location test).mra": "2026-10-05",
    "Evil Stone.mra": "2026-10-05",
    "Fighting Hawk (World).mra": "2026-10-05",
    "Flipull (Japan).mra": "2026-10-05",
    "Kuri Kinton (World).mra": "2026-10-05",
    "LA Girl.mra": "2026-10-05",
    "Magical Cat Adventure (Japan).mra": "2026-10-05",
    "Magical Cat Adventure.mra": "2026-10-05",
    "Nostradamus (Japan).mra": "2026-10-05",
    "Nostradamus Yeeon (Korea).mra": "2026-10-05",
    "Nostradamus.mra": "2026-10-05",
    "Palamedes (Japan).mra": "2026-10-05",
    "Palamedes (US).mra": "2026-10-05",
    "Play Girls 2 (Europe).mra": "2026-10-05",
    "Play Girls 2 (Japan).mra": "2026-10-05",
    "Play Girls.mra": "2026-10-05",
    "Plotting (US).mra": "2026-10-05",
    "Plotting (World set 1).mra": "2026-10-05",
    "Plotting (World set 2, protected).mra": "2026-10-05",
    "Plotting (World set 3, earliest version).mra": "2026-10-05",
    "Puzznic (bootleg, set 1).mra": "2026-10-05",
    "Puzznic (bootleg, set 2).mra": "2026-10-05",
    "Puzznic (Italian bootleg).mra": "2026-10-05",
    "Puzznic (Japan).mra": "2026-10-05",
    "Puzznic (US).mra": "2026-10-05",
    "Puzznic (World).mra": "2026-10-05",
    "Tube-It.mra": "2026-10-05",
    "Champion Wrestler (Japan).mra": "2026-10-06",
    "Champion Wrestler (US).mra": "2026-10-06",
    "Fighting Hawk (Japan).mra": "2026-10-06",
    "Kuri Kinton (Japan).mra": "2026-10-06",
    "Kuri Kinton (US).mra": "2026-10-06",
    "Kuri Kinton (US, World Games license).mra": "2026-10-06",
    "Kuri Kinton (World, prototype).mra": "2026-10-06",
    "Raimais (Japan).mra": "2026-10-06",
    "Raimais (Japan, rev 1).mra": "2026-10-06",
    "Raimais (World, rev 1).mra": "2026-10-06",
    "Sokoban LE.mra": "2026-10-08",
    "SQIJ 2018.mra": "2026-10-08",
    "The Speccies 2.mra": "2026-10-08",
    "Kyukyoku Sentai Dadandarn (Japan ver JAA).mra": "2026-10-10",
    "Monster Maulers (USA ver UAA).mra": "2026-10-10",
    "Monster Maulers (World ver EAA).mra": "2026-10-10",
    "Naname de Magic! (Japan).mra": "2026-10-10",
    "Oh My God! (Japan).mra": "2026-10-10",
    "Metamorphic Force (Asia ver AAA).mra": "2026-10-11",
    "Metamorphic Force (Japan ver JAA).mra": "2026-10-11",
    "Metamorphic Force (USA ver UAA).mra": "2026-10-11",
    "Metamorphic Force (World ver EAA).mra": "2026-10-11",
    "Metamorphic Force (World ver EAA, alternate).mra": "2026-10-11",
    "Violent Storm (Asia ver AAB).mra": "2026-10-12",
    "Violent Storm (Asia ver AAC).mra": "2026-10-12",
    "Violent Storm (Japan ver JAC).mra": "2026-10-12",
    "Violent Storm (USA ver UAB).mra": "2026-10-12",
    "Violent Storm (USA ver UAC).mra": "2026-10-12",
    "Violent Storm (World ver EAB).mra": "2026-10-12",
    "Violent Storm (World ver EAC).mra": "2026-10-12",
    "Bal Cube (Japan).mra": "2026-10-13",
    "Bang Bang Ball (v1.05).mra": "2026-10-13",
    "Battle Bubble (v2.00).mra": "2026-10-13",
    "Blazing Tornado.mra": "2026-10-13",
    "Chatan Yara Kuushanku - The Karate Tournament (Japan).mra": "2026-10-13",
    "Daitoride (Japan).mra": "2026-10-13",
    "Daitoride (Japan, YMF278B version).mra": "2026-10-13",
    "Dharma Dojang - Mangchi Man (Korea).mra": "2026-10-13",
    "Dharma Doujou (Germany).mra": "2026-10-13",
    "Dharma Doujou (Japan).mra": "2026-10-13",
    "Dharma Doujou.mra": "2026-10-13",
    "Grand Striker 2 (Europe and Oceania).mra": "2026-10-13",
    "Grand Striker 2 (Japan).mra": "2026-10-13",
    "Gun Master.mra": "2026-10-13",
    "Lady Killer.mra": "2026-10-13",
    "Last Fortress - Toride (China, Rev A).mra": "2026-10-13",
    "Last Fortress - Toride (China, Rev C).mra": "2026-10-13",
    "Last Fortress - Toride (Japan, VG420 PCB).mra": "2026-10-13",
    "Last Fortress - Toride (Japan, VG460 PCB).mra": "2026-10-13",
    "Last Fortress - Toride (Korea).mra": "2026-10-13",
    "Last Fortress - Toride - Mah-jong (Germany).mra": "2026-10-13",
    "Mahjong Doukyuusei (Japan).mra": "2026-10-13",
    "Mahjong Doukyuusei Special (Japan).mra": "2026-10-13",
    "Mahjong Gakuensai (Japan, set 1).mra": "2026-10-13",
    "Mahjong Gakuensai (Japan, set 2).mra": "2026-10-13",
    "Mahjong Gakuensai 2 (Japan).mra": "2026-10-13",
    "Moeyo Gonta!! (Japan).mra": "2026-10-13",
    "Mouja (Japan).mra": "2026-10-13",
    "Mouse Shooter GoGo.mra": "2026-10-13",
    "Pang Pom's (Mitchell).mra": "2026-10-13",
    "Pang Pom's (Nova).mra": "2026-10-13",
    "Pang Pom's.mra": "2026-10-13",
    "Poitto! (Japan revision D).mra": "2026-10-13",
    "Pururun (Japan set 1).mra": "2026-10-13",
    "Pururun (Japan set 2).mra": "2026-10-13",
    "Puzzli (Japan revision A).mra": "2026-10-13",
    "Puzzli (Japan revision B).mra": "2026-10-13",
    "Sankokushi (Japan).mra": "2026-10-13",
    "Sky Alert.mra": "2026-10-13",
    "The Karate Tournament.mra": "2026-10-13",
    "Toride II (German).mra": "2026-10-13",
    "Toride II (Japan, revision I).mra": "2026-10-13",
    "Toride II (Japan, revision K).mra": "2026-10-13",
    "Toride II Adauchi Gaiden (Japan).mra": "2026-10-13",
    "Toride II Bok Su Oi Jeon Adauchi Gaiden (Korea).mra": "2026-10-13",
    "Varia Metal (New Ways Trading Co.).mra": "2026-10-13",
    "Varia Metal.mra": "2026-10-13",
    "Jackie Chan - The Kung-Fu Master (rev 3).mra": "2026-10-14",
    "Jackie Chan - The Kung-Fu Master (rev 4).mra": "2026-10-14",
    "Jackie Chan in Fists of Fire.mra": "2026-10-14",
    "Heavy Unit (Japan, alternate ROM format).mra": "2026-10-15",
    "Heavy Unit (Japan, newer).mra": "2026-10-15",
    "Heavy Unit (Japan, older).mra": "2026-10-15",
    "Heavy Unit (World).mra": "2026-10-15",
    "Heavy Unit -U.S.A. Version- (US).mra": "2026-10-15",
    "DoDonPachi Dai-Ou-Jou Tamashii (V201, China).mra": "2026-10-18",
    "Knights of Valour 2 New Legend (V300, Oversea).mra": "2026-10-18",
    "Knights of Valour 2 New Legend (V301, Oversea).mra": "2026-10-18",
    "Knights of Valour 2 New Legend (V302, Oversea).mra": "2026-10-18",
    "Knights of Valour 3 (V100, China, Hong Kong, Taiwan).mra": "2026-10-18",
    "Knights of Valour 3 (V101, China, Hong Kong, Taiwan).mra": "2026-10-18",
    "Knights of Valour 3 (V102, China, Hong Kong, Taiwan).mra": "2026-10-18",
    "Knights of Valour 3 (V104, China, Hong Kong, Taiwan).mra": "2026-10-18",
    "Oriental Legend 2 (V101, Oversea).mra": "2026-10-18",
    "Oriental Legend 2 (V103, Oversea).mra": "2026-10-18",
    "Oriental Legend 2 (V104, Oversea).mra": "2026-10-18",
    "Saiyuu Shakuyakuden 2 (V101, Japan).mra": "2026-10-18",
    "Saiyuu Shakuyakuden 2 (V103, Japan).mra": "2026-10-18",
    "Saiyuu Shakuyakuden 2 (V104, Japan).mra": "2026-10-18",
    "Sanguo Zhan Ji 2 Gaishi Yingxiong (V300, China).mra": "2026-10-18",
    "Sanguo Zhan Ji 2 Gaishi Yingxiong (V301, China).mra": "2026-10-18",
    "Sanguo Zhan Ji 2 Gaishi Yingxiong (V302, China).mra": "2026-10-18",
    "The King of Fighters '98 - Ultimate Match HERO (China, V100, 09-08-23).mra": "2026-10-18",
    "Xiyou Shi E Zhuan 2 (V101, China).mra": "2026-10-18",
    "Xiyou Shi E Zhuan 2 (V103, China).mra": "2026-10-18",
    "Xiyou Shi E Zhuan 2 (V104, China).mra": "2026-10-18",
    "Bestri (Korea, set 1).mra": "2026-10-19",
    "Bestri (Korea, set 2).mra": "2026-10-19",
    "Cross Pang.mra": "2026-10-19",
    "Heuk Sun Baek Sa (Korea).mra": "2026-10-19",
    "Pitapat Puzzle (set 1).mra": "2026-10-19",
    "Pitapat Puzzle (set 2).mra": "2026-10-19",
}

# MRA <rbf> tag (lowercased) -> core repo; Metro's three rbfs share one
DECORYAH_CORE_REPOS = {
    "crospang": "decoryah/Arcade-CrossPang_MiSTer",
    "gaiapolis": "decoryah/Arcade-Gaiapolis_MiSTer",
    "heavyunit": "decoryah/Arcade-HeavyUnit_MiSTer",
    "jchan": "decoryah/Arcade-JackieChan_MiSTer",
    "mcatadv": "decoryah/Arcade-MagicalCatAdventure_Nostradamus_MiSTer",
    "metamorphicforce": "decoryah/Arcade-MetamorphicForce_MiSTer",
    "metro": "decoryah/Arcade-Metro_MiSTer",
    "metrod64": "decoryah/Arcade-Metro_MiSTer",
    "metrof64": "decoryah/Arcade-Metro_MiSTer",
    "monstermaulers": "decoryah/Arcade-MonsterMaulers_MiSTer",
    "ohmygod": "decoryah/Arcade-OhMyGod_MiSTer",
    "pgm2": "decoryah/Arcade-IGSPGM2_MiSTer",
    "taitol": "decoryah/Arcade-TaitoLSystem_MiSTer",
    "violentstorm": "decoryah/Arcade-ViolentStorm_MiSTer",
}

PPRIEST_REPO = "ppriest/MiSTer_ppriest"
# Debut dates for the ppriest initial import (2026-10-19 seed), worked out
# as for decoryah: first commit of each MRA in its core repo's releases/
# (renames followed), or the core's first build if later, UTC. Ongo's
# copies of these games were seeded 2026-10-18; these dates are the
# originals'. Post-import titles need no entry.
PPRIEST_FROZEN_DATES = {
    "Athena no Hatena.mra": "2026-09-10",
    "Block Carnival - Thunder & Lightning 2.mra": "2026-09-10",
    "Daioh.mra": "2026-09-10",
    "Dragon Unit - Castle of Dragon.mra": "2026-09-10",
    "Eight Forces.mra": "2026-09-10",
    "Magical Speed.mra": "2026-09-10",
    "Masked Riders Club Battle Race - Kamen Rider Club Battle Racer.mra": "2026-09-10",
    "Mobile Suit Gundam.mra": "2026-09-10",
    "Oishii Puzzle Ha Irimasenka.mra": "2026-09-10",
    "Pairs Love.mra": "2026-09-10",
    "Quiz Kokology 2.mra": "2026-09-10",
    "Quiz Kokology.mra": "2026-09-10",
    "Rezon.mra": "2026-09-10",
    "SD Gundam Neo Battling (Japan).mra": "2026-09-10",
    "Strike Gunner S.T.G.mra": "2026-09-10",
    "Thunder & Lightning (set 1).mra": "2026-09-10",
    "Thunder & Lightning (set 2).mra": "2026-09-10",
    "Ultraman Club - Tatakae! Ultraman Kyoudai!!.mra": "2026-09-10",
    "War of Aero - Project MEIOU.mra": "2026-09-10",
    "Wit's (Japan).mra": "2026-09-10",
    "Blandia (prototype).mra": "2026-09-11",
    "Blandia.mra": "2026-09-11",
    "Daioh (earlier).mra": "2026-09-11",
    "Extreme Downhill (v1.5).mra": "2026-09-11",
    "Gundhara (Chinese, bootleg).mra": "2026-09-11",
    "Gundhara.mra": "2026-09-11",
    "J. J. Squawkers (older).mra": "2026-09-11",
    "J. J. Squawkers.mra": "2026-09-11",
    "Mad Shark.mra": "2026-09-11",
    "Mobile Suit Gundam (Japan).mra": "2026-09-11",
    "Rezon (earlier).mra": "2026-09-11",
    "Sokonuke Taisen Game (Japan).mra": "2026-09-11",
    "Zing Zing Zip (World) - Zhen Zhen Ji Pao (China).mra": "2026-09-11",
    "Zombie Raid (9-28-95, US).mra": "2026-09-12",
    "Best Bout Boxing (ver 1.3).mra": "2026-09-13",
    "Desert War - Wangan Sensou (ver 1.0).mra": "2026-09-13",
    "Gratia - Second Earth (ver 1.0, 91022-10 version).mra": "2026-09-13",
    "Gratia - Second Earth (ver 1.0, 92047-01 version).mra": "2026-09-13",
    "Hayaoshi Quiz Grand Champion Taikai.mra": "2026-09-13",
    "Hayaoshi Quiz Nettou Namahousou (ver 1.2).mra": "2026-09-13",
    "Hayaoshi Quiz Nettou Namahousou (ver 1.5).mra": "2026-09-13",
    "Idol Janshi Suchie-Pai II (ver 1.0).mra": "2026-09-13",
    "Idol Janshi Suchie-Pai II (ver 1.1).mra": "2026-09-13",
    "Mahjong Angel Kiss (ver 1.0, 92047-01 version).mra": "2026-09-13",
    "Mahjong Angel Kiss (ver 1.0, 92048-01 version).mra": "2026-09-13",
    "P-47 Aces (ver 1.0).mra": "2026-09-13",
    "P-47 Aces (ver 1.1).mra": "2026-09-13",
    "Ryuusei Janshi Kirara Star (ver 1.0, 91022-10 version).mra": "2026-09-13",
    "Ryuusei Janshi Kirara Star (ver 1.0, 92047-01 version).mra": "2026-09-13",
    "Tetris Plus (ver 1.0).mra": "2026-09-13",
    "Tetris Plus 2 (ver 1.0, MegaSystem 32 Version).mra": "2026-09-13",
    "The Game Paradise - Master of Shooting! (ver 1.0).mra": "2026-09-13",
    "Vs. Janshi Brandnew Stars (Ver 1.1, MegaSystem 32 Version).mra": "2026-09-13",
    "Arbalester.mra": "2026-09-18",
    "DownTown - Mokugeki (joystick hack).mra": "2026-09-18",
    "DownTown - Mokugeki (prototype).mra": "2026-09-18",
    "DownTown - Mokugeki (set 1).mra": "2026-09-18",
    "DownTown - Mokugeki (set 2).mra": "2026-09-18",
    "Meta Fox.mra": "2026-09-18",
    "Twin Eagle - Revenge Joe's Brother.mra": "2026-09-18",
    "Thundercade - Twin Formation.mra": "2026-09-19",
    "Tokusyu Butai U.A.G. (Japan).mra": "2026-09-19",
    "Chicken Shift (11-23-84).mra": "2026-09-26",
    "F-1 Super Battle.mra": "2026-09-26",
    "Gimme A Break (7-7-85).mra": "2026-09-26",
    "Goalie Ghost.mra": "2026-09-26",
    "Grudge Match (v00.80, prototype).mra": "2026-09-26",
    "Grudge Match (v00.90, Italy, location test-).mra": "2026-09-26",
    "Grudge Match (v00.90, prototype).mra": "2026-09-26",
    "Hat Trick (11-12-84).mra": "2026-09-26",
    "Mini Golf (10-8-85).mra": "2026-09-26",
    "Mini Golf (11-25-85).mra": "2026-09-26",
    "Mini Golf (cocktail, 10-18-85).mra": "2026-09-26",
    "Mini Golf (set 1).mra": "2026-09-26",
    "Name That Tune (Bally, 3-23-86).mra": "2026-09-26",
    "Name That Tune (Bally, 3-31-86).mra": "2026-09-26",
    "Night Stocker (10-6-86).mra": "2026-09-26",
    "Night Stocker (8-27-86).mra": "2026-09-26",
    "Off the Wall (Sente) (10-16-84).mra": "2026-09-26",
    "Rescue Raider (5-11-87) (non-cartridge).mra": "2026-09-26",
    "Rescue Raider (stand-alone).mra": "2026-09-26",
    "Sente Diagnostic Cartridge.mra": "2026-09-26",
    "Snacks'n Jaxson.mra": "2026-09-26",
    "Snake Pit (9-14-84).mra": "2026-09-26",
    "Snake Pit.mra": "2026-09-26",
    "Spiker (5-5-86).mra": "2026-09-26",
    "Spiker (6-9-86).mra": "2026-09-26",
    "Spiker (earliest-).mra": "2026-09-26",
    "Stocker (3-19-85).mra": "2026-09-26",
    "Stompin' (4-4-86).mra": "2026-09-26",
    "Stompin' (prototype-).mra": "2026-09-26",
    "Street Football (11-12-86).mra": "2026-09-26",
    "Team Hat Trick (11-16-84).mra": "2026-09-26",
    "Toggle (prototype).mra": "2026-09-26",
    "Trivial Pursuit (All Star Sports Edition).mra": "2026-09-26",
    "Trivial Pursuit (Baby Boomer Edition) (3-20-85).mra": "2026-09-26",
    "Trivial Pursuit (Genus II Edition) (3-22-85).mra": "2026-09-26",
    "Trivial Pursuit (Think Tank - Genus Edition) (12-14-84).mra": "2026-09-26",
    "Trivial Pursuit (Think Tank - Genus Edition) (2-12-85).mra": "2026-09-26",
    "Trivial Pursuit (Volumen II, Spanish, Maibesa license).mra": "2026-09-26",
    "Trivial Pursuit (Volumen III, Spanish, Maibesa license).mra": "2026-09-26",
    "Trivial Pursuit (Young Players Edition) (3-29-85).mra": "2026-09-26",
    "Crazy Cross (ver EAA).mra": "2026-09-27",
    "Daisu-Kiss (ver JAA).mra": "2026-09-27",
    "Dragoon Might (ver AAB).mra": "2026-09-27",
    "Dragoon Might (ver JAA).mra": "2026-09-27",
    "Fantastic Journey (ver AAA).mra": "2026-09-27",
    "Fantastic Journey (ver EAA).mra": "2026-09-27",
    "Gokujou Parodius Kako no Eikou o Motomete (ver JAD).mra": "2026-09-27",
    "Lethal Enforcers II Gun Fighters (ver EAA).mra": "2026-09-27",
    "Lethal Enforcers II Gun Fighters (ver UAA).mra": "2026-09-27",
    "Lethal Enforcers II The Western (ver JAA).mra": "2026-09-27",
    "Magical Twin Bee (ver EAA).mra": "2026-09-27",
    "Salamander 2 (ver AAB).mra": "2026-09-27",
    "Salamander 2 (ver JAA).mra": "2026-09-27",
    "Sexy Parodius (ver AAA).mra": "2026-09-27",
    "Sexy Parodius (ver JAA).mra": "2026-09-27",
    "Taisen Puzzle-dama (ver JAA).mra": "2026-09-27",
    "Taisen Tokkae-dama (ver JAA).mra": "2026-09-27",
    "Tokimeki Memorial Taisen Puzzle-dama (ver JAB).mra": "2026-09-27",
    "Twin Bee Yahhoo! (ver JAA).mra": "2026-09-27",
    "Winning Spike (ver AAA).mra": "2026-09-27",
    "Winning Spike (ver EAA).mra": "2026-09-27",
    "Winning Spike (ver JAA).mra": "2026-09-27",
    "Buriki One - World Grapple Tournament '99 in Tokyo (rev.B).mra": "2026-10-04",
    "Fatal Fury - Wild Ambition - Garou Densetsu - Wild Ambition (rev.A).mra": "2026-10-04",
    "Samurai Shodown 64 - Samurai Spirits - Paewang Jeonseol 64.mra": "2026-10-04",
    "Samurai Shodown 64 - Warriors Rage - Samurai Spirits 2 - Asura Zanmaden.mra": "2026-10-04",
    "Shrike Avenger (prototype).mra": "2026-10-04",
    "Beast Busters - Second Nightmare.mra": "2026-10-06",
    "Roads Edge - Round Trip RV (rev.B).mra": "2026-10-06",
    "Xtreme Rally - Off Beat Racer!.mra": "2026-10-06",
    "Cool Minigame Collection (Italy).mra": "2026-10-08",
    "Cool Minigame Collection.mra": "2026-10-08",
    "Date Quiz Go Go Episode 2.mra": "2026-10-08",
    "Diet Family.mra": "2026-10-08",
    "Jumping Break (set 1).mra": "2026-10-08",
    "Jumping Break (set 2).mra": "2026-10-08",
    "Lup Lup Puzzle - Zhuan Zhuan Puzzle (version 1.05 - 981214).mra": "2026-10-08",
    "Lup Lup Puzzle - Zhuan Zhuan Puzzle (version 2.9 - 990108).mra": "2026-10-08",
    "Lup Lup Puzzle - Zhuan Zhuan Puzzle (version 3.0 - 990128).mra": "2026-10-08",
    "Mission Craft (version 2.4).mra": "2026-10-08",
    "Mission Craft (version 2.7).mra": "2026-10-08",
    "Mr. Dig.mra": "2026-10-08",
    "Mr. Kicker (F-E1-16-010 PCB).mra": "2026-10-08",
    "New Cross Pang (set 1).mra": "2026-10-08",
    "New Cross Pang (set 2).mra": "2026-10-08",
    "Poosho Poosho.mra": "2026-10-08",
    "Puzzle Bang Bang (Korea, version 2.8 - 990106).mra": "2026-10-08",
    "Puzzle Bang Bang (Korea, version 2.9 - 990108).mra": "2026-10-08",
    "Soccer Superstars (ver AAA).mra": "2026-10-08",
    "Soccer Superstars (ver EAC).mra": "2026-10-08",
    "Soccer Superstars (ver JAA).mra": "2026-10-08",
    "Soccer Superstars (ver JAC).mra": "2026-10-08",
    "Soccer Superstars (ver UAC).mra": "2026-10-08",
    "Super Lup Lup Puzzle - Zhuan Zhuan Puzzle (version 4.0 - 990518).mra": "2026-10-08",
    "Toy Land Adventure.mra": "2026-10-08",
    "Vamf x1-2 (Europe, version 1.0.0903).mra": "2026-10-08",
    "Vamf x1-2 (Europe, version 1.1.0908).mra": "2026-10-08",
    "Vamp x1-2 (Korea, version 1.1.0908).mra": "2026-10-08",
    "Wivern Wings.mra": "2026-10-08",
    "World Adventure.mra": "2026-10-08",
    "Wyvern Wings (set 1).mra": "2026-10-08",
    "Wyvern Wings (set 2).mra": "2026-10-08",
    "Boong-Ga Boong-Ga (Spank'em!).mra": "2026-10-09",
    "Final Godori (Korea, version 2.20.5915).mra": "2026-10-09",
    "Mr. Kicker (SEMICOM-003b PCB).mra": "2026-10-09",
    "Solitaire (version 2.5).mra": "2026-10-09",
    "Yori Jori Kuk Kuk.mra": "2026-10-09",
    "Age Of Heroes - Silkroad 2 (v0.63 - 2001-02-07).mra": "2026-10-10",
    "Candy Candy.mra": "2026-10-10",
    "Crazy War.mra": "2026-10-10",
    "Fortress 2 Blue Arcade (Korea) (ver 1.00 - pcb ver 3.05).mra": "2026-10-10",
    "Fortress 2 Blue Arcade (World) (ver 1.01 - pcb ver 3.05).mra": "2026-10-10",
    "Genix Family.mra": "2026-10-10",
    "Gongtit Jiucoi Iron Fortress (Hong Kong).mra": "2026-10-10",
    "Hidden Catch (World) - Tul Lin Gu Lim Chat Ki '98 (Korea) (pcb ver 3.02).mra": "2026-10-10",
    "Hidden Catch (World) - Tul Lin Gu Lim Chat Ki '98 (Korea) (pcb ver 3.03).mra": "2026-10-10",
    "Hidden Catch 2 (pcb ver 1.00) (Kor-Eng-Jpn-Chi).mra": "2026-10-10",
    "Hidden Catch 2 (pcb ver 3.03) (Kor-Eng) (AT89c52 protected).mra": "2026-10-10",
    "Hidden Catch 2000 (AT89c52 protected).mra": "2026-10-10",
    "Hidden Catch 3 (ver 1.00 - pcb ver 3.05).mra": "2026-10-10",
    "Iron Fortress.mra": "2026-10-10",
    "KlonDike+.mra": "2026-10-10",
    "Land Breaker (World) - Miss Tang Ja Ru Gi (Korea) (pcb ver 1.0) (AT89c52 protected).mra": "2026-10-10",
    "Land Breaker (World) - Miss Tang Ja Ru Gi (Korea) (pcb ver 3.02).mra": "2026-10-10",
    "Land Breaker (World) - Miss Tang Ja Ru Gi (Korea) (pcb ver 3.03) (AT89c52 protected).mra": "2026-10-10",
    "Linky Pipe.mra": "2026-10-10",
    "New Hidden Catch (World) - New Tul Lin Gu Lim Chat Ki '98 (Korea) (pcb ver 3.02).mra": "2026-10-10",
    "Penfan Girls - Step1. Mild Mind (set 1).mra": "2026-10-10",
    "Penfan Girls - Step1. Mild Mind (set 2).mra": "2026-10-10",
    "Pirates (set 1).mra": "2026-10-10",
    "Pirates (set 2).mra": "2026-10-10",
    "Puzzle King (Dance & Puzzle).mra": "2026-10-10",
    "Racin' Force (ver EAC).mra": "2026-10-10",
    "Racin' Force (ver UAB).mra": "2026-10-10",
    "Run and Gun 2 (ver UAA).mra": "2026-10-10",
    "Rushing Heroes (ver UAB).mra": "2026-10-10",
    "Slam Dunk 2 (ver JAA).mra": "2026-10-10",
    "Steal See.mra": "2026-10-10",
    "Versus Net Soccer (ver AAA).mra": "2026-10-10",
    "Versus Net Soccer (ver EAB).mra": "2026-10-10",
    "Versus Net Soccer (ver EAD).mra": "2026-10-10",
    "Versus Net Soccer (ver JAB).mra": "2026-10-10",
    "Versus Net Soccer (ver UAB).mra": "2026-10-10",
    "Golfing Greats 2 (ver JAC).mra": "2026-10-11",
    "Konami's Open Golf Championship (ver EAD).mra": "2026-10-11",
    "Konami's Open Golf Championship (ver EAE).mra": "2026-10-11",
    "Raccoon World.mra": "2026-10-11",
    "Dynamite Bomber (Korea, Rev 1.5).mra": "2026-10-13",
    "Legend of Heroes.mra": "2026-10-13",
    "Spotty (Ver. 2.0.2).mra": "2026-10-13",
    "Super Bubble 2003 (Asia, Ver 1.0).mra": "2026-10-13",
    "Super Bubble 2003 (World, Ver 1.0).mra": "2026-10-13",
    "To Heart House.mra": "2026-10-13",
    "G-Stream G2020.mra": "2026-10-14",
    "Baryon - Future Assault (set 1).mra": "2026-10-17",
    "Baryon - Future Assault (set 2).mra": "2026-10-17",
    "Cute Fighter.mra": "2026-10-17",
    "Dream World.mra": "2026-10-17",
    "Gaia - The Last Choice of Earth.mra": "2026-10-17",
    "Rolling Crush (version 1.03.E - 1999-01-29).mra": "2026-10-17",
    "Rolling Crush (version 1.07.E - 1999-02-11, Trust license).mra": "2026-10-17",
    "1942 (PlayChoice-10).mra": "2026-10-18",
    "Balloon Fight (PlayChoice-10).mra": "2026-10-18",
    "Baseball (PlayChoice-10).mra": "2026-10-18",
    "Baseball Stars- Be a Champ! (PlayChoice-10).mra": "2026-10-18",
    "Bases Loaded (Prototype, PlayChoice-10).mra": "2026-10-18",
    "Captain Sky Hawk (PlayChoice-10).mra": "2026-10-18",
    "Castlevania (PlayChoice-10).mra": "2026-10-18",
    "Chip'n Dale- Rescue Rangers (PlayChoice-10).mra": "2026-10-18",
    "Contra (PlayChoice-10).mra": "2026-10-18",
    "Double Dragon (PlayChoice-10).mra": "2026-10-18",
    "Double Dribble (PlayChoice-10).mra": "2026-10-18",
    "Dr. Mario (PlayChoice-10).mra": "2026-10-18",
    "Duck Hunt (PlayChoice-10).mra": "2026-10-18",
    "Excitebike (PlayChoice-10).mra": "2026-10-18",
    "Gauntlet (PlayChoice-10).mra": "2026-10-18",
    "Golf (PlayChoice-10).mra": "2026-10-18",
    "Gradius (PlayChoice-10).mra": "2026-10-18",
    "Gradius (PlayChoice-10, older).mra": "2026-10-18",
    "Hogan's Alley (PlayChoice-10).mra": "2026-10-18",
    "Kung Fu (PlayChoice-10).mra": "2026-10-18",
    "Mario Bros. (PlayChoice-10).mra": "2026-10-18",
    "Mario's Open Golf (PlayChoice-10).mra": "2026-10-18",
    "Mega Man III (PlayChoice-10).mra": "2026-10-18",
    "Metroid (PlayChoice-10).mra": "2026-10-18",
    "Mike Tyson's Punch-Out!! (PlayChoice-10).mra": "2026-10-18",
    "Ninja Gaiden (PlayChoice-10).mra": "2026-10-18",
    "Ninja Gaiden Episode II- The Dark Sword of Chaos (PlayChoice-10).mra": "2026-10-18",
    "Ninja Gaiden Episode III- The Ancient Ship of Doom (PlayChoice-10).mra": "2026-10-18",
    "Nintendo World Cup (PlayChoice-10).mra": "2026-10-18",
    "PinBot (PlayChoice-10).mra": "2026-10-18",
    "PlayChoice-10 (three channels).mra": "2026-10-18",
    "Power Blade (PlayChoice-10).mra": "2026-10-18",
    "Pro Wrestling (PlayChoice-10).mra": "2026-10-18",
    "R.C. Pro-Am (PlayChoice-10).mra": "2026-10-18",
    "Rad Racer (PlayChoice-10).mra": "2026-10-18",
    "Rad Racer II (PlayChoice-10).mra": "2026-10-18",
    "Rockin' Kats (PlayChoice-10).mra": "2026-10-18",
    "Rush'n Attack (PlayChoice-10).mra": "2026-10-18",
    "Rygar (PlayChoice-10).mra": "2026-10-18",
    "Solar Jetman (PlayChoice-10).mra": "2026-10-18",
    "Super C (PlayChoice-10).mra": "2026-10-18",
    "Super Mario Bros. (PlayChoice-10).mra": "2026-10-18",
    "Super Mario Bros. 2 (PlayChoice-10).mra": "2026-10-18",
    "Super Mario Bros. 3 (PlayChoice-10).mra": "2026-10-18",
    "Tecmo Bowl (PlayChoice-10).mra": "2026-10-18",
    "Teenage Mutant Ninja Turtles (PlayChoice-10).mra": "2026-10-18",
    "Teenage Mutant Ninja Turtles II- The Arcade Game (PlayChoice-10).mra": "2026-10-18",
    "Tennis (PlayChoice-10).mra": "2026-10-18",
    "The Goonies (PlayChoice-10).mra": "2026-10-18",
    "Tiny Toon Adventures (prototype) (PlayChoice-10).mra": "2026-10-18",
    "Track & Field (PlayChoice-10).mra": "2026-10-18",
    "Trojan (PlayChoice-10).mra": "2026-10-18",
    "Uncle Fester's Quest- The Addams Family (PlayChoice-10).mra": "2026-10-18",
    "Virus (Dr. Mario prototype, PlayChoice-10).mra": "2026-10-18",
    "Volley Ball (PlayChoice-10).mra": "2026-10-18",
    "Wild Gunman (PlayChoice-10).mra": "2026-10-18",
    "Yo! Noid (PlayChoice-10).mra": "2026-10-18",
}

# MRA <rbf> tag (lowercased) -> core repo; Konami GX, Seta, Jaleco MS32
# and Vamphalf/Limenko each ship several rbfs from one repo
PPRIEST_CORE_REPOS = {
    "ballysente": "ppriest/Arcade-BallySente_MiSTer",
    "dreamworld": "ppriest/Arcade-DreamWorld_MiSTer",
    "eolith": "ppriest/Arcade-Eolith_MiSTer",
    "gstream": "ppriest/Arcade-GStream_MiSTer",
    "hyperng64": "ppriest/Arcade-HyperNG64_MiSTer",
    "jalecoms32": "ppriest/Arcade-JalecoMS32_MiSTer",
    "jalecoms32f1": "ppriest/Arcade-JalecoMS32_MiSTer",
    "konamigx": "ppriest/Arcade-KonamiGX_MiSTer",
    "konamigxt1": "ppriest/Arcade-KonamiGX_MiSTer",
    "konamigxt34": "ppriest/Arcade-KonamiGX_MiSTer",
    "limenko": "ppriest/Arcade-Vamphalf_MiSTer",
    "nixpirates": "ppriest/Arcade-NixPirates_MiSTer",
    "playchoice10": "ppriest/Arcade-PlayChoice10_MiSTer",
    "seta": "ppriest/Arcade-Seta_MiSTer",
    "setadowntown": "ppriest/Arcade-Seta_MiSTer",
    "vamphalf": "ppriest/Arcade-Vamphalf_MiSTer",
}

GM0RK_REPO = "Gm0rk/Gm0rkCores"
# Debut dates for the Gm0rk initial import (2026-10-19 seed). His db repo
# copies the MRAs from the core repos, which published GitHub releases
# from 2026-09-26 on, before the db existed (2026-10-11). So each date is
# the earliest of: the MRA's first commit in a core repo's mra/ or in
# Gm0rkCores, but never before that repo's first build (a release or a
# committed rbf), UTC. Post-import titles need no entry.
GM0RK_FROZEN_DATES = {
    "Hydra (prototype 5-14-90).mra": "2026-09-26",
    "Hydra (prototype 5-25-90).mra": "2026-09-26",
    "Hydra.mra": "2026-09-26",
    "Pit Fighter (bootleg).mra": "2026-09-26",
    "Pit Fighter (Japan rev 3, 2 players).mra": "2026-09-26",
    "Pit Fighter (rev 1, 2 players).mra": "2026-09-26",
    "Pit Fighter (rev 2).mra": "2026-09-26",
    "Pit Fighter (rev 3).mra": "2026-09-26",
    "Pit Fighter (rev 4).mra": "2026-09-26",
    "Pit Fighter (rev 5).mra": "2026-09-26",
    "Pit Fighter (rev 6).mra": "2026-09-26",
    "Pit Fighter (rev 7).mra": "2026-09-26",
    "Pit Fighter (rev 9).mra": "2026-09-26",
    "Ninja Clowns (27 oct 91).mra": "2026-09-28",
    "Bowl-O-Rama (Rev 1.0).mra": "2026-09-29",
    "Capcom Bowling (set 1).mra": "2026-09-29",
    "Capcom Bowling (set 2).mra": "2026-09-29",
    "Capcom Bowling (set 3).mra": "2026-09-29",
    "Capcom Bowling (set 4).mra": "2026-09-29",
    "Coors Light Bowling.mra": "2026-09-29",
    "Danger Express (prototype).mra": "2026-09-29",
    "Guardians of the 'Hood.mra": "2026-09-29",
    "Road Riot 4WD (04 Dec 1991, conversion kit).mra": "2026-09-29",
    "Road Riot 4WD (04 Jun 1991, dedicated twin).mra": "2026-09-29",
    "Road Riot 4WD (13 Nov 1991, conversion kit).mra": "2026-09-29",
    "Strata Bowling (V1).mra": "2026-09-29",
    "Strata Bowling (V3).mra": "2026-09-29",
    "Golden Par Golf (Joystick, v1.0).mra": "2026-10-04",
    "Golden Par Golf (Joystick, v1.1).mra": "2026-10-04",
    "Golden Tee Golf (Joystick, v3.1).mra": "2026-10-04",
    "Golden Tee Golf (Joystick, v3.3).mra": "2026-10-04",
    "Golden Tee Golf (Trackball, v1.0).mra": "2026-10-04",
    "Golden Tee Golf (Trackball, v2.0).mra": "2026-10-04",
    "Golden Tee Golf (Trackball, v2.1).mra": "2026-10-04",
    "Golden Tee Golf II (Joystick, v1.0).mra": "2026-10-04",
    "Golden Tee Golf II (Trackball, v1.1).mra": "2026-10-04",
    "Golden Tee Golf II (Trackball, v2.2).mra": "2026-10-04",
    "Arlington Horse Racing (v1.21-D).mra": "2026-10-06",
    "Arlington Horse Racing (v1.21-I).mra": "2026-10-06",
    "Arlington Horse Racing (v1.40-D).mra": "2026-10-06",
    "Hot Shots Tennis (v1.0).mra": "2026-10-06",
    "Hot Shots Tennis (v1.1).mra": "2026-10-06",
    "Neck-N-Neck (v1.2).mra": "2026-10-06",
    "Peggle (Joystick, v1.0).mra": "2026-10-06",
    "Peggle (Trackball, v1.0).mra": "2026-10-06",
    "Poker Dice (v1.7).mra": "2026-10-06",
    "Wheel Of Fortune (set 1).mra": "2026-10-06",
    "Wheel Of Fortune (set 2).mra": "2026-10-06",
    "Rim Rockin' Basketball (v1.2).mra": "2026-10-10",
    "Rim Rockin' Basketball (v1.2, bootleg).mra": "2026-10-10",
    "Rim Rockin' Basketball (v1.5).mra": "2026-10-10",
    "Rim Rockin' Basketball (v1.6).mra": "2026-10-10",
    "Rim Rockin' Basketball (v2.0).mra": "2026-10-10",
    "Rim Rockin' Basketball (v2.2).mra": "2026-10-10",
    "Grudge Match (Yankee Game Technology).mra": "2026-10-11",
}

# MRA <rbf> tag (lowercased) -> core repo; the tags disagree on the
# Arcade- prefix the shipped rbfs all carry
GM0RK_CORE_REPOS = {
    "atari-g1": "Gm0rk/Arcade-Atari-G1_MiSTer",
    "arcade-atari-g42": "Gm0rk/Arcade-Atari-G42_MiSTer",
    "arcade-itech8": "Gm0rk/ITech8_MiSTer",
    "arcade-midway-t-unit": "Gm0rk/Arcade-Midway-T-Unit_MiSTer",
    "arcade-midway-y-unit": "Gm0rk/Arcade-Midway-Y-Unit_MiSTer",
}

JLRH_REPO = "jlrh/jlrh-misterfpga-db"
# Debut dates for the jlrh initial import (2026-10-21 seed). His games were
# public before this db existed (2026-07-19): the Gaelco set in
# jlrh/gaelco-fpga's releases/ from 2026-06-20 and his first Gaelco db
# (jlrh/gaelco-fpga-db, 2026-07-01), Destroyer in cidelsa-fpga, Operation
# Wolf in taito-fpga. So each date is the earliest, over all his repos, of
# an MRA of the same game being committed (the "FF" qualifier he added
# later ignored), but never before a build of that game's core in the same
# repo, UTC. Moo Mesa's first build was cowboys_20260719.rbf, before the
# core took the moomesa name. Post-import titles need no entry.
JLRH_FROZEN_DATES = {
    "Aero Fighters (FF, Video System, 1992).mra": "2026-09-15",
    "Alligator Hunt (FF, Gaelco, 1994).mra": "2026-06-30",
    "Altair (FF, Cidelsa, 1981).mra": "2026-09-10",
    "Altair II (FF, Cidelsa, 198x).mra": "2026-09-10",
    "Ambush (FF, Tecfri, 1983).mra": "2026-10-14",
    "Asterix (FF ver EAD).mra": "2026-07-28",
    "Beast Busters (FF, SNK, 1989).mra": "2026-10-07",
    "Big Karnak (FF, Gaelco, 1991).mra": "2026-07-01",
    "Biomechanical Toy (FF, Gaelco, 1995).mra": "2026-06-22",
    "Chequered Flag (FF, Konami, 1988).mra": "2026-10-04",
    "Crazy Rally (FF, Tecfri, 1985).mra": "2026-10-14",
    "Dead Angle (FF, Seibu, 1988).mra": "2026-10-06",
    "Destroyer (FF, Cidelsa, 1980).mra": "2026-07-02",
    "Detana!! Twin Bee (FF, Japan ver J, Konami, 1991).mra": "2026-09-04",
    "Draco (FF, Cidelsa, 1981).mra": "2026-09-10",
    "Empire City 1931 (FF, Seibu, 1986).mra": "2026-07-19",
    "Glass (FF, Gaelco, 1993).mra": "2026-07-14",
    "Guerrilla War (FF, SNK, 1987).mra": "2026-10-06",
    "Hammer Boy (FF, Dinamic-Inder, 1990).mra": "2026-09-25",
    "Hole Land (FF, Tecfri, 1984).mra": "2026-10-14",
    "Hot Chase (FF, Konami, 1988).mra": "2026-10-01",
    "Konami GT (FF, Konami, 1985).mra": "2026-10-04",
    "Martial Champion (FF ver EAB).mra": "2026-08-25",
    "Mechanized Attack (FF, SNK, 1989).mra": "2026-10-07",
    "Mega Phoenix (FF, Dinamic-Inder, 1991).mra": "2026-09-25",
    "Music Ball (FF, Tecfri, 1988).mra": "2026-10-14",
    "Mystic Warriors (FF ver EAA).mra": "2026-08-22",
    "Operation Wolf (FF, World, rev 2, set 1).mra": "2026-07-18",
    "Over Drive (FF, Konami, 1990).mra": "2026-10-04",
    "Sauro (FF, Tecfri, 1987).mra": "2026-10-14",
    "Shadow Force (FF, Technos, 1993).mra": "2026-10-05",
    "Speed Ball (FF, Tecfri, 1987).mra": "2026-10-14",
    "Squash (FF, Gaelco, 1992).mra": "2026-06-22",
    "Sunset Riders (FF 2 Players ver EBD).mra": "2026-08-15",
    "Sunset Riders (FF 4 Players ver EAC).mra": "2026-08-15",
    "TH Strikes Back (FF, Gaelco, 1994).mra": "2026-06-25",
    "Thunder Hoop (FF, Gaelco, 1992).mra": "2026-06-22",
    "Tricky Doc (FF, Tecfri, 1987).mra": "2026-10-14",
    "WEC Le Mans 24 (FF, Konami, 1986).mra": "2026-10-01",
    "Wild West C.O.W.-Boys of Moo Mesa (FF, Konami, 1992).mra": "2026-07-19",
    "World Rally 2 (FF, Gaelco, 1995).mra": "2026-07-01",
    "World Rally Championship (FF, Gaelco, 1993, checksum 3873).mra": "2026-07-19",
    "World Rally Championship (FF, Gaelco, 1993, checksum DE0D).mra": "2026-06-20",
    "Xexex (FF ver EAA).mra": "2026-09-29",
    "YoYo Spell (prototype) (FF, Inder, 1992).mra": "2026-09-25",
}

# MRA <rbf> tag (lowercased) -> the family repo holding that core's sources
JLRH_CORE_REPOS = {
    "ffgticlub": "jlrh/konami-fpga",
    "ffgticlubsd": "jlrh/konami-fpga",
    "ffaerofgt": "jlrh/videosystem-fpga",
    "ffaligator": "jlrh/gaelco-fpga",
    "ffaltair": "jlrh/cidelsa-fpga",
    "ffambush": "jlrh/tecfri-fpga",
    "ffasterix": "jlrh/konami-fpga",
    "ffbbusters": "jlrh/snk-fpga",
    "ffbigkarnk": "jlrh/gaelco-fpga",
    "ffbiomtoy": "jlrh/gaelco-fpga",
    "ffblswhstl": "jlrh/konami-fpga",
    "ffcheqflag": "jlrh/konami-fpga",
    "ffcrzrally": "jlrh/tecfri-fpga",
    "ffdeadang": "jlrh/seibu-fpga",
    "ffdestroyer": "jlrh/cidelsa-fpga",
    "ffdraco": "jlrh/cidelsa-fpga",
    "ffempirecity": "jlrh/seibu-fpga",
    "ffglass": "jlrh/gaelco-fpga",
    "ffgwar": "jlrh/snk-fpga",
    "ffholeland": "jlrh/tecfri-fpga",
    "ffhotchase": "jlrh/konami-fpga",
    "ffkonamigt": "jlrh/konami-fpga",
    "ffmechatt": "jlrh/snk-fpga",
    "ffmegaphx": "jlrh/inder-dinamic-fpga",
    "ffmoomesa": "jlrh/konami-fpga",
    "ffmtlchamp": "jlrh/konami-fpga",
    "ffmystwarr": "jlrh/konami-fpga",
    "ffopwolf": "jlrh/taito-fpga",
    "ffoverdriv": "jlrh/konami-fpga",
    "ffsauro": "jlrh/tecfri-fpga",
    "ffshadfrce": "jlrh/technos-fpga",
    "ffspeedbal": "jlrh/tecfri-fpga",
    "ffsquash": "jlrh/gaelco-fpga",
    "ffssriders": "jlrh/konami-fpga",
    "ffthoop": "jlrh/gaelco-fpga",
    "ffthoop2": "jlrh/gaelco-fpga",
    "fftrckydoc": "jlrh/tecfri-fpga",
    "ffwecleman": "jlrh/konami-fpga",
    "ffwrally": "jlrh/gaelco-fpga",
    "ffwrally2": "jlrh/gaelco-fpga",
    "ffxexex": "jlrh/konami-fpga",
}

SHMUPFAN_REPO = "shmupfan/Distribution"
# Debut dates for the shmupfan initial import (2026-10-21 seed): the day
# each MRA was first committed to its core repo's releases/ (where the db's
# url points), or the core's first committed build if that came later, UTC.
# The core repos predate the db (2026-10-02). The G-NET repo carries the PSX
# core's history back to 2022; only Arcade-TaitoGNET builds count for it.
# Post-import titles need no entry.
SHMUPFAN_FROZEN_DATES = {
    "'96 Flag Rally.mra": "2026-10-03",
    "1945k III (newer, OPCX2 PCB).mra": "2026-10-03",
    "Blue Hawk.mra": "2026-09-30",
    "Chaos Heat (V2.09O).mra": "2026-10-06",
    "Final Star Force (US).mra": "2026-10-04",
    "Flip Maze (V2.04J).mra": "2026-10-06",
    "Flying Tiger (set 1).mra": "2026-09-30",
    "Ganbare Ginkun.mra": "2026-10-04",
    "Go By RC (V2.03O).mra": "2026-10-06",
    "Gondomania (World).mra": "2026-10-04",
    "Gulf Storm (set 1).mra": "2026-09-30",
    "Gun Dealer '94.mra": "2026-09-30",
    "Kollon (V2.04JA).mra": "2026-10-06",
    "Last Mission (World revision 8).mra": "2026-10-04",
    "Mahjong Oh (V2.06J).mra": "2026-10-06",
    "Night Raid (V2.03J).mra": "2026-10-06",
    "Otenami Haiken (V2.04J).mra": "2026-10-06",
    "Otenami Haiken Final (V2.07JC).mra": "2026-10-06",
    "Otenki Kororin (V2.01J).mra": "2026-10-06",
    "Pollux (set 1).mra": "2026-09-30",
    "Pop Bingo.mra": "2026-09-30",
    "Psyvariar -Medium Unit- (V2.02O).mra": "2026-10-06",
    "Psyvariar -Revision- (V2.04J).mra": "2026-10-06",
    "R-Shark (set 1).mra": "2026-09-30",
    "Ray Crisis (V2.03O).mra": "2026-10-06",
    "Riot (NMK).mra": "2026-10-04",
    "Sadari (Japan, NTC license).mra": "2026-09-30",
    "Shanghai Sangokuhai Tougi (Ver 2.01J).mra": "2026-10-06",
    "Shanghai Shoryu Sairin (V2.03J).mra": "2026-10-06",
    "Shikigami no Shiro (V2.03J).mra": "2026-10-06",
    "Solite Spirits.mra": "2026-10-03",
    "Soutenryu (V2.07J).mra": "2026-10-06",
    "Space Invaders Anniversary (V2.02J).mra": "2026-10-06",
    "SRD - Super Real Darwin (World).mra": "2026-10-04",
    "Super Puzzle Bobble (V2.05O).mra": "2026-10-06",
    "Super-X (NTC).mra": "2026-09-30",
    "The Last Day (set 1).mra": "2026-09-30",
    "Usagi (V2.02J).mra": "2026-10-06",
    "XII Stag (V2.01J).mra": "2026-10-06",
    "Zoku Otenamihaiken (V2.03J).mra": "2026-10-06",
    "Zooo (V2.01JA).mra": "2026-10-06",
}

# MRA <rbf> tag (lowercased) -> core repo
SHMUPFAN_CORE_REPOS = {
    "1945kiii": "shmupfan/Arcade-1945kIII_MiSTer",
    "dec8": "shmupfan/Arcade-DEC8_MiSTer",
    "dooyong": "shmupfan/Arcade-Dooyong_MiSTer",
    "taitognet": "shmupfan/Arcade-TaitoGNET_MiSTer",
    "tecmo16": "shmupfan/Arcade-Tecmo16_MiSTer",
}

ASTURUR_REPO = "asturur/Mister-cores"
# Debut dates for the asturur initial import (2026-10-25 seed). His repo
# dates from 2026-10-23, but every game except Round Up 5 was a public
# download before that: Ongo's db shipped the same MRAs (on cores it named
# pspike, f1grpr and XNSYSTEMFL) from the day of OngoGablogian/MiSTer_Ongo's
# first commit of each file, UTC. The jtcores `andrea-cores` branch only
# starts 2026-10-02 ("moved all in one"), so it is no earlier. Round Up 5
# first appeared in his own repo (commit c89f75b7). Post-import titles need
# no entry.
ASTURUR_FROZEN_DATES = {
    "F-1 Grand Prix (set 1).mra": "2026-09-16",
    "Karate Blazers (World, set 1).mra": "2026-09-16",
    "Power Spikes (World).mra": "2026-09-16",
    "Turbo Force (World, set 1).mra": "2026-09-16",
    "Final Lap R (Rev. B).mra": "2026-09-23",
    "Speed Racer.mra": "2026-09-23",
    "Round Up 5 - Super Delta Force.mra": "2026-10-23",
}

RODIMUS_REPO = "RodimusFVC/Rodimus_MiSTer_DB"
# Debut dates for the RodimusFVC initial import (2026-11 seed), keyed by MRA
# file name (core name for the two Other cores). The db dates from 2026-10-22,
# but every core repo published its MRAs and builds first: each date is the
# day (UTC) the MRA was first committed to its core repo's releases/ (where
# the db's url points; exact renames followed), or the first committed build
# of its core in that repo if that came later (38 games). His repos start
# fresh in 2026 (no MiSTer-devel history in them). Games the Distribution
# also ships are hidden (DISTRIBUTION_TAKES_OVER), and the Distribution row
# keeps the earlier of the two debuts. Frotz and Robots: first committed
# build (InteractiveFiction-Frotz_20261022.rbf, Robots_TestBuild.rbf).
# Post-import titles need no entry.
RODIMUS_FROZEN_DATES = {
    "005.mra": "2026-05-10",
    "10-Yard Fight.mra": "2026-10-25",
    "280-ZZZAP.mra": "2026-10-02",
    "4 Fun In 1.mra": "2026-10-10",
    "4-D Warriors.mra": "2026-10-22",
    "A. D. 2083.mra": "2026-10-10",
    "Agent Super Bond.mra": "2026-09-30",
    "Airwolf.mra": "2026-07-26",
    "Ali Baba And 40 Thieves.mra": "2026-09-29",
    "Alien Arena.mra": "2026-10-19",
    "Alpha Fighter - Head On.mra": "2026-11-14",
    "Alpha One.mra": "2026-10-25",
    "Amazing Maze.mra": "2026-10-02",
    "Amidar.mra": "2026-09-30",
    "Angler Dangler (DECO).mra": "2026-06-29",
    "Anteater.mra": "2026-09-30",
    "Arabian.mra": "2026-08-23",
    "Argus.mra": "2026-10-19",
    "Ark Area.mra": "2026-08-30",
    "Arm Wrestling.mra": "2026-10-27",
    "Armored Car.mra": "2026-09-30",
    "Astro Blaster.mra": "2026-04-19",
    "Astro Fantasia (DECO).mra": "2026-06-29",
    "Astropal.mra": "2026-10-02",
    "Atomic Robo-Kid.mra": "2026-08-30",
    "Attack Force.mra": "2026-10-02",
    "Au.mra": "2026-09-28",
    "Azurian Attack.mra": "2026-09-29",
    "Balloon Bomber.mra": "2026-10-02",
    "Battle Of Atlantis.mra": "2026-09-30",
    "Big Bucks.mra": "2026-09-29",
    "Bikkuri Card.mra": "2026-10-17",
    "Birdiy.mra": "2026-09-29",
    "Black Hole.mra": "2026-09-29",
    "Blaster.mra": "2026-10-19",
    "Block Gal.mra": "2026-10-22",
    "Blue Print.mra": "2026-02-22",
    "Blue Shark.mra": "2026-10-02",
    "BMX Stunts.mra": "2026-10-01",
    "Boardwalk Casino.mra": "2026-09-29",
    "Bongo.mra": "2026-09-29",
    "Boot Hill.mra": "2026-10-02",
    "Borderline.mra": "2026-11-14",
    "Bosconian - Star Destroyer.mra": "2026-10-04",
    "Boulder Dash (DECO).mra": "2026-06-28",
    "Bowling Alley.mra": "2026-10-02",
    "Brain.mra": "2026-10-22",
    "Breakout.mra": "2026-10-29",
    "Bubbles.mra": "2026-10-19",
    "Bullfight.mra": "2026-10-22",
    "Bulls Eye Darts.mra": "2026-10-13",
    "Burger Time (DECO).mra": "2026-05-19",
    "Burnin Rubber (DECO).mra": "2026-06-29",
    "Calipso.mra": "2026-09-30",
    "Cane.mra": "2026-10-02",
    "Cannon Ball.mra": "2026-09-29",
    "Car Hunt - Deep Scan.mra": "2026-11-14",
    "Car Polo.mra": "2026-10-18",
    "Carnival.mra": "2026-11-14",
    "Catacomb.mra": "2026-09-29",
    "Cavelon.mra": "2026-09-30",
    "Centipede.mra": "2026-10-13",
    "Champion Base Ball Part-2.mra": "2026-07-31",
    "Champion Base Ball.mra": "2026-07-31",
    "Chance Kun.mra": "2026-10-17",
    "Check Man.mra": "2026-09-29",
    "Checkmate.mra": "2026-10-02",
    "Cheeky Mouse.mra": "2026-10-12",
    "Choplifter.mra": "2026-10-22",
    "Circus - Acrobat TV.mra": "2026-10-18",
    "Circus Charlie.mra": "2026-10-17",
    "Claybuster.mra": "2026-10-02",
    "Cliff Hanger.mra": "2026-09-07",
    "Clowns.mra": "2026-10-02",
    "Cluster Buster (DECO).mra": "2026-06-29",
    "Colony 7.mra": "2026-10-19",
    "Complex X.mra": "2026-04-10",
    "Conquest.mra": "2026-10-19",
    "Cosmic Alien.mra": "2026-10-12",
    "Cosmic Avenger.mra": "2026-10-12",
    "Cosmic Guerilla.mra": "2026-10-23",
    "Cosmo.mra": "2026-10-02",
    "Crash.mra": "2026-10-18",
    "Crazy Climber.mra": "2026-09-28",
    "Crazy Kong Part II.mra": "2026-09-28",
    "Crazy Kong.mra": "2026-09-28",
    "Crush Roller.mra": "2026-09-29",
    "Crystal Castles.mra": "2026-10-13",
    "Curve Ball.mra": "2026-10-19",
    "DakkoChan House.mra": "2026-10-22",
    "Dambusters.mra": "2026-10-10",
    "Dark Planet.mra": "2026-11-06",
    "DECO Darksoft Multigame (DECO).mra": "2026-06-11",
    "DECO Test Tape (DECO).mra": "2026-06-29",
    "DECO Widel Multigame (DECO).mra": "2026-08-24",
    "Defend The Terra Attack On The Red UFO.mra": "2026-09-29",
    "Defender.mra": "2026-10-19",
    "Demolition Derby.mra": "2026-10-23",
    "Depthcharge.mra": "2026-11-14",
    "Desert Gun.mra": "2026-10-02",
    "Devil Fish.mra": "2026-09-30",
    "Devil Zone.mra": "2026-10-12",
    "Dig Dug II.mra": "2026-10-25",
    "Dig Dug.mra": "2026-10-04",
    "Digger.mra": "2026-11-14",
    "Dingo.mra": "2026-09-29",
    "Discs Of Tron.mra": "2026-10-23",
    "Do! Run Run.mra": "2026-10-12",
    "Dodgem.mra": "2026-10-02",
    "Dog Fight.mra": "2026-10-11",
    "Dog Patch.mra": "2026-10-02",
    "Domino Man.mra": "2026-10-23",
    "Donkey Kong 3.mra": "2026-10-22",
    "Donkey Kong Junior.mra": "2026-10-22",
    "Donkey Kong.mra": "2026-10-22",
    "Dorodon.mra": "2026-10-12",
    "Double Play.mra": "2026-10-02",
    "Dragon Buster.mra": "2026-10-26",
    "Dragon's Lair II - Time Warp.mra": "2026-09-07",
    "Dragon's Lair.mra": "2026-08-18",
    "Drakton.mra": "2026-10-27",
    "Draw Poker.mra": "2026-10-23",
    "Dream Shopper.mra": "2026-09-29",
    "Driving Force.mra": "2026-09-29",
    "DS Telejan (DECO).mra": "2026-06-29",
    "Eggor.mra": "2026-09-29",
    "Exciting Soccer II.mra": "2026-07-31",
    "Exciting Soccer.mra": "2026-07-31",
    "Explorer (DECO).mra": "2026-08-24",
    "Extra Inning - Ball Park II.mra": "2026-10-02",
    "Eyes.mra": "2026-09-29",
    "Fantastic.mra": "2026-09-29",
    "Fantasy.mra": "2026-04-02",
    "Faster, Harder, More Challenging Qbert.mra": "2026-10-19",
    "FAX.mra": "2026-10-17",
    "Fighting Ice Hockey (DECO).mra": "2026-06-29",
    "Fire One.mra": "2026-10-18",
    "Flash Boy (DECO).mra": "2026-06-29",
    "Flashgal.mra": "2026-05-30",
    "Flicky.mra": "2026-10-22",
    "Flying Ball (DECO).mra": "2026-05-19",
    "Four Play.mra": "2026-11-05",
    "Frogger.mra": "2026-09-29",
    "Frogs.mra": "2026-11-14",
    "Frotz": "2026-10-22",
    "Funky Fish.mra": "2026-05-31",
    "Galactica - Batalha Espacial.mra": "2026-10-02",
    "Galaga.mra": "2026-10-04",
    "Galaxian.mra": "2026-09-29",
    "Galaxy Wars.mra": "2026-10-02",
    "Gaplus.mra": "2026-10-26",
    "Gardia.mra": "2026-10-22",
    "Germ Wars.mra": "2026-10-24",
    "Get A Way.mra": "2026-10-23",
    "Ghostmuncher Galaxian.mra": "2026-11-05",
    "Grasspin.mra": "2026-02-22",
    "Grobda.mra": "2026-10-25",
    "Guided Missile.mra": "2026-10-02",
    "Gun Champ.mra": "2026-10-02",
    "Gun Fight.mra": "2026-10-02",
    "Guzzler.mra": "2026-09-28",
    "Gyrodine.mra": "2026-04-25",
    "Gyruss.mra": "2026-10-17",
    "Hard Hat.mra": "2026-10-17",
    "Harem.mra": "2026-10-10",
    "Head On 2.mra": "2026-11-14",
    "Head On.mra": "2026-11-14",
    "Heavy Metal.mra": "2026-10-22",
    "Heiankyo Alien.mra": "2026-11-14",
    "HeliFire.mra": "2026-10-24",
    "Highway Chase (DECO).mra": "2026-06-29",
    "Hot Shocker.mra": "2026-09-30",
    "I'm Sorry.mra": "2026-10-22",
    "Indian Battle.mra": "2026-10-02",
    "Indoor Soccer.mra": "2026-10-12",
    "Inferno.mra": "2026-10-19",
    "Insector.mra": "2026-10-19",
    "Invader's Revenge.mra": "2026-10-05",
    "Invinco - Car Hunt.mra": "2026-11-14",
    "Invinco - Deep Scan.mra": "2026-11-14",
    "Invinco - Head On 2.mra": "2026-11-14",
    "Invinco.mra": "2026-11-14",
    "Jin.mra": "2026-10-19",
    "Journey.mra": "2026-10-23",
    "Joust 2 - Survival Of The Fittest.mra": "2026-10-26",
    "Joust.mra": "2026-10-19",
    "Jr. Pac-Man.mra": "2026-09-29",
    "Jump Bug.mra": "2026-09-29",
    "Jump Shot.mra": "2026-09-29",
    "Jumping Jack.mra": "2026-10-12",
    "Juno First.mra": "2026-10-17",
    "Kangaroo.mra": "2026-03-29",
    "Kick Rider.mra": "2026-10-12",
    "Kick.mra": "2026-10-23",
    "King & Balloon.mra": "2026-10-01",
    "Knightmare.mra": "2026-10-19",
    "Kong.mra": "2026-09-29",
    "Kozmik Kroozr.mra": "2026-10-23",
    "Kram.mra": "2026-04-10",
    "Krull.mra": "2026-10-19",
    "Lady Bug.mra": "2026-10-12",
    "Laguna Racer.mra": "2026-10-02",
    "Legend.mra": "2026-05-30",
    "Levers.mra": "2026-09-29",
    "Lizard Wizard.mra": "2026-09-29",
    "Lock'n'Chase (DECO).mra": "2026-05-19",
    "Lost Tomb.mra": "2026-09-30",
    "Lotto Fun.mra": "2026-10-19",
    "Lucky Poker (DECO).mra": "2026-06-29",
    "Lucky Today.mra": "2026-09-29",
    "Lunar Rescue.mra": "2026-10-02",
    "Lupin III.mra": "2026-10-02",
    "M-4.mra": "2026-10-02",
    "Mad Planets.mra": "2026-10-19",
    "Magical Spot II.mra": "2026-10-12",
    "Magical Spot.mra": "2026-10-12",
    "Manhattan (Japan) (DECO).mra": "2026-06-29",
    "Mappy.mra": "2026-10-25",
    "Mariner.mra": "2026-09-30",
    "Mario Bros.mra": "2026-10-23",
    "Mars.mra": "2026-09-30",
    "Mayday.mra": "2026-10-19",
    "Maze Invaders.mra": "2026-10-13",
    "Mighty Monkey.mra": "2026-09-30",
    "Millipede.mra": "2026-10-13",
    "Minefield.mra": "2026-09-30",
    "Mission-X (DECO).mra": "2026-06-28",
    "Mister Viking.mra": "2026-10-22",
    "Mogu Chan.mra": "2026-10-11",
    "Monster Bash.mra": "2026-05-10",
    "Moon Alien Part 2.mra": "2026-09-29",
    "Moon Cresta.mra": "2026-09-29",
    "Moon Patrol.mra": "2026-10-25",
    "Moon Quasar.mra": "2026-09-29",
    "Moon Raker.mra": "2026-10-02",
    "Moon Shuttle.mra": "2026-10-01",
    "Moonwar.mra": "2026-10-01",
    "Motos.mra": "2026-10-25",
    "Mouse Trap.mra": "2026-10-17",
    "Mr. Do!.mra": "2026-10-12",
    "Mr. Do's Castle.mra": "2026-10-12",
    "Mr. Do's Wild Ride.mra": "2026-10-12",
    "Mr. Kougar.mra": "2026-09-30",
    "Mr. TNT.mra": "2026-09-29",
    "Mrs. Dynamite.mra": "2026-10-12",
    "Ms Pac Man Twin.mra": "2026-09-29",
    "Ms. Pac-Man.mra": "2026-09-29",
    "MTV Rock-N-Roll Trivia.mra": "2026-09-29",
    "Multipede.mra": "2026-10-13",
    "Mutant Night.mra": "2026-08-30",
    "My Hero.mra": "2026-10-22",
    "Mystic Marathon.mra": "2026-10-19",
    "N-Sub.mra": "2026-11-14",
    "Namennayo.mra": "2026-11-06",
    "Naughty Mouse.mra": "2026-09-29",
    "Nebula (DECO).mra": "2026-06-29",
    "New Sinbad 7.mra": "2026-09-30",
    "Nibbler.mra": "2026-04-02",
    "Night Star (DECO).mra": "2026-06-29",
    "Ninja-Kid II.mra": "2026-08-30",
    "Ninjakun Majou No Bouken.mra": "2026-10-20",
    "Noboranka.mra": "2026-10-22",
    "Nostromo.mra": "2026-11-14",
    "Nova 2001.mra": "2026-10-18",
    "Number Crash.mra": "2026-09-29",
    "Ocean To Ocean (DECO).mra": "2026-06-29",
    "Omega Fighter.mra": "2026-08-30",
    "Oozumou - Grand Sumo (DECO).mra": "2026-06-29",
    "Orbite.mra": "2026-10-02",
    "Orbitron.mra": "2026-09-29",
    "Ozma Wars.mra": "2026-10-02",
    "Ozon I.mra": "2026-10-01",
    "Pac & Pal.mra": "2026-10-25",
    "Pac-Man Plus.mra": "2026-09-29",
    "Pac-Manic Miner.mra": "2026-09-29",
    "Pacman Club - Club Lambada.mra": "2026-09-29",
    "Pengo.mra": "2026-09-29",
    "Penguin-Kun Wars.mra": "2026-10-18",
    "Pepper II.mra": "2026-10-17",
    "Peter Pepper's Ice Cream Factory (DECO).mra": "2026-06-29",
    "Phantom II.mra": "2026-10-02",
    "Phoenix.mra": "2026-10-24",
    "Phozon.mra": "2026-10-26",
    "Pig Newton.mra": "2026-05-10",
    "Pioneer Balloon.mra": "2026-04-03",
    "Pisces.mra": "2026-09-30",
    "Pitfall II.mra": "2026-10-22",
    "Planet Probe.mra": "2026-03-06",
    "PlayBall.mra": "2026-10-19",
    "Pleiads.mra": "2026-10-24",
    "Polaris.mra": "2026-10-02",
    "Pole Position II.mra": "2026-09-28",
    "Pole Position.mra": "2026-07-29",
    "Pong Doubles.mra": "2026-10-29",
    "Pong.mra": "2026-10-29",
    "Ponpoko.mra": "2026-09-29",
    "Pooyan.mra": "2026-10-17",
    "Popeye.mra": "2026-10-23",
    "Porky.mra": "2026-09-29",
    "Power Surge.mra": "2026-10-17",
    "Pro Bowling (DECO).mra": "2026-06-29",
    "Pro Soccer (DECO).mra": "2026-06-29",
    "Pro Tennis (DECO).mra": "2026-06-29",
    "Puck Man.mra": "2026-09-29",
    "Pulsar.mra": "2026-11-14",
    "Punch-Out!!.mra": "2026-10-27",
    "Qbert's Qubes.mra": "2026-10-19",
    "Qbert.mra": "2026-10-19",
    "Qix II (Tournament).mra": "2026-04-10",
    "Qix.mra": "2026-04-10",
    "Rack + Roll.mra": "2026-10-12",
    "Radar Scope.mra": "2026-10-24",
    "Rafflesia.mra": "2026-10-22",
    "Raiders5.mra": "2026-10-18",
    "Reactor.mra": "2026-10-19",
    "Rebound.mra": "2026-10-29",
    "Red Clash.mra": "2026-10-12",
    "Regulus.mra": "2026-10-22",
    "Repulse.mra": "2026-05-30",
    "Rescue.mra": "2026-09-30",
    "Rip Cord.mra": "2026-10-18",
    "River Patrol.mra": "2026-09-28",
    "Robot Bowl.mra": "2026-10-18",
    "Robotron 2084.mra": "2026-10-19",
    "Robots": "2026-08-19",
    "Roc'n Rope.mra": "2026-10-17",
    "Rock Climber.mra": "2026-10-10",
    "Rolling Crash - Moon Base.mra": "2026-10-02",
    "Rootin' Tootin' (DECO).mra": "2026-06-29",
    "Safari.mra": "2026-11-14",
    "Samurai.mra": "2026-11-14",
    "Sasuke Vs. Commander.mra": "2026-10-11",
    "Satan Of Saturn.mra": "2026-04-28",
    "Satan's Hollow.mra": "2026-10-23",
    "Saturn.mra": "2026-02-22",
    "Scorpion.mra": "2026-10-01",
    "Scramble (Konami).mra": "2026-09-30",
    "Screw Loose.mra": "2026-10-19",
    "Scrum Try (DECO).mra": "2026-06-28",
    "Sea Wolf.mra": "2026-10-02",
    "Sega Ninja.mra": "2026-10-22",
    "Sengoku No Jieitai.mra": "2026-10-12",
    "SF-HiSplitter.mra": "2026-10-24",
    "Sheriff.mra": "2026-10-24",
    "Shoot The Bull.mra": "2026-09-29",
    "Shooting Master.mra": "2026-10-22",
    "Shot Rider.mra": "2026-10-25",
    "Shuffleboard.mra": "2026-10-02",
    "Shuttle Invader.mra": "2026-10-02",
    "Side Trak.mra": "2026-10-17",
    "Sindbad Mystery.mra": "2026-05-10",
    "Sinistar.mra": "2026-10-19",
    "Skater (DECO).mra": "2026-06-29",
    "Sky Base.mra": "2026-09-29",
    "Sky Kid.mra": "2026-10-26",
    "Sky Love.mra": "2026-10-02",
    "Sky Skipper.mra": "2026-10-24",
    "Slither.mra": "2026-06-16",
    "Snap Jack.mra": "2026-10-12",
    "Solar Fox.mra": "2026-10-23",
    "Space Ace.mra": "2026-08-18",
    "Space Attack - Head On.mra": "2026-11-14",
    "Space Attack.mra": "2026-11-14",
    "Space Battle.mra": "2026-10-01",
    "Space Chaser.mra": "2026-10-02",
    "Space Dungeon.mra": "2026-04-10",
    "Space Encounters.mra": "2026-10-02",
    "Space Fever.mra": "2026-10-24",
    "Space Firebird.mra": "2026-10-23",
    "Space Invaders II.mra": "2026-10-02",
    "Space Invaders Multigame.mra": "2026-10-02",
    "Space Invaders Part II.mra": "2026-10-02",
    "Space Invaders.mra": "2026-09-30",
    "Space Launcher.mra": "2026-10-24",
    "Space Odyssey.mra": "2026-05-10",
    "Space Panic.mra": "2026-10-12",
    "Space Raider.mra": "2026-10-12",
    "Space Trek.mra": "2026-11-14",
    "Space Walk.mra": "2026-10-02",
    "Space War.mra": "2026-10-02",
    "Spatter.mra": "2026-10-22",
    "Spectar.mra": "2026-10-17",
    "Speed Ball.mra": "2026-10-19",
    "Speed Coin.mra": "2026-09-30",
    "Splat.mra": "2026-10-19",
    "SRD Mission.mra": "2026-05-30",
    "Star Fire 2.mra": "2026-10-18",
    "Star Fire.mra": "2026-10-18",
    "Star Jacker.mra": "2026-10-22",
    "Stargate.mra": "2026-10-19",
    "Steel Worker.mra": "2026-10-02",
    "Straight Flush.mra": "2026-11-03",
    "Strategy X.mra": "2026-09-30",
    "Streaking.mra": "2026-09-30",
    "Street Heat.mra": "2026-10-27",
    "Super ABC.mra": "2026-09-29",
    "Super Astro Fighter (DECO).mra": "2026-06-29",
    "Super Chick.mra": "2026-09-29",
    "Super Cobra.mra": "2026-09-30",
    "Super Don Quix-ote.mra": "2026-09-11",
    "Super Doubles Tennis (DECO).mra": "2026-06-29",
    "Super Pac-Man.mra": "2026-10-25",
    "Super Punch-Out!!.mra": "2026-10-27",
    "Super Xevious.mra": "2026-10-04",
    "SWAT.mra": "2026-10-22",
    "Sweet Heart (DECO).mra": "2026-06-29",
    "Swimmer.mra": "2026-09-28",
    "Talbot.mra": "2026-07-31",
    "Tangram Q.mra": "2026-09-28",
    "Tapper.mra": "2026-10-23",
    "Targ.mra": "2026-10-17",
    "Tazz-Mania.mra": "2026-09-30",
    "TeddyBoy Blues.mra": "2026-10-22",
    "Teeter Torture.mra": "2026-10-17",
    "Terranean (DECO).mra": "2026-06-29",
    "Thayer's Quest.mra": "2026-10-19",
    "The Bounty.mra": "2026-10-11",
    "The Electric Yo-Yo.mra": "2026-04-10",
    "The End.mra": "2026-09-30",
    "The Invaders.mra": "2026-10-02",
    "The Percussor.mra": "2026-10-11",
    "The Three Stooges In Brides Is Brides.mra": "2026-10-19",
    "The Tower (DECO).mra": "2026-06-29",
    "The Tower Of Druaga.mra": "2026-10-25",
    "Timber.mra": "2026-10-23",
    "Time Fighter.mra": "2026-09-29",
    "Time Pilot '84.mra": "2026-10-17",
    "Time Pilot.mra": "2026-10-17",
    "Toki No Senshi - Chrono Soldier.mra": "2026-10-22",
    "Top Roller.mra": "2026-09-28",
    "Tornado (DECO).mra": "2026-06-29",
    "Tornado Baseball - Ball Park.mra": "2026-10-02",
    "Tournament Pro Golf (DECO).mra": "2026-08-02",
    "Tranquillizer Gun.mra": "2026-11-14",
    "Trapeze - Trampoline.mra": "2026-10-18",
    "Traverse USA - Zippy Race.mra": "2026-10-25",
    "Treasure Island (DECO).mra": "2026-08-24",
    "Triple Draw Poker.mra": "2026-09-29",
    "Triple Punch.mra": "2026-09-30",
    "Tron.mra": "2026-10-23",
    "Tropical Angel.mra": "2026-10-25",
    "Turkey Shoot.mra": "2026-10-19",
    "Turtles.mra": "2026-09-30",
    "Tutankham.mra": "2026-10-17",
    "Two Tigers.mra": "2026-10-23",
    "Tylz.mra": "2026-10-19",
    "Ufo Senshi Yohko Chan.mra": "2026-10-22",
    "UniWar S.mra": "2026-09-30",
    "Up'n Down.mra": "2026-10-22",
    "Van-Van Car.mra": "2026-09-29",
    "Vanguard.mra": "2026-04-02",
    "Vastar.mra": "2026-02-25",
    "Venture.mra": "2026-10-17",
    "Victory (Comsoft).mra": "2026-09-30",
    "Victory (Exidy).mra": "2026-10-18",
    "Video Eight.mra": "2026-11-05",
    "Video Hustler.mra": "2026-09-30",
    "Video Vince And The Game Factory.mra": "2026-10-20",
    "Vortex.mra": "2026-10-02",
    "Wacko.mra": "2026-10-23",
    "Wanted.mra": "2026-11-14",
    "War Of The Bugs Or Monsterous Manouvers In A Mushroom Maze.mra": "2026-09-29",
    "Warlords.mra": "2026-10-13",
    "Water Match.mra": "2026-10-22",
    "Wiz Warz.mra": "2026-10-19",
    "Wonder Boy Monster Land.mra": "2026-10-22",
    "Wonder Boy.mra": "2026-10-22",
    "Woodpecker.mra": "2026-09-29",
    "Xevious.mra": "2026-10-04",
    "XX Mission.mra": "2026-10-20",
    "Yamato.mra": "2026-09-28",
    "Yosaku To Donbei.mra": "2026-10-02",
    "Zero Hour.mra": "2026-10-12",
    "Zeroize (DECO).mra": "2026-08-24",
    "Zig Zag.mra": "2026-09-29",
    "Zodiack.mra": "2026-10-11",
    "Zoo Keeper.mra": "2026-05-02",
}

# MRA <rbf> tag / core name (lowercased) -> core repo, for the two Other
# cores only: arcade rows link the repo their shipped rbf downloads from
# (verified_project_links), so a new core of his needs no entry here.
RODIMUS_CORE_REPOS = {
    "frotz": "RodimusFVC/InteractiveFiction-Frotz_MiSTer",
    "robots": "RodimusFVC/VCR_Robots",
}

SMOJEFPGA_REPO = "smojeFPGA/MiSTer_smojeFPGA"
SMOJEFPGA_CORE_REPOS = {
    "nyny": "smojeFPGA/Arcade-NYNY_MiSTer",
}
# Debut dates for the smojeFPGA initial import. Account, core repo and db
# were all created 2026-12-24 UTC (first commit 10:51), and nothing shipped
# these games on MiSTer before, so the debut is that day whichever day the
# seed lands on. Post-import titles need no entry.
SMOJEFPGA_FROZEN_DATES = {
    "New York! New York!.mra": "2026-12-24",
    "Waga Seishun no Arcadia.mra": "2026-12-24",
}

ONGO_CORE_REPOS = {
    "namco_na1_na2": "kyledlester/Namco_NA1_NA2_MiSTer",
    "namco_nb1": "kyledlester/Namco_NB1_MiSTer",
    "namco_nb2": "kyledlester/Namco_NB2_MiSTer",
    "crystal": "kyledlester/BrezzaSoft_Crystal_System_MiSTer",
    "deniam": "kyledlester/Deniam_MiSTer_FPGA",
    "djmain": "kyledlester/Konami_Bemani_DJ-Main_MiSTer_FPGA",
    "djmainsd": "kyledlester/Konami_Bemani_DJ-Main_MiSTer_FPGA",
    "nerattechu": "kyledlester/MiSTer_Neratte_Chu",
    "nostradamus": "kyledlester/Nostradamus_Magical_Cat_Adventure_MiSTer",
    "rshark": "kyledlester/R_Shark_Super_X_MiSTer",
}

# First public version: GX400-Friends/gx400-bin CHANGELOG.md, 2022-03-14.
# The distribution import in 2026 is not the core's debut.
OPTIN_DB_SOURCES = {
    "theypsilon_unofficial_distribution": (
        "GX400-Friends/gx400-bin", {},
        {"Nemesis (ROM Version).mra": "2022-03-14",
         "Nemesis (World, ROM Version).mra": "2022-03-14"}),
    "meathax": (MEATHAX_REPO, MEATHAX_CORE_REPOS, MEATHAX_FROZEN_DATES),
    "rmcores": (RMCORES_REPO, RMCORES_CORE_REPOS, RMCORES_FROZEN_DATES),
    "slopcore": (SLOPCORE_REPO, SLOPCORE_CORE_REPOS, SLOPCORE_FROZEN_DATES),
    "kuzecores": (KUZECORES_REPO, KUZECORES_CORE_REPOS, KUZECORES_FROZEN_DATES),
    # The R2 feed ships the binaries and launchers catalogued in this project.
    "blahm1d": ("blahm1d/MiSTer-cores", {}, BLAHM1D_FROZEN_DATES),
    "bazset": (BAZSET_REPO, BAZSET_CORE_REPOS, BAZSET_FROZEN_DATES),
    # db and core share one repo, so the fallback link is already the core
    "rossops": (ROSSOPS_REPO, {}, ROSSOPS_FROZEN_DATES),
    # Ongo's source repo contains the aggregate MRA/core files; no invented
    # debut dates are attached to its initial catalogue seed.
    "ongo": (None, ONGO_CORE_REPOS, {}),
    # cores and db share one repo, so the fallback link is already the core
    "tomsvr": (TOMSVR_REPO, {}, TOMSVR_FROZEN_DATES),
    "decoryah": (DECORYAH_REPO, DECORYAH_CORE_REPOS, DECORYAH_FROZEN_DATES),
    "ppriest": (PPRIEST_REPO, PPRIEST_CORE_REPOS, PPRIEST_FROZEN_DATES),
    "gm0rk": (GM0RK_REPO, GM0RK_CORE_REPOS, GM0RK_FROZEN_DATES),
    "jlrh": (JLRH_REPO, JLRH_CORE_REPOS, JLRH_FROZEN_DATES),
    "shmupfan": (SHMUPFAN_REPO, SHMUPFAN_CORE_REPOS, SHMUPFAN_FROZEN_DATES),
    # all four cores ship from the db repo; the source is a jtcores branch
    "asturur": (ASTURUR_REPO, {}, ASTURUR_FROZEN_DATES),
    "rodimus": (RODIMUS_REPO, RODIMUS_CORE_REPOS, RODIMUS_FROZEN_DATES),
    "smojefpga": (SMOJEFPGA_REPO, SMOJEFPGA_CORE_REPOS, SMOJEFPGA_FROZEN_DATES),
}


def join_optin_db_rows(con):
    """Pin every opt-in-db row's repo link (per-core repo when one exists, the
    distribution repo otherwise) and its frozen import debut. Idempotent;
    runs every export like repair_coinop_rows. The frozen date wins
    unconditionally (never drifts with upstream renames); rows not in the
    dict keep whatever they have — for post-import titles that is the
    detection-day stamp, which IS their real debut."""
    for source_id, (dist_repo, core_repos, frozen_dates) in OPTIN_DB_SOURCES.items():
        for row in con.execute(
            "SELECT path, system, title, rbf, release_date FROM catalog WHERE source_id=?", (source_id,)
        ).fetchall():
            # console/computer rows carry no MRA rbf: the core name is the rbf
            rbf = row["rbf"] or core_name(row["title"])
            repo = core_repos.get(rbf.strip().lower(), dist_repo)
            frozen = frozen_dates.get(row["path"].replace("\\", "/").rsplit("/", 1)[-1])
            if frozen is None and row["system"] != "arcade":
                # a core's file name changes with every build; its debut
                # may be keyed by core name instead (RodimusFVC's Frotz)
                frozen = frozen_dates.get(core_name(row["title"]))
            con.execute(
                "UPDATE catalog SET repo=?, release_date=COALESCE(?, release_date) "
                "WHERE source_id=? AND path=?",
                (repo, frozen, source_id, row["path"]),
            )


# --- command: genre (arcade genre from MAME catver.ini, joined on setname) -

# Raw-accessible mirror of the current catver.ini, maintained by AntoPISA
# (the progettoSNAPS author) and tracking the latest MAME. The old source
# (libretro's mame2003-plus copy) used MAME 0.78-era setnames, so ~70 rows
# with modern setnames (sf2hf, combatsc, mwalk, the PGM lineup, ...) had no
# genre. The cache is committed (like the MAD CSV) so a failed daily fetch
# still leaves export-web a last good copy.
CATVER_URL = "https://raw.githubusercontent.com/AntoPISA/MAME_SupportFiles/main/catver.ini/catver.ini"


def fetch_catver(refresh=False):
    """Return the catver.ini text, caching the download under data/cache/."""
    CACHEDIR.mkdir(parents=True, exist_ok=True)
    cache = CACHEDIR / "catver.ini"
    if cache.exists() and not refresh:
        return cache.read_text(encoding="utf-8", errors="ignore")
    log(f"  fetching catver.ini ...")
    text = http_get(CATVER_URL).decode("utf-8", errors="ignore")
    cache.write_text(text, encoding="utf-8")
    return text


# The site's genre vocabulary: fifteen player-facing labels derived from
# catver's "Genre / Subgenre" pairs. catver's top level alone was too coarse
# (every shooter under "Shooter", belt scrollers under "Platform" or
# "Fighter"), so the second level decides where it tells the styles apart.
# GENRE_BY_SUBGENRE pins the exact pairs that leave their top level's default;
# GENRE_BY_TOP maps everything else by top level; anything unlisted is Other.
GENRES = (
    "Shoot 'em up", "Run 'n gun", "Beat 'em up", "Fighting", "Platformer",
    "Arena shooter", "Fixed shooter", "Rail shooter", "Light gun", "Racing",
    "Maze", "Puzzle", "Sports", "Tabletop & quiz", "Other",
)
GENRE_BY_SUBGENRE = {
    "Fighter / Versus": "Fighting",
    "Fighter / Versus Co-op": "Fighting",
    "Maze / Fighter": "Beat 'em up",
    "Platform / Fighter": "Beat 'em up",
    "Platform / Shooter": "Run 'n gun",
    "Platform / Shooter Scrolling": "Run 'n gun",
    "Shooter / Walking": "Run 'n gun",
    "Shooter / 3rd Person": "Run 'n gun",
    "Shooter / Driving": "Run 'n gun",
    "Shooter / Driving Vertical": "Run 'n gun",
    "Shooter / Driving Horizontal": "Run 'n gun",
    "Shooter / Driving Diagonal": "Run 'n gun",
    "Shooter / Gallery": "Fixed shooter",
    "Shooter / Command": "Fixed shooter",
    "Shooter / Balloon Popping": "Fixed shooter",
    "Shooter / Versus": "Fixed shooter",
    "Shooter / Gun": "Light gun",
    "Shooter / Light Gun": "Light gun",
    "Shooter / Rifle": "Light gun",
    "Shooter / Field": "Arena shooter",
    "Shooter / Tank Driving": "Arena shooter",
    "Maze / Shooter Large": "Arena shooter",
    "Maze / Shooter Small": "Arena shooter",
    "Shooter / Flying (chase view)": "Rail shooter",
    "Shooter / Flying 1st Person": "Rail shooter",
    "Shooter / 1st Person": "Rail shooter",
    "Shooter / Driving (chase view)": "Rail shooter",
}
GENRE_BY_TOP = {
    # every other Shooter / * (Flying *, Misc. *) and Fighter / * (2D, 2.5D,
    # 3D, Vertical, Field) subgenre, including ones catver adds later
    "Shooter": "Shoot 'em up",
    "Fighter": "Beat 'em up",
    "Platform": "Platformer",
    "Climbing": "Platformer",
    "Maze": "Maze",
    "Driving": "Racing",
    "Puzzle": "Puzzle",
    "Ball & Paddle": "Puzzle",
    "Sports": "Sports",
    "Tabletop": "Tabletop & quiz",
    "Quiz": "Tabletop & quiz",
}
# catver's old top-level names, as stored in catalog.genre by builds before
# the vocabulary above: translated on the way out so a stale row still shows
# a current label until the next `genre` pass rewrites it.
LEGACY_GENRE = dict(GENRE_BY_TOP, **{
    "Gambling": "Other", "Slot Machine": "Other", "Multiplay": "Other",
    "MultiGame": "Other", "Misc.": "Other", "Game Console": "Other",
    "Utilities": "Other", "Pinball": "Other", "Handheld": "Other", "System": "Other",
})


def catver_category(value):
    """A catver [Category] value stripped to its bare 'Genre / Subgenre':
    without the 'TTL * ' prefix current catver puts on discrete-logic games,
    the meaningless 'Arcade / ' parent it files pinball-style games under,
    and the '* Mature *' suffix (parse_catver_mature reads that one)."""
    v = value.strip()
    if v.endswith("* Mature *"):
        v = v[:-len("* Mature *")].strip()
    if v.startswith("TTL * "):
        v = v[len("TTL * "):]
    if v.startswith("Arcade / "):
        v = v[len("Arcade / "):]
    return v.strip()


def genre_label(value):
    """The site genre for a catver [Category] value ('' for an empty one)."""
    v = catver_category(value)
    if not v:
        return ""
    if v in GENRE_BY_SUBGENRE:
        return GENRE_BY_SUBGENRE[v]
    top = re.split(r"[/-]", v)[0].strip()
    return GENRE_BY_TOP.get(top, "Other")


def parse_catver(text):
    """Parse the [Category] section into {setname_lower: site_genre}, with
    each 'Genre / Subgenre' value mapped through genre_label."""
    cats = {}
    section = None
    for line in text.splitlines():
        if line.startswith("["):
            section = line.strip("[]")
            continue
        if section == "Category" and "=" in line:
            k, v = line.split("=", 1)
            g = genre_label(v)
            if g:
                cats[k.strip().lower()] = g
    return cats


# The MAME arcade DAT (cached by the image pipeline) carries year, manufacturer
# and cloneof per setname for every arcade machine — a far richer, newer source
# than catver. We mine it to (a) fill arcade rows whose MRA shipped no year /
# manufacturer and (b) supply the parent setname so clone rows can inherit a
# parent's genre/year/manufacturer. Loaded lazily, guarded: on a fresh checkout
# the DAT may not be cached yet, in which case these fills simply no-op.
MAME_DAT = CACHEDIR / "MAME_arcade.dat"
# The DAT is 71 MB and gitignored, so it's absent on CI. We derive a slim
# {setname: year/manufacturer/parent/desc} map from it and commit that (0.5 MB
# gzipped) so the daily build has the same data. Regenerated locally via
# `mame-meta` whenever a new DAT is dropped (the raw DAT is a manual local pass).
MAME_META_GZ = CACHEDIR / "mame_meta.json.gz"
_DAT_MACHINE = re.compile(r'<machine\s+name="([^"]+)"([^>]*)>(.*?)</machine>', re.S)


def parse_dat_meta(txt):
    """{setname_lower: {'year','manufacturer','parent','desc'}} from DAT XML text."""
    import html
    meta = {}
    for m in _DAT_MACHINE.finditer(txt):
        name, attrs, body = m.group(1).lower(), m.group(2), m.group(3)
        co = re.search(r'cloneof="([^"]+)"', attrs)
        yr = re.search(r"<year>([^<]*)</year>", body)
        mf = re.search(r"<manufacturer>([^<]*)</manufacturer>", body)
        de = re.search(r"<description>([^<]*)</description>", body)
        meta[name] = {
            "year": (yr.group(1).strip() if yr and yr.group(1).strip() not in ("", "????") else ""),
            "manufacturer": (html.unescape(mf.group(1)).strip() if mf else ""),
            "parent": (co.group(1).lower() if co else None),
            "desc": (html.unescape(de.group(1)).strip() if de else ""),
        }
    return meta


def load_arcade_dat_meta():
    """{setname_lower: {'year','manufacturer','parent','desc'}} for arcade fills.

    Prefers the raw DAT when cached locally (always current); else falls back to
    the committed derived artifact so CI has the same data. {} if neither exists."""
    if MAME_DAT.exists():
        return parse_dat_meta(MAME_DAT.read_text(encoding="utf-8", errors="ignore"))
    if MAME_META_GZ.exists():
        import gzip
        return json.loads(gzip.decompress(MAME_META_GZ.read_bytes()).decode("utf-8"))
    return {}


def _norm_arcade_title(s):
    """Normalize a title/description for setname reverse-matching: drop any
    parentheticals (region/rev/board qualifiers) and keep only alphanumerics."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\s*\([^)]*\)", "", s or "").lower())


def build_dat_desc_index(dat):
    """{normalized_description: setname} for recovering a setname from a title
    when no join key exists (e.g. coinop/libretro rows). Prefers the parent set
    when several region/rev variants share a normalized description — they all
    carry the same year/manufacturer, so the choice only affects the join key."""
    index = {}
    for sn, e in (dat or {}).items():
        key = _norm_arcade_title(e.get("desc", ""))
        if not key:
            continue
        if key not in index or e.get("parent") is None:
            index[key] = sn
    return index


def cmd_mame_meta(args):
    """Derive the committed mame_meta.json.gz from the local raw MAME DAT."""
    import gzip
    if not MAME_DAT.exists():
        log(f"mame-meta: {MAME_DAT} not found — nothing to derive (raw DAT is a local pass).")
        return
    meta = parse_dat_meta(MAME_DAT.read_text(encoding="utf-8", errors="ignore"))
    blob = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    MAME_META_GZ.write_bytes(gzip.compress(blob, mtime=0))
    log(f"mame-meta: wrote {MAME_META_GZ} ({len(meta)} machines, {MAME_META_GZ.stat().st_size/1048576:.1f} MB gz)")


def load_manifest_setnames():
    """{display_title: setname} from the image manifest. Many backfilled arcade
    rows have a setname only here (resolved by the image pipeline), not in
    catalog.setname, so this recovers genre/manufacturer/year for them. {} if absent."""
    mf = CACHEDIR / "image_manifest.json"
    if not mf.exists():
        return {}
    data = json.loads(mf.read_text(encoding="utf-8"))
    return {e["title"]: e["setname"] for e in data if e.get("setname")}


def local_catver():
    """catver genre map from the local cache only (no network); {} if absent."""
    cache = CACHEDIR / "catver.ini"
    if not cache.exists():
        return {}
    return parse_catver(cache.read_text(encoding="utf-8", errors="ignore"))


def genre_for(setname, cats, dat):
    """Site genre for a setname: a GENRE_OVERRIDES pin on the set or its DAT
    parent first, else catver's category for the set, else its parent's."""
    if not setname:
        return ""
    sl = setname.lower()
    parent = (dat.get(sl) or {}).get("parent")
    if sl in GENRE_OVERRIDES:
        return GENRE_OVERRIDES[sl]
    if parent in GENRE_OVERRIDES:
        return GENRE_OVERRIDES[parent]
    g = cats.get(sl)
    if g:
        return g
    return cats.get(parent, "") if parent else ""


def cmd_genre(args):
    con = connect()
    cats = parse_catver(fetch_catver(refresh=True))
    dat = load_arcade_dat_meta()
    log(f"genre: {len(cats)} setname->genre entries from catver.ini"
        + (f"; {len(dat)} DAT machines for parent fallback" if dat else ""))
    rows = con.execute(
        "SELECT source_id, path, setname, title FROM catalog WHERE system='arcade' AND setname IS NOT NULL"
    ).fetchall()
    n = 0
    for row in rows:
        # rewrite every row, so a label from an earlier vocabulary or a set
        # catver has since dropped never lingers in the committed DB
        g = genre_for(row["setname"], cats, dat) or arcade_genre(row["setname"], row["title"])
        con.execute(
            "UPDATE catalog SET genre=? WHERE source_id=? AND path=?",
            (g or None, row["source_id"], row["path"]),
        )
        n += bool(g)
    con.commit()
    con.close()
    log(f"  joined {n}/{len(rows)} arcade titles (with a setname) to a genre")


# --- command: mad (arcade metadata from the MiSTer Arcade Database) --------

# Toryalai1's MiSTer Arcade Database, joined on MAME setname: rotation, flip,
# resolution, players, controls. The source CSV on main, NOT the compiled
# mad_db.json.zip — the compiled db drops rotation from nearly every entry
# (8 of ~1965 carry it), while the CSV has it for all rows.
MAD_URL = ("https://raw.githubusercontent.com/Toryalai1/MiSTer_ArcadeDatabase"
           "/main/ArcadeDatabase.csv")

_MAD_ROTATION = {
    "horizontal": "Horizontal", "horizontal (180)": "Horizontal (180)",
    "vertical (cw)": "Vertical (CW)", "vertical (ccw)": "Vertical (CCW)",
}


def fetch_mad(refresh=False):
    """Return the MAD CSV text, caching the download under data/cache/."""
    CACHEDIR.mkdir(parents=True, exist_ok=True)
    cache = CACHEDIR / "ArcadeDatabase.csv"
    if cache.exists() and not refresh:
        return cache.read_text(encoding="utf-8", errors="ignore")
    log(f"  fetching ArcadeDatabase.csv (MAD) ...")
    text = http_get(MAD_URL).decode("utf-8", errors="ignore")
    cache.write_text(text, encoding="utf-8")
    return text


def parse_mad(text):
    """{setname_lower: {rot,res,plr,ctl,spc,flip,reg}} — display-ready values.

    The CSV vocabulary is uneven ('n-a'/'' blanks, '15 kHz' vs '15kHz',
    'trackball' vs 'Trackball'), so values are normalized here once; the
    export and site use them verbatim. Absent fields are omitted entirely.
    """
    import csv, io
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        sn = (r.get("setname") or "").strip().lower()
        if not sn or sn in out:  # a few dupe setnames — first row wins
            continue
        def val(k):
            v = (r.get(k) or "").strip()
            return "" if v.lower() == "n-a" else v
        e = {}
        rot = val("rotation").lower()
        if rot:
            e["rot"] = _MAD_ROTATION.get(rot, rot.title())
        res = val("resolution").replace(" ", "")
        if res:
            e["res"] = res
        if val("players"):
            e["plr"] = val("players")
        # Preserve an explicit zero separately from a missing count. The numeric
        # field is for filtering; ctl remains readable by existing clients.
        move, btn = val("move_inputs"), val("num_buttons")
        ctl = [move] if move else []
        if btn.isdigit():
            e["buttons"] = int(btn)
            ctl.append(btn + (" button" if btn == "1" else " buttons"))
        if ctl:
            e["ctl"] = " · ".join(ctl)
        spc = val("special_controls")
        if spc:
            e["spc"] = spc[0].upper() + spc[1:]
        # blank flip = unverified (leave the cell empty); an explicit 'no'
        # is a verified result and worth showing distinctly from unknown
        flip = val("flip").lower()
        if flip == "yes":
            e["flip"] = "Yes"
        elif flip == "no":
            e["flip"] = "No"
        # region of this ROM set (World/Japan/USA/...); ~99% populated and clean.
        # Capitalize the first letter so the odd lowercase value ('bootleg')
        # matches the rest; the vocabulary is otherwise display-ready.
        reg = val("region")
        if reg:
            e["reg"] = reg[0].upper() + reg[1:]
        if e:
            out[sn] = e
    return out


def local_mad():
    """MAD metadata map from the local cache only (no network); {} if absent."""
    cache = CACHEDIR / "ArcadeDatabase.csv"
    if not cache.exists():
        return {}
    return parse_mad(cache.read_text(encoding="utf-8", errors="ignore"))


def mad_for(setname, mad, dat):
    """MAD entry for a setname, falling back to its DAT parent's entry."""
    if not setname:
        return {}
    sl = setname.lower()
    e = mad.get(sl)
    if e:
        return e
    parent = (dat.get(sl) or {}).get("parent")
    return mad.get(parent, {}) if parent else {}


def cmd_mad(args):
    mad = parse_mad(fetch_mad(refresh=True))
    log(f"mad: {len(mad)} setname->metadata entries from ArcadeDatabase.csv")


# --- command: patches (Arcade Patches fan patches, per-row enrichment) -------

# Fan patches for arcade games by strygo, published at https://arcadepatches.com
# (Arcade Patches, repo github.com/strygo/arcade-patches; listing approved by
# the author in his issue #5). Credit "Arcade Patches (strygo)" wherever shown.
# This is an ENRICHMENT, never a Source: patches ship as build-it-yourself kits,
# not through update_all, so they add no rows, events, feed items or dates. Each
# patch attaches to every arcade row of its base game (MAME parent of the
# patched base set) as a `pt` list, and its new setnames join `family_sets` so
# the on-device app files a built patch MRA as a version of that game.
ARCADE_PATCHES_URL = ("https://raw.githubusercontent.com/strygo/arcade-patches/"
                      "master/data/patches.json")
ARCADE_PATCHES_CACHE = CACHEDIR / "arcade_patches.json"  # committed: CI's last good copy
ARCADE_PATCHES_SITE = "https://arcadepatches.com/"
# Entries whose base MAME set is not in the structured fields (`set` missing or
# a placeholder dash, and no builds[].mame_set). Read off each entry's romset
# requirements on 2026-10-14. Keyed on slug; value = base setname.
ARCADE_PATCHES_BASE_PINS = {
    "final-fight-ex": "ffight",   # needs the ffight/ffightu/ffightj romsets
    "vsav-arrange": "vsavj",      # PS2 Arrange backport, built from vsavj + vsav2
    "vsav2-arrange": "vsav2",
    "vhunt2-arrange": "vhunt2",
}
# Projects covering many games (one patch, many rows). ng-plus is skipped: its
# Neo Geo cartridge games are not individual rows on the tracker.
ARCADE_PATCHES_PROJECTS = ("cps-plus",)


def fetch_arcade_patches():
    """Refresh the committed patches.json copy. Keeps the last good copy on any
    fetch or schema failure; never raises."""
    try:
        doc = json.loads(http_get(ARCADE_PATCHES_URL).decode("utf-8"))
        if not isinstance(doc.get("patches"), list) or not isinstance(doc.get("projects"), list):
            raise ValueError("unexpected schema (patches/projects not lists)")
        if not arcade_patch_entries(doc):
            raise ValueError("no usable patch entries")
    except Exception as e:  # noqa: BLE001 - fail-soft by design
        log(f"patches: fetch failed ({e}); keeping the last good copy")
        return False
    CACHEDIR.mkdir(parents=True, exist_ok=True)
    ARCADE_PATCHES_CACHE.write_text(json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True),
                                    encoding="utf-8")
    return True


def local_arcade_patches():
    """The committed patches.json copy, or {} when absent/unreadable."""
    try:
        return json.loads(ARCADE_PATCHES_CACHE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _patch_type(p):
    """One of translation / restoration / enhanced / arrange."""
    section = (p.get("section") or "").lower()
    if section == "enhanced":
        return "enhanced"
    if section == "arrangements":
        return "arrange"
    words = f"{p.get('subtitle') or ''} {p.get('patch_kind') or ''}".lower()
    return "translation" if "translation" in words else "restoration"


def _is_setname(s):
    return isinstance(s, str) and re.fullmatch(r"[a-z0-9_]+", s.strip().lower()) is not None


def arcade_patch_entries(doc):
    """[(entry, [base sets], [patched setnames])] for usable entries: not
    hidden, not in development, not hardware articles, MiSTer-deliverable."""
    out = []
    for p in (doc or {}).get("patches") or []:
        if not isinstance(p, dict) or not p.get("slug") or p.get("hidden"):
            continue
        if (p.get("status") or "") == "in-development" or (p.get("section") or "") == "hardware":
            continue
        # NAOMI GD-ROM patches (sfz3ugd) have no MiSTer MRA or kit
        if "chd_patch" in p or "naomi" in (p.get("hardware") or "").lower():
            continue
        builds = [b for b in p.get("builds") or [] if isinstance(b, dict)]
        bases = []
        if _is_setname(p.get("set")):
            bases.append(p["set"].strip().lower())
        bases += [b["mame_set"].strip().lower() for b in builds if _is_setname(b.get("mame_set"))]
        if not bases and p["slug"] in ARCADE_PATCHES_BASE_PINS:
            bases.append(ARCADE_PATCHES_BASE_PINS[p["slug"]])
        new = []
        mra = p.get("mra") if isinstance(p.get("mra"), dict) else {}
        if _is_setname(mra.get("setname")):
            new.append(mra["setname"].strip().lower())
        new += [b["hbmame_set"].strip().lower() for b in builds if _is_setname(b.get("hbmame_set"))]
        if bases:
            out.append((p, bases, new))
    for p in (doc or {}).get("projects") or []:
        if not isinstance(p, dict) or p.get("slug") not in ARCADE_PATCHES_PROJECTS or p.get("hidden"):
            continue
        for cov in p.get("coverage") or []:
            sets = [s.strip().lower() for s in str((cov or {}).get("sets") or "").split(",")
                    if _is_setname(s)]
            if sets:
                # covered sets are join candidates; the non-MAME ones (ffightus01,
                # sfa2g, ...) are strygo's own builds and join family_sets
                out.append((p, sets, sets))
    return out


def build_arcade_patches(doc, meta):
    """{family_root: ([pt objects], {extra setnames})} from patches.json."""
    by_root = {}
    for p, bases, new in arcade_patch_entries(doc):
        roots = {arcade_family(b, meta) for b in bases} - {""}
        if not roots:
            continue
        is_proj = p.get("slug") in ARCADE_PATCHES_PROJECTS
        obj = {
            "t": _patch_type(p),
            "n": str(p.get("title") or "").strip(),
            "s": "" if is_proj else str(p.get("subtitle") or "").strip(),
            "v": str(p.get("version") or "").strip(),
            "d": str(p.get("date") or "").strip()[:10],
            "u": f"{ARCADE_PATCHES_SITE}{p['slug']}/",
            "sn": "" if is_proj else (new[0] if new else ""),
        }
        for root in roots:
            pts, extra = by_root.setdefault(root, ([], set()))
            if obj not in pts:
                pts.append(obj)
            extra.update(s for s in new if s not in meta)
    for pts, _ in by_root.values():
        pts.sort(key=lambda o: o["n"].lower())
        pts.sort(key=lambda o: o["d"], reverse=True)
    return by_root


def attach_arcade_patches(data, meta, doc=None):
    """Stamp `pt` on arcade rows and add patched setnames to `family_sets`."""
    by_root = build_arcade_patches(local_arcade_patches() if doc is None else doc, meta)
    n = 0
    for d in data:
        if d.get("base") != "Arcade" or not d.get("sn"):
            continue
        hit = by_root.get(d.get("family") or arcade_family(d["sn"], meta))
        if not hit:
            continue
        pts, extra = hit
        d["pt"] = [dict(o) for o in pts]
        have = set(d.get("family_sets") or [])
        add = {s for s in extra if s not in have and s != d["sn"]}
        if add:
            d["family_sets"] = sorted(have | add)
        n += 1
    log(f"patches: {n} arcade rows carry Arcade Patches entries")
    return n


def attach_same_game_groups(data, meta):
    """Stamp `g` on arcade rows that are one game shipped on several cores,
    so the site can fold them under one umbrella row. Same game = same MAME
    setname, or same one-hop MAME parent AND same punctuation-insensitive name,
    preserving meaningful title pins just as the labeler does. Family alone
    would merge G-LOC with its R360 clone; name alone would merge unrelated
    games. A group must span two distinct (source, core) pairs:
    a single core listing two revisions of one set (Asteroids Deluxe green and
    orange, Kickle Cubicle and Meikyu Jima) is a deliberate variant listing,
    not a game on several cores. `g` is the shared parent setname; two groups
    under one parent get distinct title slugs. Deterministic
    from sorted inputs, so data.json bytes do not churn between quiet runs."""
    def root(sn):
        return (meta.get(sn) or {}).get("parent") or sn
    rows = sorted((d for d in data if d.get("base") == "Arcade" and d.get("sn")),
                  key=lambda d: (d["sn"].lower(), d.get("src") or "", d.get("core") or "",
                                 d["title"]))
    parent = list(range(len(rows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen = {}
    for i, d in enumerate(rows):
        sn = d["sn"].lower()
        for key in _arcade_title_game_keys(d.get("mt") or d["title"], sn, meta):
            j = seen.setdefault(key, i)
            if j != i:
                parent[find(i)] = find(j)
    groups = {}
    for i, d in enumerate(rows):
        groups.setdefault(find(i), []).append(d)
    kept = []
    for grp in groups.values():
        if len(grp) < 2 or len({(d.get("src"), d.get("core")) for d in grp}) < 2:
            continue
        kept.append((root(grp[0]["sn"].lower()), grp))
    by_root = Counter(r for r, _ in kept)
    # Keep established identifiers wherever their old raw-title slug is unique.
    # Full pinned names can split groups whose raw titles are identical; their
    # IDs must preserve that distinction too, or the browser merges them again.
    proposed = []
    for r, grp in sorted(kept, key=lambda t: (t[0], t[1][0]["sn"].lower())):
        g = r
        if by_root[r] > 1:
            base = _arcade_base(grp[0].get("mt") or grp[0]["title"]).casefold()
            g = r + "-" + re.sub(r"[^a-z0-9]+", "-", base).strip("-")
        proposed.append((r, g, grp))
    counts = Counter(g for _, g, _ in proposed)
    used = {g for g, count in counts.items() if count == 1}
    n = 0
    for r, g, grp in proposed:
        if counts[g] > 1:
            first = grp[0]
            sn = first["sn"].lower()
            name = _arcade_identity_title(first.get("mt") or first["title"], sn)
            slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or sn
            g = r + "-" + slug
            if g in used:
                stem = g + "-" + sn
                g, suffix = stem, 2
                while g in used:
                    g = f"{stem}-{suffix}"
                    suffix += 1
            used.add(g)
        for d in grp:
            d["g"] = g
        n += len(grp)
        log("  same-game group: " + g + " = " +
            ", ".join(f"{d['title']} [{d.get('src')}/{d.get('core')}]" for d in grp))
    log(f"same-game groups: {len(kept)} games on several cores, {n} rows carry g")
    return len(kept)


def cmd_patches(args):
    if fetch_arcade_patches():
        log(f"patches: {len(arcade_patch_entries(local_arcade_patches()))} usable entries "
            "cached from Arcade Patches")


# --- command: specs (provisional arcade specs for rows not yet in MAD) -----

# libretro's mame2003-plus listxml (same host as catver) carries orientation,
# players, control type and button count per game — enough to fill blank
# Rotation/Players/Controls/Special cells for brand-new arcade titles MAD hasn't
# catalogued yet. Values are shown grayed (provisional) and MAD overwrites them
# the moment it catches up. Only ~22 MB, so we derive a slim gz and commit that
# (like mame_meta.json.gz). Current MAME supplements the legacy data; reviewed
# native signal classes and explicit MRA specs fill additional gaps. Flip
# remains MAD-only. Never derive a scan class from MAME's presentation raster.
SPECS_URL = ("https://raw.githubusercontent.com/libretro/mame2003-plus-libretro"
             "/master/metadata/mame2003-plus.xml")
SPECS_GZ = CACHEDIR / "mame2003_specs.json.gz"
CURRENT_SPECS_GZ = CACHEDIR / "mame_current_specs.json.gz"
MRA_SPECS_JSON = CACHEDIR / "mra_specs.json"
REVIEWED_SPECS_JSON = DATA / "provisional_specs.json"
# Cited as the source of a hand-pinned provisional value (arcade_specs_pin).
PIN_SOURCE = "https://github.com/matijaerceg/misterzine/blob/main/misterzine.py"
_SPECS_GAME = re.compile(r'<game\s+name="([^"]+)"[^>]*>(.*?)</game>', re.S)
# movement controls -> the "move" half of the Controls cell (parse_mad's format)
_SPECS_MOVE = {
    "joy2way": "2-way", "joy4way": "4-way", "joy8way": "8-way",
    "doublejoy2way": "Double 2-way", "doublejoy4way": "Double 4-way",
    "doublejoy8way": "Double 8-way", "vjoy2way": "2-way", "stick": "Analog",
}
# non-joystick controls -> Special Controls cell
_SPECS_SPECIAL = {
    "dial": "Dial", "paddle": "Paddle", "trackball": "Trackball",
    "lightgun": "Lightgun", "pedal": "Pedal",
}


def parse_specs(text):
    """{setname_lower: {rot,plr,ctl,spc}} from mame2003-plus.xml, display-ready
    in the same vocabulary parse_mad emits so provisional cells read identically."""
    out = {}
    for g in _SPECS_GAME.finditer(text):
        name, body = g.group(1).lower(), g.group(2)
        if name in out:
            continue
        e = {}
        o = re.search(r'orientation="([^"]+)"', body)
        if o:
            ori = o.group(1).lower()
            if ori == "vertical":
                e["rot"] = "Vertical"
            elif ori == "horizontal":
                e["rot"] = "Horizontal"
        inp = re.search(r"<input([^>]*)>", body)
        if inp:
            ia = inp.group(1)
            pl = re.search(r'players="(\d+)"', ia)
            if pl and pl.group(1) != "0":
                e["plr"] = pl.group(1)
            ct = re.search(r'control="([^"]+)"', ia)
            control = ct.group(1).lower() if ct else ""
            move = _SPECS_MOVE.get(control, "")
            if control in _SPECS_SPECIAL:
                e["spc"] = _SPECS_SPECIAL[control]
            bt = re.search(r'buttons="(\d+)"', ia)
            ctl = [move] if move else []
            if bt:
                n = bt.group(1)
                e["buttons"] = int(n)
                ctl.append(n + (" button" if n == "1" else " buttons"))
            if ctl:
                e["ctl"] = " · ".join(ctl)
        if e:
            out[name] = e
    return out


def local_specs():
    """Merge committed sources offline; reviewed values take precedence."""
    import gzip
    legacy = json.loads(gzip.decompress(SPECS_GZ.read_bytes())) if SPECS_GZ.exists() else {}
    current = json.loads(gzip.decompress(CURRENT_SPECS_GZ.read_bytes()))["specs"] if CURRENT_SPECS_GZ.exists() else {}
    out = {}
    for sn in legacy.keys() | current.keys():
        old = {**legacy[sn], "_source": SPECS_URL} if sn in legacy else {}
        # Rotation is a hardware fact, not an input description: where the two
        # MAME generations disagree it is because 0.78 mislabelled a set that
        # has since been split or re-dumped (Afega shipped horizontal AND
        # vertical builds of the same game under names 0.78 assigned the other
        # way round). Current MAME wins on `rot` whenever it has the setname.
        # The overruled value is kept for the export diagnostic: each one is
        # either a MAME correction we want to have noticed, or a parse bug.
        superseded = None
        if (current.get(sn) or {}).get("rot"):
            dropped = old.pop("rot", None)
            if dropped and dropped != current[sn]["rot"]:
                superseded = dropped
        # Supplement existing provisional descriptions rather than replacing
        # them wholesale with generic emulator input layouts. Corrections are
        # reviewed explicitly; current MAME resolves new names and omissions.
        out[sn] = {**merge_specs(current.get(sn), old), "_legacy": old}
        if superseded:
            out[sn]["_rot_superseded"] = superseded
    if REVIEWED_SPECS_JSON.exists():
        for group in json.loads(REVIEWED_SPECS_JSON.read_text(encoding="utf-8"))["groups"]:
            for sn in group["setnames"]:
                previous = out.get(sn, {}).get("_reviewed", {})
                reviewed = {**previous, **group["values"], "_sources": {
                    **previous.get("_sources", {}),
                    **{k: "\n".join(group["sources"]) for k in group["values"]}}}
                out[sn] = {**merge_specs(out.get(sn), reviewed), "_reviewed": reviewed,
                           "_legacy": out.get(sn, {}).get("_legacy", {})}
    # Vector monitor: only current MAME says so, and merge_specs keeps FIELDS
    # alone, so it is stamped on after every merge above.
    for sn, entry in current.items():
        if entry.get("vec") and sn in out:
            out[sn]["vec"] = True
    return out


def local_mra_specs():
    return json.loads(MRA_SPECS_JSON.read_text(encoding="utf-8")) if MRA_SPECS_JSON.exists() else {}


# mame2003-plus values that contradict the current MAME driver source (0.78-era
# data predates later input research). Hand-verified against the driver named in
# the comment; still provisional (gray, MAD-wins), so they self-heal like the
# rest. Issue #8.
SPECS_CORRECTIONS = {
    "godzilla": {"plr": "2 (simultaneous)", "ctl": "8-way · 3 buttons", "buttons": 3},  # legionna.cpp: 2P, B1-B3
    "nibbler":  {"ctl": "4-way · 0 buttons", "buttons": 0},  # snk6502.cpp: PORT_4WAY, no buttons
    "sasuke":   {"ctl": "2-way · 1 button", "buttons": 1},   # snk6502.cpp: PORT_MODIFY drops B2
    "satansat": {"ctl": "2-way · 2 buttons", "buttons": 2},  # snk6502.cpp: PORT_2WAY + B1/B2
}


def specs_for(setname, specs, dat):
    """Provisional-specs entry for a setname, falling back to its DAT parent's."""
    if not setname:
        return {}
    sl = setname.lower()
    e = specs.get(sl)
    if not e:
        parent = (dat.get(sl) or {}).get("parent")
        e = specs.get(parent, {}) if parent else {}
    fix = SPECS_CORRECTIONS.get(sl)
    if fix:
        driver = "seibu/legionna.cpp" if sl == "godzilla" else "snk/snk6502.cpp"
        reviewed = {**fix, "_source": "https://github.com/mamedev/mame/blob/master/src/mame/" + driver}
        return {**merge_specs(e, reviewed), "_reviewed": reviewed,
                **({"vec": True} if e.get("vec") else {})}
    return e


def cmd_specs(args):
    import gzip
    CACHEDIR.mkdir(parents=True, exist_ok=True)
    # Independent refreshes: an outage at one host must not prevent the other.
    errors = []
    try:
        specs = parse_specs(http_get(SPECS_URL).decode("utf-8", errors="ignore"))
        if not specs:
            raise ValueError("empty legacy specs response")
        blob = json.dumps(specs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        SPECS_GZ.write_bytes(gzip.compress(blob, mtime=0))
        log(f"specs: {len(specs)} legacy MAME entries")
    except Exception as exc:
        errors.append(f"legacy MAME: {exc}")
    try:
        release = gh_api("/repos/mamedev/mame/releases/latest")
        tag = release["tag_name"]
        cached = json.loads(gzip.decompress(CURRENT_SPECS_GZ.read_bytes())) if CURRENT_SPECS_GZ.exists() else {}
        if cached.get("release") != tag or cached.get("schema") != 2:  # 2: adds `vec`
            asset = next(a for a in release["assets"] if a["name"] == tag + "lx.zip")
            log(f"  fetching official {tag} listxml ...")
            with zipfile.ZipFile(BytesIO(http_get(asset["browser_download_url"]))) as archive:
                with archive.open(next(n for n in archive.namelist() if n.endswith(".xml"))) as xml:
                    specs = parse_current_specs(xml, tag)
            if len(specs) < 1000:
                raise ValueError("incomplete current MAME specs response")
            blob = json.dumps({"schema": 2, "release": tag, "specs": specs}, ensure_ascii=False,
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
            CURRENT_SPECS_GZ.write_bytes(gzip.compress(blob, mtime=0))
            log(f"specs: {len(specs)} current MAME entries")
        else:
            log(f"specs: {tag} already cached")
    except Exception as exc:
        errors.append(f"current MAME: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors) + "; retained existing caches")


# --- command: export ------------------------------------------------------

def cmd_export(args):
    con = connect()
    EXPORTDIR.mkdir(parents=True, exist_ok=True)
    join_optin_db_rows(con)
    con.commit()

    # full catalog (deduped by normalized title, preferring rows with a release date)
    rows = [dict(r) for r in con.execute("SELECT * FROM catalog").fetchall()]
    shipped_rbfs = _shipped_rbf_index(con)
    rows = [r for r in rows if _source_row_visible(r, shipped_rbfs)]
    projects = verified_project_links(con, rows, shipped_rbfs)
    for r in rows:
        if (r["source_id"], r["path"]) in projects:
            r["repo"] = projects[r["source_id"], r["path"]]
    (EXPORTDIR / "catalog.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")

    arcade = [r for r in rows if r["system"] == "arcade"]
    # dedupe arcade across sources by normalized title
    best = {}
    for r in arcade:
        k = norm_key(r["title"])
        cur = best.get(k)
        score = (1 if r.get("release_date") else 0, 1 if r.get("year") else 0)
        if cur is None or score > cur[0]:
            best[k] = (score, r)
    arcade_unique = sorted((v[1] for v in best.values()),
                           key=lambda r: (r.get("release_date") or "9999", r["title"]))
    (EXPORTDIR / "arcade.json").write_text(json.dumps(arcade_unique, indent=2), encoding="utf-8")

    # timeline of dated events, newest first
    events = [dict(r) for r in con.execute(
        "SELECT * FROM events ORDER BY ts DESC, source_id").fetchall()]
    visible_ongo = {(r["source_id"], r["path"]) for r in rows if r["source_id"] == "ongo"}
    events = [e for e in events if e["source_id"] != "ongo" or
              (e["source_id"], e["path"]) in visible_ongo]
    with (EXPORTDIR / "timeline.jsonl").open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")

    # arcade release history derived from repos, newest debut first
    repo_rows = [dict(r) for r in con.execute(
        "SELECT * FROM arcade_repos ORDER BY first_commit DESC").fetchall()]
    (EXPORTDIR / "arcade_release_history.json").write_text(
        json.dumps(repo_rows, indent=2), encoding="utf-8")

    con.close()
    log(f"exports written to {EXPORTDIR}")
    log(f"  catalog.json: {len(rows)} rows")
    log(f"  arcade.json: {len(arcade_unique)} unique arcade titles")
    log(f"  arcade_release_history.json: {len(repo_rows)} cores with real dates")
    log(f"  timeline.jsonl: {len(events)} dated events")


# --- command: export-web (static site for GitHub Pages) -------------------

# Arcade rows that are BIOS/placeholders, not games — excluded from the site.
# Keyed by MAME setname. The IGS "PGM" entry is just the PGM motherboard BIOS.
# `ngp` is the NeoGeo Pocket system BIOS: Jotego ships its NGP core both as
# _Console/NeoGeoPocket.rbf and a redundant _Arcade/NeoGeo Pocket.mra (same repo,
# a handheld console, not an arcade game — its only "screenshot" is a blank boot
# screen). Drop the arcade duplicate; the console .rbf row is the canonical one.
ARCADE_EXCLUDE_SETNAMES = {"pgm", "ngp"}

# an optional letter marks a same-day rebuild (decoryah's metro_20261018c,
# PGM2_20261017e); without it the core name kept the date, so every rebuild
# read as a brand-new core instead of a new build of the same one
_CORE_DATE_RE = re.compile(r"_(20\d{6})[a-z]?\b")

# Pretty base label per catalog `system` value.
_BASE_LABEL = {"arcade": "Arcade", "console": "Console", "computer": "Computer", "other": "Other"}

# Hardware maker per console core (keyed by core_name). Console cores have no MRA
# XML, so manufacturer isn't auto-derived; these are the original console makers.
CONSOLE_MANUFACTURER = {
    "NES": "Nintendo", "SNES": "Nintendo", "N64": "Nintendo", "Gameboy": "Nintendo",
    "Gameboy2P": "Nintendo", "GBA": "Nintendo", "GBA2P": "Nintendo", "SGB": "Nintendo",
    "PokemonMini": "Nintendo", "GameAndWatch": "Nintendo", "GnW": "Nintendo",
    "VirtualBoy": "Nintendo",
    "SMS": "Sega", "GameGear2P": "Sega", "MegaDrive": "Sega", "MegaCD": "Sega",
    "S32X": "Sega", "Saturn": "Sega",
    "Atari5200": "Atari", "Atari7800": "Atari", "AtariLynx": "Atari", "Jaguar": "Atari",
    "NeoGeo": "SNK", "NeoGeoPocket": "SNK", "NeoGeoPocket-Color": "SNK", "NGPC": "SNK",
    "TurboGrafx16": "NEC",
    "PCFX": "NEC",
    "NGage": "Nokia",
    "NDS": "Nintendo",
    "Studio-II": "RCA",
    "PSX": "Sony",
    "3DO": "Panasonic",  # licensed standard (The 3DO Company); reference unit = Panasonic REAL FZ-1
    "CDi": "Philips",
    "Intellivision": "Mattel",
    "ColecoVision": "Coleco",
    "Odyssey2": "Magnavox",
    "ChannelF": "Fairchild",
    "Astrocade": "Bally",
    "Arcadia": "Emerson",
    "Vectrex": "GCE",
    "WonderSwan": "Bandai", "Super_Vision_8000": "Bandai",
    "SuperVision": "Watara",
    "SCV": "Epoch",
    "CreatiVision": "VTech",
    "Casio_PV-1000": "Casio", "Loopy": "Casio",
    "SuperAcan": "Funtech",  # Funtech Entertainment, Taiwan (UMC subsidiary)
    "VC4000": "Interton",
    "AdventureVision": "Entex",
    "Gamate": "Bit Corporation",
    "AY-3-8500": "General Instrument",
    "MyVision": "Nichibutsu",
    "BBCBridgeCompanion": "BBC Enterprises",
    "GameCom": "Tiger Electronics",
    "GameKing": "Timetop",  # designer/brand; built by Guangzhou Panyu Gaoming Electronics
    "PocketStation": "Sony",
    "Marty": "Fujitsu",
    # a home computer, but Distribution ships its rbf in _Console/
    "BasicMasterJr": "Hitachi",
}

# Hardware maker per computer core (keyed by core_name); same rationale as above.
# DIY/kit machines and obscure Eastern-bloc makers were web-verified.
COMPUTER_MANUFACTURER = {
    "C64": "Commodore", "C128": "Commodore", "C16": "Commodore", "VIC20": "Commodore",
    "PET2001": "Commodore", "Minimig": "Commodore",
    "Apple-I": "Apple", "Apple-II": "Apple", "Apple-III": "Apple", "Apple-IIgs": "Apple", "Apple-Lisa": "Apple", "NeXT": "NeXT", "NeXT-Color": "NeXT", "MacPlus": "Apple",
    "MacLC": "Apple", "MacSE30": "Apple", "MacQuadra800": "Apple", "MacIIcx": "Apple", "MacIIci": "Apple", "MacPPC7300": "Apple", "BandaiPippin": "Apple / Bandai",
    "ZX-Spectrum": "Sinclair", "ZX81": "Sinclair", "QL": "Sinclair",
    "ZXNext": "SpecNext", "SAMCoupe": "MGT", "TSConf": "TS-Labs",
    "AcornAtom": "Acorn", "AcornElectron": "Acorn", "BBCMicro": "Acorn", "Archie": "Acorn",
    "Amstrad": "Amstrad", "Amstrad-PCW": "Amstrad",
    "Atari800": "Atari", "AtariST": "Atari",
    "CoCo2": "Tandy", "CoCo3": "Tandy", "TRS-80": "Tandy", "Tandy1000": "Tandy",
    "AliceMC10": "Tandy / Matra",
    "PCXT": "IBM", "PCXT-EGA": "IBM", "PCAT-286": "IBM", "PCjr": "IBM", "IBMRS6K7248": "IBM",
    "PDP1": "DEC", "VT52": "DEC", "DECAlphaStation200": "DEC",
    "HP9K385": "Hewlett-Packard", "HP9K715": "Hewlett-Packard",
    "SharpMZ": "Sharp", "SharpMZ2500": "Sharp", "SharpX1": "Sharp", "X68000": "Sharp",
    "SonySMC777": "Sony",
    "Pasopia7": "Toshiba",
    "PC88": "NEC", "PC6001": "NEC", "PC8001": "NEC",
    "FM-7": "Fujitsu",
    "rmFmTownsIIMX": "Fujitsu",  # rmCores only; its own machine, not a build of a Distribution core
    "SGIIndy": "Silicon Graphics",
    "XL1200": "Symbolics",
    "Osborne": "Osborne",
    "Sun-2": "Sun Microsystems",
    "Sun-3": "Sun Microsystems",
    "SunSparcStation20": "Sun Microsystems",
    "Cray-XMP": "Cray Research",
    "COSMAC-VIP": "RCA",
    "3B1": "AT&T",  # UNIX PC (PC 7300 / 3B1); designed and built by Convergent Technologies
    "JR100": "Panasonic",  # sold as the National JR-100 in Japan (Matsushita)
    "BasicMasterJr": "Hitachi",  # also in CONSOLE_MANUFACTURER: Distribution files it under _Console/
    "BasicMasterL3": "Hitachi",
    "Ti994a": "Texas Instruments",
    "ColecoAdam": "Coleco", "Aquarius": "Mattel", "TomyTutor": "Tomy",
    "Casio_PV-2000": "Casio", "SC3000": "Sega", "SordM5": "Sord", "Svi328": "Spectravideo",
    "Laser310": "VTech", "Laser500": "VTech", "eg2000": "EACA", "RX78": "Bandai",
    "TatungEinstein": "Tatung", "MTX512": "Memotech", "Lynx48": "Camputers", "Oric": "Oric",
    "Jupiter": "Jupiter Cantab", "Enterprise": "Enterprise Computers", "VG5000": "Philips", "P2000T": "Philips", "EXL100": "Exelvision",
    "Interact": "Interact Electronics", "Altair8800": "MITS",
    "UK101": "Compukit", "EDSAC": "University of Cambridge",
    "MSX": "ASCII/Microsoft", "MSX1": "ASCII/Microsoft",
    "TK2000": "Microdigital",
    "MultiComp": "DIY (Grant Searle)",
    "Galaksija": "DIY (Yugoslavia)", "Homelab": "DIY (Hungary)", "Specialist": "DIY (Soviet)",
    "Ondra_SPO186": "Tesla", "PMD85": "Tesla", "IQ151": "ZPA",
    "BK0011M": "Elektronika", "Vector-06C": "Schetmash", "Apogee": "Soviet",
    "ORAO": "PEL Varaždin",
    "UKNC": "Elektronika",  # Elektronika MS 0511
    "Neon": "Kvant",  # Soyuz-Neon PK-11/16, small series at the Kvant plant, Zelenograd
    "VideoBrain": "Umtech",  # Umtech Inc., later renamed VideoBrain Computer Company
}

# Original-hardware release year per core (keyed by core_name). The year the real
# machine/console first shipped (not the MiSTer core). Obscure/Eastern-bloc years
# web-verified; a few modern DIY/clone cores and generic PC clones are left blank.
CORE_YEAR = {
    # consoles
    "NES": "1983", "SNES": "1990", "N64": "1996", "Gameboy": "1989", "Gameboy2P": "1989",
    "GBA": "2001", "GBA2P": "2001", "SGB": "1994", "PokemonMini": "2001",
    "GameAndWatch": "1980", "GnW": "1980", "VirtualBoy": "1995",
    "SMS": "1985", "GameGear2P": "1990", "MegaDrive": "1988", "MegaCD": "1991",
    "S32X": "1994", "Saturn": "1994",
    "Atari5200": "1982", "Atari7800": "1986", "AtariLynx": "1989", "Jaguar": "1993",
    "NeoGeo": "1990", "NeoGeoPocket": "1998", "NeoGeoPocket-Color": "1999", "NGPC": "1999",
    "TurboGrafx16": "1987", "PCFX": "1994", "NGage": "2003", "NDS": "2004", "PSX": "1994", "Studio-II": "1977",
    "3DO": "1993",  # Panasonic REAL FZ-1, Oct 1993
    "CDi": "1991", "Intellivision": "1979", "ColecoVision": "1982", "Odyssey2": "1978",
    "ChannelF": "1976", "Astrocade": "1978", "Arcadia": "1982", "Vectrex": "1982",
    "WonderSwan": "1999", "Super_Vision_8000": "1979", "SuperVision": "1992", "SCV": "1984",
    "CreatiVision": "1982", "Casio_PV-1000": "1983", "VC4000": "1978", "AdventureVision": "1982",
    "Gamate": "1990", "AY-3-8500": "1976", "MyVision": "1983", "BBCBridgeCompanion": "1985",
    "GameCom": "1997",  # Tiger game.com, US launch 1997-09-12
    "GameKing": "2004",  # GameKing I (GM-218) shipped Sep 2004; Timetop designed it in 2003
    "PocketStation": "1999",  # Japan-only, 1999-01-23
    "Loopy": "1995",  # Casio Loopy, Japan-only, Oct 1995
    "SuperAcan": "1995",  # Funtech Super A'Can, Taiwan, 1995
    "Marty": "1993",  # FM Towns Marty, Japan-only, Feb 1993
    # computers
    "rmFmTownsIIMX": "1993",  # FM Towns II MX, autumn 1993 (with the MA and ME)
    "C64": "1982", "C128": "1985", "C16": "1984", "VIC20": "1980", "PET2001": "1977",
    "Minimig": "1985", "Apple-I": "1976", "Apple-II": "1977", "Apple-III": "1980", "Apple-IIgs": "1986",
    "Apple-Lisa": "1983", "NeXT": "1988", "NeXT-Color": "1992", "MacPlus": "1986", "MacLC": "1990", "MacSE30": "1989", "MacQuadra800": "1993", "MacIIcx": "1989", "MacIIci": "1989", "MacPPC7300": "1997", "BandaiPippin": "1996",
    "SGIIndy": "1993",  # SGI Indy announced 1993-07-12
    "XL1200": "1990",  # launched May 1990 (Computer Business Review, 1990-05-17)
    "Osborne": "1981",  # Osborne 1, April 1981
    "Sun-2": "1983",
    "Sun-3": "1985",
    "SunSparcStation20": "1994",  # SPARCstation 20 announced May 1994
    "DECAlphaStation200": "1995",  # AlphaStation 200 4/100 ("Avanti"), 1995
    "HP9K385": "1991",  # Series 300 Model 38x (68040) line, 1991
    "HP9K715": "1994",  # Model 715/64 (PA-7100LC), 1994
    "IBMRS6K7248": "1995",  # 43P 7248 announced June 1995
    "Cray-XMP": "1982",
    "COSMAC-VIP": "1977",
    "3B1": "1985",  # AT&T UNIX PC (PC 7300), 1985; the 3B1 revision followed in 1986
    "JR100": "1981",
    "BasicMasterJr": "1981",  # Hitachi MB-6885
    "BasicMasterL3": "1980",  # Hitachi MB-6890
    "ZX-Spectrum": "1982", "ZX81": "1981", "QL": "1984", "ZXNext": "2017", "SAMCoupe": "1989",
    "AcornAtom": "1980", "AcornElectron": "1983", "BBCMicro": "1981", "Archie": "1987",
    "Amstrad": "1984", "Amstrad-PCW": "1985", "Atari800": "1979", "AtariST": "1985",
    "CoCo2": "1983", "CoCo3": "1986", "TRS-80": "1977", "Tandy1000": "1984", "AliceMC10": "1983",
    "PCXT": "1983", "PCXT-EGA": "1984", "PCAT-286": "1984", "PCjr": "1984", "PDP1": "1959", "VT52": "1975", "SharpMZ": "1978",
    "SharpMZ2500": "1985", "SharpX1": "1982", "SonySMC777": "1983", "Pasopia7": "1983",
    "X68000": "1987", "PC88": "1981", "PC6001": "1981", "PC8001": "1979", "FM-7": "1982", "Ti994a": "1981", "ColecoAdam": "1983", "Aquarius": "1983",
    "TomyTutor": "1982", "Casio_PV-2000": "1983", "SC3000": "1983", "SordM5": "1982", "Svi328": "1983",
    "Laser310": "1983", "Laser500": "1985", "eg2000": "1982", "RX78": "1983", "TatungEinstein": "1984", "MTX512": "1983",
    "Lynx48": "1983", "Oric": "1983", "Jupiter": "1982", "Enterprise": "1985", "VG5000": "1984", "P2000T": "1980", "EXL100": "1984",
    "Interact": "1978", "Altair8800": "1975", "UK101": "1979", "EDSAC": "1949",
    "MSX": "1985", "MSX1": "1983", "TK2000": "1984", "Galaksija": "1983", "Homelab": "1983",
    "Specialist": "1985", "Ondra_SPO186": "1985", "PMD85": "1985", "IQ151": "1985",
    "BK0011M": "1990", "Vector-06C": "1987", "Apogee": "1988", "ORAO": "1984",
    "UKNC": "1987", "Neon": "1991",  # Neon year per the core README + ru.wikipedia
    "VideoBrain": "1978",  # shown at CES 1977, shipped 1978
    # best-effort years for cores with no single vintage machine: ao486 = i486 era,
    # MultiComp/TSConf = modern FPGA/clone designs (their actual creation year).
    "ao486": "1989", "MultiComp": "2013", "TSConf": "2014",
}

# 2-player link-cable variants ship as separate rbf files but are the same
# hardware (and the same core repo — see CORE_REPO_OVERRIDES) as their base
# handheld, so they'd be duplicate rows. Dropped at export; the base row keeps
# a CORE_NOTES pointer so the variant stays discoverable. GameGear2P is NOT
# here: it's the only standalone Game Gear core (1-player Game Gear is built
# into the SMS core), so its row stays, retitled via SYSTEM_TITLES.
DUPLICATE_VARIANT_CORES = {"Gameboy2P", "GBA2P", "AtariLynx2P"}

# Human display titles for console/computer/other rows whose rbf name isn't the
# name a person would use. Keyed by core_name; presentation-only (repo links,
# images and joins all key on the core, not the title). Style rule (user-agreed
# 2026-07-07): use the machine's common name — include the brand only where it's
# part of how people say it (Nintendo 64, Atari ST) and rely on the Manufacturer
# column otherwise (Master System, Vectrex). Cores whose rbf already reads
# naturally (NES, SNES, MSX, Vectrex, X68000, …) are simply absent.
SYSTEM_TITLES = {
    # consoles
    "AdventureVision": "Adventure Vision",
    "Arcadia": "Arcadia 2001",
    "Atari5200": "Atari 5200",
    "Atari7800": "Atari 7800",
    "AtariLynx": "Atari Lynx",
    "BBCBridgeCompanion": "BBC Bridge Companion",
    "Casio_PV-1000": "PV-1000",
    "CDi": "CD-i",
    "GameCom": "Game.com",
    "ChannelF": "Channel F",
    "GameAndWatch": "Game & Watch (agg23)",
    "GnW": "Game & Watch (GnW)",
    "Gameboy": "Game Boy",
    "GameGear2P": "Game Gear",
    "GBA": "Game Boy Advance",
    "Marty": "FM Towns Marty",
    "rmFmTownsIIMX": "FM Towns II MX (rmCores)",
    "Loopy": "Casio Loopy",
    "MegaCD": "Mega CD",
    "MegaDrive": "Mega Drive",
    "MyVision": "My Vision",
    "N64": "Nintendo 64",
    "NeoGeo": "Neo Geo",
    "NeoGeoPocket": "Neo Geo Pocket",
    # two competing NGPC cores (same disambiguation style as Game & Watch):
    # jotego's jtcores port vs Jamie Blanks (Kitrinx)'s NGPC_MiSTer
    "NeoGeoPocket-Color": "Neo Geo Pocket Color (Jotego)",
    "NGPC": "Neo Geo Pocket Color (Kitrinx)",
    "Odyssey2": "Odyssey 2",
    "Studio-II": "Studio II",
    "PokemonMini": "Pokémon Mini",
    "PSX": "PlayStation",
    "S32X": "32X",
    "SCV": "Super Cassette Vision",
    "SGB": "Super Game Boy",
    "SMS": "Master System",
    "SuperAcan": "Super A'Can",
    "Super_Vision_8000": "Super Vision 8000",
    "SuperVision": "Supervision",
    "TurboGrafx16": "TurboGrafx-16",
    "PCFX": "PC-FX",
    "NGage": "N-Gage",
    "NDS": "Nintendo DS",
    "VC4000": "VC 4000",
    "VirtualBoy": "Virtual Boy",
    # computers
    "AcornAtom": "Acorn Atom",
    "AcornElectron": "Acorn Electron",
    "AliceMC10": "MC-10 / Alice",
    "Altair8800": "Altair 8800",
    "Amstrad": "Amstrad CPC",
    "Amstrad-PCW": "Amstrad PCW",
    "ao486": "486 PC (ao486)",
    "Apogee": "Apogee BK-01",
    "Apple-I": "Apple I",
    "Apple-II": "Apple II",
    "Apple-III": "Apple III",
    "Apple-IIgs": "Apple IIGS",
    "Apple-Lisa": "Apple Lisa", "NeXT": "NeXT Computer",
    "NeXT-Color": "NeXTstation Turbo Color",
    "Archie": "Acorn Archimedes",
    "Atari800": "Atari 800",
    "AtariST": "Atari ST",
    "BBCMicro": "BBC Micro",
    "BK0011M": "BK-0011M",
    "C128": "Commodore 128",
    "C16": "Commodore 16",
    "C64": "Commodore 64",
    "Casio_PV-2000": "PV-2000",
    "CoCo2": "Color Computer 2",
    "CoCo3": "Color Computer 3",
    "ColecoAdam": "Coleco Adam",
    "COSMAC-VIP": "COSMAC VIP",
    "eg2000": "Colour Genie EG2000",
    "Enterprise": "Enterprise 64/128",
    "IQ151": "IQ 151",
    "Jupiter": "Jupiter Ace",
    "Laser310": "Laser 310",
    "Laser500": "Laser 500",
    "Lynx48": "Camputers Lynx",
    "MacLC": "Macintosh LC",
    "MacPlus": "Macintosh Plus",
    "MacSE30": "Macintosh SE/30",
    "MacQuadra800": "Macintosh Quadra 800",
    "MacPPC7300": "Power Macintosh 7300",
    "BandaiPippin": "Bandai Pippin",
    "MacIIcx": "Macintosh IIcx",
    "MacIIci": "Macintosh IIci",
    "Cray-XMP": "Cray X-MP",
    "3B1": "AT&T UNIX PC",
    "Minimig": "Amiga (Minimig)",
    "MTX512": "Memotech MTX512",
    "MSX": "MSX2",
    "Neon": "Soyuz-Neon PK-11/16",
    "Ondra_SPO186": "Ondra SPO 186",
    "ORAO": "Orao",
    "JR100": "JR-100",
    "BasicMasterJr": "Basic Master Jr",
    "BasicMasterL3": "Basic Master Level 3",
    "PC88": "PC-8801",
    "PC6001": "PC-6001",
    "PC8001": "PC-8001",
    "PCXT": "PC/XT",
    "PCXT-EGA": "PC/XT (EGA)",
    "PCAT-286": "PC/AT (286)",
    "PDP1": "PDP-1",
    "PET2001": "PET 2001",
    "PMD85": "PMD 85",
    "QL": "Sinclair QL",
    "RX78": "RX-78 Gundam",
    "SAMCoupe": "SAM Coupé",
    "SC3000": "Sega SC-3000",
    "SGIIndy": "SGI Indy",
    "EXL100": "EXL 100",
    "XL1200": "Symbolics XL1200",
    "Osborne": "Osborne 1",
    "SunSparcStation20": "SPARCstation 20",
    "DECAlphaStation200": "AlphaStation 200",
    "HP9K385": "HP 9000/385",
    "HP9K715": "HP 9000/715",
    "IBMRS6K7248": "RS/6000 43P 7248",
    "SharpMZ": "Sharp MZ",
    "SharpMZ2500": "Sharp MZ-2500",
    "SharpX1": "Sharp X1",
    "SonySMC777": "Sony SMC-777",
    "Pasopia7": "Pasopia 7",
    "SordM5": "Sord M5",
    "Svi328": "SV-328",
    "Tandy1000": "Tandy 1000",
    "TatungEinstein": "Tatung Einstein",
    "Ti994a": "TI-99/4A",
    "TomyTutor": "Tomy Tutor",
    "VIC20": "VIC-20",
    "ZX-Spectrum": "ZX Spectrum",
    "ZXNext": "ZX Spectrum Next",
    # other
    "Chip8": "CHIP-8",
    "EpochGalaxyII": "Epoch Galaxy II",
    "FlappyBird": "Flappy Bird",
    "GameOfLife": "Game of Life",
    "TomyScramble": "Tomy Scramble",
    # RodimusFVC's db (Other rows read from his _RodimusCores/ folder)
    "Frotz": "Frotz",
    "Robots": "Isaac Asimov's Robots",
}

# Short per-core notes, keyed by core_name (the rbf). Stamped into data.json as
# `note`; the site shows them in the detail panel.
CORE_NOTES = {
    "Gameboy": "A 2-player link-cable variant core (Gameboy2P) is also available.",
    "GBA": "A 2-player link-cable variant core (GBA2P) is also available.",
    "GameGear2P": "This is the 2-player link-cable core; the regular 1-player Game Gear is built into the SMS core.",
    "SMS": "Also plays Game Gear games (a separate 2-player Game Gear core exists).",
    "AtariLynx": "A 2-player ComLynx link variant core (AtariLynx2P) is also available.",
    "PCXT": "A separate EGA-video variant core (PCXT-EGA) is also available.",
    "PCXT-EGA": "EGA-video variant of the PC/XT core (which is CGA-based).",
    "PC6001": "Also supports the PC-6001mkII, PC-6601 and PC-6001mkIISR (beta). Choose the model under Machine > Model, then Apply and reset.",
    "PC8001": "Also supports the PC-8001mkII and PC-8001mkIISR. Choose the model under Machine > Model, then Apply and reset.",
    "SC3000": "The screen stays blank until you load a cartridge. Press F12, choose Cartridge, and load BASIC or a game. SG-1000 game cartridges also work.",
    "VG5000": "Also sold as the Radiola VG5000 and the Schneider VG5000. Needs the BASIC 1.1 ROM saved as games/VG5000/boot.rom to start; programs load from .k7 or .wav tape files.",
    "Laser500": "Also runs as the Laser 350 and Laser 700. Choose the model under Machine > Model, then Apply and reset. Needs the system ROM saved as games/LASER500/boot.rom to start.",
    "COSMAC-VIP": "Needs the VIP monitor ROM saved as games/COSMAC-VIP/boot0.rom to start. Also loads CHIP-8, CHIP-8X and SUPER-CHIP programs, each with its own interpreter ROM (boot1.rom to boot3.rom).",
    "NDS": "Needs a 32 MB SDRAM module or larger; DSi download games (DSiWare) need 64 MB or more. No BIOS files are required: an open source BIOS is built in.",
    "IBMRS6K7248": "The 70 MHz build runs on any MiSTer. The 90 MHz build is faster but beyond the FPGA's rated timing: it was tested on the SuperStation and may not boot on other hardware. Needs the 7248 firmware saved as games/IBMRS6K7248/boot.rom to start. Also runs as its sibling, the IBM Power Series 850.",
    "Frotz": "A Z-machine interpreter for Infocom's interactive fiction (Zork and the rest). The story files are not included.",
    "Robots": "Kodak's 1988 VCR board game. The game's video file is not included.",
}

# Cores their author has withdrawn while the distributing db still ships the
# file, keyed by core_name (the rbf). The row stays listed (update_all still
# delivers it, launch still works) but is flagged deprecated with the reason as
# its panel note; once the db drops the file the row leaves the site anyway
# (export-web's per-source last_seen gate), so entries here are transitional.
# Jotego pair: cores/ngp/cfg/macros.def gained a [mister] JTFRAME_SKIP on
# 2026-09-13 ("There is a better core out there, leaving this one out for
# now"); ngpc includes ngp's macros, so both stop building. Revisit ~Nov 2026.
DEPRECATED_CORES = {
    "NeoGeoPocket": "Jotego withdrew this core from MiSTer on 2026-09-13 in favour of Kitrinx's Neo Geo Pocket Color core, which also plays monochrome games. It stays installable until his database is rebuilt.",
    "NeoGeoPocket-Color": "Jotego withdrew this core from MiSTer on 2026-09-13 in favour of Kitrinx's Neo Geo Pocket Color core. It stays installable until his database is rebuilt.",
}


# Multi-screen cabinets whose MAME desc doesn't carry a "(dual screen)" /
# "(triple screen)" qualifier (they had no single-screen sibling to
# disambiguate from). Descs that DO carry it (Darius II, Sagaia) are parsed
# directly in _web_row, so future multi-screen cores self-describe.
ARCADE_SCREENS = {"darius": 3, "ninjaw": 3, "warriorb": 2}

# Original arcade release years for titles whose MRA carries no <year> (or only
# a '20??' placeholder) and which MAME 0.78-era data is too old to cover. The
# IGS PGM years are MAME-accurate (web-verified); the rest are well-documented
# arcade debut years. Frozen so they never drift. Keyed by MAME setname where
# one exists.
ARCADE_YEAR_BY_SETNAME = {
    "cps1mult": "2022",
    "dmnfrnt": "2002",
    "ddp2": "2001", "ddp3": "2002", "dw2001": "2001", "drgw3": "1998", "dwex": "2000",
    "espgal": "2003", "ket": "2003", "kov2": "2000", "kovsh": "1999", "martmast": "1999",
    "orlegend": "1997", "photoy2k": "1999", "svg": "2005", "theglad": "2003",
    "killbld": "1998", "killbldp": "2005", "olds103t": "1998", "sonson": "1984",
}

# Same, for titles with no setname (mostly Coin-Op). Keyed by game name; matched
# via norm_key so region/version suffixes on the catalog title don't matter.
ARCADE_YEAR_BY_NAME = {
    "Space Demon": "1981", "Space Firebird": "1980", "Armed F": "1988",
    "Armed Police Batrider": "1998", "Battle Bakraid - Unlimited Version": "1999",
    "Battle Garegga": "1996", "Chouji Meikyuu Legion": "1987", "Cobra-Command": "1988",
    "Crazy Climber 2": "1984", "Demon's World - Horror Story": "1989", "Gang Wars": "1989",
    "Hachoo": "1989", "Hellfire": "1989", "Hishou Zame": "1987", "Iga Ninjyutsuden": "1988",
    "Ikari III - The Rescue": "1989", "In Your Face": "1991", "Jitsuryoku!! Pro Yakyuu": "1989",
    "Kid no Hore Hore Daisakusen": "1987", "Kozure Ookami": "1987", "Kyukyoku Tiger": "1987",
    "Mahou Daisakusen": "1993", "Mania Challenge": "1986", "Mat Mania": "1985",
    "Out Zone": "1990", "P-47 - The Freedom Fighter": "1990", "P.O.W. - Prisoners of War": "1988",
    "Paddle Mania": "1988", "Pipi & Bibis - Whoopee!!": "1991", "Plus Alpha": "1989",
    "Prehistoric Isle in 1930": "1989", "Psycho-Nics Oscar": "1987",
    "Rally Bike - Dash Yarou": "1988", "Rod-Land": "1990", "SAR - Search And Rescue": "1990",
    "Saint Dragon": "1989", "Same! Same! Same!": "1989", "Sei Senshi Amatelass": "1986",
    "Shippu Mahou Daisakusen": "1994", "Sky Adventure": "1989", "Sky Soldiers": "1988",
    "Snow Bros. - Nick & Tom": "1990", "Snow Bros. 2 - With New Elves - Otenki Paradise": "1992",
    "Soldam": "1992", "Street Smart": "1989", "Tatakae! Big Fighter": "1989",
    "Teenage Mutant Ninja Turtles - Turtles in Time": "1991", "Teki Paki": "1991",
    "Terra Cresta": "1985", "Terra Force": "1987", "The Lord of King": "1989",
    "The Next Space": "1989", "Time Soldiers": "1987", "Truxton - Tatsujin": "1987",
    "Truxton II - Tatsujin Oh": "1992", "Tumble Pop": "1991", "Vimana": "1991",
    "Zero Wing": "1989",
}
_ARCADE_YEAR_BY_NAME_NORM = {norm_key(k): v for k, v in ARCADE_YEAR_BY_NAME.items()}


def arcade_year(setname, title):
    """Frozen original-release year for an arcade title with no MRA <year>."""
    if setname and ARCADE_YEAR_BY_SETNAME.get(setname.lower()):
        return ARCADE_YEAR_BY_SETNAME[setname.lower()]
    return _ARCADE_YEAR_BY_NAME_NORM.get(norm_key(title), "")


# Genres for the handful of titles absent from every MAME data source (hacks,
# homebrew, and TTL games with no MAME setname). Same shape as the year tables:
# by setname where one exists, by normalized title otherwise.
ARCADE_GENRE_BY_SETNAME = {
    "aquario": "Platformer",         # Clockwork Aquario prototype; catver lists no set
    "cleansweept": "Maze",           # Macro's homebrew port of the 1982 Vectrex maze game
    "devilfsg": "Maze",              # Devil Fish on Galaxian hardware; catver lists no set
    "mrdonight": "Maze",             # Mr. Do! hack
    "popflamn": "Arena shooter",     # bootleg; parent popflame is 'Maze / Shooter Small'
    "spacerace": "Racing",           # Atari 1973: two rockets racing upward
    "sf2cre": "Fighting",            # SF2' Champion Re-Edit hack, not in MAME/catver
    "sf2hfsce": "Fighting",          # SF2' Special Champion Edition (Sr Street hack)
    "spacedemon": "Fixed shooter",   # the MRA's setname; MAME's spacedem is 'Shooter / Gallery'
    "twinbeeb": "Shoot 'em up",      # Bubble System TwinBee; catver lists only twinbee
}
ARCADE_GENRE_BY_NAME = {
    "Computer Space": "Shoot 'em up",
    "Pac-Manic Miner": "Platformer", # Manic Miner port on Pac-Man hardware
}

# Sets whose catver subgenre lands them in the wrong site genre: catver files
# most belt scrollers under 'Platform / Fighter Scrolling' together with the
# true platformers, and several platformers under 'Platform / Shooter
# Scrolling'. By lowercase MAME setname (parent sets; genre_for applies a pin
# to the set's clones through the DAT parent too), checked against the
# catalogue 2026-10-16. Wins over catver.
GENRE_OVERRIDES = {
    "baddudes": "Beat 'em up",       # Bad Dudes vs. Dragonninja (drgninja is its clone)
    "vigilant": "Beat 'em up",       # Vigilante
    "spidman": "Beat 'em up",        # Spider-Man: The Videogame
    "altbeast": "Beat 'em up",       # Altered Beast
    "cbuster": "Beat 'em up",        # Crude Buster
    "triothep": "Beat 'em up",       # Trio The Punch
    "wboy": "Platformer",            # Wonder Boy
    "toki": "Platformer",            # Toki
    "willow": "Platformer",          # Willow
    "karnov": "Platformer",          # Karnov
    "sonson": "Platformer",          # Son Son
    "bionicc": "Platformer",         # Bionic Commando
    "bonzeadv": "Platformer",        # Bonze Adventure
    "pooyan": "Fixed shooter",       # Pooyan
    "mpang": "Fixed shooter",        # Mighty! Pang
}
_ARCADE_GENRE_BY_NAME_NORM = {norm_key(k): v for k, v in ARCADE_GENRE_BY_NAME.items()}


def arcade_genre(setname, title):
    """Frozen genre for an arcade title catver + the DAT can't reach."""
    if setname and ARCADE_GENRE_BY_SETNAME.get(setname.lower()):
        return ARCADE_GENRE_BY_SETNAME[setname.lower()]
    return _ARCADE_GENRE_BY_NAME_NORM.get(norm_key(title), "")


# Mature content (data.json "mat": 1): catver.ini ends a set's category with
# "* Mature *" for nudity and strip games. The site's show/blur/hide control
# and the on-device app's Options switch read the flag. These pins settle the
# sets catver gets wrong or cannot reach (hacks with no MAME setname); True
# flags a set, False clears catver's marker. By lowercase setname, with the
# reason, hand-checked 2026-10-14 against every served arcade row.
MATURE_OVERRIDES = {
    "srmvs": True,   # Seta's strip mahjong series; catver marks only the srmvsa clone
}


def parse_catver_mature(text):
    """Setnames (lowercase) whose catver [Category] value carries the
    '* Mature *' marker that parse_catver drops."""
    out = set()
    section = None
    for line in text.splitlines():
        if line.startswith("["):
            section = line.strip("[]")
            continue
        if section == "Category" and "=" in line:
            k, v = line.split("=", 1)
            if "* Mature *" in v:
                out.add(k.strip().lower())
    return out


def local_catver_mature():
    """catver's mature setnames from the local cache only (no network)."""
    cache = CACHEDIR / "catver.ini"
    if not cache.exists():
        return set()
    return parse_catver_mature(cache.read_text(encoding="utf-8", errors="ignore"))


def mature_for(setname, mature, cats, dat):
    """True when the set is mature: a MATURE_OVERRIDES pin first, else
    catver's marker on the set, else (only for a set catver does not list)
    on its DAT parent, the same fallback genre_for uses."""
    if not setname:
        return False
    sl = setname.lower()
    if sl in MATURE_OVERRIDES:
        return MATURE_OVERRIDES[sl]
    if sl in mature:
        return True
    if sl in cats:
        return False
    parent = (dat.get(sl) or {}).get("parent")
    return bool(parent) and MATURE_OVERRIDES.get(parent, parent in mature)


# Rotation/players/controls for the handful of rows absent from BOTH MAD and
# mame2003-plus: setname renames where the modern name is the parent (so the
# clone-parent fallback can't reach the old entry), multi-carts, TTL games and
# hacks with no MAME setname. Values hand-verified against current MAME driver
# source / the games' own attract screens. Same vocabulary as parse_specs, and
# applied through the same provisional (gray, MAD-wins) path — they self-heal.
ARCADE_SPECS_BY_SETNAME = {
    "aceattaca": {"ctl": "1 button", "spc": "Trackball"},   # rotary "hand" + trackball volleyball
    "cocean1a": {"rot": "Vertical", "plr": "2", "ctl": "8-way · 2 buttons"},  # standard DECO cassette panel
    "cps1mult": {"rot": "Horizontal", "plr": "2", "ctl": "8-way · 6 buttons"},  # CPS1 panel, 6 for SF2'
    "fantasyu": {"rot": "Vertical", "plr": "2", "ctl": "8-way"},  # = old 'fantasy' mame2003 entry
}
ARCADE_SPECS_BY_NAME = {
    "Computer Space": {"rot": "Horizontal", "plr": "1", "ctl": "buttons only · 4 buttons", "buttons": 4},  # rotate x2/thrust/fire
    # per its own attract screen: joy1 moves, joy2-right jumps (Pac-Man cocktail panel)
    "Pac-Manic Miner": {"rot": "Vertical", "plr": "1", "ctl": "Double 4-way"},
}
_ARCADE_SPECS_BY_NAME_NORM = {norm_key(k): v for k, v in ARCADE_SPECS_BY_NAME.items()}


def arcade_specs_pin(setname, title):
    """Frozen provisional specs for a row neither MAD nor mame2003-plus covers."""
    if setname and ARCADE_SPECS_BY_SETNAME.get(setname.lower()):
        return ARCADE_SPECS_BY_SETNAME[setname.lower()]
    return _ARCADE_SPECS_BY_NAME_NORM.get(norm_key(title), {})


# Hardware-verified MiSTer boot orientation for cores that boot the OPPOSITE
# vertical rotation from MAD/MAME (which record the original cabinet, by
# policy) with no working screen flip to bridge the gap. Values use the
# _MAD_ROTATION display vocabulary so they compare exactly against row["rot"].
# Exported as `brot` only while the value still differs from the row's current
# rot AND flip != "Yes", so entries self-retire when MAD changes or a working
# flip ships. Key only setnames that are actual site rows (mainline sets), and
# only after hardware-testing on a real MiSTer + rotating monitor — dead clone
# keys would imply testing that never happened. Verified 2026-07.
ARCADE_BOOT_ROTATION = {
    # freeze core, no working flip; MAD/MAME say Vertical (CW) for all five
    "freeze":   "Vertical (CCW)",
    "jack":     "Vertical (CCW)",
    "sucasino": "Vertical (CCW)",
    "tripool":  "Vertical (CCW)",
    "zzyzzyxx": "Vertical (CCW)",
    # donkeykong core, flip declared broken in the MRA; MAD PR #89 moves rot to CCW
    "radarscp": "Vertical (CW)",
    # jtroc core, no flip at all; MAD PR #90
    "rocnrope": "Vertical (CW)",
    # CrazyKong core, no usable flip; MAD PR #91
    "ckong":    "Vertical (CW)",
    "ckongpt2": "Vertical (CW)",
}


def core_build_date(title):
    """Pull a console/computer core's build date from its `_YYYYMMDD` filename suffix.

    Returns an ISO date string (YYYY-MM-DD) or None. This is the core's latest
    build, not a MiSTer debut, so it's kept separate from `release_date`.
    """
    m = _CORE_DATE_RE.search(title or "")
    if not m:
        return None
    y = m.group(1)
    return f"{y[0:4]}-{y[4:6]}-{y[6:8]}"


def _arcade_base(title):
    """Mainline display name: drop trailing (region/rev) and [protection] qualifiers."""
    return re.sub(r"\s*[\(\[].*$", "", title).strip()


# Console games sold in an arcade cabinet (Nintendo PlayChoice-10 and Super
# System, Sega Mega-Tech and Mega Play), which MAME files under fixed setname
# prefixes, and bootleg boards built from a console port, which MAME describes
# as "(bootleg of <console> version)".
CONSOLE_CONVERSION_PREFIXES = ("pc_", "mt_", "mp_", "nss_")
_CONSOLE_BOOTLEG_RE = re.compile(r"\bbootleg of [\w .-]+ version\b", re.I)


def _console_conversion(r):
    """A console conversion that names its platform in its own title. Such a
    row yields the clean name to the arcade original (export-web's clean-base
    pass), the way an orphan alternative does: when ppriest's PlayChoice-10
    and TomSVR's Mega-Tech libraries arrived in October 2026 they knocked
    thirty-odd long-listed originals back to raw MRA names ("Alien Storm
    (World, 2 Players) (FD1094 317-0154)"). A conversion whose title has no
    qualifier of its own does not yield: both rows would then read alike."""
    if r["title"].strip() == _arcade_base(r["title"]):
        return False
    return ((r["setname"] or "").lower().startswith(CONSOLE_CONVERSION_PREFIXES)
            or bool(_CONSOLE_BOOTLEG_RE.search(r["title"])))


def _same_game_key(title):
    """_arcade_base for same-game matching: case-blind, and blind to a trailing
    period MRA names disagree on (TomSVR's "Pocket Gals V.I.P." vs bazset's
    "Pocket Gals V.I.P"). The setname/parent check still decides the game."""
    return _arcade_base(title).rstrip(".").casefold()


def fold_sibling_variants(rows, arcade_meta):
    """Drop the extra region/revision sets a SIBLING_VARIANT_SOURCES db ships
    beside the mainline one, as if they sat in _alternatives: per source and
    core, rows sharing a base title (case-insensitively) and a MAME family
    are one game, listed once -- as the family's parent set when shipped,
    else the first path. Distinct names on one core (NBA Hangtime and NBA
    Maximum Hangtime, Gladiator and Ougon no Shiro) stay separate rows; so
    do same-named games on different cores (Mortal Kombat on T and Y Unit)."""
    groups = {}
    for r in rows:
        if r["system"] != "arcade" or r["source_id"] not in SIBLING_VARIANT_SOURCES:
            continue
        sn = (r["setname"] or "").lower()
        if not sn:
            continue
        root = (arcade_meta.get(sn) or {}).get("parent") or sn
        key = (r["source_id"], (r["rbf"] or "").lower(),
               _arcade_base(r["title"]).casefold(), root)
        groups.setdefault(key, []).append(r)
    drop = set()
    for (sid, _, _, root), grp in groups.items():
        if len(grp) < 2:
            continue
        keep = (next((r for r in grp if (r["setname"] or "").lower() == root), None)
                or min(grp, key=lambda r: r["path"]))
        for r in grp:
            if r is not keep:
                drop.add((sid, r["path"]))
                log(f"  sibling variant folded: {r['title']} -> {keep['title']} [{sid}]")
    return [r for r in rows if (r["source_id"], r["path"]) not in drop]


def distribution_takeovers(rows, arcade_meta):
    """Hide a DISTRIBUTION_TAKES_OVER source's game once the Distribution
    lists it too, so the site shows the one row everyone gets. Same game =
    same MAME setname, or same MAME family AND same base title (the
    Distribution may pick another region as its mainline set); family alone
    is not enough, since G-LOC R360 is a MAME clone of G-LOC Air Battle. Per
    game, so a partial adoption hides only what moved, and a source that
    never gets adopted is never touched.

    The Distribution row keeps the earlier debut (moving into the
    Distribution is not the game's MiSTer debut, as with GX400) and inherits
    the hidden row's deep-link key, so favorites and shared links follow the
    game. Returns (rows, heirs): heirs maps the Distribution row's (source,
    path) to the hidden row's, for _assign_row_keys."""
    def same_game(r):
        sn = (r["setname"] or "").lower()
        if r["system"] != "arcade" or not sn:
            return None, None
        root = (arcade_meta.get(sn) or {}).get("parent") or sn
        return sn, (root, _arcade_base(r["title"]).casefold())
    dist_sn, dist_fam = {}, {}
    for r in rows:
        if r["source_id"] == "distribution_mister":
            sn, fam = same_game(r)
            if sn:
                dist_sn.setdefault(sn, r)
                dist_fam.setdefault(fam, r)
    hidden, heirs, debuts = set(), {}, {}
    for r in rows:
        if r["source_id"] not in DISTRIBUTION_TAKES_OVER:
            continue
        sn, fam = same_game(r)
        d = (dist_sn.get(sn) or dist_fam.get(fam)) if sn else None
        if d is None:
            continue
        ident = (d["source_id"], d["path"])
        hidden.add((r["source_id"], r["path"]))
        heirs.setdefault(ident, (r["source_id"], r["path"]))
        mine, theirs = (r["release_date"] or "")[:10], (d["release_date"] or "")[:10]
        if mine and (not theirs or mine < theirs):
            debuts[ident] = min(mine, debuts.get(ident, mine))
        log(f"  taken over by the Distribution: {r['title']} [{r['source_id']}] -> {d['title']}")
    out = []
    for r in rows:
        ident = (r["source_id"], r["path"])
        if ident in hidden:
            continue
        if ident in debuts:
            r = dict(r)
            r["release_date"] = debuts[ident]
        out.append(r)
    return out, heirs


# Human-ideal display titles the MAME-description derivation below gets wrong,
# keyed by setname. MAME's canonical name usually wins (it restores the colons,
# punctuation and capitalisation that MRA filenames can't carry), but for these
# sets its choice isn't the name people know, so pin it here.
ARCADE_TITLES = {
    "rallyx": "Rally-X",                   # marquee hyphen; DAT says "Rally X"
    "nrallyx": "New Rally-X",
    "kroozr": "Kozmik Krooz'r",            # DAT drops the apostrophe
    "clubpacm": "Pac-Man Club",            # DAT spells it "Pacman Club"
    "ctsttape": "DECO Test Tape",          # bare "Test Tape" loses all context
    "nspiritj": "Ninja Spirit",            # Japan set; DAT names it "Saigo no Nindou"
    "nomnlnd": "No Man's Land",            # DAT names it "Sengoku no Jieitai"
    "narc": "NARC",                        # DAT titlecases the acronym to "Narc"
    "warofbug": "War of the Bugs",         # "...or Monsterous Manouvers in a Mushroom Maze"
    "znpwfv": "Zen Nippon Pro-Wrestling Featuring Virtua",  # DAT truncates "Pro-Wres"
    "cburnrub": "Burnin' Rubber (DECO)",   # cassette version; plain name collides with brubber
    "squash": "Squash (Gaelco 1992)",      # collides with Itisa's 1984 Squash; the MRA's
                                           # qualifier is filename junk (ver + checksum)
    "tetris": "Tetris (Sega System 16)",   # was "(Set 4, Japan, S16A) [FD1094 317-0093]" —
                                           # set number + encryption-chip ID are filename junk
    "tetrisse": "Tetris (Sega System E)",  # sibling of the above; hardware is the real difference
    "darius2": "Darius II",                # was "(Japan, rev 1)"; the dual-screen row is the
                                           # variant, so the single-screen one goes unqualified
    "darius2d": "Darius II (Dual Screen)", # was "(Japan, dual screen, rev 2)"
    "polyplay": "Poly-Play",               # both Poly-Plays share one DAT desc
    "polyplay2": "Poly-Play 2",
    "argusg": "Argus (Gottlieb)",        # 1984 Gottlieb prototype (Rodimus Cores); bare "Argus"
                                         # is NMK's 1986 shooter (MeatCores)
    "saturnzi": "Saturn (Zilec)",        # 1983 maze game; bare "Saturn" collides with the
                                         # Sega Saturn console row (SYSTEM_TITLES drops makers,
                                         # so the console side stays). Matches the Distribution's
                                         # own MRA name, "Saturn (Zilec).mra".
    "bonkadv": "Bonk's Adventure",         # DAT leads with the Europe name, "B.C. Kid"; the
                                           # MRA and the US name are Bonk's Adventure
    "gforce2": "Galaxy Force II",          # DAT says "Galaxy Force 2"; the marquee and the
                                           # MRA use the numeral
    # TomSVR: two unrelated games MAME both calls "Jumping Pop" (ESD 2001,
    # Nics 1992), and Miss Puzzle on its own board and on Gumbo's. Left to
    # the collision rule they kept raw MRA names with a " [TomSVR]" suffix.
    "jumppop": "Jumping Pop (ESD)",
    "jpopnics": "Jumping Pop (Nics)",
    "mspuzzle": "Miss Puzzle",
    "mspuzzleg": "Miss Puzzle (Clone of Gumbo)",
    # RodimusFVC's db (2026-11) lists different games whose MRA names match
    # games already on the site. The collision rule would strip the listed
    # row back to its raw MRA name, so pin both sides: the listed row keeps
    # the name it had, his takes MAME's distinguishing qualifier.
    "speedbal": "Speed Ball",                        # jlrh: Tecfri 1987
    "spdball": "Speed Ball - Contest at Neonworld",  # Williams 1985 prototype
    "cannball": "Cannon Ball",                       # TomSVR: Yun Sung 1995
    "cannonbp": "Cannon Ball (Pac-Man Hardware)",    # Novomatic 1985
    "devilfsg": "Devil Fish",                        # Distribution: Galaxian-board bootleg
    "devilfsh": "Devil Fish (Mars Hardware)",        # Artic's original board
    "digger": "Digger (Sega)",                       # 1980; bazset and Ongo carry the CVS Digger
    # His MRA drops the "in"; pinning both sets to MAME's name lets the
    # same-game rule join his row with bazset's Virtual Console set.
    "wbml": "Wonder Boy: Monster Land",
    "wbmlvcd": "Wonder Boy: Monster Land",
}

# Escape hatch for the same-game qualifier labels below, keyed by lowercase
# rbf: when _core_label's automatic chain (source name -> fork parent owner ->
# repo name) picks a label that reads wrong, pin the right one here. Ships
# empty on purpose — the chain resolves everything known today. (ARCADE_TITLES
# above stays the escape hatch for whole-title pins; it can't split same-sn
# pairs, this can't do more than the parenthetical.)
CORE_LABELS = {}


def _core_label(r, fork_info, repo_maps):
    """How the community refers to a catalog row's core, for the same-game
    qualifier ("Caveman Ninja (Coin-Op)" vs "(Deco16)"). Chain,
    first hit wins: CORE_LABELS pin; the source's brand for third-party dbs
    (their rows are all that team's work); for Distribution rows, the fork
    parent's owner when the MiSTer-devel repo is a fork (the actual author,
    e.g. rmonic79 behind Arcade-BoogieWings); else the repo name stripped of
    Arcade-/-MiSTer dressing (case-insensitively — arcade_repos.core keeps a
    stray _Mister casing); else the rbf. '' when nothing resolves."""
    rbf = (r["rbf"] or "").strip()
    if rbf.lower() in CORE_LABELS:
        return CORE_LABELS[rbf.lower()]
    if r["source_id"] == "coinop":
        return "Coin-Op"
    if r["source_id"] == "jtbindb":
        return "Jotego"
    if r["source_id"] == "meathax":
        return "Meathax"
    if r["source_id"] == "rmcores":
        # NOT "rmonic79": that label already means his MAINLINE core (the
        # fork-parent rule on MiSTer-devel/Arcade-NightSlashers etc.), and the
        # same-game gate needs the two builds to label differently.
        return "rmCores"
    if r["source_id"] == "slopcore":
        return "TheJesusFish"
    if r["source_id"] == "kuzecores":
        return "kuzearcade"
    if r["source_id"] == "blahm1d":
        return "blahm1d"
    if r["source_id"] == "bazset":
        return "bazset"
    if r["source_id"] == "rossops":
        return "rossops"
    if r["source_id"] == "ongo":
        return "Ongo"
    if r["source_id"] == "tomsvr":
        return "TomSVR"
    if r["source_id"] == "decoryah":
        return "decoryah"
    if r["source_id"] == "ppriest":
        return "ppriest"
    if r["source_id"] == "gm0rk":
        return "Gm0rk"
    if r["source_id"] == "jlrh":
        return "jlrh"
    if r["source_id"] == "shmupfan":
        return "shmupfan"
    if r["source_id"] == "asturur":
        return "asturur"
    if r["source_id"] == "rodimus":
        # NOT "RodimusFVC": MiSTer-devel repos he maintains may label the
        # Distribution's builds by owner, and the two must differ
        return "Rodimus Cores"
    if r["source_id"] == "smojefpga":
        return "smojeFPGA"
    repo =(r["repo"] or "").strip()
    if not repo and rbf:
        repo = (repo_maps.get("arcade") or {}).get(rbf.lower(), "")
    if repo:
        fi = (fork_info or {}).get(repo.lower())
        if fi is not None and fi["is_fork"] and fi["parent_owner"]:
            return fi["parent_owner"]
        name = repo.rsplit("/", 1)[-1]
        name = re.sub(r"^arcade[-_]", "", name, flags=re.I)
        name = re.sub(r"[-_]mister$", "", name, flags=re.I)
        if name:
            return name
    return rbf


def _strip_trailing_parens(s):
    """Drop trailing (...) qualifier groups, tolerating nesting: MAME descs like
    'Rompers (Japan, new version (Rev B))' defeat a [^)]* regex."""
    s = s.strip()
    while s.endswith(")"):
        depth, i = 0, len(s) - 1
        while i >= 0:
            if s[i] == ")":
                depth += 1
            elif s[i] == "(":
                depth -= 1
                if depth == 0:
                    break
            i -= 1
        if i < 0:
            break
        s = s[:i].strip()
    return s


def _same_game_base(r, arcade_meta):
    """The game name a same-game label hangs off: the row's mainline base in
    its human-ideal form, so a case-blind pair reads alike ("NARC (Meathax)",
    "NARC (blahm1d)") and an ARCADE_TITLES pin still applies under the label."""
    return _ideal_arcade_title(_arcade_base(r["title"]), r["setname"], arcade_meta)


def _same_game_label(r, arcade_meta, fork_info, repo_maps):
    """Use a Distribution fallback only for a redundant automatic repo/core name."""
    label = _core_label(r, fork_info, repo_maps)
    if (r["source_id"] != "distribution_mister" or not label
            or norm_key(label) != norm_key(_same_game_base(r, arcade_meta))):
        return label
    if (r["rbf"] or "").strip().lower() in CORE_LABELS:
        return label  # an explicit override wins, even when it repeats the name
    repo = (r["repo"] or "").strip() or (repo_maps.get("arcade") or {}).get(
        (r["rbf"] or "").strip().lower(), "")
    fi = (fork_info or {}).get(repo.lower())
    if fi is not None and fi["is_fork"] and fi["parent_owner"]:
        return label  # retain actual fork-owner attribution
    return "MiSTer-devel"


def _arcade_identity_title(title, sn):
    """Keep hardware/edition pins intact when identifying a game."""
    return ARCADE_TITLES.get((sn or "").lower()) or _arcade_base(title)


def _arcade_title_game_keys(title, sn, arcade_meta):
    """Exact ROM identity, or family plus a punctuation-insensitive name.

    Preserve full pinned titles in the family key: their qualifiers can
    distinguish hardware variants. A family alone can contain distinct games.
    """
    sn = (sn or "").lower()
    if not sn:
        return set()
    root = (arcade_meta.get(sn) or {}).get("parent") or sn
    name = _arcade_identity_title(title, sn)
    name = re.sub(r"[^a-z0-9]+", "", name.casefold())
    keys = {("sn", sn)}
    if name:
        keys.add(("family", root, name))
    return keys


def _public_arcade_labels(rows, arcade_meta, fork_info, repo_maps):
    """Label public implementations using the same identity rule as betas.

    Join exact sets and same-name clones transitively. Single-source variants
    and groups whose source/core labels would collide keep their raw names.
    """
    public = [r for r in rows if r["system"] == "arcade" and not r["beta"] and r["setname"]]
    parents = list(range(len(public)))

    def find(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    seen = {}
    for i, r in enumerate(public):
        for key in _arcade_title_game_keys(r["title"], r["setname"], arcade_meta):
            j = seen.setdefault(key, i)
            parents[find(i)] = find(j)
    groups = {}
    for i, r in enumerate(public):
        groups.setdefault(find(i), []).append(r)

    # Preserve existing name-based matches, including intentional aliases
    # (Kickle Cubicle / Meikyu Jima) and Ongo mirrors. Expand identity matches
    # only when two independent databases besides Ongo carry the game: Ongo
    # also distributes copies, so a shared set there alone does not establish
    # another implementation or justify dropping hardware qualifiers.
    named = {}
    for r in public:
        pin = ARCADE_TITLES.get((r["setname"] or "").lower())
        name = pin.casefold() if pin else _same_game_key(r["title"])
        named.setdefault(name, []).append(r)
    split_groups = [grp for grp in named.values() if len({
        (arcade_meta.get(r["setname"].lower()) or {}).get("parent") or r["setname"].lower()
        for r in grp}) == 1]
    for grp in groups.values():
        labels = [_same_game_label(r, arcade_meta, fork_info, repo_maps) for r in grp]
        if (len({r["source_id"] for r in grp if r["source_id"] != "ongo"}) >= 2
                and len(set(labels)) == len(labels)):
            split_groups.append(grp)

    candidates = []
    for grp in split_groups:
        if len({r["source_id"] for r in grp}) < 2:
            continue
        labels = [_same_game_label(r, arcade_meta, fork_info, repo_maps) for r in grp]
        if (any(not label for label in labels) or len(set(labels)) != len(labels)
                or any(norm_key(label) == norm_key(_same_game_base(r, arcade_meta))
                       for r, label in zip(grp, labels))):
            log(f"  same-game group {grp[0]['title']!r} kept raw titles (labels {labels})")
            continue
        candidates.append([(r, label, f"{_same_game_base(r, arcade_meta)} ({label})")
                           for r, label in zip(grp, labels)])
    # Separate games/editions can have the same cleaned name (Trivial
    # Pursuit, Puzzle King). Keep their distinguishing qualifiers whenever
    # source labels alone would make those rows indistinguishable.
    proposed = {(r["source_id"], r["path"]): title
                for group in candidates for r, _, title in group}
    counts = Counter(proposed.values())
    out = {}
    for group in candidates:
        if any(counts[title] > 1 for _, _, title in group):
            continue
        for r, label, title in group:
            if (r["source_id"], r["path"]) in out:
                continue
            out[(r["source_id"], r["path"])] = label
            log(f"  same-game retitle: {r['title']} -> {title} "
                f"[{r['source_id']}]")
    return out


def _label_gated_arcade_titles(rows, arcade_titles, arcade_meta, fork_info, repo_maps):
    """Label only the gated counterpart of an existing public game.

    Use the public naming rule's game identity, with an exact-title fallback
    for rows whose ROM metadata is still missing.
    """

    public_games, public_titles = set(), set()
    for r in rows:
        if r["system"] == "arcade" and not r["beta"]:
            public_games.update(_arcade_title_game_keys(r["title"], r["setname"], arcade_meta))
            public_titles.add(arcade_titles[(r["source_id"], r["path"])][0])
    for r in rows:
        if r["system"] != "arcade" or not r["beta"]:
            continue
        key = (r["source_id"], r["path"])
        title, _ = arcade_titles[key]
        same_game = bool(_arcade_title_game_keys(r["title"], r["setname"], arcade_meta) & public_games)
        if not same_game and title not in public_titles:
            continue
        label = _same_game_label(r, arcade_meta, fork_info, repo_maps)
        base = _same_game_base(r, arcade_meta) if same_game else title
        if not label or norm_key(label) == norm_key(base):
            log(f"  duplicate title {title!r}: gated row kept it (label {label!r}) [{r['source_id']}]")
            continue
        arcade_titles[key] = (f"{base} ({label})", r["title"])
        log(f"  gated-row retitle: {r['title']} -> {base} ({label}) [{r['source_id']}]")


def _ideal_arcade_title(raw, sn, arcade_meta):
    """Human-ideal display title for an arcade row, derived from the MAME DAT
    description (which carries the colons/punctuation/caps that MRA filenames
    can't) with the raw MRA-derived name as tie-breaker and fallback.

    Rules, in order: ARCADE_TITLES override; if MAME's bracketed alt name
    ("Chuugokuryuu 2001 [Dragon World 2001]") IS our raw name, the raw
    (Western) name wins; if the whole raw name matches the whole desc, use
    MAME's styling (picking the first name of an "A / B" alt pair); if the
    desc matches a non-first " - "-separated segment of the raw name, the MRA
    crammed alt names together — keep the first (familiar) one; if it matches
    only the first segment, the MRA carries a subtitle MAME lacks — keep raw;
    otherwise MAME's canonical name wins outright. A "(Bootleg)" marker is
    re-added when the raw name carried one, and any existing trailing
    (qualifier) survives verbatim — it's there to disambiguate sibling rows."""
    e = arcade_meta.get((sn or "").lower()) if sn else None
    desc = (e or {}).get("desc") or ""
    if sn in ARCADE_TITLES:
        return ARCADE_TITLES[sn]  # verbatim: pinned titles carry their own qualifier
    m = re.search(r"\s*[\(\[]", raw)
    paren = raw[m.start():].strip() if m else ""
    raw_base = (raw[:m.start()] if m else raw).strip()
    if not desc:
        return raw
    else:
        mame = _strip_trailing_parens(desc)
        bracket = re.search(r"\s*\[([^\]]+)\]", mame)
        if bracket and norm_key(bracket.group(1)) == norm_key(raw_base):
            base = raw_base
        else:
            if bracket:
                mame = mame.replace(bracket.group(0), "").strip()
            first = _strip_trailing_parens(mame.split(" / ")[0]) if " / " in mame else mame
            if norm_key(mame) == norm_key(raw_base):
                base = first
            else:
                segs = [s for s in (x.strip() for x in re.split(r"\s*-\s+", raw_base)) if s]
                hit = next((i for i, s in enumerate(segs)
                            if norm_key(s) in (norm_key(mame), norm_key(first))), None)
                if hit is not None and hit > 0:
                    base = segs[0]
                elif hit == 0 and len(segs) > 1:
                    base = raw_base
                else:
                    base = first
    if "bootleg" in raw_base.lower() and "bootleg" not in base.lower():
        base += " (Bootleg)"
    return (base + (" " + paren if paren else "")).strip()


def _humanize_arcade_titles(data, arcade_meta):
    """Swap every arcade row's title for its human-ideal form. The original
    title moves to `mt` (only when it changed): it stays the join key for the
    image manifest (tools/fetch_images.py matches manifest entries by it) and
    doubles as a hidden search alias, so a discarded alt name ("Puck Man",
    "Green Beret") still finds the row. A rename is skipped when it would
    collide with another row's title — distinct rows must stay distinct."""
    # rmcores rows are already retitled "<Game> (rmCores)" by export-web's
    # arcade_titles pass; leave that alone rather than let MAME's description
    # re-derive a name that collides with the Distribution row.
    rows = [r for r in data if r.get("base") == "Arcade" and r.get("src") != "rmcores"]
    proposed = {id(r): _ideal_arcade_title(r["title"], r.get("sn"), arcade_meta)
                for r in rows}
    # Public rows resolve collisions among themselves only, so a Patreon beta
    # of the same game (same setname, same MAME desc — e.g. Jotego's Turtles
    # in Time beta next to Coin-Op's public core) can never strip a public
    # row of its clean name; the beta yields and keeps its raw MRA title.
    pub_counts = Counter(proposed[id(r)] for r in rows if not r.get("beta"))
    all_counts = Counter(proposed.values())
    n = 0
    for r in rows:
        new = proposed[id(r)]
        counts = all_counts if r.get("beta") else pub_counts
        if new == r["title"] or counts[new] > 1:
            continue
        # a same-game retitle already stashed the raw MRA title in mt — that
        # one is the join key/alias and must survive a second rename here
        r.setdefault("mt", r["title"])
        r["title"] = new
        n += 1
    log(f"  humanized {n} arcade titles from MAME descriptions")


def _dat_field(setname, dat, field):
    """A DAT field for a setname, falling back to its parent setname."""
    if not setname or not dat:
        return ""
    sl = setname.lower()
    v = (dat.get(sl) or {}).get(field) or ""
    if v:
        return v
    parent = (dat.get(sl) or {}).get("parent")
    return (dat.get(parent) or {}).get(field) or "" if parent else ""


def _filter_tag_map():
    """(source_id, catalog path) -> the update_all download-filter term that
    selects this file's core.

    update_all's downloader installs only whitelisted cores when downloader.ini
    carries a `filter` line with positive terms; the terms it matches are the
    tags each db stamps on its files (Downloader_MiSTer docs/download-filters.md;
    '-' and '_' are stripped from terms before matching, so the hyphenated
    forms emitted here equal the dbs' bare dictionary terms). Rows carry the
    term as `ft` so the site's favorites-export dialog can concatenate a
    per-db filter string. Tags are read from the live dbs at export time --
    authoritative, never derived from file names. Granularity is per CORE in
    every db (an MRA carries its core's tag: arcadejt1942, arcadedecocassette),
    so one starred game selects the whole core. Fail-soft throughout: a fetch
    failure or an untagged file just means no `ft`, and the dialog lists those
    rows as not exportable (three DECO Cassette games genuinely lack a core
    tag upstream as of 2026-07)."""
    out = {}
    generic = {"arcade", "arcadecores", "arcaderbfsonly"}
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    rbf_core = re.compile(r"_(?:Console|Computer|Other|Utility)/([^/]+?)(?:_\d{6,8})?\.rbf$")
    for source in SOURCES:
        try:
            d = _load_db(source)
        except Exception as e:
            log(f"  filter-tag join: {source['id']} fetch failed ({e}); its rows ship without ft")
            continue
        groups = {}  # tag id -> [alias terms]; aliases share one id (nes/nintendo)
        for term, tid in d.get("tag_dictionary", {}).items():
            groups.setdefault(tid, []).append(term)
        # Dbs with no tag_dictionary (blahm1d) tag files with plain strings,
        # which the downloader matches as-is. There the per-core term is the
        # tag an MRA shares with exactly one shipped _Arcade/cores rbf, minus
        # tags on every file ('arcade', the db's own name).
        core_tags = set()
        if not d.get("tag_dictionary"):
            files = d.get("files", {})
            on_rbfs = Counter(t for p, m in files.items()
                              if "/cores/" in p.lower() and p.lower().endswith(".rbf")
                              for t in set(m.get("tags", [])) if isinstance(t, str))
            everywhere = set.intersection(*(set(m.get("tags", [])) for m in files.values())) if files else set()
            core_tags = {t for t, n in on_rbfs.items() if n == 1 and t not in everywhere}
        # Dbs that skip the arcade<core> convention (rmcores tags both the
        # MRA and its rbf 'rmnightslashers'): the per-core term is the tag
        # named after a shipped _Arcade/cores rbf, date suffix stripped.
        rbf_stems = {norm(core_name(title_from_path(p))) for p in d.get("files", {})
                     if "/cores/" in p.lower() and p.lower().endswith(".rbf")}
        n = 0
        # pinned alternatives-only games an archive carries (Distribution's
        # mra_alternatives) are rows too, tagged like any db file
        archived = {p: m for p, m in _archived_orphans(source["id"], d).items() if m}
        for path, meta in {**d.get("files", {}), **archived}.items():
            aliases = [sorted(groups.get(t, [])) for t in meta.get("tags", [])]
            term = None
            if path.endswith(".mra"):
                # the per-core arcade tag is the only arcade-prefixed one
                # beyond the generic trio ('arcadia' is a console tag but
                # doesn't match the prefix). Verified single across all three
                # dbs; sorted() keeps a hypothetical tie deterministic.
                cands = sorted(a for al in aliases for a in al
                               if a.startswith("arcade") and a not in generic)
                if cands:
                    term = "arcade-" + cands[0][len("arcade"):]
                else:
                    named = sorted(a for al in aliases for a in al if norm(a) in rbf_stems)
                    named = named or sorted(t for t in meta.get("tags", []) if t in core_tags)
                    term = named[0] if named else None
            else:
                m = rbf_core.search(path)
                if m:
                    # non-arcade core: the tag whose alias equals the rbf name
                    # (SNES matches 'snes' among snes/supernintendo/...)
                    want = norm(m.group(1))
                    term = next((a for al in aliases for a in al if norm(a) == want), None)
            if term:
                out[(source["id"], path)] = term
                n += 1
        log(f"  filter-tag join: {source['id']}: {n} files tagged")
    return out


def _shipped_rbf_index(con):
    """{source_id: {stem_lower: (rbf_key, display_stem)}} of every _Arcade/cores
    file each db ships (core_files, dated or not). Feeds _resolve_shipped_rbf."""
    idx = {}
    for r in con.execute("SELECT source_id, path, rbf FROM core_files"):
        stem = title_from_path(r["path"])
        idx.setdefault(r["source_id"], {})[stem.lower()] = (r["rbf"], core_name(stem))
    return idx


def _resolve_shipped_rbf(source_id, tag, shipped):
    """Resolve an MRA's <rbf> tag to the core file its db actually ships, the
    way MiSTer's MRA loader does (support/arcade/mra_loader.cpp get_rbf): a
    file matches when its name starts with the tag followed by `_` or `.`
    (also with an `Arcade-` prefix), case-insensitive, and the greatest
    filename wins. One deliberate difference: a tag that names a shipped core
    outright keeps it (key-stable for every existing row) even when a longer
    sibling would win MiSTer's tie-break; the prefix walk only runs when the
    tag names nothing. Coin-Op leans on that rule: its MRAs say <rbf>blkheart</rbf>
    while the file is blkheart_mister_20260909.rbf, so the tag alone matches
    nothing on a card or in core_files (GitHub issues #9/#10: the on-device
    app read those games as not installed, and the site never joined their
    build date). Returns (core, rbf_key): `core` is what data.json shows and
    the app looks for on the card (the tag when it already names a shipped
    file, else the resolved stem minus its date), `rbf_key` the date-stripped
    lowercase key core_files/core_hashes use. None when the db ships no
    matching file (unresolved tags keep the raw value; see the export tripwire)."""
    stems = (shipped or {}).get(source_id) or {}
    if not tag or not stems:
        return None
    tl = tag.lower()
    if tl in stems:  # names a shipped file outright (zerowing_20240404 pins)
        return tag, stems[tl][0]
    for key, disp in stems.values():
        if key == tl:  # names a shipped core (the common case)
            return tag, key
    best = None
    for stem in stems:
        if stem.startswith(tl + "_") or stem.startswith("arcade-" + tl + "_") \
                or stem == "arcade-" + tl:
            if best is None or stem > best:
                best = stem
    if best is None:
        return None
    key, disp = stems[best]
    return disp, key


def _source_row_visible(row, shipped):
    """Ongo lists community MRAs whose core it does not ship; keep those out.
    Delisted sources (DELISTED_SOURCES) and other dbs' copies of their cores
    stay out too."""
    if delisted_row(row):
        return False
    return (row["source_id"] != "ongo" or
            _resolve_shipped_rbf("ongo", row["rbf"], shipped) is not None)


def arcade_family(sn, meta):
    """Known MAME clone root; unknown or broken ancestry has no family."""
    name = (sn or "").strip().lower()
    seen = set()
    while name and name not in seen:
        entry = (meta or {}).get(name)
        if entry is None:
            return ""
        seen.add(name)
        parent = (entry.get("parent") or "").strip().lower()
        if not parent or parent == name:
            return name
        name = parent
    return ""


def arcade_family_members(meta):
    """Known clone setnames per root, for MRAs without parent/ZIP metadata."""
    members = {}
    for name in meta or {}:
        root = arcade_family(name, meta)
        if root and name != root:
            members.setdefault(root, []).append(name)
    return {root: sorted(names) for root, names in members.items()}


def _built_from_core(source_id, core):
    """The Distribution core a third-party console/computer rbf is a build of,
    or '' when the rbf is its own machine. rmCores ships rmonic79's builds of
    MiSTer-devel cores under an rm-prefixed rbf (rmNeoGeo = the NeoGeo core
    plus his CRT geometry), so both coexist on one card; the row borrows the
    base core's title, year, maker and photo. Only cores we already describe
    qualify, so an rm core for a machine we have never listed stays raw."""
    if source_id == "rmcores" and core.startswith("rm"):
        base = core[2:]
        if base in CORE_YEAR or base in CONSOLE_MANUFACTURER or base in COMPUTER_MANUFACTURER:
            return base
    return ""


def _web_row(r, arcade_titles=None, arcade_meta=None, arcade_cats=None, arcade_setnames=None,
             repo_maps=None, arcade_mad=None, dat_desc_index=None, arcade_specs=None,
             core_files=None, ft_map=None, core_hashes=None, shipped_rbfs=None, mra_specs=None,
             family_members=None, arcade_mature=None):
    """Map a catalog row to the slim record the site renders."""
    system = r["system"]
    base = _BASE_LABEL.get(system, system.title())
    manufacturer = r["manufacturer"] or ""
    sn = ""
    forced_mt = None
    core_key = None  # core_files/core_hashes key once the rbf tag is resolved
    built_from = ""  # non-arcade: the Distribution core this rbf is a build of
    if system == "arcade":
        title, forced_mt = (arcade_titles or {}).get(
            (r["source_id"], r["path"]), (r["title"], None))
        date = (r["release_date"] or "")[:10]
        date_kind = "debut" if date else ""
        # setname for metadata joins: prefer catalog.setname, else the image
        # manifest's resolved setname (backfilled rows have it only there), else
        # recover it by matching the title against the DAT's descriptions — this
        # unlocks year/manufacturer/genre for setname-less rows (coinop/libretro).
        sn = r["setname"] or (arcade_setnames or {}).get(title) or ""
        if not sn and dat_desc_index:
            sn = dat_desc_index.get(_norm_arcade_title(title), "")
        # genre from catver (pins, set, DAT parent) → the frozen tables → the
        # DB's own column (a `genre` pass stored it; translated when it still
        # carries catver's old top-level name); manufacturer from the MRA (DB)
        # → MAME DAT by setname → by parent. Fills the clone-setname genre gaps
        # and the Toaplan/Nichibutsu/UPL manufacturer gaps.
        genre = (genre_for(sn, arcade_cats or {}, arcade_meta or {})
                 or arcade_genre(sn, title)
                 or LEGACY_GENRE.get(r["genre"] or "", r["genre"] or ""))
        if not manufacturer:
            manufacturer = _dat_field(sn, arcade_meta, "manufacturer")
        # the FPGA core (rbf) the game runs on. Multi-game cores (jtcps2, ST-V,
        # Neogeo, …) are why many titles share one MiSTer date — surfacing it
        # explains/disambiguates those clumps. Blank for the ~58 setname-less
        # Toaplan/SNK titles whose catalog row never captured an rbf.
        core = (r["rbf"] or "").strip()
        # The tag names the core the way MiSTer resolves it, which need not be
        # a filename (Coin-Op's <rbf>blkheart</rbf> loads blkheart_mister_*.rbf
        # by prefix). Export the shipped file's name so the on-device app finds
        # it on the card, and key the build-date/hash joins below on it too.
        hit = _resolve_shipped_rbf(r["source_id"], core, shipped_rbfs)
        if hit:
            core, core_key = hit
    else:
        # the Core column shows (and links) the core name for non-arcade rows too
        core = core_name(r["title"])
        # cores: strip the date suffix from the display name (date has its own
        # column), then swap in the human title where the rbf name isn't one
        title = SYSTEM_TITLES.get(core, _CORE_DATE_RE.sub("", r["title"]).rstrip("_ "))
        built_from = _built_from_core(r["source_id"], core)
        if built_from:
            # "Neo Geo (rmCores)": the machine first, the build's db as the
            # trailing qualifier, like the rm arcade rows
            title = f"{SYSTEM_TITLES.get(built_from, built_from)} ({_core_label(r, None, {})})"
        # prefer the real MiSTer debut (per-core repo) over the build-date suffix
        debut = (r["release_date"] or "")[:10]
        if debut:
            date, date_kind = debut, "debut"
        else:
            date = core_build_date(r["title"]) or ""
            date_kind = "build" if date else ""
        genre = ""
        cn = built_from or core
        if not manufacturer:
            if system == "console":
                manufacturer = CONSOLE_MANUFACTURER.get(cn, "")
            elif system == "computer":
                manufacturer = COMPUTER_MANUFACTURER.get(cn, "")
    year = r["year"] or ""
    if not year and system in ("console", "computer"):
        year = CORE_YEAR.get(built_from or core_name(r["title"]), "")
    # '?' also covers placeholder MRA years like '20??' (cps1mult), which the
    # frozen override table should beat
    if system == "arcade" and (not year or "?" in year):
        year = arcade_year(sn, title) or _dat_field(sn, arcade_meta, "year") or year
    # Last Updated = the newest *shipped* build (what update_all delivers), not
    # repo activity: non-arcade cores carry it in the rbf filename's _YYYYMMDD
    # suffix, and arcade rows get their core rbf's filename date (harvested
    # from the dbs' _Arcade/cores/ entries; own source first — see the lookup
    # builder in cmd_export_web). An MRA content update also ships (dip/ROM
    # fixes update_all pulls), so it can bump the date too. The repo's latest
    # commit — the old meaning of this column — moves to `act` (detail-panel
    # "Latest commit"): commits land before builds ship, so it was recency-
    # inflating the sort. Rows with no shipped signal fall back to the commit
    # date rather than going blank (Jotego's undated rbfs, where the jtcores
    # per-folder commit date is the best per-core signal that exists;
    # NeoGeoPocket's undated filename).
    commit_d = (r["last_update"] or "")[:10] if "last_update" in r.keys() else ""
    # bd/bh: the shipped rbf's own build date and md5, kept apart from the
    # MRA/debut adjustments below. They exist for the on-device app's card
    # status: `updated` answers "what's new" (it moves on an MRA-only fix and
    # floors at the debut commit date), so comparing it with the card's rbf
    # filename date reads as "older build" when nothing newer ships. bh is the
    # only per-build signal for undated rbfs (Jotego), where the card is
    # current exactly when its file matches the db's hash.
    bd, bh = "", ""
    if system == "arcade":
        core_key = core_key or core.lower()
        srcs = (core_files or {}).get(core_key, {})
        bd = srcs.get(r["source_id"]) or max(srcs.values(), default="")
        hashes = (core_hashes or {}).get(core_key, {})
        if r["source_id"] in hashes:
            bh = hashes[r["source_id"]]
        elif hashes:
            # no own-source file: follow the newest dated build, else any
            best = max(hashes, key=lambda sid: srcs.get(sid, ""))
            bh = hashes[best]
        updated = bd
        # an MRA hash change after ingest is a shipped update to this title
        # (equal first_seen/last_changed just means "never touched since seed")
        fs, lc = r["first_seen"] or "", r["last_changed"] or ""
        if lc and lc > fs:
            updated = max(updated, lc[:10])
        updated = updated or commit_d
    else:
        bd = core_build_date(r["title"]) or ""
        bh = (r["hash"] or "") if "hash" in r.keys() else ""
        updated = bd or commit_d
    # last link in the fallback chain: the debut build is itself a shipped
    # build, so updated floors at the debut date. max() (not `or`) also floors
    # rows whose shipped file predates their debut (title added later to an
    # already-built shared core): at debut update_all delivers the row's full
    # deliverable for the first time, so a row-level last-shipped date earlier
    # than the row's existence is a paradox, not information. One-time clamp
    # against the frozen debut; later signals still only move it forward.
    updated = max(updated, date) if (updated and date) else (updated or date)
    repo = _repo_for(r, core, repo_maps or {})
    row = {
        "title": title,
        "base": base,
        "genre": genre,
        "date": date,
        "date_kind": date_kind,
        "year": year,
        "manufacturer": manufacturer,
        "core": core,
        "deprecated": False,
    }
    if system != "arcade" and r["source_id"] == "distribution_mister" and r["path"]:
        directory, _, filename = r["path"].rpartition("/")
        shipped_core = core_name(title_from_path(filename))
        family = build_family(shipped_core)
        if directory == "_Computer" and family and repo == family[1]:
            machine, _, label = family
            row.update(sys=machine, year=CORE_YEAR[machine],
                       manufacturer=COMPUTER_MANUFACTURER[machine], rbf_path=r["path"],
                       build_label=label)
            row["title"] = SYSTEM_TITLES[machine]
            if label != "Standard":
                row["title"] += f" ({label})"
        if (directory, shipped_core) in SHARED_CORE_PROJECTS:
            row["rbf_path"] = r["path"]  # a system-name launch cannot distinguish these builds
            if shipped_core != core:
                row["core_id"] = core
                row["core"] = shipped_core
                row["sys"] = core
                if core == "MSX1":
                    row["title"] = "MSX (MSX1, MSX2, MSX2+ and turboR)"
    # updated == date just means "never touched since debut" — still worth a cell
    if updated:
        row["updated"] = updated
    # shipped rbf build date/md5 for the on-device card status (see above);
    # absent when the current dbs ship no core file for the row
    if bd:
        row["bd"] = bd
    if bh:
        row["bh"] = bh
    # repo activity (latest commit) — panel-only, omitted when it adds nothing
    if commit_d and commit_d != updated:
        row["act"] = commit_d
    if repo:
        row["repo"] = repo
    # a build of another core (rmNeoGeo -> NeoGeo): the panel shows that
    # machine's photo. `core` stays the shipped rbf, which launch buttons and
    # the on-device app match on (launching NeoGeo would start the other build)
    if built_from:
        row["sys"] = built_from
    # which downloader database ships this entry. The ingested dbs are
    # disjoint (no title appears in two), so one value is the whole truth;
    # the frontend maps the raw id to a display name and search tokens.
    if "source_id" in r.keys() and r["source_id"]:
        row["src"] = r["source_id"]
        # update_all download-filter term for this row's core (_filter_tag_map);
        # absent when the current db carries no core tag for the file.
        ft = (ft_map or {}).get((r["source_id"], r["path"]))
        if ft:
            row["ft"] = ft
    # Patreon-gated: listed but labeled - the frontend badges the row and the
    # panel explains the key requirement per source. Feeds skip these. `gate`
    # is the source's filter term (jtbeta, coinop-collection-alpha, ...); the
    # frontend and the device app word the badge and the Details line from it.
    if "beta" in r.keys() and r["beta"]:
        row["beta"] = True
        if "gate" in r.keys() and r["gate"]:
            row["gate"] = r["gate"]
    # system rows only: arcade rows share rbfs with these (System E games run on
    # the SMS core), and a console-flavoured note is wrong on a game row. If a
    # per-arcade-core note ever lands (e.g. jts18 CRT sync), give it its own dict.
    # a multi-build machine (BUILD_FAMILIES) carries one note under its machine name
    note_core = row["sys"] if row.get("build_label") else core
    if system != "arcade" and note_core in CORE_NOTES:
        row["note"] = CORE_NOTES[note_core]
    if system != "arcade" and core in DEPRECATED_CORES:
        row["deprecated"] = True
        row["note"] = DEPRECATED_CORES[core]
    if system == "arcade":
        # SD-card-relative MRA path (e.g. "_Arcade/Defender (Red Label).mra"):
        # the display title strips the qualifiers the filename carries, so the
        # site's launch-on-MiSTer button needs the real path shipped explicitly
        if "path" in r.keys() and r["path"]:
            row["mra"] = sd_path(r["source_id"], r["path"])
        # same-game retitles keep the raw MRA title as mt: manifest join key,
        # feeds event-matching key, and hidden search alias
        if forced_mt and forced_mt != title:
            row["mt"] = forced_mt
        # the row's own MAME setname ("ROM name"). Distinct from the screenshot
        # key (img), which can be a shared/borrowed setname.
        if sn:
            row["sn"] = sn
            family = arcade_family(sn, arcade_meta)
            if family:
                row["family"] = family
                members = (family_members if family_members is not None
                           else arcade_family_members(arcade_meta)).get(family, [])
                if members:
                    row["family_sets"] = members
        # multi-monitor cabinets: 2 or 3 screens, from the MAME desc qualifier
        # ("(dual screen)"/"(triple screen)") or the ARCADE_SCREENS pins;
        # omitted for ordinary single-screen games
        m = re.search(r"\((dual|triple) screen\)",
                      ((arcade_meta or {}).get(sn.lower()) or {}).get("desc", ""), re.I)
        scr = {"dual": 2, "triple": 3}[m.group(1).lower()] if m else ARCADE_SCREENS.get(sn.lower())
        if scr:
            row["scr"] = scr
        # MAD metadata (rotation/resolution/players/controls/flip), display-ready
        row.update(mad_for(sn, arcade_mad or {}, arcade_meta or {}))
        # Provisional MAME, explicit launch-file and reviewed source metadata.
        # Resolution is reviewed separately, never guessed from pixel size. MAD
        # always wins (we only fill blanks); `prov` flags these for gray display
        # and they self-heal — once MAD has the value, the cell is no longer
        # blank so no provisional fill happens.
        sp = specs_for(sn, arcade_specs or {}, arcade_meta or {})
        # Vector monitor (current MAME's display type). Its own flag, not a
        # Resolution value: `res` is what the MiSTer core outputs (31kHz for
        # these), which CRT owners need. Omitted for raster games.
        if sp.get("vec"):
            row["vec"] = 1
        # Keep previously hand-reviewed descriptions when modern MAME adds a
        # generic input layout for the same game.
        pin = arcade_specs_pin(sn, title)
        mra = (mra_specs or {}).get(r["source_id"], {}).get(r["path"], {})
        reviewed = sp.get("_reviewed", {})
        legacy = sp.get("_legacy", {})
        sp = merge_specs(sp, mra, legacy,
                         {**pin, "_source": PIN_SOURCE}, reviewed)
        prov = [k for k in ("rot", "res", "plr", "ctl", "spc")
                if not row.get(k) and sp.get(k)]
        for k in prov:
            row[k] = sp[k]
        # Zero is a supplied value. Never replace a curated zero with a MAME
        # count, or infer zero from an older cached description that omitted it.
        # Don't introduce generic current-MAME button slots into a curated
        # movement-only description. Preserve legacy numeric fills already in
        # the public feed; their later correction is a separate reviewed change.
        legacy_buttons = legacy.get("buttons")
        if "buttons" not in row and "buttons" in sp and (
                not row.get("ctl") or "ctl" in prov or legacy_buttons is not None):
            row["buttons"] = sp["buttons"]
            prov.append("buttons")
        if prov:
            row["prov"] = prov
            row["prov_src"] = {k: sp["_sources"][k] for k in prov if sp["_sources"].get(k)}
        # hardware-verified boot orientation where the core boots the opposite
        # vertical rotation from the cabinet (see ARCADE_BOOT_ROTATION).
        # Compared against the row's final rot (MAD or provisional) each build,
        # never stored: the marker appears/retires as MAD rot and flip move.
        boot = ARCADE_BOOT_ROTATION.get(sn.lower()) if sn else None
        if boot and row.get("rot") and boot != row["rot"] and row.get("flip") != "Yes":
            row["brot"] = boot
        # mature content (catver marker or a MATURE_OVERRIDES pin); absent
        # otherwise. The site and the on-device app can blur or hide it.
        if mature_for(sn, arcade_mature or set(), arcade_cats or {}, arcade_meta or {}):
            row["mat"] = 1
    return row


# Rows the repo resolvers can't reach, keyed by lowercase core/rbf: cores whose
# repo doesn't follow the MiSTer-devel/<core>_MiSTer naming the crawls expect
# (so catalog.repo stayed empty), multi-game arcade cores with no Arcade-<rbf>
# repo, and third-party cores. Pinned in code, same philosophy as the
# frozen-date maps; hand-verified against GitHub.
FROZEN_REPOS = {
    "st-v": "MiSTer-devel/Saturn_MiSTer",          # ST-V rbf is built from the Saturn repo
    "sms": "MiSTer-devel/SMS_MiSTer",              # Sega System E arcade rows run on the SMS core
    "jtngp": "jotego/jtcores/tree/master/cores/ngp",
    "neogeopocket": "jotego/jtcores/tree/master/cores/ngp",
    "neogeopocket-color": "jotego/jtcores/tree/master/cores/ngpc",
    "skysmasher": "rmonic79/Arcade_SkySmasher_MiSTer",  # original project; official fork ships identical bytes
    "atari5200": "MiSTer-devel/Atari800_MiSTer",   # 5200 rbf is built from the Atari800 repo
    "intellivision": "MiSTer-devel/Intv_MiSTer",
    "ay-3-8500": "MiSTer-devel/AY-3-8500-MiSTer",
    "scv": "MiSTer-devel/SuperCassetteVision_MiSTer",
    "epochgalaxyii": "MiSTer-devel/EpochGalaxy2_MiSTer",
    "samcoupe": "MiSTer-devel/SAM-Coupe_MiSTer",
    "ondra_spo186": "MiSTer-devel/OndraSPO186_MiSTer",
    "homelab": "MiSTer-devel/Homelab-MiSTer",
}
# Arcade rows whose catalog row has no rbf at all (pre-enrich rows); the live
# MRAs declare the rbf, hand-resolved here by exact catalog title.
FROZEN_TITLE_REPOS = {
    "Flash Boy (DECO)": "MiSTer-devel/Arcade-DECOCassette_MiSTer",
    "Ocean to Ocean (DECO)": "MiSTer-devel/Arcade-DECOCassette_MiSTer",
    "Space Demon": "MiSTer-devel/Arcade-SpaceFirebird_MiSTer",
}


def verified_project_links(con, rows, shipped):
    """Public links are resolved separately from the repo used for dating and naming.
    Match only the current binary from the row's own source. An external project
    in a community feed must belong to its publisher; redistributors may mirror cores.
    """
    cache = CACHEDIR / "official_core_projects.json"
    official = json.loads(cache.read_text(encoding="utf-8"))["files"] if cache.exists() else {}

    def official_link(path, digest):
        saved = official.get(path)
        if saved and saved[0] == digest:
            if len(saved[1]) == 1:
                return saved[1][0]
            if len(saved[1]) > 1:
                return ""  # explicit conflict: suppress an unverified name/title guess

    by_core = {}
    by_filename = {}
    for f in con.execute("SELECT source_id,path,rbf,hash,download_repo FROM core_files ORDER BY path COLLATE NOCASE"):
        sid, path = f["source_id"], f["path"]
        repo = f["download_repo"]
        if sid == "distribution_mister":
            repo = official_link(path, f["hash"])
        else:
            publisher = OPTIN_DB_SOURCES.get(sid, (None,))[0]
            if not (repo and publisher and repo.lower() != publisher.lower()
                    and repo.split("/")[0].lower() == publisher.split("/")[0].lower()):
                repo = None
        # A date-pinned launcher selects that exact file; an undated name selects
        # the newest build. Include misses so an older file cannot supply its link.
        by_filename[sid, title_from_path(path).lower()] = repo
        by_core[sid, f["rbf"]] = repo

    links = {}
    for r in rows:
        sid, path = r["source_id"], r["path"]
        if r["system"] == "arcade":
            tag = (r["rbf"] or "").strip()
            if sid == "distribution_mister" and tag.lower() in FROZEN_REPOS:
                continue  # retain explicitly curated original projects
            match = _resolve_shipped_rbf(sid, tag, shipped)
            if not match:
                continue
            if tag.lower() in shipped[sid]:
                repo = by_filename.get((sid, tag.lower()))
            else:
                repo = by_core.get((sid, match[1]))
        elif sid == "distribution_mister":
            repo = official_link(path, r["hash"])
        else:
            continue
        if repo is not None:
            existing = r["repo"] or ""
            # GitHub ignores repository-name casing. Keep a valid spelling in the
            # catalogue; branch names, on the other hand, are case sensitive.
            if repo.count("/") == 1 and existing.lower() == repo.lower():
                repo = existing
            links[sid, path] = repo
    return links


def _repo_for(r, core, repo_maps):
    """GitHub path (after github.com/) for a catalog row's core repo, or ''.

    Prefer verified shipped-file evidence, then the existing date-source
    repo and core-specific fallbacks. A verified conflict has an empty link.
    """
    projects = repo_maps.get("projects", {})
    key = (r["source_id"], r["path"])
    if key in projects:
        return projects[key]
    repo = (r["repo"] or "").strip() if "repo" in r.keys() else ""
    if repo:
        # catalog stores Jotego rows as 'jotego/jtcores (cores/<x>)' — turn the
        # display form into a browsable monorepo path
        m = re.fullmatch(r"(\S+) \((\S+)\)", repo)
        return f"{m.group(1)}/tree/master/{m.group(2)}" if m else repo
    lc = (core or "").lower()
    if lc:
        folder = (repo_maps.get("jt") or {}).get(lc)
        if folder:
            return f"jotego/jtcores/tree/master/cores/{folder}"
        repo = (repo_maps.get("arcade") or {}).get(lc)
        if repo:
            return repo
        if lc in FROZEN_REPOS:
            return FROZEN_REPOS[lc]
    if r["source_id"] == "ongo":
        return "OngoGablogian/MiSTer_Ongo"
    return FROZEN_TITLE_REPOS.get((r["title"] or "").strip(), "")


# Cores no longer in any current DB but worth showing for the record. The Sega
# Genesis core was retired and replaced by the MegaDrive core (same console);
# dates from its archived repo (MiSTer-devel/Genesis_MiSTer, earliest..last rbf).
EXTRA_WEB_ROWS = [
    {
        "title": "Genesis", "base": "Console", "genre": "",
        "date": "2018-06-02", "date_kind": "debut", "year": "1988",
        "manufacturer": "Sega", "core": "Genesis", "deprecated": True,
        "repo": "MiSTer-devel/Genesis_MiSTer",
        # final rbf in the archived repo's releases/ (core retired for MegaDrive)
        "updated": "2023-02-24",
    },
]


def repair_coinop_rows(con):
    """Idempotent self-heal: before join_repos_to_catalog was scoped to the
    Distribution source, its parentheses-stripping title fallback matched a few
    coinop rows to unrelated MiSTer-devel repos (Coin-Op's Boogie Wings landed
    on rmonic79's Arcade-BoogieWings), dragging that repo's commit date in as
    the panel's "Latest commit". Clear the leak, then give every coinop row
    Coin-Op's own distribution repo — they publish no per-core repos, so that
    is the one right link. Runs every export; matches nothing once healed."""
    con.execute("UPDATE catalog SET last_update=NULL "
                "WHERE source_id='coinop' AND repo LIKE 'MiSTer-devel/%'")
    con.execute("UPDATE catalog SET repo=? WHERE source_id='coinop'",
                (COINOP_REPO,))


def apply_orphan_alternatives(con):
    """Pin each ORPHAN_ALTERNATIVES row's setname, rbf and debut onto its
    catalog row. enrich-mra never reads alternative MRAs, and a row first
    crawled after seeding is stamped with crawl day as its debut, so without
    this the row would lack its MAME joins and show a fresh date for an old
    game. Runs every export; a no-op until the snapshot has the row."""
    for (sid, path), pin in ORPHAN_ALTERNATIVES.items():
        con.execute("UPDATE catalog SET setname=?, rbf=?, release_date=? "
                    "WHERE source_id=? AND path=?",
                    (pin["setname"], pin["rbf"], pin["debut"], sid, path))


def warn_date_anomalies(con):
    """Tripwire for the Operation Wolf failure mode: a row that only just
    appeared (first seen after DETECTION_EPOCH, so its detection-day debut is
    ground truth) displaying a release_date more than a year older than its
    arrival means some core-level backfill clobbered the per-title date.
    Renamed rows are immune (the snapshot carries their original first_seen),
    and so are ORPHAN_ALTERNATIVES rows: an old game read late, its debut
    hand-verified. Warn-only: on GitHub Actions the ::warning:: line surfaces
    as a run annotation, so a regression is visible without failing the refresh."""
    rows = con.execute(
        "SELECT source_id, title, path, release_date, first_seen FROM catalog "
        "WHERE first_seen >= ? AND release_date IS NOT NULL "
        "AND date(substr(release_date,1,10)) < date(substr(first_seen,1,10), '-365 days')",
        (DETECTION_EPOCH,),
    ).fetchall()
    for r in rows:
        if (r["source_id"], r["path"]) in ORPHAN_ALTERNATIVES:
            continue
        msg = (f"DATE ANOMALY: '{r['title']}' ({r['path']}) first seen "
               f"{r['first_seen'][:10]} but shows debut {r['release_date'][:10]} - "
               f"a core-level date sweep likely overwrote its detection-day debut")
        log("  " + msg)
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::warning::{msg}")


def duplicate_titles(data):
    """{title: [rows]} for every display title more than one exported row
    carries. Two rows reading the same in the table, the panel header and a
    shared link is the failure mode the same-game gate, the gated-row
    qualifier and the ARCADE_TITLES pins exist to prevent; whatever slips past
    all three shows up here."""
    groups = {}
    for d in data:
        groups.setdefault(d.get("title") or "", []).append(d)
    return {t: g for t, g in groups.items() if t and len(g) > 1}


def warn_duplicate_titles(data):
    """Warn-only tripwire like warn_unshipped_rbfs: one line per duplicated
    display title, naming each row's db/core/setname so the fix (a pin, a
    label) is obvious from the log."""
    for title, grp in sorted(duplicate_titles(data).items()):
        who = ", ".join(f"{d.get('src')}/{d.get('core')}/{d.get('sn')}" for d in grp)
        msg = f"DUPLICATE TITLE: {title!r} shipped by {len(grp)} rows ({who})"
        log("  " + msg)
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::warning::{msg}")


# The rotation qualifier core authors put in an MRA filename ("(vertical,
# Korea)", "(horizontal, not encrypted)"): their own word for which build of a
# game the core runs, and for some Afega sets the only place it is written down.
_MRA_ROTATION_WORD = re.compile(r"\((?:[^()]*,\s*)?(vertical|horizontal)\b", re.I)


def warn_provisional_rotation(outdir):
    """Tripwire for the Spectrum 2000 failure mode: a gray-filled rotation that
    contradicts evidence we already ship. Two independent checks:

      * the screenshot's own pixel aspect - a tall shot filed as Horizontal
      * the MRA filename's qualifier - '(vertical, Korea)' filed as Horizontal

    Scoped to rows whose rotation is a guess taken from MAME or an MRA. MAD
    rows are excluded (a curated rotation outranks both signals by design), and
    so are our own hand-pinned rows, which were read off the driver source and
    the game's attract screen when they were written. Both exclusions matter
    because the aspect test has a real false-positive mode: some screenshots
    are MAME's raw bitmap rather than the rotated presentation, which is why
    Pac-Manic Miner (a Pac-Man hack, vertical, shot 288x224) looks wrong and
    is not.

    Warn-only like warn_unshipped_rbfs. Neither signal is strong enough to stop
    an unattended 4x-daily refresh - a stale screenshot or a renamed MRA would
    wedge the whole site rather than mislabel one cell - and the gray fill
    self-heals the moment MAD reaches the setname.

    Reads the finished data.json rather than the in-memory rows: the screenshot
    dimensions are re-applied to the file afterwards by _retag_image_dims()."""
    try:
        data = json.loads((outdir / "data.json").read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"  (skipping provisional-rotation check: {exc})")
        return
    for d in data:
        if "rot" not in (d.get("prov") or []):
            continue
        if (d.get("prov_src") or {}).get("rot", "") == PIN_SOURCE:
            continue
        vertical = d["rot"].startswith("Vertical")
        disputes, w, h = [], d.get("img_w"), d.get("img_h")
        if w and h and w != h and (h > w) != vertical:
            disputes.append(f"its {w}x{h} screenshot is {'vertical' if h > w else 'horizontal'}")
        named = _MRA_ROTATION_WORD.search(os.path.basename(d.get("mra") or ""))
        if named and (named.group(1).lower() == "vertical") != vertical:
            disputes.append(f"its MRA is named '{named.group(1).lower()}'")
        if disputes:
            msg = (f"PROVISIONAL ROTATION: '{d['title']}' ({d.get('src')} {d.get('sn')}) is "
                   f"gray-filled {d['rot']} but " + " and ".join(disputes))
            log("  " + msg)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{msg}")


def warn_unshipped_rbfs(rows, shipped):
    """Tripwire for the Black Heart failure mode (issues #9/#10): an arcade row
    whose MRA <rbf> tag resolves to none of the files its db ships, even by
    MiSTer's prefix rule (_resolve_shipped_rbf). Such a row exports a core
    name nobody can find on a card, so the on-device app reads the game as
    missing and the build-date join stays blank. Warn-only, like
    warn_date_anomalies: on Actions the line surfaces as a run annotation.
    Sources with no core_files at all are skipped (nothing to resolve
    against), as are rows with no tag (the setname-less Toaplan/SNK rows)."""
    for r in rows:
        tag = (r["rbf"] or "").strip() if r["system"] == "arcade" else ""
        if not tag or not shipped.get(r["source_id"]):
            continue
        if _resolve_shipped_rbf(r["source_id"], tag, shipped) is None:
            msg = (f"UNSHIPPED RBF: '{r['title']}' ({r['source_id']} {r['path']}) names "
                   f"core '{tag}' but its db ships no matching _Arcade/cores file - "
                   f"the row exports a core nothing on a card will match")
            log("  " + msg)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{msg}")


def cmd_export_web(args):
    con = connect()
    # The site lives at /releases (Pages still serves from docs/); the docs root
    # just redirects there so the bare URL keeps working.
    outdir = DOCSDIR / "releases"
    outdir.mkdir(parents=True, exist_ok=True)
    apply_frozen_core_dates(con)  # always pin hand-verified core debuts before publishing
    apply_frozen_arcade_core_dates(con)  # and repo-less multi-game arcade cores
    apply_jt_frozen_dates(con)  # correct Jotego cores off the Feb-2023 monorepo-migration date
    apply_jt_beta_frozen_dates(con)  # after the jt pins: per-title beta dates win over folder dates
    repair_coinop_rows(con)  # coinop rows: fix mis-joined repos, pin their distribution repo
    join_optin_db_rows(con)  # meathax/rmcores rows: per-core repo links + frozen import debuts
    apply_orphan_alternatives(con)  # alternatives-only games: setname/rbf/debut pins
    warn_date_anomalies(con)  # tripwire: new row wearing a years-old debut
    con.commit()
    rows = con.execute("SELECT * FROM catalog").fetchall()
    # Titles a source no longer ships (last_seen behind that source's latest
    # snapshot) drop off the site: update_all can't deliver them and their
    # launch paths are dead. Catalog and events keep the history; only the
    # export skips them. Per-source cutoffs — the sources refresh at
    # different times, so a global max would wrongly hide a whole slow source.
    src_max = dict(con.execute(
        "SELECT source_id, MAX(last_seen) FROM catalog GROUP BY source_id"))
    fresh, dropped = [], []
    for r in rows:
        ok = (r["last_seen"] or "") >= (src_max.get(r["source_id"]) or "")
        (fresh if ok else dropped).append(r)
    if dropped:
        rows = fresh
        log(f"  skipped {len(dropped)} no-longer-distributed rows: "
            + ", ".join(sorted(r["path"].rsplit('/', 1)[-1] for r in dropped)[:8])
            + ("..." if len(dropped) > 8 else ""))
    # repo-link fallbacks for arcade rows whose catalog.repo is empty: Jotego
    # rbf -> jtcores monorepo folder, and rbf -> arcade_repos by core name
    # (arcade_repos.core is 'Arcade-<Name>'; the rbf is usually '<name>').
    repo_maps = {
        "jt": {("jt" + f[0]).lower() if not (f[1] or "").strip() else f[1].strip().lower(): f[0]
               for f in con.execute("SELECT folder, rbf FROM jt_cores")},
        "arcade": {(c or "").lower().replace("arcade-", "", 1): repo
                   for repo, c in con.execute("SELECT repo, core FROM arcade_repos")},
    }
    # shipped-build dates for arcade cores, harvested from the dbs'
    # _Arcade/cores/ entries at snapshot time (see upsert_core_files). Keyed
    # rbf -> {source_id: date}: a row prefers its own source's file (that's the
    # one its update_all download comes from), falling back to the newest
    # across sources only when its own db ships none — sources CAN reuse an
    # rbf name for different builds. The hash-`changed` stamp is deliberately
    # NOT read here: every Jotego release wave rebuilds all ~74 binaries
    # bit-differently (verified across snapshots), so it would mass-bump every
    # Jotego row to the wave date; those rows keep their per-folder jtcores
    # commit date instead.
    core_files = {}
    for r in con.execute("SELECT source_id, rbf, build_date FROM core_files WHERE build_date IS NOT NULL"):
        cur = core_files.setdefault(r["rbf"], {})
        if r["build_date"] > cur.get(r["source_id"], ""):
            cur[r["source_id"]] = r["build_date"]
    # md5 of each source's newest rbf per core name (undated files included:
    # they are Jotego's whole inventory). Feeds the bh card-status field.
    core_hashes = {}
    for r in con.execute("SELECT source_id, rbf, build_date, hash FROM core_files "
                         "WHERE hash IS NOT NULL ORDER BY build_date"):
        core_hashes.setdefault(r["rbf"], {})[r["source_id"]] = r["hash"]
    # every shipped _Arcade/cores file per db, for resolving MRA <rbf> tags
    # that name a core by prefix rather than by filename (_resolve_shipped_rbf)
    shipped_rbfs = _shipped_rbf_index(con)
    repo_maps["projects"] = verified_project_links(con, rows, shipped_rbfs)
    # fork parentage for _core_label: who really authored a MiSTer-devel fork
    fork_info = {r["repo"].lower(): r for r in con.execute(
        "SELECT repo, is_fork, parent_owner FROM arcade_repos")}
    family_keys = {machine: [r["k"] for r in con.execute(
        "SELECT k,path FROM row_keys WHERE source_id='distribution_mister' AND path GLOB ?",
        (f"_Computer/{machine}*.rbf",))
        if pattern.fullmatch(core_name(title_from_path(r["path"])))]
        for machine, (pattern, *_rest) in BUILD_FAMILIES.items()}
    con.close()
    rows = [r for r in rows if _source_row_visible(r, shipped_rbfs)]
    # Drop arcade region/revision/bootleg variants (MiSTer files them under
    # _Arcade/_alternatives/); the site shows only the mainline title per game.
    # The exception is a game that ships with no mainline set at all
    # (ORPHAN_ALTERNATIVES): its alternative is the only row it can have.
    rows = [r for r in rows if not (
        r["system"] == "arcade" and _alternative_path(r["path"])
        and (r["source_id"], r["path"]) not in ORPHAN_ALTERNATIVES)]
    # Drop arcade BIOS/placeholder rows that aren't games (e.g. the IGS PGM BIOS,
    # which has no year/screenshot and just clutters the list).
    rows = [r for r in rows if not (
        r["system"] == "arcade" and (r["setname"] or "").lower() in ARCADE_EXCLUDE_SETNAMES)]
    # Drop 2-player link-cable duplicates of handhelds already listed 1-player.
    rows = [r for r in rows if not (
        r["kind"] == "core" and core_name(r["title"]) in DUPLICATE_VARIANT_CORES)]
    warn_unshipped_rbfs(rows, shipped_rbfs)
    # arcade fill sources (cached; no-op if absent): DAT for year/manufacturer/
    # parent, catver for genre, and the image manifest's resolved setnames (many
    # backfilled rows carry a setname only there, not in catalog.setname).
    arcade_meta = load_arcade_dat_meta()
    rows = fold_sibling_variants(rows, arcade_meta)
    rows, heirs = distribution_takeovers(rows, arcade_meta)
    arcade_cats = local_catver()
    arcade_mature = local_catver_mature()
    arcade_setnames = load_manifest_setnames()
    arcade_mad = local_mad()
    # provisional specs (rotation/players/controls) for rows MAD hasn't reached
    arcade_specs = local_specs()
    mra_specs = local_mra_specs()
    # reverse index for rows with no setname anywhere: recover it from the title
    dat_desc_index = build_dat_desc_index(arcade_meta)
    # update_all filter terms for the favorites export (fresh db fetch; fail-soft)
    ft_map = _filter_tag_map()
    # Display the clean mainline name, but keep the qualifier where the stripped
    # base name collides among kept rows (genuinely distinct hardware/publisher
    # versions that share a base, e.g. Kangaroo / Kangaroo (Atari) / (Bootleg)).
    # Beta rows are counted separately so a Patreon beta arriving (or leaving)
    # can never change what an already-public row displays: the public counts
    # ignore betas, and a beta takes the clean base only when no public row
    # uses it and no other beta wants it. An ORPHAN_ALTERNATIVES row yields the
    # same way, for the same reason: listing an old game late must not retitle
    # a row already on the site (Midway's "Space Invaders Part II (Midway,
    # Cocktail)" would otherwise strip Taito's row back to its raw MRA name).
    # A console conversion (PlayChoice-10, Mega-Tech...) yields likewise: it
    # keeps its own platform qualifier and the arcade original keeps its name.
    def orphan(r):
        return ((r["source_id"], r["path"]) in ORPHAN_ALTERNATIVES
                or _console_conversion(r))
    counts = Counter(_arcade_base(r["title"]) for r in rows
                     if r["system"] == "arcade" and not r["beta"] and not orphan(r))
    beta_counts = Counter(_arcade_base(r["title"]) for r in rows
                          if r["system"] == "arcade" and r["beta"])
    orphan_counts = Counter(_arcade_base(r["title"]) for r in rows
                            if r["system"] == "arcade" and not r["beta"] and orphan(r))
    # Public implementations get source/core labels using the same ROM-set
    # identity as gated rows. Betas stay outside this pass, so their arrival
    # cannot rename a public title; graduation labels both public versions.
    same_game_labels = _public_arcade_labels(rows, arcade_meta, fork_info, repo_maps)
    # arcade_titles: (display title, raw title to keep as `mt` or None). The
    # raw MRA title must survive as mt on retitled rows — it is the image-
    # manifest join key, the feeds' event-matching key and the search alias.
    arcade_titles = {}
    for r in rows:
        if r["system"] == "arcade":
            b = _arcade_base(r["title"])
            label = same_game_labels.get((r["source_id"], r["path"]))
            if label:
                arcade_titles[(r["source_id"], r["path"])] = (
                    f"{_same_game_base(r, arcade_meta)} ({label})", r["title"])
            elif r["source_id"] == "rmcores" and b.lower().startswith("rm "):
                # Site convention: a title starts with the game, the dev's mark
                # is a trailing qualifier -- "Night Slashers (rmCores)" sorts and
                # reads next to the Distribution row instead of under "r". The
                # raw "rm ..." MRA name survives as mt (search alias / manifest
                # key), so typing what the MiSTer menu shows still finds it.
                arcade_titles[(r["source_id"], r["path"])] = (
                    f"{b[3:]} ({_core_label(r, fork_info, repo_maps)})", r["title"])
            else:
                if r["beta"]:
                    clean = counts[b] + orphan_counts[b] == 0 and beta_counts[b] == 1
                elif orphan(r):
                    clean = counts[b] == 0 and orphan_counts[b] == 1
                else:
                    clean = counts[b] == 1
                arcade_titles[(r["source_id"], r["path"])] = (b if clean else r["title"], None)
    # Recognize the game even when sources spell it differently (1941's
    # hyphen used to strip [CoC], while Willow kept its raw filename). Only
    # the gated row takes a source label; public names stay stable.
    _label_gated_arcade_titles(rows, arcade_titles, arcade_meta, fork_info, repo_maps)
    family_members = arcade_family_members(arcade_meta)
    data = [_web_row(r, arcade_titles, arcade_meta, arcade_cats, arcade_setnames, repo_maps,
                     arcade_mad, dat_desc_index, arcade_specs, core_files, ft_map,
                     core_hashes, shipped_rbfs, mra_specs, family_members, arcade_mature)
            for r in rows]
    # deep-link key persistence needs each row's catalog identity; stripped
    # again before data.json is written (_assign_row_keys pops them)
    for r, d in zip(rows, data):
        d["_src"], d["_path"] = r["source_id"], r["path"]
        heir_of = heirs.get((r["source_id"], r["path"]))
        if heir_of:
            d["_heir_of"] = heir_of
    # Human-ideal arcade titles (colons, punctuation, one name per game) from
    # the MAME descs. Must run AFTER _web_row — the setname/genre/screenshot
    # joins above all key on the raw MRA-derived title.
    _humanize_arcade_titles(data, arcade_meta)
    attach_arcade_patches(data, arcade_meta)  # `pt` + patched family_sets
    attach_same_game_groups(data, arcade_meta)  # `g`: one game on several cores
    data.extend(EXTRA_WEB_ROWS)
    # sort: arcade first by date then title, cores after; keep it stable/predictable
    data.sort(key=lambda d: (d["base"], d["date"] or "9999", d["title"].lower()))
    pending_keys = _assign_row_keys(data, outdir)  # 'k': the per-row deep-link fragment (#<k>)
    _check_key_stability(outdir / "data.json", data)  # hard gate: keys never move
    _flush_row_keys(pending_keys)
    _assign_update_batches(data)  # 'b': which refresh first shipped this row's Last Updated
    for machine, keys in family_keys.items():
        attach_family_builds(data, machine, keys)
    (outdir / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    # NOTE: outdir/index.html is a hand-maintained static page and the single
    # source of truth. export-web deliberately does NOT regenerate it — it used
    # to write a duplicate copy of the HTML kept in a Python constant, which
    # kept silently reverting front-end edits on the next export. The page is
    # fully data-driven (fetches data.json at runtime), so only data.json needs
    # regenerating. The same rule covers DOCSDIR/index.html (the site root):
    # it's the hand-maintained landing page (was the daily zine 2026-07-11 to
    # 2026-07-28), not a redirect — export-web must never write it.
    _backfill_arcade_images(data)  # give brand-new arcade titles an ADB/libretro shot
    _retag_image_dims()  # re-apply img/img_w/img_h that regenerating data.json drops
    from tools.flyer_catalog import retag as retag_flyers
    retag_flyers()
    warn_duplicate_titles(data)
    warn_provisional_rotation(outdir)  # needs the dims the re-tag just restored
    _write_feeds(outdir)  # RSS feeds from the events table (needs final data.json)
    _write_site_meta(outdir)  # last-updated stamp, bumped only when data.json changes
    _write_app_tables(outdir)  # the device app's source and core tables, from index.html
    log(f"web export written to {outdir}")
    log(f"  data.json: {len(data)} rows")
    log(f"  update_all filter terms (ft): {sum(1 for d in data if d.get('ft'))}")
    by_base = {}
    for d in data:
        by_base[d["base"]] = by_base.get(d["base"], 0) + 1
    log(f"  by type: {by_base}")
    log(f"  arcade with genre: {sum(1 for d in data if d['genre'])}")
    norepo = [d for d in data if not d.get("repo")]
    log(f"  repo link: {len(data) - len(norepo)} resolved, {len(norepo)} without")
    if norepo:
        sample = ", ".join(f"{d['title']} [{d['core'] or '-'}]" for d in norepo[:8])
        log(f"    e.g. {sample}")
    n_rot = sum(1 for d in data if d.get("rot"))
    n_prov = sum(1 for d in data if d.get("prov"))
    log(f"  arcade with rotation: {n_rot}/{by_base.get('Arcade', 0)} "
        f"({n_prov} rows carry provisional specs)")
    # Shipped rows where current MAME overruled the 2003-era rotation. A short,
    # reviewable list by design: anything new here is either a MAME correction
    # (which we now follow) or a parsing regression (which we would not).
    overruled = sorted({(d["title"], (d.get("sn") or "").lower()) for d in data
                        if (arcade_specs.get((d.get("sn") or "").lower()) or {}).get("_rot_superseded")})
    log(f"  rotation, current MAME over mame2003-plus: {len(overruled)} shipped rows")
    for title, sn in overruled:
        was = arcade_specs[sn]["_rot_superseded"]
        log(f"    {title} [{sn}]: {was} -> {arcade_specs[sn]['rot']}")
    n_brot = sum(1 for d in data if d.get("brot"))
    log(f"  boot-rotation markers (brot): {n_brot}/{len(ARCADE_BOOT_ROTATION)} curated")
    log(f"  mature rows (mat): {sum(1 for d in data if d.get('mat'))}")


SITE_ROOT = "https://misterzine.fyi/"
SITE_URL = SITE_ROOT + "releases/"

# (filename, channel-name suffix, event types included, channel description)
FEEDS = [
    ("feed.xml", "All changes",
     ("new", "updated"),
     "New cores/games and shipped updates in the public MiSTer databases, from the daily "
     "tracker crawl. Filtered variants: feed-new.xml (new only), feed-updates.xml (updates only)."),
    ("feed-new.xml", "New cores & games",
     ("new",),
     "Cores and arcade games newly added to the public MiSTer databases. "
     "See feed.xml for updates too."),
    ("feed-updates.xml", "Updates",
     ("updated",),
     "Shipped updates to existing cores and arcade games in the public MiSTer databases. "
     "See feed.xml for new releases too."),
]


def _rfc822(iso):
    return email.utils.format_datetime(
        dt.datetime.fromisoformat((iso or "").replace("Z", "+00:00")))


def attach_family_builds(data, machine, historical_keys):
    """Keep physical rows for SD-card clients. The site and RSS show the machine once."""
    builds = sorted((r for r in data if r.get("sys") == machine and r.get("build_label")),
                    key=lambda r: (r.get("bd", ""), r["rbf_path"]), reverse=True)
    if not builds:
        return
    lead = builds[0]
    lead["build_title"] = SYSTEM_TITLES[machine]
    lead["builds"] = [{key: r[key] for key in ("k", "core", "build_label", "rbf_path", "bd", "ft") if key in r}
                      for r in builds]
    lead["build_aliases"] = sorted((set(historical_keys) | {r["k"] for r in builds}) - {machine})
    for r in builds[1:]:
        r["build_parent"] = machine


def _assign_row_keys(data, outdir=None):
    """Stamp a stable, unique, URL-safe deep-link key ('k') on every row: the
    site opens #<k> as that row's detail panel, and the RSS items link there.

    Keys are PERSISTED in the row_keys table: a row keeps the key it first
    published forever, however its display title changes later (favorites,
    #-deep-links, shared ?fav= URLs and the seen-state divider all hang off
    k). A stored key wins unconditionally; only rows without one derive a key,
    using the original chain — MAME setname (short, familiar) for arcade rows
    with a unique sn, the core token for non-arcade rows, slugified title
    otherwise, numeric suffix + log warning on residual collisions. A derived
    key currently owned by a row ABSENT from this export is adopted (moved to
    the new owner): dated rbf paths churn on every rebuild, and a core that
    vanishes for a snapshot and returns must reclaim its key, not mint '-2'.
    On an empty table the previous published data.json seeds it, so the very
    first run can retitle rows without moving anything. A row marked _heir_of
    (distribution_takeovers) adopts the hidden row's key the same way. Returns
    the planned table writes for the caller to flush AFTER its key-move
    tripwire passes; also strips the transient _src/_path/_heir_of fields off
    the rows."""
    slug = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    con = connect()
    stored = {(r["source_id"], r["path"]): r["k"] for r in
              con.execute("SELECT source_id, path, k FROM row_keys")}
    con.close()
    pending = []
    if not stored and outdir is not None:
        prev = Path(outdir) / "data.json"
        if prev.exists():
            for d in json.loads(prev.read_text(encoding="utf-8")):
                if d.get("src") and d.get("mra") and d.get("k"):
                    stored[(d["src"], d["mra"])] = d["k"]
                    # seeded mappings go to the table too (incl. currently
                    # absent rows, whose keys stay reclaimable), else the next
                    # run would find a half-filled table and re-derive
                    pending.append(("insert", (d["src"], d["mra"]), d["k"]))
            log(f"  seeded {len(stored)} row keys from published data.json")
    owners = {k: ident for ident, k in stored.items()}
    present = {(d["_src"], d["_path"]) for d in data if d.get("_path")}
    # keys of surviving rows are spoken for before any derivation runs
    taken = {k for k, ident in owners.items() if ident in present}
    sn_counts = Counter(d.get("sn") for d in data if d.get("sn"))
    # a Patreon beta sharing a public row's setname (Jotego's tmnt2 beta vs
    # Coin-Op's public tmnt2) must not cost the public row its bare-setname
    # key — the public row keeps it, the beta slugs.
    pub_sn_counts = Counter(d.get("sn") for d in data
                            if d.get("sn") and not d.get("beta"))
    n_stored, n_new = 0, 0
    for d in data:
        ident = (d.pop("_src", None), d.pop("_path", None))
        heir_of = d.pop("_heir_of", None)
        if ident[1] and ident in stored:
            d["k"] = stored[ident]
            n_stored += 1
            continue
        sn = d.get("sn")
        if heir_of in stored and stored[heir_of] not in taken:
            # a Distribution row taking over another db's game
            # (distribution_takeovers): the game's key follows it even when
            # the Distribution's set derives another one
            k = stored[heir_of]
        elif d["base"] == "Arcade" and sn and (
                sn_counts[sn] == 1
                or (not d.get("beta") and pub_sn_counts[sn] == 1)):
            k = sn
        elif d["base"] != "Arcade" and d.get("core"):
            k = d.get("core_id") or d["core"]
        else:
            k = slug(d["title"])
        if k in taken:
            k = slug(d["title"])
        n = 2
        while k in taken:
            log(f"  WARNING: deep-link key collision on {k!r} ({d['title']})")
            k = f"{slug(d['title'])}-{n}"
            n += 1
        taken.add(k)
        d["k"] = k
        if ident[1]:
            n_new += 1
            if k in owners:  # held by a departed row: move it, don't re-insert
                pending.append(("adopt", ident, k))
            else:
                pending.append(("insert", ident, k))
            owners[k] = ident
    log(f"  row keys: {n_stored} stored, {n_new} derived")
    return pending


def _flush_row_keys(pending):
    """Persist the key assignments _assign_row_keys planned. Called only after
    the key-move tripwire passed. Fail-soft per row: a constraint surprise
    logs and skips (the key is already in this export's data.json; derivation
    reruns next export), never takes down the publish."""
    if not pending:
        return
    con = connect()
    ts = now_iso()
    done = 0
    for op, (src, path), k in pending:
        try:
            if op == "adopt":
                con.execute("UPDATE row_keys SET source_id=?, path=?, assigned_at=? WHERE k=?",
                            (src, path, ts, k))
            else:
                con.execute("INSERT INTO row_keys(source_id, path, k, assigned_at) "
                            "VALUES(?,?,?,?)", (src, path, k, ts))
            done += 1
        except sqlite3.Error as e:
            log(f"  WARNING: row_keys write failed for {k!r}: {e}")
    con.commit()
    con.close()
    log(f"  row_keys: {done} recorded")


def _assign_update_batches(data):
    """Stamp every row with the publish run its CURRENT Last Updated value first
    went live ('b'), so the site can order one date's block by arrival instead
    of alphabetically.

    Why: the tracker refreshes 4x a day but `updated` is day-granular, so a row
    found in the afternoon used to slot alphabetically into rows that had been
    showing that date since the morning. Measured over the 21 days to
    2026-09-08: of 885 rows arriving in a later same-day run, 626 (71%) landed
    BELOW rows already on screen, a median of 5 and up to 205 rows deep. The
    batch number is minted per export run, so every row of one run ties exactly
    and later runs sort strictly above earlier ones inside the same date.

    Assigned once and never revised: a row keeps its number until `updated`
    itself moves, so a block's order is permanent — the same property the core
    tiebreak was written to protect. Deliberately per ROW, not per core cluster:
    sharing one number across a core's same-day rows would let one late arrival
    drag rows the visitor already read back up the table, and would mean a row's
    position could change without the row changing.

    Persisted in row_batches keyed on `k`, the one identity the pipeline
    guarantees stable (_check_key_stability is its hard CI gate) — dated rbf
    paths churn on every rebuild, so (source_id, path) would not do. The sqlite
    is committed by CI, which is the whole persistence mechanism. On an empty
    table every row is new and ties at batch 1, so the first export after this
    lands renders in exactly today's order; real ordering starts with the next
    run that moves any row's `updated`. Fail-soft: a DB write that goes wrong
    logs and leaves the value in this export's data.json (it re-derives next
    run), it never takes down the publish."""
    con = connect()
    stored = {r["k"]: (r["updated"], r["batch"], r["stamped_at"]) for r in
              con.execute("SELECT k, updated, batch, stamped_at FROM row_batches")}
    nxt = max((b for _, b, _ in stored.values()), default=0) + 1
    ts = now_iso()
    pending = []
    for d in data:
        k = d.get("k")
        if not k:
            continue
        upd = d.get("updated") or ""
        prev = stored.get(k)
        if prev and prev[0] == upd:
            d["b"] = prev[1]
            d["mz"] = _mz_date(prev[1], prev[2])
            stamped = prev[2]
        else:
            d["b"] = nxt
            d["mz"] = _mz_date(nxt, ts)
            stamped = ts
            pending.append((k, upd, nxt))
        # the raw (filename) date is what row_batches stores and compares, so
        # a capped row is not re-stamped every run; only the export is capped
        capped = _cap_future_build(upd, stamped)
        if capped != upd:
            log(f"  FUTURE BUILD DATE: {d.get('title')!r} ({d.get('core')}) build {upd} "
                f"first seen {str(stamped)[:10]}, shown as {capped}")
            d["updated"] = capped
    if not pending:
        con.close()
        return
    done = 0
    for k, upd, b in pending:
        try:
            con.execute("INSERT OR REPLACE INTO row_batches(k, updated, batch, stamped_at) "
                        "VALUES(?,?,?,?)", (k, upd, b, ts))
            done += 1
        except sqlite3.Error as e:
            log(f"  WARNING: row_batches write failed for {k!r}: {e}")
    con.commit()
    con.close()
    log(f"  update batches: {done} rows entered batch {nxt}")


FUTURE_BUILD_GRACE_DAYS = 1  # a dev east of UTC legitimately stamps "tomorrow"


def _cap_future_build(updated, stamped_at):
    """A build cannot have shipped later than the day the tracker first picked
    it up. Build dates come from the rbf filename, which devs type by hand:
    TomSVR_semicom_20261023.rbf was published on 2026-10-21 and sat at the top
    of the Build Date sort for two days as the newest thing on MiSTer. The cap
    is the row_batches stamp (the one per-(row, build) first-seen the pipeline
    keeps, never revised) plus one day of grace: a filename dated one day ahead
    of the db is routine for devs east of UTC and is kept as typed, so the
    column agrees with the file visitors download. Deterministic: the stamp
    never moves, so a capped date never jumps on a later run."""
    if not updated or not stamped_at:
        return updated
    cap = dt.date.fromisoformat(str(stamped_at)[:10]) + dt.timedelta(days=FUTURE_BUILD_GRACE_DAYS)
    return min(updated, cap.isoformat())


def _mz_date(batch, stamped_at):
    """'mz' = the day MisterZine last logged a change to this row (new listing
    or new build): the row_batches stamp, day-granular like the other date
    columns, the batch number staying the within-day tiebreak. Batch 1 is the
    2026-09-09 cold start that stamped every then-existing row at once, which
    is not a change date anyone observed, so those rows export blank rather
    than 1184 rows all reading the same fake day (no recency inflation). The
    site shows this as the opt-in 'Changed on MisterZine' column."""
    if not stamped_at or not batch or batch <= 1:
        return ""
    return str(stamped_at)[:10]


def _check_key_stability(prev_path, data):
    """The one deliberate CI blocker: a published deep-link key must never
    move (favorites, #-links, shared ?fav= URLs and seen-state would silently
    break for every visitor). Compares against the previously published
    data.json by row identity — arcade rows on (src, mra), non-arcade on
    (src, core), extras on title — and aborts the export before anything is
    written if a surviving row changed k. If a key change is ever truly
    intended, edit the row_keys table and commit the DB with the change."""
    if not prev_path.exists():
        return
    def ident(d):
        if d.get("mra"):
            return ("mra", d.get("src"), d["mra"])
        if d.get("core"):
            return ("core", d.get("src"), d.get("base"), d.get("core_id") or d["core"])
        return ("title", d.get("title"))
    old = {}
    for d in json.loads(prev_path.read_text(encoding="utf-8")):
        old.setdefault(ident(d), d.get("k"))
    moved = [f"{d.get('title')}: {old[ident(d)]} -> {d.get('k')}"
             for d in data
             if old.get(ident(d)) and d.get("k") != old[ident(d)]]
    if moved:
        raise SystemExit("ROW KEY MOVED (would break favorites/deep links): "
                         + "; ".join(moved[:10]))
    log("  row keys: 0 moved")


def _write_feeds(outdir):
    """Write RSS 2.0 feeds to releases/ from the events table (the daily db
    hash-diffs — i.e. things update_all actually delivers, not repo commits).

    Deliberate properties:
    - DETERMINISTIC bytes: the item set, order, and lastBuildDate all derive
      from event data, never from build time — a no-news rerun emits identical
      files, so the CI commit gate stays quiet.
    - Site-visible rows only: an event that doesn't match a served data.json
      row (an _alternatives MRA, an excluded setname, a dropped 2P dup) makes
      no item, so the feed can never leak what the site hides.
    - Rename pairs collapse: a core rebuild shows as removed+new dated
      filenames in one batch; the new-path event is reported as an update.
      Plain 'removed' events make no items.
    Runs AFTER the image re-tag so data.json rows carry img/img_slots."""
    data = json.loads((outdir / "data.json").read_text(encoding="utf-8"))
    orphan_listed = {(sid, sd_path(sid, path)): v["listed"]
                     for (sid, path), v in ORPHAN_ALTERNATIVES.items()}
    by_path = {}    # arcade rows: (source, MRA path), the event's own identity
    by_title = {}   # arcade rows: (source, raw MRA title (mt when humanized) / display title)
    by_core = {}    # non-arcade rows: core token
    by_rbf = {}     # arcade rows grouped by core rbf token (core-rebuild events)
    families = {}   # machine -> its one site row (BUILD_FAMILIES)
    for d in data:
        if d.get("builds") and d.get("sys") in BUILD_FAMILIES:
            families[d["sys"]] = dict(d, k=d["sys"], title=SYSTEM_TITLES[d["sys"]])
        if d.get("base") == "Arcade":
            if d.get("src") and d.get("mra"):
                by_path[(d["src"], d["mra"])] = d
            by_title.setdefault((d.get("src"), d.get("mt") or d["title"]), d)
            by_title.setdefault((d.get("src"), d["title"]), d)
            if d.get("core"):
                # date-stripped: a row pinned to zerowing_20240404 belongs to
                # the zerowing core's rebuild events (the event title is the
                # new dated stem, keyed the same way below)
                by_rbf.setdefault(core_name(d["core"]).lower(), []).append(d)
        elif d.get("core"):
            by_core.setdefault((d.get("core_id") or d["core"]).lower(), d)
    con = connect()
    events = con.execute(
        "SELECT ts, source_id, path, title, system, event_type FROM events "
        "WHERE event_type IN ('new','updated','removed') ORDER BY ts DESC, path LIMIT 3000"
    ).fetchall()
    con.close()
    if not events:
        return
    renamed = set()
    family_updates = {}

    def family_of(e):
        fam = e["system"] == "computer" and build_family(core_name(e["title"]))
        row = fam and families.get(fam[0])
        return row if row and e["source_id"] == row["src"] else None
    for e in events:
        if e["event_type"] == "removed" and classify(e["path"])[1] == "core":
            renamed.add((e["ts"], e["source_id"], e["system"], core_name(e["title"])))
        fam = family_of(e)
        if fam and e["event_type"] != "removed":
            build = (core_build_date(e["title"]) or "", e["path"])
            fkey = (fam["k"], e["ts"])
            family_updates[fkey] = max(build, family_updates.get(fkey, build))
    cutoff = (dt.datetime.fromisoformat(events[0]["ts"]) - dt.timedelta(days=30)).isoformat()
    core_rebuilds = set()   # (source_id, date, rbf token) with a core-rebuild event
    for e in events:
        if e["ts"] < cutoff:
            break
        if (e["event_type"] == "updated" and e["system"] == "arcade"
                and e["path"].replace("\\", "/").lower().startswith("_arcade/cores/")):
            core_rebuilds.add((e["source_id"], e["ts"][:10], core_name(e["title"]).lower()))
    items = []
    seen_events = set()
    seen_items = set()
    for e in events:
        if e["ts"] < cutoff:
            break
        if e["event_type"] == "removed":
            continue
        # a doubled CI run (same upstream db timestamp) can log the identical
        # event twice; keep one so the feed never carries duplicate guids
        ekey = (e["ts"], e["source_id"], e["path"], e["event_type"])
        if ekey in seen_events:
            continue
        seen_events.add(ekey)
        if e["system"] == "arcade" and e["path"].replace("\\", "/").lower().startswith("_arcade/cores/"):
            # arcade core rebuild (dated rbf rename, see upsert_core_files):
            # the event title is the rbf stem; the rows are everything that
            # core serves (a shared rbf backs several games — Salamander
            # serves both Salamander and Lifeforce). ONE item per rebuild:
            # a Pac-Man core fix must not spam 22 per-game items.
            rows = by_rbf.get(core_name(e["title"]).lower(), [])
        elif e["system"] == "arcade":
            # the event names its row outright (source + MRA path); titles
            # are only a fallback for events older than that pairing. Title
            # matching stays inside the event's own db: source-blind, two dbs
            # shipping the same MRA name (Black Heart: Coin-Op and kuzecores)
            # both landed on whichever row came first, and kuzecores' Ordyne
            # ALTERNATIVE (hidden) announced itself as bazset's mainline
            # Ordyne, whose MRA has the same name. The event title is the raw
            # MRA stem with region qualifiers ("Dig Dug (Rev 2)"); site rows
            # show the stripped/humanized base, so try raw (kept-qualifier
            # collision rows), then the stripped base.
            sid = e["source_id"]
            row = (by_path.get((sid, sd_path(sid, e["path"])))
                   or by_title.get((sid, e["title"])) or by_title.get((sid, _arcade_base(e["title"]))))
            rows = [row] if row else []
            if (rows and e["event_type"] == "updated"
                    and (e["source_id"], e["ts"][:10], (row.get("core") or "").lower()) in core_rebuilds):
                # this game's core also shipped a rebuild today; that item is
                # the canonical announcement — don't repeat it per MRA
                continue
        else:
            core = core_name(e["title"])
            row = by_core.get(core.lower())
            fam = family_of(e)
            if fam:
                # One announcement per shipment. Select by the build date at
                # the time, so a later release cannot rewrite an older guid.
                if family_updates[(fam["k"], e["ts"])][1] != e["path"]:
                    continue
                row = fam
            rows = [row] if row else []
        # Patreon-beta rows are on the site (labeled) but never in the feeds:
        # most readers can't download them. Snapshot already logs no events
        # for them; this guards old/edge events too. Graduation is announced
        # naturally — its 'new' event lands in the same run that clears the
        # row's beta flag, so the row passes here by then.
        rows = [r for r in rows if not r.get("beta")]
        # An ORPHAN_ALTERNATIVES row is an old game listed late: its events
        # from before the listing (an MRA fix, a core rebuild it shared) are
        # not news, and must not join or change items already published.
        rows = [r for r in rows if e["ts"][:10] >= orphan_listed.get((r.get("src"), r.get("mra")), "")]
        if not rows:
            continue
        etype = e["event_type"]
        if (etype == "new" and rows[0] is families.get(rows[0].get("k"))
                and core_name(e["title"]) != BUILD_FAMILIES[rows[0]["k"]][3]):
            etype = "updated"
        if etype == "new" and (e["ts"], e["source_id"], e["system"], core_name(e["title"])) in renamed:
            etype = "updated"
        # one item per game per day: alternative MRAs strip to the same base
        # title as the mainline row, so a wave day would otherwise announce
        # the same game once per variant (events are newest-first, so the
        # freshest timestamp wins)
        ikey = (etype, e["source_id"], e["ts"][:10],
                tuple(sorted(r.get("k") or r["title"] for r in rows)))
        if ikey in seen_items:
            continue
        seen_items.add(ikey)
        items.append((etype, e, rows))
    from xml.sax.saxutils import escape
    for fname, name, types, chan_desc in FEEDS:
        # cap per feed, after filtering — a burst of updates must not starve
        # feed-new.xml of older new-title items still inside the window
        sel = [it for it in items if it[0] in types][:100]
        xml = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
               '<channel>',
               f'<title>MiSTer FPGA Core &amp; Arcade Tracker: {escape(name)}</title>',
               f'<link>{escape(SITE_URL + "?ref=rss")}</link>',
               f'<description>{escape(chan_desc)}</description>',
               '<language>en</language>',
               f'<atom:link rel="self" type="application/rss+xml" href="{escape(SITE_URL + fname)}"/>']
        if sel:
            xml.append(f'<lastBuildDate>{escape(_rfc822(sel[0][1]["ts"]))}</lastBuildDate>')
        for etype, e, rows in sel:
            label = "New" if etype == "new" else "Updated"
            rows = sorted(rows, key=lambda r: r["title"])
            row = rows[0]
            base = row.get("base", "")
            kind = base if base == "Arcade" else f"{base} core"
            if len(rows) > 1:
                kind = "Arcade core"
            # the item link opens this row's detail panel on the site (#<k>
            # deep link). The repo's commit-history URL — the release commit
            # sits at its top; an exact-commit link isn't resolvable anyway
            # (Distribution history is squashed, rbf diffs are binary) — moves
            # into the item body below. Jotego rows carry a
            # /tree/master/cores/<x> path; GitHub's path-scoped history keeps
            # the same shape as /commits/master/cores/<x>.
            link = SITE_URL + "?ref=rss" + ("#" + row["k"] if row.get("k") else "")
            repo = row.get("repo") or ""
            if "/tree/" in repo:
                hist = "https://github.com/" + repo.replace("/tree/", "/commits/", 1)
            elif repo:
                hist = f"https://github.com/{repo}/commits"
            else:
                hist = ""
            paras = []
            if len(rows) > 1:
                paras.append("Serves: " + ", ".join(r["title"] for r in rows) + ".")
            else:
                bits = [b for b in (row.get("genre"), row.get("year"), row.get("manufacturer")) if b]
                if bits:
                    paras.append(" / ".join(bits))
                if base == "Arcade" and row.get("core"):
                    paras.append(f"Core: {row['core']}")
            paras.append(f"{label} in the public MiSTer databases on {e['ts'][:10]} "
                         f"(source: {e['source_id']}).")
            html = "".join(f"<p>{escape(p)}</p>" for p in paras)
            if hist:
                html += f'<p><a href="{escape(hist)}">Commit history</a></p>'
            if len(rows) == 1 and row.get("img") and row.get("img_slots"):
                slot, img = row["img_slots"][0], urllib.parse.quote(row["img"])
                html = f'<p><img src="{SITE_ROOT}images/{slot}/{img}.png" alt=""/></p>' + html
            if len(rows) > 1:
                # a shared-rbf rebuild is one item named after the core (cased
                # per the rbf filename — row['core'] casing is unreliable);
                # the link opens the first served row's panel
                ititle = f"[{label}] {core_name(e['title'])} ({kind}, {len(rows)} games)"
            else:
                ititle = f"[{label}] {row['title']} ({kind})"
            guid = e["source_id"] + ":" + e["path"] + ":" + e["ts"]
            xml += ['<item>',
                    f'<title>{escape(ititle)}</title>',
                    f'<link>{escape(link)}</link>',
                    f'<guid isPermaLink="false">{escape(guid)}</guid>',
                    f'<pubDate>{escape(_rfc822(e["ts"]))}</pubDate>',
                    f'<category>{escape(label.lower())}</category>',
                    f'<category>{escape(kind)}</category>',
                    f'<description>{escape(html)}</description>',
                    '</item>']
        xml += ['</channel>', '</rss>', '']
        (outdir / fname).write_text("\n".join(xml), encoding="utf-8")
        log(f"  {fname}: {len(sel)} items")


def _write_site_meta(outdir):
    """Write releases/meta.json with a 'last updated' timestamp that advances
    ONLY when the served data.json content actually changes. We hash the final
    data.json bytes (after the image re-tag) and compare to the hash recorded on
    the previous export; if identical, we keep the old timestamp so re-running
    the pipeline with no real change doesn't move the displayed date/time."""
    data_path = outdir / "data.json"
    meta_path = outdir / "meta.json"
    digest = hashlib.sha256(data_path.read_bytes()).hexdigest()
    prev = {}
    if meta_path.exists():
        try:
            prev = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
    if prev.get("hash") == digest and prev.get("updated"):
        updated = prev["updated"]
    else:
        updated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    # rows count feeds the landing page's "N cores & games" line
    rows = len(json.loads(data_path.read_text(encoding="utf-8")))
    meta_path.write_text(
        json.dumps({"updated": updated, "hash": digest, "rows": rows}), encoding="utf-8")
    log(f"  meta.json: updated={updated} ({'unchanged' if prev.get('hash') == digest else 'bumped'})")


# The on-device app (misterzine-on-device) names sources and multi-game cores
# the way this page does. It used to bake SRC_NAMES, FT_SECTIONS, OPTIN_DBS and
# CORE_NAMES in at build time, so every new source needed an app release; it
# now also fetches releases/app.json, which export-web writes from those same
# literals. index.html stays the one place to edit. The parsing mirrors the
# app's cmd/mzgen (which reads app.json for its built-in fallback).
APP_TABLES_VERSION = 1


def _js_unescape(s):
    return s.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")


def _js_body(page, name):
    """The text of `const NAME = {` ... the first `\\n};`."""
    marker = "const " + name + " = {"
    i = page.find(marker)
    if i < 0:
        raise ValueError(f"{name} not found in index.html")
    rest = page[i + len(marker):]
    j = rest.find("\n};")
    if j < 0:
        raise ValueError(f"end of {name} not found in index.html")
    return rest[:j]


def _js_flat(page, name):
    """A flat object literal of string values: quoted or bare keys, single- or
    double-quoted values, line comments dropped."""
    body = "\n".join(ln.split("//", 1)[0] for ln in _js_body(page, name).split("\n"))
    pat = re.compile(r"""(?:'((?:[^'\\]|\\.)*)'|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")""")
    out = {}
    for m in pat.finditer(body):
        key = m.group(1) if m.group(1) is not None else m.group(2)
        val = m.group(3) if m.group(3) is not None else (m.group(4) or "")
        out[_js_unescape(key)] = _js_unescape(val)
    return out


def _js_nested(page, name):
    """An object of objects (OPTIN_DBS: id -> {section, url, what}); each entry
    opens with `id: {` on its own line and closes at the next `  }` line."""
    body = _js_body(page, name)
    head = re.compile(r"^\s*(?:'([^']+)'|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*\{\s*$", re.M)
    field = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*'((?:[^'\\]|\\.)*)'")
    out = {}
    while True:
        m = head.search(body)
        if not m:
            break
        key = m.group(1) or m.group(2)
        after = body[m.end():]
        end = after.find("\n  }")
        if end < 0:
            raise ValueError(f"{name}: end of entry {key!r} not found")
        entry = re.sub(r"'\s*\+\s*\n\s*'", "", after[:end])
        out[_js_unescape(key)] = {f: _js_unescape(v) for f, v in field.findall(entry)}
        body = after[end:]
    if not out:
        raise ValueError(f"{name}: no entries found")
    return out


def _js_set(page, name):
    """The string members of `const NAME = new Set([` ... `]);`."""
    marker = "const " + name + " = new Set(["
    i = page.find(marker)
    if i < 0:
        raise ValueError(f"{name} not found in index.html")
    rest = page[i + len(marker):]
    j = rest.find("]);")
    if j < 0:
        raise ValueError(f"end of {name} not found in index.html")
    body = "\n".join(ln.split("//", 1)[0] for ln in rest[:j].split("\n"))
    return {_js_unescape(m) for m in re.findall(r"'((?:[^'\\]|\\.)*)'", body)}


def app_tables(page):
    """The app's source and core tables from index.html's text, checked the way
    mzgen checks them: every named source has an ini section, every opt-in db
    a https url and the same section."""
    core_names = _js_flat(page, "CORE_NAMES")
    names = _js_flat(page, "SRC_NAMES")
    sections = _js_flat(page, "FT_SECTIONS")
    optin = _js_nested(page, "OPTIN_DBS")
    bundled = _js_set(page, "UPDATE_ALL_INCLUDED")
    if len(core_names) < 50 or len(names) < 4:
        raise ValueError(f"extraction looks wrong: {len(core_names)} core names, {len(names)} source names")
    for src in sections:
        if src not in names:
            raise ValueError(f"FT_SECTIONS names {src!r}, SRC_NAMES does not")
    for src in bundled:
        if src not in names:
            raise ValueError(f"UPDATE_ALL_INCLUDED names {src!r}, SRC_NAMES does not")
    sources = {}
    for src, name in names.items():
        if not sections.get(src):
            raise ValueError(f"source {src!r} has a name but no FT_SECTIONS entry")
        # in_update_all: update_all's built-in selection carries the database
        # (on by default or a settings toggle); the app's Details line tells a
        # player whether to flip a toggle or write a downloader.ini section
        sources[src] = {"name": name, "section": sections[src], "db_url": "", "in_update_all": src in bundled}
    for src, o in optin.items():
        if src not in names:
            raise ValueError(f"OPTIN_DBS names {src!r}, SRC_NAMES does not")
        if not o.get("url", "").startswith("https://") or o.get("section") != sections[src]:
            raise ValueError(f"OPTIN_DBS {src!r}: url {o.get('url')!r}, section {o.get('section')!r} "
                             f"vs FT_SECTIONS {sections[src]!r}")
        sources[src]["db_url"] = o["url"]
    return {"version": APP_TABLES_VERSION, "sources": sources, "core_names": core_names}


def _write_app_tables(outdir):
    """Write releases/app.json from releases/index.html. Sorted keys, so an
    export with no table change leaves the file byte-identical."""
    tables = app_tables((outdir / "index.html").read_text(encoding="utf-8"))
    text = json.dumps(tables, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    path = outdir / "app.json"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if old != text:
        path.write_text(text, encoding="utf-8")
    log(f"  app.json: {len(tables['sources'])} sources, {len(tables['core_names'])} core names "
        f"({'unchanged' if old == text else 'written'})")


LIBRETRO_RAW = "https://raw.githubusercontent.com/libretro-thumbnails/MAME/master/{}"
LIBRETRO_TREE_API = "/repos/libretro-thumbnails/MAME/git/trees/master?recursive=1"
# Arcade Database serves per-setname native-res PNGs (the same progettoSNAPS
# captures our manual local pass extracts from the pack zips), but only to
# requests that look like a browser: plain curl / default-UA fetches 404.
# The address changed about 2026-12-05 (was media/mame.current/<folder>/<set>.png,
# which now answers 403 for every set). The manifest still records the old
# "<folder>/<set>.png" form, so ADB_KINDS maps its folder to the new name.
ADB_MEDIA = "https://adb.arcadeitalia.net/media/mame/machines/{sn}/{kind}"
ADB_KINDS = {"titles": "title", "ingames": "ingame"}
# A refused request (403/429) costs three sleeps in http_get. From 2026-12-05
# to 2026-12-24 ADB refused all of them and every refresh slept ~40 minutes,
# so after this many refusals with no hit the run stops asking ADB.
ADB_REFUSAL_LIMIT = 4
_REFUSALS = {}
ADB_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/126.0 Safari/537.36",
               "Referer": "https://adb.arcadeitalia.net/"}
# How long a recorded screenshot miss keeps being retried: a brand-new title's
# images usually appear in ADB/libretro within weeks of the core release, but a
# title absent for this long (test tapes, multigame carts, non-MAME games) is a
# permanent gap and further probing is noise. Measured from the row's debut date.
BACKFILL_RETRY_DAYS = 90


def _libretro_slug(s):
    """The on-disk image key for a title. MUST match tools/fetch_images.py slug()
    so the re-tag step (which recomputes it) finds the PNG we just saved."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _png_is_blank(body):
    """True when a PNG decodes to nothing but zero bytes, i.e. an all-black
    frame. Laserdisc games (Space Ace, Dragon's Lair) are the reason: MAME only
    drives their control board, so every upstream capture of them is a black
    screen that passes the magic-byte check and lands on the site as an empty
    popup. Any parse trouble answers False: never reject a real capture."""
    try:
        pos, raw = 8, b""
        while pos + 8 <= len(body):
            n = int.from_bytes(body[pos:pos + 4], "big")
            kind = body[pos + 4:pos + 8]
            if kind == b"IDAT":
                raw += body[pos + 8:pos + 8 + n]
            elif kind == b"IEND":
                break
            pos += 12 + n  # length + type + data + crc
        return bool(raw) and max(zlib.decompress(raw)) == 0
    except Exception:
        return False


def _fetch_png(url, dest, headers=None, label=""):
    """Download one screenshot to dest. Returns True on a valid PNG (magic-checked
    so an HTML error page never lands on disk, and blank-checked so an all-black
    capture is treated as a miss). Skips if a non-empty file is already there."""
    if dest.exists() and dest.stat().st_size > 0:
        return True
    try:
        body = http_get(url, headers=headers)
    except Exception as e:
        log(f"    {label} miss: {e}")
        if getattr(e, "code", None) in (403, 429):
            host = label.split(" ", 1)[0]
            _REFUSALS[host] = _REFUSALS.get(host, 0) + 1
        return False
    if not body or body[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    if _png_is_blank(body):
        log(f"    {label} blank (all-black capture), skipped")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return True


def _backfill_arcade_images(data):
    """Give arcade titles that debuted since the last manifest build a screenshot,
    CI-friendly (per-file GETs: no 7z, no giant progettoSNAPS packs, no MAME DAT).

    Two tiers: Arcade Database first (setname-keyed — deterministic join, and its
    PNGs are the same native-res progettoSNAPS captures as the manual local pass),
    then libretro-thumbnails matched by display name (for setname-less rows and
    setnames ADB doesn't carry). Each candidate is recorded in the manifest (with
    refs if matched, empty if not) and the following _retag_image_dims() stamps
    the refs onto data.json.

    A recorded miss is retried on later runs while the row's debut is younger
    than BACKFILL_RETRY_DAYS (sources often gain a new title's images weeks after
    the core ships — e.g. Legionnaire 2026-07-15 had an ADB shot on day one but
    nothing in libretro); after that it freezes so permanent gaps aren't probed
    forever. Deliberately-bare titles (build_manifest's NO_IMAGE_TITLES) rely on
    that freeze — their rows are old — so a NEW deliberately-bare row would need
    its own guard here. A later local build_manifest run rebuilds the whole
    manifest and upgrades adb/libretro rows to progettoSNAPS where available."""
    manifest_path = CACHEDIR / "image_manifest.json"
    if not manifest_path.exists():
        return  # no manifest to extend (cold checkout); nothing to do
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return
    # manifest entries are keyed by the raw MRA-derived title, which a
    # humanized row keeps in `mt` — always match/record with that form
    by_title = {e["title"]: e for e in manifest}

    def bare(e):
        return not (e.get("source") or e.get("title_img")
                    or e.get("snap_img") or e.get("third_img"))

    def young(r):
        try:
            age = dt.date.today() - dt.date.fromisoformat(r.get("date") or "")
        except ValueError:
            return False
        return age.days <= BACKFILL_RETRY_DAYS

    def inherit_set_art(entry, sn):
        sn = (sn or "").lower()
        matches = [e for e in manifest if e is not entry
                   and sn and (e.get("setname") or "").lower() == sn
                   and e.get("source") in ("psnaps", "adb")
                   and any(e.get(k) for k in ("title_img", "snap_img", "third_img"))]
        if not matches:
            return False
        art = max(matches, key=lambda e: sum(bool(e.get(k)) for k in
            ("title_img", "snap_img", "third_img")))
        current_score = sum(bool(entry.get(k)) for k in
                            ("title_img", "snap_img", "third_img"))
        if sum(bool(art.get(k)) for k in ("title_img", "snap_img", "third_img")) <= current_score:
            return False
        for key in ("source", "title_img", "snap_img", "third_img", "third_pack"):
            entry[key] = art.get(key)
        entry["setname"] = sn
        return True

    todo = []  # (row, manifest entry — freshly appended for unseen titles)
    manifest_changed = False
    for r in data:
        if r.get("base") != "Arcade" or r.get("deprecated"):
            continue
        entry = by_title.get(r.get("mt") or r["title"])
        if entry is None:
            entry = {"title": r.get("mt") or r["title"], "setname": None,
                     "source": None, "title_img": None, "snap_img": None,
                     "third_img": None, "third_pack": None}
            # A renamed/newly mirrored MRA can introduce a second title for an
            # existing set (e.g. Star Wars Rev 2). Reuse that set's richest
            # existing image entry instead of replacing its screenshot slots
            # with a less complete ADB lookup.
            sn = (r.get("sn") or "").lower()
            inherited = inherit_set_art(entry, sn)
            entry["setname"] = sn or None
            manifest.append(entry)
            by_title[entry["title"]] = entry
            manifest_changed = True
            if not inherited and not any(entry.get(k) for k in ("title_img", "snap_img", "third_img")):
                todo.append((r, entry))
        else:
            # An entry recorded while the row's setname was still a BIOS set
            # (before _game_setname looked past it) shows the BIOS screen for
            # every game on that board. Drop that art so the game's own set
            # is inherited or fetched below.
            sn = (r.get("sn") or "").lower()
            esn = (entry.get("setname") or "").lower()
            rebased = bool(sn and sn not in BIOS_SETNAMES and esn in BIOS_SETNAMES)
            # Likewise an entry recorded while a console conversion was the
            # only row with this clean title (PlayChoice-10 "Tecmo Bowl"):
            # once the arcade original takes the name, the title-keyed entry
            # would hand it the conversion's screenshots.
            rebased = rebased or bool(
                sn and esn.startswith(CONSOLE_CONVERSION_PREFIXES)
                and not sn.startswith(CONSOLE_CONVERSION_PREFIXES))
            if rebased:
                for key in ("source", "title_img", "snap_img", "third_img", "third_pack"):
                    entry[key] = None
                entry["setname"] = sn
                manifest_changed = True
            inherited = inherit_set_art(entry, r.get("sn"))
            manifest_changed |= inherited
            if bare(entry) and not inherited and (young(r) or rebased):
                todo.append((r, entry))  # recorded miss: retry only if no same-set art exists
    if not todo:
        if manifest_changed:
            manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False),
                                     encoding="utf-8")
        return  # steady state: no new titles, no young misses

    hits = 0
    adb_gave_up = False
    leftovers = []  # rows ADB couldn't cover; get the libretro tier
    for r, entry in todo:
        sn = (r.get("sn") or "").lower()
        if sn and not entry.get("setname"):
            entry["setname"] = sn  # record even on a miss; informative
        got = False
        for kind, field, slot in (("titles", "title_img", "title"),
                                  ("ingames", "snap_img", "snap")):
            if not sn:
                continue
            if not hits and _REFUSALS.get("adb", 0) >= ADB_REFUSAL_LIMIT:
                if not adb_gave_up:
                    adb_gave_up = True
                    msg = ("Arcade Database refused every screenshot request; "
                           "skipping it for this run (has its address changed?)")
                    log("  " + msg)
                    if os.environ.get("GITHUB_ACTIONS"):
                        print(f"::warning::{msg}")
                continue
            dest = DOCSDIR / "images" / slot / (sn + ".png")
            if _fetch_png(ADB_MEDIA.format(sn=urllib.parse.quote(sn), kind=ADB_KINDS[kind]), dest,
                          headers=ADB_HEADERS, label=f"adb {kind}/{sn}"):
                entry[field] = f"{kind}/{sn}.png"
                entry["source"] = "adb"
                got = True
        if got:
            hits += 1
        else:
            leftovers.append((r, entry))

    if leftovers:
        # The repo file tree, fetched once (cached; gitignored so re-fetched per CI run).
        tree_path = CACHEDIR / "libretro_mame_tree.json"
        tree = idx = None
        if tree_path.exists():
            tree = json.loads(tree_path.read_text(encoding="utf-8"))
        else:
            try:
                tree = gh_api(LIBRETRO_TREE_API)
                CACHEDIR.mkdir(parents=True, exist_ok=True)
                tree_path.write_text(json.dumps(tree), encoding="utf-8")
            except Exception as e:
                log(f"  libretro tier skipped: tree fetch failed ({e})")
        if tree is not None:
            sys.path.insert(0, str(ROOT / "tools"))
            try:
                import match  # normalization + region-aware candidate picking
                idx = {f: match.build_index(tree, f)
                       for f in ("Named_Titles", "Named_Snaps")}
            except Exception as e:
                log(f"  libretro tier skipped: match module unavailable ({e})")
        for r, entry in (leftovers if idx else []):
            title = entry["title"]
            res = match.resolve(title, idx)  # {folder: filename stem or None}
            got = False
            for folder, field, slot in (("Named_Titles", "title_img", "title"),
                                        ("Named_Snaps", "snap_img", "snap")):
                stem = res.get(folder)
                if not stem:
                    continue
                ref = f"{folder}/{stem}.png"
                dest = DOCSDIR / "images" / slot / (_libretro_slug(title) + ".png")
                if _fetch_png(LIBRETRO_RAW.format(urllib.parse.quote(ref)), dest,
                              label=f"libretro {ref}"):
                    entry[field] = ref
                    entry["source"] = "libretro"
                    got = True
            if got:
                hits += 1

    # An all-miss retry pass rewrites identical bytes: no git churn.
    manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False),
                             encoding="utf-8")
    log(f"  screenshot backfill: {hits}/{len(todo)} arcade titles matched (adb/libretro)")


def _retag_image_dims():
    """Re-apply the self-hosted screenshot keys (img / img_slots / img_w / img_h)
    that live only in data.json and are dropped every time export-web regenerates
    it. Runs tools/fetch_images.py in re-tag mode (no downloads, no 7z: it just
    reads the cached manifest + the PNG headers already on disk). Guarded so a
    checkout without the image cache still exports cleanly."""
    tool = ROOT / "tools" / "fetch_images.py"
    manifest = CACHEDIR / "image_manifest.json"
    if not (tool.exists() and manifest.exists()):
        log("  (skipping image re-tag: tools/fetch_images.py or manifest missing)")
        return
    try:
        subprocess.run([sys.executable, str(tool), "data"], check=True)
    except Exception as e:
        log(f"  WARNING: image re-tag failed ({e}); data.json has no screenshot keys")



# --- command: stats -------------------------------------------------------

def cmd_stats(args):
    con = connect()
    def q1(sql, *p):
        r = con.execute(sql, p).fetchone()
        return r[0] if r else 0
    print("=== misterzine database ===")
    print(f"db: {DBPATH}")
    print()
    print("Sources:")
    for r in con.execute("SELECT * FROM sources").fetchall():
        print(f"  {r['name']:<22} ts={r['last_timestamp_iso']}  fetched={r['last_fetch']}")
    print()
    print(f"Catalog rows (release units): {q1('SELECT COUNT(*) FROM catalog')}")
    for r in con.execute("SELECT system, COUNT(*) c FROM catalog GROUP BY system ORDER BY c DESC"):
        print(f"  {r['system']:<10} {r['c']}")
    print()
    dated = q1("SELECT COUNT(*) FROM catalog WHERE system='arcade' AND release_date IS NOT NULL")
    print(f"Arcade titles with a real release date: {dated}")
    print("  date sources:")
    for label, like in [("MiSTer-devel repos", "MiSTer-devel%"),
                        ("Jotego jtcores", "jotego%"),
                        ("Coin-Op commits", "Coin-Op%")]:
        n = q1("SELECT COUNT(*) FROM catalog WHERE system='arcade' AND release_date IS NOT NULL AND repo LIKE ?", like)
        print(f"    {label:<20} {n}")
    print(f"Retrospective inputs: {q1('SELECT COUNT(*) FROM arcade_repos')} MiSTer-devel repos, "
          f"{q1('SELECT COUNT(*) FROM jt_cores')} Jotego cores, "
          f"{q1('SELECT COUNT(*) FROM coinop_releases')} Coin-Op releases")
    er = con.execute("SELECT MIN(first_commit), MAX(last_commit) FROM arcade_repos").fetchone()
    print(f"  MiSTer-devel date span: {(er[0] or '?')[:10]} .. {(er[1] or '?')[:10]}")
    print()
    print(f"Dated events logged: {q1('SELECT COUNT(*) FROM events')}")
    for r in con.execute("SELECT event_type, COUNT(*) c FROM events GROUP BY event_type"):
        print(f"  {r['event_type']:<10} {r['c']}")
    print()
    print("Most recent arcade debuts (from repo history):")
    for r in con.execute("SELECT core, first_commit FROM arcade_repos ORDER BY first_commit DESC LIMIT 8"):
        print(f"  {(r['first_commit'] or '?')[:10]}  {r['core']}")
    con.close()


# --- command: build (catalog + snapshot, optionally repos) ----------------

def cmd_build(args):
    cmd_snapshot(args)
    if args.with_repos:
        cmd_repos(args)
        cmd_core_repos(args)
        cmd_jtcores(args)
        cmd_coinop(args)
        cmd_enrich_mra(args)   # year/manufacturer/rbf/setname from MRA XML (clones repos)
    cmd_genre(args)            # arcade genre from cached catver + DAT parent fallback (offline)
    cmd_mad(args)              # arcade metadata (rotation/players/controls) from MAD
    cmd_specs(args)            # legacy/current MAME supplemental specs
    cmd_export(args)
    cmd_export_web(args)       # also re-tags screenshot dims via _retag_image_dims()
    cmd_stats(args)


def main():
    ap = argparse.ArgumentParser(description="misterzine release database")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("snapshot", help="fetch DBs, diff vs last snapshot, log dated events")
    sp.add_argument("--source", choices=[s["id"] for s in SOURCES],
                    help="refresh one source only")
    sp.set_defaults(func=cmd_snapshot)

    rp = sub.add_parser("repos", help="crawl per-core arcade repos for real release dates")
    rp.add_argument("--limit", type=int, default=0, help="limit number of repos (testing)")
    rp.add_argument("--force", action="store_true", help="re-crawl even repos not pushed since last crawl")
    rp.set_defaults(func=cmd_repos)

    crp = sub.add_parser("core-repos", help="crawl console/computer/other per-core repos for debut dates")
    crp.add_argument("--limit", type=int, default=0, help="limit number of repos (testing)")
    crp.add_argument("--force", action="store_true", help="re-crawl even repos not pushed since last crawl")
    crp.set_defaults(func=cmd_core_repos)

    mp = sub.add_parser("enrich-mra", help="add year/manufacturer/rbf from MRA XML")
    mp.add_argument("--source", choices=sorted({source_id for source_id, *_ in MRA_REPOS}),
                    help="enrich one source only")
    mp.set_defaults(func=cmd_enrich_mra)

    jp = sub.add_parser("jtcores", help="backfill Jotego release dates from jtcores monorepo")
    jp.add_argument("--limit", type=int, default=0)
    jp.add_argument("--force", action="store_true", help="re-crawl even if the monorepo wasn't pushed since last crawl")
    jp.set_defaults(func=cmd_jtcores)

    cp = sub.add_parser("coinop", help="backfill Coin-Op release dates from develop commit messages")
    cp.set_defaults(func=cmd_coinop)

    gp = sub.add_parser("genre", help="add arcade genre from MAME catver.ini (joined on setname)")
    gp.set_defaults(func=cmd_genre)

    mp = sub.add_parser("mad", help="fetch arcade metadata (rotation/players/controls) from the MiSTer Arcade Database")
    mp.set_defaults(func=cmd_mad)

    ptp = sub.add_parser("patches", help="refresh the Arcade Patches (strygo) fan-patch list")
    ptp.set_defaults(func=cmd_patches)
    spp = sub.add_parser("specs", help="refresh legacy/current MAME provisional arcade specs")
    spp.set_defaults(func=cmd_specs)

    mmp = sub.add_parser("mame-meta", help="derive committed mame_meta.json.gz from the local raw MAME DAT (local pass)")
    mmp.set_defaults(func=cmd_mame_meta)

    ep = sub.add_parser("export", help="write JSON/JSONL exports from the db")
    ep.set_defaults(func=cmd_export)

    wp = sub.add_parser("export-web", help="write the static site (docs/) for GitHub Pages")
    wp.set_defaults(func=cmd_export_web)
    atp = sub.add_parser("app-tables", help="write docs/releases/app.json from index.html (export-web also does)")
    atp.set_defaults(func=lambda args: _write_app_tables(DOCSDIR / "releases"))

    stp = sub.add_parser("stats", help="print database summary")
    stp.set_defaults(func=cmd_stats)

    bp = sub.add_parser("build", help="snapshot + export + stats (add --with-repos for dates)")
    bp.add_argument("--with-repos", action="store_true", help="also crawl repos for release dates")
    bp.add_argument("--limit", type=int, default=0)
    bp.set_defaults(func=cmd_build)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
