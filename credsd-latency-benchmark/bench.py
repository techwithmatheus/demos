"""Does AWS Credential Daemon (credsd) slow down a coding agent that makes lots of AWS calls?

Times credential resolution only, with no AWS API calls, so network time doesn't hide the difference:
  cli-env       `aws configure export-credentials` with fake keys in the environment (the CLI's own start-up floor)
  cli-process   the same with credential_process = /bin/cat of a fake JSON file (cost of any credential_process)
  cli-credsd    the same with credential_process = creds get (what an agent pays per `aws` call)
  creds-direct  `creds get` on its own, one after another
  creds-burst   N `creds get` calls at once (a burst of parallel tool calls)
  sdk-reuse     boto3, one session, credentials fetched again and again (a long-running agent process)
  sdk-fresh     boto3, a new session each time

It writes its own temporary AWS config file (AWS_CONFIG_FILE) and never reads or changes ~/.aws.
Only timings are kept; the credentials `creds` returns are discarded.

  uv run --with boto3 python bench.py                        # baselines only, no credsd needed
  uv run --with boto3 python bench.py --credential <name>    # with a credential stored in credsd (creds list)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAKE = {"Version": 1, "AccessKeyId": "ASIAEXAMPLEEXAMPLE00", "SecretAccessKey": "fake/fake/fake/fake/fake/fake/fake/fake0",
        "SessionToken": "fake-session-token", "Expiration": "2099-01-01T00:00:00Z"}


def timed(fn, n: int) -> list[float]:
    out = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return out


def summary(name: str, xs: list[float]) -> dict:
    xs = sorted(xs)
    p95 = xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]
    return {"scenario": name, "n": len(xs), "median_ms": round(statistics.median(xs), 2), "p95_ms": round(p95, 2),
            "min_ms": round(xs[0], 2), "max_ms": round(xs[-1], 2)}


def run(cmd: list[str], env: dict) -> None:
    r = subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if r.returncode:
        raise SystemExit(f"{' '.join(cmd[:3])}... failed: {r.stderr.strip()[:300]}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--credential", help="credsd credential name (see `creds list`); omit to run baselines only")
    ap.add_argument("--creds", default=shutil.which("creds") or str(Path.home() / ".local/bin/creds"),
                    help="path to the creds client")
    ap.add_argument("-n", type=int, default=50, help="runs per sequential scenario (default 50)")
    ap.add_argument("--burst", type=int, default=20, help="parallel calls in the burst test (default 20)")
    ap.add_argument("--out", help="also write the JSON results to this file")
    a = ap.parse_args()

    aws = shutil.which("aws")
    if not aws:
        raise SystemExit("aws CLI not found on PATH")
    tmp = Path(tempfile.mkdtemp(prefix="credsd-bench-"))
    try:
        fake = tmp / "fake.json"
        fake.write_text(json.dumps(FAKE))
        cfg = tmp / "config"
        lines = ["[profile bench-process]", "region = us-east-1", f"credential_process = /bin/cat {fake}", ""]
        if a.credential:
            lines += ["[profile bench-credsd]", "region = us-east-1",
                      f"credential_process = {a.creds} get --credential {a.credential} --format credential-process", ""]
        cfg.write_text("\n".join(lines))
        base = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        base.update(AWS_CONFIG_FILE=str(cfg), AWS_SHARED_CREDENTIALS_FILE=str(tmp / "none"), AWS_PAGER="")
        export = [aws, "configure", "export-credentials", "--format", "process"]

        results = []
        env_keys = dict(base, AWS_ACCESS_KEY_ID=FAKE["AccessKeyId"], AWS_SECRET_ACCESS_KEY=FAKE["SecretAccessKey"])
        run(export, env_keys)                                   # warm up once
        results.append(summary("cli-env", timed(lambda: run(export, env_keys), a.n)))
        proc = dict(base, AWS_PROFILE="bench-process")
        run(export, proc)
        results.append(summary("cli-process", timed(lambda: run(export, proc), a.n)))

        if a.credential:
            get = [a.creds, "get", "--credential", a.credential, "--format", "credential-process"]
            first = timed(lambda: run(get, base), 1)[0]
            results.append({"scenario": "creds-first-call", "n": 1, "median_ms": round(first, 2),
                            "note": "includes a refresh from the issuer only if the daemon's cached session had expired"})
            results.append(summary("creds-direct", timed(lambda: run(get, base), a.n)))
            with cf.ThreadPoolExecutor(a.burst) as ex:
                t = time.perf_counter()
                per = list(ex.map(lambda _: timed(lambda: run(get, base), 1)[0], range(a.burst)))
                wall = (time.perf_counter() - t) * 1000
            results.append(dict(summary(f"creds-burst-{a.burst}-parallel", per), wall_ms=round(wall, 2)))
            cd = dict(base, AWS_PROFILE="bench-credsd")
            run(export, cd)
            results.append(summary("cli-credsd", timed(lambda: run(export, cd), a.n)))

        try:
            import boto3
            for k in [k for k in os.environ if k.startswith("AWS_")]:
                del os.environ[k]
            os.environ.update({k: v for k, v in base.items() if k.startswith("AWS_")})
            for prof in ["bench-process"] + (["bench-credsd"] if a.credential else []):
                s = boto3.Session(profile_name=prof)
                results.append(summary(f"sdk-reuse[{prof}]", timed(lambda: s.get_credentials().get_frozen_credentials(), a.n)))
                results.append(summary(f"sdk-fresh[{prof}]", timed(
                    lambda: boto3.Session(profile_name=prof).get_credentials().get_frozen_credentials(), max(5, a.n // 5))))
        except ImportError:
            print("boto3 not installed: SDK scenarios skipped (run with `uv run --with boto3`)", file=sys.stderr)

        env_info = {"aws_cli": subprocess.run([aws, "--version"], capture_output=True, text=True).stdout.strip(),
                    "python": sys.version.split()[0], "machine": os.uname().machine, "os": f"{os.uname().sysname} {os.uname().release}"}
        if a.credential:
            env_info["creds"] = subprocess.run([a.creds, "--version"], capture_output=True, text=True).stdout.strip()
        out = {"env": env_info, "results": results}
        if a.credential:
            d = {r["scenario"]: r for r in results}
            out["credsd_overhead_ms"] = {
                "vs_simplest_credential_process": round(d["cli-credsd"]["median_ms"] - d["cli-process"]["median_ms"], 2),
                "vs_keys_in_environment": round(d["cli-credsd"]["median_ms"] - d["cli-env"]["median_ms"], 2)}
        print(json.dumps(out, indent=2))
        if a.out:
            Path(a.out).write_text(json.dumps(out, indent=2) + "\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
