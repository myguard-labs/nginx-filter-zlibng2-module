# nginx-filter-zlibng2-module

This module makes gzip in nginx faster. Pages of 16 KiB and up take about a quarter less CPU time.
In our tests, text over 1 KiB also came out 3 to 7% smaller.

nginx compresses with zlib. This module compresses with [zlib-ng](https://github.com/zlib-ng/zlib-ng),
a newer and faster fork of it. You do not patch nginx. You load one file, and the `gzip` settings you
have keep working. Remove it and you have plain nginx again.

It also fixes some things that nginx's own gzip gets wrong. nginx compresses a page and leaves the old
checksum in the header. Unless you set `gzip_vary on`, it does not tell caches that the page depends on the
client. This module gets both right.

[![CI](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci.yml)
[![Lint](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/lint.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/lint.yml)
[![Build&Test](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/build-test.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/build-test.yml)
[![Security Scanners](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/security-scanners.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/security-scanners.yml)
[![Fuzzing](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/fuzzing.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/fuzzing.yml)
[![Valgrind](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/valgrind.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/valgrind.yml)
[![CodeQL](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/codeql.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/codeql.yml)
[![ASan](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/asan.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/asan.yml)
[![CI Deep](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci-deep.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/ci-deep.yml)
[![Bump versions](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/bump.yml/badge.svg)](https://github.com/myguard-labs/nginx-filter-zlibng2-module/actions/workflows/bump.yml)

It is a dynamic module for nginx and [Angie](https://angie.software/), written in Rust with a little C.

**It is young.** Try it on a test server before you put it on a busy site.

- [How it compares](#how-it-compares)
- [Install](#install)
- [Configure](#configure)
- [What gets compressed](#what-gets-compressed)
- [Memory](#memory)
- [Performance](#performance)

## How it compares

There are two ways to get zlib-ng into nginx. One is this module. The other is the
[patch from the zlib-ng project](https://github.com/zlib-ng/patches/tree/master/nginx). The patch links
nginx itself to zlib-ng and leaves the rest of its gzip code alone.

These are the differences. Plain nginx wins a few of them.

| | nginx | nginx with the patch | nginx with this module |
| --- | --- | --- | --- |
| **Getting it** | | | |
| Installation | nothing to do, gzip is built in | build zlib-ng, then patch and build nginx | build one module and load it |
| Library for gzip responses | zlib | zlib-ng | zlib-ng |
| Library for `gunzip` and compressed logs | zlib | zlib-ng | zlib, or [zlib-ng if you link nginx to it](#gunzip-and-compressed-logs) |
| **Speed and size** | | | |
| CPU time, 16 KiB and up | the baseline | not measured | about a quarter less |
| Level 1, the default, runs as | zlib's level 1 | zlib-ng's level 1 | zlib-ng's level 2, or its level 1 up to 1 KiB |
| Default output, text over 1 KiB | the baseline | 20 to 33% larger | 3 to 7% smaller |
| Default output, text of 512 bytes to 1 KiB | the baseline | about 30% larger | about 30% larger; `gzip_comp_level 2` avoids it |
| **Memory** | | | |
| Compressor | a new one for each response | a new one for each response | an idle one is used again |
| Memory per compressor | about 264 KiB, less for a short response of known length | about 422 KiB | about 340 KiB |
| Idle compressors per worker | none | none | up to 16, about 5.4 MiB; fewer after a peak |
| Stream that has no data yet, with `proxy_buffering off` | already holds a compressor | already holds a compressor | holds none until the first data |
| Out of memory | the request ends | the request ends | the request ends, very rarely the worker |
| **Correct responses** | | | |
| `Cache-Control: no-transform` | compressed anyway | compressed anyway | left alone |
| `Content-Digest`, `Repr-Digest`, `Digest`, `Content-MD5` | compressed, so the checksum is wrong | compressed, so the checksum is wrong | left alone, so the checksum stays right |
| `Vary: Accept-Encoding`, also for `gunzip` and `gzip_static` | only with `gzip_vary on` | only with `gzip_vary on` | without `gzip_vary`, where `gzip` is on |
| `gzip_static on` looks for the `.gz` file for a client without gzip | only with `gzip_vary on` | only with `gzip_vary on` | always where `gzip` is on |
| **Directives** | | | |
| `gzip_no_buffer on` | damages larger responses | damages larger responses | works |
| `gzip_window` | works | works, but saves no memory | works |
| `gzip_buffers` | exactly as set | exactly as set | at least 1k each; the first can be smaller |
| `gzip_vary off` | works | works | ignored where `gzip` is on |
| `gzip_hash` | works | no effect at level 1 | ignored |
| `postpone_gzipping` | works | works | ignored |

Every other `gzip` directive does the same in all three. We read the source and we ran the tests, with
nginx 1.31.11 and with the patch for nginx 1.30.0. The sizes come from ten text files of 512 bytes to
256 KiB. Your files may do better or worse.

## Install

You need:

- nginx 1.26.3 or later, or Angie, built with its normal gzip module. We test on amd64. We do not test
  on arm64.
- Rust 1.85 or later.
- A C compiler, `make`, `cmake`, `clang` with libclang, and the PCRE2 and zlib headers. On Debian or
  Ubuntu:

  ```sh
  apt-get install build-essential cmake clang libclang-dev libpcre2-dev zlib1g-dev
  ```

A module fits only the nginx version it was built for. Get the source of the version you run. Then look
at what `nginx -V` prints. If `--with-compat` is there, that one option is enough. If it is not, configure
with the same options as your nginx.

```sh
# In the nginx source directory
./configure --with-compat
make

# In the directory of this module
NGINX_BUILD_DIR=/path/to/nginx-source/objs cargo build --locked --release
```

The module is `target/release/libngx_http_zlibng_filter_module.so`. Copy it to your server. Load it at the
top of `nginx.conf`:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
```

If the module does not fit, nginx will not start. If nginx's gzip has changed in a way the module does not
understand, nginx will not start either, and the error names the directive.

To update the module, replace the file and restart nginx, or do a binary upgrade. A reload is not enough.
It keeps the old code, as it does with every dynamic module.

### Compiler options

The default compiler is GCC, and a plain `cargo build` sets the right options for it. Most people need
nothing more.

If you set `CFLAGS` yourself, as distribution build tools do, yours replace ours. Then add
`-flto=auto -ffat-lto-objects`. Without them the module works but takes up to 4% more CPU time.

Run `cargo clean` after you change `CC` or `CFLAGS`. Cargo does not rebuild zlib-ng for that. Run it too
if your `target` directory is from a checkout that did not set `CFLAGS` yet.

Clang works as well, and it can optimise the C and the Rust together:

```sh
CC=clang CFLAGS=-flto RUSTFLAGS=-Clinker-plugin-lto NGINX_BUILD_DIR=/path/to/nginx-source/objs \
    cargo build --locked --release --target x86_64-unknown-linux-gnu
```

This puts the module in `target/x86_64-unknown-linux-gnu/release/`. It needs amd64, Rust 1.94 or later from
rustup, and a clang no newer than the LLVM in your Rust. Rust 1.94 has LLVM 21 and Rust 1.99 has LLVM 23.
Check yours with `clang --version` and `rustc -vV`. We tested clang 18, 21 and 23. If the parts do not fit,
the build stops with an error.

This is the CPU time per response, compared with the GCC build:

| `gzip_comp_level` | 1 KiB | 4 KiB | 16 KiB | 64 KiB | 256 KiB |
| --- | --- | --- | --- | --- | --- |
| 1 | under 1% | under 1% | 5 to 7% less | 5% less | 5 to 6% less |
| 4 | 1% more | under 1% | 2 to 3% less | under 1% | under 1% |
| 6 | 9% more | 14 to 15% more | 2% more | 1% less | 1% less |
| 9 | under 1% | 4 to 5% less | 3% less | 2 to 3% less | 2% less |

If you use level 6 and send many small responses, stay with GCC.

These are averages for clang 21 and 23, each over 32 builds with the functions in random order. The order
matters. A single build can be 20% off, most of all at 16 KiB with level 1 and at 4 KiB with level 9. We
had one processor, an Intel i9-14900HX. Measure on yours.

You can also set `CC=clang` alone and leave out the joint optimisation. If the link then fails, as it does
with clang 14, set `CFLAGS=` to nothing.

## Configure

There is nothing new to learn. Where `gzip` is on, the module does the work and follows nginx's own `gzip_*`
directives. It adds one directive, `gzip_breach_guard`, which is off unless you turn it on. It is explained
under [Secrets in compressed pages](#secrets-in-compressed-pages). Plain nginx does not know that directive,
so take it out if you take the module out.

Start with this:

```nginx
load_module /path/to/libngx_http_zlibng_filter_module.so;
pid logs/nginx.pid;

events {}

http {
    gzip on;
    gzip_comp_level 2;
    gzip_min_length 256;
    gzip_proxied any;
    gzip_types text/plain text/css text/xml text/javascript
               application/javascript application/json application/xml
               application/rss+xml application/atom+xml application/wasm
               image/svg+xml;

    server {
        listen 127.0.0.1:8080;

        location / {
            root html;
        }
    }
}
```

The [nginx documentation][gzip] explains most of these. Some need a warning:

- `gzip_types` is only `text/html` until you name more. People miss this one. Without it your CSS,
  JavaScript and JSON go out uncompressed.
- `gzip_proxied` is `off` by default. nginx then compresses nothing for a request with a `Via` header, and
  many proxies and content delivery networks add one. If you are behind one, use `any` or a finer choice.
- `gzip_min_length` is 20 bytes by default. That is too low. Very short bodies often grow: 250 bytes of
  prose became 258. Use 256. It works only when the length is known beforehand.
- `gzip_comp_level` goes from 1 to 9. The default is 1. zlib-ng's own level 1 is fast, but its output is 20
  to 33% larger than nginx's. So the module uses level 2 for anything over 1024 bytes. It cannot tell the
  default from a 1 that you wrote. Smaller responses do run at level 1, if the length is known or the whole
  body arrives at once. They are quicker to make, and larger. `gzip_comp_level 2` gives you level 2 for
  everything. Set it also if `add_after_body` adds a large file to a small proxied page of unknown length,
  or all of it can run at level 1.
- `gzip_window` is `32k` by default. A smaller window saves memory on each response in progress. For a
  response of 128 KiB or more, `4k` saves about 120 KiB and `1k` about 140 KiB. For a small page it is 56
  and 64 KiB. You pay in CPU time and bytes on larger pages. 100 KiB of HTML grew by 9% with `4k` and by 21%
  with `1k`. Other text grew by up to 52%.
- `gzip_buffers` is `32 4k` by default. Multiply the two, and you have the most compressed data that nginx
  holds for one slow client. A size below 1k counts as 1k. The first buffer can be smaller than you set, if
  the response is short or its length is unknown.
- `gzip_no_buffer on` sends what is compressed each time the input runs out. It does not wait for a full
  buffer.
- `gzip_http_version` is 1.1 by default. HTTP/1.0 clients get plain responses.
- `gzip_disable degradation` exists only in an nginx built with `--with-http_degradation_module`. A module
  built for that nginx will not load in one without it, even with `--with-compat`.

Put `$gzip_ratio` in your access log to see how well a response was compressed. It is `-` if the module did
not compress it.

[gzip]: https://nginx.org/en/docs/http/ngx_http_gzip_module.html

### Vary

One visitor gets a page compressed. The next gets the same page plain. A cache between you and them must know
this, or it may hand a visitor a body the browser cannot read. The header `Vary: Accept-Encoding` tells it.

nginx sends that header only if you remember `gzip_vary on`. With this module you do not have to remember.
Where `gzip` is on, every response that gzip could compress gets the header, and so does its plain version.

`gunzip` and `gzip_static` get it too, for every type, also those outside `gzip_types`. And `gzip_static on`
looks for the `.gz` file even when the client does not want gzip. If the file is there, the response depends
on the client, and the cache must hear of it.

Where `gzip` is off, `gzip_vary` works as it always did.

### gunzip and compressed logs

The module only compresses responses. `gunzip` and compressed access logs still run on nginx's own code.
`gzip_static` sends its ready-made `.gz` files as before.

You can move `gunzip` and the logs to zlib-ng too, without a patch. Link nginx itself to it. Build zlib-ng as
a static library with `-DZLIB_COMPAT=ON` and `-DCMAKE_POSITION_INDEPENDENT_CODE=ON`. Install it in a directory
of its own. Then configure nginx:

```sh
./configure --with-cc-opt=-I/path/to/zlib-ng/include \
    --with-ld-opt="-L/path/to/zlib-ng/lib -Wl,--exclude-libs,libz.a -lz" ...
```

Do not leave out `--exclude-libs`. Without it, OpenSSL and other libraries in the same process will use this
zlib-ng too. We tested this on amd64 with nginx 1.31.11, Angie 1.12.7 and zlib-ng 2.3.3.

## What gets compressed

The rules are nginx's own. A response is compressed if all of this is true:

- `gzip` is on for the location.
- The status is 200, 403 or 404, or on Angie also 207.
- It has no `Content-Encoding` yet.
- Its length is unknown, or at least `gzip_min_length`.
- Its type is in `gzip_types`.
- The client accepts gzip, and `gzip_proxied`, `gzip_http_version` and `gzip_disable` allow it.

The module adds one rule. It leaves a response alone if you or your upstream sent one of these headers with it:

- `Cache-Control: no-transform`. It asks proxies not to change the body.
- `Content-Digest`, `Repr-Digest`, `Content-MD5` or the older `Digest`. They hold a checksum of the original
  body. It would be wrong for the compressed one.

nginx's own gzip leaves such a response alone too while the module is loaded. The response keeps its length,
its strong `ETag` and its byte ranges. It gets no `Vary` from `gzip`, because everybody gets the same body.
Two things do not count: a header that nginx removes, for example with `proxy_hide_header`, and a checksum in
a trailer after the body.

`gzip_breach_guard`, described next, adds a second rule if you turn it on.

A `HEAD` request gets the same headers as a `GET`. If you also load the `zstd` or `brotli` filter module,
those go first.

### Secrets in compressed pages

Some pages show a secret, such as a session or CSRF token, next to text that a visitor controls. Compress such
a page, and its size can give the secret away. The attack is called BREACH. It works against every gzip, not
only this one.

The real repair is a token that is masked anew for each request. Turning `gzip` off for those pages works too.
If you want to keep compression, `gzip_breach_guard` makes the attack harder:

```nginx
location /account/ {
    gzip_breach_guard on;
}
```

The syntax is `gzip_breach_guard on | off;` and the default is `off`. It goes in `http`, `server`, `location`
and `if` in `location`.

With it on, a request with a `Cookie` or `Authorization` header gets its response uncompressed, and nginx's own
gzip does not touch it either. There is one way out: the request has exactly one `Sec-Fetch-Site` header, and it
says `same-origin` or `none`. Everything else is compressed as before. `Vary: Accept-Encoding` is still sent.

Browsers set `Sec-Fetch-Site` themselves, also after a redirect. The scripts of a page cannot forge it.

The location that sends the response decides. If `try_files`, `error_page`, a rewrite or a `location ~ \.php$`
takes a request to another location, turn the guard on there too, or for the whole server. In a page that uses
SSI, the location of the main request decides, also for the included parts.

It is not complete protection. It does not cover:

- requests from your own site, so a script injected there (XSS) or text that a visitor stored on it
- logins by IP address or client certificate
- the `zstd` and `brotli` filter modules, which go first and compress anyway
- `gzip_static`, which sends the `.gz` file as it is
- an upstream that sends gzip itself

It has a cost. These get their responses uncompressed:

- a visitor with any cookie who comes from another site, such as a search engine, or from another subdomain of
  yours
- a visitor with any cookie who uses plain HTTP, or whose browser does not send `Sec-Fetch-Site`
- API clients, scripts and apps that send a cookie or `Authorization` but no `Sec-Fetch-Site`

#### With configuration alone

A `map` can do much the same. It marks those responses with `Cache-Control: no-transform`, and this module leaves
them alone. Put this in the `http` block:

```nginx
map "$http_sec_fetch_site|$http_cookie$http_authorization" $breach_cache_control {
    default                   "no-transform";
    "~^[^|]*\|$"              "";  # no cookie and no password
    "~^(same-origin|none)\|"  "";  # from your own site, or typed in by the user
}
add_header Cache-Control $breach_cache_control always;
```

It differs from the directive:

- It needs this module. nginx's own gzip compresses such a response anyway.
- It also covers the [zstd filter module](https://github.com/myguard-labs/nginx-zstd-module). It does not cover
  [ngx_brotli](https://github.com/google/ngx_brotli), `gzip_static` or an upstream that sends gzip itself.
- Browsers and caches see the header too, and it asks them not to change the body either. If the response already
  has a `Cache-Control` header, that stays, on a line of its own.
- This module adds no `Vary: Accept-Encoding` to these responses.
- An empty `Cookie` header counts as none.
- A `server` or `location` with an `add_header` of its own does not inherit this one. Repeat the line there, or
  from nginx 1.29.3 on set `add_header_inherit merge;` there. What counts is the location that sends the
  response, also after `try_files` or a rewrite.

## Memory

A response needs about 340 KiB for the compressor while it is being compressed. A slow client can add up to
128 KiB of output buffers. That is with the default `gzip_window` and `gzip_buffers`.

Each worker keeps up to 16 idle compressors for the next responses. That is about 5.4 MiB. After a peak it lets
go of the ones it does not need, at most one for every 1024 compressed responses. A worker without traffic keeps
what it has.

Memory can run out under a hard limit such as `ulimit -v` or `vm.overcommit_memory=2`. Then, as a rule, only that
request ends, and the error log says "no memory for a compressor". Very rarely the whole worker ends. nginx then
starts a new one.

## Performance

This is the CPU time that an nginx worker spends on one response, and the size of that response. Both sides use
`gzip on` and nginx's default settings.

| Page | Size: nginx | Size: module | CPU: nginx | CPU: module | CPU ratio |
| --- | --- | --- | --- | --- | --- |
| 4 KiB | 1,805 B | 1,751 B | 30.2 us | 25.5 us | 0.86 |
| 16 KiB | 6,405 B | 6,072 B | 129.1 us | 85.0 us | 0.68 |
| 64 KiB | 24,041 B | 22,559 B | 542.2 us | 404.6 us | 0.75 |
| 256 KiB | 93,655 B | 87,365 B | 2,219.2 us | 1,651.3 us | 0.74 |

A ratio of 0.75 means a quarter less CPU time. It is the median of paired samples, so it can differ a little from
one time divided by the other.

The machine was busy with other work, so we ran it three times. The ratio was 0.82 to 0.86 at 4 KiB, 0.68 to 0.71
at 16 KiB, 0.75 to 0.76 at 64 KiB and 0.73 to 0.75 at 256 KiB. The sizes were the same every time.

Pages of up to 1 KiB are a trade. By default they take less time and come out larger. With `gzip_comp_level 2`
they cost about what they cost in plain nginx, in time and in bytes:

| Page | Size: nginx | Size: default | Size: level 2 | CPU ratio: default | CPU ratio: level 2 |
| --- | --- | --- | --- | --- | --- |
| 256 B | 207 B | 242 B | 204 B | 0.88 | 1.06 |
| 512 B | 334 B | 426 B | 334 B | 0.79 | 1.00 |
| 1 KiB | 556 B | 737 B | 550 B | 0.75 | 0.96 |

Text that hardly repeats grows more. 1,000 random hex digits came out at about 1,010 bytes by default and at
about 550 with level 2. With few response headers, 1,010 bytes still fit in one network packet.

We measured with generated HTML over one keep-alive connection, with one worker on one core of an Intel i9-14900HX.
We used nginx 1.31.11, zlib 1.3.2 and zlib-ng 2.3.3. Your pages and your machine will give other numbers.

## License

BSD-2-Clause. See [LICENSE](LICENSE). To work on the module, start with [CONTRIBUTING.md](CONTRIBUTING.md).
