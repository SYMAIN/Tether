<#
Copies Tether's history (the SQLite ledger) from the VM to this PC.

The ledger exists only on the VM and nothing can rebuild it. SQLite makes the
copy, so the bot keeps running. Every copy is kept, in data\backups.
Setup and restore: DEPLOYMENT.md, "Back up the ledger".
#>
param(
    [Parameter(Mandatory)][string]$Server,   # user@address
    [Parameter(Mandatory)][string]$KeyFile   # SSH private key
)
$ErrorActionPreference = 'Stop'

$dir = Join-Path (Split-Path -Parent $PSScriptRoot) 'data\backups'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$incoming = Join-Path $dir 'incoming.tmp'
$sshError = Join-Path $dir 'ssh-error.tmp'

function Write-BackupLog([string]$Text) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm') $Text" |
        Out-File -FilePath (Join-Path $dir 'backup.log') -Append -Encoding utf8
}

$remote = 'cd /opt/tether/app && docker compose exec -T tether python ledger.py snapshot'
$ssh = @{
    FilePath               = "$env:WINDIR\System32\OpenSSH\ssh.exe"
    ArgumentList           = '-n -o BatchMode=yes -o ConnectTimeout=20 -i "{0}" {1} "{2}"' -f $KeyFile, $Server, $remote
    # Writes raw bytes. PowerShell's own > re-encodes them as text.
    RedirectStandardOutput = $incoming
    RedirectStandardError  = $sshError
    NoNewWindow            = $true
    Wait                   = $true
    PassThru               = $true
}

foreach ($try in 1..3) {
    if ($try -gt 1) { Start-Sleep -Seconds 60 }   # the network can lag behind a wake-up
    try {
        $code = (Start-Process @ssh).ExitCode
        if ($code -ne 0) { throw "ssh exited with $code. $(Get-Content $sshError -Raw)" }
        $head = [Text.Encoding]::ASCII.GetString((Get-Content $incoming -Encoding Byte -TotalCount 15))
        if ($head -ne 'SQLite format 3') { throw 'what arrived is not a SQLite database' }

        # Only a checked copy gets the real name.
        $saved = Join-Path $dir "ledger-$(Get-Date -Format 'yyyy-MM-dd').db"
        Move-Item $incoming $saved -Force
        Remove-Item $sshError
        Write-BackupLog "saved $saved ($((Get-Item $saved).Length) bytes)"
        exit 0
    } catch {
        $problem = "$_".Trim()
        Write-BackupLog "try $try failed: $problem"
    }
}

# Runs hidden once a week: without this, a dead backup would go unnoticed.
$text = "This week's copy of Tether's history failed.`n`n$problem`n`nLog: $dir\backup.log"
(New-Object -ComObject WScript.Shell).Popup($text, 0, 'Tether backup failed', 48) | Out-Null
exit 1
