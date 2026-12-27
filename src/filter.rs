// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// The header and body filters are ported from ngx_http_gzip_filter_module.c.

//! The header and body filters.
//!
//! Safety, for every function here that takes a request: nginx calls the
//! filters on the worker's only thread with a live request, so the request and
//! everything nginx hangs off it (connection, pool, configuration) is valid for
//! the whole call. Chain links and buffers live in the request pool, so they
//! are valid as long as the request.

use core::ffi::c_void;
use core::mem::{MaybeUninit, replace, size_of};
use core::ptr::{self, NonNull};
use core::{fmt, slice};
use std::panic::{AssertUnwindSafe, catch_unwind};

use flate2::{CompressError, FlushCompress, Status};
use nginx_sys::{
    NGX_AGAIN, NGX_ERROR, NGX_HTTP_FORBIDDEN, NGX_HTTP_GZIP_BUFFERED, NGX_HTTP_HEAD,
    NGX_HTTP_NOT_FOUND, NGX_HTTP_OK, NGX_LOG_ALERT, NGX_LOG_DEBUG, NGX_LOG_EMERG, NGX_OK,
    ngx_alloc_chain_link, ngx_buf_t, ngx_bufs_t, ngx_chain_add_copy, ngx_chain_t,
    ngx_chain_update_chains, ngx_create_temp_buf, ngx_http_output_body_filter_pt,
    ngx_http_output_header_filter_pt, ngx_http_request_t, ngx_http_test_content_type,
    ngx_http_top_body_filter, ngx_http_top_header_filter, ngx_http_variable_value_t, ngx_int_t,
    ngx_list_push, ngx_log_t, ngx_pcalloc, ngx_pnalloc, ngx_pool_cleanup_add, ngx_pool_t,
    ngx_sprintf, ngx_str_t, ngx_table_elt_t, ngx_uint_t,
};
use ngx::http::list_iterator;
use ngx::{ngx_log_error, ngx_string};

use crate::cache::{self, Compressor};
use crate::{LocConf, ngx_http_zlibng_filter_module};

const OK: ngx_int_t = NGX_OK as ngx_int_t;
const ERROR: ngx_int_t = NGX_ERROR as ngx_int_t;
const AGAIN: ngx_int_t = NGX_AGAIN as ngx_int_t;

/// The most for the first output buffer if nothing tells how long the response is and
/// there are more buffers.
const FIRST_SIZE: usize = 8192;

/// The longest body, in bytes, that is compressed at `LocConf::small_level`.
const SMALL_BODY: i64 = 1024;

/// Extra room for the gzip header and trailer (18 bytes) and block overhead.
const MARGIN: i64 = 64;

/// The most input for one compressor call; zlib counts in 32 bits.
const MAX_INPUT: usize = 1 << 30;

/// The request cannot go on; nginx gets `NGX_ERROR`.
struct Failed;

/// A pointer from nginx, which gives null if there is no memory.
fn allocated<T>(p: *mut T) -> Result<NonNull<T>, Failed> {
    NonNull::new(p).ok_or(Failed)
}

/// The next filters in nginx's chains, written only while nginx configures itself.
static mut NEXT_HEADER: ngx_http_output_header_filter_pt = None;
static mut NEXT_BODY: ngx_http_output_body_filter_pt = None;

// src/request.c
unsafe extern "C" {
    fn zlibng_header_only(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn zlibng_angie_status(status: ngx_uint_t) -> ngx_uint_t;
    fn zlibng_accepted(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn zlibng_mark_gzip(r: *mut ngx_http_request_t);
    fn zlibng_rewritten(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn zlibng_upstream_ended(r: *mut ngx_http_request_t) -> ngx_uint_t;
}

/// Puts the filters at the head of nginx's chain.
///
/// # Safety
/// Only for the module's postconfiguration callback: nothing else runs then.
pub unsafe fn install() {
    // SAFETY: see above; no request is served while these are changed.
    unsafe {
        NEXT_HEADER = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(header_filter);
        NEXT_BODY = ngx_http_top_body_filter;
        ngx_http_top_body_filter = Some(body_filter);
    }
}

/// `ngx_log_error!`, but only the test of the level is in the calling function. The
/// macro has a buffer of 2 KiB, which would be in the stack frame of every filter call.
macro_rules! log_line {
    ($level:expr, $log:expr, $($text:tt)+) => {{
        let log: *mut ngx_log_t = $log;
        if (*log).log_level >= $level as ngx_uint_t {
            write_line($level as ngx_uint_t, log, format_args!($($text)+));
        }
    }};
}

/// # Safety
/// `log` must be live.
#[cold]
#[inline(never)]
unsafe fn write_line(level: ngx_uint_t, log: *mut ngx_log_t, text: fmt::Arguments<'_>) {
    ngx_log_error!(level, log, "{text}");
}

/// Runs a filter so that a panic ends this request, not the worker. The panic
/// message goes to stderr, which nginx points at its error log.
unsafe fn contained(
    r: *mut ngx_http_request_t,
    place: &str,
    filter: impl FnOnce() -> Result<ngx_int_t, Failed>,
) -> ngx_int_t {
    if let Ok(result) = catch_unwind(AssertUnwindSafe(filter)) {
        return result.unwrap_or(ERROR);
    }
    // SAFETY: r is live, see the module comment.
    unsafe {
        log_line!(
            NGX_LOG_ALERT,
            (*(*r).connection).log,
            "zlibng: panic in the {place}, request ended"
        );
    }
    ERROR
}

unsafe fn next_header(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_HEADER was set by install() before any request.
    unsafe { NEXT_HEADER.map(|next| next(r)).ok_or(Failed) }
}

/// Every response comes through here, so this is only the test for `gzip off`.
unsafe extern "C" fn header_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment. Nothing here can panic.
    unsafe {
        if (*loc_conf(r)).enable == 0 {
            return next_header(r).unwrap_or(ERROR);
        }
        filter_header(r)
    }
}

/// `header_filter()` with `gzip on`. Not inlined, so that only these responses pay for
/// its stack frame. A panic cannot leave an `extern "C"` function, so the caller needs
/// no frame to stop one.
#[inline(never)]
unsafe extern "C" fn filter_header(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment.
    unsafe {
        contained(r, "header filter", || {
            if compressible(r) {
                if fixed(r) {
                    // No client gets another body, so nginx sends no Vary.
                    return pass_unchanged(r);
                }
                // From here on the answer depends on the client, so nginx sends Vary,
                // even if this client gets the plain body.
                if zlibng_accepted(r) != 0 {
                    if (*loc_conf(r)).breach_guard != 0 && may_leak(r) {
                        return pass_unchanged(r);
                    }
                    start(r)?;
                }
            }
            next_header(r)
        })
    }
}

/// The module's configuration for the location of the request.
unsafe fn loc_conf(r: *mut ngx_http_request_t) -> *mut LocConf {
    // SAFETY: r is live, and create_loc_conf made this module's entry.
    unsafe { (*(*r).loc_conf.add(ngx_http_zlibng_filter_module.ctx_index)).cast() }
}

/// Whether stock gzip, which is on, would compress the response for a client that takes
/// gzip. These are its rules, in its order.
unsafe fn compressible(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let conf = loc_conf(r);
        let out = &raw mut (*r).headers_out;
        let encoding = (*out).content_encoding;

        // The call is only for the other statuses.
        (matches!(
            (*out).status as ngx_int_t,
            NGX_HTTP_OK | NGX_HTTP_FORBIDDEN | NGX_HTTP_NOT_FOUND
        ) || zlibng_angie_status((*out).status) != 0)
            && (encoding.is_null() || (*encoding).value.len == 0)
            && ((*out).content_length_n == -1 || (*out).content_length_n >= (*conf).min_length)
            && !ngx_http_test_content_type(r, &raw mut (*conf).types).is_null()
            && zlibng_header_only(r) == 0
    }
}

/// Whether the response has a header that forbids another body or that is only true
/// for this one. Stock gzip has no such rule.
unsafe fn fixed(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live. Every part of nginx's list has nelts headers.
    unsafe {
        let mut part = &raw const (*r).headers_out.headers.part;
        while !part.is_null() {
            let headers: *const ngx_table_elt_t = (*part).elts.cast();
            for i in 0..(*part).nelts {
                let header = &*headers.add(i);
                // nginx does not send a header with hash 0.
                if header.hash != 0 && fixes(header.key.as_bytes(), header.value.as_bytes()) {
                    return true;
                }
            }
            part = (*part).next;
        }
    }
    false
}

/// `fixed()` for one header.
fn fixes(name: &[u8], value: &[u8]) -> bool {
    // Most names have another length, so few are compared.
    match name.len() {
        // RFC 9530, RFC 3230 for the old one, and Content-MD5 from RFC 2616,
        // section 14.15. All are taken after the content coding, so gzip makes
        // each of them wrong.
        6 => name.eq_ignore_ascii_case(b"Digest"),
        11 => {
            name.eq_ignore_ascii_case(b"Repr-Digest") || name.eq_ignore_ascii_case(b"Content-MD5")
        }
        14 => name.eq_ignore_ascii_case(b"Content-Digest"),
        13 => {
            name.eq_ignore_ascii_case(b"Cache-Control")
                && may_have_no_transform(value)
                && no_transform(value)
        }
        _ => false,
    }
}

/// False when a value cannot hold `no-transform`, because the twelve bytes are not
/// in it. Most values do not, and this is quicker than to parse them.
fn may_have_no_transform(value: &[u8]) -> bool {
    // Compares only around a "-", which the name has once, as its third byte.
    value.len() >= 12
        && (2..=value.len() - 10)
            .any(|i| value[i] == b'-' && value[i - 2..i + 10].eq_ignore_ascii_case(b"no-transform"))
}

/// Whether a `Cache-Control` value has the directive `no-transform`. A directive is
/// known by its name alone (RFC 9111, section 5.2), so an argument changes nothing.
fn no_transform(value: &[u8]) -> bool {
    let (mut quoted, mut escaped) = (false, false);
    value
        .split(|&c| {
            match c {
                _ if escaped => escaped = false,
                b'\\' => escaped = quoted,
                b'"' => quoted = !quoted,
                _ => return c == b',' && !quoted,
            }
            false
        })
        .filter_map(|directive| directive.split(|&c| c == b'=').next())
        .any(|name| name.trim_ascii().eq_ignore_ascii_case(b"no-transform"))
}

/// For `gzip_breach_guard`: whether another site may have made the browser send this
/// request, with the visitor's cookies or password. The response can then hold a secret
/// next to text which that site chose, and its compressed length tells how much the two
/// are alike (the BREACH attack). Anything but a clear no is a yes.
unsafe fn may_leak(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live, see the module comment, and so is its main request, whose
    // headers are the ones that the client sent. nginx changes none of them now.
    let input = unsafe { &(*(*r).main).headers_in };
    // nginx fills these in whatever the letter case of the name, and joins or links the
    // cookies of a request with more than one.
    if input.cookie.is_null() && input.authorization.is_null() {
        return false;
    }
    // SAFETY: this is nginx's list of request headers.
    let mut sites = unsafe { list_iterator(&input.headers) }
        .filter(|(name, _)| name.as_bytes().eq_ignore_ascii_case(b"Sec-Fetch-Site"))
        .map(|(_, site)| site.as_bytes());
    // Browsers send it once, in lower case, and scripts cannot set it. "none" is for
    // what the visitor did: a bookmark, or an address typed in.
    !matches!(
        (sites.next(), sites.next()),
        (Some(b"same-origin" | b"none"), None)
    )
}

/// The header for a content coding. nginx does not send a header with hash 0.
fn content_encoding(hash: ngx_uint_t, coding: ngx_str_t) -> ngx_table_elt_t {
    ngx_table_elt_t {
        hash,
        key: ngx_string!("Content-Encoding"),
        value: coding,
        lowcase_key: ptr::null_mut(),
        next: ptr::null_mut(),
    }
}

/// Sends the headers on so that stock gzip, which comes later, leaves the response
/// alone too. It would ask for Vary even without compressing, and that is up to the
/// caller here. It skips a response with a content coding, so it sees one, which is not
/// sent.
unsafe fn pass_unchanged(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    let mut identity = content_encoding(0, ngx_string!("identity"));
    // SAFETY: r is live, and the pointer to identity is gone before this returns.
    unsafe {
        let encoding = &raw mut (*r).headers_out.content_encoding;
        let before = encoding.replace(&raw mut identity);
        let rc = next_header(r);
        encoding.write(before);
        rc
    }
}

/// Sets up the compression and marks the response as gzip.
unsafe fn start(r: *mut ngx_http_request_t) -> Result<(), Failed> {
    // SAFETY: r is live; ngx_list_push returns room for one header or null.
    unsafe {
        // The answer to HEAD has the headers of GET, but no body to compress.
        if (*r).method != NGX_HTTP_HEAD {
            Ctx::attach(r)?;
        }

        let out = &raw mut (*r).headers_out;
        let header = allocated(ngx_list_push(&raw mut (*out).headers))?.cast();
        header.write(content_encoding(1, ngx_string!("gzip")));
        (*out).content_encoding = header.as_ptr();

        zlibng_mark_gzip(r);
    }
    Ok(())
}

/// `$gzip_ratio`, with the same rounding and format as nginx's own handler.
pub unsafe extern "C" fn gzip_ratio(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    _data: usize,
) -> ngx_int_t {
    // SAFETY: r is live and v is the variable to fill in. The context is null or
    // was set by attach(). body_filter() can be on the stack, with a `&mut Ctx`: a
    // later filter evaluates limit_rate, which can use this variable. So this makes
    // no reference and reads only the sizes, which are no part of the Ctx. Two u64
    // and a dot fit in data.
    unsafe {
        let shared = shared(r);
        if shared.is_null() || (*shared).sizes.1 == 0 {
            (*v).set_not_found(1);
            return OK;
        }
        let (plain, packed) = (*shared).sizes;
        let data: *mut u8 = ngx_pnalloc((*r).pool, 2 * 20 + 1).cast();
        if data.is_null() {
            return ERROR;
        }
        let ratio = (plain * 1000 / packed + 5) / 10;
        let end = ngx_sprintf(data, c"%uL.%02uL".as_ptr(), ratio / 100, ratio % 100);
        // Length, valid, not cacheable, not found, escape.
        let len = end.offset_from(data) as u32;
        (*v)._bitfield_1 = ngx_http_variable_value_t::new_bitfield_1(len, 1, 0, 0, 0);
        (*v).data = data;
    }
    OK
}

/// What the request's context for this module points to. Lives in the request pool.
struct Shared {
    /// `body_filter` has a `&mut` to this while the next filters run.
    ctx: Ctx,
    /// The size of the whole body before and after compression, once it is done.
    /// `gzip_ratio` reads this while the next filters run, so it is outside of `Ctx`
    /// and used through raw pointers only.
    sizes: (u64, u64),
}

/// Where the response is in the compressor.
struct Ctx {
    /// Present from the first compressor call to the last.
    compressor: Option<Compressor>,
    /// The level of that compressor. Chosen before it is taken, never changed after.
    level: u32,
    /// What `first_size()` makes of it if the whole body is here and small.
    small_level: u32,
    /// The window of that compressor, as `cache::take()` wants it.
    window: u8,
    /// The last byte is compressed; whatever follows passes through.
    done: bool,
    /// The request pool's log.
    log: *mut ngx_log_t,
    /// Buffers from nginx that the compressor has not seen yet.
    input: *mut ngx_chain_t,
    /// The buffer being compressed. None as soon as all of it is consumed,
    /// because its owner may then reuse it.
    in_buf: Option<NonNull<ngx_buf_t>>,
    /// What `in_buf` asked for, until the compressor has done it.
    flush: FlushCompress,
    /// The compressor filled the last output buffer and may have more.
    redo: bool,
    /// The output buffer being filled.
    out_buf: Option<NonNull<ngx_buf_t>>,
    /// Output buffers to send, being sent, and ready for reuse.
    out: *mut ngx_chain_t,
    out_last: *mut ngx_chain_t,
    busy: *mut ngx_chain_t,
    free: *mut ngx_chain_t,
    /// Output buffers allocated so far.
    bufs: ngx_int_t,
    /// The size of the next one; 0 is for `first_size()` to decide.
    buf_size: usize,
    /// All output buffers are busy.
    nomem: bool,
    /// The response was cut off, and the compressor may be in any state: it must not
    /// run again. nginx sends nothing more after an error either, whoever calls this
    /// filter again: ngx_http_output_filter() sets c->error, ngx_http_write_filter()
    /// checks it.
    failed: bool,
    /// The ones in `Shared`.
    sizes: *mut (u64, u64),
}

const _: () = assert!(
    align_of::<Shared>() <= align_of::<usize>(),
    "nginx's pools align to a word only, this module needs more"
);

/// The request's context for this module, or null.
unsafe fn shared(r: *mut ngx_http_request_t) -> *mut Shared {
    // SAFETY: r is live, and nginx has a place for every module's context.
    unsafe { (*(*r).ctx.add(ngx_http_zlibng_filter_module.ctx_index)).cast() }
}

/// Runs when nginx destroys the request pool.
unsafe extern "C" fn cleanup(data: *mut c_void) {
    // SAFETY: data is the Shared written by attach(), and its memory is still there.
    // The reference is exclusive: nginx runs a cleanup once, and destroys the pool
    // only when it is done with the request, so never from inside a filter.
    let ctx = unsafe { &mut (*data.cast::<Shared>()).ctx };
    _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
}

/// Every body call of every response comes through here, so this is only the test for
/// one that is not compressed, or no longer.
unsafe extern "C" fn body_filter(r: *mut ngx_http_request_t, input: *mut ngx_chain_t) -> ngx_int_t {
    // SAFETY: r is live. The context is null or set by attach(). It is read through the
    // raw pointer, without a reference. Nothing here can panic.
    unsafe {
        let shared = shared(r);
        if shared.is_null() || ((*shared).ctx.done && !(*shared).ctx.failed) {
            return next_body(r, input).unwrap_or(ERROR);
        }
        filter_body(r, input, shared)
    }
}

/// `body_filter()` for a response that is being compressed. Not inlined and
/// `extern "C"` for the same reasons as `filter_header()`.
///
/// # Safety
/// `shared` is the context of `r`, and there is no reference to its `Ctx`.
#[inline(never)]
unsafe extern "C" fn filter_body(
    r: *mut ngx_http_request_t,
    input: *mut ngx_chain_t,
    shared: *mut Shared,
) -> ngx_int_t {
    // SAFETY: r is live. The context was set by attach(), and only this
    // call uses the Ctx in it: gzip_ratio(), which the filters after this one can
    // call, reads only the sizes next to it. A filter that runs before this one can
    // start a second header pass for the same request
    // (ngx_http_filter_finalize_request), but then this function is not on the stack
    // and nginx has cleared the context. The filters after this one never re-enter it.
    unsafe {
        contained(r, "body filter", || {
            let ctx = &mut (*shared).ctx;
            // Stays set after an error or a panic.
            if replace(&mut ctx.failed, true) {
                return Err(Failed);
            }
            let rc = ctx.filter(r, input)?;
            ctx.failed = false;
            Ok(rc)
        })
    }
}

unsafe fn next_body(
    r: *mut ngx_http_request_t,
    chain: *mut ngx_chain_t,
) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_BODY was set by install() before any request.
    match unsafe { NEXT_BODY.map(|next| next(r, chain)) } {
        None | Some(ERROR) => Err(Failed),
        Some(rc) => Ok(rc),
    }
}

/// The room that a body of this length should need at most.
fn most_output(level: u32, length: i64) -> i64 {
    // zlib-ng's level 1 does not store what it cannot shrink: a byte takes up to 9
    // bits. The rest is gzip's frame and a second block, if the end comes later.
    let growth = if level == 1 {
        (length / 8 + 22).max(MARGIN)
    } else {
        // Stored blocks are smaller with a small window. Leave room for their
        // headers as well as the gzip frame.
        length / 256 + MARGIN
    };
    length.saturating_add(growth)
}

/// Takes the first buffer off a chain that is not empty. Its link goes back to the pool,
/// as with `ngx_free_chain()`, which is a macro.
unsafe fn pop(pool: *mut ngx_pool_t, chain: &mut *mut ngx_chain_t) -> *mut ngx_buf_t {
    // SAFETY: the caller owns the chain, whose links came from this pool.
    unsafe {
        let link = *chain;
        *chain = replace(&mut (*link).next, (*pool).chain);
        (*pool).chain = link;
        (*link).buf
    }
}

/// The unread bytes in a buffer. Both pointers are null in one that only marks the end.
fn unread(b: &ngx_buf_t) -> usize {
    b.last.addr() - b.pos.addr()
}

/// An empty buffer that only passes on a flush. The filters after this one can hold
/// on to it, so it is never one of the output buffers, which are used again.
unsafe fn flush_buf(r: *mut ngx_http_request_t) -> Result<*mut ngx_buf_t, Failed> {
    // SAFETY: r is live, and zeroed memory is a valid buffer without data.
    unsafe {
        let b = allocated(ngx_pcalloc((*r).pool, size_of::<ngx_buf_t>()))?;
        let b: *mut ngx_buf_t = b.cast().as_ptr();
        (*b).set_flush(1);
        Ok(b)
    }
}

impl Ctx {
    /// Gives the request a context. The length of the response must still be there.
    unsafe fn attach(r: *mut ngx_http_request_t) -> Result<(), Failed> {
        // SAFETY: r is live. The cleanup data has room for a Shared, at nginx's
        // word alignment, which is enough: see the assertion above.
        unsafe {
            let entry = allocated(ngx_pool_cleanup_add((*r).pool, size_of::<Shared>()))?.as_ptr();
            let conf = loc_conf(r);
            let length = (*r).headers_out.content_length_n;
            let level = if (0..=SMALL_BODY).contains(&length) {
                (*conf).small_level
            } else {
                (*conf).level
            };
            // Most responses are small, so the first buffer is no larger than this
            // one should need. If it is too small, the rest takes another buffer
            // or, if there is only one, another round.
            let first = match length {
                0.. => most_output(level, length).min((*conf).buffers.size as i64),
                _ => 0,
            };
            let shared: *mut Shared = (*entry).data.cast();
            let ctx = Self {
                compressor: None,
                level,
                small_level: (*conf).small_level,
                window: (*conf).window,
                done: false,
                log: (*(*r).pool).log,
                input: ptr::null_mut(),
                in_buf: None,
                flush: FlushCompress::None,
                redo: false,
                out_buf: None,
                out: ptr::null_mut(),
                out_last: ptr::null_mut(),
                busy: ptr::null_mut(),
                free: ptr::null_mut(),
                bufs: 0,
                buf_size: first as usize,
                nomem: false,
                failed: false,
                sizes: &raw mut (*shared).sizes,
            };
            shared.write(Shared { ctx, sizes: (0, 0) });
            (*entry).handler = Some(cleanup);
            *(*r).ctx.add(ngx_http_zlibng_filter_module.ctx_index) = (*entry).data;
        }
        Ok(())
    }

    /// Takes a compressor for this response. Not inlined: finding the thread-local list
    /// takes a call, which the compiler would move to where every body call makes it.
    #[inline(never)]
    fn acquire(&self) -> Result<Compressor, Failed> {
        let level = self.level;
        let taken = cache::take(level, self.window);
        // SAFETY: the log is that of the request pool, which is live.
        unsafe {
            match &taken {
                Ok((_, used)) => log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "zlibng: compressor {}, level {level}",
                    if *used { "reused" } else { "created" }
                ),
                Err(_) => log_line!(
                    NGX_LOG_EMERG,
                    self.log,
                    "zlibng: no memory for a compressor, request ended"
                ),
            }
        }
        taken.map(|(compressor, _)| compressor).map_err(|_| Failed)
    }

    /// Gives the compressor back, if the context has one. Not inlined, like `acquire()`.
    #[inline(never)]
    fn release(&mut self) {
        if let Some(compressor) = self.compressor.take() {
            // done is set when the compressor reports the end, and only then.
            cache::put(compressor, self.done);
            // SAFETY: the log is that of the request pool, which is live.
            unsafe {
                log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "zlibng: compressor returned, {} idle",
                    cache::idle()
                );
                log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "zlibng: idle compressors take an estimated {} bytes",
                    cache::memory()
                );
            }
        }
    }

    unsafe fn filter(
        &mut self,
        r: *mut ngx_http_request_t,
        input: *mut ngx_chain_t,
    ) -> Result<ngx_int_t, Failed> {
        // SAFETY: r is live, and input is null or a chain from nginx.
        unsafe {
            if !input.is_null() {
                if ngx_chain_add_copy((*r).pool, &mut self.input, input) != OK {
                    return Err(Failed);
                }
                let c = (*r).connection;
                (*c).set_buffered((*c).buffered() | NGX_HTTP_GZIP_BUFFERED);
            }

            // Buffers still being sent get a push, once.
            let mut push = !self.busy.is_null();
            if self.nomem {
                self.send(r)?;
                push = false;
            }

            loop {
                while self.load(r)? {
                    let Some(b) = self.make_room(r)? else { break };
                    if self.compress(r, b)? {
                        break;
                    }
                }

                if self.out.is_null() && !push {
                    return Ok(if self.busy.is_null() { OK } else { AGAIN });
                }
                let rc = self.send(r)?;
                push = false;
                if self.done {
                    return Ok(rc);
                }
            }
        }
    }

    /// Passes the output on, then collects the buffers that have been sent.
    unsafe fn send(&mut self, r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
        // SAFETY: r is live, and the chains hold links from its pool.
        unsafe {
            let rc = next_body(r, self.out)?;
            ngx_chain_update_chains(
                (*r).pool,
                &mut self.free,
                &mut self.busy,
                &mut self.out,
                (&raw mut ngx_http_zlibng_filter_module).cast(),
            );
            self.nomem = false;
            Ok(rc)
        }
    }

    /// Takes the next input buffer if the compressor is done with the last one.
    /// False if there is nothing to do.
    unsafe fn load(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        while self.in_buf.is_none() && self.flush == FlushCompress::None && !self.redo {
            if self.input.is_null() {
                return Ok(false);
            }
            // SAFETY: r is live. The link was made by ngx_chain_add_copy() for this
            // context; its buffer is valid until it is consumed.
            unsafe {
                let b = pop((*r).pool, &mut self.input);
                if (*b).last_buf() != 0 {
                    self.flush = FlushCompress::Finish;
                } else if (*b).flush() != 0 {
                    if self.compressor.is_none() && unread(&*b) == 0 {
                        // Nothing is compressed yet: only the header must go out.
                        // A body that comes in pieces keeps its level.
                        self.small_level = self.level;
                        self.queue(r, flush_buf(r)?)?;
                        continue;
                    }
                    self.flush = FlushCompress::Sync;
                }
                if unread(&*b) != 0 {
                    self.in_buf = NonNull::new(b);
                }
            }
        }
        Ok(true)
    }

    /// The size of the first output buffer for a response of unknown length, asked
    /// before the compressor has seen any of it. If all of the body is here, the buffer
    /// is no larger than it should need, as for a known length: nginx takes a small one
    /// from the request pool, but calls malloc() for one of 4 KiB. This also chooses the
    /// level of a small body that is all here, and the level stays.
    unsafe fn first_size(&mut self, r: *mut ngx_http_request_t) -> usize {
        // SAFETY: r is live. in_buf is live, and the buffers in the input are null or live:
        // they are all from this call of the filter, and nothing writes to them here.
        unsafe {
            let ngx_bufs_t { num, size } = (*loc_conf(r)).buffers;

            let mut waiting = self.in_buf.map_or(0, |b| unread(b.as_ref()));
            let mut ended = self.flush == FlushCompress::Finish;
            let mut link = self.input;
            while !link.is_null() && waiting <= size {
                if let Some(b) = (*link).buf.as_ref() {
                    waiting += unread(b);
                    ended |= b.last_buf() != 0;
                }
                link = (*link).next;
            }

            // nginx sends the end of an upstream's response in a later call, so its
            // pipe is asked. More can follow even so, from a filter that adds to the
            // body. A single buffer is used for all of that, so it must not be small.
            // SSI can add large files, so if a filter rewrites the body, only a last
            // buffer proves that it is small.
            let several = num > 1;
            let limit = if waiting <= size && (ended || (several && zlibng_upstream_ended(r) != 0))
            {
                let length = waiting as i64;
                if length <= SMALL_BODY && (ended || zlibng_rewritten(r) == 0) {
                    self.level = self.small_level;
                }
                most_output(self.level, length) as usize
            } else if several {
                FIRST_SIZE
            } else {
                size
            };
            limit.min(size)
        }
    }

    /// The output buffer to fill; it has room. None if all are busy.
    unsafe fn make_room(
        &mut self,
        r: *mut ngx_http_request_t,
    ) -> Result<Option<NonNull<ngx_buf_t>>, Failed> {
        // SAFETY: r is live. Buffers in the free list are ours and fully sent;
        // ngx_chain_update_chains() has emptied them.
        unsafe {
            if self.out_buf.is_some() {
                return Ok(self.out_buf);
            }
            if !self.free.is_null() {
                let b = allocated(pop((*r).pool, &mut self.free))?;
                (*b.as_ptr()).set_flush(0);
                self.out_buf = Some(b);
                return Ok(Some(b));
            }
            let buffers = (*loc_conf(r)).buffers;
            if self.bufs >= buffers.num {
                self.nomem = true;
                return Ok(None);
            }
            if self.buf_size == 0 {
                self.buf_size = self.first_size(r);
            }
            let b = allocated(ngx_create_temp_buf((*r).pool, self.buf_size))?;
            (*b.as_ptr()).tag = (&raw mut ngx_http_zlibng_filter_module).cast();
            (*b.as_ptr()).set_recycled(1);
            self.out_buf = Some(b);
            self.bufs += 1;
            log_line!(
                NGX_LOG_DEBUG,
                self.log,
                "zlibng: output buffer {}, {} bytes",
                self.bufs,
                self.buf_size
            );
            self.buf_size = buffers.size;
            Ok(Some(b))
        }
    }

    /// Runs the compressor once; `b` is the buffer from `make_room()`. True if the
    /// output should be sent now.
    unsafe fn compress(
        &mut self,
        r: *mut ngx_http_request_t,
        b: NonNull<ngx_buf_t>,
    ) -> Result<bool, Failed> {
        // SAFETY: in_buf has unread bytes from pos to last, which nobody changes
        // before they are consumed. b is ours alone, with room from last to end;
        // the compressor reports how much it wrote.
        unsafe {
            let left = match self.in_buf.map(NonNull::as_ptr) {
                Some(from) => slice::from_raw_parts((*from).pos, unread(&*from)),
                None => &[],
            };
            let (input, flush) = match left.get(..MAX_INPUT) {
                Some(first) => (first, FlushCompress::None),
                None => (left, self.flush),
            };
            let b = b.as_ptr();
            let room = slice::from_raw_parts_mut(
                (*b).last.cast::<MaybeUninit<u8>>(),
                (*b).end.offset_from((*b).last) as usize,
            );

            // Not taken in the header filter: an upstream can send its header long
            // before the body. Out of the context during the call, so that a panic
            // drops it.
            let mut compressor = match self.compressor.take() {
                Some(compressor) => compressor,
                None => self.acquire()?,
            };
            let stream = &mut compressor.stream;
            let (total_in, total_out) = (stream.total_in(), stream.total_out());
            let status = stream.compress_uninit(input, room, flush);
            let sizes = (stream.total_in(), stream.total_out());
            let consumed = (sizes.0 - total_in) as usize;
            let produced = (sizes.1 - total_out) as usize;
            self.compressor = Some(compressor);

            (*b).last = (*b).last.add(produced);
            if let Some(from) = self.in_buf.map(NonNull::as_ptr) {
                (*from).pos = (*from).pos.add(consumed);
                if consumed == left.len() {
                    self.in_buf = None;
                }
            }
            self.handle(r, b, flush, status, sizes, consumed + produced != 0)
        }
    }

    /// Does what the result of a compressor call asks for: `b` is the output buffer
    /// that the call wrote to, `flush` is what it had to do, `sizes` are the totals
    /// after it, and `progress` is whether it read or wrote anything. True if the
    /// output should be sent now.
    unsafe fn handle(
        &mut self,
        r: *mut ngx_http_request_t,
        b: *mut ngx_buf_t,
        flush: FlushCompress,
        status: Result<Status, CompressError>,
        sizes: (u64, u64),
        progress: bool,
    ) -> Result<bool, Failed> {
        // SAFETY: r is live, and b is the output buffer that compress() took.
        // The sizes live as long as the request, and nothing has a reference to them.
        unsafe {
            if matches!(status, Ok(Status::StreamEnd)) {
                self.done = true;
                self.sizes.write(sizes);
                self.release();
                if unread(&*b) == 0 {
                    (*b).set_temporary(0);
                }
                (*b).set_last_buf(1);
                self.queue(r, b)?;
                return Ok(true);
            }

            // More calls are needed, but not if they change nothing.
            let more = self.in_buf.is_some() || flush == FlushCompress::Finish;
            if status.is_err() || (more && !progress) {
                log_line!(
                    NGX_LOG_ALERT,
                    self.log,
                    "zlibng: compression failed: {status:?}"
                );
                return Err(Failed);
            }

            self.redo = (*b).last == (*b).end;
            if self.redo {
                self.queue(r, b)?;
            } else if !more && flush == FlushCompress::Sync {
                self.flush = FlushCompress::None;
                if unread(&*b) == 0 {
                    self.queue(r, flush_buf(r)?)?;
                } else {
                    (*b).set_flush(1);
                    self.queue(r, b)?;
                }
                return Ok(true);
            }

            // gzip_no_buffer: what there is goes out once the input is used up, not
            // only when the buffer is full. nginx complains about an empty buffer.
            if (*loc_conf(r)).no_buffer != 0
                && self.input.is_null()
                && self.in_buf.is_none()
                && self.out_buf.is_some()
                && unread(&*b) != 0
            {
                self.queue(r, b)?;
                return Ok(true);
            }
            Ok(false)
        }
    }

    /// Adds a buffer to the output.
    unsafe fn queue(
        &mut self,
        r: *mut ngx_http_request_t,
        b: *mut ngx_buf_t,
    ) -> Result<(), Failed> {
        // SAFETY: r is live; out_last is the last link of out if that has any.
        unsafe {
            let link = allocated(ngx_alloc_chain_link((*r).pool))?.as_ptr();
            (*link).buf = b;
            (*link).next = ptr::null_mut();
            if self.out.is_null() {
                self.out = link;
            } else {
                (*self.out_last).next = link;
            }
            self.out_last = link;
            if self.out_buf.is_some_and(|out| out.as_ptr() == b) {
                self.out_buf = None;
            }
            if (*b).flush() != 0 || (*b).last_buf() != 0 {
                let c = (*r).connection;
                (*c).set_buffered((*c).buffered() & !NGX_HTTP_GZIP_BUFFERED);
            }
        }
        Ok(())
    }
}
