#!/usr/bin/env python3
"""
Build the Orion Data plane.

    python scripts/build_data.py --from-mirror mirror.json   # bootstrap, no API
    python scripts/build_data.py --fetch                     # live, conditional GET
    python scripts/build_data.py --fetch --graphql           # live, batched
    python scripts/build_data.py --from-mirror ... --check   # CI gate

Outputs (see docs/DATA_CONTRACT.md):

    dist/index.json                 manifest of the data plane
    dist/catalog/<pp>.bin           tier 0 — browse / grid
    dist/versions/<pp>.bin          tier 1 — update check
    dist/detail/<h1>/<h2>/<id>.json tier 2 — app page
    dist/releases/<h1>/<h2>/<repo>.json  tier 3 — history, per repository
    dist/mirror.json                legacy shape for the shipped 2.x client
    dist/stars.json
    dist/build-report.json

Every file is written deterministically, so unchanged data produces unchanged
git blobs and costs nothing to commit.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import orion_data as od  # noqa: E402

USER_AGENT = "OrionData-Builder/3.0"
GITHUB_API = "https://api.github.com"

# Safety rails, in bytes. 100 MiB is a hard GitHub rejection.
WARN_FILE = 50 * 1024 * 1024
HARD_FILE = 100 * 1024 * 1024
REPO_SOFT = 1 * 1024 * 1024 * 1024


# --------------------------------------------------------------------------
# Upstream fetching
# --------------------------------------------------------------------------


def _request(url: str, headers: Dict[str, str], timeout: int = 30):
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_conditional(repos: Sequence[str],
                      cached: Dict[str, List[Dict[str, Any]]],
                      etags: Dict[str, str],
                      token: Optional[str],
                      per_page: int = 20,
                      workers: int = 6,
                      limit: int = 0,
                      budget: int = 900) -> Tuple[Dict[str, List[Dict[str, Any]]],
                                                  Dict[str, str], Dict[str, str]]:
    """
    One conditional GET per repository, ordered so the catalogue converges.

    A 304 costs no primary rate-limit budget, so a steady-state run is nearly
    free. The first run has no ETags at all and will exceed the 1,000/hour
    budget, so requests are prioritised: repositories with no stored ETag go
    first, and the run stops after `budget` requests. Each run therefore drains
    part of the cold backlog and finishes with a cheap steady state, instead of
    hammering the same first N repos forever.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    cold = [r for r in repos if r not in etags]
    warm = [r for r in repos if r in etags]
    ordered = cold + warm
    if limit:
        ordered = ordered[:limit]
    if budget and len(ordered) > budget:
        print(f"   budget: {budget} requests this run, {len(ordered) - budget} deferred")
        ordered = ordered[:budget]

    result = dict(cached)
    new_etags: Dict[str, str] = {}
    status: Dict[str, str] = {}
    aborted = 0

    def one(repo: str) -> Tuple[str, str, Optional[List[Dict[str, Any]]], str]:
        url = f"{GITHUB_API}/repos/{repo}/releases?per_page={per_page}"
        local = dict(headers)
        etag = etags.get(repo)
        if etag:
            local["If-None-Match"] = etag
        try:
            with _request(url, local) as response:
                body = json.loads(response.read() or b"[]")
                return repo, response.headers.get("ETag", ""), body, "200"
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return repo, etag or "", None, "304"
            if error.code in (403, 429):
                return repo, etag or "", None, f"{error.code}"
            if error.code == 404:
                return repo, etag or "", None, "404"
            return repo, etag or "", None, f"HTTP{error.code}"
        except Exception as error:                      # noqa: BLE001
            return repo, etag or "", None, f"ERR:{type(error).__name__}"

    # Chunked so a rate-limit wall stops the run instead of producing 400 more
    # pointless 403s.
    chunk = max(8, workers * 4)
    for start in range(0, len(ordered), chunk):
        batch = ordered[start:start + chunk]
        blocked = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for repo, etag, body, code in pool.map(one, batch):
                status[code] = status.get(code, 0) + 1
                if etag:
                    new_etags[repo] = etag
                elif code == "304" and repo in etags:
                    new_etags[repo] = etags[repo]
                if body is not None:
                    result[repo] = body
                if code in ("403", "429"):
                    blocked += 1
        if blocked and blocked >= max(4, len(batch) // 2):
            aborted = len(ordered) - (start + len(batch))
            print(f"   rate limited; deferring {aborted} repos to the next run")
            break

    print(f"   fetch: {status}")
    return result, new_etags, status


GRAPHQL_QUERY = """
query($owner:String!,$name:String!,$n:Int!){
  repository(owner:$owner,name:$name){
    releases(first:$n,orderBy:{field:CREATED_AT,direction:DESC}){
      nodes{
        tagName name isPrerelease publishedAt description
        releaseAssets(first:50){nodes{name size downloadUrl downloadCount}}
      }
    }
  }
}
"""


def _graphql_one(session_headers: Dict[str, str], repo: str, depth: int) -> Optional[List[Dict[str, Any]]]:
    owner, _, name = repo.partition("/")
    if not owner or not name:
        return None
    payload = json.dumps({"query": GRAPHQL_QUERY,
                          "variables": {"owner": owner, "name": name, "n": depth}}).encode()
    req = urllib.request.Request(f"{GITHUB_API}/graphql", data=payload,
                                headers={**session_headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            data = json.loads(response.read() or b"{}")
    except Exception:                                     # noqa: BLE001
        return None
    node = ((data.get("data") or {}).get("repository") or {}).get("releases") or {}
    nodes = node.get("nodes") or []
    releases = []
    for item in nodes:
        assets = ((item.get("releaseAssets") or {}).get("nodes")) or []
        releases.append({
            "tag_name": item.get("tagName"),
            "name": item.get("name"),
            "prerelease": bool(item.get("isPrerelease")),
            "published_at": item.get("publishedAt"),
            "body": item.get("description") or "",
            "assets": [{"name": a.get("name"), "size": a.get("size"),
                        "browser_download_url": a.get("downloadUrl"),
                        "download_count": a.get("downloadCount")} for a in assets],
        })
    return releases


def fetch_graphql(repos: Sequence[str], token: str, depth: int = 20,
                  changed_only: Optional[Sequence[str]] = None,
                  workers: int = 4) -> Dict[str, List[Dict[str, Any]]]:
    """
    Batched release lookup for the subset that conditional GET reported as
    changed. GraphQL costs 1 point per aliased repository against a 1,000
    point/hour budget for GITHUB_TOKEN, so only ever call it for the diff.
    """
    headers = {"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"}
    targets = list(changed_only if changed_only is not None else repos)
    out: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for repo, releases in zip(targets, pool.map(
                lambda r: _graphql_one(headers, r, depth), targets)):
            if releases is not None:
                out[repo] = releases
    return out


# --------------------------------------------------------------------------
# Non-GitHub fetching (GitLab / Codeberg)
# --------------------------------------------------------------------------
#
# fetch_conditional only speaks to the GitHub API. GitLab and Codeberg
# repositories 404 there, and because a failed fetch keeps the cached
# history, their release data stayed frozen at whatever the legacy-mirror
# bootstrap had loaded (found 2026-12-01: the whole Morphe catalogue kept
# serving pre-rebuild file sizes, and builds whose files were added after
# the bootstrap never reached the store at all). These fetchers produce
# the same release shape from each host's own API.
#
# Both APIs are public for public projects, so no token is needed, and the
# catalogue has only a few dozen such repos, so they are fetched
# unconditionally on every --fetch run instead of joining the ETag store.
# Any failure returns None and the caller keeps the previous history for
# that repo, exactly like a GitHub error does.

_GITLAB_GENERIC_RE = re.compile(r"/packages/generic/([^/]+)/([^/]+)/([^/]+)$")


def _iso_epoch(text: Any) -> int:
    """UTC epoch for an ISO-8601 timestamp (0 when unparseable).

    Unlike od._epoch this is timezone-safe: package file timestamps are
    UTC, and mktime would shift them by the build machine's offset."""
    try:
        return calendar.timegm(time.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:                                      # noqa: BLE001
        return 0


def _fetch_json(url: str, timeout: int = 30) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read() or b"null")


def _head_size(url: str, timeout: int = 20) -> int:
    """Content-Length of [url] after redirects; 0 when the host won't say."""
    req = urllib.request.Request(url, method="HEAD",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return int(response.headers.get("Content-Length") or 0)
    except Exception:                                      # noqa: BLE001
        return 0


def _gitlab_package_files(base: str, project_id: int,
                          cache: Dict[Tuple[str, str],
                                      Dict[str, Tuple[int, int]]],
                          package: str, version: str) -> Dict[str, Tuple[int, int]]:
    """file_name -> (size, created epoch) for one generic package version
    ({} on failure). The creation date is what lets the data plane stamp
    each file with its own upload date instead of the shared release date."""
    key = (package, version)
    if key in cache:
        return cache[key]
    files_map: Dict[str, Tuple[int, int]] = {}
    try:
        query = urllib.parse.urlencode({
            "package_type": "generic", "package_name": package,
            "package_version": version, "per_page": 100})
        packages = _fetch_json(f"{base}/projects/{project_id}/packages?{query}")
        package_id = (packages or [{}])[0].get("id")
        if package_id:
            page = 1
            while page <= 10:
                files = _fetch_json(
                    f"{base}/projects/{project_id}/packages/{package_id}"
                    f"/package_files?per_page=100&page={page}")
                if not files:
                    break
                for item in files:
                    files_map[str(item.get("file_name") or "")] = (
                        int(item.get("size") or 0),
                        _iso_epoch(item.get("created_at")))
                if len(files) < 100:
                    break
                page += 1
    except Exception:                                      # noqa: BLE001
        files_map = {}
    cache[key] = files_map
    return files_map


def fetch_gitlab(repo: str, domain: str = "gitlab.com",
                 per_page: int = 20) -> Optional[List[Dict[str, Any]]]:
    """
    Releases of a GitLab project in the GitHub shape the builder consumes.

    Asset sizes are not part of GitLab's release payload: links into a
    generic package take their size from that package's file list, every
    other link is HEADed. A link whose size cannot be determined keeps
    size 0 rather than dropping the asset.
    """
    if "/" not in repo or "://" in repo:
        return None
    base = f"https://{domain}/api/v4"
    try:
        project = _fetch_json(
            f"{base}/projects/{urllib.parse.quote(repo, safe='')}")
        project_id = int(project.get("id") or 0)
        if not project_id:
            return None
        raw = _fetch_json(
            f"{base}/projects/{project_id}/releases?per_page={per_page}")
    except Exception:                                      # noqa: BLE001
        return None
    if not isinstance(raw, list):
        return None

    size_cache: Dict[Tuple[str, str], Dict[str, Tuple[int, int]]] = {}
    releases: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        links = ((item.get("assets") or {}).get("links")) or []
        assets: List[Dict[str, Any]] = []
        for link in links:
            if not isinstance(link, dict):
                continue
            url = str(link.get("direct_asset_url") or link.get("url") or "")
            name = str(link.get("name") or "")
            if not url or not name:
                continue
            size = 0
            created = 0
            match = _GITLAB_GENERIC_RE.search(url)
            if match:
                files = _gitlab_package_files(
                    base, project_id, size_cache,
                    urllib.parse.unquote(match.group(1)),
                    urllib.parse.unquote(match.group(2)))
                # The link's display name need not be the file's name
                # (a link can be labelled just "APK"), so look the file up
                # by the file name in the URL first.
                entry = (files.get(urllib.parse.unquote(match.group(3)))
                         or files.get(name))
                if entry:
                    size, created = entry
            if not size:
                size = _head_size(url)
            assets.append({"name": name, "size": size,
                           "browser_download_url": url, "download_count": 0,
                           "created_at": created})
        releases.append({
            "tag_name": str(item.get("tag_name") or ""),
            "name": str(item.get("name") or item.get("tag_name") or ""),
            "prerelease": False,
            "published_at": str(item.get("released_at")
                                or item.get("created_at") or ""),
            "assets": assets,
        })
    return releases


def fetch_codeberg(repo: str, limit: int = 50) -> Optional[List[Dict[str, Any]]]:
    """Releases of a Codeberg (Gitea) repo, in the same GitHub shape."""
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name or "://" in repo:
        return None
    try:
        raw = _fetch_json(
            f"https://codeberg.org/api/v1/repos/{owner}/{name}"
            f"/releases?limit={limit}")
    except Exception:                                      # noqa: BLE001
        return None
    if not isinstance(raw, list):
        return None
    releases: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        assets = []
        for asset in item.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            url = str(asset.get("browser_download_url") or "")
            asset_name = str(asset.get("name") or "")
            if not url or not asset_name:
                continue
            assets.append({"name": asset_name,
                           "size": int(asset.get("size") or 0),
                           "browser_download_url": url,
                           "download_count": int(asset.get("download_count") or 0)})
        releases.append({
            "tag_name": str(item.get("tag_name") or ""),
            "name": str(item.get("name") or item.get("tag_name") or ""),
            "prerelease": bool(item.get("prerelease")),
            "published_at": str(item.get("published_at") or ""),
            "assets": assets,
        })
    return releases


def repo_providers(apps: Sequence[Dict[str, Any]]) -> Dict[str, Tuple[str, str]]:
    """repo key -> (provider, gitlab domain), as the catalogue declares it."""
    out: Dict[str, Tuple[str, str]] = {}
    for app in apps:
        key = od.repo_key_of(app)
        if not key:
            continue
        provider = od.provider_of(app) or "github"
        domain = ""
        if provider == "gitlab":
            domain = (str(app.get("gitlabDomain") or "gitlab.com")
                      .strip().lower() or "gitlab.com")
        current = out.get(key)
        if current is None or (current[0] != "github" and provider == "github"):
            out[key] = (provider, domain)
    return out


def refresh_non_github(targets: Sequence[Tuple[str, str, str]],
                       workers: int = 6) -> Dict[str, List[Dict[str, Any]]]:
    """
    Fetch every non-GitHub repo in [targets] ((repo, provider, domain)).

    Returns only the repos that fetched successfully; the caller overwrites
    history for those and keeps the cached history for the rest.
    """
    def one(target: Tuple[str, str, str]) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        repo, provider, domain = target
        if provider == "gitlab":
            return repo, fetch_gitlab(repo, domain or "gitlab.com")
        if provider == "codeberg":
            return repo, fetch_codeberg(repo)
        return repo, None

    out: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for repo, releases in pool.map(one, list(targets)):
            if releases is not None:
                out[repo] = releases
    return out


# --------------------------------------------------------------------------
# Stars
# --------------------------------------------------------------------------

STARS_QUERY = """
query($aliases:String!){
  %s
}
"""


def fetch_stars(repos: Sequence[str], token: str, previous: Dict[str, Any],
                budget: int = 900, cursor: int = 0,
                workers: int = 4) -> Tuple[Dict[str, Any], int]:
    """
    Refresh stargazer counts for a rotating slice of the catalogue.

    GraphQL costs 1 point per aliased `repository` against a 1,000 point/hour
    budget, so asking for every repo in one run would blow the limit and drop
    batches silently. Instead each run refreshes `budget` repos starting at a
    persisted cursor, so the whole catalogue is covered every few runs while
    every individual run stays legal.
    """
    headers = {"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    ordered = list(repos)
    if not ordered:
        return dict(previous), 0
    count = min(budget, len(ordered))
    window = [ordered[(cursor + i) % len(ordered)] for i in range(count)]
    batches = [window[i:i + 50] for i in range(0, len(window), 50)]

    def run(batch: Sequence[str]) -> Dict[str, Any]:
        parts = []
        for n, repo in enumerate(batch):
            owner, _, name = repo.partition("/")
            if not owner or not name:
                continue
            parts.append(f'r{n}: repository(owner: {json.dumps(owner)}, '
                         f'name: {json.dumps(name)}) {{ stargazerCount }}')
        if not parts:
            return {}
        payload = json.dumps({"query": "{" + " ".join(parts) + "}"}).encode()
        req = urllib.request.Request(f"{GITHUB_API}/graphql", data=payload, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                data = json.loads(response.read() or b"{}")
        except Exception:                                  # noqa: BLE001
            return {}
        out_ = {}
        for n, repo in enumerate(batch):
            node = ((data.get("data") or {}).get(f"r{n}") or {})
            if node.get("stargazerCount") is not None:
                out_[repo.lower()] = node["stargazerCount"]
        return out_

    merged = dict(previous)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(run, batches):
            merged.update(result)
    return merged, (cursor + count) % len(ordered)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def load_history(dist: str) -> Dict[str, List[Dict[str, Any]]]:
    """Reload tier 3 from the previous build so unchanged repos cost nothing."""
    root = os.path.join(dist, "releases")
    history: Dict[str, List[Dict[str, Any]]] = {}
    if not os.path.isdir(root):
        return history
    for base, _, files in os.walk(root):
        for name in files:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(base, name), "r", encoding="utf-8") as handle:
                    bucket = json.load(handle)
            except Exception:                              # noqa: BLE001
                continue
            if not isinstance(bucket, dict):
                continue
            for repo, payload in bucket.items():
                if not isinstance(payload, dict):
                    continue
                prefix = payload.get("p") or ""
                expanded = [od.expand_compact_release(r, repo, prefix)
                            for r in payload.get("r") or [] if isinstance(r, dict)]
                if expanded:
                    history[repo.lower()] = expanded
    return history


def check_limits(dist: str) -> int:
    """CI gate: fail if any artefact approaches a platform limit."""
    problems = 0
    total = 0
    biggest = ("", 0)
    for base, _, files in os.walk(dist):
        for name in files:
            path = os.path.join(base, name)
            size = os.path.getsize(path)
            total += size
            if size > biggest[1]:
                biggest = (os.path.relpath(path, dist), size)
            if size > HARD_FILE:
                print(f"  FAIL {os.path.relpath(path, dist)}: {size:,} B > 100 MiB hard limit")
                problems += 1
            elif size > WARN_FILE:
                print(f"  WARN {os.path.relpath(path, dist)}: {size:,} B > 50 MiB")
    print(f"\nlargest file : {biggest[0]} ({biggest[1]:,} B)")
    print(f"dist total   : {total:,} B ({total / 1024 / 1024:.1f} MB)")
    if total > REPO_SOFT:
        print(f"  WARN dist exceeds the 1 GB repository recommendation; "
              f"move tier 3 to release assets (see docs/SCALING.md §7.2)")
    return 1 if problems else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apps", default="apps.json")
    parser.add_argument("--out", default="dist")
    parser.add_argument("--from-mirror", metavar="PATH",
                        help="bootstrap release data from an existing mirror.json")
    parser.add_argument("--fetch", action="store_true", help="refresh from GitHub")
    parser.add_argument("--graphql", action="store_true", help="batch changed repos via GraphQL")
    parser.add_argument("--limit", type=int, default=0, help="only fetch N repos (testing)")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--history-depth", type=int, default=0,
                        help="releases to keep in tiers 2/3 (0 = all)")
    parser.add_argument("--part-bytes", type=int, default=1, choices=(1, 2),
                        help="tier 0/1 partitioning: 1 = 256 parts, 2 = 65,536")
    parser.add_argument("--mirror-max", type=int, default=45 * 1024 * 1024,
                        help="ceiling for the legacy mirror.json")
    parser.add_argument("--no-legacy-mirror", action="store_true")
    parser.add_argument("--check", action="store_true", help="run the capacity gate")
    parser.add_argument("--fetch-stars", action="store_true",
                        help="refresh a rotating slice of stargazer counts")
    parser.add_argument("--stars", default="", help="path to an existing stars.json to merge")
    args = parser.parse_args(argv)

    started = time.time()
    apps = od.load_apps(args.apps)
    repos = sorted({r for r in (od.repo_key_of(a) for a in apps) if r})
    print(f"apps: {len(apps):,}   repos: {len(repos):,}   target: {args.out}/")

    history: Dict[str, List[Dict[str, Any]]] = {}
    if args.from_mirror:
        print(f"bootstrap from {args.from_mirror}")
        history = od.releases_from_legacy_mirror(od.load_json(args.from_mirror))
        print(f"   {len(history):,} repos with release data")
    else:
        history = load_history(args.out)
        if history:
            print(f"reusing {len(history):,} repos from the previous build")

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if args.fetch:
        if not token:
            print("! no GH_TOKEN: 60 requests/hour. Pass a token in CI.")
        state_path = os.path.join(args.out, ".state", "etags.json")
        etags: Dict[str, str] = {}
        if os.path.exists(state_path):
            try:
                etags = json.load(open(state_path, encoding="utf-8"))
            except Exception:                              # noqa: BLE001
                etags = {}
        providers = repo_providers(apps)
        gh_repos = [r for r in repos
                    if providers.get(r, ("github", ""))[0] == "github"]
        other = [(r, providers[r][0], providers[r][1]) for r in repos
                 if providers.get(r, ("github", ""))[0] != "github"]
        # Rotate the fetch order each run. The 900-request budget only
        # covers part of the catalogue, and a fixed sorted order meant the
        # same head was refreshed every build while the tail (repos late in
        # the alphabet) never got fetched again, so their new releases
        # never appeared in the store.
        cursor_path = os.path.join(args.out, ".state", "fetch-cursor.json")
        cursor = 0
        if os.path.exists(cursor_path):
            try:
                cursor = int(json.load(open(cursor_path, encoding="utf-8")))
            except Exception:                              # noqa: BLE001
                cursor = 0
        if gh_repos:
            cursor %= len(gh_repos)
            gh_repos = gh_repos[cursor:] + gh_repos[:cursor]
        print(f"conditional refresh of {len(gh_repos):,} GitHub repos (cursor {cursor})")
        history, new_etags, status = fetch_conditional(
            gh_repos, history, etags, token, workers=args.workers, limit=args.limit)
        # Keep ETags for repos this run deferred: writing only the fetched
        # subset made the rest cold again next run, so the 900-request
        # budget ping-ponged and the deferred tail never converged.
        os.makedirs(os.path.join(args.out, ".state"), exist_ok=True)
        with open(cursor_path, "w", encoding="utf-8") as handle:
            json.dump(cursor + 900, handle)
        merged_etags = {r: etags[r] for r in gh_repos if r in etags}
        merged_etags.update(new_etags)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump(merged_etags, handle, sort_keys=True)
        changed = [r for r in gh_repos if status.get("200") and r not in etags]
        if args.graphql and token and changed:
            print(f"graphql refresh for {len(changed):,} changed repos")
            history.update(fetch_graphql(gh_repos, token, changed_only=changed))
        if other:
            refreshed = refresh_non_github(other, workers=args.workers)
            for repo, releases in refreshed.items():
                history[repo] = releases
            print(f"   non-GitHub refresh: {len(refreshed):,} of "
                  f"{len(other):,} repos updated")

    stars: Optional[Dict[str, Any]] = None
    stars_path = args.stars or os.path.join(args.out, "stars.json")
    if os.path.exists(stars_path):
        try:
            stars = od.load_json(stars_path)
        except Exception:                                  # noqa: BLE001
            stars = {}
    if args.fetch_stars:
        gh_repos = {od.repo_key_of(a) for a in apps if od.provider_of(a) == "github"}
        gh_only = [r for r in repos if r in gh_repos]
        if not token:
            print("! no GH_TOKEN: skipping stars (GraphQL needs auth)")
        else:
            state_dir = os.path.join(args.out, ".state")
            os.makedirs(state_dir, exist_ok=True)
            cursor_path = os.path.join(state_dir, "stars-cursor.json")
            cursor = 0
            if os.path.exists(cursor_path):
                try:
                    cursor = int(json.load(open(cursor_path, encoding="utf-8")).get("cursor", 0))
                except Exception:                          # noqa: BLE001
                    cursor = 0
            stars, cursor = fetch_stars(gh_only, token, stars or {}, cursor=cursor)
            with open(cursor_path, "w", encoding="utf-8") as handle:
                json.dump({"cursor": cursor}, handle)
            print(f"   stars: {len(stars):,} repos, next cursor {cursor}")

    config = od.BuildConfig(
        out_dir=args.out,
        part_bytes=args.part_bytes,
        history_depth=args.history_depth,
        mirror_max_bytes=args.mirror_max,
        write_legacy_mirror=not args.no_legacy_mirror,
    )
    report = od.build(apps, history, config, stars=stars)
    report.print()
    print(f"\nbuilt in {time.time() - started:.1f}s -> {args.out}/index.json")

    if args.check:
        print("\ncapacity gate")
        return check_limits(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
