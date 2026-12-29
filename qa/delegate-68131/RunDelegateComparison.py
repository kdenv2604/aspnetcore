"""Focused HTTP.sys comparison. Windows CPython 3.11+, standard library only.

Build outside this program. Review --plan before prepare, smoke, and repeat.
A prepared artifact root is single-use per phase; existing files are not replaced.
"""

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

SDK = "10.0.116"
TEST_CLASS = "Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.DelegateTests"
TEST_METHOD = "DelegateAfterReceiverRestart"
TEST = TEST_CLASS + "." + TEST_METHOD
DLL = "Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.dll"
NS = {"t": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}
SETTINGS = """<RunSettings>
  <RunConfiguration>
    <MaxCpuCount>1</MaxCpuCount>
    <TreatNoTestsAsError>true</TreatNoTestsAsError>
  </RunConfiguration>
  <xUnit><ShadowCopy>false</ShadowCopy></xUnit>
</RunSettings>
"""
KINDS = ("pass", "fail", "skip", "infra")


class Budget:
    def __init__(self, deadline):
        self.deadline = deadline
        self.monotonic_deadline = time.monotonic() + max(0, deadline - time.time())

    def remaining(self):
        return min(self.deadline - time.time(), self.monotonic_deadline - time.monotonic())

    def check(self):
        if self.remaining() <= 3:
            raise TimeoutError("Overall budget exhausted; cleanup reserve reached")


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def read_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def no_link(path):
    info = path.lstat()
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Symlinks and reparse points are not accepted: " + str(path))


def digest(path, budget=None):
    no_link(path)
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            if budget:
                budget.check()
            block = stream.read(1024 * 1024)
            if not block:
                return value.hexdigest()
            value.update(block)


def tree(source, budget, destination=None):
    """Hash a complete dependency tree; optionally make an exclusive byte copy."""
    if not source.is_dir():
        raise ValueError("Missing dependency directory: " + str(source))
    no_link(source)
    if destination:
        destination.mkdir()
    result = {}
    for directory, directories, files in os.walk(source, followlinks=False):
        budget.check()
        directory = Path(directory)
        directories.sort()
        for name in directories:
            no_link(directory / name)
            if destination:
                (destination / (directory / name).relative_to(source)).mkdir()
        for name in sorted(files):
            path = directory / name
            no_link(path)
            relative = path.relative_to(source)
            if destination:
                value = hashlib.sha256()
                with path.open("rb") as src, (destination / relative).open("xb") as dst:
                    while True:
                        budget.check()
                        block = src.read(1024 * 1024)
                        if not block:
                            break
                        dst.write(block)
                        value.update(block)
                result[relative.as_posix()] = value.hexdigest()
            else:
                result[relative.as_posix()] = digest(path, budget)
    return result


class Job:
    """Kill-on-close Windows job containing only this invocation's descendants."""
    def __init__(self):
        class Basic(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t),
                ("maximum", ctypes.c_size_t), ("active", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                ("scheduling", wintypes.DWORD),
            ]

        class Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Io),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                         wintypes.DWORD], wintypes.BOOL),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = arguments, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits),
                                                ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, pid):
        process = self.api.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.api.CloseHandle(process)

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def worker():
    # The parent assigns this waiting process to its job BEFORE sending any argv.
    # Testhost and all further descendants consequently inherit that job.
    request = json.load(sys.stdin)
    code = subprocess.call(request["argv"], stdin=subprocess.DEVNULL, shell=False)
    write_json(Path(request["exit_path"]), {"returncode": code})
    return 0


def environment(config, directory):
    system = Path(os.environ["SystemRoot"])
    dotnet = Path(config["dotnet"])
    # Do not inherit arbitrary test filters, startup hooks, or credential variables.
    env = {key: os.environ[key] for key in
           ("SystemRoot", "WINDIR", "SystemDrive", "OS", "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS") if key in os.environ}
    env.update({
        "PATH": str(dotnet.parent) + os.pathsep + str(system / "System32"),
        "DOTNET_ROOT": str(dotnet.parent), "DOTNET_ROOT_X64": str(dotnet.parent),
        "DOTNET_HOST_PATH": str(dotnet), "VSTEST_DOTNET_PATH": str(dotnet),
        "DOTNET_MULTILEVEL_LOOKUP": "0", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1", "DOTNET_NOLOGO": "1",
    })
    for key, relative in {
        "TEMP": "temp", "TMP": "temp", "HOME": "profile", "USERPROFILE": "profile",
        "APPDATA": "profile/roaming", "LOCALAPPDATA": "profile/local",
        "DOTNET_CLI_HOME": "dotnet-home", "NUGET_PACKAGES": "packages",
        "DOTNET_BUNDLE_EXTRACT_BASE_DIR": "bundles", "ASPNETCORE_TEST_LOG_DIR": "test-logs",
    }.items():
        env[key] = str(directory / relative)
    return env


def command(config, variant, directory):
    root = Path(config["output_root"])
    return [
        config["dotnet"], "exec", config["vstest"],
        str(root / "inputs" / variant / DLL),
        "/TestAdapterPath:" + str(root / "inputs" / "adapter"),
        "/TestCaseFilter:FullyQualifiedName=" + TEST + "&Quarantined=true",
        "/Settings:" + str(directory / "settings.runsettings"),
        "/ResultsDirectory:" + str(directory / "results"),
        "/Logger:trx;LogFileName:result.trx", "/Logger:console;verbosity=normal",
        "/Diag:" + str(directory / "vstest.log"),
    ]


def launch(config, argv, directory, budget):
    budget.check()
    directory.mkdir()
    env = environment(config, directory)
    for key in ("TEMP", "HOME", "APPDATA", "LOCALAPPDATA", "DOTNET_CLI_HOME",
                "NUGET_PACKAGES", "DOTNET_BUNDLE_EXTRACT_BASE_DIR", "ASPNETCORE_TEST_LOG_DIR"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    (directory / "results").mkdir()
    (directory / "settings.runsettings").write_text(SETTINGS, encoding="utf-8")
    launcher = [config["python"], "-I", "-B", config["driver"], "--worker"]
    record = {"argv": argv, "launcher_argv": launcher, "cwd": str(directory),
              "shell": False, "environment": env, "started_epoch": time.time(),
              "returncode": None, "launcher_returncode": None, "timed_out": False,
              "interrupted": False, "error": None}
    started = time.monotonic()
    process = None
    job = None
    try:
        timeout = min(config["process_seconds"], budget.remaining() - 3)
        if timeout <= 0:
            raise TimeoutError("No process budget remains")
        record["timeout_seconds"] = timeout
        job = Job()
        with (directory / "stdout.log").open("xb") as log:
            process = subprocess.Popen(launcher, cwd=directory, env=env, shell=False,
                                       stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            job.assign(process.pid)
            payload = {"argv": argv, "exit_path": str(directory / "child-exit.json")}
            process.communicate(json.dumps(payload).encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        record["timed_out"] = True
    except KeyboardInterrupt:
        record["interrupted"] = True
    except Exception as error:
        record["error"] = type(error).__name__ + ": " + str(error)
    finally:
        # No taskkill, process-name matching, or manipulation of existing processes.
        if job:
            job.close()
        if process:
            if process.poll() is None:
                process.kill()  # Also covers job-assignment failure while worker waits.
            process.wait()
            record["launcher_returncode"] = process.returncode
            if process.stdin:
                process.stdin.close()
        record["duration_seconds"] = time.monotonic() - started
        exit_path = directory / "child-exit.json"
        if exit_path.exists():
            record["returncode"] = read_json(exit_path)["returncode"]
        write_json(directory / "process.json", record)
    return record


def assess(directory, process):
    result = {"test": TEST, "classification": "infra", "reason": "", "counts": {},
              "observed_tests": []}
    try:
        if (process["error"] or process["timed_out"] or process["interrupted"] or
                process["launcher_returncode"] != 0):
            raise ValueError("Process did not complete normally")
        paths = list((directory / "results").rglob("*.trx"))
        expected = directory / "results" / "result.trx"
        if paths != [expected] or expected.stat().st_size > 10 * 1024 * 1024:
            raise ValueError("Expected exactly one bounded result.trx")
        document = ET.parse(expected).getroot()
        definitions = document.findall("t:TestDefinitions/t:UnitTest", NS)
        results = document.findall("t:Results/t:UnitTestResult", NS)
        result["observed_tests"] = [item.get("testName") for item in results]
        counters = document.find("t:ResultSummary/t:Counters", NS)
        if counters is None:
            raise ValueError("Missing TRX counters")
        counts = {key: int(value) for key, value in counters.attrib.items()}
        result["counts"] = counts
        if len(results) != 1 or len(definitions) != 1 or counts.get("total") != 1:
            raise ValueError("Zero, extra, or missing tests")
        definition, actual = definitions[0], results[0]
        method = definition.find("t:TestMethod", NS)
        if (method is None or method.get("className") != TEST_CLASS or
                method.get("name") != TEST_METHOD or actual.get("testName") != TEST or
                actual.get("testId") != definition.get("id")):
            raise ValueError("TRX identity is not exactly the requested method")
        core = {"total", "executed", "passed", "failed", "notExecuted"}
        if any(value != 0 for key, value in counts.items() if key not in core):
            raise ValueError("TRX contains non-test errors or unexpected counters")
        signature = tuple(counts.get(key) for key in
                          ("executed", "passed", "failed", "notExecuted"))
        outcome, code = actual.get("outcome"), process["returncode"]
        if outcome == "Passed" and signature == (1, 1, 0, 0) and code == 0:
            result.update(classification="pass", reason="Exactly one intended test passed")
        elif outcome == "Failed" and signature == (1, 0, 1, 0) and code == 1:
            result.update(classification="fail", reason="Exactly one intended test failed")
        elif outcome == "NotExecuted" and signature == (0, 0, 0, 1) and code in (0, 1):
            result.update(classification="skip", reason="Intended test was skipped; not a pass")
        else:
            raise ValueError("Outcome, counters, and exit code do not agree")
    except Exception as error:
        result["reason"] = type(error).__name__ + ": " + str(error)
    return result


def tools(config, budget):
    home = Path(config["dotnet"]).parent
    return {"dotnet": digest(Path(config["dotnet"]), budget),
            "sdk": tree(home / "sdk" / SDK, budget),
            "shared": tree(home / "shared", budget),
            "host": tree(home / "host" / "fxr", budget)}


def snapshots(root, budget):
    return {name: tree(root / "inputs" / name, budget)
            for name in ("before", "after", "adapter")}


def check_dependencies(manifests):
    ignored = {DLL, str(Path(DLL).with_suffix(".pdb"))}
    before, after = manifests["before"], manifests["after"]
    if DLL not in before or DLL not in after or before[DLL] == after[DLL]:
        raise ValueError("Need two distinct builds of the original functional test assembly")
    if ({key: value for key, value in before.items() if key not in ignored} !=
            {key: value for key, value in after.items() if key not in ignored}):
        raise ValueError("Dependencies differ; only the test DLL and its PDB may differ")
    if not any("xunit" in key.lower() and key.lower().endswith("testadapter.dll")
               for key in manifests["adapter"]):
        raise ValueError("Missing original xUnit VSTest adapter")


def counts(records):
    answer = {variant: {kind: 0 for kind in KINDS} for variant in ("before", "after")}
    for record in records:
        answer[record["variant"]][record["classification"]] += 1
    return answer


def trials(config, phase):
    count = 1 if phase == "smoke" else config["repeat_count"]
    root = Path(config["output_root"])
    for index in range(1, count + 1):
        order = ("before", "after") if index % 2 else ("after", "before")
        for variant in order:
            directory = root / phase / (variant + "-" + str(index).zfill(3))
            yield variant, directory, command(config, variant, directory)


def validate_locations(config):
    root = Path(config["output_root"])
    runner_temp = os.environ.get("RUNNER_TEMP")
    hosted = (os.environ.get("GITHUB_ACTIONS") == "true" and runner_temp and
              root.is_relative_to(Path(runner_temp)) and root != Path(runner_temp))
    if root.drive.upper() != "J:" and not hosted:
        raise ValueError("Artifacts must be on J: or inside the approved GitHub runner temp directory")
    paths = [root, Path(config["before"]).parent, Path(config["after"]).parent,
             Path(config["adapter_path"]), Path(config["dotnet"]).parent]
    for path in paths:
        for ancestor in (path, *path.parents):
            if ancestor.exists():
                no_link(ancestor)
    for path in paths[1:]:
        if root == path or root in path.parents or path in root.parents:
            raise ValueError("Artifact root and input/tool directories must not overlap")
    before, after = paths[1:3]
    if before == after or before in after.parents or after in before.parents:
        raise ValueError("Before/after must have separate, non-nested output directories")
    expected = Path(config["dotnet"]).parent / "sdk" / SDK / "vstest.console.dll"
    if Path(config["vstest"]) != expected:
        raise ValueError("VSTest must come from the pinned dotnet root's sdk/10.0.116")


def execute(config, phase):
    root = Path(config["output_root"])
    validate_locations(config)
    if phase == "prepare":
        if not root.parent.is_dir():
            raise ValueError("Artifact parent must already exist")
        root.mkdir()  # Exclusive: never reuse or erase another root.
        started = time.time()
        request = {"config": config, "started_epoch": started,
                   "deadline_epoch": started + config["budget_seconds"]}
        write_json(root / "request.json", request)
    else:
        request = read_json(root / "request.json")
        original = dict(request["config"])
        ceiling = original["repeat_count"]
        if config["repeat_count"] > ceiling or (phase == "smoke" and config["repeat_count"] != ceiling):
            raise ValueError("Repeat count may only be reduced, explicitly, for repeat phase")
        original["repeat_count"] = config["repeat_count"]
        if original != config:
            raise ValueError("Prepared paths, driver, interpreter, and budgets are immutable")
    budget = Budget(request["deadline_epoch"])
    phase_dir = root / phase
    phase_dir.mkdir()
    summary = {"phase": phase, "test": TEST, "complete": False, "status": "incomplete",
               "started_epoch": time.time(), "records": [], "prior_smoke": [],
               "repeat_ceiling": request["config"]["repeat_count"],
               "requested_repeat_count": config["repeat_count"]}
    started = time.monotonic()
    exit_code = 2
    try:
        budget.check()
        if phase == "prepare":
            (root / "inputs").mkdir()
            manifests = {}
            for name, source in (("before", Path(config["before"]).parent),
                                 ("after", Path(config["after"]).parent),
                                 ("adapter", Path(config["adapter_path"]))):
                manifests[name] = tree(source, budget, root / "inputs" / name)
            check_dependencies(manifests)
            tool_manifest = tools(config, budget)
            info = launch(config, [config["dotnet"], "--info"], phase_dir / "dotnet-info", budget)
            if (info["returncode"] != 0 or info["launcher_returncode"] != 0 or
                    info["error"] or info["timed_out"] or info["interrupted"]):
                raise ValueError("Pinned dotnet preflight did not complete normally")
            if snapshots(root, budget) != manifests or tools(config, budget) != tool_manifest:
                raise ValueError("Inputs changed during preparation")
            write_json(root / "prepared.json", {"inputs": manifests, "tools": tool_manifest})
            summary.update(complete=True, status="preflight_ready_not_validation")
            exit_code = 0
        else:
            prepared = read_json(root / "prepared.json")
            if snapshots(root, budget) != prepared["inputs"] or tools(config, budget) != prepared["tools"]:
                raise ValueError("Prepared inputs or pinned toolset changed")
            check_dependencies(prepared["inputs"])
            if phase == "repeat":
                smoke = read_json(root / "smoke" / "summary.json")
                if not smoke["complete"] or len(smoke["records"]) != 2:
                    raise ValueError("A complete smoke pair is required")
                for variant, directory, argv in trials(config, "smoke"):
                    process = read_json(directory / "process.json")
                    recorded = read_json(directory / "result.json")
                    observed = tree(directory, budget)
                    observed.pop("result.json", None)
                    prior = next(item for item in smoke["records"] if item["variant"] == variant)
                    if (process["argv"] != argv or observed != recorded["artifact_hashes"] or
                            recorded != prior):
                        raise ValueError("Smoke evidence changed")
                    result = assess(directory, process)
                    if result["classification"] not in ("pass", "fail"):
                        raise ValueError("Skipped or infrastructure-only smoke cannot authorize repetitions")
                    result["variant"] = variant
                    summary["prior_smoke"].append(result)
            for variant, directory, argv in trials(config, phase):
                budget.check()
                process = launch(config, argv, directory, budget)
                result = assess(directory, process)
                result.update(variant=variant, directory=str(directory))
                artifact_hashes = tree(directory, budget)
                # Store a separate hash inventory to avoid a self-referential result hash.
                result["artifact_hashes"] = artifact_hashes
                write_json(directory / "result.json", result)
                summary["records"].append(result)
                if process["interrupted"] or (phase == "repeat" and result["classification"] in ("skip", "infra")):
                    raise ValueError("Stopped on interruption, skip, or infrastructure failure; no retry")
            if snapshots(root, budget) != prepared["inputs"] or tools(config, budget) != prepared["tools"]:
                raise ValueError("Dependencies changed during the phase; evidence is inconclusive")
            summary["complete"] = True
            aggregate = counts(summary["prior_smoke"] + summary["records"])
            if any(aggregate[v][k] for v in aggregate for k in ("skip", "infra")):
                summary["status"] = "inconclusive"
            elif aggregate["after"]["fail"]:
                summary["status"] = "after_failures_observed"
                exit_code = 1
            elif aggregate["before"]["fail"]:
                summary["status"] = "baseline_failure_observed_after_clean_signature_review_required"
                exit_code = 1
            else:
                summary["status"] = "non_reproduction_not_proof_of_fix"
                exit_code = 0
    except (Exception, KeyboardInterrupt) as error:
        summary["reason"] = type(error).__name__ + ": " + str(error)
    finally:
        summary["duration_seconds"] = time.monotonic() - started
        summary["deadline_epoch"] = request["deadline_epoch"]
        summary["counts"] = counts(summary["records"])
        summary["including_smoke_counts"] = counts(summary["prior_smoke"] + summary["records"])
        summary["expected_processes_this_phase"] = (0 if phase == "prepare" else
                                                      2 if phase == "smoke" else 2 * config["repeat_count"])
        write_json(phase_dir / "summary.json", summary)
        print(json.dumps(summary, indent=2, sort_keys=True))
    return exit_code


def absolute(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("An explicit absolute path is required")
    return str(Path(os.path.abspath(path)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("prepare", "smoke", "repeat"), required=True)
    parser.add_argument("--plan", action="store_true", help="Print commands only; no writes or child processes")
    for option in ("dotnet", "vstest", "before", "after", "adapter-path", "output-root"):
        parser.add_argument("--" + option, type=absolute, required=True)
    parser.add_argument("--repeat-count", type=int, required=True)
    parser.add_argument("--budget-seconds", type=int, required=True,
                        help="Shared deadline starts at prepare; includes time between phases")
    parser.add_argument("--process-seconds", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.repeat_count <= 10000 or not 4 <= args.budget_seconds <= 14400 or args.process_seconds < 1:
        parser.error("Require repeat-count 1..10000, budget-seconds 4..14400, process-seconds >= 1")
    if any(Path(path).name != DLL for path in (args.before, args.after)):
        parser.error("Both test DLLs must retain the original functional test assembly name")
    config = {key: value for key, value in vars(args).items() if key not in ("phase", "plan")}
    config.update(driver=str(Path(__file__).resolve()), python=str(Path(sys.executable).resolve()))
    config["driver_sha256"] = digest(Path(config["driver"]))
    config["python_sha256"] = digest(Path(config["python"]))
    if args.plan:
        root = Path(config["output_root"])
        proposed = ([{"argv": [config["dotnet"], "--info"], "cwd": str(root / "prepare" / "dotnet-info")}]
                    if args.phase == "prepare" else
                    [{"variant": v, "argv": argv, "cwd": str(directory)}
                     for v, directory, argv in trials(config, args.phase)])
        print(json.dumps({"config": config, "phase": args.phase, "shell": False,
                          "launcher_argv": [config["python"], "-I", "-B", config["driver"], "--worker"],
                          "runsettings": SETTINGS, "commands": proposed}, indent=2, sort_keys=True))
        return 0
    if os.name != "nt" or sys.version_info < (3, 11):
        parser.error("Execution requires Windows CPython 3.11+; plan mode does not execute commands")
    try:
        return execute(config, args.phase)
    except (Exception, KeyboardInterrupt) as error:
        print(type(error).__name__ + ": " + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        raise SystemExit(worker())
    raise SystemExit(main())
