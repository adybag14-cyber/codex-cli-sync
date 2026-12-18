"""Exercise complete patch success and late failures against real upstream source."""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    args = parser.parse_args()
    script = Path(__file__).with_name('patch-codex-windows-custom.ps1')
    patch_source = script.read_text(encoding='utf-8')
    input_section = patch_source.split('$patchInputs = @(', 1)[1].split('Invoke-SourcePatchTransaction', 1)[0]
    paths = sorted(set(re.findall(r"'(codex-rs/[^']+)'", input_section)))
    source = args.source_root.resolve()
    raw = {}
    for path in paths:
        value = subprocess.run(['git', '-C', str(source), 'show', f'HEAD:{path}'], capture_output=True)
        if value.returncode == 0:
            raw[path] = value.stdout
        elif path not in {'codex-rs/mcp-server/Cargo.toml', 'codex-rs/mcp-server/src/lib.rs', 'codex-rs/cli/Cargo.toml',
                         'codex-rs/tui/src/lib_tests.rs',
                         'codex-rs/app-server-daemon/src/update_loop.rs',
                         'codex-rs/guardian-context/src/retained_instructions.rs', 'codex-rs/guardian-context/src/composition.rs',
                         'codex-rs/guardian-context/tests/cache_prefix.rs', 'codex-rs/guardian-context/src/profile.rs',
                         'codex-rs/guardian-context/src/preparation/transcript.rs',
                         'codex-rs/app-server/tests/suite/v2/dynamic_tool_audio_tests.rs'}:
            raise AssertionError(f'Missing required upstream source: {path}')
    if not raw:
        raise AssertionError('No upstream transaction inputs discovered')

    scenarios = ['annotation-drift', 'late-daemon-export-drift', 'late-cli-launch-drift', 'ambiguous-permissions',
                 'higher-recursion-limit', 'repeat-complete-patch']
    guardian_path = 'codex-rs/guardian-context/src/retained_instructions.rs'
    guardian_profiles = ('codex-rs/guardian-context/src/profile.rs',
                         'codex-rs/guardian-context/src/preparation/transcript.rs')
    if 'codex-rs/guardian-context/tests/cache_prefix.rs' in raw:
        scenarios += ['missing-guardian-profile', 'ambiguous-guardian-profile']
    if b'assistant_end.to_owned()' in raw.get(guardian_path, b''):
        scenarios.append('guardian-constructor-drift')
    audio_path = 'codex-rs/app-server/tests/suite/v2/dynamic_tool_audio_tests.rs'
    if audio_path in raw:
        scenarios.append('audio-fixture-drift')
    for scenario in scenarios:
        with tempfile.TemporaryDirectory(prefix='codex-real-patch-contract-') as directory:
            root = Path(directory)
            for path, value in raw.items():
                if scenario == 'missing-guardian-profile' and path in guardian_profiles:
                    continue
                if scenario == 'annotation-drift' and path == 'codex-rs/core/src/session/mod.rs':
                    value = value.replace(b'content_item_kinds: Some(', b'content_item_kinds: unknown(')
                if scenario == 'late-daemon-export-drift' and path == 'codex-rs/app-server-daemon/src/lib.rs':
                    value += b'\npub mod unreviewed_autostart;\n'
                if scenario == 'late-cli-launch-drift' and path == 'codex-rs/cli/src/main.rs':
                    value = value.replace(b'async fn run_interactive_tui(', b'async fn unreviewed_interactive_tui(', 1)
                if scenario == 'ambiguous-permissions' and path == 'codex-rs/core/src/config/mod.rs':
                    value += b'\npermissions: Permissions {}\n'
                if scenario == 'guardian-constructor-drift' and path == guardian_path:
                    value = value.replace(b'assistant_end.to_owned()', b'assistant_end.to_string()', 1)
                if scenario == 'audio-fixture-drift' and path == audio_path:
                    value += b'\n// unreviewed audio fixture revision\n'
                if scenario == 'higher-recursion-limit' and path in {'codex-rs/tui/src/lib.rs', 'codex-rs/exec/src/lib.rs'}:
                    value = re.sub(rb'^#!\[recursion_limit\s*=\s*"\d+"\]\r?\n', b'', value, flags=re.M)
                    value = b'#![recursion_limit = "512"]\n' + value
                destination = root / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(value)
            watched = set(raw)
            if scenario == 'ambiguous-guardian-profile':
                present = [path for path in guardian_profiles if path in raw]
                if len(present) != 1:
                    raise AssertionError('Expected one reviewed Guardian profile in the upstream fixture')
                alternate = next(path for path in guardian_profiles if path not in raw)
                destination = root / alternate
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(raw[present[0]])
                watched.add(alternate)
            unrelated = root / 'unrelated-user-file.txt'
            unrelated.write_bytes(b'preserve this unrelated file\r\n')
            before = {path: (root / path).read_bytes() if (root / path).is_file() else None for path in watched}
            result = subprocess.run(['pwsh', '-NoProfile', '-File', str(script), '-SourceRoot', str(root)],
                                    capture_output=True, text=True, timeout=90)
            if scenario in ('higher-recursion-limit', 'repeat-complete-patch'):
                if result.returncode:
                    raise AssertionError(result.stdout + result.stderr)
                if scenario == 'higher-recursion-limit':
                    for path in ('codex-rs/tui/src/lib.rs', 'codex-rs/exec/src/lib.rs'):
                        if not (root / path).read_bytes().startswith(b'#![recursion_limit = "512"]'):
                            raise AssertionError('Full patch did not preserve the higher recursion limit')
                else:
                    first = {path: (root / path).read_bytes() for path in raw}
                    repeated = subprocess.run(['pwsh', '-NoProfile', '-File', str(script), '-SourceRoot', str(root)],
                                              capture_output=True, text=True, timeout=90)
                    if repeated.returncode or first != {path: (root / path).read_bytes() for path in raw}:
                        raise AssertionError(f'Complete patch reapplication failed or changed bytes: {repeated.stdout}{repeated.stderr}')
            else:
                diagnostic = {'annotation-drift': 'Expected one reviewed internal content annotation',
                              'late-daemon-export-drift': 'public exports changed',
                              'late-cli-launch-drift': 'interactive local launch function',
                              'ambiguous-permissions': 'Multiple permission constructors',
                              'missing-guardian-profile': 'Guardian profile source is missing',
                              'ambiguous-guardian-profile': 'Guardian profile source is ambiguous',
                              'guardian-constructor-drift': 'Guardian assistant end constructor',
                              'audio-fixture-drift': 'Audio policy fixture revision is unreviewed'}[scenario]
                if result.returncode == 0 or diagnostic not in result.stdout + result.stderr:
                    raise AssertionError(f'{scenario} did not reject the intended drift: {result.stdout}{result.stderr}')
                if before != {path: (root / path).read_bytes() if (root / path).is_file() else None for path in watched}:
                    raise AssertionError(f'{scenario} partially patched upstream source')
            if unrelated.read_bytes() != b'preserve this unrelated file\r\n':
                raise AssertionError('Patch modified an unrelated file')
            print(f'Passed complete source transaction scenario: {scenario}')
    print(f'Passed {len(scenarios)} real-source patch transaction scenarios against {len(raw)} inputs.')


if __name__ == '__main__':
    main()
