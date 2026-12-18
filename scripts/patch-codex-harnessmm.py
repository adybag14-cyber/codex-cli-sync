"""Add default-enabled native HarnessMM without replacing provider, auth or tool dispatch.

All source-shape checks complete before writes. Unknown and partial integrations
reject. The overlay is repository-owned, and replay preserves exact source bytes.
"""
import argparse
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
MODULE = "codex-rs/core/src/harnessmm.rs"
MARKER = "// codex-cli-sync: native HarnessMM sampling substitution."
TURN_SOURCE = "codex-rs/core/src/session/turn.rs"
FEATURE_SOURCE = "codex-rs/features/src/lib.rs"
EXECUTOR_SOURCE = "codex-rs/tools/src/tool_executor.rs"
LEGACY_HANDLE = "fn handle<'a>(&'a self, invocation: Invocation) -> ToolExecutorFuture<'a> where Invocation: 'a;"
BORROWED_HANDLE = "fn handle<'a>(&'a self, invocation: Input::Call<'a>) -> ToolExecutorFuture<'a>;"
LEGACY_RESULT = "SamplingRequestResult { needs_follow_up: true, last_agent_message: None }"
PREPARE_REPORTS = """        let mut reports = Vec::new();
        if generating && !sess.services.executed_tool_calls.captures_result_bodies() {
            let source = previous.get_or_insert_with(|| lineage.begin_step());
            responses_metadata.sampling_request_id = Some(sampling_request.id);
            (responses_metadata.predecessor_response_ids, reports) =
                input.pending_reports.prepare(source, &projected);
        }
        let mut prompt_input = projected
            .into_iter()
            .map(ResponseItemEnvelope::into_item)
            .collect::<Vec<_>>();
"""
EDITS = {
    "codex-rs/core/src/lib.rs": [
        ("mod function_tool;", "mod function_tool;\nmod harnessmm;"),
    ],
    FEATURE_SOURCE: [
        ("pub enum Feature {", "pub enum Feature {\n    /// Reuse literal terminal decisions at native sampling boundaries.\n    HarnessMm,"),
        ("pub const FEATURES: &[FeatureSpec] = &[", "pub const FEATURES: &[FeatureSpec] = &[\n    FeatureSpec {\n        id: Feature::HarnessMm,\n        key: \"harnessmm\",\n        stage: Stage::UnderDevelopment,\n        default_enabled: true,\n    },"),
    ],
    "codex-rs/core/src/tools/spec_plan.rs": [
        ("    if turn_context.config.update_plan_enabled {\n        registry.add(PlanHandler);\n    }",
         "    if turn_context.config.update_plan_enabled {\n        registry.add(PlanHandler);\n    }\n\n    if features.enabled(Feature::HarnessMm) && features.enabled(Feature::ShellTool) {\n        registry.add_with_exposure(crate::harnessmm::HarnessMmHandler, ToolExposure::DirectModelOnly);\n    }"),
    ],
    "codex-rs/core/src/tools/registry.rs": [
        ("                tool.on_tool_result_accepted(&invocation, result.result.as_ref());",
         "                tool.on_tool_result_accepted(&invocation, result.result.as_ref());\n                crate::harnessmm::observe(&invocation, result.result.as_ref());"),
    ],
    "codex-rs/core/src/session/turn.rs": [
        ("    let _code_mode_worker = sess.services.code_mode_service.start_turn_worker(",
         "    " + MARKER + "\n    if crate::harnessmm::try_reuse(&sess, &step_context, &tool_runtime, &input, &cancellation_token).await? {\n        return Ok((SamplingRequestResult { needs_follow_up: true, last_agent_message: None }, Vec::new()));\n    }\n    let _code_mode_worker = sess.services.code_mode_service.start_turn_worker("),
    ],
}


def struct_fields(text, name):
    definitions = re.findall(r"\bstruct\s+" + re.escape(name) + r"\s*\{([^{}]*)\}", text)
    if len(definitions) != 1:
        raise ValueError(f"Expected one {name} definition")
    body = re.sub(r"//[^\n]*", "", definitions[0])
    fields = [re.sub(r"\s+", "", field) for field in body.split(",") if field.strip()]
    if len(fields) != len(set(fields)):
        raise ValueError(f"Duplicate {name} fields")
    return set(fields)


def sampling_return_type(text):
    """Accept only reviewed return contracts for the function receiving the hook."""
    signatures = re.findall(
        r"\basync\s+fn\s+run_sampling_request\s*\([^{}]*?\)\s*->\s*([^{}]+)\{",
        text,
    )
    if len(signatures) != 1:
        raise ValueError("Expected one run_sampling_request signature")
    result_type = re.sub(r"\s+", "", signatures[0])
    if result_type not in (
        "CodexResult<(SamplingRequestResult,Vec<String>)>",
        "CodexResult<Option<(SamplingRequestResult,Vec<String>)>>",
    ):
        raise ValueError("Unsupported run_sampling_request return type; review upstream before patching")
    return result_type


def source_edits(relative, text):
    """Match the upstream declarations before inserting their initializers."""
    edits = EDITS[relative]
    if relative == FEATURE_SOURCE:
        fields = struct_fields(text, "FeatureSpec")
        legacy = {"pubid:Feature", "pubkey:&'staticstr", "pubstage:Stage", "pubdefault_enabled:bool"}
        if fields == legacy:
            return edits
        if fields != legacy | {"pubaudience:Audience"}:
            raise ValueError("Unsupported FeatureSpec fields; review upstream before patching")
        return [(before, after.replace("id: Feature::HarnessMm,",
                                       "id: Feature::HarnessMm,\n        audience: Audience::General,"))
                for before, after in edits]
    if relative != TURN_SOURCE:
        return edits
    return_type = sampling_return_type(text)
    fields = struct_fields(text, "SamplingRequestResult")
    legacy = {"needs_follow_up:bool", "last_agent_message:Option<String>"}
    current = legacy | {"mailbox_preempted:bool"}
    messages = {"needs_follow_up:bool", "mailbox_preempted:bool", "last_agent_message:AssistantMessages"}
    worker_stop = messages | {"worker_self_stop:bool"}
    lineage = worker_stop | {"lineage:Option<SampleResult>"}
    if fields not in (legacy, current, messages, worker_stop, lineage):
        raise ValueError("Unsupported SamplingRequestResult fields; review upstream before patching")
    # A reused terminal decision neither drains mail nor generates assistant text.
    result = LEGACY_RESULT if fields == legacy else LEGACY_RESULT.replace(
        "last_agent_message:", "mailbox_preempted: false, last_agent_message:")
    if fields == lineage:
        result = result.replace("needs_follow_up:", "lineage: None, needs_follow_up:")
    if fields in (worker_stop, lineage):
        result = result.replace("mailbox_preempted:", "worker_self_stop: false, mailbox_preempted:")
    if fields in (messages, worker_stop, lineage):
        if struct_fields(text, "AssistantMessages") != {
                "final_answer:Option<String>", "trailing_commentary:Option<String>"}:
            raise ValueError("Unsupported AssistantMessages fields; review upstream before patching")
        result = result.replace("last_agent_message: None", "last_agent_message: AssistantMessages { "
                                "final_answer: None, trailing_commentary: None }")
    payload = f"({result}, Vec::new())"
    if return_type == "CodexResult<Option<(SamplingRequestResult,Vec<String>)>>":
        # Some means this attempt ran; None is upstream's interrupted/no-attempt path.
        payload = f"Some({payload})"
    replay_return = f"return Ok({payload});"
    if re.search(r"\bstruct\s+SamplingInput\b", text):
        captured = {"history:crate::context_manager::ContextManager",
                    "native_realtime_origin:codex_extension_api::NativeRealtimeOrigin"}
        with_reports = captured | {"pending_reports:Arc<crate::turn_metadata::PendingReports>"}
        inputs = struct_fields(text, "SamplingInput")
        if inputs not in (captured, with_reports):
            raise ValueError("Unsupported SamplingInput fields; review upstream before patching")
        # Dispatch once, after upstream binds the captured input origin to this attempt.
        before = "        tool_runtime.step_context = Arc::clone(&sampling_step_context);"
        after = (before + "\n        " + MARKER + "\n"
                 "        if first_attempt && crate::harnessmm::try_reuse(\n"
                 "            &sess, &sampling_step_context, &tool_runtime, &history, &cancellation_token,\n"
                 "        ).await? {\n"
                 f"            {replay_return}\n        }}")
        if inputs == with_reports:
            # begin_step consumes a continuation. Only a real request should advance
            # lineage, so prepare its metadata after the first-attempt replay guard.
            binding = "        let SamplingInput {\n"
            return [(before, after + "\n" + PREPARE_REPORTS.replace("input.pending_reports", "pending_reports").rstrip()),
                    (PREPARE_REPORTS + binding, binding + "            pending_reports,\n")]
        return [(before, after)]
    legacy_return = f"return Ok(({LEGACY_RESULT}, Vec::new()));"
    return [(before, after.replace(legacy_return, replay_return)) for before, after in edits]


def transform(text, before, after, path):
    if text.count(after) == 1 and before not in text.replace(after, ""):
        return text
    if text.count(before) != 1 or after in text:
        raise ValueError(f"Unsupported HarnessMM source boundary: {path}")
    return text.replace(before, after, 1)


def module_bytes(source):
    # The legacy where-clause makes the lifetime early-bound. The borrowed
    # ToolInput API uses a late-bound lifetime, even for owned ToolInvocation.
    executor = " ".join((source / EXECUTOR_SOURCE).read_text(encoding="utf-8").split())
    handles = re.findall(r"\bfn handle\b[^;{]*;", executor)
    overlay = (ROOT / "patches/harnessmm/harnessmm.rs").read_bytes()
    if handles == [BORROWED_HANDLE]:
        return overlay
    if handles != [LEGACY_HANDLE]:
        raise ValueError("Unsupported ToolExecutor::handle signature")
    current = b"fn handle(&self, invocation: ToolInvocation) -> codex_tools::ToolExecutorFuture<'_> {"
    if overlay.count(current) != 1:
        raise ValueError("Expected one HarnessMM handler signature")
    newline = b"\r\n" if b"\r\n" in overlay else b"\n"
    legacy = newline.join([b"fn handle<'a>(&'a self, invocation: ToolInvocation) -> codex_tools::ToolExecutorFuture<'a>",
                           b"    where", b"        ToolInvocation: 'a,", b"    {"])
    return overlay.replace(current, legacy)


def patch(source):
    source = Path(source).resolve()
    originals = {}
    changes = {}
    for relative, edits in EDITS.items():
        path = source / relative
        raw = path.read_bytes()
        originals[path] = raw
        newline = "\r\n" if b"\r\n" in raw else "\n"
        text = raw.decode().replace("\r\n", "\n")
        for before, after in source_edits(relative, text):
            text = transform(text, before, after, relative)
        changes[path] = text.replace("\n", newline).encode()
    overlay = module_bytes(source)
    module = source / MODULE
    originals[module] = module.read_bytes() if module.exists() else None
    if originals[module] not in (None, overlay):
        raise ValueError("Existing HarnessMM module differs from the reviewed overlay")
    # An existing module requires a complete replay, never a partial integration.
    replay = [originals[path] == value for path, value in changes.items()]
    if any(replay) != all(replay) or (all(replay) != (originals[module] is not None)):
        raise ValueError("Partial HarnessMM integration; refusing to repair unknown source")
    changes[module] = overlay
    written = []
    try:
        for path, original in originals.items():
            current = path.read_bytes() if path.exists() else None
            if current != original:
                raise ValueError(f"Source changed during HarnessMM planning: {path}")
        for path, value in changes.items():
            if value != originals[path]:
                written.append(path)
                path.write_bytes(value)
    except BaseException:
        for path in reversed(written):
            if originals[path] is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(originals[path])
        raise
    return len(written)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", required=True)
    args = parser.parse_args()
    print(f"HarnessMM: committed {patch(args.source_root)} source files; feature defaults on")
