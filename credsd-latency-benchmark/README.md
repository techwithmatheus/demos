# Does AWS Credential Daemon slow down your coding agent?

[AWS Credential Daemon](https://github.com/aws/credential-daemon) (credsd) keeps your AWS credentials sealed
on your machine and hands out short-lived ones through `credential_process`. A fair question is what that
costs when an agent fires dozens of AWS CLI or SDK calls in a row. This benchmark measures it on your own
machine.

It times **credential resolution only** (`aws configure export-credentials`), with no AWS API calls, so
network time doesn't hide the difference. It uses its own temporary AWS config file, so it never reads or
changes `~/.aws`, and it keeps only timings.

## What it compares

| Scenario | What it shows |
|---|---|
| `cli-env` | One `aws` command with keys in environment variables: the CLI's own start-up time |
| `cli-process` | The same with the simplest possible `credential_process` (`/bin/cat` of a fake JSON file) |
| `cli-credsd` | The same with `credential_process = creds get ...`: what an agent pays per `aws` call |
| `creds-direct` | `creds get` on its own |
| `creds-burst-20-parallel` | 20 `creds get` calls at once, like a burst of parallel tool calls |
| `sdk-reuse[...]` | boto3, one session, credentials fetched again (a long-running agent process) |
| `sdk-fresh[...]` | boto3, a new session each time |

## Run it

You need the AWS CLI v2, [uv](https://docs.astral.sh/uv/), and, for the credsd scenarios, credsd installed with
one credential stored (`creds list`). Any account and role works, because nothing calls AWS.

```bash
# baselines only (no credsd needed)
uv run --with boto3 python bench.py

# with credsd
uv run --with boto3 python bench.py --credential <name> --out results/my-machine.json
```

## Example results

MacBook, Apple silicon, macOS (Darwin 25.6), AWS CLI 2.43.3, creds 0.3.0, IAM Identity Center credential,
medians of 50 runs ([full JSON](results/macbook-arm64-2026-12-05.json)):

| Scenario | Median |
|---|---|
| `aws` CLI, keys in environment | 246 ms |
| `aws` CLI, simplest `credential_process` | 254 ms |
| `aws` CLI, credsd | 254 ms |
| `creds get` on its own | 9.6 ms |
| 20 parallel `creds get`, median per call | 18.7 ms |
| boto3, same session, again | 0.01 ms |
| boto3, new session each time (credsd) | 13.3 ms |

Across four runs on this machine credsd added about 0.5-3 ms per `aws` command over the simplest
`credential_process`, and about 8-10 ms over keys in environment variables, against roughly 240-250 ms of CLI
start-up per command. A burst of 20 parallel calls finished in about 35-45 ms in total. Inside one SDK
process the credentials are reused, so after the first fetch the cost is effectively zero.

What this doesn't cover: other machines and credential types, and the first call after the daemon's cached
session has expired, which adds one round trip to the issuer (for example IAM Identity Center).

## How it works

- The AWS CLI and SDKs run `creds get` through `credential_process`. The daemon keeps the short-lived
  credentials in memory, refreshes them in the background and answers over a local Unix socket
  ([credsd overview](https://github.com/aws/credential-daemon/blob/main/docs/overview.md)).
- SDKs reuse process credentials until shortly before they expire
  ([SDKs and Tools reference](https://docs.aws.amazon.com/sdkref/latest/guide/feature-process-credentials.html)),
  so a long-running SDK process calls `creds get` about once per credential lifetime. Each new `aws` CLI
  process starts fresh, so an agent shelling out to `aws` runs `creds get` once per command.

Companion to techWithMatheus content on AWS Credential Daemon.
