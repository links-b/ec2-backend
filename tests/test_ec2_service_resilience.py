from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import quote


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LIGHTING_SLOT = "20261128T040000Z"
TILE = "53394611"
CLIENT_IDENTITY = quote("-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----")

# Binding on port zero avoids the race between reserving and listening on a test port.
# Signals identify the worker's actual lifetime without substituting a request handler.
CHILD_SERVER = """
from pathlib import Path
from ec2_region_api import RegionalServer


class ObservableServer(RegionalServer):
    def process_request_thread(self, request, address):
        print("accepted", flush=True)
        try:
            super().process_request_thread(request, address)
        finally:
            print("finished", flush=True)


with ObservableServer(("127.0.0.1", 0), Path("frames"), 1) as server:
    print(f"ready {server.server_port}", flush=True)
    server.serve_forever()
"""


class ServiceResilienceTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "frames").mkdir()
        self.log = self.root / "server.log"
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-u", "-c", CHILD_SERVER],
                cwd=self.root,
                env={**os.environ, "PYTHONPATH": str(SCRIPTS)},
                stdout=subprocess.PIPE,
                stderr=log,
                bufsize=0,
            )
        self.addCleanup(self.stop_server)
        prefix, port = self.signal().split()
        self.assertEqual(prefix, b"ready")
        self.port = int(port)

    def stop_server(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process.stdout.close()

    def signal(self):
        with DefaultSelector() as selector:
            selector.register(self.process.stdout, EVENT_READ)
            if selector.select(timeout=10):
                line = self.process.stdout.readline()
                if line:
                    return line.strip()
        self.fail(f"API child did not report its state (exit={self.process.poll()}).\n{self.log.read_text()}")

    def get(self, path, headers=None, *, expect_worker=True):
        request_headers = {"X-Amzn-Mtls-Clientcert-Leaf": CLIENT_IDENTITY, **(headers or {})}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=3)) as connection:
            connection.request("GET", path, headers=request_headers)
            with connection.getresponse() as response:
                result = response.status, response.headers, response.read()
        if expect_worker:
            self.assertEqual(self.signal(), b"accepted")
            self.assertEqual(self.signal(), b"finished")
        return result

    def lighting_database(self, generation, atlas=None):
        release = self.root / generation
        slots = release / "slots"
        slots.mkdir(parents=True)
        database = slots / f"{LIGHTING_SLOT}.sqlite3"
        if atlas is None:
            database.write_bytes(b"invalid SQLite header")
        else:
            metadata = {"tile": TILE, "atlas": atlas, "bounds": [139.7, 35.6, 139.8, 35.7]}
            with closing(sqlite3.connect(database)) as data, data:
                data.execute("CREATE TABLE tiles (tile TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
                data.execute("INSERT INTO tiles VALUES (?, ?)", (TILE, json.dumps(metadata)))
        return release

    def switch_lighting(self, release):
        staged = self.root / "lighting-next"
        staged.symlink_to(release.name, target_is_directory=True)
        staged.replace(self.root / "lighting-data")

    def assert_lighting(self, reply, atlas):
        status, headers, body = reply
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        document = json.loads(body)
        self.assertEqual(document["slot"], LIGHTING_SLOT)
        self.assertEqual(document["tiles"][0]["atlas"], atlas)
        return headers["ETag"]

    def test_saturated_worker_rejects_and_recovers_after_client_disconnect(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as held:
            held.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n")
            self.assertEqual(self.signal(), b"accepted")
            status, headers, body = self.get("/v1/grid", expect_worker=False)
            self.assertEqual(status, 503)
            self.assertEqual(headers["Retry-After"], "1")
            self.assertEqual(body, b"")
            held.shutdown(socket.SHUT_RDWR)

        self.assertEqual(self.signal(), b"finished")
        status, _, body = self.get("/v1/grid")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["crs"], "tokyo-local-mercator-v1")
        self.assertIsNone(self.process.poll())

    def test_corrupt_database_returns_503_and_live_release_rollback_recovers(self):
        previous = self.lighting_database("previous", "a" * 64)
        corrupt = self.lighting_database("corrupt")
        replacement = self.lighting_database("replacement", "b" * 64)
        path = f"/v1/lighting/tiles?slot={LIGHTING_SLOT}"
        self.switch_lighting(previous)
        old_tag = self.assert_lighting(self.get(path), "a" * 64)

        self.switch_lighting(corrupt)
        status, headers, body = self.get(path)
        self.assertEqual(status, 503)
        self.assertEqual(headers["Retry-After"], "1")
        self.assertEqual(json.loads(body), {"error": "lighting_data_unavailable"})
        self.assertEqual(self.get("/v1/grid")[0], 200)

        self.switch_lighting(previous)
        self.assertEqual(self.assert_lighting(self.get(path), "a" * 64), old_tag)

        self.switch_lighting(replacement)
        new_tag = self.assert_lighting(self.get(path, {"If-None-Match": old_tag}), "b" * 64)
        self.assertNotEqual(new_tag, old_tag)
        status, headers, body = self.get(path, {"If-None-Match": new_tag})
        self.assertEqual((status, headers["ETag"], body), (304, new_tag, b""))
        self.assertNotIn("Content-Length", headers)
        self.assertIsNone(self.process.poll())
