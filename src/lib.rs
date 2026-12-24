// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! nginx dynamic module: gzip responses with zlib-ng.
//!
//! It does what nginx's gzip directives say, and has one directive of its own,
//! `gzip_breach_guard`.

mod cache;
mod filter;

use core::ffi::{c_char, c_void};
use core::mem::{offset_of, size_of};
use core::ptr;

use nginx_sys::{
    NGX_CONF_FLAG, NGX_CONF_UNSET, NGX_HTTP_LIF_CONF, NGX_HTTP_LOC_CONF, NGX_HTTP_LOC_CONF_OFFSET,
    NGX_HTTP_MAIN_CONF, NGX_HTTP_MODULE, NGX_HTTP_SRV_CONF, NGX_LOG_EMERG, NGX_OK, ngx_array_t,
    ngx_bufs_t, ngx_command_t, ngx_conf_set_bufs_slot, ngx_conf_set_flag_slot,
    ngx_conf_set_num_slot, ngx_conf_set_size_slot, ngx_conf_t, ngx_cycle_t, ngx_flag_t,
    ngx_hash_key_t, ngx_hash_t, ngx_http_conf_ctx_t, ngx_http_core_loc_conf_t,
    ngx_http_core_main_conf_t, ngx_http_core_module, ngx_http_html_default_types,
    ngx_http_merge_types, ngx_http_module_t, ngx_http_types_slot, ngx_http_variable_t, ngx_int_t,
    ngx_module_t, ngx_pcalloc, ngx_uint_t,
};
use ngx::core::NGX_CONF_ERROR;
use ngx::{ngx_conf_log_error, ngx_string};

const _: () = assert!(
    nginx_sys::nginx_version >= 1_026_003,
    "this module needs nginx 1.26.3 or later"
);

/// nginx's default level is 1, and a default looks the same as a 1 in the
/// configuration. zlib-ng's level 1 would make the output 21 to 28% larger, so it
/// is only for bodies of at most `filter::SMALL_BODY` bytes: they usually fit in one
/// packet all the same.
const MIN_LEVEL: u32 = 2;
const MIN_BUFFER_SIZE: usize = 1024;

unsafe extern "C" {
    /// nginx's gzip module, whose directives this module uses.
    static mut ngx_http_gzip_filter_module: ngx_module_t;
}

/// Location configuration: the gzip module's settings for the same location, and
/// `gzip_breach_guard`.
struct LocConf {
    /// The gzip module's own configuration, of a type it keeps private.
    gzip: *mut c_void,
    enable: ngx_flag_t,
    /// At least `MIN_LEVEL`.
    level: u32,
    /// The level for a small body: what the configuration says.
    small_level: u32,
    /// `gzip_window`, for which the gzip module stores the power of two: 9 to 15.
    window: u8,
    min_length: i64,
    no_buffer: ngx_flag_t,
    buffers: ngx_bufs_t,
    types: ngx_hash_t,
    /// `gzip_breach_guard`. `NGX_CONF_UNSET` until the merge, if this block does not say.
    breach_guard: ngx_flag_t,
}

/// `gzip_breach_guard on | off`, wherever `gzip` can be.
static mut COMMANDS: [ngx_command_t; 2] = [
    ngx_command_t {
        name: ngx_string!("gzip_breach_guard"),
        type_: (NGX_HTTP_MAIN_CONF
            | NGX_HTTP_SRV_CONF
            | NGX_HTTP_LOC_CONF
            | NGX_HTTP_LIF_CONF
            | NGX_CONF_FLAG) as ngx_uint_t,
        set: Some(ngx_conf_set_flag_slot),
        conf: NGX_HTTP_LOC_CONF_OFFSET,
        offset: offset_of!(LocConf, breach_guard),
        post: ptr::null_mut(),
    },
    ngx_command_t::empty(),
];

static CTX: ngx_http_module_t = ngx_http_module_t {
    preconfiguration: None,
    postconfiguration: Some(postconfiguration),
    create_main_conf: None,
    init_main_conf: Some(init_main_conf),
    create_srv_conf: None,
    merge_srv_conf: None,
    create_loc_conf: Some(create_loc_conf),
    merge_loc_conf: Some(merge_loc_conf),
};

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory
    // is a valid LocConf: integers, null pointers and an empty hash.
    unsafe {
        let conf: *mut LocConf = ngx_pcalloc((*cf).pool, size_of::<LocConf>()).cast();
        if !conf.is_null() {
            (*conf).breach_guard = NGX_CONF_UNSET;
        }
        conf.cast()
    }
}

/// A module's location configuration for the block that nginx is working on.
///
/// # Safety
/// `cf` must be live and inside the http block, and `module` an http module.
unsafe fn current_conf(cf: *mut ngx_conf_t, module: *const ngx_module_t) -> *mut c_void {
    // SAFETY: see above; the context of a block has an entry for every module.
    unsafe {
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        *(*ctx).loc_conf.add((*module).ctx_index)
    }
}

/// Runs just before nginx merges this module's configurations. That never fills
/// in the one of the http block itself, which is only a parent.
unsafe extern "C" fn init_main_conf(cf: *mut ngx_conf_t, _: *mut c_void) -> *mut c_char {
    // SAFETY: nginx passes a live configuration, now in the http block itself,
    // and this module's entry comes from create_loc_conf.
    unsafe {
        let conf: *mut LocConf = current_conf(cf, &raw const ngx_http_zlibng_filter_module).cast();
        (*conf).gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
    }
    ptr::null_mut()
}

type Handler =
    unsafe extern "C" fn(*mut ngx_conf_t, *mut ngx_command_t, *mut c_void) -> *mut c_char;

/// Reads a setting from a configuration of the gzip module. Its directive table
/// is public and tells where nginx's handler `set` stores the value. If that has
/// no such directive, logs an error and returns `None`.
///
/// # Safety
/// `cf` must be live, `gzip` a configuration of the gzip module, and `T` the type
/// of value that `set` stores.
unsafe fn setting<T>(
    cf: *mut ngx_conf_t,
    gzip: *mut c_void,
    name: &str,
    set: Handler,
) -> Option<T> {
    // SAFETY: an empty name ends the table. The handler of the directive writes a
    // T at this offset, so there is one, and it was initialised with the rest.
    unsafe {
        let mut command = ngx_http_gzip_filter_module.commands;
        while (*command).name.len != 0 {
            if (*command).name.as_bytes() == name.as_bytes()
                && (*command).conf == NGX_HTTP_LOC_CONF_OFFSET
                && (*command).set.is_some_and(|f| ptr::fn_addr_eq(f, set))
            {
                return Some(gzip.byte_add((*command).offset).cast::<T>().read());
            }
            command = command.add(1);
        }
    }
    ngx_conf_log_error!(
        NGX_LOG_EMERG,
        cf,
        "zlibng: directive \"{name}\" is missing in this nginx or works differently"
    );
    None
}

/// nginx merges module by module, and the gzip module comes before this one, so
/// its values are final here.
///
/// Angie merges two kinds of blocks of its own with themselves, `prev` and `conf` being
/// the same: the client block that it adds for ACME or Docker, and the one that answers
/// ACME challenges. No directive of the user gets into them, so they stay off, which is
/// what the zeroed memory says. For the second one `cf` is still in the http block, with
/// settings that are never merged and must not be read.
unsafe fn merge(cf: *mut ngx_conf_t, prev: *mut LocConf, conf: *mut LocConf) -> Option<()> {
    // SAFETY: cf is live and in the child's block, or see above. All configurations
    // come from nginx, which uses none of them now, and the types are those of the
    // handlers. The two references are made only for two different configurations.
    // ngx_http_merge_types() gets the key lists as the gzip module left them, and
    // the matching hashes.
    unsafe {
        let gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
        // A location in the block that Angie adds is merged with it, and reads this.
        (*conf).gzip = gzip;
        if (*conf).breach_guard == NGX_CONF_UNSET {
            // The http block itself is never merged, so its value can be unset too.
            (*conf).breach_guard = match (*prev).breach_guard {
                NGX_CONF_UNSET => 0,
                inherited => inherited,
            };
        }
        if ptr::eq(prev, conf) {
            return Some(());
        }
        let (prev, conf) = (&mut *prev, &mut *conf);
        conf.enable = setting(cf, gzip, "gzip", ngx_conf_set_flag_slot)?;
        // nginx has checked that the level is 1 to 9 and the window 9 to 15, so both fit.
        let level: ngx_int_t = setting(cf, gzip, "gzip_comp_level", ngx_conf_set_num_slot)?;
        conf.small_level = level.try_into().ok()?;
        conf.level = conf.small_level.max(MIN_LEVEL);
        let window: usize = setting(cf, gzip, "gzip_window", ngx_conf_set_size_slot)?;
        conf.window = window.try_into().ok()?;
        let min_length: isize = setting(cf, gzip, "gzip_min_length", ngx_conf_set_size_slot)?;
        conf.min_length = min_length as i64;
        conf.no_buffer = setting(cf, gzip, "gzip_no_buffer", ngx_conf_set_flag_slot)?;
        conf.buffers = setting(cf, gzip, "gzip_buffers", ngx_conf_set_bufs_slot)?;
        conf.buffers.size = conf.buffers.size.max(MIN_BUFFER_SIZE);

        // nginx sends Vary only if gzip_vary is on. A cache needs it wherever the
        // client decides, and the core module's own merge is done.
        if conf.enable != 0 {
            let core = current_conf(cf, &raw const ngx_http_core_module);
            (*core.cast::<ngx_http_core_loc_conf_t>()).gzip_vary = 1;
        }

        let types = |gzip| setting::<*mut ngx_array_t>(cf, gzip, "gzip_types", ngx_http_types_slot);
        let rc = ngx_http_merge_types(
            cf,
            &mut types(gzip)?,
            &mut conf.types,
            &mut types(prev.gzip)?,
            &mut prev.types,
            (&raw mut ngx_http_html_default_types).cast(),
        );
        rc.is_null().then_some(())
    }
}

unsafe extern "C" fn merge_loc_conf(
    cf: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    // SAFETY: nginx passes a live configuration and two of this module, from
    // create_loc_conf; Angie can pass the same one twice. Another parent was merged
    // before the child, or is that of the http block and went through init_main_conf().
    match unsafe { merge(cf, parent.cast(), child.cast()) } {
        Some(()) => ptr::null_mut(),
        None => NGX_CONF_ERROR,
    }
}

unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the postconfiguration callback. The list of variables lives
    // until nginx looks up their handlers after it, and holds variables only.
    unsafe {
        filter::install();

        // The gzip module has defined $gzip_ratio, but knows nothing of this one.
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let core = *(*ctx).main_conf.add(ngx_http_core_module.ctx_index);
        let variables = &(*(*core.cast::<ngx_http_core_main_conf_t>()).variables_keys).keys;
        for key in variables.as_slice::<ngx_hash_key_t>() {
            if key.key.as_bytes() == b"gzip_ratio" {
                (*key.value.cast::<ngx_http_variable_t>()).get_handler = Some(filter::gzip_ratio);
            }
        }
    }
    NGX_OK as ngx_int_t
}

/// Without this, a worker that exits still holds its idle compressors.
unsafe extern "C" fn exit_process(_cycle: *mut ngx_cycle_t) {
    cache::clear();
}

#[unsafe(no_mangle)]
pub static mut ngx_http_zlibng_filter_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    commands: (&raw mut COMMANDS).cast(),
    type_: NGX_HTTP_MODULE as _,
    exit_process: Some(exit_process),
    ..ngx_module_t::default()
};

// The three tables nginx looks up with dlsym(). `ngx::ngx_modules!` is not used
// because it exports an empty order table.

#[unsafe(no_mangle)]
pub static mut ngx_modules: [*const ngx_module_t; 2] =
    [&raw const ngx_http_zlibng_filter_module, ptr::null()];

#[unsafe(no_mangle)]
pub static mut ngx_module_names: [*const c_char; 2] =
    [c"ngx_http_zlibng_filter_module".as_ptr(), ptr::null()];

/// Filters later in this list run before this one on a response: zstd and
/// brotli win, and SSI, sub_filter, charset and friends see plain text.
#[unsafe(no_mangle)]
pub static mut ngx_module_order: [*const c_char; 19] = [
    c"ngx_http_zlibng_filter_module".as_ptr(),
    c"ngx_http_zstd_filter_module".as_ptr(),
    c"ngx_http_brotli_filter_module".as_ptr(),
    c"ngx_pagespeed".as_ptr(),
    c"ngx_http_postpone_filter_module".as_ptr(),
    c"ngx_http_ssi_filter_module".as_ptr(),
    c"ngx_http_charset_filter_module".as_ptr(),
    c"ngx_http_xslt_filter_module".as_ptr(),
    c"ngx_http_image_filter_module".as_ptr(),
    c"ngx_http_sub_filter_module".as_ptr(),
    c"ngx_http_addition_filter_module".as_ptr(),
    c"ngx_http_gunzip_filter_module".as_ptr(),
    c"ngx_http_userid_filter_module".as_ptr(),
    c"ngx_http_headers_filter_module".as_ptr(),
    c"ngx_http_copy_filter_module".as_ptr(),
    c"ngx_http_range_body_filter_module".as_ptr(),
    c"ngx_http_not_modified_filter_module".as_ptr(),
    c"ngx_http_slice_filter_module".as_ptr(),
    ptr::null(),
];
