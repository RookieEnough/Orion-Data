<#
.SYNOPSIS
    Remove committed binaries from the whole git history.

.DESCRIPTION
    The two APKs under APKs/ were 67.7 MB of a 106 MB repository and nothing
    ever read them: the mirror workflows publish APKs to GitHub Releases, which
    have a 2 GiB per-file limit and do not count against repository size.

    Deleting the files from the working tree does NOT reduce the repository
    size, because the blobs stay reachable from history. This rewrites history
    instead.

    WARNING: rewriting changes every commit SHA. Forks diverge and open pull
    requests need rebasing. The `data` branch is force-pushed by its own
    workflow anyway, so only `main` matters. Run this once, during a quiet
    period.

    `main` is normally a protected branch, which blocks force-pushes. Either:
      * Settings > Rules > Rulesets > (the ruleset targeting main) > Edit >
        set "Block force pushes" to Disabled, or
      * Settings > Branches > Branch protection rules > main > Edit >
        tick "Allow force pushes"
      * or add "Repository admin" to the ruleset's Bypass list instead.
    Turn whichever you changed back on afterwards.

.PARAMETER Apply
    Actually rewrite and push. Without it, this runs as a dry run.

.EXAMPLE
    .\scripts\purge_binaries.ps1
    .\scripts\purge_binaries.ps1 -Apply

.NOTES
    Requires git-filter-repo:  pip install git-filter-repo
    This must be a full clone, not a partial one. If unsure, re-clone:
        git clone https://github.com/RookieEnough/Orion-Data.git
#>
[CmdletBinding()]
param(
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $repoRoot
try {
    if (-not (Test-Path (Join-Path $repoRoot '.git'))) {
        Write-Error "$repoRoot is not a git clone. Clone it first: git clone https://github.com/RookieEnough/Orion-Data.git"
        return
    }

    # git-filter-repo is a Python package; the module entry point works even when
    # the console script is not on PATH.
    $filterRepo = $null
    if (Get-Command git-filter-repo -ErrorAction SilentlyContinue) {
        $filterRepo = @('git-filter-repo')
    } else {
        & python -c "import git_filter_repo" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $filterRepo = @('python', '-m', 'git_filter_repo')
        }
    }
    if (-not $filterRepo) {
        Write-Error "git-filter-repo not found. Install it with: pip install git-filter-repo"
        return
    }

    Write-Host '== current repository size ==' -ForegroundColor Cyan
    git count-objects -vH | ForEach-Object { "  $_" }

    Write-Host ''
    Write-Host '== largest blobs reachable from history ==' -ForegroundColor Cyan
    $blobs = git -c core.quotepath=false rev-list --objects --all |
        git cat-file --batch-check='%(objecttype) %(objectname) %(objectsize) %(rest)' |
        Where-Object { $_ -like 'blob *' } |
        ForEach-Object {
            $parts = $_ -split ' ', 4
            [pscustomobject]@{
                MB   = [math]::Round([int64]$parts[2] / 1MB, 2)
                Path = if ($parts.Count -ge 4) { $parts[3] } else { '' }
            }
        } |
        Sort-Object MB -Descending |
        Select-Object -First 10
    $blobs | ForEach-Object { "  {0,10:N2} MB  {1}" -f $_.MB, $_.Path }

    Write-Host ''
    Write-Host '== patterns to purge ==' -ForegroundColor Cyan
    foreach ($p in @('APKs/', '*.apk', '*.aab', '*.apks', '*.xapk')) { "  $p" }

    if (-not $Apply) {
        Write-Host ''
        Write-Host 'Dry run. Re-run with -Apply to rewrite history.' -ForegroundColor Yellow
        return
    }

    Write-Host ''
    Write-Host '== rewriting history ==' -ForegroundColor Cyan
    # filter-repo removes 'origin' on purpose so a rewrite is never pushed to the
    # wrong place; it is re-added below.
    $filterArgs = @(
        '--force', '--invert-paths',
        '--path', 'APKs/',
        '--path-glob', '*.apk',
        '--path-glob', '*.aab',
        '--path-glob', '*.apks',
        '--path-glob', '*.xapk'
    )
    if ($filterRepo.Count -gt 1) {
        & $filterRepo[0] $filterRepo[1..($filterRepo.Count - 1)] @filterArgs
    } else {
        & $filterRepo[0] @filterArgs
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Error "git-filter-repo failed with exit code $LASTEXITCODE"
        return
    }

    Write-Host ''
    Write-Host '== size after rewrite (local) ==' -ForegroundColor Cyan
    git count-objects -vH | ForEach-Object { "  $_" }

    Write-Host ''
    Write-Host '== pushing rewritten main ==' -ForegroundColor Cyan
    $remote = git remote
    if ($remote -notcontains 'origin') {
        git remote add origin 'https://github.com/RookieEnough/Orion-Data.git'
    }
    git push --force origin main
    if ($LASTEXITCODE -ne 0) {
        Write-Host ''
        Write-Host 'Push rejected.' -ForegroundColor Yellow
        Write-Host 'If it says "Protected branch update failed" / "Cannot force-push",' -ForegroundColor Yellow
        Write-Host 'temporarily allow force pushes on main, then run:' -ForegroundColor Yellow
        Write-Host '    git push --force origin main' -ForegroundColor Yellow
        Write-Host 'and re-enable the protection afterwards.' -ForegroundColor Yellow
        return
    }

    $size = (Invoke-RestMethod 'https://api.github.com/repos/RookieEnough/Orion-Data').size
    Write-Host ''
    Write-Host "Repository size reported by GitHub: $size KB" -ForegroundColor Green
    Write-Host 'The old blobs are reclaimed when GitHub garbage-collects the repository;'
    Write-Host 'that usually happens within the hour, occasionally within a day.'
}
finally {
    Pop-Location
}
