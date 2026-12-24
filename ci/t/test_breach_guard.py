"""gzip_breach_guard: a request with a cookie or a password that another site may have
caused gets the response uncompressed."""

import gzip
import re
import unittest
from pathlib import Path

from harness import GZIP, Nginx, Upstream, fetch, gunzip, web_root
from test_http2 import H2

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
README = Path(__file__).resolve().parents[2] / "README.md"

CREDENTIALS = {
    "cookie": [("Cookie", "session=1")],
    "authorization": [("Authorization", "Basic dTpw")],
    "neither": [],
}


def site(*values, name="Sec-Fetch-Site"):
    return [(name, value) for value in values]


# What the header can say, and whether that makes a request with credentials safe.
SITES = {
    "same-origin": (site("same-origin"), True),
    "none": (site("none"), True),
    "same-site": (site("same-site"), False),
    "cross-site": (site("cross-site"), False),
    "missing": ([], False),
    "unknown": (site("same-planet"), False),
    "repeated": (site("same-origin", "same-origin"), False),
    # Other ways to be unknown or repeated.
    "empty": (site(""), False),
    "upper-case": (site("Same-Origin"), False),
    "upper-case-none": (site("NONE"), False),
    "longer": (site("same-origin-x"), False),
    "shorter": (site("same-origi"), False),
    "quoted": (site('"same-origin"'), False),
    "list": (site("same-origin, none"), False),
    "two-safe-ones": (site("none", "same-origin"), False),
    "safe-one-first": (site("same-origin", "cross-site"), False),
    "safe-one-last": (site("cross-site", "same-origin"), False),
    "empty-one-last": (site("same-origin", ""), False),
    "repeated-in-other-case": (site("none") + site("none", name="sec-fetch-site"), False),
    # nginx keeps 20 headers in one piece of memory, and then takes another.
    "repeated-far-away": (
        site("same-origin") + [(f"X-{n}", "x") for n in range(45)] + site("cross-site"),
        False,
    ),
    "far-away": ([(f"X-{n}", "x") for n in range(45)] + site("same-origin"), True),
    "name-in-lower-case": (site("same-origin", name="sec-fetch-site"), True),
    "name-in-upper-case": (site("none", name="SEC-FETCH-SITE"), True),
    "other-names": (
        site("same-origin", name="Sec-Fetch-Site-X")
        + site("same-origin", name="X-Sec-Fetch-Site")
        + site("same-origin", name="Sec-Fetch-Mode"),
        False,
    ),
}


def page(request):
    request.reply(PAGE, {"ETag": '"v1"'})


def setUpModule():
    global module, plain, root
    root = web_root({"page.html": PAGE}, unittest.addModuleCleanup)
    upstream = Upstream({"page": page}, unittest.addModuleCleanup)
    alias = f"alias {root}/;"
    http = f"""
        gzip on;
        location /default/ {{ {alias} }}
        location /off/ {{ {alias} gzip_breach_guard off; }}
        location /on/ {{ {alias} gzip_breach_guard on; }}
        location /vary_on/ {{ {alias} gzip_breach_guard on; gzip_vary on; }}
        location /vary_off/ {{ {alias} gzip_breach_guard on; gzip_vary off; }}
        location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; gzip_breach_guard on; }}
        location /fixed/ {{
            {alias}
            gzip_breach_guard on;
            add_header Cache-Control no-transform;
        }}
        location /no_gzip/ {{ {alias} gzip off; }}
        location /no_gzip_on/ {{ {alias} gzip off; gzip_breach_guard on; }}
        location /up_no_gzip/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; gzip off; }}
    """
    module = Nginx(http, root, unittest.addModuleCleanup)
    plain = Nginx(
        re.sub(r"gzip_breach_guard \w+;", "", http), root, unittest.addModuleCleanup, module=False
    )


def get(path, headers=(), accept=GZIP, server=None, **options):
    pairs = [*accept.items(), *headers]
    return fetch((server or module).port, path, pairs, **options)


def split(response):
    """The header lines without Date and Vary, the Vary lines, and the rest."""
    head, _, rest = response.raw.partition(b"\r\n\r\n")
    lines = [line for line in head.split(b"\r\n") if not line.startswith(b"Date: ")]
    vary = [line for line in lines if line.lower().startswith(b"vary:")]
    return [line for line in lines if line not in vary], vary, rest


class Guard(unittest.TestCase):
    def compressed(self, response):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertEqual(split(response)[1], [b"Vary: Accept-Encoding"])
        self.assertEqual(gunzip(response.body), PAGE)

    def uncompressed(self, response, reference):
        """The answer is byte for byte that of a location with gzip off, and Vary: other
        clients get gzip from this URL."""
        self.assertEqual(response.status, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.headers["content-length"], str(len(PAGE)))
        self.assertRegex(response.headers["etag"], r'^"')
        self.assertEqual(response.body, PAGE)
        (lines, vary, rest), (off_lines, off_vary, off_rest) = split(response), split(reference)
        self.assertEqual((lines, rest), (off_lines, off_rest))
        self.assertEqual((vary, off_vary), ([b"Vary: Accept-Encoding"], []))

    def test_every_site(self):
        """gzip_vary does not matter, as with other responses of this module."""
        for path, off in (
            ("/on/page.html", "/no_gzip/page.html"),
            ("/vary_on/page.html", "/no_gzip/page.html"),
            ("/vary_off/page.html", "/no_gzip/page.html"),
            ("/up/page", "/up_no_gzip/page"),
        ):
            for site_name, (site_headers, safe) in SITES.items():
                for kind, credentials in CREDENTIALS.items():
                    with self.subTest(path=path, site=site_name, credentials=kind):
                        headers = credentials + site_headers
                        response = get(path, headers)
                        if safe or not credentials:
                            self.compressed(response)
                        else:
                            self.uncompressed(response, get(off, headers))

    def test_credentials(self):
        """Every way to send them counts, and other headers do not."""
        for name, headers, counts in (
            ("both", CREDENTIALS["cookie"] + CREDENTIALS["authorization"], True),
            ("two cookies", [("Cookie", "a=1"), ("Cookie", "b=2")], True),
            ("empty cookie", [("Cookie", "")], True),
            ("lower case", [("cookie", "a=1")], True),
            ("upper case", [("AUTHORIZATION", "Bearer x")], True),
            ("other names", [("Cookie2", "a=1"), ("X-Authorization", "Bearer x")], False),
        ):
            with self.subTest(name):
                headers = [*headers, *site("cross-site")]
                response = get("/on/page.html", headers)
                if counts:
                    self.uncompressed(response, get("/no_gzip/page.html", headers))
                else:
                    self.compressed(response)
                self.compressed(get("/on/page.html", [*headers[:-1], *site("same-origin")]))

    def test_off(self):
        """Off, the default, takes no notice of these headers."""
        for site_name, (site_headers, _) in SITES.items():
            for kind, credentials in CREDENTIALS.items():
                with self.subTest(site=site_name, credentials=kind):
                    default, off = (
                        get(f"/{location}/page.html", credentials + site_headers)
                        for location in ("default", "off")
                    )
                    self.compressed(default)
                    self.assertEqual(split(default), split(off))

    def test_nginx_would_compress_it(self):
        """Without this, the tests above could not tell that nginx's own gzip, which runs
        after the module, leaves the response alone."""
        for path in ("/on/page.html", "/up/page"):
            for kind in ("cookie", "authorization"):
                with self.subTest(path=path, credentials=kind):
                    headers = CREDENTIALS[kind] + site("cross-site")
                    response = get(path, headers, server=plain)
                    self.assertEqual(response.headers.get("content-encoding"), "gzip")

    def test_client_without_gzip(self):
        """It gets what it would get without credentials."""
        for path in ("/on/page.html", "/vary_off/page.html"):
            for kind, credentials in CREDENTIALS.items():
                with self.subTest(path=path, credentials=kind):
                    headers = credentials + site("cross-site")
                    reference = get("/no_gzip/page.html", headers, accept={})
                    self.uncompressed(get(path, headers, accept={}), reference)

    def test_no_vary_where_nobody_gets_gzip(self):
        headers = CREDENTIALS["cookie"] + site("cross-site")
        for path in ("/fixed/page.html", "/no_gzip_on/page.html"):
            with self.subTest(path):
                response = get(path, headers)
                self.assertNotIn("content-encoding", response.headers)
                self.assertNotIn("vary", response.headers)
                self.assertEqual(response.body, PAGE)


def readme_example(number):
    """An nginx block of the README's part on secrets, word for word."""
    text = README.read_text(encoding="utf-8")
    part = text.partition("### Secrets in compressed pages\n")[2].partition("\n## ")[0]
    return re.findall(r"^```nginx\n(.*?)^```$", part, re.MULTILINE | re.DOTALL)[number]


def h2_compressed(test, port, headers):
    """Whether an HTTP/2 client that sends these headers gets the page compressed."""
    client = H2(port)
    test.addCleanup(client.close)
    stream = client.request("/page.html", headers)
    client.finish(stream)
    if client.streams[stream]["body"] == PAGE:
        return False
    test.assertEqual(client.body(stream), PAGE)
    return True


class ReadmeDirective(unittest.TestCase):
    """The README's example of the directive, and what it says is not covered."""

    def test_example(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        (root / "account").mkdir()
        (root / "account/page.html").write_bytes(PAGE)
        nginx = Nginx(readme_example(0), root, self.addCleanup, outer="gzip on;")
        for path, site_name, expected in (
            ("/account/page.html", "cross-site", False),
            ("/account/page.html", "same-origin", True),
            ("/page.html", "cross-site", True),
        ):
            with self.subTest(path=path, site=site_name):
                headers = CREDENTIALS["cookie"] + site(site_name)
                response = get(path, headers, server=nginx)
                self.assertEqual(response.headers.get("content-encoding") == "gzip", expected)

    def test_not_covered(self):
        """gzip_static and an upstream that sends gzip itself."""
        packed = gzip.compress(PAGE)

        def ready(request):
            request.reply(packed, {"Content-Encoding": "gzip"})

        root = web_root({"page.html": PAGE, "page.html.gz": packed}, self.addCleanup)
        upstream = Upstream({"page": ready}, self.addCleanup)
        nginx = Nginx(
            f"""
            gzip on;
            gzip_breach_guard on;
            location /page.html {{ gzip_static on; }}
            location /page {{ proxy_pass http://127.0.0.1:{upstream.port}; }}
            """,
            root,
            self.addCleanup,
        )
        headers = CREDENTIALS["cookie"] + site("cross-site")
        for path in ("/page.html", "/page"):
            with self.subTest(path):
                response = get(path, headers, server=nginx)
                self.assertEqual(response.headers.get("content-encoding"), "gzip")
                self.assertEqual(response.body, packed)


class ReadmeMap(unittest.TestCase):
    """The README's way with configuration alone."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": PAGE}, cls.addClassCleanup)

        def own(request):
            request.reply(PAGE, {"Cache-Control": "max-age=600"})

        upstream = Upstream({"own": own}, cls.addClassCleanup)
        cls.nginx = Nginx(
            f"""
            http2 on;
            location /own {{ proxy_pass http://127.0.0.1:{upstream.port}; }}
            location /replaced/ {{ alias {root}/; add_header X-Other 1; }}
            location /to_replaced/ {{ try_files /missing /replaced/page.html; }}
            location /from_replaced/ {{ add_header X-Other 1; try_files /missing /page.html; }}
            """,
            root,
            cls.addClassCleanup,
            outer="gzip on;\n" + readme_example(1),
        )

    def answer(self, headers, path="/page.html", status=200):
        """The response, and whether it is compressed."""
        response = get(path, headers, server=self.nginx)
        self.assertEqual(response.status, status)
        return response, response.headers.get("content-encoding") == "gzip"

    def cache_control(self, response):
        head = response.raw.partition(b"\r\n\r\n")[0]
        return re.findall(rb"(?im)^cache-control: ([^\r]*)", head)

    def check(self, headers, refused):
        response, compressed = self.answer(headers)
        self.assertEqual(compressed, not refused)
        self.assertEqual(self.cache_control(response), [b"no-transform"] if refused else [])
        # Unlike with the directive, a refused response has no Vary.
        self.assertEqual("vary" in response.headers, not refused)

    def test_every_site(self):
        """The same answers as the directive's."""
        for site_name, (site_headers, safe) in SITES.items():
            for kind, credentials in CREDENTIALS.items():
                with self.subTest(site=site_name, credentials=kind):
                    self.check(credentials + site_headers, bool(credentials) and not safe)

    def test_cookie_values(self):
        """A "|" in a cookie does not end it. An empty Cookie header counts as none."""
        for value, refused in (("a=|", True), ("|", True), ("a=1|b", True), ("", False)):
            with self.subTest(value=value):
                self.check([("Cookie", value), *site("cross-site")], refused)

    def test_other_responses(self):
        headers = CREDENTIALS["cookie"] + site("cross-site")
        for path, status, lines in (
            ("/own", 200, [b"max-age=600", b"no-transform"]),
            ("/missing", 404, [b"no-transform"]),
        ):
            with self.subTest(path):
                response, compressed = self.answer(headers, path, status)
                self.assertFalse(compressed)
                self.assertEqual(self.cache_control(response), lines)
        # The location that sends the response counts, not the one of the URL.
        for path, refused in (
            ("/replaced/page.html", False),
            ("/to_replaced/x", False),
            ("/from_replaced/x", True),
        ):
            with self.subTest(path):
                response, compressed = self.answer(headers, path)
                self.assertEqual(compressed, not refused)
                lines = [b"no-transform"] if refused else []
                self.assertEqual(self.cache_control(response), lines)

    def test_http2(self):
        cookies = [("cookie", "a=1"), ("cookie", "b=2")]
        same = ("sec-fetch-site", "same-origin")
        for headers, expected in (
            ([*cookies, ("sec-fetch-site", "cross-site")], False),
            ([*cookies, same], True),
            ([*cookies, same, same], False),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(h2_compressed(self, self.nginx.port, headers), expected)


class Head(unittest.TestCase):
    def test_head_has_the_headers_of_get(self):
        for path in ("/on/page.html", "/vary_off/page.html"):
            for site_name in ("same-origin", "cross-site"):
                with self.subTest(path=path, site=site_name):
                    headers = CREDENTIALS["cookie"] + site(site_name)
                    answer, head = (
                        get(path, headers),
                        get(path, headers, method="HEAD"),
                    )
                    self.assertEqual(head.wire, b"")
                    safe = site_name == "same-origin"
                    self.assertEqual(head.headers.get("content-encoding") == "gzip", safe)
                    self.assertEqual("content-length" in head.headers, not safe)
                    # nginx sends no Transfer-Encoding with HEAD.
                    for response in (answer, head):
                        response.headers.pop("transfer-encoding", None)
                        response.headers.pop("date")
                    self.assertEqual(head.headers, answer.headers)


class Ranges(unittest.TestCase):
    """A refused response is not changed, so it keeps its byte ranges."""

    def partial(self, headers):
        response = get("/on/page.html", headers)
        self.assertEqual(response.status, 206)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.headers["content-range"], f"bytes 5-14/{len(PAGE)}")
        self.assertEqual(response.body, PAGE[5:15])
        self.assertEqual(split(response)[1], [b"Vary: Accept-Encoding"])

    def test_range_with_cookie(self):
        headers = CREDENTIALS["cookie"] + site("cross-site") + [("Range", "bytes=5-14")]
        self.partial(headers)
        etag = get("/on/page.html", headers[:-1]).headers["etag"]
        self.partial([*headers, ("If-Range", etag)])
        whole = get("/on/page.html", [*headers, ("If-Range", '"other"')])
        self.assertEqual((whole.status, whole.body), (200, PAGE))
        self.assertNotIn("content-encoding", whole.headers)


class Ssi(unittest.TestCase):
    """The location of the main request decides, also for what it includes."""

    @classmethod
    def setUpClass(cls):
        include = b'<!--#include virtual="/%s/page.html"-->'
        root = web_root(
            {
                "page.html": PAGE,
                "with_guarded.html": include % b"part_on",
                "with_open.html": include % b"part_off",
            },
            cls.addClassCleanup,
        )
        alias = f"alias {root}/;"
        cls.nginx = Nginx(
            f"""
            gzip on;
            location /main_on/ {{ {alias} ssi on; gzip_breach_guard on; }}
            location /main_off/ {{ {alias} ssi on; }}
            location /part_on/ {{ {alias} gzip_breach_guard on; }}
            location /part_off/ {{ {alias} gzip_breach_guard off; }}
            """,
            root,
            cls.addClassCleanup,
        )

    def test_included_part(self):
        headers = CREDENTIALS["cookie"] + site("cross-site")
        for path, guarded in (
            ("/main_on/with_open.html", True),
            ("/main_off/with_guarded.html", False),
        ):
            with self.subTest(path):
                response = get(path, headers, server=self.nginx)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get("content-encoding") == "gzip", not guarded)
                self.assertEqual(response.headers["vary"], "Accept-Encoding")
                body = response.body if guarded else gunzip(response.body)
                self.assertEqual(body, PAGE)


class Http2(unittest.TestCase):
    """HTTP/2 lets a client send each cookie in a field of its own."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": PAGE}, cls.addClassCleanup)
        cls.nginx = Nginx("http2 on; gzip on; gzip_breach_guard on;", root, cls.addClassCleanup)

    def test_headers(self):
        cookies = [("cookie", "a=1"), ("cookie", "b=2")]
        same = ("sec-fetch-site", "same-origin")
        cross = ("sec-fetch-site", "cross-site")
        for name, headers, expected in (
            ("split cookies, cross-site", [*cookies, cross], False),
            ("split cookies, no site", cookies, False),
            ("split cookies, same-origin", [*cookies, same], True),
            ("authorization", [("authorization", "Basic dTpw"), cross], False),
            ("site twice", [*cookies, same, same], False),
            ("safe one first", [*cookies, same, cross], False),
            ("safe one last", [*cookies, cross, same], False),
            ("site twice, no credentials", [same, cross], True),
        ):
            with self.subTest(name):
                self.assertEqual(h2_compressed(self, self.nginx.port, headers), expected)


class ProxyCache(unittest.TestCase):
    """The cache holds the plain body, so who filled it does not matter."""

    @classmethod
    def setUpClass(cls):
        cls.asked = []

        def cached(request):
            cls.asked.append(request.path)
            request.reply(PAGE, {"ETag": '"v1"', "Cache-Control": "max-age=600"})

        root = web_root({}, cls.addClassCleanup)
        upstream = Upstream({"page": cached}, cls.addClassCleanup)
        cls.nginx = Nginx(
            f"""
            gzip on;
            location / {{
                gzip_breach_guard on;
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                add_header X-Cache $upstream_cache_status;
            }}
            """,
            root,
            cls.addClassCleanup,
            outer=f"proxy_cache_path {root}/cache keys_zone=pages:1m;",
        )

    def run_order(self, path, first_guarded):
        """A miss, then hits for both kinds of client, in turn."""
        before = len(self.asked)
        order = (first_guarded, not first_guarded, first_guarded, not first_guarded)
        for number, guarded in enumerate(order):
            with self.subTest(number=number, guarded=guarded):
                headers = CREDENTIALS["cookie"] + site("cross-site") if guarded else []
                response = get(path, headers, server=self.nginx)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["x-cache"], "HIT" if number else "MISS")
                self.assertEqual(response.headers["vary"], "Accept-Encoding")
                self.assertEqual(response.headers.get("content-encoding") == "gzip", not guarded)
                body = response.body if guarded else gunzip(response.body)
                self.assertEqual(body, PAGE)
        self.assertEqual(self.asked[before:], [path])

    def test_unguarded_client_first(self):
        self.run_order("/page/unguarded-first", False)

    def test_guarded_client_first(self):
        self.run_order("/page/guarded-first", True)


class OtherLocation(unittest.TestCase):
    """As the README says, the location that sends the response decides."""

    def test_try_files_and_regex(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        (root / "account").mkdir()
        (root / "account/page.html").write_bytes(PAGE)
        (root / "account/page.php").write_bytes(PAGE)
        headers = CREDENTIALS["cookie"] + site("cross-site")
        on = "gzip_breach_guard on;"
        for server, location, expected in (("", on, True), (on, "", False)):
            nginx = Nginx(
                f"""
                {server}
                location /account/ {{ {location} }}
                location /front/ {{ {location} try_files /missing /page.html; }}
                location = /page.html {{ }}
                location ~ \\.php$ {{ default_type text/html; }}
                """,
                root,
                self.addCleanup,
                outer="gzip on;",
            )
            for path, compressed in (
                ("/account/page.html", False),
                ("/front/x", expected),
                ("/account/page.php", expected),
            ):
                with self.subTest(server=server, path=path):
                    response = get(path, headers, server=nginx)
                    self.assertEqual(response.status, 200)
                    encoding = response.headers.get("content-encoding")
                    self.assertEqual(encoding == "gzip", compressed)
                    body = gunzip(response.body) if compressed else response.body
                    self.assertEqual(body, PAGE)


class Places(unittest.TestCase):
    def guarded(self, nginx, path):
        """Whether the guard is on there."""
        headers = CREDENTIALS["cookie"] + site("cross-site")
        response = get(path, headers, server=nginx)
        self.assertEqual(response.status, 200)
        self.compressed_without_cookie(nginx, path)
        return "content-encoding" not in response.headers

    def compressed_without_cookie(self, nginx, path):
        response = get(path, site("cross-site"), server=nginx)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")

    def check(self, outer, server, expected):
        locations = f"""
            location /inherit/ {{ alias {root}/; }}
            location /on/ {{ alias {root}/; gzip_breach_guard on; }}
            location /off/ {{ alias {root}/; gzip_breach_guard off; }}
            location /if_on/ {{ alias {root}/; if ($arg_x) {{ gzip_breach_guard on; }} }}
            location /if_off/ {{ alias {root}/; if ($arg_x) {{ gzip_breach_guard off; }} }}
        """
        nginx = Nginx(server + locations, root, self.addCleanup, outer=f"gzip on; {outer}")
        for path, guarded in (
            ("/inherit/page.html", expected),
            ("/on/page.html", True),
            ("/off/page.html", False),
            ("/if_on/page.html", expected),
            ("/if_on/page.html?x=1", True),
            ("/if_off/page.html", expected),
            ("/if_off/page.html?x=1", False),
        ):
            with self.subTest(outer=outer, server=server, path=path):
                self.assertEqual(self.guarded(nginx, path), guarded)

    def test_places(self):
        on, off = "gzip_breach_guard on;", "gzip_breach_guard off;"
        self.check("", "", False)
        self.check(on, "", True)
        self.check(off, "", False)
        self.check("", on, True)
        self.check(on, off, False)
        self.check(off, on, True)

    def test_three_levels(self):
        """http or server, a location and one in it, each with an "if" of its own."""
        on, off = "gzip_breach_guard on;", "gzip_breach_guard off;"
        for http, outer_location, inner, in_if, expected in (
            (on, "", "", "", (True, True, True)),
            ("", on, "", "", (True, True, True)),
            (on, off, "", "", (False, False, False)),
            (off, on, off, "", (True, False, False)),
            (on, off, on, off, (False, True, False)),
            (off, "", "", on, (False, False, True)),
            ("", on, "", off, (True, True, False)),
        ):
            nginx = Nginx(
                f"""
                location /a/ {{
                    alias {root}/;
                    {outer_location}
                    location /a/b/ {{
                        alias {root}/;
                        {inner}
                        if ($arg_x) {{ {in_if} }}
                    }}
                }}
                """,
                root,
                self.addCleanup,
                outer=f"gzip on; {http}",
            )
            paths = ("/a/page.html", "/a/b/page.html", "/a/b/page.html?x=1")
            for path, guarded in zip(paths, expected, strict=True):
                with self.subTest(levels=(http, outer_location, inner, in_if), path=path):
                    self.assertEqual(self.guarded(nginx, path), guarded)


if __name__ == "__main__":
    unittest.main()
