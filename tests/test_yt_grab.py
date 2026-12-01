"""End-to-end tests for the yt-grab CLI against a stub MeTube HTTP server."""

import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

Usage = namedtuple("usage", "total used free")
ROOMY = Usage(total=1000e9, used=200e9, free=800e9)
TIGHT = Usage(total=1000e9, used=990e9, free=10e9)


def make_flac(path, tags=None, audio=b"\xff\xf8fake-audio-frames"):
    """Write a minimal spec-shaped FLAC: STREAMINFO, optional Vorbis comment,
    padding, then *audio* standing in for the frames."""
    blocks = [(0, bytes(34))]
    if tags is not None:
        vendor = b"test-vendor"
        entries = [f"{k}={v}".encode() for k, v in tags.items()]
        data = len(vendor).to_bytes(4, "little") + vendor + len(entries).to_bytes(4, "little")
        for entry in entries:
            data += len(entry).to_bytes(4, "little") + entry
        blocks.append((4, data))
    blocks.append((1, bytes(64)))
    with open(path, "wb") as fh:
        fh.write(b"fLaC")
        for i, (btype, data) in enumerate(blocks):
            fh.write(bytes([(0x80 if i == len(blocks) - 1 else 0) | btype]))
            fh.write(len(data).to_bytes(3, "big"))
            fh.write(data)
        fh.write(audio)


def load_cli():
    loader = importlib.machinery.SourceFileLoader(
        "yt_grab", os.path.join(REPO_ROOT, "yt-grab"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class StubMeTube:
    """Minimal MeTube stand-in: records /add posts, replies as configured,
    and serves /history via GET. Like MeTube it keys jobs by the canonical
    watch URL and rejects ytdl_options_overrides (ALLOW_YTDL_OPTIONS_OVERRIDES
    defaults to false). When *output_dir* is set, a finished job writes its
    file there, except for the first *drop_files* jobs, which are marked
    finished without any output (the metube-audio crash)."""

    def __init__(self, reply=None, output_dir=None, title="Test Title"):
        self.requests = []
        self.jobs = []
        self.reply = reply or {"status": "ok"}
        self.status = 200
        self._history_override = None
        self.output_dir = output_dir
        self.title = title
        self.drop_files = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self_):
                length = int(self_.headers.get("Content-Length", "0"))
                raw = self_.rfile.read(length) if length else b"{}"
                body = json.loads(raw) if raw else {}
                stub.requests.append((self_.path, body))
                reply_body = stub.reply
                status = stub.status
                if body.get("ytdl_options_overrides"):
                    reply_body, status = {"status": "error"}, 400
                if status == 200 and reply_body.get("status") == "ok" and self_.path.rstrip("/").endswith("/add"):
                    m = re.search(r"(?:v=|youtu\.be/)([\w-]+)", body.get("url", ""))
                    vid = m.group(1) if m else body.get("url", "")
                    ext = ".flac" if body.get("format") == "flac" else ".mkv"
                    filename = stub.title + ext
                    if stub.drop_files > 0:
                        stub.drop_files -= 1
                    elif stub.output_dir:
                        make_flac(os.path.join(stub.output_dir, filename),
                                  tags={"TITLE": stub.title})
                    job = {
                        "id": vid,
                        "title": stub.title,
                        "url": "https://www.youtube.com/watch?v=" + vid if m else vid,
                        "quality": body.get("quality", "best"),
                        "format": body.get("format", "any"),
                        "download_type": body.get("download_type", "video"),
                        "status": "finished",
                        "filename": filename,
                        "msg": None,
                        "error": None,
                        "size": 12345,
                        "timestamp": time.time_ns(),
                    }
                    stub.jobs.append(job)
                body_bytes = json.dumps(reply_body).encode()
                self_.send_response(status)
                self_.send_header("Content-Type", "application/json")
                self_.send_header("Content-Length", str(len(body_bytes)))
                self_.end_headers()
                self_.wfile.write(body_bytes)

            def do_GET(self_):
                if self_.path.rstrip("/").endswith("/history"):
                    if stub._history_override is not None:
                        history = stub._history_override
                    else:
                        history = {"done": stub.jobs, "queue": [], "pending": []}
                    body_bytes = json.dumps(history).encode()
                    self_.send_response(200)
                    self_.send_header("Content-Type", "application/json")
                    self_.send_header("Content-Length", str(len(body_bytes)))
                    self_.end_headers()
                    self_.wfile.write(body_bytes)
                else:
                    self_.send_response(404)
                    self_.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def set_history(self, history):
        self._history_override = history


class YtGrabTest(unittest.TestCase):
    URL = "https://www.youtube.com/watch?v=abc123&list=xyz"

    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.music_dir)
        self.video = StubMeTube()
        self.audio = StubMeTube(output_dir=self.music_dir)
        self.addCleanup(self.video.close)
        self.addCleanup(self.audio.close)
        self.cli.VIDEO_API = self.video.url
        self.cli.AUDIO_API = self.audio.url + "/audio"
        self.cli.MUSIC_VERIFY_PATH = self.music_dir
        self.cli.POLL_INTERVAL_S = 0.05
        self.pairs_path = os.path.join(self._tmpdir, "pairs.json")
        self.cli.PAIRS_FILE = self.pairs_path
        self.cli.HEOS_KEY = ""  # disable HEOS reindex for all tests by default
        self.cli.HEOS_API = "http://127.0.0.1:1"
        patcher_usage = mock.patch.object(
            self.cli.shutil, "disk_usage", return_value=ROOMY)
        self.disk_usage = patcher_usage.start()
        self.addCleanup(patcher_usage.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    # -- existing tests (adapted for verification) --

    def test_audio_mode_posts_flac_to_audio_instance(self):
        code, out, _ = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.audio.requests), 1)
        self.assertEqual(self.video.requests, [])
        path, body = self.audio.requests[0]
        self.assertEqual(path, "/audio/add")
        self.assertEqual(body["url"], self.URL)
        self.assertEqual(body["download_type"], "audio")
        self.assertEqual(body["format"], "flac")
        self.assertEqual(body["playlist_item_limit"], 0)
        self.assertTrue(body["auto_start"])
        self.assertIn("queued and verified audio", out)

    def test_video_mode_posts_best_any_to_video_instance(self):
        code, _, _ = self.run_cli(self.URL, "video")
        self.assertEqual(code, 0)
        self.assertEqual(self.audio.requests, [])
        path, body = self.video.requests[0]
        self.assertEqual(path, "/add")
        self.assertEqual(body["download_type"], "video")
        self.assertEqual(body["format"], "any")
        self.assertEqual(body["quality"], "best")

    def test_both_is_default_and_posts_one_job_per_instance(self):
        code, out, _ = self.run_cli(self.URL)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.audio.requests), 1)
        self.assertEqual(len(self.video.requests), 1)
        self.assertIn("queued and verified audio", out)
        self.assertIn("queued video", out)

    def test_free_space_always_reported(self):
        _, out, _ = self.run_cli(self.URL)
        self.assertIn("/mnt/media: 800.0 GB free of 1000.0 GB", out)
        self.assertIn("queued video", out)
        self.assertIn("queued and verified audio", out)
        self.assertNotIn("WARNING", out)
        self.assertNotIn("/mnt/data", out)

    def test_stat_path_override_keeps_label(self):
        self.cli.MEDIA_STAT_PATH = "/dfstat/media"
        self.addCleanup(setattr, self.cli, "MEDIA_STAT_PATH", "/mnt/media")
        _, out, _ = self.run_cli(self.URL, "audio")
        self.assertIn("/dfstat/media", [c.args[0] for c in self.disk_usage.call_args_list])
        self.assertIn("/mnt/media: 800.0 GB free", out)
        self.assertNotIn("/dfstat/media:", out)

    def test_low_space_warns_but_still_enqueues(self):
        self.disk_usage.return_value = TIGHT
        code, out, _ = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.audio.requests), 1)
        self.assertIn("WARNING: /mnt/media below 50 GB free", out)
        self.assertIn("WARNING: /mnt/data below 50 GB free", out)

    def test_metube_error_reply_fails_readably(self):
        self.audio.reply = {"status": "error", "msg": "Unsupported URL"}
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 1)
        self.assertIn("Unsupported URL", err)

    def test_http_error_reply_reports_status_code(self):
        self.audio.status = 500
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 1)
        self.assertIn("MeTube returned HTTP 500", err)
        self.assertNotIn("unreachable", err)

    def test_unreachable_metube_fails_readably(self):
        self.cli.AUDIO_API = "http://127.0.0.1:1/audio"
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 1)
        self.assertIn("MeTube unreachable", err)

    def test_both_mode_partial_failure_reports_and_exits_nonzero(self):
        self.video.reply = {"status": "error", "msg": "boom"}
        code, out, err = self.run_cli(self.URL, "both")
        self.assertEqual(code, 1)
        self.assertIn("queued and verified audio", out)
        self.assertIn("FAILED video", err)

    def test_bad_mode_is_usage_error(self):
        code, _, err = self.run_cli(self.URL, "flac")
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)
        self.assertEqual(self.audio.requests, [])
        self.assertEqual(self.video.requests, [])

    def test_non_url_is_usage_error(self):
        code, _, err = self.run_cli("not-a-url")
        self.assertEqual(code, 2)
        self.assertIn("not a URL", err)

    def test_help_exits_zero(self):
        code, out, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        self.assertIn("yt-grab", out)

    def test_no_args_prints_usage(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("yt-grab", out)

    # -- verification and reconciliation tests --

    def test_audio_job_not_in_history_times_out(self):
        self.audio.set_history({"done": [], "queue": [], "pending": []})
        self.cli.POLL_TIMEOUT_S = 1
        self.cli.HISTORY_APPEAR_TIMEOUT_S = 1
        self.cli.POLL_INTERVAL_S = 0.1
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 1)
        self.assertIn("FAILED audio", err)

    def test_audio_mode_verification_reports_missing_file(self):
        self.audio.drop_files = 2
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 1)
        self.assertIn("FAILED audio", err)
        self.assertIn("Test Title.flac not found", err)
        self.assertEqual(len(self.audio.requests), 2)

    def test_audio_retry_succeeds_when_first_attempt_fails(self):
        self.audio.drop_files = 1
        code, out, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0)
        self.assertIn("retrying once", err)
        self.assertIn("queued and verified audio", out)
        self.assertEqual(len(self.audio.requests), 2)
        self.assertTrue(os.path.isfile(os.path.join(self.music_dir, "Test Title.flac")))

    def test_stale_finished_job_in_history_does_not_mask_new_job(self):
        """metube-audio already lists a 'finished' job for this video whose file
        was never written; resubmitting must wait for the new job instead."""
        self.audio.jobs.append({
            "id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
            "status": "finished", "filename": "Never Written.flac",
            "timestamp": 1, "title": "Never Written",
        })
        code, out, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0, err)
        self.assertNotIn("retrying", err)
        self.assertIn("queued and verified audio", out)
        self.assertEqual(len(self.audio.requests), 1)

    def test_stale_error_job_in_history_does_not_fail_new_job(self):
        self.audio.jobs.append({
            "id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
            "status": "error", "msg": "old crash", "timestamp": 1,
        })
        code, out, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0, err)
        self.assertNotIn("old crash", err)

    def test_short_url_matches_canonical_history_url(self):
        code, out, err = self.run_cli("https://youtu.be/abc123?t=30", "audio")
        self.assertEqual(code, 0, err)
        self.assertNotIn("never appeared", err)
        self.assertEqual(len(self.audio.requests), 1)

    def test_audio_payload_is_accepted_by_default_metube(self):
        code, _, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0, err)
        self.assertNotIn("HTTP 400", err)

    def test_verified_flac_gets_album_and_artist_from_title(self):
        self.audio.title = "DJ X - Boiler Room Berlin 2023"
        code, out, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0, err)
        tags = self.cli.read_flac_tags(
            os.path.join(self.music_dir, "DJ X - Boiler Room Berlin 2023.flac"))
        self.assertEqual(tags["ALBUM"], "Boiler Room Berlin 2023")
        self.assertEqual(tags["ARTIST"], "DJ X")

    def test_music_dir_not_visible_accepts_finished_job(self):
        """A containerized caller cannot see /mnt/media; audio must not be
        reported as failed (and resubmitted) just because of that."""
        self.cli.MUSIC_VERIFY_PATH = os.path.join(self._tmpdir, "not-mounted")
        code, out, err = self.run_cli(self.URL, "audio")
        self.assertEqual(code, 0, err)
        self.assertIn("not visible", err)
        self.assertEqual(len(self.audio.requests), 1)

    def test_both_mode_records_pair_when_video_already_finished(self):
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        make_flac(os.path.join(video_dir, "Test Title.mkv"))
        code, _, err = self.run_cli(self.URL, "both")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cli._load_pairs(), [{
            "video": "Test Title.mkv", "flac": "Test Title.flac", "url": self.URL}])

    def test_finished_video_without_file_never_pairs_or_deletes_flac(self):
        """MeTube can mark the video job finished without writing the MKV;
        that must not pair (and then delete) the verified FLAC."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "Other.mkv"))
        code, _, err = self.run_cli(self.URL, "both")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.cli._load_pairs()[0]["video"])
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.cli._load_pairs()[0]["video"])
        self.assertTrue(os.path.isfile(os.path.join(self.music_dir, "Test Title.flac")))
        self.assertNotIn("removed orphan", out)

    def test_reconcile_backfills_series_set_despite_sibling_flac(self):
        """A FLAC that belongs to a similarly named set (same series) must not
        hide that another set's FLAC is missing."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room London 2023.mkv"))
        make_flac(os.path.join(self.music_dir, "DJ X - Boiler Room London 2023.flac"),
                  tags={"ALBUM": "Boiler Room London 2023"})
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room Berlin 2023.mkv"))
        self.audio.title = "DJ X - Boiler Room Berlin 2023"
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "ber", "url": "https://www.youtube.com/watch?v=ber",
             "status": "finished", "title": "DJ X - Boiler Room Berlin 2023",
             "filename": "DJ X - Boiler Room Berlin 2023.mkv", "timestamp": 1}]})
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertIn("missing FLAC for: DJ X - Boiler Room Berlin 2023", out)
        self.assertNotIn("missing FLAC for: DJ X - Boiler Room London 2023", out)
        self.assertEqual(self.audio.requests[0][1]["url"],
                         "https://www.youtube.com/watch?v=ber")
        self.assertTrue(os.path.isfile(
            os.path.join(self.music_dir, "DJ X - Boiler Room Berlin 2023.flac")))
        self.assertIn({"video": "DJ X - Boiler Room Berlin 2023.mkv",
                       "flac": "DJ X - Boiler Room Berlin 2023.flac",
                       "url": "https://www.youtube.com/watch?v=ber"},
                      self.cli._load_pairs())

    def test_reconcile_never_refetches_sibling_audio_for_missing_set(self):
        """Berlin's own job is gone from history while London's is present;
        London's audio must not be downloaded again as a stand-in (which would
        repeat on every timer run)."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room London 2023.mkv"))
        make_flac(os.path.join(self.music_dir, "DJ X - Boiler Room London 2023.flac"),
                  tags={"ALBUM": "Boiler Room London 2023"})
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room Berlin 2023.mkv"))
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "lon", "url": "https://www.youtube.com/watch?v=lon",
             "status": "finished", "title": "DJ X - Boiler Room London 2023",
             "filename": "DJ X - Boiler Room London 2023.mkv", "timestamp": 1}]})
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertIn("missing FLAC for: DJ X - Boiler Room Berlin 2023", out)
        self.assertIn("cannot find URL for 'DJ X - Boiler Room Berlin 2023'", err)
        self.assertEqual(self.audio.requests, [])
        self.assertNotIn("changes detected", out)

    def test_one_unowned_flac_covers_only_one_video(self):
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room London 2023.mkv"))
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room Berlin 2023.mkv"))
        make_flac(os.path.join(self.music_dir, "DJ X - Boiler Room London 2023 (Live).flac"),
                   tags={"ALBUM": "Boiler Room London 2023 (Live)"})
        self.audio.title = "DJ X - Boiler Room Berlin 2023"
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "ber", "url": "https://www.youtube.com/watch?v=ber",
             "status": "finished", "title": "DJ X - Boiler Room Berlin 2023",
             "filename": "DJ X - Boiler Room Berlin 2023.mkv", "timestamp": 1}]})
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        # Without fuzzy matching, the London (Live) FLAC does not match
        # London.mkv, so London is reported as missing. Berlin gets its URL
        # from exact-title history match.
        self.assertIn("missing FLAC for: DJ X - Boiler Room Berlin 2023", out)
        self.assertIn("missing FLAC for: DJ X - Boiler Room London 2023", out)
        self.assertEqual([b["url"] for _, b in self.audio.requests],
                         ["https://www.youtube.com/watch?v=ber"])

    def test_reconcile_never_refetches_deleted_video_audio_as_stand_in(self):
        """History still holds the job of a deleted video with a similar title
        (Paris); its audio must not come back as a stand-in for Berlin."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "DJ X - Boiler Room Berlin 2023.mkv"))
        self.audio.title = "DJ X - Boiler Room Paris 2023"
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "par", "url": "https://www.youtube.com/watch?v=par",
             "status": "finished", "title": "DJ X - Boiler Room Paris 2023",
             "filename": "DJ X - Boiler Room Paris 2023.mkv", "timestamp": 1}]})
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertIn("cannot find URL for 'DJ X - Boiler Room Berlin 2023'", err)
        self.assertEqual(self.audio.requests, [])
        self.assertEqual(os.listdir(self.music_dir), [])

    def test_reconcile_finds_url_by_filename_when_title_differs(self):
        """The job title can differ from the saved filename (sanitized
        punctuation); the filename still identifies the video's own job."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "DJ One - Livin' Fast (Remix).mkv"))
        self.audio.title = "DJ One - Livin' Fast (Remix)"
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "tex", "url": "https://www.youtube.com/watch?v=tex",
             "status": "finished", "title": "DJ One - Livin\u2019 Fast (Remix) [Official]",
             "filename": "DJ One - Livin\u2019 Fast (Remix).mkv", "timestamp": 1}]})
        code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertEqual([b["url"] for _, b in self.audio.requests],
                         ["https://www.youtube.com/watch?v=tex"])
        self.assertIn({"video": "DJ One - Livin' Fast (Remix).mkv",
                       "flac": "DJ One - Livin' Fast (Remix).flac",
                       "url": "https://www.youtube.com/watch?v=tex"},
                      self.cli._load_pairs())

    def test_both_mode_pending_pair_resolved_by_reconcile(self):
        """The video usually finishes after the audio; the pair is kept pending
        and reconcile fills in the video from history by URL."""
        self.video.set_history({"done": [], "pending": [], "queue": [
            {"id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
             "status": "downloading", "timestamp": 5}]})
        code, _, err = self.run_cli(self.URL, "both")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cli._load_pairs(), [{
            "video": None, "flac": "Test Title.flac", "url": self.URL}])

        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "Test Title (1080p).mkv"))
        self.video.set_history({"queue": [], "pending": [], "done": [
            {"id": "abc123", "url": "https://www.youtube.com/watch?v=abc123",
             "status": "finished", "filename": "Test Title (1080p).mkv",
             "title": "Test Title", "timestamp": 5}]})
        code, _, err = self.run_cli("reconcile")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cli._load_pairs()[0]["video"], "Test Title (1080p).mkv")

        os.remove(os.path.join(video_dir, "Test Title (1080p).mkv"))
        code, out, err = self.run_cli("reconcile")
        self.assertIn("removed orphan FLAC: Test Title.flac", out)
        self.assertFalse(os.path.isfile(os.path.join(self.music_dir, "Test Title.flac")))

    def test_reconcile_no_files(self):
        """reconcile reports nothing-to-do when both dirs are empty."""
        with mock.patch.object(self.cli, "_list_files", return_value=set()):
            code, out, _ = self.run_cli("reconcile")
        self.assertEqual(code, 0)
        self.assertIn("nothing to reconcile", out)

    def test_reconcile_all_present(self):
        """reconcile prints nothing-to-do but backfills manifest."""
        video_dir = os.path.join(self._tmpdir, "video")
        os.makedirs(video_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = self.music_dir
        make_flac(os.path.join(video_dir, "Video Title A.mkv"))
        make_flac(os.path.join(self.music_dir, "Video Title A.flac"), tags={"ALBUM": "A"})
        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            code, out, _ = self.run_cli("reconcile")
        self.assertEqual(code, 0)

        # Manifest should have been backfilled with the one pair.
        pairs = self.cli._load_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["video"], "Video Title A.mkv")
        self.assertEqual(pairs[0]["flac"], "Video Title A.flac")

    def test_reconcile_finds_missing_and_submits(self):
        video_history = {
            "done": [
                {"title": "Title B", "url": "https://youtube.com/watch?v=xyz", "filename": "Title B.mkv"},
            ],
            "queue": [],
            "pending": [],
        }
        real_fetch = self.cli._fetch_history

        def _history_side_effect(api_url):
            if self.cli.VIDEO_API in api_url:
                return video_history
            return real_fetch(api_url)

        with mock.patch.object(self.cli, "_list_files") as lf:
            lf.side_effect = [
                {"Title A", "Title B"},  # initial mkv
                {"Title A"},             # initial flac
                {"Title A"},             # missing audio flac re-read
                {"Test Title"},          # _find_flac_by_id re-read
                set(),                   # tag pass
            ]
            with mock.patch.object(self.cli, "_fetch_history", side_effect=_history_side_effect):
                code, out, _ = self.run_cli("reconcile")
        self.assertEqual(code, 0)
        self.assertIn("missing FLAC for: Title B", out)
        self.assertIn("queued and verified audio", out)

    def test_reconcile_cannot_find_url_reports_error(self):
        with mock.patch.object(self.cli, "_list_files") as lf:
            lf.side_effect = [
                {"Unknown Video"},  # initial mkv
                set(),              # initial flac
                set(),              # missing audio flac re-read
                set(),              # tag pass
            ]
            with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
                code, out, err = self.run_cli("reconcile")
        self.assertEqual(code, 0)
        self.assertIn("cannot find URL for", err)

    def test_reconcile_history_fetch_failure(self):
        with mock.patch.object(self.cli, "_list_files") as lf:
            lf.side_effect = [
                {"Some Title"},
                set(),
                set(),
                set(),
            ]
            with mock.patch.object(self.cli, "_fetch_history", side_effect=OSError("boom")):
                code, _, err = self.run_cli("reconcile")
        self.assertEqual(code, 0)
        self.assertIn("failed to fetch video history", err)

    def test_reconcile_usage_error_on_extra_args(self):
        code, _, err = self.run_cli("reconcile", "extra-arg")
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)


class ManifestTest(unittest.TestCase):
    """Tests for the durable pairs manifest and orphan cleanup."""

    @classmethod
    def setUpClass(cls):
        cls.cli = load_cli()

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.pairs_path = os.path.join(self._tmpdir, "pairs.json")
        self.cli.PAIRS_FILE = self.pairs_path

    def test_load_pairs_empty_when_no_file(self):
        pairs = self.cli._load_pairs()
        self.assertEqual(pairs, [])

    def test_save_and_load_roundtrip(self):
        pairs = [
            {"video": "Test.mkv", "flac": "Test.flac"},
            {"video": "Other.mkv", "flac": "Other.flac"},
        ]
        self.cli._save_pairs(pairs)
        loaded = self.cli._load_pairs()
        self.assertEqual(loaded, pairs)

    def test_add_pair_new(self):
        self.cli._add_pair("Video.mkv", "Video.flac")
        pairs = self.cli._load_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0], {"video": "Video.mkv", "flac": "Video.flac"})

    def test_add_pair_duplicate_doesnt_duplicate(self):
        self.cli._add_pair("Video.mkv", "Video.flac")
        self.cli._add_pair("Video.mkv", "Video.flac")
        pairs = self.cli._load_pairs()
        self.assertEqual(len(pairs), 1)

    def test_remove_pair_by_video(self):
        pairs = [
            {"video": "A.mkv", "flac": "A.flac"},
            {"video": "B.mkv", "flac": "B.flac"},
        ]
        result = self.cli._remove_pair_by_video("A.mkv", pairs)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["video"], "B.mkv")

    def test_corrupt_manifest_returns_empty(self):
        with open(self.pairs_path, "w") as f:
            f.write("not valid json {{{")
        pairs = self.cli._load_pairs()
        self.assertEqual(pairs, [])


class OrphanCleanupTest(unittest.TestCase):
    """Tests for orphan FLAC removal when the paired video is deleted."""

    @classmethod
    def setUpClass(cls):
        cls.cli = load_cli()

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.video_dir = os.path.join(self._tmpdir, "video")
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.video_dir, exist_ok=True)
        os.makedirs(self.music_dir, exist_ok=True)
        self.pairs_path = os.path.join(self._tmpdir, "pairs.json")
        self.cli.VIDEO_DIR = self.video_dir
        self.cli.MUSIC_DIR = self.music_dir
        self.cli.PAIRS_FILE = self.pairs_path
        self.cli.HEOS_KEY = ""
        self.cli.HEOS_API = "http://127.0.0.1:1"

    def tearDown(self):
        self.cli.VIDEO_DIR = "/mnt/media/media/youtube"
        self.cli.MUSIC_DIR = "/mnt/media/music/YouTube"

    def _touch(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as f:
            f.write("test")
        return path

    def test_orphan_flac_removed_when_video_gone(self):
        """If the manifest records a pair and the video is deleted,
        reconcile removes the FLAC and updates the manifest."""
        self._touch(self.video_dir, "Test.mkv")
        flac_path = self._touch(self.music_dir, "Test.flac")

        self.cli._save_pairs([{"video": "Test.mkv", "flac": "Test.flac"}])

        # Simulate video deletion.
        os.remove(os.path.join(self.video_dir, "Test.mkv"))

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])

        self.assertEqual(code, 0)
        self.assertIn("removed orphan FLAC: Test.flac", out.getvalue())
        self.assertFalse(os.path.isfile(flac_path))

        # Manifest should no longer contain the orphaned pair.
        pairs = self.cli._load_pairs()
        self.assertEqual(len(pairs), 0)

    def test_unpaired_flac_never_deleted(self):
        """A FLAC not recorded in the manifest is never deleted, even if
        no matching video exists."""
        flac_path = self._touch(self.music_dir, "AudioOnly.flac")
        self._touch(self.video_dir, "OtherVideo.mkv")

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])

        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(flac_path))
        self.assertNotIn("removed orphan", out.getvalue())

        # The unpaired FLAC was NOT added to the manifest (no matching MKV).
        # OtherVideo.mkv doesn't match AudioOnly.flac, so backfill creates nothing.
        pairs = self.cli._load_pairs()
        flac_names = {p["flac"] for p in pairs}
        self.assertNotIn("AudioOnly.flac", flac_names)

    def test_orphan_removal_when_video_and_flac_exist_does_nothing(self):
        """When both files exist and are paired, nothing is removed."""
        self._touch(self.video_dir, "Keep.mkv")
        flac_path = self._touch(self.music_dir, "Keep.flac")

        self.cli._save_pairs([{"video": "Keep.mkv", "flac": "Keep.flac"}])

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])

        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(flac_path))
        self.assertNotIn("removed orphan", out.getvalue())

    def test_manifest_backfill_discovers_pairs(self):
        """reconcile backfills the manifest with discoverable pairs."""
        self._touch(self.video_dir, "Artist - Song.mkv")
        self._touch(self.music_dir, "Artist - Song.flac")

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                code = self.cli.main(["reconcile"])

        pairs = self.cli._load_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["video"], "Artist - Song.mkv")
        self.assertEqual(pairs[0]["flac"], "Artist - Song.flac")


class HeosReindexTest(unittest.TestCase):
    """Tests for HEOS controller reindex trigger."""

    @classmethod
    def setUpClass(cls):
        cls.cli = load_cli()

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.video_dir = os.path.join(self._tmpdir, "video")
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.video_dir, exist_ok=True)
        os.makedirs(self.music_dir, exist_ok=True)
        self.pairs_path = os.path.join(self._tmpdir, "pairs.json")
        self.cli.VIDEO_DIR = self.video_dir
        self.cli.MUSIC_DIR = self.music_dir
        self.cli.PAIRS_FILE = self.pairs_path
        self.cli.HEOS_KEY = "test-key"
        self.cli.HEOS_API = "http://127.0.0.1:1"  # unreachable, but should not crash

    def tearDown(self):
        self.cli.VIDEO_DIR = "/mnt/media/media/youtube"
        self.cli.MUSIC_DIR = "/mnt/media/music/YouTube"
        self.cli.HEOS_KEY = ""

    def _touch(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as f:
            f.write("test")
        return path

    def test_reindex_triggered_on_orphan_removal(self):
        """reconcile triggers HEOS reindex after removing an orphan FLAC."""
        self._touch(self.video_dir, "Video.mkv")
        self._touch(self.music_dir, "Orphan.flac")
        self.cli._save_pairs([{"video": "Gone.mkv", "flac": "Orphan.flac"}])

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            with mock.patch.object(self.cli, "_trigger_heos_reindex", return_value="ok") as mock_reindex:
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = self.cli.main(["reconcile"])
        self.assertEqual(code, 0)
        self.assertIn("changes detected; triggering HEOS reindex", out.getvalue())
        self.assertIn("HEOS reindex triggered", out.getvalue())
        mock_reindex.assert_called_once()

    def test_no_reindex_when_no_changes(self):
        """reconcile doesn't trigger HEOS reindex when nothing changed."""
        self._touch(self.video_dir, "Video.mkv")
        self._touch(self.music_dir, "Video.flac")

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            with mock.patch.object(self.cli, "_trigger_heos_reindex", return_value="ok") as mock_reindex:
                # Run once to backfill manifest.
                out1 = io.StringIO()
                with redirect_stdout(out1), redirect_stderr(out1):
                    code = self.cli.main(["reconcile"])

                # Run again -- no changes.
                mock_reindex.reset_mock()
                out2 = io.StringIO()
                with redirect_stdout(out2), redirect_stderr(out2):
                    code = self.cli.main(["reconcile"])

        self.assertEqual(code, 0)
        self.assertNotIn("changes detected", out2.getvalue())
        mock_reindex.assert_not_called()

    def test_reindex_not_triggered_when_key_unset(self):
        """When HEOS_KEY is empty, reindex is skipped gracefully."""
        self.cli.HEOS_KEY = ""
        self._touch(self.video_dir, "Video.mkv")
        self._touch(self.music_dir, "Orphan.flac")
        self.cli._save_pairs([{"video": "Gone.mkv", "flac": "Orphan.flac"}])

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])

        self.assertEqual(code, 0)
        self.assertIn("removed orphan", out.getvalue())
        self.assertNotIn("HEOS reindex triggered", out.getvalue())
        self.assertIn("HEOS reindex skipped", out.getvalue())


class PairSafetyTest(unittest.TestCase):
    """The manifest only ever pairs files yt-grab knows belong together."""

    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.video_dir = os.path.join(self._tmpdir, "video")
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.video_dir)
        os.makedirs(self.music_dir)
        self.cli.VIDEO_DIR = self.video_dir
        self.cli.MUSIC_DIR = self.music_dir
        self.cli.PAIRS_FILE = os.path.join(self._tmpdir, "pairs.json")
        self.cli.HEOS_KEY = ""
        patcher = mock.patch.object(
            self.cli, "_fetch_history",
            return_value={"done": [], "queue": [], "pending": []})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _touch(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as f:
            f.write("test")
        return path

    def _reconcile(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.cli.main(["reconcile"])
        return code, out.getvalue(), err.getvalue()

    def test_similar_audio_only_flac_survives_video_deletion(self):
        flac = self._touch(self.music_dir, "DJ X - Boiler Room London 2023.flac")
        mkv = self._touch(self.video_dir, "DJ X - Boiler Room Berlin 2023.mkv")
        self._reconcile()
        self.assertEqual(self.cli._load_pairs(), [])
        os.remove(mkv)
        code, out, _ = self._reconcile()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(flac))
        self.assertNotIn("removed orphan", out)

    def test_punctuation_variant_of_same_title_is_paired(self):
        self._touch(self.video_dir, "DJ One - Livin\u2019 Fast.mkv")
        self._touch(self.music_dir, "DJ One - Livin' Fast.flac")
        self._reconcile()
        self.assertEqual(self.cli._load_pairs(), [{
            "video": "DJ One - Livin\u2019 Fast.mkv",
            "flac": "DJ One - Livin' Fast.flac"}])

    def test_flac_already_paired_is_not_paired_again(self):
        self._touch(self.video_dir, "Set.mkv")
        self._touch(self.video_dir, "SET.mkv")
        self._touch(self.music_dir, "Set.flac")
        self.cli._save_pairs([{"video": "Set.mkv", "flac": "Set.flac"}])
        self._reconcile()
        self.assertEqual(len(self.cli._load_pairs()), 1)
        os.remove(os.path.join(self.video_dir, "SET.mkv"))
        self._reconcile()
        self.assertTrue(os.path.isfile(os.path.join(self.music_dir, "Set.flac")))

    def test_failed_removal_keeps_pair_for_retry(self):
        self._touch(self.video_dir, "Keep.mkv")
        self._touch(self.music_dir, "Keep.flac")
        self._touch(self.music_dir, "Stuck.flac")
        self._touch(self.music_dir, "Gone.flac")
        self.cli._save_pairs([
            {"video": "Keep.mkv", "flac": "Keep.flac"},
            {"video": "Stuck.mkv", "flac": "Stuck.flac"},
            {"video": "Gone.mkv", "flac": "Gone.flac"},
        ])
        real_remove = os.remove

        def remove(path):
            if path.endswith("Stuck.flac"):
                raise PermissionError("denied")
            real_remove(path)

        with mock.patch.object(self.cli.os, "remove", side_effect=remove):
            code, out, err = self._reconcile()
        self.assertEqual(code, 0)
        self.assertIn("failed to remove orphan FLAC Stuck.flac", err)
        self.assertIn("removed orphan FLAC: Gone.flac", out)
        self.assertEqual({p["video"] for p in self.cli._load_pairs()},
                         {"Keep.mkv", "Stuck.mkv"})

    def test_missing_video_library_deletes_nothing(self):
        flac = self._touch(self.music_dir, "Paired.flac")
        self.cli._save_pairs([{"video": "Paired.mkv", "flac": "Paired.flac"}])
        shutil.rmtree(self.video_dir)
        code, out, err = self._reconcile()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(flac))
        self.assertIn("skipping orphan FLAC cleanup", err)
        self.assertEqual(self.cli._load_pairs(),
                         [{"video": "Paired.mkv", "flac": "Paired.flac"}])

    def test_pair_with_both_files_gone_is_pruned(self):
        self._touch(self.video_dir, "Other.mkv")
        self.cli._save_pairs([{"video": "Old.mkv", "flac": "Old.flac"}])
        self._reconcile()
        self.assertEqual(self.cli._load_pairs(), [])


class HeosRequestTest(unittest.TestCase):
    def test_key_sent_only_in_authorization_header(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self_):
                seen.append((self_.path, self_.headers.get("Authorization")))
                body = b'{"status": "ok"}'
                self_.send_response(200)
                self_.send_header("Content-Length", str(len(body)))
                self_.end_headers()
                self_.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        cli = load_cli()
        cli.HEOS_API = "http://127.0.0.1:%d" % server.server_address[1]
        cli.HEOS_KEY = "s3cret"
        self.assertEqual(cli._trigger_heos_reindex(), "ok")
        self.assertEqual(seen, [("/library/reindex-local", "Bearer s3cret")])


class FlacTaggingTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)

    def _audio_bytes(self, path):
        with open(path, "rb") as fh:
            return fh.read()[-len(b"\xff\xf8fake-audio-frames"):]

    def test_artist_album_title_sets_both_tags_and_keeps_audio(self):
        path = os.path.join(self._tmpdir, "x.flac")
        make_flac(path, tags={"TITLE": "DJ One \u2013 Live at Example Festival",
                              "ARTIST": "Boiler Room", "COMMENT": "keep me"})
        updates = self.cli.ensure_title_tags(path)
        self.assertEqual(updates, {"ALBUM": "Live at Example Festival", "ARTIST": "DJ One"})
        tags = self.cli.read_flac_tags(path)
        self.assertEqual(tags["ALBUM"], "Live at Example Festival")
        self.assertEqual(tags["ARTIST"], "DJ One")
        self.assertEqual(tags["COMMENT"], "keep me")
        self.assertEqual(tags["TITLE"], "DJ One \u2013 Live at Example Festival")
        self.assertEqual(self._audio_bytes(path), b"\xff\xf8fake-audio-frames")

    def test_plain_title_sets_album_only(self):
        path = os.path.join(self._tmpdir, "x.flac")
        make_flac(path, tags={"TITLE": "Summer Nights Remix", "ARTIST": "Chan"})
        self.cli.ensure_title_tags(path)
        tags = self.cli.read_flac_tags(path)
        self.assertEqual(tags["ALBUM"], "Summer Nights Remix")
        self.assertEqual(tags["ARTIST"], "Chan")

    def test_file_without_comment_block_uses_filename(self):
        path = os.path.join(self._tmpdir, "DJX - Warehouse Full Set.flac")
        make_flac(path)
        self.cli.ensure_title_tags(path)
        tags = self.cli.read_flac_tags(path)
        self.assertEqual(tags["ALBUM"], "Warehouse Full Set")
        self.assertEqual(tags["ARTIST"], "DJX")

    def test_existing_album_left_alone(self):
        path = os.path.join(self._tmpdir, "x.flac")
        make_flac(path, tags={"TITLE": "A - B", "ALBUM": "Real Album"})
        with open(path, "rb") as fh:
            before = fh.read()
        self.assertIsNone(self.cli.ensure_title_tags(path))
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_reconcile_tags_existing_library_and_skips_fresh_files(self):
        video_dir = os.path.join(self._tmpdir, "video")
        music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(video_dir)
        os.makedirs(music_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = music_dir
        self.cli.PAIRS_FILE = os.path.join(self._tmpdir, "pairs.json")
        self.cli.HEOS_KEY = ""
        old = os.path.join(music_dir, "DJ Y - Warehouse Set.flac")
        fresh = os.path.join(music_dir, "DJ Z - Fresh Set.flac")
        make_flac(old, tags={"TITLE": "DJ Y - Warehouse Set"})
        make_flac(fresh, tags={"TITLE": "DJ Z - Fresh Set"})
        long_ago = time.time() - 3600
        os.utime(old, (long_ago, long_ago))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.cli, "_fetch_history",
                               return_value={"done": [], "queue": [], "pending": []}):
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(self.cli.read_flac_tags(old)["ALBUM"], "Warehouse Set")
        self.assertNotIn("ALBUM", self.cli.read_flac_tags(fresh))
        self.assertIn("changes detected", out.getvalue())


def _ebml(elem_id, payload):
    size = len(payload)
    return elem_id + bytes([0x01]) + size.to_bytes(7, "big") + payload


def _simple_tag(name, value):
    return _ebml(b"\x67\xc8", _ebml(b"\x45\xa3", name.encode())
                 + _ebml(b"\x44\x7a", b"und")
                 + _ebml(b"\x44\x87", value.encode()))


def make_mkv(path, tags, attachment=b""):
    """Write a minimal Matroska file whose global Tag holds *tags* (a list of
    (name, value)), laid out like ffmpeg: header, tracks, attachments, tags,
    then a cluster."""
    header = _ebml(b"\x1a\x45\xdf\xa3", _ebml(b"\x42\x82", b"matroska"))
    simple = b"".join(_simple_tag(n, v) for n, v in tags)
    tag = _ebml(b"\x73\x73", _ebml(b"\x63\xc0", b"") + simple)
    segment = (_ebml(b"\x16\x54\xae\x6b", b"\x00" * 64)
               + _ebml(b"\x19\x41\xa4\x69", attachment)
               + _ebml(b"\x12\x54\xc3\x67", tag)
               + _ebml(b"\x1f\x43\xb6\x75", b"\x00" * 256))
    with open(path, "wb") as fh:
        fh.write(header + _ebml(b"\x18\x53\x80\x67", segment))


class UrlFromMkvTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.mkv = os.path.join(self._tmpdir, "test.mkv")

    def test_reads_purl_tag(self):
        make_mkv(self.mkv, [("TITLE", "Set"),
                            ("PURL", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
                            ("COMMENT", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")])
        self.assertEqual(self.cli._read_url_from_mkv(self.mkv),
                         "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_ignores_urls_in_description_before_purl(self):
        make_mkv(self.mkv, [
            ("DESCRIPTION", "part 1: https://youtu.be/AAAAAAAAAAA tracklist https://www.youtube.com/watch?v=BBBBBBBBBBB"),
            ("SYNOPSIS", "https://www.youtube.com/watch?v=BBBBBBBBBBB"),
            ("PURL", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
        ])
        self.assertEqual(self.cli._read_url_from_mkv(self.mkv),
                         "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_finds_tags_after_large_attachment(self):
        make_mkv(self.mkv, [("PURL", "https://youtu.be/dQw4w9WgXcQ?t=30")],
                 attachment=b"\xff" * 300000)
        self.assertEqual(self.cli._read_url_from_mkv(self.mkv),
                         "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_description_url_without_purl_returns_none(self):
        make_mkv(self.mkv, [("DESCRIPTION", "https://www.youtube.com/watch?v=BBBBBBBBBBB")])
        self.assertIsNone(self.cli._read_url_from_mkv(self.mkv))

    def test_malformed_purl_id_returns_none(self):
        make_mkv(self.mkv, [("PURL", "https://www.youtube.com/watch?v=dQw4w9WgXcQg")])
        self.assertIsNone(self.cli._read_url_from_mkv(self.mkv))

    def test_non_matroska_file_returns_none(self):
        with open(self.mkv, "wb") as f:
            f.write(b"PURL=https://www.youtube.com/watch?v=dQw4w9WgXcQ" + b"\x00" * 100)
        self.assertIsNone(self.cli._read_url_from_mkv(self.mkv))

    def test_no_tags_returns_none(self):
        make_mkv(self.mkv, [])
        self.assertIsNone(self.cli._read_url_from_mkv(self.mkv))

    def test_missing_file_returns_none(self):
        self.assertIsNone(self.cli._read_url_from_mkv(os.path.join(self._tmpdir, "nope.mkv")))

    def _reconcile_with_mkv_url(self, flac_filename):
        video_dir = os.path.join(self._tmpdir, "video")
        music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(video_dir)
        os.makedirs(music_dir)
        self.cli.VIDEO_DIR = video_dir
        self.cli.MUSIC_DIR = music_dir
        self.cli.PAIRS_FILE = os.path.join(self._tmpdir, "pairs.json")
        self.cli.HEOS_KEY = ""
        patcher_usage = mock.patch.object(
            self.cli.shutil, "disk_usage", return_value=ROOMY)
        patcher_usage.start()
        self.addCleanup(patcher_usage.stop)

        mkv_path = os.path.join(video_dir, "Artist - Song.mkv")
        make_mkv(mkv_path, [
            ("DESCRIPTION", "previous set: https://youtu.be/BBBBBBBBBBB"),
            ("PURL", "https://www.youtube.com/watch?v=mkv9url0000"),
        ])

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            with mock.patch.object(self.cli, "_enqueue_and_verify_once", return_value=(None, flac_filename)) as mock_enq:
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = self.cli.main(["reconcile"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("missing FLAC for: Artist - Song", out.getvalue())
        mock_enq.assert_called_once_with("https://www.youtube.com/watch?v=mkv9url0000", "audio")
        return out.getvalue()

    def test_reconcile_pairs_audio_fetched_from_mkv_tag(self):
        self._reconcile_with_mkv_url("Artist - Song.flac")
        self.assertEqual(self.cli._load_pairs(), [{
            "video": "Artist - Song.mkv", "flac": "Artist - Song.flac",
            "url": "https://www.youtube.com/watch?v=mkv9url0000"}])

    def test_reconcile_pairs_retitled_audio_and_does_not_refetch(self):
        self._reconcile_with_mkv_url("Artist - Song (Full Set).flac")
        self.assertEqual(self.cli._load_pairs(), [{
            "video": "Artist - Song.mkv", "flac": "Artist - Song (Full Set).flac",
            "url": "https://www.youtube.com/watch?v=mkv9url0000"}])
        make_flac(os.path.join(self.cli.MUSIC_DIR, "Artist - Song (Full Set).flac"))

        with mock.patch.object(self.cli, "_fetch_history", return_value={"done": [], "queue": [], "pending": []}):
            with mock.patch.object(self.cli, "_enqueue_and_verify_once") as mock_enq:
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = self.cli.main(["reconcile"])
        self.assertEqual(code, 0)
        mock_enq.assert_not_called()
        self.assertNotIn("missing FLAC", out.getvalue())


class PurlPairingTest(unittest.TestCase):
    """Reconcile against real MKV/FLAC fixtures that carry PURL tags."""

    ID_A = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
    ID_B = "https://www.youtube.com/watch?v=BBBBBBBBBBB"
    EMPTY = {"done": [], "queue": [], "pending": []}

    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.video_dir = os.path.join(self._tmpdir, "video")
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.video_dir)
        os.makedirs(self.music_dir)
        self.cli.VIDEO_DIR = self.video_dir
        self.cli.MUSIC_DIR = self.music_dir
        self.cli.PAIRS_FILE = os.path.join(self._tmpdir, "pairs.json")
        self.cli.HEOS_KEY = ""
        patcher = mock.patch.object(self.cli.shutil, "disk_usage", return_value=ROOMY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mkv(self, stem, url=None):
        make_mkv(os.path.join(self.video_dir, stem + ".mkv"),
                 [("PURL", url)] if url else [])

    def _flac(self, stem, url=None):
        make_flac(os.path.join(self.music_dir, stem + ".flac"),
                  tags={"PURL": url} if url else None)

    def _reconcile(self, enqueue_result=(None, None), history=None, history_error=None):
        fetch = (mock.patch.object(self.cli, "_fetch_history", side_effect=history_error)
                 if history_error else
                 mock.patch.object(self.cli, "_fetch_history",
                                   return_value=history or self.EMPTY))
        with fetch, mock.patch.object(self.cli, "_enqueue_and_verify_once",
                                      return_value=enqueue_result) as enq:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = self.cli.main(["reconcile"])
        self.assertEqual(code, 0, err.getvalue())
        return enq, out.getvalue(), err.getvalue()

    def test_read_url_from_flac_purl(self):
        self._flac("Set", "https://youtu.be/AAAAAAAAAAA?t=5")
        self._flac("Bad", "https://www.youtube.com/watch?v=short")
        self._flac("None")
        read = lambda stem: self.cli._read_url_from_flac(
            os.path.join(self.music_dir, stem + ".flac"))
        self.assertEqual(read("Set"), self.ID_A)
        self.assertIsNone(read("Bad"))
        self.assertIsNone(read("None"))

    def test_retitled_flac_paired_by_purl_id(self):
        self._mkv("DJ X - Live @ Venue", self.ID_A)
        self._flac("DJ X - Live @ Venue (Full Set)", self.ID_A)
        enq, out, _ = self._reconcile()
        enq.assert_not_called()
        self.assertNotIn("missing FLAC", out)
        self.assertEqual([(p["video"], p["flac"]) for p in self.cli._load_pairs()],
                         [("DJ X - Live @ Venue.mkv", "DJ X - Live @ Venue (Full Set).flac")])

    def test_same_title_with_conflicting_purl_ids_is_not_paired(self):
        self._mkv("X - Live Set", self.ID_A)
        self._flac("X - Live Set", self.ID_B)
        enq, out, _ = self._reconcile(enqueue_result=("boom", None))
        self.assertIn("missing FLAC for: X - Live Set", out)
        enq.assert_called_with(self.ID_A, "audio")
        self.assertEqual(self.cli._load_pairs(), [])
        os.remove(os.path.join(self.video_dir, "X - Live Set.mkv"))
        self._reconcile()
        self.assertTrue(os.path.isfile(os.path.join(self.music_dir, "X - Live Set.flac")))

    def test_same_named_download_of_other_video_is_not_paired(self):
        self._mkv("X - Live Set", self.ID_A)
        self._flac("X - Live Set", self.ID_B)
        enq, _, err = self._reconcile(enqueue_result=(None, "X - Live Set.flac"))
        enq.assert_called_with(self.ID_A, "audio")
        self.assertIn("belongs to another video", err)
        self.assertEqual(self.cli._load_pairs(), [])
        self.assertEqual(self.cli._attempt_state("X - Live Set.mkv")[0], 1)
        os.remove(os.path.join(self.video_dir, "X - Live Set.mkv"))
        self._reconcile()
        self.assertTrue(os.path.isfile(os.path.join(self.music_dir, "X - Live Set.flac")))

    def test_same_title_pairs_when_one_side_lacks_purl(self):
        self._mkv("X - Live Set", self.ID_A)
        self._flac("X - Live Set")
        enq, _, _ = self._reconcile()
        enq.assert_not_called()
        self.assertEqual([p["flac"] for p in self.cli._load_pairs()], ["X - Live Set.flac"])

    def test_failed_attempts_cap_then_daily_retry_then_clear(self):
        self._mkv("X - Set", self.ID_A)
        for _ in range(2):
            self._reconcile(enqueue_result=("crashed", None))
        self.assertEqual(self.cli._attempt_state("X - Set.mkv")[0], 2)

        enq, _, err = self._reconcile()
        enq.assert_not_called()
        self.assertIn("unresolved (2 attempts): X - Set", err)

        self.cli._save_pairs([])
        self.assertEqual(self.cli._attempt_state("X - Set.mkv")[0], 2)

        attempts = self.cli._load_attempts()
        attempts["X - Set.mkv"]["last"] -= self.cli.ATTEMPT_RETRY_S + 1
        self.cli._save_attempts(attempts)

        def land(url, kind):
            self._flac("X - Set (Full)", self.ID_A)
            return None, "X - Set (Full).flac"
        with mock.patch.object(self.cli, "_fetch_history", return_value=self.EMPTY), \
                mock.patch.object(self.cli, "_enqueue_and_verify_once", side_effect=land):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.cli.main(["reconcile"])
        self.assertEqual(self.cli._attempt_state("X - Set.mkv"), (0, 0.0))
        self.assertEqual([p["flac"] for p in self.cli._load_pairs()], ["X - Set (Full).flac"])

    def test_history_failure_does_not_count_missing_url(self):
        self._mkv("No Tag Set")
        _, _, err = self._reconcile(history_error=OSError("down"))
        self.assertIn("cannot find URL", err)
        self.assertEqual(self.cli._attempt_state("No Tag Set.mkv")[0], 0)
        self._reconcile()
        self.assertEqual(self.cli._attempt_state("No Tag Set.mkv")[0], 1)


class ReconcileResetTest(unittest.TestCase):
    """Tests for reconcile --reset clearing retry counters."""

    ID_A = "AAAAAAAAAAA"

    def setUp(self):
        self.cli = load_cli()
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir)
        self.video_dir = os.path.join(self._tmpdir, "video")
        self.music_dir = os.path.join(self._tmpdir, "music")
        os.makedirs(self.video_dir)
        os.makedirs(self.music_dir)
        self.cli.VIDEO_DIR = self.video_dir
        self.cli.MUSIC_DIR = self.music_dir
        self.cli.PAIRS_FILE = os.path.join(self._tmpdir, "pairs.json")
        self.cli.HEOS_KEY = ""
        self.cli.HEOS_API = "http://127.0.0.1:1"

    def _mkv(self, stem, url=None):
        mkv_path = os.path.join(self.video_dir, stem + ".mkv")
        make_mkv(mkv_path, [("PURL", url)] if url else [])

    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_reset_clears_existing_attempts(self):
        self._mkv("DJ X - Live @ Venue", "https://www.youtube.com/watch?v=" + self.ID_A)
        self.cli._save_attempts({"DJ X - Live @ Venue.mkv": {"count": 2, "last": time.time()}})
        code, out, err = self._run("reconcile", "--reset", "DJ X - Live @ Venue")
        self.assertEqual(code, 0, err)
        self.assertIn("reset 2 failed attempt(s) for: DJ X - Live @ Venue.mkv", out)
        self.assertEqual(self.cli._attempt_state("DJ X - Live @ Venue.mkv"), (0, 0.0))

    def test_reset_by_mkv_basename_with_extension(self):
        self._mkv("Another Set")
        self.cli._save_attempts({"Another Set.mkv": {"count": 1, "last": time.time()}})
        code, out, err = self._run("reconcile", "--reset", "Another Set.mkv")
        self.assertEqual(code, 0, err)
        self.assertIn("reset 1 failed attempt(s) for: Another Set.mkv", out)
        self.assertEqual(self.cli._attempt_state("Another Set.mkv"), (0, 0.0))

    def test_reset_by_video_id(self):
        self._mkv("Some Video", "https://www.youtube.com/watch?v=" + self.ID_A)
        self.cli._save_attempts({"Some Video.mkv": {"count": 3, "last": time.time()}})
        code, out, err = self._run("reconcile", "--reset", self.ID_A)
        self.assertEqual(code, 0, err)
        self.assertIn("reset 3 failed attempt(s) for: Some Video.mkv", out)
        self.assertEqual(self.cli._attempt_state("Some Video.mkv"), (0, 0.0))

    def test_reset_refuses_unknown_basename(self):
        code, _, err = self._run("reconcile", "--reset", "No Such Video")
        self.assertEqual(code, 1)
        self.assertIn("no video found: 'No Such Video'", err)

    def test_reset_refuses_unknown_video_id(self):
        code, _, err = self._run("reconcile", "--reset", "ZZZZZZZZZZZ")
        self.assertEqual(code, 1)
        self.assertIn("no video found with id 'ZZZZZZZZZZZ'", err)

    def test_reset_no_attempts_reports_zero(self):
        self._mkv("Fresh Video")
        code, out, err = self._run("reconcile", "--reset", "Fresh Video")
        self.assertEqual(code, 0, err)
        self.assertIn("no attempts to reset for: Fresh Video.mkv", out)

    def test_reset_missing_argument_usage_error(self):
        code, _, err = self._run("reconcile", "--reset")
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_reconcile_usage_error_on_extra_args_still_works(self):
        code, _, err = self._run("reconcile", "extra-arg")
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)


if __name__ == "__main__":
    unittest.main()