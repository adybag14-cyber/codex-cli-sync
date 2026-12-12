"""Verify exact audio fixture adaptation, rejection without writes, and replay."""
import argparse
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile

spec = importlib.util.spec_from_file_location(
    "audio_patch", Path(__file__).with_name("patch-windows-audio-test-policy.py")
)
patcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(patcher)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()
    raw = subprocess.run(
        ["git", "-C", str(args.source_root), "show", f"HEAD:{patcher.SOURCE}"],
        capture_output=True,
    )
    if raw.returncode:
        tracked = subprocess.run(
            ["git", "-C", str(args.source_root), "ls-tree", "--name-only", "HEAD", patcher.SOURCE],
            capture_output=True, text=True, check=True,
        )
        if tracked.stdout.strip():
            raise AssertionError("Could not read tracked audio fixture")
        with tempfile.TemporaryDirectory(prefix="audio-policy-absent-") as directory:
            root = Path(directory)
            if patcher.patch(root) or list(root.iterdir()):
                raise AssertionError("Older source without the fixture was modified")
        print("Passed older-source audio-fixture absence contract.")
        return
    original = raw.stdout.decode("utf-8").replace("\r\n", "\n")
    if patcher.digest(original) != patcher.ORIGINAL_SHA256:
        raise AssertionError("The upstream audio fixture requires review")
    expected = patcher.updated_source(original)
    if patcher.digest(expected) != patcher.PATCHED_SHA256:
        raise AssertionError("Reviewed patched fixture checksum is out of date")
    scenarios = {
        "fresh-lf": original,
        "fresh-crlf": original.replace("\n", "\r\n"),
        "modified-original": original + "\n// unreviewed fixture\n",
        "modified-patched": expected.replace("assert!(completion.turn.error.is_none());", ""),
        "partial-patch": original.replace(
            "local_and_tool_audio_reach_first_guardian_review",
            "local_and_tool_audio_follow_platform_review_policy",
        ),
        "duplicated-fixture": original + original,
    }
    for name, text in scenarios.items():
        with tempfile.TemporaryDirectory(prefix="audio-policy-contract-") as directory:
            root = Path(directory)
            path = root / patcher.SOURCE
            path.parent.mkdir(parents=True)
            path.write_bytes(text.encode("utf-8"))
            unrelated = root / "unrelated.txt"
            unrelated.write_bytes(b"preserve unrelated input\r\n")
            before = path.read_bytes()
            if name.startswith("fresh-"):
                if not patcher.patch(root):
                    raise AssertionError(f"{name}: patch was not applied")
                expected_bytes = (
                    expected.replace("\n", "\r\n") if name.endswith("crlf") else expected
                ).encode("utf-8")
                if path.read_bytes() != expected_bytes:
                    raise AssertionError(f"{name}: unexpected transformed bytes")
                if patcher.patch(root) or path.read_bytes() != expected_bytes:
                    raise AssertionError(f"{name}: replay changed the fixture")
                # Parse the generated Rust fixture itself, rather than a synthetic excerpt.
                rustfmt = shutil.which("rustfmt")
                if not rustfmt:
                    raise AssertionError("rustfmt is required to parse the generated fixture")
                parsed = subprocess.run(
                    [rustfmt, "--edition", "2024", "--emit", "stdout", str(path)],
                    capture_output=True, text=True, encoding="utf-8", timeout=45,
                )
                if parsed.returncode:
                    raise AssertionError(parsed.stderr)
            else:
                try:
                    patcher.patch(root)
                except ValueError as error:
                    if "revision is unreviewed" not in str(error):
                        raise
                else:
                    raise AssertionError(f"{name}: unreviewed fixture was accepted")
                if path.read_bytes() != before:
                    raise AssertionError(f"{name}: rejected fixture was modified")
            if unrelated.read_bytes() != b"preserve unrelated input\r\n":
                raise AssertionError("Unrelated file was modified")
            print(f"Passed audio policy contract: {name}")
    print(f"Passed {len(scenarios)} exact-source audio policy fixture scenarios.")


if __name__ == "__main__":
    main()
