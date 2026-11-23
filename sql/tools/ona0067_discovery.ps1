<# ona0067_discovery.ps1 - READ-ONLY check of what we can run on ONA0067 for the EHR extract. Changes nothing.
   Prints tool versions, paths, the Oracle connection target (host/port/service, never passwords) and network reach.
   No patient data. Safe to copy the output back.
   Run on ONA0067 in a PowerShell window: paste the whole file, or
       powershell -NoProfile -File \\tsclient\C\Users\lovin\Akhil\Jobs\Oregano\sql\tools\ona0067_discovery.ps1
   (if scripts are blocked by policy, paste it instead - do not change the policy). #>

function Show-Section([string]$t) { "`n=== $t ===" }

Show-Section "Machine"
"User: $env:USERDOMAIN\$env:USERNAME   Host: $env:COMPUTERNAME"
"OS: " + (Get-CimInstance Win32_OperatingSystem).Caption
Get-PSDrive -PSProvider FileSystem | Where-Object Used | ForEach-Object { "{0}: free {1:N1} GB" -f $_.Name, ($_.Free / 1GB) }

Show-Section "Python / Java / Oracle tools on PATH"
foreach ($c in "python", "py", "python3", "java", "sql", "sqlplus", "sqlldr", "expdp", "tnsping") {
    $cmd = Get-Command $c -ErrorAction SilentlyContinue
    if ($cmd) { "{0,-8} {1}" -f $c, $cmd.Source } else { "{0,-8} (not found)" -f $c }
}

Show-Section "Python details (version, pip, Oracle driver already installed?)"
$py = @("python", "py", "python3") | Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
if ($py) {
    & $py -c "import sys, ssl; print(sys.version.split()[0], sys.executable); print(ssl.OPENSSL_VERSION)"
    & $py -c "import importlib.util as u; [print(m, 'installed' if u.find_spec(m) else 'missing') for m in ('oracledb', 'cx_Oracle', 'pip')]"
}

Show-Section "SQL Developer installs and bundled SQLcl (sql.exe)"
$roots = @("C:\Program Files", "C:\Program Files (x86)", "C:\oracle", "C:\app", "D:\", "$env:LOCALAPPDATA", "$env:USERPROFILE")
foreach ($r in $roots) {
    if (Test-Path $r) {
        Get-ChildItem $r -Recurse -Depth 4 -Include sqldeveloper.exe, sql.exe, sqlplus.exe, oci.dll -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName }
    }
}

Show-Section "Oracle connection targets (SQL Developer connections.json and tnsnames.ora - host/port/service only)"
Get-ChildItem "$env:APPDATA\SQL Developer" -Recurse -Filter connections.json -ErrorAction SilentlyContinue | ForEach-Object {
    "file: $($_.FullName)"
    try {
        (Get-Content $_.FullName -Raw | ConvertFrom-Json).connections | ForEach-Object {
            $i = $_.info
            "  {0}: host={1} port={2} service={3} sid={4} type={5}" -f $_.name, $i.hostname, $i.port, $i.serviceName, $i.sid, $i.OracleConnectionType
        }
    } catch { "  (could not parse)" }
}
$tns = @($env:TNS_ADMIN) + (Get-ChildItem C:\ -Recurse -Depth 6 -Filter tnsnames.ora -ErrorAction SilentlyContinue | ForEach-Object DirectoryName)
$tns | Where-Object { $_ -and (Test-Path "$_\tnsnames.ora") } | Select-Object -Unique | ForEach-Object {
    "tnsnames: $_\tnsnames.ora"
    Select-String -Path "$_\tnsnames.ora" -Pattern "^\s*[A-Za-z0-9_.]+\s*=|HOST\s*=|PORT\s*=|SERVICE_NAME\s*=|SID\s*=" |
        ForEach-Object { "  " + $_.Line.Trim() }
}

Show-Section "Network reach (TCP connect only, nothing sent)"
foreach ($t in @("s3.amazonaws.com:443", "s3.us-east-1.amazonaws.com:443", "pypi.org:443", "www.google.com:443")) {
    $h, $p = $t.Split(":")
    $ok = (Test-NetConnection $h -Port $p -WarningAction SilentlyContinue).TcpTestSucceeded
    "{0,-34} {1}" -f $t, $(if ($ok) { "reachable" } else { "BLOCKED" })
}

Show-Section "Laptop drive shared through RDP"
"\\tsclient\C reachable: " + (Test-Path "\\tsclient\C")
