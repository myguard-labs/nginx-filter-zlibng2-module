"""gzip_breach_guard: a request with a cookie or a password that another site may have
caused gets the response uncompressed."""

import re
import unittest

from harness import GZIP, Nginx, Upstream, fetch, gunzip, web_root

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))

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


if __name__ == "__main__":
    unittest.main()
