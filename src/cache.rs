// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Idle compressors, kept for the next response: creating one costs time and
//! about 340 KiB, less with a smaller window. A worker keeps up to 16, at most about
//! 5.4 MiB, and frees those that were only needed for a peak, one at a time.
//!
//! A worker runs all filters on one thread, so a thread-local list is one list
//! per worker without a lock.

use core::cell::RefCell;
use core::hint::black_box;
use core::mem::ManuallyDrop;
use std::collections::TryReserveError;

use flate2::{Compress, Compression};

const MAX_IDLE: usize = 16;

/// Once in this many responses, a compressor that none of them needed is freed. So a
/// load that goes up and down creates at most one more per 1024 responses, and all but
/// one of 16 are gone about 16,000 responses after a peak.
const FREE_EVERY: u32 = 1024;

/// What a new compressor takes from malloc. It asks for 350,448 bytes in two blocks, at
/// every level: 104 bytes for flate2 and the rest for zlib-ng. The other 1808 bytes are
/// for what malloc adds. ci/unit/tests/memory.rs measures it. This is for the largest
/// window; a smaller one takes less.
pub const NEW_SIZE: usize = 344 * 1024;

/// Estimated bytes for a compressor, rounded to 4 KiB as in the measurement.
pub fn estimated_size(window: u8) -> usize {
    // zlib-ng has a doubled window and a two-byte index entry per window byte.
    let less = 4 * ((1 << 15) - (1 << window));
    (NEW_SIZE - less).next_multiple_of(4096)
}

pub struct Compressor {
    pub stream: Compress,
    level: u32,
    window: u8,
    /// `Idle::returned` when it came back.
    returned: u32,
}

struct Idle {
    /// The most recent one comes first.
    list: [Option<Compressor>; MAX_IDLE],
    /// How many compressors came back so far. It may wrap around.
    returned: u32,
}

thread_local! {
    // ManuallyDrop, because a thread-local destructor would keep the module
    // loaded after nginx unloads it. exit_process frees the compressors.
    static IDLE: ManuallyDrop<RefCell<Idle>> = const {
        ManuallyDrop::new(RefCell::new(Idle {
            list: [const { None }; MAX_IDLE],
            returned: 0,
        }))
    };
}

/// A compressor at the start of a gzip stream, and whether it was used before.
/// An error if a new one is needed and there is no memory for it.
///
/// Its window is 2 to the power of `window` bytes, from 9 to 15. One with a larger window
/// will not do: a client that keeps no more than that could not unpack the body.
pub fn take(level: u32, window: u8) -> Result<(Compressor, bool), TryReserveError> {
    let idle = IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        let same_kind = |slot: &&mut Option<Compressor>| {
            matches!(slot, Some(c) if c.level == level && c.window == window)
        };
        idle.list.iter_mut().find(same_kind).and_then(Option::take)
    });
    match idle {
        Some(mut compressor) => {
            // The last response may have been cut off anywhere. reset() is enough for
            // that at levels 2 to 9, and put() keeps no such compressor of level 1.
            compressor.stream.reset();
            Ok((compressor, true))
        }
        None => {
            check_memory()?;
            let stream = Compress::new_gzip(Compression::new(level), window);
            let compressor = Compressor {
                stream,
                level,
                window,
                returned: 0,
            };
            Ok((compressor, false))
        }
    }
}

/// An error if there is no memory for a new compressor. flate2 cannot report that: it
/// panics without the large block, and without the small one it aborts the worker. So
/// this asks for as much in one block, and gives it back at once. An abort is still
/// possible, if malloc has this much but then not the small block.
///
/// The block is made small before it is freed. If glibc frees one this large, it no
/// longer gives blocks of that size pages of their own, and then the compressors of a
/// peak do not go back to the system. The first compressor that is freed has the same
/// effect, so this helps for the first peak; memory of later ones goes back only in part.
fn check_memory() -> Result<(), TryReserveError> {
    let mut block = Vec::<u8>::new();
    block.try_reserve_exact(NEW_SIZE)?;
    // Or the compiler can leave the allocation out.
    black_box(&mut block).push(0);
    block.shrink_to_fit();
    black_box(&block);
    Ok(())
}

/// Keeps a compressor. If there are enough, it replaces the one idle longest.
/// `ended` is whether it has reported the end of its stream.
pub fn put(mut compressor: Compressor, ended: bool) {
    // zlib-ng's level 1 keeps an open block across reset(), and the next response
    // would be corrupt. Only the end of the stream closes it for sure.
    if compressor.level == 1 && !ended {
        return;
    }
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        idle.returned = idle.returned.wrapping_add(1);
        compressor.returned = idle.returned;
        if idle.returned % FREE_EVERY == 0 {
            // First, so that a full list does not lose another one below.
            free_unneeded(&mut idle);
        }
        let list = &mut idle.list;
        let free = list.iter().position(Option::is_none);
        list[..=free.unwrap_or(MAX_IDLE - 1)].rotate_right(1);
        list[0] = Some(compressor);
    });
}

/// Frees the compressor idle longest, if the last `FREE_EVERY` responses did not need it.
#[cold]
fn free_unneeded(idle: &mut Idle) {
    let now = idle.returned;
    if let Some(oldest) = idle.list.iter_mut().rfind(|slot| slot.is_some()) {
        oldest.take_if(|c| now.wrapping_sub(c.returned) >= FREE_EVERY);
    }
}

/// How many are idle. Only for the debug line and the tests.
pub fn idle() -> usize {
    IDLE.with(|idle| idle.borrow().list.iter().flatten().count())
}

/// Estimated bytes held by idle compressors, for the debug log and tests.
pub fn memory() -> usize {
    IDLE.with(|idle| {
        idle.borrow()
            .list
            .iter()
            .flatten()
            .map(|compressor| estimated_size(compressor.window))
            .sum()
    })
}

/// Frees the idle compressors, when the worker ends.
pub fn clear() {
    IDLE.with(|idle| idle.borrow_mut().list.fill_with(|| None));
}
