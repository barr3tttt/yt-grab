# yt-grab

YouTube URL in, library files out. Posts preset download jobs to the Pi's
MeTube instances:

- `audio` - FLAC with tags + embedded cover art -> `/mnt/media/music/YouTube/`
- `video` - best-quality merged MKV -> `/mnt/media/media/youtube/`
- `both` - both of the above (default)

```
yt-grab <url> [audio|video|both]
yt-grab reconcile [--reset <video>]
```

`audio` and `both` wait until the FLAC really lands on disk (MeTube can mark a
job finished without writing a file), retry once, and exit non-zero if it
still fails. yt-grab then writes ALBUM (and ARTIST, for "Artist - Album"
titles) from the video title so DJ sets never show as "Unknown" on HEOS.

`reconcile` keeps the two libraries in sync: it backfills missing FLACs,
removes a FLAC only when its recorded video pair has been deleted (audio-only
downloads are never touched), fills missing tags, and triggers a HEOS reindex.
`./install.sh pi` runs it on a 15-minute systemd user timer. A video whose
audio keeps failing is retried daily; `yt-grab reconcile --reset <video>`
(MKV basename or video id) clears its retry counter by hand. See
`yt-grab --help` for the full rules.

Playlist URLs work (MeTube/yt-dlp expands them). Every run prints free space
on `/mnt/media` (plus `/mnt/data` when it is low) and warns clearly below
50 GB free (it still enqueues).
SponsorBlock trimming (sponsor + music_offtopic), metadata, and cover-art
embedding are configured globally on the MeTube side.

## Install

```
./install.sh            # both targets
./install.sh pi         # Pi copy   -> ~/.local/bin/yt-grab on the Pi (+ reconcile timer)
./install.sh laptop     # ssh shim  -> ~/.local/bin/yt-grab
```

The laptop shim execs the Pi copy over one multiplexed SSH session, so there
is exactly one code path. The SSH target defaults to the `pi` host alias;
override with `YT_GRAB_SSH_TARGET` (install.sh and the shim both read it).

## Test

```
python3 -m unittest discover -s tests
```

## Notes

- Audio jobs go to `metube-audio` (:8092, `URL_PREFIX=/audio`), video jobs to
  `metube` (:8091). Two instances because MeTube silently drops a second job
  for a URL already in its queue - see AGENTS.md.
- Queue state and failures live in each MeTube instance's web UI (video on
  :8091, audio under `/audio` on :8092).
- Endpoints can be overridden with `YT_GRAB_VIDEO_API` / `YT_GRAB_AUDIO_API`.
- `YT_GRAB_MEDIA_PATH` / `YT_GRAB_DATA_PATH` override the path stat'd for free
  space (the reported label stays `/mnt/media` / `/mnt/data`). Used by
  containerized callers that see a stat-only bind instead of the real tree.
- HEOS reindex needs `YT_GRAB_HEOS_KEY`; for the timer, set it in
  `~/.config/yt-grab/env` on the Pi. `YT_GRAB_SSH_TARGET` overrides the `pi`
  host alias the shim and installer use. `yt-grab --help` lists every override.
