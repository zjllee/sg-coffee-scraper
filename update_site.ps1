# Update the sg-coffee-scraper site: scrape (zero-token local provider),
# then commit + push the regenerated outputs so GitHub Pages refreshes.
#
# Run:            powershell -File update_site.ps1
# Skip the push:  powershell -File update_site.ps1 -NoPush
param(
    [switch]$NoPush
)

$ErrorActionPreference = "Stop"
$repo = $PSScriptRoot
Set-Location $repo

# 1. Scrape with the local deterministic provider (no LLM, no API tokens)
& "$repo\.venv\Scripts\python.exe" "$repo\coffee_agent.py"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Scrape failed (exit $LASTEXITCODE); nothing committed."
    exit 1
}

# 2. Commit only if the outputs actually changed
git add coffees.json index.html coffee_report.html roaster_data.json archives/
git diff --cached --quiet
if ($LASTEXITCODE -eq 0) {
    Write-Output "No changes since last run; nothing to commit."
    exit 0
}

$stamp = Get-Date -Format "yyyy-MM-dd HH:mm"
git commit -m "Refresh coffee data ($stamp SGT, local provider)"
if ($LASTEXITCODE -ne 0) { Write-Error "Commit failed."; exit 1 }

# 3. Push so GitHub Pages redeploys
if ($NoPush) {
    Write-Output "Committed; push skipped (-NoPush)."
} else {
    git push origin main
    if ($LASTEXITCODE -ne 0) { Write-Error "Push failed; commit is local only."; exit 1 }
    Write-Output "Pushed. GitHub Pages will refresh in a minute or two."
}
