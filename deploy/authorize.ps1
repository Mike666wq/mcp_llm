# Run once, locally, from an elevated PowerShell. No change to sshd_config.
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfg = Get-Content -Raw -LiteralPath "$root\.runtime\bridge-policy.json" | ConvertFrom-Json
$source = [ipaddress]::Parse($cfg.source).ToString()
if ($source -ne $cfg.source -or $cfg.user -ne $env:USERNAME) { throw 'Check bridge policy user and address' }
if ($root -notmatch '^[A-Za-z]:\\[a-zA-Z0-9_\\-]+$') { throw 'Unsupported installation path' }
$public = [IO.File]::ReadAllText("$root\.runtime\mint.pub").Trim()
if ($public -cnotmatch '^ssh-ed25519 [A-Za-z0-9+/]{68} mint-golden-mcp$') { throw 'Unexpected public key format' }
$target = "$env:ProgramData\ssh\administrators_authorized_keys"
if (!(Test-Path -LiteralPath $target -PathType Leaf)) { throw 'Expected existing admin key file' }
$program = ($root -replace '\\','/')
$entry = 'restrict,from="' + $source + '",command="' + $program + '/.venv/Scripts/python.exe -I -X utf8 ' + $program + '/win_bridge.py" ' + $public
$before = [IO.File]::ReadAllText($target)
$existing = @($before -split '\r?\n' | Where-Object { $_.Contains($public.Split(' ')[1]) })
if ($existing.Count -gt 1 -or ($existing.Count -eq 1 -and $existing[0] -cne $entry)) { throw 'Key already present with different options' }
if ($Remove) {
    if ($existing.Count -eq 1) {
        $after = [regex]::Replace($before, '(?m)^' + [regex]::Escape($entry) + '\r?\n?', '')
        [IO.File]::WriteAllText($target, $after, [Text.UTF8Encoding]::new($false))
    }
} elseif ($existing.Count -eq 0) {
    $sep = if ($before.Length -gt 0 -and !$before.EndsWith("`n")) { "`r`n" } else { '' }
    [IO.File]::AppendAllText($target, $sep + $entry + "`r`n", [Text.UTF8Encoding]::new($false))
}
