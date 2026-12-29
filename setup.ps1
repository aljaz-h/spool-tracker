# One-shot setup: writes a working .env (random secret key, DB password and
# first admin password,
# prompts for the hostname you'll browse Spool through) and brings the
# stack up. Safe to re-run - it never overwrites an existing .env.
Set-Location $PSScriptRoot
$newAdminPassword = $null

$ErrorActionPreference = 'Stop'

function New-RandomHex($bytes) {
    # RandomNumberGenerator.Create() works on Windows PowerShell 5.1 and on
    # PowerShell 7; the static Fill() exists only on 7.
    $buf = New-Object byte[] $bytes
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($buf) } finally { $rng.Dispose() }
    -join ($buf | ForEach-Object { $_.ToString('x2') })
}

if (Test-Path .env) {
    Write-Host ".env already exists - leaving it alone. Delete it first if you want setup.ps1 to regenerate it."
} else {
    $secretKey = New-RandomHex 32
    $dbPassword = New-RandomHex 32
    $newAdminPassword = New-RandomHex 12

    # Checked before .env exists: a value that came out empty or only zeros
    # (what Windows PowerShell 5.1 produced before 0.215.1) must never end
    # up in a new install.
    $values = [ordered]@{ 'DJANGO_SECRET_KEY' = $secretKey; 'DB_PASSWORD' = $dbPassword; 'ADMIN_PASSWORD' = $newAdminPassword }
    foreach ($name in $values.Keys) {
        if ([string]::IsNullOrEmpty($values[$name]) -or $values[$name] -match '^0+$') {
            Write-Host "Could not make a random $name (it came out empty or only zeros). Nothing was written." -ForegroundColor Red
            Write-Host "Please report this with your PowerShell version ($($PSVersionTable.PSVersion))." -ForegroundColor Red
            exit 1
        }
    }

    $allowedHost = Read-Host "Hostname/IP you'll access Spool through [localhost]"
    if ([string]::IsNullOrWhiteSpace($allowedHost)) { $allowedHost = "localhost" }

    Copy-Item .env.example .env

    $content = Get-Content .env -Raw
    $content = $content -replace '(?m)^DJANGO_SECRET_KEY=.*$', "DJANGO_SECRET_KEY=$secretKey"
    $content = $content -replace '(?m)^DB_PASSWORD=.*$', "DB_PASSWORD=$dbPassword"
    $content = $content -replace '(?m)^DATABASE_URL=.*$', "DATABASE_URL=postgres://spool:$dbPassword@db:5432/spool"
    $content = $content -replace '(?m)^DJANGO_ALLOWED_HOSTS=.*$', "DJANGO_ALLOWED_HOSTS=$allowedHost"
    $content = $content -replace '(?m)^ADMIN_PASSWORD=.*$', "ADMIN_PASSWORD=$newAdminPassword"
    Set-Content .env -Value $content -Encoding utf8 -NoNewline

    Write-Host "Wrote .env with a random DJANGO_SECRET_KEY, DB_PASSWORD and ADMIN_PASSWORD."
    Write-Host "Edit .env now if you want Trakt/Simkl/TMDB integration or HTTPS via a reverse proxy - see docs/CONFIGURATION.md."
}

Write-Host "Starting Spool (this builds the image and runs migrations - first run can take a minute or two)..."
docker compose up -d --build

Write-Host ""
Write-Host "Done. Once 'docker compose ps' shows all five services healthy, open http://<the host you entered>:8000"
if ($newAdminPassword) {
    Write-Host "and sign in as 'admin' with this password (shown only now; you choose your own username and password at the first sign-in):"
    Write-Host ""
    Write-Host "    $newAdminPassword"
    Write-Host ""
} else {
    Write-Host "and sign in with ADMIN_USERNAME/ADMIN_PASSWORD from your existing .env - see docs/QUICKSTART.md's First login section."
}
