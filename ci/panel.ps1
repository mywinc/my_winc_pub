# Keep structured PowerShell positions before Windows PowerShell formats the error.
# Never send exception text, file paths, command lines or source excerpts to the job log.
param(
    [Parameter(Mandatory)][string]$Root,
    [Parameter(Mandatory)][string]$Output
)
$ErrorActionPreference = 'Stop'
$fixture = (Resolve-Path -LiteralPath 'integrations/openssh/test-ui.ps1').Path
try {
    & $fixture -Root $Root -Output $Output
} catch {
    $failure = $_
    $lines = @()
    if ($failure.InvocationInfo.ScriptName -eq $fixture -and $failure.InvocationInfo.ScriptLineNumber -gt 0) {
        $lines += $failure.InvocationInfo.ScriptLineNumber
    }
    $pattern = '(?im)(?:^|[\\/])test-ui\.ps1:\s*(?:line\s+)?([1-9][0-9]{0,4})\s*$'
    foreach ($frame in [regex]::Matches($failure.ScriptStackTrace, $pattern)) {
        $line = [int]$frame.Groups[1].Value
        if ($lines -notcontains $line) { $lines += $line }
        if ($lines.Count -ge 5) { break }
    }
    $code = $failure.Exception.GetBaseException().HResult
    [IO.File]::WriteAllText((Join-Path $Output 'panel.failure'), "$code $($lines -join ',')", [Text.Encoding]::ASCII)
    exit 1
}
