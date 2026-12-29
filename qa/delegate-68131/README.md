# DelegateAfterReceiverRestart: focused before/after comparison

Baseline: `dotnet/aspnetcore` merge `dd9a9a582f3f53921960402adb1bb6bc5bf8948e`.
Fix: accepted upstream PR #68131, merge `50f5c66e0b4522be2848078a14f418fb74fe59dc`.

The workflow uses one standard GitHub-hosted `windows-2022` job. It checks out
the exact baseline separately from the QA tooling, builds the original test
project with the repository's pinned SDK 10.0.116, saves its output, applies
only the accepted test-method change, and builds again. The test-source edit
has been checked against the exact upstream patch after line-ending normalization.
No product changes or changes to the other test methods are included.

The API-authored driver copies the two dependency bundles and compares their
hashes. Only the test DLL and PDB may differ. It runs one smoke invocation per
variant and then 100 fresh processes per variant, alternating their order.
The target is exactly
`Microsoft.AspNetCore.Server.HttpSys.FunctionalTests.DelegateTests.DelegateAfterReceiverRestart`
with `Quarantined=true`. Zero tests, wrong tests, skips and missing TRX results
are not passes. Skipped/infrastructure smoke results prevent the repeat phase.
No test failure is retried or hidden. An original failure plus clean fixed
results still requires review of the original failure signature; no observed
original failure means non-reproduction, not proof that the fix is effective.

The test driver has a shared one-hour limit, a three-minute per-process limit,
and Windows Job Object cleanup limited to its own children. The whole hosted
job is capped at 150 minutes. The test assemblies, adapters, runtime and SDK
contents are hashed; each invocation has its own stdout, command record and TRX.
Focused evidence is uploaded with one-day retention; test bundles and full
NuGet/profile caches are not uploaded. The other PR branches are not modified.

## Executor provenance and coordinator review

The single approved GPT-6.1 Sol API request ended incomplete at its 25,000-token
limit (10,934 input, 25,000 output including 10,846 reasoning tokens). It did
not execute any tests. The complete JSON file objects for the test source and
driver were retrieved from that same response without another model request.
The incomplete report was not accepted as a completed artifact.

The API's target method matched upstream, but its full-file replacement also
changed unrelated tests, including introducing an `await` in a non-async lambda.
Those unrelated edits were rejected. `DelegateTests.cs` contains only the
independently checked upstream change; `DelegateTests.before.cs` is the baseline.

Two concrete corrections were made to the recovered API driver before use:

- The repeat phase referenced a nonexistent `artifact_hashes_with_result` field.
  It now verifies the recorded smoke artifact hashes excluding `result.json`
  and also compares that record with the smoke phase summary.
- The local-only J: artifact restriction now also accepts an explicit child of
  `RUNNER_TEMP` when running under `GITHUB_ACTIONS=true`. Other location,
  non-overlap and link checks remain in place.

PowerShell and Python parsing passed before staging. Actual compilation and
before/after test results are not available at preparation time.
