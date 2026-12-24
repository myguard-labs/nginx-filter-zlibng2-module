"""The request tests again, checking all memory: no errors, no lost memory.

    ci/tools/memcheck.py valgrind|asan [<test>...]
    ci/tools/memcheck.py --jobs <MiB>    how many parts of that size may run at once

The test files run side by side, each group with its own nginx, log directory and
output. CHECK_JOBS sets how many at once, 1 is one after the other.

Needs NGINX_BIN and MODULE_SO, like the tests themselves. NGINX_BIN must be the
nginx that ci/tools/build-nginx.sh makes for this tool: in the plain one an output
buffer under about 4 KB is part of a larger block, and an overflow goes unseen.
For asan the module must be built with AddressSanitizer too.
"""

import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
TESTS = TOOLS.parent / "t"
# What to run: for each test file the groups of its test classes; an empty group is
# the whole file. body is far longer than the others, so it is split.
# A file that runs whole is one name in the middle line. Longest first.
CHECKED = {
    "body": [
        ["RoundTrip", "Buffers"],
        ["Flush", "NoBuffer", "PoolMemory", "SmallBody", "Tls"],
        ["SlowClient"],
    ],
    **{
        name: [[]]
        for name in ("header", "breach_guard", "cache", "coexist", "http2", "proxy_cache", "acme")
    },
    "memory": [["Lifecycle"]],
}
# Left out on purpose: FlatMemory measures the process.
UNCHECKED = {"memory": {"FlatMemory"}}
# The most that one group needs, with room to spare.
GROUP_MIB = 768
# Both tools manage the address space themselves, so the limit that makes the
# compressor allocation fail does not work.
NATIVE_ONLY = {"test_failed_creation_ends_only_that_request"}


def run_test(slowdown, path, *args):
    """One test file, with pauses that many times longer."""
    sleep = time.sleep

    def slow_sleep(seconds):
        sleep(int(slowdown) * seconds)

    time.sleep = slow_sleep

    names = unittest.TestLoader.getTestCaseNames
    unittest.TestLoader.getTestCaseNames = lambda loader, case: [
        name for name in names(loader, case) if name not in NATIVE_ONLY
    ]
    sys.argv = [path, *args]
    sys.path.insert(0, str(TESTS))
    runpy.run_path(path, run_name="__main__")


def list_classes(path):
    """Prints the classes of the test file that have tests."""
    sys.path.insert(0, str(TESTS))
    module = runpy.run_path(path)
    loader = unittest.TestLoader()
    for name, value in module.items():
        if isinstance(value, type) and issubclass(value, unittest.TestCase):
            if loader.getTestCaseNames(value):
                print(f"class {name}")


def left_out(name):
    """What is wrong with the groups of a test file, or None."""
    # Listing imports the file, which may run nginx: for the ASan one without the
    # leak check, and without the memory limit of harness.py.
    output = subprocess.run(
        [sys.executable, __file__, "--classes", str(TESTS / f"test_{name}.py")],
        env={**os.environ, "ASAN_OPTIONS": "detect_leaks=0"},
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout
    present = set(re.findall(r"^class (\w+)$", output, re.MULTILINE))
    grouped = [case for group in CHECKED[name] for case in group]
    # The whole file needs no list.
    if CHECKED[name] == [[]] and present:
        return None
    wanted = present - UNCHECKED.get(name, set())
    if wanted and sorted(grouped) == sorted(wanted):
        return None
    return (
        f"test_{name}.py: classes in no group {sorted(wanted - set(grouped))}, "
        f"unknown {sorted(set(grouped) - wanted)}, in all {sorted(grouped)}"
    )


def free_mib(proc=Path("/proc"), top=Path("/sys/fs/cgroup")):
    """Memory that new processes can use, within the limits of this cgroup too."""
    meminfo = (proc / "meminfo").read_text()
    free = int(re.search(r"^MemAvailable:\s+(\d+)", meminfo, re.MULTILINE)[1]) // 1024
    group = top / (proc / "self/cgroup").read_text().rpartition(":")[2].strip().lstrip("/")
    for directory in (group, *group.parents):
        # Not in the host's root group. In a container, top can be its own group.
        if not (directory / "memory.max").exists():
            continue
        limit = (directory / "memory.max").read_text().strip()
        if limit != "max":
            used = int((directory / "memory.current").read_text())
            free = min(free, (int(limit) - used) >> 20)
    return free


def jobs(mib):
    """How many parts that need this much memory may run at once."""
    if os.environ.get("CHECK_JOBS"):
        number = int(os.environ["CHECK_JOBS"])
        if number < 1:
            sys.exit("CHECK_JOBS must be 1 or more")
        return number
    return max(1, min(len(os.sched_getaffinity(0)), free_mib() // mib))


def valgrind(nginx, logs):
    """Makes nginx run under Valgrind: what to start, and the environment for it."""
    options = [
        "--leak-check=full",
        # The module is unloaded before the leak report names it.
        "--keep-debuginfo=yes",
        "--num-callers=40",
        f"--log-file={logs}/%p.log",
        f"--suppressions={TOOLS / 'valgrind.supp'}",
    ]
    wrapper = logs / "nginx"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(["valgrind", *options, nginx])} "$@"\n')
    wrapper.chmod(0o700)
    return wrapper, {}


def asan(nginx, logs):
    """The same for AddressSanitizer, which is in nginx and the module already."""
    for file in (nginx, os.environ["MODULE_SO"]):
        if b"__asan_init" not in Path(file).read_bytes():
            sys.exit(f"{file} is built without AddressSanitizer")
    return nginx, {
        "ASAN_OPTIONS": f"log_path={logs}/log:detect_stack_use_after_return=1",
        "LSAN_OPTIONS": f"suppressions={TOOLS / 'lsan.supp'}:print_suppressions=0",
    }


def failures(tool, logs):
    """The reports with an error, and how many there are in all."""
    if tool == "asan":
        # It writes nothing if there is nothing to say.
        reports = sorted(logs.glob("log.*"))
        return reports, len(reports)
    reports = sorted(logs.glob("*.log"))
    # No summary: the process was killed before it could report.
    clean = re.compile(r"ERROR SUMMARY: 0 errors")
    return [r for r in reports if not clean.search(r.read_text(errors="replace"))], len(reports)


def run_group(tool, nginx, logs, name, classes):
    """One group of tests, with its output in a file. Returns the exit status."""
    logs.mkdir()
    start, environment = {"valgrind": valgrind, "asan": asan}[tool](nginx, logs)
    slowdown = {"valgrind": "10", "asan": "2"}[tool]
    test = [str(TESTS / f"test_{name}.py"), *classes]
    began = time.monotonic()
    with (logs / "output").open("wb") as output:
        status = subprocess.run(
            [sys.executable, __file__, "--run", slowdown, *test],
            env={**os.environ, **environment, "NGINX_BIN": str(start), "PYTHONUNBUFFERED": "1"},
            stdout=output,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode
    return status, time.monotonic() - began


def report_group(tool, logs, label, status, seconds):
    """Prints all of a group's output. Returns whether it passed, and its report count."""
    bad, count = failures(tool, logs)
    # Valgrind reports on every process, so none at all means that none ran under it.
    missing = tool == "valgrind" and not count
    print(f"== {label}: {seconds:.0f} s, exit status {status}")
    # A killed test can leave its last line open.
    print((logs / "output").read_text(errors="replace").rstrip("\n"))
    print(f"== {label}: {count} {tool} reports, {len(bad)} with errors")
    if missing:
        print(f"== {label}: Valgrind wrote no reports")
    for report in bad[:3]:
        print(f"-- {report}\n{report.read_text(errors='replace')[:6000]}")
    sys.stdout.flush()
    return not (status or bad or missing), count


def main(tool, *names):
    nginx = shutil.which(os.environ["NGINX_BIN"])
    names = names or CHECKED
    if wrong := [message for message in map(left_out, names) if message]:
        sys.exit("\n".join(wrong))
    groups = [(name, classes) for name in names for classes in CHECKED[name]]
    work = Path(tempfile.mkdtemp(prefix=f"zlibng-{tool}-"))
    number = jobs(GROUP_MIB)
    print(f"== {len(groups)} groups, {number} at a time", flush=True)
    failed, total = [], 0
    with ThreadPoolExecutor(number) as pool:
        waiting, running = groups[:], {}
        while waiting or running:
            # Only what can start at once, so that a Ctrl-C leaves none in the pool.
            while waiting and len(running) < number:
                name, classes = waiting.pop(0)
                label = f"{name} ({' '.join(classes)})" if classes else name
                logs = work / "-".join([name, *classes])
                future = pool.submit(run_group, tool, nginx, logs, name, classes)
                running[future] = label, logs
            for future in wait(running, return_when=FIRST_COMPLETED).done:
                label, logs = running.pop(future)
                passed, count = report_group(tool, logs, label, *future.result())
                total += count
                if not passed:
                    failed.append(label)
    print(f"== {total} {tool} reports in all")
    if failed:
        sys.exit(f"failed under {tool}: {', '.join(failed)}; reports kept in {work}")
    shutil.rmtree(work)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run"]:
        run_test(*sys.argv[2:])
    elif sys.argv[1:2] == ["--classes"]:
        list_classes(*sys.argv[2:])
    elif sys.argv[1:2] == ["--jobs"]:
        print(jobs(int(sys.argv[2])))
    elif sys.argv[1:2] in (["valgrind"], ["asan"]) and CHECKED.keys() >= set(sys.argv[2:]):
        main(*sys.argv[1:])
    else:
        sys.exit(__doc__)
