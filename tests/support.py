"""Shared helpers: a clean database per test, and a real HTTP server."""

import http.client
import json
import socket
import threading
import time
import unittest

import uvicorn

from tracebeam import database
from tracebeam.main import app


class DBTestCase(unittest.TestCase):
    def setUp(self):
        database.init_db()
        with database.engine.begin() as conn:
            for table in database.Base.metadata.tables.values():
                conn.execute(table.delete())
        self.db = database.SessionLocal()
        self.addCleanup(self.db.close)


class Server:
    """The app on a free loopback port. ``lifespan="off"`` leaves out the
    scheduler, so nothing probes or writes behind a test's back."""

    def __init__(self, lifespan="off"):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.server = uvicorn.Server(
            uvicorn.Config(app, lifespan=lifespan, log_level="warning"))
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def stop(self):
        self.server.should_exit = True
        self.thread.join(15)
        self.sock.close()

    def request(self, method, path, body=None, host=None):
        """Return ``(status, body)``, with the body decoded when it is JSON."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host} if host is not None else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            data = response.read().decode()
            if "json" in (response.getheader("Content-Type") or ""):
                data = json.loads(data)
            return response.status, data
        finally:
            conn.close()
