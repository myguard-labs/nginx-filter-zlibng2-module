"""Next to stock gzip, the text filters, zstd and brotli, gunzip and the log."""

import gzip
import os
import re
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path

import harness
from harness import GZIP, Nginx, Upstream, fetch, gunzip, wait_for, web_root
from test_breach_guard import readme_example

BOTH = {"Accept-Encoding": "gzip, zstd"}
# Built by ci/tools/build-filter.sh zstd.
ZSTD_SO = os.environ.get("ZSTD_SO") or str(
    Path(__file__).resolve().parents[2] / ".build/zstd/ngx_http_zstd_filter_module.so"
)
LINES = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
SSI = b'<!--# echo var="arg_word" -->\n<!--# include virtual="/part.html" -->\n' + LINES
PART = b"<b>included</b>\n"
# Built by ci/tools/build-filter.sh brotli.
BROTLI_SO = os.environ.get("BROTLI_SO") or str(
    Path(__file__).resolve().parents[2] / ".build/brotli/ngx_http_brotli_filter_module.so"
)
MANY = 1 << 20


def encoded(request):
    request.reply(gzip.compress(LINES), {"Content-Encoding": "gzip"})


def encoded_other(request):
    """Like `encoded`, with a type that is not in gzip_types."""
    headers = {"Content-Encoding": "gzip", "Content-Type": "application/octet-stream"}
    request.reply(gzip.compress(LINES), headers)


def accel(request):
    request.reply(b"", {"X-Accel-Redirect": "/page.html"})


def unzstd(data):
    return subprocess.run(["zstd", "-dcq"], input=data, capture_output=True, check=True).stdout


def unbrotli(data):
    return subprocess.run(["brotli", "-dc"], input=data, capture_output=True, check=True).stdout


@contextmanager
def load_order(*modules):
    """The harness writes one load_module line; this makes it write several."""
    previous = harness.MODULE_SO
    harness.MODULE_SO = "; load_module ".join(modules)
    try:
        yield
    finally:
        harness.MODULE_SO = previous


class Case(unittest.TestCase):
    def once(self, response, encoding, status=200):
        """Exactly one Content-Encoding header, with this value."""
        self.assertEqual(response.status, status)
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        self.assertEqual(head.count(b"\r\ncontent-encoding:"), 1, head)
        self.assertEqual(response.headers["content-encoding"], encoding)

    def plain(self, response, body, varies):
        """Not compressed, with one `Vary: Accept-Encoding` header or none."""
        self.assertEqual(response.status, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, body)
        # response.headers keeps only the last one.
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        lines = re.findall(rb"\r\nvary: *([^\r]*)", head)
        self.assertEqual(lines, [b"accept-encoding"] if varies else [], head)


class StockGzip(Case):
    """The same configuration with and without the module."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        http = f"gzip on; location /off/ {{ alias {root}/; gzip off; }}"
        cls.module = Nginx(http, root, cls.addClassCleanup)
        cls.plain = Nginx(http, root, cls.addClassCleanup, module=False)

    def test_compressed_exactly_once_by_this_module(self):
        response = fetch(self.module.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)
        self.assertIn("compressor created, level 2", self.module.module_log())

    def test_without_the_module_nginx_compresses(self):
        response = fetch(self.plain.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)
        self.assertNotEqual(response.body, fetch(self.module.port, "/page.html", GZIP).body)

    def test_off(self):
        response = fetch(self.module.port, "/off/page.html", GZIP)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, LINES)


class GzipStatic(Case):
    @classmethod
    def setUpClass(cls):
        packed = gzip.compress(PART)
        root = web_root(
            {
                "page.html": LINES,
                "packed.html": LINES,
                "packed.html.gz": packed,
                # Not a type of gzip_types.
                "packed.bin": LINES,
                "packed.bin.gz": packed,
            },
            cls.addClassCleanup,
        )
        cls.packed = packed
        http = f"""
            gzip on;
            location / {{ gzip_static on; }}
            location = /proxied.html {{ gzip_static on; gzip_proxied no_etag; alias {root}/page.html; }}
            location /off/ {{ gzip off; gzip_static on; alias {root}/; }}
        """
        cls.module = Nginx(http, root, cls.addClassCleanup)

    def test_packed_file_is_served_as_it_is(self):
        response = fetch(self.module.port, "/packed.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(response.body, self.packed)

    def test_client_without_gzip_is_told_that_it_depends(self):
        """gzip_static looks for the .gz file for this client too, for any type."""
        for name in ("packed.html", "packed.bin"):
            with self.subTest(name):
                self.plain(fetch(self.module.port, f"/{name}"), LINES, varies=True)

    def test_no_vary_without_gzip(self):
        for name in ("packed.html", "packed.bin"):
            with self.subTest(name):
                self.plain(fetch(self.module.port, f"/off/{name}"), LINES, varies=False)

    def test_without_packed_file_compressed_once(self):
        response = fetch(self.module.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)

    def test_keeps_the_decision_gzip_static_made(self):
        """gzip_static decides before there is an ETag; like stock gzip, do not ask again."""
        response = fetch(self.module.port, "/proxied.html", {**GZIP, "Via": "1.1 proxy"})
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)


class Redirects(Case):
    """The request starts over in another location, and is compressed there."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        upstream = Upstream({"accel": accel}, cls.addClassCleanup)
        http = f"""
            gzip on;
            error_page 404 /page.html;
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
        """
        cls.module = Nginx(http, root, cls.addClassCleanup)

    def compressed_once(self, path, status):
        start = len(self.module.module_log())
        response = fetch(self.module.port, path, GZIP)
        self.once(response, "gzip", status)
        self.assertEqual(gunzip(response.body), LINES)
        log = "\n".join(self.module.module_log(start))
        self.assertEqual(len(re.findall("compressor (?:created|reused)", log)), 1, log)

    def test_error_page(self):
        self.compressed_once("/missing", 404)

    def test_accel_redirect(self):
        self.compressed_once("/up/accel", 200)


class TextFilters(Case):
    """These rewrite the body, so they must get it before it is compressed."""

    @classmethod
    def setUpClass(cls):
        root = web_root(
            {
                "ssi.html": SSI,
                "part.html": PART,
                "sub.html": b"<i>NEEDLE</i>\n" + LINES + b"<i>NEEDLE</i>\n",
                "koi8.html": b"\xc1\xc2\n" * 4000,
            },
            cls.addClassCleanup,
        )
        http = """
            gzip on;
            location = /ssi.html { ssi on; }
            location = /sub.html { sub_filter NEEDLE thread; sub_filter_once off; }
            location = /koi8.html { source_charset koi8-r; charset utf-8; }
        """
        # charset_map belongs in the http block, outside the server block.
        table = "charset_map koi8-r utf-8 { C1 D0B0; C2 D0B1; }"
        cls.module = Nginx(http, root, cls.addClassCleanup, outer=table)

    def check(self, path, expected):
        response = fetch(self.module.port, path, GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), expected)

    def test_ssi(self):
        self.check("/ssi.html?word=hello", b"hello\n" + PART + b"\n" + LINES)

    def test_sub_filter(self):
        self.check("/sub.html", b"<i>thread</i>\n" + LINES + b"<i>thread</i>\n")

    def test_charset(self):
        self.check("/koi8.html", "\u0430\u0431\n".encode() * 4000)


class Zstd(Case):
    """zstd wins for a client that takes both, whichever module loads first."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        http = f"""
            zstd on;
            location /alone/ {{ alias {root}/; zstd off; }}
        """
        ours = harness.MODULE_SO
        cls.servers = {}
        for name, modules in (("zstd first", (ZSTD_SO, ours)), ("zstd last", (ours, ZSTD_SO))):
            with load_order(*modules):
                cls.servers[name] = Nginx(
                    http, root, cls.addClassCleanup, outer="gzip on; gzip_comp_level 3;"
                )

    def test_order_both_accepted(self):
        for name, server in self.servers.items():
            with self.subTest(name):
                response = fetch(server.port, "/page.html", BOTH)
                self.once(response, "zstd")
                self.assertEqual(unzstd(response.body), LINES)

    def test_order_gzip_only(self):
        for name, server in self.servers.items():
            with self.subTest(name):
                response = fetch(server.port, "/page.html", GZIP)
                self.once(response, "gzip")
                self.assertEqual(gunzip(response.body), LINES)
                alone = fetch(server.port, "/alone/page.html", GZIP)
                self.assertEqual(response.body, alone.body)
                self.assertIn("compressor created, level 3", server.module_log())


class Brotli(Case):
    """brotli wins for a client that takes both, whichever module loads first."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        ours = harness.MODULE_SO
        orders = (("brotli first", (BROTLI_SO, ours)), ("brotli last", (ours, BROTLI_SO)))
        cls.servers = {}
        for name, modules in orders:
            with load_order(*modules):
                cls.servers[name] = Nginx("brotli on;", root, cls.addClassCleanup, outer="gzip on;")

    def test_compressed_once_by_the_client_s_choice(self):
        for name, server in self.servers.items():
            for accepted, encoding, unpack in (
                ("br", "br", unbrotli),
                ("gzip", "gzip", gunzip),
                ("br, gzip", "br", unbrotli),
                ("gzip, br", "br", unbrotli),
            ):
                with self.subTest(name, accepted=accepted):
                    response = fetch(server.port, "/page.html", {"Accept-Encoding": accepted})
                    self.once(response, encoding)
                    self.assertTrue(unpack(response.body) == LINES)


class Ratio(Case):
    """$gzip_ratio in the access log: plain size by compressed size, or "-"."""

    @classmethod
    def setUpClass(cls):
        root = web_root(
            {"page.html": LINES, "zero.html": bytes(MANY), "short.html": PART}, cls.addClassCleanup
        )
        cls.log = root / "ratio.log"
        http = f"gzip on; gzip_min_length 0; access_log {cls.log} ratio;"
        table = "log_format ratio '$args $gzip_ratio';"
        cls.servers = {
            "module": Nginx(http, root, cls.addClassCleanup, outer=table),
            # Shows that the test expects what nginx itself writes.
            "nginx": Nginx(http, root, cls.addClassCleanup, outer=table, module=False),
        }

    def test_ratio(self):
        for name, server in self.servers.items():
            for number, (path, headers, method) in enumerate(
                (
                    ("page.html", GZIP, "GET"),
                    ("zero.html", GZIP, "GET"),
                    ("short.html", GZIP, "GET"),
                    ("page.html", {}, "GET"),
                    ("page.html", GZIP, "HEAD"),
                )
            ):
                with self.subTest(server=name, path=path, headers=headers, method=method):
                    mark = f"{name}{number}"
                    response = fetch(server.port, f"/{path}?{mark}", headers, method=method)
                    expected = "-"
                    if headers and method == "GET":
                        plain, packed = len(gunzip(response.body)), len(response.body)
                        hundredths = (1000 * plain // packed + 5) // 10
                        expected = f"{hundredths // 100}.{hundredths % 100:02}"
                    wait_for(lambda m=mark: f"{m} " in self.log.read_text(), "the log line")
                    self.assertIn(f"{mark} {expected}\n", self.log.read_text())


class GunzipAndLog(Case):
    @classmethod
    def setUpClass(cls):
        cls.root = web_root({"page.html": LINES}, cls.addClassCleanup)
        upstream = Upstream({"encoded": encoded, "other": encoded_other}, cls.addClassCleanup)
        http = f"""
            gzip on;
            access_log {cls.root}/access.gz combined gzip flush=50ms;
            location /up/ {{ gunzip on; proxy_pass http://127.0.0.1:{upstream.port}/; }}
        """
        cls.module = Nginx(http, cls.root, cls.addClassCleanup)

    def test_gunzip_for_a_client_without_gzip(self):
        for path in ("/up/encoded", "/up/other"):
            with self.subTest(path):
                self.plain(fetch(self.module.port, path), LINES, varies=True)

    def test_gzipped_access_log(self):
        response = fetch(self.module.port, "/page.html?logged", GZIP)
        self.assertEqual(gunzip(response.body), LINES)
        log = self.root / "access.gz"
        line = b'"GET /page.html?logged HTTP/1.1" 200 '

        def logged():
            try:
                with gzip.open(log) as members:
                    return line in members.read(harness.MAX_RESPONSE)
            except (OSError, EOFError):
                return False

        wait_for(logged, "the request in the gzipped access log")


class BreachGuard(Case):
    """The README's two ways against BREACH, next to zstd and brotli."""

    def test_filters(self):
        root = web_root({"page.html": LINES}, self.addCleanup)
        headers = {"Cookie": "a=1", "Sec-Fetch-Site": "cross-site"}
        for way, server, outer, zstd in (
            ("directive", "gzip_breach_guard on;", "", "zstd"),
            ("map", "", readme_example(1), None),
        ):
            with load_order(ZSTD_SO, BROTLI_SO, harness.MODULE_SO):
                nginx = Nginx(
                    "zstd on; brotli on; " + server,
                    root,
                    self.addCleanup,
                    outer="gzip on;\n" + outer,
                )
            for accept, expected in (("gzip, zstd", zstd), ("gzip, br", "br")):
                with self.subTest(way=way, accept=accept):
                    response = fetch(
                        nginx.port, "/page.html", {**headers, "Accept-Encoding": accept}
                    )
                    if expected:
                        self.once(response, expected)
                    else:
                        # The zstd filter sends Vary itself.
                        self.plain(response, LINES, varies=True)


if __name__ == "__main__":
    unittest.main()
