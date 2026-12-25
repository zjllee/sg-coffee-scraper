# Refresh the site on demand. Nothing is published unless you ask.
#
#   pwsh -File update_site.ps1               fetch shops older than 24 h, check, open a local preview
#   pwsh -File update_site.ps1 -Force        re-fetch every shop
#   pwsh -File update_site.ps1 -NoFetch      only re-check and preview what is already here
#   pwsh -File update_site.ps1 -Publish      re-check what you previewed, then commit and push it
#
# -AcceptDrop allows a fall in sellers or rows that you have reviewed.
param(
    [switch]$Publish,
    [switch]$Force,
    [switch]$NoFetch,
    [switch]$AcceptDrop,
    [switch]$NoPreview,
    [double]$MaxAge = 24,
    [int]$Port = 8017
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
Set-Location $PSScriptRoot
$python = "$PSScriptRoot\.venv\Scripts\python.exe"
$outputs = 'index.html', 'coffee_report.html', 'roaster_data.json', 'archives'

function Stop-OnFailure([string]$What) {
    if ($LASTEXITCODE -ne 0) { Write-Host "$What failed. Nothing was published." -ForegroundColor Red; exit 1 }
}

if ($Publish) {
    $branch = git branch --show-current
    if ($branch -ne 'main') { Write-Host "Publish from main, not '$branch'." -ForegroundColor Red; exit 1 }
    git diff --cached --quiet
    if ($LASTEXITCODE -ne 0) { Write-Host 'Other changes are already staged; commit or unstage them first.' -ForegroundColor Red; exit 1 }
}
git fetch --quiet origin main
Stop-OnFailure 'Reading the live version'
if ($Publish -and (git rev-parse HEAD) -ne (git rev-parse origin/main)) {
    Write-Host 'main differs from the live version. Push or pull those commits yourself first; this only publishes data.' -ForegroundColor Red
    exit 1
}

# -Publish never fetches prices: it ships exactly what was previewed.
if (-not $Publish -and -not $NoFetch) {
    $scrape = @("$PSScriptRoot\coffee_agent.py", '--max-age', $MaxAge)
    if ($Force) { $scrape += '--force' }
    & $python -X utf8 @scrape
    Stop-OnFailure 'Refresh'
}

& $python -X utf8 -m unittest discover -s tests
Stop-OnFailure 'Tests'
$check = @("$PSScriptRoot\check_site.py")
if ($AcceptDrop) { $check += '--accept-drop' }
& $python -X utf8 @check
Stop-OnFailure 'Data check'
node "$PSScriptRoot\tests\page_check.mjs"
Stop-OnFailure 'Page check'

if (-not $Publish) {
    Write-Host "`nAll checks passed. To publish: pwsh -File update_site.ps1 -Publish" -ForegroundColor Green
    if (-not $NoPreview) {
        Write-Host "Preview: http://localhost:$Port  (Ctrl+C to stop)"
        Start-Process "http://localhost:$Port"
        & $python -m http.server $Port --bind 127.0.0.1
    }
    exit 0
}

git add -- $outputs
Stop-OnFailure 'Stage'
git diff --cached --quiet
if ($LASTEXITCODE -ne 0) {
    git commit -m "Refresh coffee data ($(Get-Date -Format 'yyyy-MM-dd HH:mm') SGT)"
    Stop-OnFailure 'Commit'
}
git push origin main
Stop-OnFailure 'Push'
Write-Host 'Published. GitHub Pages will refresh in a minute or two.' -ForegroundColor Green
