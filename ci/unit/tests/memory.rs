// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Compares the size estimate in src/cache.rs with what a new compressor takes.
//!
//! In a file of its own, because it measures the whole process: another test at the
//! same time would count too.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
#[expect(
    dead_code,
    reason = "only construction and size estimates are tested here"
)]
mod cache;

/// The private memory of this process in bytes, also what was not written to yet.
fn private_memory() -> usize {
    let status = std::fs::read_to_string("/proc/self/status").unwrap();
    let line = status.lines().find_map(|line| line.strip_prefix("VmData:"));
    let kib = line.unwrap().trim().strip_suffix(" kB").unwrap();
    kib.parse::<usize>().unwrap() * 1024
}

/// Checks the average allocation for each window across all nine levels.
/// Averages above the estimate or at least 8 KiB below it fail the test.
/// Free space already held by malloc can lower the measured average by up to 2 KiB.
#[test]
fn a_new_compressor_takes_its_estimated_size() {
    const COUNT: usize = 99;
    let mut compressors = Vec::with_capacity(7 * COUNT);
    for window in 9..=15 {
        let before = private_memory();
        // Every level the same number of times.
        let levels = (1..=9).cycle().take(COUNT);
        compressors.extend(levels.map(|level| cache::take(level, window).expect("no memory")));
        let taken = (private_memory() - before) / COUNT;
        let size = cache::estimated_size(window);
        let expected = size - 8191..=size;
        assert!(
            expected.contains(&taken),
            "window {window}: {taken} bytes, not {expected:?}"
        );
    }
}
