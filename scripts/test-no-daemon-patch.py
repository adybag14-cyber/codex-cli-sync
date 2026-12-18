"""Patcher regression contracts; optionally exercise the exact checked-out source."""

import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("patcher", Path(__file__).with_name("patch-codex-no-daemon.py"))
patcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(patcher)


def fixture():
    def entry(name):
        return f"pub async fn {name}() -> Result<()> {{\n    ensure_supported_platform()?;\n    original().await\n}}\n"
    return dict(zip(patcher.FILES, (
        "\n".join(export.replace('pubuse', 'pub use ').replace('pubmod', 'pub mod ') for export in sorted(patcher.PUBLIC_EXPORTS)) + "\n"
        + "".join(entry(n) for n in ("probe_app_server_version", "run", "bootstrap", "ensure_remote_control_ready",
                                  "enable_remote_control_on_socket", "start_remote_control_pairing",
                                  "set_remote_control", "run_pid_update_loop", "update"))
        + '#[cfg(any(unix, windows))]\nfn ensure_supported_platform() -> Result<()> {\n    Ok(())\n}',
        entry("start_with_features") + entry("restart_with_features"),
        entry("update_from_cli"),
        'async fn run_interactive_tui() -> std::io::Result<AppExitInfo> {\n    if interactive.no_daemon {\n    }\n}\n'
        '        Some(Subcommand::AppServer(app_server_cli)) => {\n            let AppServerCommand {\n',
        'async fn run_main_inner() -> std::io::Result<AppExitInfo> {\n    if cli.no_daemon && explicit_remote_endpoint.is_some() {\n    }\n}\n',
        'async fn maybe_probe_default_daemon_socket(codex_home: &Path) -> Option<AbsolutePathBuf> {\n    original().await\n}\n'
        '        let expected = Some(socket_path);\n',
    )))


def current_fixture():
    values = fixture()
    values[patcher.FILES[0]] += '''
pub use backend::stderr_log::stderr_writer;
pub fn maintain_stderr_log() -> Result<()> {
    backend::stderr_log::start(
        Daemon::from_environment()?
            .pid_file
            .with_extension("stderr.log"),
    );
    Ok(())
}
'''
    values[patcher.FILES[-1]] = values[patcher.FILES[-1]].replace(
        "        let expected = Some(socket_path);\n", "")
    values[patcher.OPTIONAL_FILES[0]] = "    let expected = Some(socket_path);\n"
    return values


def remote_guard_fixture():
    values = current_fixture()
    values[patcher.FILES[3]] = values[patcher.FILES[3]].replace(
        '    if interactive.no_daemon {\n    }',
        '    if interactive.no_daemon && remote.is_some() {\n'
        '        return Ok(AppExitInfo::fatal("--no-daemon cannot be used with --remote."));\n'
        '    }')
    return values


def classified_start_fixture():
    values = remote_guard_fixture()
    values[patcher.FILES[0]] += "\npub use launch::start_with_features_classified;\n"
    values[patcher.FILES[1]] = '''pub async fn start_with_features(features: &BTreeMap<String, bool>) -> Result<LifecycleOutput> {
    start_with_features_classified(features)
        .await
        .map_err(|err| err.error)
}

pub async fn start_with_features_classified(
    features: &BTreeMap<String, bool>,
) -> Result<LifecycleOutput, StartError> {
    ensure_supported_platform()?;
    let mut daemon = Daemon::from_environment()?;
    original(daemon, features).await
}

pub async fn restart_with_features(features: &BTreeMap<String, bool>) -> Result<LifecycleOutput> {
    ensure_supported_platform()?;
    original(features).await
}
'''
    return values


def saved_features_fixture():
    values = classified_start_fixture()
    daemon, launch = patcher.FILES[:2]
    values[daemon] += ("pub use update_loop::CliUpdate;\n"
                       "pub use update_loop::request_background_update_check;\n")
    values[launch] = values[launch].replace(
        "    start_with_features_classified(features)",
        "    start_with_saved_features(features, Caller::FeatureAwareCommand)").replace(
        "    ensure_supported_platform()?;\n    let mut daemon = Daemon::from_environment()?;\n"
        "    original(daemon, features).await",
        "    start_with_saved_features(features, Caller::TuiAutoStart).await")
    values[patcher.UPDATE_LOOP] = """pub struct CliUpdate(Daemon);
impl CliUpdate {
    pub async fn pending() -> Result<Option<Self>> {
        let daemon = Daemon::from_environment();
        original(daemon).await
    }
    pub async fn run(self, factory: HttpClientFactory) -> Result<Option<crate::UpdateOutput>> {
        let http = factory;
        original(http).await
    }
}
pub async fn request_background_update_check(shutdown: impl Future<Output = ()>) -> Result<()> {
    request_background_update_check_for(&Daemon::from_environment()?, shutdown).await
}
"""
    return values


class Contracts(unittest.TestCase):
    def test_standalone_tui_preserves_cloud_validation_and_remote_conflict(self):
        values = current_fixture()
        startup = patcher.FILES[4]
        conflict = "    if cli.no_daemon && explicit_remote_endpoint.is_some() {"
        validation = "    cli.cloud\n        .validate(\n            &cli.shared,\n        )?;\n"
        values[startup] = values[startup].replace(conflict, validation + conflict)
        patched = patcher.patched_sources(values)
        self.assertIn("cli.no_daemon |= explicit_remote_endpoint.is_none();\n" + validation + conflict,
                      patched[startup])
        self.assertEqual(patched, patcher.patched_sources(patched))

    def test_classified_start_accepts_only_reviewed_preflight_mapping(self):
        values = classified_start_fixture()
        launch = patcher.FILES[1]
        preflight = 'ensure_supported_platform().map_err(StartError::at("preflight"))?;'
        values[launch] = values[launch].replace("ensure_supported_platform()?;", preflight, 1)
        patched = patcher.patched_sources(values)
        self.assertIn(preflight, patched[launch])
        self.assertEqual(patched, patcher.patched_sources(patched))
        for drift in (preflight.replace("preflight", "environment"), "create_state();\n    " + preflight):
            with self.subTest(drift=drift), self.assertRaisesRegex(ValueError, "first-operation guard"):
                patcher.patched_sources({**values, launch: values[launch].replace(preflight, drift)})

    def test_reviewed_launch_layouts_preserve_remote_validation_and_replay(self):
        for make_fixture in (fixture, remote_guard_fixture, classified_start_fixture, saved_features_fixture):
            for newline in ("\n", "\r\n"):
                with self.subTest(layout=make_fixture.__name__, newline=newline), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    values = make_fixture()
                    for name, text in values.items():
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_bytes(text.replace("\n", newline).encode())
                    patcher.patch(root)
                    first = {name: (root / name).read_bytes() for name in values}
                    cli = first[patcher.FILES[3]].decode().replace("\r\n", "\n")
                    insertion = (f'    {patcher.MARKER}\n'
                                 '    if remote.is_none() {\n'
                                 '        interactive.no_daemon = true;\n'
                                 '        interactive.daemon_cli_executable = None;\n'
                                 '    }\n')
                    self.assertIn('-> std::io::Result<AppExitInfo> {\n' + insertion, cli)
                    original_tail = values[patcher.FILES[3]].split('    if interactive.no_daemon', 1)[1]
                    self.assertIn('    if interactive.no_daemon' + original_tail.split(
                        '        Some(Subcommand::AppServer', 1)[0], cli)
                    launch = first[patcher.FILES[1]].decode().replace("\r\n", "\n")
                    patcher.check_entry_guard(launch, "start_with_features")
                    if make_fixture in (classified_start_fixture, saved_features_fixture):
                        patcher.check_entry_guard(launch, "start_with_features_classified")
                        self.assertIn('        .map_err(|err| err.error)', launch)
                    patcher.patch(root)
                    self.assertEqual(first, {name: (root / name).read_bytes() for name in values})
                    if newline == "\r\n":
                        self.assertTrue(all(b"\n" not in value.replace(b"\r\n", b"") for value in first.values()))

    def test_background_updates_stop_before_daemon_access(self):
        values = saved_features_fixture()
        daemon, launch = patcher.FILES[:2]
        update = patcher.UPDATE_LOOP
        patched = patcher.patched_sources(values)
        self.assertIn("pub async fn pending() -> Result<Option<Self>> {\n"
                      "        if !crate::LOCAL_DAEMON_ENABLED {\n            return Ok(None);\n        }\n"
                      "        let daemon = Daemon::from_environment();", patched[update])
        for name in ("run", "request_background_update_check"):
            patcher.check_entry_guard(patched[update], name)
        for path, anchor in ((daemon, "pub use update_loop::CliUpdate;"),
                             (launch, "Caller::TuiAutoStart"),
                             (launch, "Caller::FeatureAwareCommand"),
                             (update, "let daemon = Daemon::from_environment();"),
                             (update, "let http ="),
                             (update, "request_background_update_check_for(")):
            with self.subTest(anchor=anchor), self.assertRaises(ValueError):
                patcher.patched_sources({**values, path: values[path].replace(anchor, "unreviewed(); " + anchor)})
        with self.assertRaisesRegex(ValueError, "public entry points changed"):
            patcher.patched_sources({**values, update: values[update] + "pub fn install() {}\n"})

    def test_classified_start_drift_never_partially_writes(self):
        for drift in ("missing-export", "duplicate-export", "missing-entry", "missing-guard",
                      "early-side-effect", "wrapper-side-effect", "changed-wrapper"):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = classified_start_fixture()
                daemon, launch = patcher.FILES[:2]
                if drift == "missing-export":
                    values[daemon] = values[daemon].replace("pub use launch::start_with_features_classified;", "")
                elif drift == "duplicate-export":
                    values[daemon] += "\npub use launch::start_with_features_classified;\n"
                elif drift == "missing-entry":
                    values[launch] = values[launch].replace("pub async fn start_with_features_classified(",
                                                          "async fn start_with_features_classified(")
                elif drift in ("missing-guard", "early-side-effect"):
                    replacement = "" if drift == "missing-guard" else "    create_state();\n    ensure_supported_platform()?;\n"
                    values[launch] = values[launch].replace("    ensure_supported_platform()?;\n", replacement, 1)
                elif drift == "wrapper-side-effect":
                    values[launch] = values[launch].replace("    start_with_features_classified(features)",
                                                          "    create_state();\n    start_with_features_classified(features)", 1)
                else:
                    values[launch] = values[launch].replace(".map_err(|err| err.error)", ".map_err(convert_error)")
                for name, text in values.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(text.encode())
                before = {name: (root / name).read_bytes() for name in values}
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(before, {name: (root / name).read_bytes() for name in values})

    def test_launch_drift_never_partially_writes(self):
        for make_fixture in (fixture, remote_guard_fixture):
            for drift in ("renamed-function", "unknown-condition", "early-side-effect",
                          "duplicate-function", "mixed-layouts", "misplaced-marker", "duplicate-marker"):
                with self.subTest(layout=make_fixture.__name__, drift=drift), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    values = make_fixture()
                    cli = patcher.FILES[3]
                    if drift == "renamed-function":
                        values[cli] = values[cli].replace("run_interactive_tui", "other_tui")
                    elif drift == "unknown-condition":
                        values[cli] = values[cli].replace("if interactive.no_daemon", "if interactive.managed_daemon")
                    elif drift == "early-side-effect":
                        values[cli] = values[cli].replace("    if interactive.no_daemon", "    start_daemon();\n    if interactive.no_daemon")
                    elif drift == "duplicate-function":
                        values[cli] *= 2
                    elif drift == "mixed-layouts":
                        other = remote_guard_fixture if make_fixture is fixture else fixture
                        values[cli] += other()[cli]
                    elif drift == "misplaced-marker":
                        values[cli] += "\n" + patcher.MARKER + "\n"
                    else:
                        values = patcher.patched_sources(values)
                        values[cli] += "\n" + patcher.MARKER + "\n"
                    for name, text in values.items():
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_bytes(text.encode())
                    before = {name: (root / name).read_bytes() for name in values}
                    with self.assertRaisesRegex(ValueError, "interactive local launch"):
                        patcher.patch(root)
                    self.assertEqual(before, {name: (root / name).read_bytes() for name in values})

    def test_repeat_application_preserves_bytes_and_line_endings(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name, text in fixture().items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(text.replace("\n", newline).encode())
                patcher.patch(root)
                first = {name: (root / name).read_bytes() for name in patcher.FILES}
                patcher.patch(root)
                self.assertEqual(first, {name: (root / name).read_bytes() for name in patcher.FILES})
                if newline == "\r\n":
                    self.assertTrue(all(b"\n" not in value.replace(b"\r\n", b"") for value in first.values()))

    def test_missing_source_anchor_never_partially_writes(self):
        for broken in patcher.FILES:
            with self.subTest(file=broken), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = fixture()
                values[broken] = "upstream changed\n"
                for name, text in values.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text, encoding="utf-8")
                before = {name: (root / name).read_bytes() for name in patcher.FILES}
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(before, {name: (root / name).read_bytes() for name in patcher.FILES})

    def test_managed_logging_is_guarded_and_moved_tests_are_updated(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = current_fixture()
                for name, text in values.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(text.replace("\n", newline).encode())
                patcher.patch(root)
                first = {name: (root / name).read_bytes() for name in values}
                daemon = first[patcher.FILES[0]].decode().replace("\r\n", "\n")
                self.assertIn("pub fn maintain_stderr_log() -> Result<()> {\n    ensure_supported_platform()?;", daemon)
                self.assertIn("pub use backend::stderr_log::stderr_writer;", daemon)
                self.assertEqual(first[patcher.OPTIONAL_FILES[0]].decode(),
                                 "    let expected: Option<AbsolutePathBuf> = None;" + newline)
                patcher.patch(root)
                self.assertEqual(first, {name: (root / name).read_bytes() for name in values})
                if newline == "\r\n":
                    self.assertTrue(all(b"\n" not in value.replace(b"\r\n", b"") for value in first.values()))

    def test_current_layout_drift_never_partially_writes(self):
        for drift in ("logging-side-effect", "missing-export", "missing-initializer", "missing-expectation",
                      "duplicate-expectation", "ambiguous-test-layout"):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                values = current_fixture()
                daemon = patcher.FILES[0]
                tests = patcher.OPTIONAL_FILES[0]
                if drift == "logging-side-effect":
                    values[daemon] = values[daemon].replace("    backend::stderr_log::start(",
                                                          "    create_state();\n    backend::stderr_log::start(")
                elif drift == "missing-export":
                    values[daemon] = values[daemon].replace("pub use backend::stderr_log::stderr_writer;", "")
                elif drift == "missing-initializer":
                    values[daemon] = values[daemon].replace("pub fn maintain_stderr_log()", "fn maintain_stderr_log()")
                elif drift == "missing-expectation":
                    values[tests] = "upstream changed\n"
                elif drift == "duplicate-expectation":
                    values[tests] *= 2
                else:
                    values[patcher.FILES[-1]] += "        let expected = Some(socket_path);\n"
                for name, text in values.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(text.encode())
                before = {name: (root / name).read_bytes() for name in values}
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(before, {name: (root / name).read_bytes() for name in values})

    def test_daemon_update_policy_is_guarded_before_loading_requirements(self):
        values = classified_start_fixture()
        daemon = patcher.FILES[0]
        signature = "pub async fn ensure_updates_allowed() -> Result<()> {\n"
        body = "    update_policy::ensure_allowed(&Daemon::from_environment()?).await\n}\n"
        values[daemon] += "\n" + signature + body

        patched = patcher.patched_sources(values)
        self.assertIn(signature + "    ensure_supported_platform()?;\n" + body, patched[daemon])
        self.assertEqual(patched, patcher.patched_sources(patched))

        values[daemon] = values[daemon].replace(signature, signature + "    create_state();\n")
        with self.assertRaisesRegex(ValueError, "daemon update policy check"):
            patcher.patched_sources(values)

    def test_lifecycle_side_effect_before_guard_is_rejected(self):
        values = fixture()
        values[patcher.FILES[0]] = values[patcher.FILES[0]].replace(
            "pub async fn run() -> Result<()> {\n    ensure_supported_platform()?;",
            "pub async fn run() -> Result<()> {\n    create_state();\n    ensure_supported_platform()?;", 1)
        with self.assertRaisesRegex(ValueError, "first-operation guard: run"):
            patcher.patched_sources(values)

    def test_new_unreviewed_public_entry_is_rejected(self):
        values = fixture()
        values[patcher.FILES[0]] += "\npub async fn new_start() -> Result<()> { start().await }\n"
        with self.assertRaisesRegex(ValueError, "public entry points changed"):
            patcher.patched_sources(values)

    def test_duplicate_anchor_is_rejected(self):
        values = fixture()
        values[patcher.FILES[-1]] *= 2
        with self.assertRaises(ValueError):
            patcher.patched_sources(values)

    def test_new_public_module_or_reexport_is_rejected(self):
        for export in ("pub mod automatic_start;", "pub use launch::unguarded_start;", "pub use launch::*;"):
            with self.subTest(export=export):
                values = fixture()
                values[patcher.FILES[0]] += "\n" + export
                with self.assertRaisesRegex(ValueError, "public exports changed"):
                    patcher.patched_sources(values)

    def test_indented_or_duplicate_public_entry_is_rejected(self):
        for declaration in ("    pub fn unreviewed() {}", "pub async fn run() -> Result<()> { ensure_supported_platform()?; }"):
            with self.subTest(declaration=declaration):
                values = fixture()
                values[patcher.FILES[0]] += "\n" + declaration
                with self.assertRaisesRegex(ValueError, "public entry points changed"):
                    patcher.patched_sources(values)


if __name__ == "__main__":
    unittest.main()
