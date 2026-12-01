"""Contract tests for the files.ir API: the shape of the answers, the download redirect and
the headers we send - against a real HTTP server, which the in-memory FakeDestination can't show."""
import json
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pastoo.remote import filesir
from pastoo.remote.base import RemoteError


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _handle(self, method):
        url = urllib.parse.urlsplit(self.path)
        body = None
        if method == "POST":
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append({"method": method, "path": self.path, "headers": dict(self.headers), "body": body})
        route = self.server.routes.get((method, url.path))
        if route is None:
            status, headers, payload = 404, {}, b""
        else:
            status, headers, payload = route(url, body)
        if isinstance(payload, str):
            payload = payload.encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class Contract(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.routes, self.server.seen = {}, []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.saved_api = filesir.API
        filesir.API = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"
        self.addCleanup(setattr, filesir, "API", self.saved_api)
        self.host = self.server.server_address[1]
        self.api = filesir.FilesIr("sk-unit-test")

    def route(self, method, path, answer):
        self.server.routes[(method, path)] = lambda url, body: answer(url, body)

    def json_route(self, method, path, data, status=200):
        self.route(method, path, lambda url, body: (status, {"Content-Type": "application/json"},
                                                    json.dumps(data)))

    def calls(self, method, path=None):
        return [c for c in self.server.seen if c["method"] == method and (path is None or c["path"].startswith(path))]

    # ---- find_root ----

    def test_find_root_takes_the_top_level_folder_with_that_name(self):
        self.json_route("GET", "/api/v1/drive/file-entries", {"data": [
            {"id": 5, "name": "Photos", "type": "folder", "parent_id": 3, "deleted_at": None},
            {"id": 7, "name": "Photos", "type": "folder", "parent_id": None, "deleted_at": None},
            {"id": 8, "name": "Photos", "type": "folder", "parent_id": None, "deleted_at": "2026-01-01"},
        ]})
        self.assertEqual(self.api.find_root("Photos"), 7)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.calls("GET")[0]["path"]).query)
        self.assertEqual(query.get("query"), ["Photos"])
        self.assertEqual(query.get("type"), ["folder"])

    # ---- entries ----

    def test_entries_follows_the_pages_and_leaves_the_trash_out(self):
        pages = {
            1: {"data": [{"id": 1, "name": "a.zip", "type": "file"}, {"id": 2, "name": "gone", "deleted_at": "x"}],
                "next_page": 2},
            2: {"data": [{"id": 3, "name": "b", "type": "folder"}], "next_page": None},
        }
        self.route("GET", "/api/v1/drive/file-entries",
                   lambda url, body: (200, {}, json.dumps(pages[int(
                       urllib.parse.parse_qs(url.query).get("page", ["1"])[0])])))
        self.assertEqual([e["name"] for e in self.api.entries(9)], ["a.zip", "b"])
        self.assertEqual(len(self.calls("GET")), 2)
        self.assertIn("parentIds=9", self.calls("GET")[0]["path"])

    # ---- download ----

    def test_download_follows_the_redirect_without_taking_the_key_along(self):
        # the API answers with a redirect to the storage host, as files.ir does (a different name)
        self.route("GET", "/api/v1/file-entries/11",
                   lambda url, body: (302, {"Location": f"http://localhost:{self.host}/storage/11"}, b""))
        self.route("GET", "/storage/11", lambda url, body: (200, {}, b"the bundle"))
        self.assertEqual(self.api.download(11), b"the bundle")
        api_call, storage_call = self.calls("GET")[0], self.calls("GET")[1]
        self.assertEqual(api_call["headers"].get("Authorization"), "Bearer sk-unit-test")
        self.assertNotIn("Authorization", storage_call["headers"])     # not for another host
        self.assertEqual(storage_call["path"], "/storage/11")

    def test_check_download_goes_through_the_same_redirect(self):
        self.route("GET", "/api/v1/file-entries/12",
                   lambda url, body: (302, {"Location": f"http://localhost:{self.host}/storage/12"}, b""))
        self.route("GET", "/storage/12", lambda url, body: (200, {}, b"x" * 4096))
        self.api.check_download(12)
        self.assertEqual([c["path"] for c in self.calls("GET")],
                         ["/api/v1/file-entries/12", "/storage/12"])

    def test_check_download_reports_a_refused_server(self):
        self.route("GET", "/api/v1/file-entries/13", lambda url, body: (403, {}, b"no"))
        with self.assertRaises(RemoteError) as cm:
            self.api.check_download(13)
        self.assertIn("HTTP 403", str(cm.exception))

    # ---- upload ----

    def test_upload_sends_the_parent_and_the_file_and_checks_the_size(self):
        def upload(url, body):
            return 200, {"Content-Type": "application/json"}, json.dumps(
                {"fileEntry": {"id": 99, "file_size": len(b"data")}})
        self.route("POST", "/api/v1/uploads", upload)
        self.assertEqual(self.api.upload("a.zip", b"data", 5), 99)
        call = self.calls("POST")[0]
        self.assertEqual(call["headers"].get("Authorization"), "Bearer sk-unit-test")
        self.assertIn('name="parentId"', call["body"].decode())
        self.assertIn('filename="a.zip"', call["body"].decode())
        self.assertIn(b"data", call["body"])

        self.route("POST", "/api/v1/uploads", lambda url, body: (
            200, {}, json.dumps({"fileEntry": {"id": 99, "file_size": 1}})))
        with self.assertRaises(RemoteError):
            self.api.upload("a.zip", b"data", 5)

    # ---- list_roots ----

    def test_list_roots_marks_only_folders_holding_a_backup(self):
        roots = [{"id": 1, "name": "A", "type": "folder", "parent_id": None},
                 {"id": 2, "name": "B", "type": "folder", "parent_id": None},
                 {"id": 3, "name": "nested", "type": "folder", "parent_id": 1}]
        entries = {1: [{"id": 10, "name": "_backup.json", "type": "file"},
                       {"id": 11, "name": "a.zip", "type": "file"}],
                   2: [{"id": 12, "name": "b.zip", "type": "file"}]}

        def answer(url, body):
            query = urllib.parse.parse_qs(url.query)
            data = entries[int(query["parentIds"][0])] if "parentIds" in query else roots
            return 200, {"Content-Type": "application/json"}, json.dumps({"data": data})
        self.route("GET", "/api/v1/drive/file-entries", answer)
        found = {r["name"]: r["has_backup"] for r in self.api.list_roots()}
        self.assertEqual(found, {"A": True, "B": False})

    def test_a_bad_answer_is_a_clear_error(self):
        self.route("GET", "/api/v1/user/space-usage", lambda url, body: (401, {}, b'{"message": "no"}'))
        with self.assertRaises(RemoteError) as cm:
            self.api.usage()
        self.assertIn("HTTP 401", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
