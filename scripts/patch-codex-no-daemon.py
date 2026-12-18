"""Disable the shared local daemon without changing the embedded/remote app-server API.

Validate the complete source contract before writing any file. Retain upstream
command parsing so old launchers receive a useful error instead of starting a
daemon or silently changing an existing managed installation.
"""

import argparse
from pathlib import Path
import re


ERROR = "The local daemon is disabled in this custom build; run codex directly."
MARKER = "// codex-cli-sync: local sessions use the embedded app server."
CONSTANT = "pub const LOCAL_DAEMON_ENABLED: bool = false;"
PUBLIC_EXPORTS = {
    "pubusebackend::windows::DetachedLaunchRestricted;",
    "pubuselaunch::restart_with_features;",
    "pubuselaunch::start_with_features;",
    "pubuseprepare_install::InstallRequest;",
    "pubuseprepare_install::update_from_cli;",
    "pubmodtelemetry;",
    "pubusebackend::BackendKind;",
}
STDERR_EXPORT = "pubusebackend::stderr_log::stderr_writer;"
CLASSIFIED_START_EXPORT = "pubuselaunch::start_with_features_classified;"
UPDATE_LOOP = "codex-rs/app-server-daemon/src/update_loop.rs"
UPDATE_EXPORTS = {"pubuseupdate_loop::CliUpdate;", "pubuseupdate_loop::request_background_update_check;"}
OPTIONAL_PUBLIC_EXPORTS = {"pubusebackend::windows::is_elevated;", STDERR_EXPORT, CLASSIFIED_START_EXPORT}


def replace_once(text, before, after, description):
    if text.count(after) == 1 and before not in text.replace(after, ""):
        return text
    if text.count(before) != 1 or after in text:
        raise ValueError(f"Unsupported upstream source: {description}")
    return text.replace(before, after, 1)


def check_entry_guard(text, name):
    classify = r'(?:\.map_err\(StartError::at\("preflight"\)\))?' if name == "start_with_features_classified" else ""
    pattern = (rf"pub (?:async )?fn {name}\([^{{]*?\) -> [^{{]+\{{\s*"
               rf"(?:crate::)?ensure_supported_platform\(\){classify}\?;")
    if len(re.findall(pattern, text)) != 1:
        raise ValueError(f"Daemon entry point lost its first-operation guard: {name}")


def patch_interactive_launch(text):
    headers = re.findall(
        r"^async fn run_interactive_tui\([^{};]*\) -> std::io::Result<AppExitInfo> \{\n",
        text, re.M)
    if len(headers) != 1:
        raise ValueError("Unsupported upstream source: interactive local launch function")
    header = headers[0]
    insertion = (f'    {MARKER}\n'
                 '    if remote.is_none() {\n'
                 '        interactive.no_daemon = true;\n'
                 '        interactive.daemon_cli_executable = None;\n'
                 '    }\n')
    # Upstream removed the agents-overview rejection and flattened the remote
    # conflict check. Keep that validation intact in both reviewed layouts.
    layouts = [header + guard for guard in (
        '    if interactive.no_daemon {',
        '    if interactive.no_daemon && remote.is_some() {',
    )]
    candidates = [(before, before.replace(header, header + insertion, 1)) for before in layouts]
    matches = [(before, after) for before, after in candidates if before in text or after in text]
    if len(matches) != 1:
        raise ValueError("Unsupported upstream source: interactive local launch prologue")
    before, after = matches[0]
    if text.count(MARKER) != int(after in text):
        raise ValueError("Unsupported upstream source: interactive local launch marker")
    return replace_once(text, before, after, "interactive local launch")


def patch_background_updates(text):
    # The CLI's own upgrade must still succeed. Report no eligible daemon before
    # looking up its installation, settings, or update policy.
    before = ("    pub async fn pending() -> Result<Option<Self>> {\n"
              "        let daemon = Daemon::from_environment();")
    after = before.replace("        let daemon", "        if !crate::LOCAL_DAEMON_ENABLED {\n"
                           "            return Ok(None);\n        }\n        let daemon")
    text = replace_once(text, before, after, "pending CLI daemon update")
    for name, before in (
        ("run", "    pub async fn run(self, factory: HttpClientFactory) -> Result<Option<crate::UpdateOutput>> {\n"
                "        let http ="),
        ("request_background_update_check",
         "pub async fn request_background_update_check(shutdown: impl Future<Output = ()>) -> Result<()> {\n"
         "    request_background_update_check_for(&Daemon::from_environment()?, shutdown).await\n}"),
    ):
        indent = "        " if name == "run" else "    "
        after = before.replace("{\n", "{\n" + indent + "crate::ensure_supported_platform()?;\n", 1)
        text = replace_once(text, before, after, name)
        check_entry_guard(text, name)
    return text


def patched_sources(sources):
    result = dict(sources)
    daemon = "codex-rs/app-server-daemon/src/lib.rs"
    exports = re.findall(r"^\s*pub\s+(?:use|mod)\b[^;]*;", sources[daemon], re.M)
    normalized = [re.sub(r"\s+", "", item) for item in exports]
    if (set(normalized) - OPTIONAL_PUBLIC_EXPORTS not in (PUBLIC_EXPORTS, PUBLIC_EXPORTS | UPDATE_EXPORTS)
            or len(normalized) != len(set(normalized))):
        raise ValueError("Daemon public exports changed; review new modules and re-exported entry points")
    public_entries = {
        daemon: {"probe_app_server_version", "run", "bootstrap", "ensure_remote_control_ready",
                 "enable_remote_control_on_socket", "start_remote_control_pairing", "set_remote_control",
                 "run_pid_update_loop", "update"},
        "codex-rs/app-server-daemon/src/launch.rs": {"start_with_features", "restart_with_features"},
        "codex-rs/app-server-daemon/src/prepare_install.rs": {"update_from_cli"},
    }
    if UPDATE_EXPORTS.issubset(normalized):
        if UPDATE_LOOP not in sources:
            raise ValueError("Missing daemon update loop source")
        public_entries[UPDATE_LOOP] = {"pending", "run", "request_background_update_check"}
        result[UPDATE_LOOP] = patch_background_updates(sources[UPDATE_LOOP])
    launch = "codex-rs/app-server-daemon/src/launch.rs"
    if CLASSIFIED_START_EXPORT in normalized:
        public_entries[launch].add("start_with_features_classified")
        # Upstream routes the legacy API through a typed startup-error wrapper.
        # Guard both public APIs before any daemon state can be touched.
        call = "start_with_features_classified(features)"
        if "start_with_saved_features(" in result[launch]:
            call = "start_with_saved_features(features, Caller::FeatureAwareCommand)"
            before = ('pub async fn start_with_features_classified(\n'
                      '    features: &BTreeMap<String, bool>,\n'
                      ') -> Result<LifecycleOutput, StartError> {\n'
                      '    start_with_saved_features(features, Caller::TuiAutoStart).await\n}')
            after = before.replace('    start_with_saved_features(',
                                   '    ensure_supported_platform().map_err(StartError::at("preflight"))?;\n'
                                   '    start_with_saved_features(')
            result[launch] = replace_once(result[launch], before, after, "classified TUI daemon start wrapper")
        before = ('pub async fn start_with_features(features: &BTreeMap<String, bool>) -> Result<LifecycleOutput> {\n'
                  f'    {call}\n'
                  '        .await\n'
                  '        .map_err(|err| err.error)\n}')
        after = before.replace(f'    {call}', f'    ensure_supported_platform()?;\n    {call}', 1)
        result[launch] = replace_once(result[launch], before, after, "classified daemon start wrapper")
    if STDERR_EXPORT in normalized:
        public_entries[daemon].add("maintain_stderr_log")
        # The writer itself falls back to ordinary stderr. Only the managed-log
        # initializer creates state or starts a worker, so reject it first.
        before = ('pub fn maintain_stderr_log() -> Result<()> {\n'
                  '    backend::stderr_log::start(\n'
                  '        Daemon::from_environment()?\n'
                  '            .pid_file\n'
                  '            .with_extension("stderr.log"),\n'
                  '    );\n    Ok(())\n}')
        after = before.replace('    backend::stderr_log::start(',
                               '    ensure_supported_platform()?;\n    backend::stderr_log::start(', 1)
        result[daemon] = replace_once(result[daemon], before, after, "managed stderr initializer")
        check_entry_guard(result[daemon], "maintain_stderr_log")
    if re.search(r"^[ \t]*pub async fn ensure_updates_allowed\(", sources[daemon], re.M):
        public_entries[daemon].add("ensure_updates_allowed")
        # The TUI checks this policy before calling update(). Reject it before
        # resolving daemon paths or loading managed requirements.
        before = ('pub async fn ensure_updates_allowed() -> Result<()> {\n'
                  '    update_policy::ensure_allowed(&Daemon::from_environment()?).await\n'
                  '}')
        after = before.replace('    update_policy::ensure_allowed(',
                               '    ensure_supported_platform()?;\n    update_policy::ensure_allowed(', 1)
        result[daemon] = replace_once(result[daemon], before, after, "daemon update policy check")
    for path, expected in public_entries.items():
        entries = re.findall(r"^[ \t]*pub (?:async )?fn ([a-z_]+)\(", sources[path], re.M)
        found = set(entries)
        if found != expected or len(entries) != len(expected):
            raise ValueError(f"Daemon public entry points changed in {path}: {sorted(found ^ expected)}")
    for name in ("run", "bootstrap", "ensure_remote_control_ready", "enable_remote_control_on_socket",
                 "start_remote_control_pairing", "set_remote_control", "run_pid_update_loop", "update"):
        check_entry_guard(result[daemon], name)
    for name in public_entries[launch]:
        check_entry_guard(result[launch], name)
    check_entry_guard(sources["codex-rs/app-server-daemon/src/prepare_install.rs"], "update_from_cli")
    before = '#[cfg(any(unix, windows))]\nfn ensure_supported_platform() -> Result<()> {\n    Ok(())\n}'
    after = (f'/// Whether this build supports a shared local daemon.\n{CONSTANT}\n\n'
             '#[cfg(any(unix, windows))]\nfn ensure_supported_platform() -> Result<()> {\n'
             f'    Err(anyhow!(\n        "{ERROR}"\n    ))\n}}')
    result[daemon] = replace_once(result[daemon], before, after, "daemon lifecycle guard")

    cli = "codex-rs/cli/src/main.rs"
    result[cli] = patch_interactive_launch(result[cli])
    before = "        Some(Subcommand::AppServer(app_server_cli)) => {\n            let AppServerCommand {"
    after = ("        Some(Subcommand::AppServer(app_server_cli)) => {\n"
             "            if app_server_cli.managed_daemon {\n"
             f'                anyhow::bail!(\n                    "{ERROR}"\n                );\n'
             "            }\n            let AppServerCommand {")
    result[cli] = replace_once(result[cli], before, after, "managed daemon worker")

    startup = "codex-rs/tui/src/startup_orchestration.rs"
    # Keep the override at function entry in both the original and cloud-aware TUI.
    header = ') -> std::io::Result<AppExitInfo> {\n'
    first = '    if cli.no_daemon && explicit_remote_endpoint.is_some() {'
    cloud = '    cli.cloud\n        .validate(\n'
    if cloud in result[startup]:
        first = cloud
    before = header + first
    after = header + f'    {MARKER}\n    cli.no_daemon |= explicit_remote_endpoint.is_none();\n' + first
    result[startup] = replace_once(result[startup], before, after, "standalone TUI local launch")

    tui = "codex-rs/tui/src/lib.rs"
    before = "async fn maybe_probe_default_daemon_socket(codex_home: &Path) -> Option<AbsolutePathBuf> {\n"
    after = (before + '    if !codex_app_server_daemon::LOCAL_DAEMON_ENABLED {\n'
             '        return None;\n    }\n')
    result[tui] = replace_once(result[tui], before, after, "implicit daemon socket discovery")
    # Upstream moved the inline TUI tests into lib_tests.rs. Require exactly one
    # reviewed expectation across both layouts, including already-patched text.
    expectation = re.compile(
        r"^([ \t]*)let expected(?: = Some\(socket_path\)|: Option<AbsolutePathBuf> = None);$", re.M)
    candidates = [(path, match) for path in (tui, *OPTIONAL_FILES)
                  for match in expectation.finditer(result.get(path, ""))]
    if len(candidates) != 1:
        raise ValueError("Unsupported upstream source: existing socket discovery regression expectation")
    path, match = candidates[0]
    result[path] = (result[path][:match.start()] + match[1]
                    + "let expected: Option<AbsolutePathBuf> = None;" + result[path][match.end():])
    return result


FILES = (
    "codex-rs/app-server-daemon/src/lib.rs",
    "codex-rs/app-server-daemon/src/launch.rs",
    "codex-rs/app-server-daemon/src/prepare_install.rs",
    "codex-rs/cli/src/main.rs",
    "codex-rs/tui/src/startup_orchestration.rs",
    "codex-rs/tui/src/lib.rs",
)
OPTIONAL_FILES = ("codex-rs/tui/src/lib_tests.rs",)


def patch(root):
    names = (*FILES, *(name for name in (*OPTIONAL_FILES, UPDATE_LOOP) if (root / name).is_file()))
    raw = {name: (root / name).read_bytes() for name in names}
    original = {name: data.decode("utf-8").replace("\r\n", "\n") for name, data in raw.items()}
    changed = patched_sources(original)
    for name, text in changed.items():
        if text != original[name]:
            newline = "\r\n" if b"\r\n" in raw[name] else "\n"
            (root / name).write_bytes(text.replace("\n", newline).encode("utf-8"))
    print("Local daemon disabled: embedded local startup, no implicit socket attachment, lifecycle/updater rejected.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    patch(parser.parse_args().source_root.resolve())
