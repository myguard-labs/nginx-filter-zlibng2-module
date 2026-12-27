// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Several responses in a row through the compressors of src/cache.rs, in the
//! pieces, flushes and buffer sizes that the input asks for. Some are cut off.
//! Whatever came before, a complete response must unpack to its own body.
//!
//! The filters are not in here: they need a running nginx, see ci/t/.

#![no_main]

use core::mem::MaybeUninit;

use flate2::{Decompress, FlushCompress, FlushDecompress, Status};
use libfuzzer_sys::fuzz_target;

#[path = "../../../src/cache.rs"]
mod cache;

/// As in src/lib.rs.
const MIN_BUFFER_SIZE: usize = 1024;

/// Reads the plan for the responses; at the end of the input it reads zeros.
struct Plan<'a>(&'a [u8]);

impl<'a> Plan<'a> {
    fn byte(&mut self) -> u8 {
        self.0.split_off_first().copied().unwrap_or(0)
    }

    fn bytes(&mut self, most: usize) -> &'a [u8] {
        self.0.split_off(..most.min(self.0.len())).unwrap_or(&[])
    }
}

fuzz_target!(|data: &[u8]| {
    let mut plan = Plan(data);
    while !plan.0.is_empty() {
        response(&mut plan);
    }
    cache::clear();
    assert_eq!(cache::idle(), 0, "clear() left a compressor");
    assert_eq!(cache::memory(), 0, "clear() left idle bytes");
});

fn response(plan: &mut Plan) {
    // One of the 9 levels, and one of the 7 windows that nginx allows.
    let kind = plan.byte();
    let (level, window) = (u32::from(kind % 9 + 1), 15 - kind / 9 % 7);
    let (mut compressor, _) = cache::take(level, window).expect("no memory");
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    let ended = loop {
        let step = plan.byte();
        // A repeated piece compresses, and makes more input than the plan has bytes.
        let piece = plan
            .bytes(usize::from(step >> 3))
            .repeat(1 << (plan.byte() % 12));
        let flush = match step & 7 {
            0 => FlushCompress::Finish,
            1 | 2 => FlushCompress::Sync,
            // The client is gone.
            3 => break false,
            _ => FlushCompress::None,
        };
        plain.extend_from_slice(&piece);
        let room = usize::from(plan.byte()) * 17 + 1;
        if feed(&mut compressor, &piece, flush, room, &mut packed) {
            assert!(
                gunzip(&packed, window) == plain,
                "level {level}, window {window}"
            );
            break true;
        }
    };
    cache::put(compressor, ended);
}

/// Compresses one piece the way the body filter does: again while an output buffer
/// gets full. The first one can have any room left, but a new one has at least 1 KiB:
/// under 7 bytes each, a flush never ends. Returns whether the response is complete.
fn feed(
    compressor: &mut cache::Compressor,
    mut input: &[u8],
    flush: FlushCompress,
    mut room: usize,
    packed: &mut Vec<u8>,
) -> bool {
    let mut buffer = vec![MaybeUninit::uninit(); room.max(MIN_BUFFER_SIZE)];
    loop {
        let stream = &mut compressor.stream;
        let before = (stream.total_in(), stream.total_out());
        let status = stream.compress_uninit(input, &mut buffer[..room], flush);
        let consumed = (stream.total_in() - before.0) as usize;
        let produced = (stream.total_out() - before.1) as usize;
        input = &input[consumed..];
        // SAFETY: the compressor has written this many bytes.
        packed.extend(
            buffer[..produced]
                .iter()
                .map(|byte| unsafe { byte.assume_init() }),
        );

        let more = !input.is_empty() || flush == FlushCompress::Finish;
        match status {
            Ok(Status::StreamEnd) => return true,
            Err(error) => panic!("compression failed: {error}"),
            Ok(_) if more => assert!(consumed + produced != 0, "no progress"),
            Ok(_) if produced < room => return false,
            Ok(_) => {}
        }
        if produced == room {
            room = buffer.len();
        }
    }
}

/// Unpacks exactly one complete gzip member with a window of 2 to the power of `window`
/// bytes. In small pieces: zlib-ng can also look back in the output of the same call,
/// however small the window.
fn gunzip(packed: &[u8], window: u8) -> Vec<u8> {
    let mut decoder = Decompress::new_gzip(window);
    let (mut plain, mut piece) = (Vec::new(), [0; 128]);
    loop {
        let before = (decoder.total_in(), decoder.total_out());
        let rest = &packed[before.0 as usize..];
        let status = decoder.decompress(rest, &mut piece, FlushDecompress::None);
        plain.extend_from_slice(&piece[..(decoder.total_out() - before.1) as usize]);
        match status {
            Ok(Status::StreamEnd) => break,
            Ok(Status::Ok) => {}
            _ => panic!("window {window}: {status:?}"),
        }
    }
    assert_eq!(
        decoder.total_in(),
        packed.len() as u64,
        "data after the member"
    );
    plain
}
