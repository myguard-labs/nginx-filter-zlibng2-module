use std::ffi::OsStr;
use std::path::PathBuf;
use std::process::Command;
use std::{env, fs};

fn main() {
    println!("cargo::rerun-if-changed=src/request.c");
    let include = env::var_os("DEP_NGINX_INCLUDE").expect("nginx-sys exports its include paths");
    let include: Vec<_> = env::split_paths(&include).collect();

    // Not NGX_HTTP_GZIP: --with-compat defines that whatever modules are built.
    let config = include
        .iter()
        .find_map(|dir| fs::read_to_string(dir.join("ngx_auto_config.h")).ok())
        .expect("nginx is configured");
    assert!(
        !config.contains("--without-http_gzip_module"),
        "this module needs nginx with http_gzip: configure nginx without --without-http_gzip_module"
    );

    let mut build = cc::Build::new();
    build
        .file("src/request.c")
        .includes(include)
        .flags(defines());
    build.compile("zlibng_request");
    // A module may have undefined symbols, so the linker accepts one without src/request.c
    // or zlib-ng, which nginx then cannot load.
    for symbol in ["zlibng_header_only", "zng_deflateInit2"] {
        println!("cargo::rustc-link-arg-cdylib={}", require(symbol));
    }

    let compiler = build.get_compiler();
    if !has_lto(compiler.args()) {
        return;
    }
    let fat = compiler.args().iter().any(|a| a == "-ffat-lto-objects");
    if compiler.is_like_gnu() {
        // rustc cannot read an archive with LTO data only: the module would lack zlib-ng.
        assert!(
            fat,
            "CFLAGS has -flto without -ffat-lto-objects: add that option and run \"cargo clean\""
        );
        // Only GNU ld with GCC's plugin uses GCC's LTO data; lld takes the ordinary code.
        // Without that linker, or when it belongs to another GCC, take that code too.
        // GCC otherwise runs the link jobs serially. A clang linker driver does
        // not accept the job count, even when it can link with bfd.
        let jobs = format!("-flto={}", env::var("NUM_JOBS").expect("cargo sets it"));
        let choices: [&[&str]; 3] = [&["-fuse-ld=bfd", &jobs], &["-fuse-ld=bfd"], &["-fno-lto"]];
        if let Some(options) = choices.iter().find(|options| link(options).is_ok()) {
            for option in *options {
                println!("cargo::rustc-link-arg-cdylib={option}");
            }
        }
    } else if compiler.is_like_clang() {
        if env::var("CARGO_ENCODED_RUSTFLAGS").is_ok_and(|f| f.contains("linker-plugin-lto")) {
            // lld would take the ordinary code.
            assert!(
                !fat,
                "RUSTFLAGS=-Clinker-plugin-lto needs CC=clang CFLAGS=-flto, see the README"
            );
        }
        if let Err(error) = link(&[]) {
            panic!(
                "this Rust cannot link what clang makes with -flto. Take Rust 1.94 or later \
                 from rustup and a clang that is not newer than the LLVM in \"rustc -vV\". Or \
                 build without it: set CFLAGS= to nothing and leave -Clinker-plugin-lto out of \
                 RUSTFLAGS. Then run \"cargo clean\".\n{error}"
            );
        }
    }
}

/// The option that makes the link fail without this symbol: it defines another name for
/// it, which GNU ld and lld both refuse then. The module does not export that name.
fn require(symbol: &str) -> String {
    format!("-Wl,--defsym=required_{symbol}={symbol}")
}

/// True when the compiler's options turn link-time optimisation on; the last one counts.
pub fn has_lto<S: AsRef<OsStr>>(options: &[S]) -> bool {
    options
        .iter()
        .filter_map(|option| option.as_ref().to_str())
        .rfind(|option| *option == "-fno-lto" || *option == "-flto" || option.starts_with("-flto="))
        .is_some_and(|option| option != "-fno-lto")
}

/// Lets rustc link the object of src/request.c with these options, as it will link the
/// module. The error is what rustc printed.
fn link(options: &[&str]) -> Result<(), String> {
    let var = |name| env::var(name).expect("cargo sets it");
    let out = PathBuf::from(var("OUT_DIR"));
    let source = out.join("linker-test.rs");
    fs::write(&source, "").expect("OUT_DIR is writable");
    let mut rustc = Command::new(var("RUSTC"));
    if let Ok(linker) = env::var("RUSTC_LINKER") {
        rustc.arg(format!("-Clinker={linker}"));
    }
    let archive = out.join("libzlibng_request.a");
    let output = rustc
        .args(var("CARGO_ENCODED_RUSTFLAGS").split_terminator('\x1f'))
        .args(["--crate-type=cdylib", "--target", &var("TARGET")])
        .args(options.iter().map(|option| format!("-Clink-arg={option}")))
        .arg("-Clink-arg=-Wl,--whole-archive")
        .arg(format!("-Clink-arg={}", archive.display()))
        .args(["-Clink-arg=-Wl,--no-whole-archive", "-o"])
        .arg(out.join("linker-test.so"))
        .arg(source)
        .output()
        .map_err(|error| error.to_string())?;
    if output.status.success() {
        return Ok(());
    }
    Err(String::from_utf8_lossy(&output.stderr).into_owned())
}

/// nginx's own -D and -U options, so that src/request.c sees the structures as nginx
/// has them. The pinned nginx-sys prints "cargo:metadata=cflags=" with one colon,
/// which gives DEP_NGINX_METADATA; a fixed one gives DEP_NGINX_CFLAGS.
fn defines() -> Vec<String> {
    let flags = env::var("DEP_NGINX_CFLAGS")
        .ok()
        .or_else(|| {
            let metadata = env::var("DEP_NGINX_METADATA").ok()?;
            metadata.strip_prefix("cflags=").map(String::from)
        })
        .expect("nginx-sys exports nginx's -D options");
    parse_defines(&flags)
}

/// Splits the text of nginx's options, as nginx-sys hands it over, into one option each.
pub fn parse_defines(flags: &str) -> Vec<String> {
    if flags.is_empty() {
        return Vec::new();
    }
    // nginx-sys joins them with spaces and no quoting, so a value with a space
    // arrives in pieces: refuse that instead of passing a part of it.
    flags
        .split(' ')
        .map(|flag| {
            assert!(
                (flag.starts_with("-D") || flag.starts_with("-U")) && !in_pieces(flag),
                "cannot pass nginx's option {flag:?} to src/request.c: \
                 a -D value in nginx's compiler options must not have spaces or an unmatched quote"
            );
            flag.to_owned()
        })
        .collect()
}

/// True when a C string or character constant is still open at the end of `flag`.
/// A backslash skips the next character, a quote opens only when none is open,
/// and only the same quote closes it.
fn in_pieces(flag: &str) -> bool {
    let mut open = None;
    let mut chars = flag.chars();
    while let Some(c) = chars.next() {
        match (open, c) {
            (_, '\\') => {
                chars.next();
            }
            (None, '"' | '\'') => open = Some(c),
            (Some(quote), c) if quote == c => open = None,
            _ => {}
        }
    }
    open.is_some()
}
