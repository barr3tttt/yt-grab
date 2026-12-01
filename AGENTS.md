# yt-grab

High-level project memory for agents. Keep it current; append lessons on error.

## What this is
Preset CLI that turns a YouTube URL into library files on the Pi by posting to
the MeTube HTTP API: FLAC (tagged, cover art) into `/mnt/media/music/YouTube/`
and/or best-quality MKV into `/mnt/media/media/youtube/`. It is the single
"preset brain" behind three surfaces: the CLI on the Pi, a laptop ssh shim,
and a Telegram-bot skill.

## Repository map
- `yt-grab` - the whole CLI, one stdlib-only Python 3 file (installed on the Pi)
- `shim/yt-grab` - laptop shim; quotes args and execs the Pi copy over SSH
- `install.sh` - installer (`pi`, `laptop`, or `all`)
- `tests/` - unittest suite; stub MeTube HTTP server, no network
- `systemd/` - user-level systemd timer unit files for periodic reconcile

## Terminology
- **MeTube**: web GUI + HTTP API around yt-dlp; runs as two containers on the
  Pi (see the MeTube config directory): `metube` :8091 (video, with the web
  UI) and `metube-audio` :8092 with `URL_PREFIX=/audio` (audio jobs).
- **Modes**: `audio` | `video` | `both` (default `both`).
- **reconcile**: subcommand that syncs the two libraries -- backfills missing
  FLACs, removes orphan FLACs when the paired video is deleted, and triggers
  a HEOS controller reindex; also fills missing ALBUM/ARTIST tags.
  `reconcile --reset <video>` clears the recorded retry attempts for one
  video (match by MKV basename or YouTube video id). Run on a
  systemd timer every 15 minutes (installed by `./install.sh pi`).
- **pairs manifest**: durable JSON file at `~/.local/share/yt-grab/pairs.json`
  (overridable via `YT_GRAB_PAIRS_FILE`) recording known video-FLAC pairs
  (plus reconcile's per-video failed-audio attempt counters). A
  FLAC is only ever removed when it belongs to a recorded pair whose video MKV
  is gone. Audio-only downloads and unpaired FLACs are never deleted.

## Runtime conventions
- Test: `python3 -m unittest discover -s tests`
- Run: `./yt-grab <url> [audio|video|both]` (needs MeTube reachable; on the
  laptop use the shim or `YT_GRAB_*_API` env overrides)
- Install: `./install.sh` (Pi target is `~/.local/bin/yt-grab`, no sudo)
- No dependencies, no build step. Keep the CLI a single stdlib-only file.

## Environment variables
The `yt-grab` module docstring (`yt-grab --help`) is the authoritative list of
`YT_GRAB_*` overrides and their defaults.

## Audio metadata
yt-grab writes FLAC tags itself (stdlib Vorbis-comment rewrite), because
MeTube cannot deliver yt-dlp `--parse-metadata` (see 2026-09-26 lesson):
- When the title matches "Artist - Album" (hyphen, en/em dash), ARTIST and
  ALBUM are extracted; otherwise ALBUM is the full title.
- Applied to each FLAC right after verification, and by `reconcile` to any
  FLAC with a missing ALBUM (files newer than 10 minutes are skipped).
- This prevents "Unknown" albums in the HEOS DJ-sets browse view.

## Skills available
(none yet)

## Lessons (append-only)
When you make an implementation mistake, add a dated, one-line lesson here so it is
not repeated.
- 2026-07-11: MeTube keys its download queue by canonical `webpage_url` and
  SILENTLY returns `{"status":"ok"}` while dropping a second job for a URL
  already in the queue. Never send audio+video for one URL to the same
  instance; that is why two MeTube containers exist.
- 2026-07-12: A containerized caller may have no `/mnt/media` mount, so a naive
  `shutil.disk_usage("/mnt/media")` there raises and free-space reporting
  breaks. Keep the stat target overridable (`YT_GRAB_MEDIA_PATH`/`_DATA_PATH`)
  so a containerized caller can point at a stat-only bind of the same
  filesystem; keep the displayed label the real mount.
- 2026-09-26: MeTube's `/history` endpoint returns `{"done": [...], "queue": [...], "pending": [...]}`,
  and each job carries `status` ("finished"/"error"/etc.), `filename`, and `url`. Poll
  history to verify a job actually finished; MeTube silently marks jobs "finished" even
  when no output file was written (metube-audio crash after yt-dlp exit).
- 2026-09-26: Stale history entries: MeTube's `done` list keeps the old job for a URL until
  a resubmit finishes, so snapshot job identities before `/add` and poll only new ones;
  match jobs by video id, since history stores the canonical watch URL.
- 2026-09-26: Never send `ytdl_options_overrides` to MeTube: `/add` returns HTTP 400
  unless `ALLOW_YTDL_OPTIONS_OVERRIDES=true`, and overrides go straight into yt-dlp
  params, where `parse_metadata` is not a key (MetadataParser actions need function
  refs, not JSON). Tag FLACs in yt-grab instead.
- 2026-09-26: Never delete based on fuzzy title matches. Pairs come only from yt-grab
  submitting both halves or from exact (normalized) title equality.
- 2026-09-26: Deletion guards: only give a pair a video once that MKV exists on disk
  (MeTube's "finished" is not proof), never pair audio fetched via a fuzzy URL match, and
  skip orphan cleanup entirely when VIDEO_DIR is missing.
- 2026-09-26: Series-named sets (Boiler Room, Cercle) score high on fuzzy title match, so a
  FLAC owned by another video (same normalized title or a recorded pair) must never count
  as a different video's counterpart when deciding what audio to backfill.
- 2026-09-26: Fuzzy fallbacks must respect ownership on both sides: the fuzzy URL lookup
  never picks a job whose filename is another present video or an existing FLAC (that
  re-downloads the wrong audio every timer run), and each unowned FLAC covers one MKV.
- 2026-09-26: The URL fallback in reconcile matches a history job only when its filename
  equals the MKV's (normalized) title; a merely similar filename is always another video,
  possibly one the user deleted, and fetching its audio resurrects it.
- 2026-09-26: Read an MKV's source URL only from the Matroska SimpleTag named PURL (walk the
  EBML structure); a byte scan picks up description links and runs into the next element ID.
  Every reconcile URL source identifies the MKV's own video, so pair the fetched FLAC even
  when its title differs (retitled upload); a title guard there re-downloads every run.
- 2026-09-26: A retry cap must never be permanent: metube-audio crashes and history fetch
  outages are transient, so capped videos are logged as unresolved and retried daily, a
  failed history fetch never counts against the cap, and success clears the counter. The
  title fallback never pairs files whose PURL ids both exist and differ.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
