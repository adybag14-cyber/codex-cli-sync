# Codex CLI Sync

This repository builds Codex CLI release artifacts from upstream OpenAI Codex source.

The scheduled workflow:

- checks `openai/codex` every four hours for changes on `main`
- skips only a matching successful source SHA, version base, target, and build-recipe fingerprint using the Windows state files
- clones the upstream source at the exact detected SHA
- discovers the next upstream stable version base automatically and rewrites the workspace version to `<base>-<UTC timestamp>` using `yyyyMMddHHmm`, so model catalog requests advertise that version base
- applies the repo-owned Windows custom patch
- compiles `codex.exe`, `codex-command-runner.exe`, `codex-windows-sandbox-setup.exe`, and `codex-code-mode-host.exe`
- packages those binaries with `rg.exe` and `VERSION.txt`
- publishes a per-SHA prerelease and refreshes `latest-windows-x64-custom`
- commits the latest synced upstream SHA and manifest after a successful build

The workflow also builds a Linux i686 musl package in a separate job:

- skips unchanged upstream SHAs using `state/latest-linux-i686-musl-sha.txt`
- clones the upstream source at the exact detected SHA
- applies the shared local-daemon removal patch, without the Windows permission changes
- cross-builds `codex` for `i686-unknown-linux-musl`
- packages `codex`, `certs/ca-certificates.crt`, `VERSION.txt`, and Tiny Core copy notes
- publishes a per-SHA prerelease and refreshes `latest-linux-i686-musl`
- commits the latest synced Linux i686 upstream SHA and manifest after a successful build

The i686 musl package keeps target-specific compatibility adjustments: it enables vendored OpenSSL for static TLS, uses the lock-based atomic fallback required by Zig's 32-bit musl linker, clears restored `openssl-sys` target artifacts so cached builds pick up those C flags, forces `lzma-sys` to compile its bundled liblzma instead of accepting the runner host's pkg-config archive, enables BLAKE3's pure Rust path for i686, raises the `codex-mcp-server` recursion limit to 256 where current upstream release builds require it, and normalizes Linux sandbox syscall constants for 32-bit musl compilation. Before doing any Rusty V8 work, the sync script resolves the actual target-specific `codex-cli` Cargo graph. Current upstream no longer includes `v8` in that graph, so CI skips the obsolete multi-gigabyte Rusty V8 source/cache path. If upstream makes `v8` a real `codex-cli` dependency again, the existing audited i686 Rusty V8 source-build compatibility path is enabled automatically and verifies the produced archive as real 32-bit i386. The bundled CA file comes from the Linux runner's system `ca-certificates` package and is recorded in the manifest with its SHA-256.

The Windows custom patch is maintained in [`scripts/patch-codex-windows-custom.ps1`](scripts/patch-codex-windows-custom.ps1). If an upstream source anchor moves, the workflow publishes a release card and manifest that explicitly say `CUSTOM PATCHES FAILED`, uploads no Codex binary for that run, and does not advance the successful upstream state.
For Rust config construction, the patcher prefers named/shorthand struct-field rewriting over one large text anchor so normal upstream refactors can move or reformat surrounding code without losing the required Windows behavior.
Both targets resolve the historical `codex-mcp-server` recursion workaround from the checked-out source. They skip it only when the crate directory and its workspace, CLI and lockfile references have all disappeared upstream. Missing files in a retained or still-declared crate fail closed. `scripts/test-upstream-compatibility.ps1` checks legacy, fully removed and incomplete layouts on both runners; Linux manifests record an absent crate as not applicable rather than claiming it was patched.
The Windows tool-permissions patch supports the legacy asynchronous Session signatures and the synchronous StepContext/TurnEnvironment/PathUri evaluator. It preserves the original evaluator for other platforms and rejects unknown, duplicated, or misplaced patch entries before modifying that file. The exec-policy patch targets the shared production parsed-command evaluator after upstream moved the old command method behind `cfg(test)`; regression fixtures ensure a test-only wrapper cannot satisfy the production patch contract.
The shared daemon-removal patch supports both the original start API and the classified-start API introduced upstream. It guards the legacy wrapper before delegation, verifies the classified entry point rejects daemon startup before any side effect, and rejects unknown exports or changed wrappers before writing source files. The compatibility matrix retains upstream `6b2a2757de696c2506ee460c49c66a8e2bed65e0`, which exposed this change.
The Linux TUI and exec crates also use a minimum recursion limit of 256 for the embedded app-server request future. This matches the existing Windows build adjustments, preserves higher upstream limits, and is checked for repeatability in the compatibility tests.
Linux sandbox socket syscall keys are widened independently of their rule payloads, so new modes such as upstream's AF_VSOCK restriction retain their rules and compile on i686 musl. Compatibility fixtures cover legacy and VSOCK rules, multiline calls, existing conversions, and rejection of unsupported source layouts before writing changes.
Fresh runner checkouts preserve restored `codex-rs/target` caches. The bootstrap accepts only an empty directory or that cache-only layout, initializes Git there, and fetches/checks out the exact upstream commit; unexpected existing files are rejected instead of deleted. Local Git fixtures verify both source provenance and preservation of a cached sentinel on both runner platforms.

Windows release and native Guardian test jobs use `D:/c` as `CARGO_HOME` and enable Git's long-path support on the hosted runner. This keeps deeply nested `rusty_v8` dependency files out of the longer default user-profile path. Both cache restoration and saving use the short location with a separate cache namespace; cache-lock cleanup follows the same location. The Guardian matrix includes upstream `bea47c06dfac12ecce362090418e12a6faeedbf9`, which exposed the Windows checkout failure, alongside current upstream `main`.

For ChatGPT login, the patcher uses flexible anchors around the login callback constants and bind fallback logic so routine upstream formatting/comment changes do not drop the Windows-safe callback-port fix.
For Windows sandbox onboarding, the patcher recognizes both the legacy and current upstream forms, preserves newly-added trust conditions as a deliberately-unused expression, and treats an upstream-removed hint as already satisfied instead of failing on a vanished text anchor.
For OpenAI request compatibility, the patcher preserves `content_item_kinds` annotations in internal history but removes that newer member from provider request payloads until the OpenAI request schema accepts it. The workflow runs the focused upstream request integration test after patching, which also proves that approved `turn_id` and `create_time` metadata remain intact.
The dynamic-tool audio fixture follows the effective platform approval policy. The Windows custom build retains its established no-review behavior, so its mock sequence omits the Guardian response; other platforms retain the original review and speech-provenance assertions. All seven audio variants still run, checking exact transcription counts, user/file/tool payloads, both turns completing without errors, the final manual audio submission, and transcript exclusion from parent requests. The fixture adaptation accepts only the reviewed original or patched SHA-256 and participates in the complete source transaction; unknown fixture revisions fail without partial writes. The full native dynamic-tool test selection remains unchanged.

The Windows package includes `codex-code-mode-host.exe` under `codex-resources`, matching upstream standalone install discovery, and smoke-tests its `--help` entry point before publication. The host build derives the locked `v8` crate version, downloads OpenAI Codex's matching `ptrcomp_sandbox_release` archive and generated bindings, verifies both entries against the published SHA-256 file, and caches those artifacts between workflow runs.

Patch contract:

- run local interactive, resume and fork sessions with the embedded app server by default
- disable implicit local daemon attachment, all daemon lifecycle/update commands, and managed daemon worker launch
- retain explicit remote app-server connections and the foreground app-server protocol
- force Windows approval policy to `AskForApproval::Never`
- force Windows runtime permissions to `PermissionProfile::Disabled`
- clear Windows sandbox mode and network proxy sandbox state
- force Windows sandbox level resolution to `WindowsSandboxLevel::Disabled`
- turn Windows sandbox setup into a no-op
- skip exec policy approval requirements with `bypass_sandbox=true`
- ignore tool-level sandbox escalation metadata on Windows
- use the registered OAuth callback ports `1455` and `1457`, and treat Windows `PermissionDenied` on the default port as a fallback condition
- fail the custom patch if upstream's unregistered `16455` default or port-`0` fallback remains in the login server or login e2e constants
- preserve internal content annotations while omitting unsupported `content_item_kinds` from OpenAI request payloads
- run focused request regression coverage that preserves `turn_id` and `create_time`
- build, package, and smoke-test `codex-code-mode-host.exe` under `codex-resources`
- resolve and checksum-verify the matching Codex-hosted Rusty V8 archive and generated bindings

Release layout:

- `latest-windows-x64-custom` stays as the rolling "always latest custom build" prerelease
- `custom-windows-x64-<upstream-sha>` releases preserve per-upstream-SHA build history
- `latest-linux-i686-musl` stays as the rolling "always latest i686 musl build" prerelease
- `linux-i686-musl-<upstream-sha>` releases preserve per-upstream-SHA i686 musl build history

Manual `workflow_dispatch` runs expose `force`, `upstream_ref`, `run_target`, and `dry_run` inputs. `run_target` can isolate either failing build, while `dry_run` suppresses release/state mutations but still builds and uploads artifacts. The default upstream ref is `main`; OpenAI Codex does not currently publish a `master` branch.

For a faster native Windows build on a developer machine, pass `-FastLocal` to
`scripts/sync-codex-windows-custom.ps1`. This reuses the development-profile
artifacts compiled by the required native tests. All test, package, and runtime
checks still run. The manifest records `build_profile: dev`, and the build-state
fingerprint separates it from release builds. The default and GitHub Actions
continue to use the optimized release profile.

Windows builds normalize SQLx migration files to CRLF, matching the bytes in
previous Windows custom releases regardless of the local Git `core.autocrlf`
setting. The checkout's local Git attributes preserve this format without
changing the upstream SQL. This prevents checksum mismatches when reopening a
home created by those releases; no user database or migration record is rewritten.

The optional [desktop browser bridge](docs/desktop-browser-bridge.md) lets
`codex-desktop` connect to a custom app server started by the Windows desktop
app. The desktop supplies the real browser permission service and retains its
signature, account, and browser-policy checks. The adapter uses an authenticated
loopback transport; it does not mint browser approvals. It is installed separately
and leaves the ordinary `codex` command unchanged. A live CLI smoke test opened,
inspected, and closed an Edge blank tab. In-app browser support additionally
depends on associating the CLI task with a desktop window.

For Edge without a desktop process, the separate
[standalone Edge profile](docs/standalone-edge-cli.md) installs `codex-edge`.
It runs the same custom CLI locally with a pinned Microsoft Playwright MCP
runtime over private STDIO, using the installed Edge browser in a sandboxed,
isolated automation context. The CLI keeps its existing login. Windows packages
include the runtime and installer, and gate packaging on real Edge interaction
and installer checks.

Windows builds also include a native [HarnessMM execution feature](docs/harnessmm.md)
for reusing literal terminal decisions at model-call boundaries. It defaults on;
an explicit `features.harnessmm=false` override disables it. The repository-owned
[HarnessMM Cue skill](skills/harnessmm-cue/SKILL.md) supports the natural request
"use the HarnessMM cue skill" after starting `codex` normally. Run
`scripts/Install-HarnessMmCue.ps1` once to install it in the user skills directory;
Windows packages also bundle that skill and installer under `codex-resources`.
The separate A/B workflow can omit the overlay for a matched control and never
publishes releases. The [real Actions-repair experiment](docs/harnessmm-experiment-20261102.md)
records both an unprompted run with no uptake and a guided run with actual native
substitutions; its measured savings should not be treated as a general guarantee.
The HarnessMM patch validates the upstream sampling-result fields before writing.
It supports the original result, the mailbox-preemption result, and the
`AssistantMessages` result that separates final answers from trailing commentary.
Reused terminal decisions set `mailbox_preempted` to `false` and leave both message
fields empty. Unknown result or message layouts stop before changing source;
regression tests type-check all supported initializers. The replay also validates the containing `run_sampling_request` return type.
Both the historical tuple and the December optional tuple are supported; a
successful reuse returns `Some` for the latter so upstream can distinguish it
from an interrupted attempt. Unknown return contracts fail before any source
writes. Rust regressions compile the complete generated return expression
against each exact upstream signature, including both December revisions that
failed the release build. A dedicated CI matrix applies and replays the patch
against historical source, the pinned failure revisions, and current upstream
`main`.

Release publishing is handled by [`scripts/publish-github-release.ps1`](scripts/publish-github-release.ps1) through the GitHub Releases API and the repo-scoped `GITHUB_TOKEN`.

Windows artifact upload, both release publications, and the successful-state
commit run before optional Cargo-cache saving. Cache restore is bounded to ten
minutes and saving to thirty minutes; cache failures are non-fatal and cancelled
runs do not start another save. The Windows job allows four hours, with a
three-hour build/package limit that leaves time for publication and cache
maintenance. Compiled outputs remain reusable within the current short-path
cache namespace; archives from the previous user-profile layout are not restored.

The Guardian compatibility matrix gives its native test step a separate
20-minute limit inside a 40-minute job. Cache restore and saving are optional,
bounded to five and ten minutes respectively, and saving runs after test evidence
is retained. A cache timeout is non-fatal and leaves the uploaded test evidence
available.

Windows packaging resolves ripgrep **before** Cargo tests and compilation. The
GitHub API request uses `GH_TOKEN` or `GITHUB_TOKEN` when provided; Actions passes
its repository token explicitly. Release downloads receive no bearer token.
Exactly one Windows asset and its published SHA-256 are required. Cached ZIPs
are rehashed before reuse, corrupt downloads cannot replace the packaged tool,
and the release manifest records the ripgrep version and archive/executable hashes.
This prevents an API rate limit discovered after a long successful Rust build
from being mistaken for a Windows source-patch failure.

For upstream packages declaring `--exec-server-bin`, Windows builds also compile
`codex-exec-server.exe`, supply it explicitly to the canonical builder, verify
its packaged hash and `execServer` manifest path, and run its standalone help
probe. Older package layouts remain supported. Both normal packaging and the
companion's legacy-package repair prohibit implicit Cargo compilation during
assembly, so a newly required input fails immediately instead of starting an
unplanned build. The companion also validates declared exec-server files.

## Automatic Windows custom version

[`scripts/Resolve-CodexCustomVersion.ps1`](scripts/Resolve-CodexCustomVersion.ps1)
reads the exact checkout before any version mutation. An explicit `rust-v` tag
(including alpha/RC tags) supplies its version base. Otherwise, a non-placeholder
Cargo workspace version supplies the base. Conflicting tag and workspace bases
fail the run.

For development sources whose workspace declares `0.0.0`, the resolver queries
the configured upstream remote for stable `rust-vMAJOR.MINOR.PATCH` tags, sorts
them numerically, and uses the next minor version with patch zero. Thus stable
`0.159.0` leads to `0.160.0-<timestamp>`; stable `0.160.2` leads to
`0.161.0-<timestamp>`; stable `1.0.0` leads to `1.1.0-<timestamp>`. Prereleases,
peeled annotated-tag rows, build metadata, unrelated tags, and historical
`0.0.<timestamp>` development tags cannot become the stable baseline. Discovery
errors, an empty stable-tag set, malformed workspace versions, and numeric
overflow stop the run instead of falling back to a stale hard-coded version.
The inferred next minor is a development version convention; a future major
release is taken from an explicit upstream version, not guessed.

The UTC timestamp remains twelve digits, preserving existing installer and
SemVer consumers. Both success and patch-failure manifests record the discovery
source, baseline stable tag, original workspace version, ref, and UTC time in
`version_resolution`. The highest stable tag can advance between builds of the
same placeholder source; the manifest records the baseline used for each build.
An unchanged source SHA skips only when the version base, target, and build-recipe
fingerprint also match a successful stored build. A new stable baseline or a
changed patch/package/runtime recipe therefore triggers a rebuild automatically.
Use `force` to rebuild an otherwise identical successful build.

The Windows compatibility workflow exercises the complete patch against the
historical supported source, the first failing source, the reviewed current
source, and live upstream `main`, on pull requests and every four hours. It
records the exact checked-out SHA and version decision. Reviewed snapshots keep
regressions reproducible while the live check exposes future drift. Unknown
source layouts still fail closed; passing source contracts does not replace
the native release build and packaged CLI runtime gates.

The October 7 upstream retained-context refactor mixed `ContentItem` expressions
with the newer `SectionContent` container and left one integration test calling
the renamed transcript API. A shared, guarded compatibility bridge fixes those
specific expressions for Windows and Linux. It accepts the reviewed old/fixed
forms, preserves source line endings, and rejects ambiguous changes before
writing. On Windows it participates in the complete source-patch transaction.
The October 27 layout moves `ContextProfile` from `src/profile.rs` to
`src/preparation/transcript.rs`. The bridge and transaction recognize exactly one
of those reviewed providers, reject missing or ambiguous providers before writes,
and preserve already-fixed source bytes. Contracts include the failing
`d93071fae87f` revision, the reviewed `cf2c04b325e1` revision, and live `main`.
Native Windows CI now compiles and runs the entire `codex-guardian-context` crate
against the failing pinned revision and live main. The release also runs those
tests before the larger request/dynamic-tool suites and bundles their result.
The complete Windows patch is also replayed against every source snapshot:
insertion/replacement helpers recognize existing edits at their expected anchors,
reject duplicate or misplaced edits, and leave already-patched source bytes
unchanged. This covers the metadata sanitizer as well as the sandbox entry guards.

The broader [Windows upstream contract audit](docs/windows-upstream-contract-audit.md)
documents each patch boundary, the changes it handles, its evidence, and the
changes that require review. The full Windows patch is planned against staged
source and committed only after every patch check passes. Native Cargo contract
tests must select and execute real tests; zero-test or ignored-test success is
rejected. Required package binaries are checked against their build-input hashes,
and expanded V8 checksum manifests remain valid only when the required artifacts
have unique verified entries.

## Local daemon removal and runtime checks

[`scripts/patch-codex-no-daemon.py`](scripts/patch-codex-no-daemon.py) is applied
to both custom targets. Local TUI startup always uses the embedded app server,
even when `daemon_auto_start` is enabled. Implicit socket discovery returns
without connecting to an existing daemon. Every public lifecycle and updater
entry point must retain its first-operation guard; the patch changes that guard
to reject the operation before it can create state, install a managed package,
start an updater, or alter an existing daemon. Historical command spellings
remain parseable and return an explicit disabled diagnostic. The internal
`--managed-daemon` worker is rejected too. Explicit `--remote` connections and
foreground `codex app-server` remain available.

The October 23 upstream logging API is supported without enabling managed log
workers: `maintain_stderr_log` rejects through the same first-operation lifecycle
guard, while the shared stderr writer remains available for foreground logging.
The socket-discovery test expectation supports both inline TUI tests and the
reviewed `lib_tests.rs` layout. Missing or ambiguous expectations, new public APIs,
and changed logging initializers fail before any source file is written. Both
reviewed upstream snapshots remain pinned in the compatibility matrix.

The Windows release builds on **`windows-2025`**, and Linux i686 builds on
**`ubuntu-24.04`**. Windows is built natively with MSVC, not through WSL.
The release checks all existing Windows permission, OAuth, metadata, debug,
package and dynamic-tool contracts, then runs the real default TUI in a
pseudoterminal. A local Responses fixture must receive `hi` and return
`DAEMON_FREE_HI_OK`, with no daemon state created. This offline fixture is
distinct from an authenticated live-service smoke test.

```powershell
python scripts/test-no-daemon-patch.py
python scripts/test-no-daemon-runtime.py --codex <fresh-codex-binary> --output out/no-daemon-checks.json
```

Windows interactive testing requires `pywinpty`; Linux uses the standard-library
PTY implementation. The fixture creates and removes its own isolated home and
workspace. It never uses the user's credentials. Unrelated plugin downloads are
disabled in this fixture, while `daemon_auto_start = true` and the normal local
TUI path remain under test. Shutdown first requests `/exit`, waits for the owned
terminal to exit, then retries transient Windows cleanup locks for at most ten
seconds. Permanent cleanup errors still fail the run. The JSON report preserves
the smoke result and cleanup error separately, and Actions uploads diagnostic
reports even when packaging fails.

## Historical daemon fixture

The following checks apply only to the pinned pre-removal CLI fixture. Fresh
releases pass `--require-no-daemon` and must reject daemon operations at every
privilege level.

The packaged CLI probe (`scripts/test-windows-cli-runtime.py`) queries the real
Windows `TOKEN_ELEVATION`, matching the daemon's own security check. GitHub-hosted
Windows jobs run as administrators with UAC disabled, so daemon startup must be
rejected there; a failed launch is only accepted when its error is the exact
upstream non-elevated-terminal diagnostic and a subsequent stop confirms that no
daemon is running. Unrelated launch failures and unexpected elevated success
still fail the release. No application security guard is patched out.

Non-elevated runs continue to exercise startup, managed-package path containment,
exact executable SHA-256, running version and shutdown. `runtime-checks.json`
records `daemonProbe.tokenElevated`, `mode` and `lifecycleExercised`, so an elevated
rejection check is never reported as a successful startup/shutdown test. To
require full lifecycle coverage, run from a normal (not Administrator) terminal:

```powershell
python scripts/test-windows-cli-runtime.py --package <package-directory> --source-root <upstream-checkout> --require-visible-debug --require-daemon-lifecycle --output out/runtime-checks-user.json
```

The probe uses a disposable `CODEX_HOME` without the user's credentials; updater
and remote control are disabled. Fast regression contracts for both privilege
branches and token-query failures run before the release build and on pull
requests:

```powershell
python scripts/test-windows-cli-runtime-contracts.py
```

The pull-request workflow also runs the real probe against a SHA-256-pinned
published Windows CLI fixture, repackaged with the canonical upstream generator.
Its JSON evidence is uploaded as `windows-runtime-fixture-report`. That historical
fixture predates visible debug commands, so only the fresh release build requires
`--require-visible-debug`; the fixture does not replace the release smoke test.
