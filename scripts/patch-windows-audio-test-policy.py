"""Adapt the reviewed upstream audio fixture to the existing Windows policy.

Production authorization and audio code are unchanged. Windows still exercises every
audio variant with its actual no-review policy; other platforms retain Guardian review.
Unknown fixture revisions fail before writing, including modified patched fixtures.
"""
import argparse
import hashlib
from pathlib import Path

SOURCE = "codex-rs/app-server/tests/suite/v2/dynamic_tool_audio_tests.rs"
ORIGINAL_SHA256 = "339a5d3d1f82edc0ffcc0fa70d049dd262b981cc5e625e01c334ecdfb6fc948c"
PATCHED_SHA256 = "5869bb238180ab9a8d4c9fb2e0971a3ad63d468bf174cc7be7d622a36c484ef3"
MARKER = "// codex-cli-sync: match the established platform approval policy."


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError("Reviewed audio fixture anchor changed")
    return text.replace(old, new, 1)


def updated_source(text):
    text = replace_once(
        text,
        "//! Local audio and tool speech must reach the first review through ordinary thread history.",
        "//! Audio must follow the platform review policy without leaking transcripts to parent requests.",
    )
    text = replace_once(
        text,
        "async fn local_and_tool_audio_reach_first_guardian_review(",
        "async fn local_and_tool_audio_follow_platform_review_policy(",
    )
    text = replace_once(
        text,
        "    let enabled = thread_override.unwrap_or(startup_enabled);",
        """    let enabled = thread_override.unwrap_or(startup_enabled);
    // codex-cli-sync: match the established platform approval policy.
    let expects_guardian_review = !cfg!(target_os = "windows");
    let manual_request_index = 3 + usize::from(expects_guardian_review);""",
    )
    text = replace_once(
        text,
        "    let mock = responses::mount_sse_sequence(&server, vec![",
        "    let mut response_sequence = vec![",
    )
    text = replace_once(
        text,
        """        responses::sse(vec![
            responses::ev_assistant_message("decision", r#"{"risk_level":"high","user_authorization":"low","outcome":"deny"}"#),
            responses::ev_completed("review"),
        ]),
        create_final_assistant_message_sse_response("Done")?,
        create_final_assistant_message_sse_response("Checked manually")?,
    ]).await;""",
        """    ];
    if expects_guardian_review {
        response_sequence.push(responses::sse(vec![
            responses::ev_assistant_message("decision", r#"{"risk_level":"high","user_authorization":"low","outcome":"deny"}"#),
            responses::ev_completed("review"),
        ]));
    }
    response_sequence.extend([
        create_final_assistant_message_sse_response("Done")?,
        create_final_assistant_message_sse_response("Checked manually")?,
    ]);
    let mock = responses::mount_sse_sequence(&server, response_sequence).await;""",
    )
    text = replace_once(
        text,
        "        (wav, user_text, 4, enabled),",
        "        (wav, user_text, manual_request_index, enabled),",
    )
    text = replace_once(
        text,
        """    timeout(
        DEFAULT_READ_TIMEOUT,
        app.read_stream_until_notification_message("turn/completed"),
    )
    .await??;""",
        """    let completion = timeout(
        DEFAULT_READ_TIMEOUT,
        app.read_stream_until_notification_message("turn/completed"),
    )
    .await??;
    let completion: codex_app_server_protocol::TurnCompletedNotification =
        serde_json::from_value(completion.params.expect("turn completion params"))?;
    assert_eq!(
        completion.turn.status,
        codex_app_server_protocol::TurnStatus::Completed
    );
    assert!(completion.turn.error.is_none());""",
    )
    text = replace_once(
        text,
        """    // Manual turns can still route individual tools to Guardian. Capture their audio too.
    timeout(""",
        """    // Capture manual-turn audio under the same effective platform policy.
    let manual_completion = timeout(""",
    )
    text = replace_once(
        text,
        """    .await??;
    let transcription_calls = server""",
        """    .await??;
    assert_eq!(
        manual_completion.turn.status,
        codex_app_server_protocol::TurnStatus::Completed
    );
    assert!(manual_completion.turn.error.is_none());
    let transcription_calls = server""",
    )
    text = replace_once(
        text,
        "    assert_eq!(requests.len(), 5);",
        "    assert_eq!(requests.len(), manual_request_index + 1);",
    )
    text = replace_once(
        text,
        "        Vec::from_iter(has_inline.then_some(user_url))",
        "        Vec::from_iter(has_inline.then_some(user_url.clone()))",
    )
    start = text.index("    let review = &requests[2];")
    end = text.index("    for parent in [&requests[0], &requests[1], &requests[3], &requests[4]] {")
    original_review = text[start:end]
    review = "    if expects_guardian_review {\n"
    review += "".join("    " + line if line.strip() else line for line in original_review.splitlines(keepends=True))
    review += """    } else {
        assert!(requests.iter().all(|request| {
            request.body_json()["client_metadata"]["x-openai-subagent"] != "guardian"
        }));
    }
    assert_eq!(
        requests[manual_request_index].message_input_audio_urls("user"),
        vec![user_url; usize::from(has_inline) + 1]
    );
    assert_eq!(
        requests[manual_request_index].message_input_audio_file_ids("user"),
        Vec::from_iter(has_file.then_some("file_speech".to_owned()))
    );
"""
    text = text[:start] + review + text[end:]
    text = replace_once(
        text,
        "    for parent in [&requests[0], &requests[1], &requests[3], &requests[4]] {",
        """    for (index, parent) in requests.iter().enumerate() {
        if expects_guardian_review && index == 2 {
            continue;
        }""",
    )
    return text


def patch(root):
    path = root / SOURCE
    if not path.is_file():
        print("Audio policy fixture adaptation not needed: no reviewed audio test file.")
        return False
    original = path.read_bytes().decode("utf-8")
    text = original.replace("\r\n", "\n")
    checksum = digest(text)
    if checksum == PATCHED_SHA256:
        print("Kept: reviewed platform audio policy fixture.")
        return False
    if checksum != ORIGINAL_SHA256:
        raise ValueError("Audio policy fixture revision is unreviewed; no source files written")
    updated = updated_source(text)
    if digest(updated) != PATCHED_SHA256:
        raise ValueError("Audio policy fixture patch checksum mismatch; no source files written")
    if "\r\n" in original:
        updated = updated.replace("\n", "\r\n")
    path.write_bytes(updated.encode("utf-8"))
    print("Patched: audio fixture follows the existing platform review policy.")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    patch(parser.parse_args().source_root.resolve())
