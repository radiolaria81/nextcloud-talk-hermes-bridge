"""MEDIA: upload/share; the fake Nextcloud binds only an ephemeral loopback port."""
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs

from nextcloud_talk_hermes_bridge import talk_upload as up


class ExtractTests(unittest.TestCase):
    def test_extracts_lines_and_captions(self):
        text, medien = up.extract_media("Hier:\nMEDIA:/tmp/a.png | Karte\n  MEDIA: /tmp/b.pdf\nEnde")
        self.assertEqual(text, "Hier:\nEnde")
        self.assertEqual(medien, [("/tmp/a.png", "Karte"), ("/tmp/b.pdf", "")])

    def test_inline_mention_is_not_a_media_line(self):
        text, medien = up.extract_media("Schreib MEDIA:/x in eine eigene Zeile")
        self.assertEqual(medien, [])


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rejects_relative_missing_empty_env_ssh(self):
        (self.d / "leer.png").write_bytes(b"")
        (self.d / ".env").write_text("X=1")
        (self.d / ".ssh").mkdir()
        (self.d / ".ssh" / "id").write_text("k")
        for pfad in ("rel.png", str(self.d / "fehlt.png"), str(self.d / "leer.png"),
                     str(self.d / ".env"), str(self.d / ".ssh" / "id"), str(self.d)):
            self.assertIsNone(up.check_file(pfad)[0], pfad)

    def test_sync_path_mapping(self):
        root = self.d / "Nextcloud"
        (root / "Magic").mkdir(parents=True)
        datei = root / "Magic" / "Karte 1.jpg"
        datei.write_bytes(b"x")
        with mock.patch.dict(os.environ, {"TALK_UPLOAD_SYNC_ROOT": str(root)}, clear=False):
            os.environ.pop("TALK_UPLOAD_SYNC_REMOTE", None)
            self.assertEqual(up.sync_path(datei.resolve()), "/Magic/Karte 1.jpg")
            self.assertEqual(up.sync_path((self.d / "x.jpg")), "")
        with mock.patch.dict(os.environ, {"TALK_UPLOAD_SYNC_ROOT": str(root),
                                          "TALK_UPLOAD_SYNC_REMOTE": "/Schnupsi/"}):
            self.assertEqual(up.sync_path(datei.resolve()), "/Schnupsi/Magic/Karte 1.jpg")


class ShareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _rec(self):
                n = int(self.headers.get("Content-Length") or 0)
                requests.append((self.command, self.path, self.rfile.read(n)))

            def do_MKCOL(self):
                self._rec(); self.send_response(201); self.end_headers()

            def do_PUT(self):
                self._rec(); self.send_response(201); self.end_headers()

            def do_POST(self):
                self._rec()
                body = json.dumps({"ocs": {"meta": {"status": "ok"}, "data": {}}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.requests.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "TALK_UPLOAD_ENABLED": "1",
            "NEXTCLOUD_URL": f"http://127.0.0.1:{self.server.server_port}",
            "TALK_WEBDAV_USER": "agent",
            "TALK_WEBDAV_APP_PASSWORD": "pw",
            "TALK_UPLOAD_SYNC_ROOT": str(self.d / "Nextcloud"),
        })
        self.env.start()
        os.environ.pop("TALK_UPLOAD_SYNC_REMOTE", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _share_fields(self):
        method, path, body = self.requests[-1]
        self.assertEqual((method, path), ("POST", "/ocs/v2.php/apps/files_sharing/api/v1/shares"))
        return {k: v[0] for k, v in parse_qs(body.decode()).items()}

    def test_file_in_sync_folder_is_shared_without_upload(self):
        (self.d / "Nextcloud" / "Magic").mkdir(parents=True)
        datei = self.d / "Nextcloud" / "Magic" / "karte.jpg"
        datei.write_bytes(b"jpg")
        ok, msg = up.upload_and_share(str(datei), "abcd1234", "Karte", 7)
        self.assertTrue(ok, msg)
        self.assertEqual([r[0] for r in self.requests], ["POST"])
        f = self._share_fields()
        self.assertEqual(f["path"], "/Magic/karte.jpg")
        self.assertEqual(f["shareType"], "10")
        self.assertEqual(json.loads(f["talkMetaData"]), {"caption": "Karte", "replyTo": 7})

    def test_file_outside_sync_folder_is_uploaded_first(self):
        datei = self.d / "lokal.png"
        datei.write_bytes(b"png")
        ok, msg = up.upload_and_share(str(datei), "abcd1234")
        self.assertTrue(ok, msg)
        self.assertEqual([r[0] for r in self.requests], ["MKCOL", "PUT", "POST"])
        put_path = self.requests[1][1]
        self.assertTrue(put_path.startswith("/remote.php/dav/files/agent/Talk-Ausgang/"), put_path)
        self.assertEqual(self.requests[1][2], b"png")
        self.assertTrue(self._share_fields()["path"].startswith("/Talk-Ausgang/"))

    def test_invalid_token_sends_nothing(self):
        datei = self.d / "lokal.png"
        datei.write_bytes(b"png")
        ok, _ = up.upload_and_share(str(datei), "../x")
        self.assertFalse(ok)
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
