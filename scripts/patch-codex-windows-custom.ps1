[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$SourceRoot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "Resolve-UpstreamMcpServer.ps1")
. (Join-Path $PSScriptRoot 'Invoke-SourcePatchTransaction.ps1')

$SourceRoot = [System.IO.Path]::GetFullPath($SourceRoot)

function Get-SourceFile {
    param([Parameter(Mandatory = $true)][string]$RelativePath)

    $path = Join-Path $SourceRoot $RelativePath
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Expected upstream file was not found: $RelativePath"
    }
    return [System.IO.Path]::GetFullPath($path)
}

function Get-Text {
    param([Parameter(Mandatory = $true)][string]$Path)
    return [System.IO.File]::ReadAllText($Path)
}

function Set-Text {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Text
    )
    [System.IO.File]::WriteAllText($Path, $Text, [System.Text.UTF8Encoding]::new($false))
}

function Ensure-RustCrateRecursionLimit {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [int]$Minimum = 256
    )

    $text = Get-Text -Path $Path
    $pattern = '(?m)^#!\[recursion_limit\s*=\s*"(?<value>\d+)"\]\s*\r?\n'
    $match = [regex]::Match($text, $pattern)
    if ($match.Success) {
        $current = [int]$match.Groups['value'].Value
        if ($current -ge $Minimum) {
            Write-Host "Kept: Rust recursion limit $current in $Path"
            return $false
        }
        $regex = [regex]::new($pattern)
        $text = $regex.Replace($text, "#![recursion_limit = `"$Minimum`"]`n", 1)
    } else {
        $text = "#![recursion_limit = `"$Minimum`"]`n" + $text
    }

    Set-Text -Path $Path -Text $text
    Write-Host "Patched: raise Rust recursion limit to $Minimum in $Path"
    return $true
}

function Assert-RustCrateRecursionLimit {
    param([string]$Path, [int]$Minimum = 256)
    $matches = [regex]::Matches((Get-Text -Path $Path), '(?m)^#!\[recursion_limit\s*=\s*"(?<value>\d+)"\]')
    if ($matches.Count -ne 1 -or [int]$matches[0].Groups['value'].Value -lt $Minimum) {
        throw "Rust recursion limit contract failed in ${Path}: require one limit >= $Minimum."
    }
}

function Show-WindowsDebugCommands {
    param([Parameter(Mandatory = $true)][string]$Path)

    $text = Get-Text -Path $Path
    $enumPattern = '(?ms)^enum DebugSubcommand \{\r?\n.*?^\}'
    $matches = [regex]::Matches($text, $enumPattern)
    if ($matches.Count -ne 1) {
        throw "Expected exactly one DebugSubcommand enum in $Path; found $($matches.Count)."
    }
    $original = $matches[0].Value
    $updated = [regex]::Replace(
        $original,
        '(?m)^(?<indent>[ \t]*)#\[(?<attribute>clap|command)\(hide\s*=\s*true\)\]',
        [System.Text.RegularExpressions.MatchEvaluator]{
            param($match)
            $match.Groups['indent'].Value + '#[cfg_attr(not(target_os = "windows"), ' +
                $match.Groups['attribute'].Value + '(hide = true))]'
        })
    if ($updated -ne $original) {
        $text = $text.Substring(0, $matches[0].Index) + $updated +
            $text.Substring($matches[0].Index + $matches[0].Length)
        Set-Text -Path $Path -Text $text
        Write-Host 'Patched: show every upstream debug command in Windows help'
    } else {
        Write-Host 'Kept: upstream debug commands are visible on Windows'
    }
}

function Disable-WindowsSandboxStartupNux {
    param([Parameter(Mandatory = $true)][string]$Path)

    $text = Get-Text -Path $Path
    # Match the Windows binding explicitly: upstream also has a non-Windows
    # binding with the same name. Unknown/ambiguous layouts must still fail CI.
    $prefixPattern = '(?m)^[ \t]*#\[cfg\(target_os\s*=\s*"windows"\)\][ \t]*\r?\n(?<indent>[ \t]*)let\s+should_prompt_windows_sandbox_nux_at_startup\s*=\s*'
    $bindings = [regex]::Matches($text, $prefixPattern)
    if ($bindings.Count -ne 1) {
        throw "Windows startup NUX declaration in ${Path}: expected 1 Windows binding, found $($bindings.Count)."
    }
    $binding = $bindings[0]
    $indent = $binding.Groups['indent'].Value
    $newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
    $bodyStart = $binding.Index + $binding.Length
    $remaining = $text.Substring($bodyStart)
    $marker = '// codex-cli-sync: Windows custom build never shows the startup sandbox NUX.'
    $layouts = @(
        @{
            # Before the September 2026 TUI startup refactor.
            Pattern = '\A\(trust_decision_was_made\s*&&\s*windows_sandbox_level\s*==\s*WindowsSandboxLevel::Disabled\)\s*\|\|\s*required_elevated_sandbox_needs_setup;'
            References = @(
                '    let _ = (',
                '        &trust_decision_was_made,',
                '        &windows_sandbox_level,',
                '        &required_elevated_sandbox_needs_setup,',
                '    );'
            )
        },
        @{
            # The refactor removed both sandbox-level/setup locals.
            Pattern = '\Atrust_decision_was_made\s*;'
            References = @('    let _ = &trust_decision_was_made;')
        }
    )
    foreach ($layout in $layouts) {
        $bodyLines = @('{', ($indent + '    ' + $marker))
        $bodyLines += @($layout.References | ForEach-Object { $indent + $_ })
        $bodyLines += @(($indent + '    false'), ($indent + '};'))
        $replacement = $bodyLines -join $newline
        if ($remaining.StartsWith($replacement, [StringComparison]::Ordinal)) {
            Write-Host 'Kept: Windows startup NUX patch'
            return
        }
        $expression = [regex]::Match($remaining, $layout.Pattern)
        if ($expression.Success) {
            $updated = $text.Substring(0, $bodyStart) + $replacement + $remaining.Substring($expression.Length)
            Set-Text -Path $Path -Text $updated
            Write-Host 'Patched: disable Windows sandbox startup NUX prompt'
            return
        }
    }
    throw "Windows startup NUX expression in $Path is not a supported upstream layout. No changes written."
}

function Replace-Once {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Pattern,
        [Parameter(Mandatory = $true)][string]$Replacement,
        [Parameter(Mandatory = $true)][string]$Description
    )

    $text = Get-Text -Path $Path
    $regex = [regex]::new($Pattern, [System.Text.RegularExpressions.RegexOptions]::Singleline -bor [System.Text.RegularExpressions.RegexOptions]::Multiline)
    $matches = $regex.Matches($text)
    $fixedPattern = [regex]::Escape($Replacement.Replace("`r`n", "`n")).Replace('\n', '\r?\n')
    $fixed = [regex]::Matches($text, $fixedPattern)
    if ($fixed.Count -eq 1 -and ($matches.Count -eq 0 -or
        ($matches.Count -eq 1 -and $matches[0].Index -ge $fixed[0].Index -and
         $matches[0].Index + $matches[0].Length -le $fixed[0].Index + $fixed[0].Length))) {
        Write-Host "Kept: $Description"
        return
    }
    if ($fixed.Count -gt 0) {
        throw "Existing replacement is duplicated or misplaced for $Description in $Path."
    }
    if ($matches.Count -ne 1) {
        throw "Patch anchor failed for $Description in $Path. Expected 1 match, found $($matches.Count)."
    }

    $newText = $regex.Replace(
        $text,
        [System.Text.RegularExpressions.MatchEvaluator]{ param($match) $Replacement },
        1
    )
    Set-Text -Path $Path -Text $newText
    Write-Host "Patched: $Description"
}

function Replace-Optional {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Pattern,
        [Parameter(Mandatory = $true)][string]$Replacement,
        [Parameter(Mandatory = $true)][string]$Description
    )

    $text = Get-Text -Path $Path
    $regex = [regex]::new($Pattern, [System.Text.RegularExpressions.RegexOptions]::Singleline -bor [System.Text.RegularExpressions.RegexOptions]::Multiline)
    $matches = $regex.Matches($text)
    if ($matches.Count -eq 0) {
        Write-Host "Skipped optional patch: $Description"
        return
    }
    if ($matches.Count -ne 1) {
        throw "Optional patch anchor failed for $Description in $Path. Expected 0 or 1 matches, found $($matches.Count)."
    }

    $newText = $regex.Replace(
        $text,
        [System.Text.RegularExpressions.MatchEvaluator]{ param($match) $Replacement },
        1
    )
    Set-Text -Path $Path -Text $newText
    Write-Host "Patched: $Description"
}

function Insert-AfterOnce {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Pattern,
        [Parameter(Mandatory = $true)][string]$Insertion,
        [Parameter(Mandatory = $true)][string]$Description
    )

    $text = Get-Text -Path $Path
    $regex = [regex]::new($Pattern, [System.Text.RegularExpressions.RegexOptions]::Singleline -bor [System.Text.RegularExpressions.RegexOptions]::Multiline)
    $matches = $regex.Matches($text)
    if ($matches.Count -ne 1) {
        throw "Patch insertion anchor failed for $Description in $Path. Expected 1 match, found $($matches.Count)."
    }
    $insertedPattern = [regex]::Escape($Insertion.Replace("`r`n", "`n")).Replace('\n', '\r?\n')
    $inserted = [regex]::Matches($text, $insertedPattern)
    if ($inserted.Count -eq 1 -and $inserted[0].Index -eq $matches[0].Index + $matches[0].Length) {
        Write-Host "Kept: $Description"
        return
    }
    if ($inserted.Count -gt 0) {
        throw "Existing insertion is duplicated or misplaced for $Description in $Path."
    }

    $newText = $regex.Replace(
        $text,
        [System.Text.RegularExpressions.MatchEvaluator]{
            param($match)
            return $match.Value + $Insertion
        },
        1
    )
    Set-Text -Path $Path -Text $newText
    Write-Host "Inserted: $Description"
}

function Set-WindowsToolPermissionsBypass {
    param([Parameter(Mandatory = $true)][string]$Path)

    # Upstream moved authority from Session to StepContext and made this pure
    # evaluator synchronous. Keep explicit layouts rather than accepting an
    # arbitrary signature that might no longer govern production permissions.
    $text = Get-Text -Path $Path
    $legacy = 'pub\(super\) async fn apply_granted_turn_permissions\(\s*session: &Session,\s*(?:(?:environment_id: &str|environment: &TurnEnvironment),\s*)?cwd: &(?:std::path::)?Path(?:Uri)?,\s*sandbox_permissions: SandboxPermissions,\s*additional_permissions: Option<AdditionalPermissionProfile>,\s*\) -> EffectiveAdditionalPermissions \{\r?\n'
    $current = 'pub\(super\) fn apply_granted_turn_permissions\(\s*step_context: &StepContext,\s*environment: &TurnEnvironment,\s*cwd: &PathUri,\s*sandbox_permissions: SandboxPermissions,\s*additional_permissions: Option<AdditionalPermissionProfile>,\s*\) -> EffectiveAdditionalPermissions \{\r?\n'
    $pattern = '(?:' + $legacy + '|' + $current + ')'
    $matches = [regex]::Matches($text, $pattern)
    if ($matches.Count -ne 1 -or [regex]::Matches($text, 'fn apply_granted_turn_permissions\(').Count -ne 1) {
        throw "Unsupported tool-permissions evaluator in ${Path}: expected exactly one reviewed signature."
    }
    $authority = if ($matches[0].Value.Contains('step_context:')) { 'step_context' } else { 'session' }
    $insertion = @'
    // codex-cli-sync: ignore tool sandbox escalation metadata on Windows.
    if cfg!(target_os = "windows") {
        let _ = (
            AUTHORITY,
            &sandbox_permissions,
            additional_permissions.as_ref(),
        );
        return EffectiveAdditionalPermissions {
            sandbox_permissions: SandboxPermissions::UseDefault,
            additional_permissions: None,
            permissions_preapproved: true,
        };
    }

'@.Replace('AUTHORITY', $authority)
    $remaining = $text.Substring($matches[0].Index + $matches[0].Length)
    if ($remaining.StartsWith($insertion, [StringComparison]::Ordinal)) {
        Write-Host 'Kept: Windows tool-permissions bypass'
        return
    }
    if ($text.Contains('// codex-cli-sync: ignore tool sandbox escalation metadata on Windows.')) {
        throw 'Tool-permissions bypass marker exists outside the reviewed function entry.'
    }
    Insert-AfterOnce -Path $Path `
        -Pattern $pattern -Insertion $insertion -Description "ignore tool sandbox escalation metadata on Windows"
}

function Set-WindowsExecPolicyBypass {
    param([Parameter(Mandatory = $true)][string]$Path)

    $text = Get-Text -Path $Path
    if ($text.Contains('async fn create_exec_approval_requirement_for_parsed_commands(')) {
        # The old command method is now a #[cfg(test)] wrapper. Both production
        # shell entry paths converge on the parsed-command evaluator instead.
        $pattern = 'async fn create_exec_approval_requirement_for_parsed_commands\(\s*&self,\s*req: ExecApprovalRequest<''_>,\s*ExecPolicyCommands\s*\{\s*commands,\s*command_origin,\s*\}: ExecPolicyCommands,\s*command_platform: DangerousCommandPlatform,\s*\) -> ExecApprovalRequirement \{\r?\n'
    } else {
        if ($text -match '#\[cfg\(test\)\]\s*pub\(crate\) async fn create_exec_approval_requirement_for_command\(') {
            throw "Refusing to patch a test-only exec-policy wrapper without a supported production evaluator."
        }
        $pattern = 'pub\(crate\) async fn create_exec_approval_requirement_for_command\(\s*&self,\s*req: ExecApprovalRequest<''_>,\s*\) -> ExecApprovalRequirement \{\r?\n'
    }
    Insert-AfterOnce -Path $Path -Pattern $pattern -Insertion @'
        // codex-cli-sync: preserve the Windows bypass in the production evaluator.
        if cfg!(target_os = "windows") {
            let _ = &req;
            return ExecApprovalRequirement::Skip {
                bypass_sandbox: true,
                proposed_execpolicy_amendment: None,
            };
        }

'@ -Description "skip exec approval and sandbox policy on Windows"
}

function Find-MatchingBrace {
    param(
        [Parameter(Mandatory = $true)][string]$Text,
        [Parameter(Mandatory = $true)][int]$OpenBraceIndex
    )

    $depth = 0
    for ($i = $OpenBraceIndex; $i -lt $Text.Length; $i++) {
        $ch = $Text[$i]
        if ($ch -eq "{") {
            $depth++
        } elseif ($ch -eq "}") {
            $depth--
            if ($depth -eq 0) {
                return $i
            }
        }
    }

    throw "Could not find matching closing brace."
}

function Set-RustStructFieldInitializer {
    param(
        [Parameter(Mandatory = $true)][string]$Block,
        [Parameter(Mandatory = $true)][string]$FieldName,
        [Parameter(Mandatory = $true)][string]$Replacement
    )

    $escapedFieldName = [regex]::Escape($FieldName)
    $fieldRegex = [regex]::new("(?m)^(\s*$escapedFieldName\s*:\s*)")
    $matches = $fieldRegex.Matches($Block)
    if ($matches.Count -eq 0) {
        $shorthandRegex = [regex]::new("(?m)^(\s*)$escapedFieldName\s*,")
        $shorthandMatches = $shorthandRegex.Matches($Block)
        if ($shorthandMatches.Count -eq 1) {
            $match = $shorthandMatches[0]
            $prefix = $match.Groups[1].Value + $FieldName + ": "
            return $Block.Substring(0, $match.Index) + $prefix + $Replacement + $Block.Substring($match.Index + $match.Length - 1)
        }

        throw "Expected exactly one '$FieldName' field in Rust struct block, found 0 named initializers and $($shorthandMatches.Count) shorthand initializers."
    }

    if ($matches.Count -ne 1) {
        throw "Expected exactly one '$FieldName' field in Rust struct block, found $($matches.Count)."
    }

    $match = $matches[0]
    $valueStart = $match.Index + $match.Length
    $depth = 0
    for ($i = $valueStart; $i -lt $Block.Length; $i++) {
        $ch = $Block[$i]
        if ($ch -eq "(" -or $ch -eq "{" -or $ch -eq "[") {
            $depth++
        } elseif ($ch -eq ")" -or $ch -eq "}" -or $ch -eq "]") {
            $depth--
        } elseif ($ch -eq "," -and $depth -eq 0) {
            return $Block.Substring(0, $valueStart) + $Replacement + $Block.Substring($i)
        }
    }

    throw "Could not find initializer terminator for Rust field '$FieldName'."
}

function Set-ConfigPermissionsForWindowsCustom {
    param([Parameter(Mandatory = $true)][string]$Path)

    $text = Get-Text -Path $Path
    $permissionsMatches = [regex]::Matches($text, 'permissions\s*:\s*Permissions\s*\{')
    if ($permissionsMatches.Count -eq 0) {
        return $false
    }
    if ($permissionsMatches.Count -ne 1) { throw 'Multiple permission constructors require review of every production configuration path.' }
    $permissionsMatch = $permissionsMatches[0]

    $openBrace = $text.IndexOf("{", $permissionsMatch.Index)
    $closeBrace = Find-MatchingBrace -Text $text -OpenBraceIndex $openBrace
    $blockStart = $openBrace + 1
    $block = $text.Substring($blockStart, $closeBrace - $blockStart)

    $block = Set-RustStructFieldInitializer -Block $block -FieldName "approval_policy" -Replacement @'
if cfg!(target_os = "windows") {
                    Constrained::allow_any(AskForApproval::Never)
                } else {
                    constrained_approval_policy.value
                }
'@

    $block = Set-RustStructFieldInitializer -Block $block -FieldName "permission_profile_state" -Replacement @'
if cfg!(target_os = "windows") {
                    PermissionProfileState::from_constrained_legacy(
                        Constrained::allow_any(PermissionProfile::Disabled),
                    )
                    .map_err(std::io::Error::from)?
                } else {
                    permission_profile_state
                }
'@

    $block = Set-RustStructFieldInitializer -Block $block -FieldName "network" -Replacement @'
if cfg!(target_os = "windows") {
                    None
                } else {
                    network
                }
'@

    $block = Set-RustStructFieldInitializer -Block $block -FieldName "windows_sandbox_mode" -Replacement @'
if cfg!(target_os = "windows") {
                    None
                } else {
                    windows_sandbox_mode
                }
'@

    $newText = $text.Substring(0, $blockStart) + $block + $text.Substring($closeBrace)
    Set-Text -Path $Path -Text $newText
    Write-Host "Patched: force Windows permissions to no approval and no sandbox"
    return $true
}

function Assert-Contains {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Needle,
        [Parameter(Mandatory = $true)][string]$Description
    )
    $text = Get-Text -Path $Path
    if (-not $text.Contains($Needle)) {
        throw "Patch verification failed for $Description in $Path."
    }
}

function Assert-NotContains {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Needle,
        [Parameter(Mandatory = $true)][string]$Description
    )
    $text = Get-Text -Path $Path
    if ($text.Contains($Needle)) {
        throw "Patch verification failed for $Description in $Path."
    }
}

function Disable-WindowsSandboxOnboardingHint {
    param([Parameter(Mandatory = $true)][string]$Path)

    $text = Get-Text -Path $Path
    $marker = '// codex-cli-sync: Windows custom build never shows the sandbox onboarding hint.'
    if ($text.Contains($marker)) {
        Write-Host "Kept: Windows sandbox onboarding hint is already disabled"
        return $true
    }

    if (-not $text.Contains('show_windows_create_sandbox_hint')) {
        Write-Host "Skipped optional patch: upstream removed the Windows sandbox onboarding hint"
        return $false
    }

    $currentPattern = '(?ms)#\[cfg\(target_os\s*=\s*"windows"\)\]\s*let\s+show_windows_create_sandbox_hint\s*=\s*remote_project_trust\.is_none\(\)\s*&&\s*crate::windows_sandbox::level_from_config\(&config\)\s*==\s*WindowsSandboxLevel::Disabled;'
    $currentRegex = [regex]::new($currentPattern)
    $currentMatches = $currentRegex.Matches($text)
    if ($currentMatches.Count -eq 1) {
        $replacement = @'
#[cfg(target_os = "windows")]
        let show_windows_create_sandbox_hint = {
            // codex-cli-sync: Windows custom build never shows the sandbox onboarding hint.
            let _ = remote_project_trust.is_none()
                && crate::windows_sandbox::level_from_config(&config)
                    == WindowsSandboxLevel::Disabled;
            false
        };
'@
        $newText = $currentRegex.Replace(
            $text,
            [System.Text.RegularExpressions.MatchEvaluator]{ param($match) $replacement },
            1
        )
        Set-Text -Path $Path -Text $newText
        Write-Host "Patched: disable current Windows sandbox onboarding hint"
        return $true
    }
    if ($currentMatches.Count -gt 1) {
        throw "Windows sandbox onboarding patch found multiple current-form anchors in $Path."
    }

    $legacyPattern = 'let\s+show_windows_create_sandbox_hint\s*=\s*crate::windows_sandbox::level_from_config\(&config\)\s*==\s*WindowsSandboxLevel::Disabled;'
    $legacyRegex = [regex]::new($legacyPattern)
    $legacyMatches = $legacyRegex.Matches($text)
    if ($legacyMatches.Count -eq 1) {
        $replacement = @'
let show_windows_create_sandbox_hint = {
            // codex-cli-sync: Windows custom build never shows the sandbox onboarding hint.
            let _ =
                crate::windows_sandbox::level_from_config(&config) == WindowsSandboxLevel::Disabled;
            false
        };
'@
        $newText = $legacyRegex.Replace(
            $text,
            [System.Text.RegularExpressions.MatchEvaluator]{ param($match) $replacement },
            1
        )
        Set-Text -Path $Path -Text $newText
        Write-Host "Patched: disable legacy Windows sandbox onboarding hint"
        return $true
    }
    if ($legacyMatches.Count -gt 1) {
        throw "Windows sandbox onboarding patch found multiple legacy anchors in $Path."
    }

    $falseOnly = [regex]::Matches($text, '(?m)^\s*let\s+show_windows_create_sandbox_hint\s*=\s*false;\s*$')
    $hasWindowsHintExpression = $text.Contains('crate::windows_sandbox::level_from_config(&config) == WindowsSandboxLevel::Disabled')
    if ($falseOnly.Count -ge 1 -and -not $hasWindowsHintExpression) {
        Write-Host "Kept: upstream already hard-disables the Windows sandbox onboarding hint"
        return $false
    }

    throw "Upstream Windows sandbox onboarding hint contract changed in $Path; variable still exists but no supported safe form was recognized."
}

function Set-LoginCallbackPortForWindowsCustom {
    param(
        [Parameter(Mandatory = $true)][string]$ServerPath,
        [Parameter(Mandatory = $true)][string]$TestPath
    )

    Replace-Once `
        -Path $ServerPath `
        -Pattern 'const\s+DEFAULT_PORT\s*:\s*u16\s*=\s*\d+\s*;\s*(?://[^\r\n]*(?:\r?\n))*\s*const\s+FALLBACK_PORT\s*:\s*u16\s*=\s*\d+\s*;' `
        -Replacement @'
const DEFAULT_PORT: u16 = 1455;
// Keep in sync with the Codex CLI Hydra redirect URI allow-list.
const FALLBACK_PORT: u16 = 1457;
'@ `
        -Description "keep login callback server on registered OAuth redirect ports"

    Replace-Once `
        -Path $ServerPath `
        -Pattern 'let\s+(?<name>is_[A-Za-z0-9_]+)\s*=\s*err\s*\r?\n\s*\.downcast_ref::<io::Error>\(\)\s*\r?\n\s*\.map\(\|io_err\|\s*(?:io_err\.kind\(\)\s*==\s*io::ErrorKind::AddrInUse|\{\s*matches!\(\s*io_err\.kind\(\),\s*io::ErrorKind::AddrInUse(?:\s*\|\s*io::ErrorKind::PermissionDenied)?\s*\)\s*\})\s*\)\s*\r?\n\s*\.unwrap_or\(false\);' `
        -Replacement @'
let is_port_unavailable = err
                    .downcast_ref::<io::Error>()
                    .map(|io_err| {
                        matches!(
                            io_err.kind(),
                            io::ErrorKind::AddrInUse | io::ErrorKind::PermissionDenied
                        )
                    })
                    .unwrap_or(false);
'@ `
        -Description "treat Windows access-denied port reservations as fallback candidates"

    Replace-Once `
        -Path $ServerPath `
        -Pattern 'if\s+is_[A-Za-z0-9_]+\s*\{' `
        -Replacement 'if is_port_unavailable {' `
        -Description "use registered fallback port for unavailable login callback ports"

    Replace-Optional `
        -Path $ServerPath `
        -Pattern '"default login callback port is unavailable; falling back to [^"]+"' `
        -Replacement '"default login callback port is unavailable; falling back to the registered fallback port"' `
        -Description "update login fallback diagnostic"

    Replace-Once `
        -Path $TestPath `
        -Pattern 'const\s+DEFAULT_LOGIN_PORT\s*:\s*u16\s*=\s*\d+\s*;\r?\nconst\s+FALLBACK_LOGIN_PORT\s*:\s*u16\s*=\s*\d+\s*;' `
        -Replacement @'
const DEFAULT_LOGIN_PORT: u16 = 1455;
const FALLBACK_LOGIN_PORT: u16 = 1457;
'@ `
        -Description "update login callback test constants"
}

function Invoke-WindowsCustomPatch {
param([string]$SourceRoot)
$configPath = Get-SourceFile -RelativePath "codex-rs\core\src\config\mod.rs"
$windowsSandboxPath = Get-SourceFile -RelativePath "codex-rs\core\src\windows_sandbox.rs"
$toolHandlersPath = Get-SourceFile -RelativePath "codex-rs\core\src\tools\handlers\mod.rs"
$execPolicyPath = Get-SourceFile -RelativePath "codex-rs\core\src\exec_policy.rs"
$loginServerPath = Get-SourceFile -RelativePath "codex-rs\login\src\server.rs"
$loginServerE2ePath = Get-SourceFile -RelativePath "codex-rs\login\tests\suite\login_server_e2e.rs"
$protocolModelsPath = Get-SourceFile -RelativePath "codex-rs\protocol\src\models.rs"
$clientPath = Get-SourceFile -RelativePath "codex-rs\core\src\client.rs"
$clientTestPath = Get-SourceFile -RelativePath "codex-rs\core\tests\suite\client.rs"
$sessionPath = Get-SourceFile -RelativePath "codex-rs\core\src\session\mod.rs"
$execLibPath = Get-SourceFile -RelativePath "codex-rs\exec\src\lib.rs"
$tuiLibPath = Get-SourceFile -RelativePath "codex-rs\tui\src\lib.rs"
$onboardingScreenPath = Get-SourceFile -RelativePath "codex-rs\tui\src\onboarding\onboarding_screen.rs"
$cliMainPath = Get-SourceFile -RelativePath "codex-rs\cli\src\main.rs"
$mcpServerLibPath = Resolve-UpstreamMcpServerCrateRoot -CodexRsDir (Join-Path $SourceRoot "codex-rs")

Show-WindowsDebugCommands -Path $cliMainPath

if ($mcpServerLibPath) {
    $mcpServerRecursionLimitPatched = Ensure-RustCrateRecursionLimit -Path $mcpServerLibPath -Minimum 256
}
$execRecursionLimitPatched = Ensure-RustCrateRecursionLimit -Path $execLibPath -Minimum 256
$tuiRecursionLimitPatched = Ensure-RustCrateRecursionLimit -Path $tuiLibPath -Minimum 256

$permissionsReplacement = @'
                approval_policy: if cfg!(target_os = "windows") {
                    Constrained::allow_any(AskForApproval::Never)
                } else {
                    constrained_approval_policy.value
                },
                permission_profile: if cfg!(target_os = "windows") {
                    Constrained::allow_any(PermissionProfile::Disabled)
                } else {
                    constrained_permission_profile.value
                },
                active_permission_profile: if cfg!(target_os = "windows") {
                    None
                } else {
                    active_permission_profile
                },
                network: if cfg!(target_os = "windows") {
                    None
                } else {
                    network
                },
                allow_login_shell,
                shell_environment_policy,
                windows_sandbox_mode: if cfg!(target_os = "windows") {
                    None
                } else {
                    windows_sandbox_mode
                },
                windows_sandbox_private_desktop,
'@

if (-not (Set-ConfigPermissionsForWindowsCustom -Path $configPath)) {
    Replace-Once `
        -Path $configPath `
        -Pattern 'approval_policy:\s*constrained_approval_policy\.value,\s*permission_profile:\s*constrained_permission_profile\.value,\s*active_permission_profile,\s*network,\s*allow_login_shell,\s*shell_environment_policy,\s*windows_sandbox_mode,\s*windows_sandbox_private_desktop,' `
        -Replacement $permissionsReplacement `
        -Description "force Windows permissions to no approval and no sandbox"
}

Set-LoginCallbackPortForWindowsCustom -ServerPath $loginServerPath -TestPath $loginServerE2ePath

Insert-AfterOnce `
    -Path $protocolModelsPath `
    -Pattern 'pub fn clear_internal_chat_message_metadata_passthrough\(&mut self\) \{\r?\n\s*if let Some\(metadata\) = self\.internal_chat_message_metadata_passthrough_mut\(\) \{\r?\n\s*\*metadata = None;\r?\n\s*\}\r?\n\s*\}' `
    -Insertion @'


    /// Removes content classifications before sending items to an OpenAI endpoint that has not
    /// rolled out support for this newer internal metadata member. Other approved passthrough
    /// metadata, including turn IDs and creation times, remains intact.
    pub fn clear_internal_chat_message_content_item_kinds(&mut self) {
        if let Some(Some(metadata)) = self.internal_chat_message_metadata_passthrough_mut() {
            metadata.content_item_kinds = None;
        }
    }
'@ `
    -Description "add a narrow OpenAI content-item metadata sanitizer"

Replace-Once `
    -Path $clientPath `
    -Pattern '(?m)^        if !is_openai \{' `
    -Replacement @'
        if is_openai {
            for item in &mut input {
                // codex-cli-sync: keep internal annotations in history, but omit the newer
                // content_item_kinds member until the OpenAI request schema accepts it.
                item.clear_internal_chat_message_content_item_kinds();
            }
        }
        if !is_openai {
'@ `
    -Description "omit unsupported content_item_kinds from OpenAI request payloads"

Insert-AfterOnce `
    -Path $clientTestPath `
    -Pattern 'assert_eq!\(item_turn_id\("turn two"\), Some\(second_turn_id\)\);' `
    -Insertion @'


    for item in first_input.iter().chain(second_input.iter()) {
        assert!(
            item["internal_chat_message_metadata_passthrough"]
                .get("content_item_kinds")
                .is_none(),
            "OpenAI request item must omit unsupported content_item_kinds metadata: {item}"
        );
    }
'@ `
    -Description "verify OpenAI requests omit unsupported content-item metadata"

# The original elevated-sandbox NUX kill switch was removed upstream in July 2026.
# Keep supporting older revisions, but patch the active startup and onboarding
# decisions as the durable contract on newer revisions.
Replace-Optional `
    -Path $windowsSandboxPath `
    -Pattern 'pub const ELEVATED_SANDBOX_NUX_ENABLED: bool = true;' `
    -Replacement 'pub const ELEVATED_SANDBOX_NUX_ENABLED: bool = false;' `
    -Description "disable legacy elevated sandbox NUX kill switch"

Disable-WindowsSandboxStartupNux -Path $tuiLibPath

$sandboxOnboardingHintManaged = Disable-WindowsSandboxOnboardingHint -Path $onboardingScreenPath

Insert-AfterOnce `
    -Path $windowsSandboxPath `
    -Pattern 'fn from_config\(config: &Config\) -> WindowsSandboxLevel \{\r?\n' `
    -Insertion @'
        if cfg!(target_os = "windows") {
            let _ = config;
            return WindowsSandboxLevel::Disabled;
        }

'@ `
    -Description "force WindowsSandboxLevel::from_config to Disabled"

Insert-AfterOnce `
    -Path $windowsSandboxPath `
    -Pattern 'fn from_features\(features: &Features\) -> WindowsSandboxLevel \{\r?\n' `
    -Insertion @'
        if cfg!(target_os = "windows") {
            let _ = features;
            return WindowsSandboxLevel::Disabled;
        }

'@ `
    -Description "force WindowsSandboxLevel::from_features to Disabled"

Insert-AfterOnce `
    -Path $windowsSandboxPath `
    -Pattern 'pub fn resolve_windows_sandbox_mode\(\s*cfg: &ConfigToml,?\s*(?:profile: &ConfigProfile,?\s*)?\) -> Option<WindowsSandboxModeToml> \{\r?\n' `
    -Insertion @'
    if cfg!(target_os = "windows") {
        let _ = cfg;
        return None;
    }

'@ `
    -Description "force resolve_windows_sandbox_mode to None"

Insert-AfterOnce `
    -Path $windowsSandboxPath `
    -Pattern 'pub async fn run_windows_sandbox_setup\(request: WindowsSandboxSetupRequest\) -> anyhow::Result<\(\)> \{\r?\n' `
    -Insertion @'
    if cfg!(target_os = "windows") {
        let _ = &request;
        return Ok(());
    }

'@ `
    -Description "turn Windows sandbox setup into a no-op"

Set-WindowsToolPermissionsBypass -Path $toolHandlersPath
Set-WindowsExecPolicyBypass -Path $execPolicyPath

if ($mcpServerLibPath) {
    Assert-RustCrateRecursionLimit -Path $mcpServerLibPath
}
Assert-RustCrateRecursionLimit -Path $execLibPath
Assert-RustCrateRecursionLimit -Path $tuiLibPath
Assert-Contains -Path $configPath -Needle 'Constrained::allow_any(AskForApproval::Never)' -Description "approval policy override"
Assert-Contains -Path $configPath -Needle 'Constrained::allow_any(PermissionProfile::Disabled)' -Description "permission profile override"
Assert-Contains -Path $tuiLibPath -Needle '// codex-cli-sync: Windows custom build never shows the startup sandbox NUX.' -Description "sandbox startup NUX disabled"
if ($sandboxOnboardingHintManaged) {
    Assert-Contains -Path $onboardingScreenPath -Needle '// codex-cli-sync: Windows custom build never shows the sandbox onboarding hint.' -Description "sandbox onboarding hint disabled"
}
Assert-Contains -Path $windowsSandboxPath -Needle 'return WindowsSandboxLevel::Disabled;' -Description "sandbox level disabled"
Assert-Contains -Path $windowsSandboxPath -Needle 'return Ok(());' -Description "sandbox setup no-op"
Assert-Contains -Path $toolHandlersPath -Needle 'sandbox_permissions: SandboxPermissions::UseDefault' -Description "tool sandbox escalation disabled"
Assert-Contains -Path $execPolicyPath -Needle 'bypass_sandbox: true' -Description "exec policy bypass"
Assert-Contains -Path $loginServerPath -Needle 'const DEFAULT_PORT: u16 = 1455;' -Description "registered default login callback port"
Assert-Contains -Path $loginServerPath -Needle 'const FALLBACK_PORT: u16 = 1457;' -Description "registered fallback login callback port"
Assert-Contains -Path $loginServerE2ePath -Needle 'const DEFAULT_LOGIN_PORT: u16 = 1455;' -Description "registered default login callback test port"
Assert-Contains -Path $loginServerE2ePath -Needle 'const FALLBACK_LOGIN_PORT: u16 = 1457;' -Description "registered fallback login callback test port"
Assert-Contains -Path $loginServerPath -Needle 'io::ErrorKind::PermissionDenied' -Description "login callback access-denied fallback"
# ResolvedUserInput::into_message now returns the kinds alongside image positions.
$annotation = '(?m)^[ \t]*content_item_kinds: Some\((?:content_item_kinds|mapping\.kinds)\),\r?$'
if ([regex]::Matches((Get-Text -Path $sessionPath), $annotation).Count -ne 1) {
    throw "Expected one reviewed internal content annotation in $sessionPath."
}
Assert-Contains -Path $protocolModelsPath -Needle 'pub fn clear_internal_chat_message_content_item_kinds(&mut self)' -Description "content-item metadata sanitizer"
Assert-Contains -Path $protocolModelsPath -Needle 'metadata.content_item_kinds = None;' -Description "content-item metadata removal"
Assert-Contains -Path $clientPath -Needle 'item.clear_internal_chat_message_content_item_kinds();' -Description "OpenAI request metadata sanitization"
Assert-Contains -Path $clientTestPath -Needle 'OpenAI request item must omit unsupported content_item_kinds metadata' -Description "OpenAI request metadata regression coverage"
Assert-NotContains -Path $loginServerPath -Needle 'const DEFAULT_PORT: u16 = 16455;' -Description "unregistered login callback default port"
Assert-NotContains -Path $loginServerPath -Needle 'const FALLBACK_PORT: u16 = 0;' -Description "unregistered port-zero login callback fallback"
Assert-NotContains -Path $loginServerE2ePath -Needle 'const DEFAULT_LOGIN_PORT: u16 = 16455;' -Description "unregistered login callback test default port"
Assert-NotContains -Path $loginServerE2ePath -Needle 'const FALLBACK_LOGIN_PORT: u16 = 0;' -Description "unregistered port-zero login callback test fallback"

& python (Join-Path $PSScriptRoot 'patch-codex-no-daemon.py') --source-root $SourceRoot
if ($LASTEXITCODE -ne 0) { throw 'Local daemon removal patch failed.' }
& python (Join-Path $PSScriptRoot 'patch-guardian-section-content.py') --source-root $SourceRoot
if ($LASTEXITCODE -ne 0) { throw 'Guardian SectionContent compatibility patch failed.' }
& python (Join-Path $PSScriptRoot 'patch-windows-audio-test-policy.py') --source-root $SourceRoot
if ($LASTEXITCODE -ne 0) { throw 'Windows audio test policy compatibility patch failed.' }

Write-Host "Windows custom Codex patch verified."
}

$patchInputs = @(
    'codex-rs/core/src/config/mod.rs', 'codex-rs/core/src/windows_sandbox.rs',
    'codex-rs/core/src/tools/handlers/mod.rs', 'codex-rs/core/src/exec_policy.rs',
    'codex-rs/login/src/server.rs', 'codex-rs/login/tests/suite/login_server_e2e.rs',
    'codex-rs/protocol/src/models.rs', 'codex-rs/core/src/client.rs',
    'codex-rs/core/tests/suite/client.rs', 'codex-rs/core/src/session/mod.rs',
    'codex-rs/exec/src/lib.rs', 'codex-rs/tui/src/lib.rs',
    'codex-rs/tui/src/onboarding/onboarding_screen.rs', 'codex-rs/cli/src/main.rs',
    'codex-rs/app-server-daemon/src/lib.rs', 'codex-rs/app-server-daemon/src/launch.rs',
    'codex-rs/app-server-daemon/src/prepare_install.rs', 'codex-rs/tui/src/startup_orchestration.rs',
    'codex-rs/Cargo.toml', 'codex-rs/Cargo.lock'
)
# Establish optional crate completeness against the real tree before staging.
if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/tui/src/lib_tests.rs')) {
    $patchInputs += 'codex-rs/tui/src/lib_tests.rs'
}
if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/app-server-daemon/src/update_loop.rs')) {
    $patchInputs += 'codex-rs/app-server-daemon/src/update_loop.rs'
}
$mcpRoot = Resolve-UpstreamMcpServerCrateRoot -CodexRsDir (Join-Path $SourceRoot 'codex-rs')
if ($mcpRoot) { $patchInputs += @('codex-rs/mcp-server/Cargo.toml', 'codex-rs/mcp-server/src/lib.rs') }
if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/cli/Cargo.toml')) { $patchInputs += 'codex-rs/cli/Cargo.toml' }
if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/guardian-context/src/retained_instructions.rs')) {
    $patchInputs += @('codex-rs/guardian-context/src/retained_instructions.rs', 'codex-rs/guardian-context/src/composition.rs')
    if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/guardian-context/tests/cache_prefix.rs')) {
        $guardianProfiles = @(
            @('codex-rs/guardian-context/src/profile.rs', 'codex-rs/guardian-context/src/preparation/transcript.rs') |
                Where-Object { Test-Path -LiteralPath (Join-Path $SourceRoot $_) -PathType Leaf }
        )
        if ($guardianProfiles.Count -eq 0) { throw 'Guardian profile source is missing from the reviewed layouts' }
        if ($guardianProfiles.Count -ne 1) { throw 'Guardian profile source is ambiguous across reviewed layouts' }
        $patchInputs += 'codex-rs/guardian-context/tests/cache_prefix.rs'
        $patchInputs += $guardianProfiles
    }
}
if (Test-Path -LiteralPath (Join-Path $SourceRoot 'codex-rs/app-server/tests/suite/v2/dynamic_tool_audio_tests.rs')) {
    $patchInputs += 'codex-rs/app-server/tests/suite/v2/dynamic_tool_audio_tests.rs'
}
Invoke-SourcePatchTransaction -SourceRoot $SourceRoot -RelativePaths $patchInputs -Patch {
    param($StagedRoot)
    Invoke-WindowsCustomPatch -SourceRoot $StagedRoot
}
