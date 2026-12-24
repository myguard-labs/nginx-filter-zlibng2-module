"""Test servers and a raw HTTP client, standard library only."""

import atexit
import os
import re
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NGINX_BIN = os.environ["NGINX_BIN"]
MODULE_SO = os.environ["MODULE_SO"]

# A broken filter can send without end. The tests must fail then, not use up the
# machine's memory: no response, packed or unpacked, may be larger than this.
MAX_RESPONSE = 64 << 20

# The backstop for everything else, per process; nginx inherits it.
MAX_MEMORY = 2 << 30
if "ASAN_OPTIONS" not in os.environ:
    # AddressSanitizer reserves terabytes of address space.
    resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))

GZIP = {"Accept-Encoding": "gzip"}

# How long nginx may take to get a worker and answer; Valgrind runs use the same code.
START_SECONDS = 60

# How long the master may take to stop before its process group is killed, which fails the
# test. Long, so that a slow host or Valgrind's leak check is not taken for a hang.
STOP_SECONDS = 60
# The same when Python exits, after an interrupted run: ci/run.sh kills a part that still
# runs 15 seconds after SIGTERM, and nginx would be left behind then.
EXIT_SECONDS = 10

# A crash or a fault that a client cannot see, for example after the response is out.
# stop() fails when the error log has a line with one of these.
BAD_LOG = ("exited on signal", "[alert]", "zlibng: panic")

# A finally or atexit handler only runs if SIGTERM ends Python the normal way. As a
# KeyboardInterrupt, because unittest catches SystemExit in a test and goes on.
signal.signal(signal.SIGTERM, signal.default_int_handler)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def web_root(files, add_cleanup):
    """A temporary directory with these files, for as long as the test needs it."""
    root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
    add_cleanup(shutil.rmtree, root)
    for name, body in files.items():
        (root / name).write_bytes(body)
    return root


def wait_for(condition, what, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class Nginx:
    """One nginx with a single worker on a free loopback port.

    add_cleanup takes its stop(); without one, the caller stops it. Without
    gzip_breach_guard, the module's only directive, the same configuration works without
    the module; nginx's own gzip then does the work.
    """

    def __init__(self, http, root, add_cleanup=None, module=True, listen="", outer=""):
        self.work = Path(tempfile.mkdtemp(prefix="zlibng-test-"))
        self.log = self.work / "error.log"
        self.process = None
        self.expected_log = []
        atexit.register(self.stop, EXIT_SECONDS)
        for _ in range(5):
            self.port = free_port()
            if self._start(http, root, module, listen, outer):
                if add_cleanup:
                    add_cleanup(self.stop)
                return
        raise RuntimeError(f"nginx did not start:\n{self.log_text()}")

    def _start(self, http, root, module, listen, outer):
        temp = "".join(
            f"{name}_temp_path {self.work}/{name};\n"
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        )
        config = self.work / "nginx.conf"
        config.write_text(
            f"""{f"load_module {MODULE_SO};" if module else ""}
daemon off;
{"user root;" if os.geteuid() == 0 else ""}
worker_processes 1;
pid {self.work}/nginx.pid;
error_log {self.log} debug;
events {{}}
http {{
    access_log off;
    {temp}
    types {{ text/html html; text/plain txt; application/octet-stream bin; }}
    default_type text/html;
    root {root};
    {outer}
    server {{
        listen 127.0.0.1:{self.port} {listen};
        {http}
    }}
}}
"""
        )
        self.process = subprocess.Popen(
            [NGINX_BIN, "-p", self.work, "-c", config, "-e", self.log],
            stderr=subprocess.DEVNULL,
            # A group of its own, so that the workers can be killed with the master.
            # A Ctrl-C does not reach it then: atexit stops it.
            start_new_session=True,
        )
        deadline = time.monotonic() + START_SECONDS
        # A master that ended, or never gets a worker: the caller tries another port.
        while not self._exited() and time.monotonic() <= deadline:
            try:
                if self._probe(deadline) and self.worker():
                    return True
            except OSError:
                pass
            time.sleep(0.02)
        self._kill()
        return False

    def _probe(self, deadline):
        """Opens a connection, sends nothing, and waits until nginx has closed it.

        The port answers before the worker exists. A server that is stopped with the
        connection still open leaves its memory behind, which Valgrind reports as lost.
        """
        with socket.create_connection(("127.0.0.1", self.port), 1) as sock:
            sock.shutdown(socket.SHUT_WR)
            # Short, so that a master that ended or the deadline is seen.
            sock.settimeout(0.1)
            while not self._exited() and time.monotonic() <= deadline:
                try:
                    return sock.recv(1) == b""
                except TimeoutError:
                    pass
        return False

    def _exited(self):
        """Whether the master has ended. It is not reaped: until then its group ID is ours."""
        if self.process.returncode is not None:
            return True
        options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, self.process.pid, options) is not None

    def _kill(self):
        """Kills what is left of nginx's process group and reaps the master."""
        # After the reaping, the group ID can belong to someone else.
        if self.process.returncode is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

    def workers(self):
        """The process IDs of the workers, more than one during a reload."""
        children = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children")
        return [int(pid) for pid in children.read_text().split()]

    def worker(self):
        """The process ID of the first worker, or None."""
        return next(iter(self.workers()), None)

    def log_text(self):
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def module_log(self, start=0):
        """This module's log messages, from the given message on."""
        return re.findall(r"zlibng: ([^\n]*?)(?:,? (?:while|client:)[^\n]*)?\n", self.log_text())[
            start:
        ]

    def output_buffers(self, start=0):
        """The sizes of the output buffers allocated since then, in order."""
        log = "\n".join(self.module_log(start))
        return [int(size) for size in re.findall(r"output buffer \d+, (\d+) bytes", log)]

    def expect_log(self, text):
        """Lets stop() accept the error log lines with this text, which a test provokes."""
        # A part of a marker would accept every line with that marker.
        if any(text in marker for marker in BAD_LOG):
            raise ValueError(f"{text!r} does not name one line")
        self.expected_log.append(text)

    def _bad_log_lines(self):
        if not self.log.exists():
            return []
        with self.log.open(errors="replace") as log:
            return [
                line.rstrip("\n")
                for line in log
                if any(marker in line for marker in BAD_LOG)
                and not any(text in line for text in self.expected_log)
            ]

    def stop(self, seconds=None):
        """Stops nginx and removes its directory, then fails if it did not stop cleanly
        or its error log has a bad line. While another exception is on its way, that is
        only printed, so that it does not take the other's place."""
        problems = []
        # A reaped master was already looked at.
        if self.process and self.process.returncode is None:
            if not self._exited():
                # Not terminate(): that reaps a master which has just ended.
                os.kill(self.process.pid, signal.SIGTERM)
                deadline = time.monotonic() + (STOP_SECONDS if seconds is None else seconds)
                while not self._exited() and time.monotonic() < deadline:
                    time.sleep(0.02)
            self._kill()
            # Not 0 after a crash, and when it had to be killed here.
            if self.process.returncode:
                problems.append(f"nginx did not stop cleanly: status {self.process.returncode}")
        try:
            problems += self._bad_log_lines()
        finally:
            shutil.rmtree(self.work, ignore_errors=True)
        if problems:
            message = "\n".join([f"nginx in {self.work} failed:", *problems[:20]])
            if sys.exc_info()[1] is None:
                raise AssertionError(message)
            print(message, file=sys.stderr)


class Upstream(ThreadingHTTPServer):
    """An origin whose answers are plain functions of the request handler."""

    daemon_threads = True

    def __init__(self, routes, add_cleanup):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                name, _, self.argument = self.path.strip("/").partition("/")
                try:
                    routes[name](self)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True

            def start(self, status=200, headers=()):
                self.send_response(status)
                for name, value in {"Content-Type": "text/html", **dict(headers)}.items():
                    self.send_header(name, value)
                self.end_headers()

            def reply(self, body, headers=(), status=200):
                """A whole reply with its length. The length comes after the other
                headers, or where they have "Content-Length": None."""
                headers = dict(headers)
                headers["Content-Length"] = str(len(body))
                self.start(status, headers)
                self.wfile.write(body)

            def chunks(self, pieces):
                """A whole chunked reply, each piece in a chunk of its own."""
                self.start_chunked()
                for piece in pieces:
                    self.chunk(piece)
                self.chunk(b"")

            def start_chunked(self):
                self.start(headers={"Transfer-Encoding": "chunked"})

            def chunk(self, data):
                self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))

            def log_message(self, *_):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()
        add_cleanup(self.stop)

    def stop(self):
        self.shutdown()
        self.server_close()


class Flushes:
    """A route that sends a piece only after the client has decoded the one before,
    which the client says with decoded.release()."""

    def __init__(self, noise, patience):
        self.pieces = [noise[:size] for size in (1, 5000, 8192, 1, 60000, 100)]
        self.patience = patience
        self.decoded = threading.Semaphore(0)

    def __call__(self, request):
        request.start_chunked()
        for piece in self.pieces:
            request.chunk(piece)
            if not self.decoded.acquire(timeout=self.patience):
                request.close_connection = True
                return
        request.chunk(b"")


class Response:
    def __init__(self, raw):
        self.raw = raw
        head, separator, self.wire = raw.partition(b"\r\n\r\n")
        if not separator:
            raise AssertionError(f"no complete response head: {raw[:200]!r}")
        status, *lines = head.decode("latin-1").split("\r\n")
        self.status = int(status.split()[1])
        self.headers = {}
        for line in lines:
            name, _, value = line.partition(": ")
            self.headers[name.lower()] = value

    @property
    def body(self):
        """The body without chunked framing, which must be complete."""
        if self.headers.get("transfer-encoding") != "chunked":
            return self.wire
        parts, position = [], 0
        while True:
            line_end = self.wire.index(b"\r\n", position)
            size = int(self.wire[position:line_end], 16)
            if size < 0:
                raise AssertionError(f"negative chunk size: {self.wire[position:line_end]!r}")
            position = line_end + 2
            if size == 0:
                if self.wire[position:] != b"\r\n":
                    raise AssertionError("data after the last chunk")
                return b"".join(parts)
            parts.append(self.wire[position : position + size])
            if self.wire[position + size : position + size + 2] != b"\r\n":
                raise AssertionError("a chunk is not followed by CRLF")
            position += size + 2


def gunzip(data):
    """Decompresses exactly one complete gzip member."""
    decoder = zlib.decompressobj(31)
    plain = decoder.decompress(data, MAX_RESPONSE)
    if not decoder.eof or decoder.unused_data:
        raise AssertionError("not exactly one complete gzip member")
    return plain


def unpacks_in_window(data, bits):
    """Whether a client that keeps only the last 2**bits bytes can unpack this member."""
    decoder = zlib.decompressobj(16 + bits)
    try:
        # One byte at a time: zlib can also look back in the output of the same call.
        for start in range(0, len(data), 256):
            piece = data[start : start + 256]
            while decoder.decompress(piece, 1) or decoder.unconsumed_tail:
                piece = decoder.unconsumed_tail
    except zlib.error:
        return False
    if not decoder.eof:
        raise AssertionError("not a complete gzip member")
    return True


def connect(port, path, headers=(), method="GET", version="1.1", receive_buffer=None):
    """Sends a request and returns the socket. The headers are a dict, or pairs if a name
    comes more than once."""
    sock = socket.socket()
    if receive_buffer:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
    sock.settimeout(30)
    sock.connect(("127.0.0.1", port))
    pairs = headers.items() if isinstance(headers, dict) else headers
    lines = [f"{method} {path} HTTP/{version}", "Host: test", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in pairs]
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    return sock


def read_all(sock):
    parts, size = [], 0
    with sock:
        while part := sock.recv(1 << 18):
            parts.append(part)
            size += len(part)
            if size > MAX_RESPONSE:
                raise AssertionError(f"response is larger than {MAX_RESPONSE} bytes")
    return b"".join(parts)


def fetch(port, path, headers=(), **options):
    return Response(read_all(connect(port, path, headers, **options)))
