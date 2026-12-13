# Start the CRX continuous loggers and the log viewers. Anything already
# listening on its port is skipped, so running this twice is harmless.
# Keep this file ASCII-only: Windows PowerShell 5.1 misreads BOM-less UTF-8.

$root   = $PSScriptRoot
$py     = 'C:\Users\HW-RACK\AppData\Local\Programs\Python\Python313\python.exe'
$logDir = 'C:\Users\HW-RACK\Desktop\log\_startup'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Write-Launch($msg) {
    Add-Content -Path "$logDir\launcher.log" -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg)
}

function Test-Listening($port) {
    return [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

function Start-IfDown($name, $port, $argList, $workDir = $root) {
    if (Test-Listening $port) { Write-Launch "$name : already running (port $port)"; return }
    Start-Process -FilePath $py -ArgumentList $argList -WorkingDirectory $workDir -WindowStyle Hidden `
        -RedirectStandardOutput "$logDir\$name.out.log" -RedirectStandardError "$logDir\$name.err.log"
    Write-Launch "$name : started"
}

# CoTerm owns the PDU (COM96) and serves MCP on 8767 (/mcp/PDU, /mcp/COM{N}).
# The harness drives ACC through it, so start it first. Check by process name,
# not port: the window is up a while before the MCP port opens.
$coterm = 'C:\Users\HW-RACK\Desktop\CoTerm_test_psj\CoTerm_psj_20261006.exe'
if (Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($coterm)) -ErrorAction SilentlyContinue) {
    Write-Launch "coterm : already running"
} elseif (Test-Path $coterm) {
    Start-Process -FilePath $coterm -WorkingDirectory (Split-Path $coterm -Parent)
    Write-Launch "coterm : started"
} else {
    Write-Launch "coterm : not found ($coterm)"
}

# Logger control port = 17000 + pdu_channel (config/duts.yaml).
Start-IfDown 'logger-xvm508'  17005 '-u continuous_log.py --dut xvm508'
Start-IfDown 'logger-trx3208' 17006 '-u continuous_log.py --dut trx3208'
Start-IfDown 'logger-vmc8pro' 17007 '-u continuous_log.py --dut vmc8pro'
Start-IfDown 'logger-crx3212' 17008 '-u continuous_log.py --dut crx3212'
Start-IfDown 'web_view'       8778  '-u web_view.py --no-browser'
Start-IfDown 'adb_web_view'   8779  '-u adb_web_view.py --no-browser'

# Harness monitors live in sibling folders. Paths are built from $root so this
# file stays ASCII-only (the parent folder name is Korean).
$parent = Split-Path $root -Parent
Start-IfDown 'harness_monitor' 8777 '-u monitor.py --no-browser' (Join-Path $parent 'crx-harness')
Start-IfDown 'xvd302_monitor'  8780 '-u monitor.py --no-browser' (Join-Path $parent 'xvd302-harness')
