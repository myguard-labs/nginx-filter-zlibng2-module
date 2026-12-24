"""Over HTTP/2: whole and flushed responses, resets, several streams and small windows."""

import random
import re
import socket
import struct
import subprocess
import unittest
import zlib

from harness import Flushes, Nginx, Upstream, gunzip, wait_for, web_root

# Frame types and flags, RFC 9113 section 6.
DATA, HEADERS, RST_STREAM, SETTINGS, PING, GOAWAY, WINDOW_UPDATE = 0, 1, 3, 4, 6, 7, 8
END_STREAM = ACK = 0x1
END_HEADERS = 0x4
INITIAL_WINDOW_SIZE = 4
CANCEL = 8
WINDOW = 65535  # the protocol's default

# Long enough for a loaded host under Valgrind.
PATIENCE = 120

NOISE = random.Random(3).randbytes(1 << 20)
# Each is its own page, and much more than the buffers of its location hold.
STREAMS = {f"/few/{n}.html": random.Random(10 + n).randbytes(60_000) for n in range(6)}

flushes = Flushes(NOISE, PATIENCE)


def literal(index, value):
    """A header without the dynamic table, its name taken from the static one."""
    name = bytes([index]) if index < 15 else bytes([15, index - 15])
    assert len(value) < 127
    return name + bytes([len(value)]) + value.encode()


def field(name, value):
    """A header without the dynamic table, its name written out."""
    assert len(name) < 127 and len(value) < 127
    return b"\0" + bytes([len(name)]) + name.encode() + bytes([len(value)]) + value.encode()


class H2:
    """As much of HTTP/2 over cleartext, with prior knowledge, as these tests need."""

    def __init__(self, port, window=WINDOW):
        self.sock = socket.create_connection(("127.0.0.1", port), PATIENCE)
        # Window updates are tiny; Nagle would hold every second one back.
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.window = window
        self.next_id = 1
        self.streams = {}
        self.sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        self.send(SETTINGS, 0, 0, struct.pack("!HI", INITIAL_WINDOW_SIZE, window))

    def close(self):
        self.sock.close()

    def send(self, kind, flags, stream, payload=b""):
        head = struct.pack("!I", len(payload))[1:] + struct.pack("!BBI", kind, flags, stream)
        self.sock.sendall(head + payload)

    def request(self, path, headers=()):
        """A GET from a client that takes gzip. headers are pairs, with lower-case names."""
        stream, self.next_id = self.next_id, self.next_id + 2
        # :method GET and :scheme http are whole entries of the static table.
        block = b"\x82\x86" + literal(4, path) + literal(1, "test") + literal(16, "gzip")
        block += b"".join(field(name, value) for name, value in headers)
        self.streams[stream] = {"body": b"", "window": self.window, "done": False, "headers": b""}
        self.send(HEADERS, END_STREAM | END_HEADERS, stream, block)
        return stream

    def exactly(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise AssertionError("nginx closed the connection")
            data += part
        return data

    def next_data(self):
        """Reads frames up to the next DATA one: returns its stream and its data."""
        while True:
            head = self.exactly(9)
            size = int.from_bytes(head[:3], "big")
            kind, flags, stream = struct.unpack("!BBI", head[3:])
            payload = self.exactly(size)
            state = self.streams.get(stream)
            if kind == SETTINGS and not flags & ACK:
                self.send(SETTINGS, ACK, 0)
            elif kind == PING and not flags & ACK:
                self.send(PING, ACK, 0, payload)
            elif kind == GOAWAY or (kind == RST_STREAM and not state.get("reset")):
                raise AssertionError(f"frame {kind} on stream {stream}: {payload!r}")
            elif kind == HEADERS:
                if not flags & END_HEADERS:
                    raise AssertionError("response headers in more than one frame")
                state["headers"] = payload
            elif kind == DATA:
                if size:
                    # The connection's window is never the one under test.
                    self.send(WINDOW_UPDATE, 0, 0, struct.pack("!I", size))
                state["window"] -= size
                if state["window"] < 0:
                    raise AssertionError(f"stream {stream} got more than its window allows")
                state["body"] += payload
                state["done"] = bool(flags & END_STREAM)
                return stream, payload
            if state and flags & END_STREAM and kind == HEADERS:
                state["done"] = True

    def grant(self, stream, size):
        """Lets nginx send that much more on the stream."""
        if size and not self.streams[stream]["done"]:
            self.streams[stream]["window"] += size
            self.send(WINDOW_UPDATE, 0, stream, struct.pack("!I", size))

    def reset(self, stream):
        self.streams[stream]["reset"] = True
        self.send(RST_STREAM, 0, stream, struct.pack("!I", CANCEL))

    def finish(self, *streams):
        """Reads until these streams have ended, giving back what they use."""
        while not all(self.streams[stream]["done"] for stream in streams):
            stream, data = self.next_data()
            self.grant(stream, len(data))

    def body(self, stream):
        state = self.streams[stream]
        # :status 200 is entry 8 of the static table.
        if 0x88 not in state["headers"][:4]:
            raise AssertionError(f"not a 200: {state['headers'][:16]!r}")
        return gunzip(state["body"])


def setUpModule():
    global nginx, rate_log, upstream
    pages = {"noise.html": NOISE, "small.html": b"small page " * 100}
    root = web_root(pages, unittest.addModuleCleanup)
    (root / "few").mkdir()
    for path, body in STREAMS.items():
        (root / path[1:]).write_bytes(body)
    upstream = Upstream({"flushes": flushes}, unittest.addModuleCleanup)
    rate_log = root / "rate.log"
    nginx = Nginx(
        f"""
        http2 on;
        gzip on;
        gzip_min_length 0;
        location /limited/ {{
            alias {root}/;
            limit_rate $rate;
            access_log {rate_log} rate;
        }}
        location /few/ {{ gzip_buffers 4 1k; }}
        location /flushes {{ proxy_pass http://127.0.0.1:{upstream.port}; proxy_buffering off; }}
        """,
        root,
        unittest.addModuleCleanup,
        # 100m only without a ratio, after the header went out: in the body filter.
        # Both rates are too high to slow a test down.
        outer="""
        map "$gzip_ratio $bytes_sent" $rate { "~^ [1-9]" 100m; default 200m; }
        log_format rate "$rate";
        """,
    )


class Http2(unittest.TestCase):
    def connect(self, **options):
        client = H2(nginx.port, **options)
        self.addCleanup(client.close)
        return client

    def events(self, start):
        """Which compressors have been taken and given back since then, in order."""
        return re.findall(
            "compressor (created|reused|returned)", "\n".join(nginx.module_log(start))
        )

    def test_whole_response(self):
        client = self.connect()
        stream = client.request("/noise.html")
        client.finish(stream)
        self.assertTrue(client.body(stream) == NOISE)

    def test_headers_say_gzip(self):
        """curl reads the header block, which the small client above does not."""
        result = subprocess.run(
            ["curl", "-sS", "--http2-prior-knowledge", "-m", str(PATIENCE), "-D", "-"]
            + ["-H", "Accept-Encoding: gzip", f"http://127.0.0.1:{nginx.port}/small.html"],
            capture_output=True,
            check=True,
        )
        head, _, body = result.stdout.partition(b"\r\n\r\n")
        lines = head.lower().split(b"\r\n")
        self.assertEqual(lines[0].split()[:2], [b"http/2", b"200"])
        encodings = [line for line in lines if line.startswith(b"content-encoding:")]
        self.assertEqual(encodings, [b"content-encoding: gzip"])
        self.assertIn(b"vary: accept-encoding", lines)
        self.assertEqual(gunzip(body), b"small page " * 100)

    def test_limit_rate_reads_the_ratio_in_the_body_filter(self):
        """nginx asks for $gzip_ratio while the filter sends its first output.

        The log has the rate that nginx used, or finds it now if it used none, when
        the ratio is known.
        """
        client = self.connect()
        stream = client.request("/limited/noise.html")
        client.finish(stream)
        self.assertTrue(client.body(stream) == NOISE)
        wait_for(lambda: rate_log.read_text().endswith("\n"), "the log line", PATIENCE)
        self.assertEqual(rate_log.read_text(), "100m\n")

    def test_flushed_data_arrives_before_the_response_ends(self):
        client = self.connect()
        stream = client.request("/flushes")
        decoder = zlib.decompressobj(31)
        for number, piece in enumerate(flushes.pieces):
            plain = b""
            while len(plain) < len(piece):
                _, data = client.next_data()
                client.grant(stream, len(data))
                plain += decoder.decompress(data)
                self.assertFalse(client.streams[stream]["done"], f"ended at piece {number}")
            self.assertTrue(plain == piece, f"piece {number} differs")
            flushes.decoded.release()
        client.finish(stream)
        self.assertTrue(client.body(stream) == b"".join(flushes.pieces))

    def test_small_window(self):
        """The filter fills its buffers, waits for the window, and goes on."""
        start = len(nginx.module_log())
        client = self.connect(window=100)
        stream = client.request("/few/0.html")
        _, first = client.next_data()
        wait_for(lambda: len(nginx.output_buffers(start)) == 4, "all buffers in use", PATIENCE)
        self.assertNotIn("returned", self.events(start))
        client.grant(stream, len(first))
        client.finish(stream)
        self.assertTrue(client.body(stream) == STREAMS["/few/0.html"])

    def test_streams_stay_apart(self):
        start = len(nginx.module_log())
        client = self.connect(window=100)
        streams = {client.request(path): path for path in STREAMS}
        # Nothing has been given back to any stream, so all are in the middle.
        held = {}
        while len(held) < len(streams):
            stream, data = client.next_data()
            held[stream] = held.get(stream, 0) + len(data)
        wait_for(lambda: len(self.events(start)) >= len(streams), "all compressors", PATIENCE)
        self.assertNotIn("returned", self.events(start))
        for stream, size in held.items():
            client.grant(stream, size)
        client.finish(*streams)
        for stream, path in streams.items():
            self.assertTrue(client.body(stream) == STREAMS[path], path)

    def test_reset_stream_gives_the_compressor_back(self):
        start = len(nginx.module_log())
        client = self.connect(window=100)
        stream = client.request("/few/1.html")
        client.next_data()
        self.assertNotIn("returned", self.events(start))
        client.reset(stream)
        wait_for(lambda: "returned" in self.events(start), "the compressor", PATIENCE)
        # The connection goes on, with that compressor or another idle one.
        after = client.request("/few/2.html")
        client.finish(after)
        self.assertTrue(client.body(after) == STREAMS["/few/2.html"])
        self.assertEqual(self.events(start)[2], "reused")


if __name__ == "__main__":
    unittest.main()
