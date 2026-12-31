<#
.SYNOPSIS
  Runs the test suite in parallel in a throwaway Linux container.

.DESCRIPTION
  Builds the small test image (docker/test.Dockerfile; only changed files are
  copied again), then runs `manage.py test --parallel` with every core Docker
  has but one, SQLite in memory, no network, and removes the container after.
  Never touches the app's own containers, volumes or .env: the image has no
  .env in it and the container gets no volume and no network.

  Browser tests (tracker.tests_browser) need Chromium, which the image does
  not have. They run here on Windows instead (venv Python, test settings):
  after a full run only when templates, styles or scripts differ from master
  (-Browser forces them, -NoBrowser skips them), and whenever a label names
  them.

.EXAMPLE
  scripts\test.ps1                                   # full suite (+ browser tests if pages changed)
  scripts\test.ps1 SeedDemoCommandTests              # one class (tracker.tests is assumed)
  scripts\test.ps1 SeedDemoCommandTests.test_running_twice_skips_instead_of_duplicating
  scripts\test.ps1 tracker.tests_browser             # browser tests only, on Windows
  scripts\test.ps1 -Durations 20                     # also list the 20 slowest tests
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Labels,
    [int]$Parallel = 0,
    [int]$Durations = 0,
    [switch]$Browser,
    [switch]$NoBrowser
)
# Not 'Stop': Windows PowerShell 5.1 would treat the test runner's normal
# stderr output as an error. Exit codes are checked instead.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$image = 'spool-tests:local'

# stderr is passed through as plain text (PowerShell 5.1 would show each
# line as a red error record).
function Write-Plain { process { if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { $_ } } }

$full = -not $Labels -or $Labels.Count -eq 0
$Labels = @($Labels | Where-Object { $_ } | ForEach-Object { if ($_ -like 'tracker*') { $_ } else { "tracker.tests.$_" } })
$browserLabels = @($Labels | Where-Object { $_ -like 'tracker.tests_browser*' })
$dockerLabels = @($Labels | Where-Object { $_ -notlike 'tracker.tests_browser*' })
if ($full) { $dockerLabels = @('tracker') }

$extra = @()
if ($Durations -gt 0) { $extra += @('--durations', "$Durations") }
$status = 0

if ($dockerLabels.Count -gt 0) {
    docker build --quiet -f "$root/docker/test.Dockerfile" -t $image $root | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Error 'Building the test image failed.'; exit 1 }
    if ($Parallel -le 0) {
        $cpus = [int](docker info --format '{{.NCPU}}')
        $Parallel = [Math]::Max(1, $cpus - 1)
    }
    docker run --rm --network none --name "spool-tests-$PID" -e DJANGO_SECRET_KEY=test-only $image `
        python manage.py test --noinput --parallel $Parallel --exclude-tag browser @extra @dockerLabels 2>&1 | Write-Plain
    $status = $LASTEXITCODE
}

if ($full -and -not $NoBrowser) {
    $changed = @(git -C $root diff --name-only master) + @(git -C $root ls-files --others --exclude-standard)
    $pages = $changed | Where-Object { $_ -match '^(tracker/templates/|static/src/|static/js/)' }
    if ($Browser -or $pages) { $browserLabels = @('tracker.tests_browser') }
    else { Write-Output 'Browser tests skipped: no templates, styles or scripts differ from master (-Browser runs them).' }
}

if ($browserLabels.Count -gt 0) {
    Write-Output "Browser tests on Windows: $($browserLabels -join ' ')"
    # The venv lives in the main checkout; a git worktree has none of its own,
    # so look there too (git's common dir is the main checkout's .git).
    $python = Join-Path $root '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) {
        $common = git -C $root rev-parse --path-format=absolute --git-common-dir 2>$null
        if ($common) {
            $main = Join-Path (Split-Path -Parent $common) '.venv\Scripts\python.exe'
            if (Test-Path $main) { $python = $main }
        }
    }
    if (-not (Test-Path $python)) {
        Write-Output "Browser tests NOT run: no Python environment found at $root\.venv or in the main checkout. Create one (python -m venv .venv; pip install -r requirements.txt) or pass -NoBrowser."
        exit 1
    }
    Write-Output "Python: $python"
    # Like the Docker run: test-only keys (a worktree has no .env; tests never reach the network).
    if (-not $env:DJANGO_SECRET_KEY) { $env:DJANGO_SECRET_KEY = 'test-only' }
    if (-not $env:TMDB_API_KEY) { $env:TMDB_API_KEY = 'test-only' }
    $env:DATABASE_URL = 'sqlite:///' + (Join-Path $env:TEMP 'spool-browser-tests.sqlite3').Replace('\', '/')
    & $python "$root\manage.py" test --noinput --settings=spool.settings_test @extra @browserLabels 2>&1 | Write-Plain
    if ($LASTEXITCODE -ne 0) { $status = $LASTEXITCODE }
}
exit $status
