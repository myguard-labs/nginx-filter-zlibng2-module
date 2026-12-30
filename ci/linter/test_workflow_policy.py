#!/usr/bin/env python3
"""The checks of workflow_policy.py, each on short workflows that are wrong or right.

Every case is a tree of its own in a temporary directory, never in
.github/workflows/ of this repository. selftest.sh runs this file.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

import yaml

SCRIPT = pathlib.Path(__file__).resolve().with_name("workflow_policy.py")


def workflow(on, jobs=None):
    """A workflow; `on` and `jobs` are YAML text."""
    jobs = jobs or "  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n"
    return f"name: x\non: {on}\njobs:\n{jobs}"


def job(name="a", runs_on="ubuntu-latest", run="make"):
    return f"  {name}:\n    runs-on: {runs_on}\n    steps:\n      - run: {run}\n"


def call(name, member, extra=""):
    return f"  {name}:\n    uses: ./.github/workflows/{member}\n{extra}"


def badge(name):
    return f"![x](https://github.com/o/r/actions/workflows/{name}/badge.svg)\n"


SELF_HOSTED = "[self-hosted, builder02]"
POOL = "${{ fromJSON(vars.POOL || '[\"ubuntu-latest\"]') }}"
SCHEDULE = "{schedule: [{cron: '0 4 * * 1'}]}"
MEMBER = workflow("{workflow_call: {}}")


class Case(unittest.TestCase):
    def policy(self, command, files):
        """Run one check on a tree; a name that ends in .yml or .yaml is a workflow."""
        with tempfile.TemporaryDirectory() as root:
            workflows = pathlib.Path(root, ".github/workflows")
            workflows.mkdir(parents=True)
            for name, text in files.items():
                flow = "/" not in name and name.endswith((".yml", ".yaml"))
                path = workflows / name if flow else pathlib.Path(root, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(SCRIPT), *command.split()],
                env={**os.environ, "WORKFLOW_POLICY_ROOT": root},
                capture_output=True,
                text=True,
                timeout=60,
            )
        return done.returncode, done.stdout + done.stderr

    def clean(self, command, files, text):
        status, out = self.policy(command, files)
        self.assertEqual((status, text in out), (0, True), out)

    def findings(self, command, files, *texts):
        """Exactly these findings, one line each."""
        status, out = self.policy(command, files)
        lines = out.splitlines()
        self.assertEqual(status, 1, out)
        self.assertTrue(lines[0].endswith(f": {len(texts)} finding(s)"), out)
        self.assertEqual(len(lines), len(texts) + 1, out)
        for text in texts:
            self.assertEqual(sum(text in line for line in lines[1:]), 1, f"{text}\n{out}")

    def broken(self, command, files, text):
        """Could not run: status 2, never clean."""
        status, out = self.policy(command, files)
        self.assertEqual((status, text in out), (2, True), out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("crashed", out)


class Runners(Case):
    def test_clean(self):
        jobs = job() + job("b", "ubuntu-24.04") + job("c", POOL) + call("d", "m.yml")
        files = {"ci.yml": workflow("{pull_request: }", jobs)}
        self.clean("runners", files, "every runs-on is hosted or the vars.POOL selector")

    def test_every_spelling_of_on_reaches_the_pool(self):
        for on in (
            "pull_request",
            "[pull_request]",
            "{pull_request: }",
            "workflow_call",
        ):
            with self.subTest(on=on):
                self.findings(
                    "runners",
                    {"x.yml": workflow(on, job("evil", SELF_HOSTED))},
                    "x.yml:evil has runs-on: [self-hosted, builder02] -- must be",
                )

    def test_yaml_extension(self):
        self.findings(
            "runners",
            {"probe.yaml": workflow("{pull_request: }", job("evil", SELF_HOSTED))},
            "probe.yaml:evil has runs-on",
        )

    def test_pull_request_target(self):
        self.findings(
            "runners",
            {"x.yml": workflow("[pull_request_target]")},
            "x.yml: pull_request_target is forbidden",
        )

    def test_no_jobs(self):
        self.findings(
            "runners",
            {"x.yml": "on: pull_request\n"},
            "x.yml: PR-reachable workflow declares no jobs",
        )

    def test_no_runs_on(self):
        self.findings(
            "runners",
            {"x.yml": workflow("pull_request", "  a:\n    steps: []\n")},
            "x.yml:a is PR-reachable and declares no runs-on",
        )

    # actionlint does not read a selector that is an expression, so one that no fork
    # can reach is checked too: a mistyped label queues for ever.
    def test_schedule_only(self):
        typo = """${{ fromJSON('["self-hosted","buidler02"]') }}"""
        self.findings(
            "runners",
            {"nightly.yml": workflow(SCHEDULE, job("soak", typo))},
            'nightly.yml:soak has runs-on: ${{ fromJSON(\'["self-hosted","buidler02"]\') }}'
            " -- not the approved selector",
        )
        self.clean("runners", {"nightly.yml": workflow(SCHEDULE, job("soak", POOL))}, "hosted")


class Docs(Case):
    CI = workflow("{pull_request: }")

    def test_clean(self):
        files = {"ci.yml": self.CI, "README.md": badge("ci.yml")}
        self.clean("docs", files, "a badge for each of the 1 with runs of its own")

    def test_no_badge(self):
        # To name the workflow is not enough.
        self.findings(
            "docs",
            {
                "nightly.yml": workflow(SCHEDULE),
                "README.md": "`.github/workflows/nightly.yml`\n",
            },
            "nightly.yml has runs of its own but no badge",
        )

    def test_yaml_extension(self):
        self.findings(
            "docs",
            {"probe.yaml": self.CI, "README.md": "nothing\n"},
            "probe.yaml has runs of its own but no badge",
        )

    def test_stale_badge(self):
        self.findings(
            "docs",
            {"ci.yml": self.CI, "README.md": badge("ci.yml") + badge("gone.yml")},
            "links to the workflow gone.yml, which does not exist",
        )

    def test_called_workflows_and_reactions_need_no_badge(self):
        files = {
            "ci.yml": self.CI,
            "member.yml": MEMBER,
            "note.yml": workflow("{workflow_run: {workflows: [x]}}"),
            "README.md": badge("ci.yml"),
        }
        self.clean("docs", files, "3 workflow(s), a badge for each of the 1")

    def test_badge_of_a_called_workflow(self):
        self.findings(
            "docs",
            {
                "ci.yml": self.CI,
                "member.yml": MEMBER,
                "README.md": badge("ci.yml") + badge("member.yml"),
            },
            "badge for member.yml, which only others call",
        )

    def test_badge_that_is_only_text(self):
        url = "https://github.com/o/r/actions/workflows/ci.yml/badge.svg"
        for where, text in (
            ("span", f"Write `![CI]({url})` for the badge.\n"),
            ("block", f"```text\n{url}\n```\n"),
            # Only a fence at least as long closes the block.
            ("fence", f"~~~~text\n~~~\n![CI]({url})\n~~~~\n"),
            ("comment", f"<!--\n![CI]({url})\n-->\n"),
        ):
            with self.subTest(where=where):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": text},
                    "ci.yml has runs of its own but no badge",
                )

    def test_no_readme(self):
        self.broken("docs", {"ci.yml": self.CI}, "no README.md")


class Cadence(Case):
    def test_second_trigger(self):
        for trigger in ("push", "pull_request"):
            with self.subTest(trigger=trigger):
                self.findings(
                    "cadence",
                    {"b.yml": workflow(f"{{workflow_call: {{}}, {trigger}: }}")},
                    f"b.yml is a workflow_call member and also carries `{trigger}:`",
                )

    def test_schedule_is_allowed(self):
        files = {"b.yml": workflow("{workflow_call: {}, schedule: [{cron: '0 3 * * 1'}]}")}
        self.clean("cadence", files, "every workflow_call member")


class Deep(Case):
    """A tree with one stage, one server and one workflow that ci.yml calls."""

    def tree(self, **change):
        def start(name, run=None):
            return job(name, run=run or f"exec ci/tools/dispatch-run.sh {name}.yml")

        needs = "  complete:\n    needs: [ci, build]\n    runs-on: ubuntu-latest\n"
        files = {
            "ci/run.sh": "stage_build() {\n    true\n}\n",
            "ci/tools/env.sh": "    mainline) NGINX_RELEASE=1 ;;\n",
            "ci.yml": workflow("{pull_request: , workflow_dispatch: }", call("build", "build.yml")),
            "build.yml": workflow(
                "{workflow_call: , workflow_dispatch: }", job(run="ci/run.sh build")
            ),
            "ci-deep.yml": workflow(SCHEDULE, start("ci") + start("build") + needs),
        }
        for name, (old, new) in change.items():
            name = {"run": "ci/run.sh", "env": "ci/tools/env.sh"}.get(name, f"{name}.yml")
            name = name.replace("_", "-")
            self.assertIn(old, files[name])
            files[name] = files[name].replace(old, new, 1)
        return files

    def test_clean(self):
        self.clean("deep", self.tree(), "CI Deep has 1 stages, on 1 servers")

    def test_no_exec(self):
        self.findings(
            "deep",
            self.tree(
                ci_deep=(
                    "exec ci/tools/dispatch-run.sh build",
                    "ci/tools/dispatch-run.sh build",
                )
            ),
            "job build of ci-deep.yml starts a run without exec",
        )

    def test_cannot_be_started(self):
        self.findings(
            "deep",
            self.tree(build=(", workflow_dispatch: ", "")),
            "starts build.yml, which cannot be started",
            "stage build of ci/run.sh is not in CI Deep",
        )
        self.findings(
            "deep",
            self.tree(
                ci_deep=(
                    "needs: [ci, build]",
                    "needs: [ci, build, gone]\n  gone:\n"
                    "    runs-on: x\n    steps:\n      - run: exec ci/tools/dispatch-run.sh gone.yml",
                )
            ),
            "starts gone.yml, which cannot be started",
        )

    def test_stage_not_run(self):
        self.findings(
            "deep",
            self.tree(run=("stage_build", "stage_new() {\n    true\n}\nstage_build")),
            "stage new of ci/run.sh is not in CI Deep",
        )

    def test_server_left_out(self):
        self.findings(
            "deep",
            self.tree(env=("mainline)", "beta) NGINX_RELEASE=2 ;;\n    mainline)")),
            "stage build is not run on beta",
        )

    def test_stage_that_is_only_printed(self):
        self.findings(
            "deep",
            self.tree(build=("run: ci/run.sh build", "run: echo ci/run.sh build")),
            "stage build of ci/run.sh is not in CI Deep",
        )

    def test_job_of_ci_not_started(self):
        self.findings(
            "deep",
            self.tree(ci=("jobs:\n", "jobs:\n" + call("extra", "extra.yml"))),
            "job extra of ci.yml is not started",
        )

    def test_ci_not_started(self):
        self.findings(
            "deep",
            self.tree(ci_deep=("dispatch-run.sh ci.yml", "dispatch-run.sh build.yml")),
            "ci.yml is not started by CI Deep",
        )

    def test_complete(self):
        self.findings(
            "deep",
            self.tree(ci_deep=("needs: [ci, build]", "needs: [ci]")),
            "job complete of ci-deep.yml does not need build",
        )
        self.findings(
            "deep",
            self.tree(ci_deep=("  complete:\n    needs: [ci, build]", "  complete-not:")),
            "does not need ci",
            "does not need build",
            "does not need complete-not",
            "ci-deep.yml has no job complete",
        )

    def test_matrix_that_is_not_read(self):
        steps = "    steps:\n      - run: ci/run.sh build\n"
        for matrix, text in (
            ("{nginx: [a], exclude: [{nginx: a}]}", "matrix exclude is not supported"),
            (
                "{nginx: [a], include: [{nginx: b}]}",
                "matrix include next to other keys",
            ),
        ):
            with self.subTest(matrix=matrix):
                new = f"    strategy:\n      matrix: {matrix}\n{steps}"
                self.broken("deep", self.tree(build=(steps, new)), text)

    def test_server_of_a_whole_workflow(self):
        files = self.tree(build=("jobs:\n", "env:\n  NGINX: mainline\njobs:\n"))
        self.broken("deep", files, "a workflow-level env sets NGINX")

    def test_nothing_to_compare(self):
        self.broken("deep", self.tree(run=("stage_build", "build")), "no stages in ci/run.sh")


class Secrets(Case):
    def test_passed_to_a_call(self):
        for value in (" inherit", "\n      T: ${{ secrets.T }}", " false", " {}", ""):
            for member in (
                "./.github/workflows/m.yml",
                "o/r/.github/workflows/m.yml@v1",
            ):
                with self.subTest(value=value, member=member):
                    jobs = f"  release:\n    uses: {member}\n    secrets:{value}\n"
                    self.findings(
                        "secrets",
                        {"ci.yml": workflow("pull_request", jobs)},
                        "ci.yml job `release` passes `secrets:`",
                    )

    def test_declared(self):
        for value in (
            "{T: {required: true}}",
            "{T: {required: false}}",
            "{T: }",
            "{}",
            "",
            "x",
        ):
            with self.subTest(value=value):
                self.findings(
                    "secrets",
                    {"b.yml": workflow(f"{{workflow_call: {{secrets: {value}}}}}")},
                    "b.yml declares `secrets:` under workflow_call",
                )

    def test_read(self):
        jobs = job(run="make A='${{ format('{{0}}', secrets.API_TOKEN) }}'")
        jobs += "    env:\n      KEY: ${{ SECRETS['OTHER_KEY'] }}\n"
        for on in (
            "workflow_call",
            "[workflow_call, workflow_dispatch]",
            "{workflow_call: , schedule: []}",
        ):
            with self.subTest(on=on):
                self.findings(
                    "secrets",
                    {"b.yaml": workflow(on, jobs)},
                    "b.yaml is called and reads secret `API_TOKEN`",
                    "b.yaml is called and reads secret `OTHER_KEY`",
                )

    def test_clean(self):
        member = job(run="cat secrets.json")
        member += "    env:\n      A: ${{ secrets.GITHUB_TOKEN }}\n      B: ${{ format('secrets.LITERAL') }}\n"
        files = {
            "ci.yml": workflow("pull_request", call("m", "m.yml")),
            "m.yml": workflow("workflow_call", member),
            # Nobody calls this one.
            "bump.yml": workflow(SCHEDULE, job(run="make T='${{ secrets.T }}'")),
        }
        self.clean("secrets", files, "1 called workflow(s), none gets or reads a secret")

    def test_not_a_mapping(self):
        files = {"b.yml": workflow("{workflow_call: yes}")}
        self.broken("secrets", files, "workflow_call is not a mapping")


class Every(Case):
    """No name: every check runs, and one that fails does not hide the next."""

    CI = workflow("{pull_request: }", job(runs_on=SELF_HOSTED))

    def test_findings_of_two_checks(self):
        status, out = self.policy("", {"ci.yml": self.CI, "README.md": ""})
        self.assertEqual(status, 2, out)  # ci-deep has no ci/run.sh here
        for text in (
            "ci.yml:a has runs-on",
            "ci.yml has runs of its own",
            "ci-cadence: every",
            "workflow_policy: deep: crashed",
            "ci-secrets: 0 called",
        ):
            self.assertIn(text, out)

    def test_findings_alone_give_1(self):
        files = Deep.tree(self)
        files["README.md"] = ""
        status, out = self.policy("", files)
        self.assertEqual(status, 1, out)
        self.assertIn("docs-drift: 3 finding(s)", out)

    def test_clean(self):
        files = Deep.tree(self)
        files["README.md"] = badge("ci.yml") + badge("ci-deep.yml") + badge("build.yml")
        status, out = self.policy("", files)
        self.assertEqual((status, len(out.splitlines())), (0, 5), out)

    def test_one_unreadable_workflow(self):
        status, out = self.policy("", {"x.yml": "- a\n", "README.md": ""})
        self.assertEqual(status, 2, out)
        for name in ("runners", "docs", "cadence", "deep", "secrets"):
            self.assertIn(f"workflow_policy: {name}: ", out)


class Unreadable(Case):
    def test_workflow(self):
        for command in ("runners", "docs", "cadence", "deep", "secrets"):
            for text, message in (
                ("on: [pull_request\njobs: {\n", "unparsable YAML"),
                ("- a\n", "top level is not a mapping"),
            ):
                with self.subTest(command=command, message=message):
                    files = {"ci-deep.yml": text}
                    files["ci/run.sh"] = "stage_a() {\n"
                    files["ci/tools/env.sh"] = "  a) NGINX_RELEASE=a ;;\n"
                    files["README.md"] = ""
                    self.broken(command, files, message)

    def test_without_pyyaml(self):
        with tempfile.TemporaryDirectory() as stub:
            pathlib.Path(stub, "yaml.py").write_text("raise ModuleNotFoundError\n")
            flows = pathlib.Path(stub, ".github/workflows")
            flows.mkdir(parents=True)
            (flows / "x.yml").write_text(workflow("push"), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "runners"],
                env={**os.environ, "PYTHONPATH": stub, "WORKFLOW_POLICY_ROOT": stub},
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(
            (done.returncode, "PyYAML not installed" in done.stderr),
            (2, True),
            done.stderr,
        )
        self.assertNotIn("Traceback", done.stderr)
        self.assertNotIn("crashed", done.stderr)

    def test_unknown_command(self):
        self.broken("nosuch", {}, "usage:")

    def test_no_workflows_directory(self):
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "runners"],
            env={**os.environ, "WORKFLOW_POLICY_ROOT": "/nonexistent"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((done.returncode, "wrong tree?" in done.stderr), (2, True), done.stderr)


class DocsOnly(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        # A pre-commit hook can export the caller's index and worktree.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, env=self.env, text=True, timeout=60
        ).strip()

    def tree(self, *paths):
        self.git("read-tree", "--empty")
        for name in paths:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("same contents for rename detection\n")
        if paths:
            self.git("add", "--force", "--", *paths)
        return self.git("write-tree")

    def classify(self, base, head):
        return subprocess.run(
            [sys.executable, SCRIPT.parents[1] / "tools/docs_only.py"],
            cwd=self.root,
            env={**self.env, "BASE_SHA": base, "GITHUB_SHA": head},
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_only_a_nonempty_diff_of_documentation_skips_builds(self):
        empty = self.tree()
        docs = self.tree("docs/usage.md")
        code = self.tree("src/lib.rs")
        for name, base, head, expected in (
            ("Markdown", empty, docs, "true"),
            ("CHANGES", empty, self.tree("CHANGES"), "true"),
            ("mixed", empty, self.tree("README.md", "src/lib.rs"), "false"),
            ("renamed source", code, docs, "false"),
            ("deleted source", code, empty, "false"),
            ("deleted docs", docs, empty, "true"),
            ("unknown", empty, self.tree("docs/CHANGES"), "false"),
            ("empty", docs, docs, "false"),
        ):
            with self.subTest(change=name):
                result = self.classify(base, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"docs_only={expected}\n")

    def test_missing_base_fails_without_emitting_a_skip(self):
        result = self.classify("missing-base", self.tree("README.md"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")


class BuildGate(unittest.TestCase):
    """What a pull request may skip."""

    def setUp(self):
        self.workflows = SCRIPT.parents[2] / ".github/workflows"
        self.build = yaml.safe_load((self.workflows / "build-test.yml").read_text())
        self.jobs = self.build["jobs"]

    def test_only_a_positive_pr_classification_skips_the_build(self):
        lint = yaml.safe_load((self.workflows / "lint.yml").read_text())
        lint_job = lint["jobs"]["lint"]
        (changes,) = [step for step in lint_job["steps"] if step.get("id") == "changes"]
        self.assertEqual(changes["if"], "github.event_name == 'pull_request'")
        self.assertEqual(changes["env"]["BASE_SHA"], "${{ github.sha }}^1")
        self.assertEqual(
            changes["run"],
            "# A change to the classifier itself always requires the full build.\n"
            'if git diff --quiet --no-renames "$BASE_SHA" "$GITHUB_SHA" -- ci/tools/docs_only.py; then\n'
            '  python3 -I ci/tools/docs_only.py >> "$GITHUB_OUTPUT"\n'
            "fi\n",
        )
        self.assertEqual(lint_job["outputs"]["docs_only"], "${{ steps.changes.outputs.docs_only }}")
        # PyYAML reads an unquoted "on" key as True.
        outputs = lint.get("on", lint.get(True))["workflow_call"]["outputs"]
        self.assertEqual(outputs["docs_only"]["value"], "${{ jobs.lint.outputs.docs_only }}")
        ci = yaml.safe_load((self.workflows / "ci.yml").read_text())
        build = ci["jobs"]["build-test"]
        self.assertEqual(build["needs"], "lint")
        self.assertEqual(build["if"], "${{ !cancelled() }}")
        self.assertEqual(
            build["with"]["docs_only"], "${{ needs.lint.outputs.docs_only == 'true' }}"
        )

    def test_manual_build_defaults_to_the_full_suite(self):
        triggers = self.build.get("on", self.build.get(True))
        self.assertEqual(triggers["workflow_dispatch"], {})
        inputs = triggers["workflow_call"]["inputs"]
        for name in ("quick", "docs_only"):
            self.assertEqual((inputs[name]["type"], inputs[name]["default"]), ("boolean", False))

    def test_required_name(self):
        self.assertEqual(list(self.jobs), ["test"])
        self.assertEqual(self.jobs["test"]["name"], "Build and test (mainline)")


if __name__ == "__main__":
    unittest.main()
