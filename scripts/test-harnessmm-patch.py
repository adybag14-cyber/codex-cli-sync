"""Source transaction contracts, including exact upstream replay when supplied."""
import argparse
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("patcher", Path(__file__).with_name("patch-codex-harnessmm.py"))
patcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(patcher)
SOURCE = None
LEGACY_FIELDS = "needs_follow_up: bool, last_agent_message: Option<String>,"
CURRENT_FIELDS = "needs_follow_up: bool, mailbox_preempted: bool, last_agent_message: Option<String>,"
MESSAGE_FIELDS = "needs_follow_up: bool, mailbox_preempted: bool, last_agent_message: AssistantMessages,"
WORKER_STOP_FIELDS = "worker_self_stop: bool, " + MESSAGE_FIELDS
LINEAGE_FIELDS = "lineage: Option<SampleResult>, " + WORKER_STOP_FIELDS
MESSAGE_DEFINITION = "struct AssistantMessages { final_answer: Option<String>, trailing_commentary: Option<String>, }"
DIRECT_RETURN = "CodexResult<(SamplingRequestResult, Vec<String>)>"
OPTIONAL_RETURN = "CodexResult<Option<(SamplingRequestResult, Vec<String>)>>"
FEATURE_SPEC = "struct FeatureSpec { pub id: Feature, pub key: &'static str, pub stage: Stage, pub default_enabled: bool, }"


def sampling_signature(result_type):
    return f"async fn run_sampling_request() -> {result_type} {{}}\n"


def compile_replay(definition, result_type, after, root):
    # Compile the full emitted return against the containing function's contract.
    # Checking only SamplingRequestResult misses tuple/Option wrapper regressions.
    expression = re.search(r"\breturn (Ok\([^\n]+\));", after).group(1)
    source = root / "replay.rs"
    source.write_text("#![allow(dead_code)]\ntype CodexResult<T> = Result<T, ()>;\nenum SampleResult {}\n"
                      + definition + f"\nfn replay() -> {result_type} {{ {expression} }}\n")
    return subprocess.run(["rustc", "--crate-type", "lib", "--emit=metadata", "-o",
                           str(root / "replay.rmeta"), str(source)],
                          capture_output=True, text=True, timeout=60)


def populate(root, newline="\n"):
    executor = root / patcher.EXECUTOR_SOURCE
    executor.parent.mkdir(parents=True, exist_ok=True)
    executor.write_bytes((SOURCE / patcher.EXECUTOR_SOURCE).read_bytes() if SOURCE else patcher.LEGACY_HANDLE.encode())
    patched_source = SOURCE is not None and (SOURCE / patcher.MODULE).exists()
    if patched_source and (SOURCE / patcher.MODULE).read_bytes() != patcher.module_bytes(SOURCE):
        raise ValueError('Source contains a different HarnessMM implementation')
    for relative, edits in patcher.EDITS.items():
        value = (SOURCE / relative).read_bytes().decode().replace("\r\n", "\n") if SOURCE else "\n".join(before for before, _ in edits) + "\n"
        if not SOURCE and relative == patcher.TURN_SOURCE:
            value += "struct SamplingRequestResult { " + LEGACY_FIELDS + " }\n"
            value += sampling_signature(DIRECT_RETURN)
        if not SOURCE and relative == patcher.FEATURE_SOURCE:
            value += FEATURE_SPEC
        if patched_source:
            for before, after in patcher.source_edits(relative, value):
                if value.count(after) != 1:
                    raise ValueError('Source contains a partial HarnessMM implementation')
                value = value.replace(after, before, 1)
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.replace("\n", newline).encode())


def snapshot(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


class HarnessMmPatchTests(unittest.TestCase):
    def test_feature_audience_matches_the_registry(self):
        for audience in ("", " pub audience: Audience,"):
            definition = FEATURE_SPEC.replace(" }", audience + " }")
            entry = patcher.source_edits(patcher.FEATURE_SOURCE, definition)[1][1]
            self.assertEqual("audience: Audience::General," in entry, bool(audience))
            self.assertIn("default_enabled: true", entry)
        with self.assertRaisesRegex(ValueError, "Unsupported FeatureSpec"):
            patcher.source_edits(patcher.FEATURE_SOURCE, FEATURE_SPEC.replace(" }", " pub scope: Scope, }"))

    @unittest.skipUnless(shutil.which("rustc"), "Rust compiler is unavailable")
    def test_handler_typechecks_for_both_executor_traits(self):
        for method, generic in [(patcher.LEGACY_HANDLE, "Invocation"), (patcher.BORROWED_HANDLE, "Input: ToolInput")]:
            with self.subTest(method=method), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                (root / patcher.EXECUTOR_SOURCE).write_text(method)
                patcher.patch(root)
                self.assertEqual(patcher.patch(root), 0)
                module = (root / patcher.MODULE).read_text()
                handler = re.search(r"    (fn handle\b[^{]+)\{", module).group(1)
                source = root / "handler.rs"
                source.write_text("mod codex_tools { pub type ToolExecutorFuture<'a> = &'a (); }\n"
                                  "use codex_tools::ToolExecutorFuture;\n"
                                  "struct ToolInvocation; trait ToolInput { type Call<'a>; }\n"
                                  "impl ToolInput for ToolInvocation { type Call<'a> = Self; }\n"
                                  f"trait ToolExecutor<{generic}> {{ {method} }}\n"
                                  f"impl ToolExecutor<ToolInvocation> for () {{ {handler} {{ self }} }}")
                result = subprocess.run(["rustc", "--crate-type", "lib", "--emit=metadata", "-o",
                                         str(root / "handler.rmeta"), str(source)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unknown_executor_refuses_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            populate(root)
            (root / patcher.EXECUTOR_SOURCE).write_text(patcher.BORROWED_HANDLE.replace("Input::Call", "Input::Other"))
            before = snapshot(root)
            with self.assertRaisesRegex(ValueError, "ToolExecutor::handle"):
                patcher.patch(root)
            self.assertEqual(snapshot(root), before)

    def test_assistant_messages_initializes_empty_and_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            populate(root)
            path = root / patcher.TURN_SOURCE
            text = re.sub(r"struct SamplingRequestResult\s*\{[^{}]*\}",
                          "struct SamplingRequestResult { " + MESSAGE_FIELDS + " }", path.read_text())
            if not re.search(r"\bstruct AssistantMessages\b", text):
                text += MESSAGE_DEFINITION
            path.write_text(text)
            patcher.patch(root)
            self.assertIn("mailbox_preempted: false", path.read_text())
            self.assertIn("last_agent_message: AssistantMessages { final_answer: None, trailing_commentary: None }",
                          path.read_text())
            original = snapshot(root)
            self.assertEqual(patcher.patch(root), 0)
            self.assertEqual(snapshot(root), original)

    def test_mailbox_layout_initializes_false_and_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            populate(root)
            path = root / patcher.TURN_SOURCE
            text = path.read_text()
            if not SOURCE:
                text = text.replace(LEGACY_FIELDS, CURRENT_FIELDS)
            elif "mailbox_preempted" not in text:
                self.skipTest("Supplied historical source predates mailbox preemption")
            path.write_text(text)
            patcher.patch(root)
            self.assertIn("mailbox_preempted: false", path.read_text())
            original = snapshot(root)
            self.assertEqual(patcher.patch(root), 0)
            self.assertEqual(snapshot(root), original)

    @unittest.skipUnless(shutil.which("rustc"), "Rust compiler is unavailable")
    def test_replay_result_typechecks_for_all_supported_layouts(self):
        for fields in [LEGACY_FIELDS, CURRENT_FIELDS, MESSAGE_FIELDS, WORKER_STOP_FIELDS, LINEAGE_FIELDS]:
            for result_type in [DIRECT_RETURN, OPTIONAL_RETURN]:
                with self.subTest(fields=fields, result_type=result_type), tempfile.TemporaryDirectory() as folder:
                    definition = "struct SamplingRequestResult { " + fields + " }"
                    if fields in (MESSAGE_FIELDS, WORKER_STOP_FIELDS, LINEAGE_FIELDS):
                        definition += "\n" + MESSAGE_DEFINITION
                    text = definition + "\n" + sampling_signature(result_type)
                    after = patcher.source_edits(patcher.TURN_SOURCE, text)[0][1]
                    self.assertEqual("return Ok(Some((" in after, result_type == OPTIONAL_RETURN)
                    if fields == LINEAGE_FIELDS:
                        self.assertIn("lineage: None", after)
                    if fields in (WORKER_STOP_FIELDS, LINEAGE_FIELDS):
                        self.assertIn("worker_self_stop: false", after)
                    result = compile_replay(definition, result_type, after, Path(folder))
                    self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("rustc"), "Rust compiler is unavailable")
    def test_exact_source_replay_return_typechecks(self):
        if SOURCE is None:
            self.skipTest("Supply --source-root for the exact upstream return contract")
        text = (SOURCE / patcher.TURN_SOURCE).read_text()
        definitions = "\n".join(re.findall(
            r"struct (?:SamplingRequestResult|AssistantMessages)\s*\{[^{}]*\}", text))
        result_type = re.search(
            r"async fn run_sampling_request\([\s\S]*?\)\s*->\s*([^{}]+)\{", text).group(1)
        after = patcher.source_edits(patcher.TURN_SOURCE, text)[0][1]
        with tempfile.TemporaryDirectory() as folder:
            result = compile_replay(definitions, result_type, after, Path(folder))
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("rustc"), "Rust compiler is unavailable")
    def test_optional_return_regression_catches_the_old_tuple(self):
        definition = "struct SamplingRequestResult { " + LEGACY_FIELDS + " }"
        old_return = f"return Ok(({patcher.LEGACY_RESULT}, Vec::new()));"
        with tempfile.TemporaryDirectory() as folder:
            result = compile_replay(definition, OPTIONAL_RETURN, old_return, Path(folder))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("E0308", result.stderr)

    def test_unknown_return_contract_refuses_without_writing(self):
        for signature in [
            "",
            sampling_signature(DIRECT_RETURN) * 2,
            sampling_signature("CodexResult<SamplingRequestResult>"),
            sampling_signature("CodexResult<Option<(SamplingRequestResult, Vec<u64>)>>"),
            sampling_signature("CodexResult<Result<(SamplingRequestResult, Vec<String>), Error>>"),
        ]:
            with self.subTest(signature=signature), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                path = root / patcher.TURN_SOURCE
                text = re.sub(
                    r"\basync\s+fn\s+run_sampling_request\s*\([^{}]*?\)\s*->\s*[^{}]+\{",
                    "fn unrelated() {", path.read_text())
                path.write_text(text + "\n" + signature)
                original = snapshot(root)
                with self.assertRaisesRegex(ValueError, "run_sampling_request"):
                    patcher.patch(root)
                self.assertEqual(snapshot(root), original)

    def test_unknown_assistant_messages_refuses_without_writing(self):
        for definition in ["", MESSAGE_DEFINITION * 2,
                           MESSAGE_DEFINITION.replace("final_answer: Option<String>", "final_answer: String"),
                           MESSAGE_DEFINITION.replace(" }", " future: bool, }"),
                           MESSAGE_DEFINITION.replace(" }", " final_answer: Option<String>, }")]:
            with self.subTest(definition=definition), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                path = root / patcher.TURN_SOURCE
                text = re.sub(r"struct SamplingRequestResult\s*\{[^{}]*\}",
                              "struct SamplingRequestResult { " + MESSAGE_FIELDS + " }", path.read_text())
                text = re.sub(r"struct AssistantMessages\s*\{[^{}]*\}", "", text) + definition
                path.write_text(text)
                original = snapshot(root)
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(snapshot(root), original)

    def test_unknown_result_shape_refuses_without_writing(self):
        for definition in ["struct SamplingRequestResult { needs_follow_up: bool, future: bool }",
                           "struct SamplingRequestResult { needs_follow_up: bool, mailbox_preempted: String, last_agent_message: Option<String> }"]:
            with self.subTest(definition=definition), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                path = root / patcher.TURN_SOURCE
                path.write_text(re.sub(r"struct SamplingRequestResult\s*\{[^{}]*\}", definition, path.read_text()))
                original = snapshot(root)
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(snapshot(root), original)

    def test_captured_input_dispatches_once_with_the_attempt_context(self):
        definition = ("struct SamplingInput { history: crate::context_manager::ContextManager,"
                      " native_realtime_origin: codex_extension_api::NativeRealtimeOrigin, }\n"
                      "struct SamplingRequestResult { " + WORKER_STOP_FIELDS + " }\n" + MESSAGE_DEFINITION
                      + "\n" + sampling_signature(OPTIONAL_RETURN))
        before, after = patcher.source_edits(patcher.TURN_SOURCE, definition)[0]
        self.assertEqual(before, "        tool_runtime.step_context = Arc::clone(&sampling_step_context);")
        self.assertIn(before + "\n", after)
        self.assertIn("return Ok(Some((", after)
        self.assertIn("if first_attempt && crate::harnessmm::try_reuse(", after)
        self.assertIn("&sess, &sampling_step_context, &tool_runtime, &history, &cancellation_token", after)
        with self.assertRaisesRegex(ValueError, "Unsupported SamplingInput"):
            patcher.source_edits(patcher.TURN_SOURCE, definition.replace("history:", "snapshot:"))

    def test_transaction_and_exact_replay(self):
        for newline in ["\n", "\r\n"]:
            with self.subTest(newline=repr(newline)), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root, newline)
                self.assertEqual(patcher.patch(root), len(patcher.EDITS) + 1)
                turn = (root / patcher.TURN_SOURCE).read_text()
                if "lineage.begin_step()" in turn:
                    self.assertEqual(turn.count("lineage.begin_step()"), 1)
                    replay = turn.split(patcher.MARKER, 1)[1]
                    self.assertLess(replay.index("lineage: None"), replay.index("lineage.begin_step()"))
                first = snapshot(root)
                self.assertEqual(patcher.patch(root), 0)
                self.assertEqual(snapshot(root), first)

    def test_every_unknown_boundary_refuses_without_changes(self):
        for relative in patcher.EDITS:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                edits = patcher.source_edits(relative, (root / relative).read_text())
            for before, _ in edits:
                with self.subTest(path=relative, anchor=before), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    populate(root)
                    path = root / relative
                    path.write_bytes(path.read_bytes().replace(before.encode(), b"UNREVIEWED_UPSTREAM", 1))
                    original = snapshot(root)
                    with self.assertRaises(ValueError):
                        patcher.patch(root)
                    self.assertEqual(snapshot(root), original)

    def test_partial_or_foreign_overlay_refuses(self):
        for partial in [True, False]:
            with self.subTest(partial=partial), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                populate(root)
                if partial:
                    relative = next(iter(patcher.EDITS))
                    before, after = patcher.EDITS[relative][0]
                    path = root / relative
                    path.write_bytes(path.read_bytes().replace(before.encode(), after.encode()))
                else:
                    (root / patcher.MODULE).write_text("foreign implementation")
                original = snapshot(root)
                with self.assertRaises(ValueError):
                    patcher.patch(root)
                self.assertEqual(snapshot(root), original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path)
    args, remaining = parser.parse_known_args()
    SOURCE = args.source_root
    unittest.main(argv=[__file__, *remaining])
