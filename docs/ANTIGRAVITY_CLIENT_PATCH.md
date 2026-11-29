# Task: move Orion Store off `mirror.json` onto the tiered data plane

You are patching two repositories on this machine. Work through the tasks in order, build after each, and do not skip the verification steps.

| Repo | Path | Stack |
|---|---|---|
| Orion Data (backend) | `E:\Orion-Data-main\Orion-Data-main` | Python 3, stdlib only |
| Orion Store (Android app) | `E:\Orion-Store-main\Orion-RE` | Kotlin, Jetpack Compose, Gradle |

Build command for the app (the system `java` is 1.7 and will not work — use Android Studio's JBR):

```powershell
$env:JAVA_HOME = 'C:\Program Files\Android\Android Studio\jbr'
cd E:\Orion-Store-main\Orion-RE
.\gradlew.bat :app:compileDebugKotlin
```

---

## 0. Background — what changed and why

The Orion-Data backend used to publish one monolithic `mirror.json` (48.4 MB at 1,734 apps). That file is O(apps × releases × assets); it reached 46% of GitHub's hard 100 MiB per-file limit, and the whole storefront would have frozen at ~3,759 apps.

It has been replaced by a **tiered data plane**. Already deployed and live on the `data` branch:

```
https://raw.githubusercontent.com/RookieEnough/Orion-Data/data/
  index.json                      ~1.6 KB   manifest: schema, apps, repos, part_bytes
  catalog/<pp>.bin                203 B/app browsable metadata (binary)
  versions/<pp>.bin                23 B/app id -> latest version (binary)
  detail/<h1>/<h2>.json           828 B/app description, screenshots (lazy)
  releases/<h1>/<h2>.json       4,112 B/app release history, keyed by REPOSITORY (lazy)
  mirror.json                     legacy, still published for the 2.x client
  apps.json                       NOT YET PUBLISHED — added in Task 1
```

The Android app currently downloads `mirror.json` (~19.6 MB, grows with every app) on every cold start, alongside `apps.json` (~2.5 MB). That download is the thing we are removing.

**The new deal:** boot fetches `config.json` + `apps.json` + `stars.json` only. Release data (which assets exist, their URLs, their sizes) is fetched **per repository, on demand**, from `releases/<h1>/<h2>.json`.

---

## 1. Non-negotiable rules

1. **Do not delete the legacy mirror code.** `fetchMirror`, `decodeMirror`, `MIRROR_URLS`, `MIRROR_JSON` all stay. Old devices keep using them; this app just stops calling them at boot. Everything you add must degrade to the old behaviour if a tier file is missing.
2. **Never rebuild an asset URL from an asset name.** Hosts URL-encode names inconsistently (GitHub turns `+` into `%2B`). The data plane stores a per-repository prefix `p` and only omits a URL when it is exactly `prefix + tag + "/" + name`. Always use the stored `u` when non-empty.
3. **Do not change `AppItem`, `Release`, `VersionOption` or any `@Serializable` class.** Only additive changes to `Defaults`.
4. **Do not change any UI file.** No string resources, no composables.
5. Kotlin arithmetic on `Long` wraps on overflow. The FNV-1a hash below depends on that. Do not "fix" it with `Math.multiplyExact` or checked maths.

---

## 2. Task 1 — Orion-Data: publish a resolved `apps.json`

**Why:** the app's storefront cards show an app's version and size. Those used to come from `mirror.json`. `main/apps.json` still contains placeholders (`"version": "Latest"`, `"size": "Varies"`) for most apps. If we simply stop fetching the mirror, every card would say "Latest".

`orion_data.py` already has a `resolve_app()` that fills these in from the release data. We just need to publish the result.

### File: `E:\Orion-Data-main\Orion-Data-main\scripts\orion_data.py`

Find this block inside `def build(...)`:

```python
    # Resolve the live version and size once, here, so every client gets them
    # for free instead of fetching tier 3 to label a card.
    resolved = [resolve_app(app, releases_by_repo) for app in apps]
    live = sum(1 for a, r in zip(apps, resolved) if a.get("version") != r.get("version"))
    if live:
        report.notes.append(
            f"{live:,} of {len(apps):,} apps had their placeholder version replaced "
            f"by the live tag from the release data")
```

Immediately **after** it, add:

```python
    # Published for the client: apps.json with `version` and `size` already
    # resolved from the release data, so a card is complete with no mirror fetch.
    apps_blob = _dumps(resolved)
    _write(os.path.join(out, "apps.json"), apps_blob)
    report.tiers["apps.json (resolved)"] = TierStat("apps.json (resolved)", 1, len(apps_blob), len(apps_blob), "apps.json")
```

`_dumps` and `_write` are already defined in that module; `TierStat` is already imported. Do not add anything else.

### Verify Task 1

```powershell
cd E:\Orion-Data-main\Orion-Data-main
python scripts/build_data.py --from-mirror .cache/mirror.json --check
python -c "import json; d=json.load(open('dist/apps.json',encoding='utf-8')); print(len(d), sum(1 for a in d if a.get('version') not in (None,'','Latest')), 'with a real version')"
```

Expect `1734` and roughly `1382` with a real version. Then commit and push Orion-Data and run the **Build Data Plane** workflow once. Confirm before moving on:

```powershell
(Invoke-WebRequest -Method Head 'https://raw.githubusercontent.com/RookieEnough/Orion-Data/data/apps.json').StatusCode
```

Must be `200`. **Do not proceed to Task 2 until this returns 200** — otherwise the app will boot with no catalogue.

---

## 3. Task 2 — Orion-Store: stop downloading `mirror.json`

Five files change. One is new.

### 3.1 New file

`app/src/main/java/com/orion/store/data/OrionDataPlane.kt`

```kotlin
package com.orion.store.data

/**
 * Addressing for the Orion data plane (schema 3).
 *
 * Every path is computed from a key with FNV-1a/64, so a lookup never needs an
 * index fetch. The algorithm matches `shard_path()` in Orion-Data's
 * `scripts/orion_data.py`; both are covered by tests on the data side.
 *
 * Kotlin `Long` arithmetic wraps on overflow, which is exactly what FNV-1a
 * needs. Do not replace it with checked mathematics.
 */
object OrionDataPlane {
    private val HEX = "0123456789abcdef".toCharArray()

    fun fnv1a64(key: String): Long {
        var h = -3750763034362895579L          // 0xCBF29CE484222325 as a signed Long
        for (byte in key.toByteArray(Charsets.UTF_8)) {
            h = h xor (byte.toLong() and 0xFFL)
            h *= 0x100000001B3L                // 0x100000001B3
        }
        return h
    }

    /** The `releases/<h1>/<h2>.json` bucket a repository key lives in. */
    fun shardOf(key: String): Pair<String, String> {
        val h = fnv1a64(key)
        return hex2(h) to hex2(h ushr 8)
    }

    private fun hex2(bits: Long): String {
        val v = (bits and 0xFFL).toInt()
        return "${HEX[v ushr 4]}${HEX[v and 0x0F]}"
    }
}
```

### 3.2 `data/Models.kt`

Replace this single line inside `object Defaults`:

```kotlin
    val APPS_URLS = CONFIG_URLS.map { it.replace("config.json", "apps.json") }
```

with:

```kotlin
    /**
     * The tiered data plane. Release history is no longer one monolithic mirror.json:
     * it is one small bucket per repository, fetched on demand.
     */
    const val DATA_BASE = "https://raw.githubusercontent.com/RookieEnough/Orion-Data/data/"
    /**
     * apps.json as the build publishes it: `version` and `size` already resolved from the
     * release data, so a card is complete without downloading the mirror. Same JSON shape
     * as apps.json on `main`; that file stays the human-edited source.
     */
    val APPS_URLS = listOf(
        "https://raw.githubusercontent.com/RookieEnough/Orion-Data/data/apps.json",
        "https://gitlab.com/Grininja/orion-data/-/raw/data/apps.json",
        "https://codeberg.org/RookieZ/Orion-Data/raw/branch/data/apps.json",
        "https://cdn.jsdelivr.net/gh/RookieEnough/Orion-Data@data/apps.json",
    )
```

Keep `CONFIG_URLS`, `MIRROR_URLS`, `MIRROR_JSON`, `MIRROR_LABELS` exactly as they are. The four lists must stay index-aligned (all length 4) because `loadCatalogFromHosts` pairs them by index.

### 3.3 `data/CatalogProcessor.kt`

**Edit A —** find inside `fun processItem(app: AppItem, mirror: Map<String, List<Release>>)` the block that starts at `val key = when {` and ends at `?: return app`. It currently reads:

```kotlin
        val key = when {
            !app.githubRepo.isNullOrEmpty() -> "github::github.com::${app.githubRepo.lowercase()}"
            !app.gitlabRepo.isNullOrEmpty() -> "gitlab::${app.gitlabDomain?.ifEmpty { null } ?: "gitlab.com"}::${app.gitlabRepo.lowercase()}"
            !app.codebergRepo.isNullOrEmpty() -> "codeberg::codeberg.org::${app.codebergRepo.lowercase()}"
            else -> null
        }
        val clean = url.replace(REPO_HOST, "").removeSuffix("/").removeSuffix(".git").removeSuffix("/").lowercase()
        val bareGithub = app.githubRepo?.lowercase()
        val bareGitlab = app.gitlabRepo?.lowercase()
        val bareCodeberg = app.codebergRepo?.lowercase()
        val releases = key?.let { mirror[it.lowercase()] }
            ?: mirror[clean]
            ?: bareGithub?.let { mirror[it] }
            ?: bareGitlab?.let { mirror[it] }
            ?: bareCodeberg?.let { mirror[it] }
            ?: return app
```

Replace the whole block with:

```kotlin
        val releases = mirrorKeys(app).firstNotNullOfOrNull { mirror[it] } ?: return app
```

Leave the three lines above it (`val url`, `val gh`, `val gl`, `val cb` and the early `return app`) untouched. Nothing after this block uses `key`, `clean` or the `bare*` locals.

**Edit B —** add these three members to `object CatalogProcessor`, immediately **after** `fun decodeMirror(...)` and **before** `fun carryVersions(...)`:

```kotlin
    /**
     * Every key [processItem] will look up for [app], in the order it tries them.
     * Lets a caller hand `processItem` a map keyed by the plain `owner/repo` the
     * data plane uses for its buckets.
     */
    fun mirrorKeys(app: AppItem): List<String> {
        val key = when {
            !app.githubRepo.isNullOrEmpty() -> "github::github.com::${app.githubRepo.lowercase()}"
            !app.gitlabRepo.isNullOrEmpty() -> "gitlab::${app.gitlabDomain?.ifEmpty { null } ?: "gitlab.com"}::${app.gitlabRepo.lowercase()}"
            !app.codebergRepo.isNullOrEmpty() -> "codeberg::codeberg.org::${app.codebergRepo.lowercase()}"
            else -> null
        }
        val clean = app.repoUrl.orEmpty().replace(REPO_HOST, "").removeSuffix("/").removeSuffix(".git").removeSuffix("/").lowercase()
        return listOfNotNull(
            key?.lowercase(), clean.ifEmpty { null },
            app.githubRepo?.lowercase(), app.gitlabRepo?.lowercase(), app.codebergRepo?.lowercase(),
        ).distinct()
    }

    /**
     * One repository's release history from tier 3 of the data plane.
     *
     * Bucket shape (`docs/DATA_CONTRACT.md` §7 in Orion-Data):
     *   { "owner/repo": { "p": "<asset url prefix>", "r": [ {
     *       "t": tag, "n": name, "p": 0|1, "d": epochSeconds, "b": base override,
     *       "a": [ { "n": file, "s": size, "u": url or "", "c": downloads } ] } ] } }
     *
     * `u` is "" when the URL is exactly `base + n`, so it is rebuilt here. Never
     * rebuild from the file name alone: hosts encode names inconsistently.
     */
    fun releasesFromBucket(repo: String, root: JsonElement?): List<Release> {
        val bucket = (root as? JsonObject)?.get(repo.lowercase()) as? JsonObject ?: return emptyList()
        val repoPrefix = (bucket["p"] as? JsonPrimitive)?.contentOrNull.orEmpty()
        val entries = bucket["r"] as? JsonArray ?: return emptyList()
        return entries.mapNotNull { entry ->
            val o = entry as? JsonObject ?: return@mapNotNull null
            fun s(k: String) = (o[k] as? JsonPrimitive)?.contentOrNull.orEmpty()
            val tag = s("t")
            val stored = s("b")
            val base = when {
                stored.isEmpty() -> if (repoPrefix.isEmpty()) "" else "$repoPrefix$tag/"
                stored.startsWith("http") -> stored
                else -> repoPrefix + stored
            }
            var got = 0L
            val assets = (o["a"] as? JsonArray).orEmpty().mapNotNull { a ->
                val ao = a as? JsonObject ?: return@mapNotNull null
                val n = (ao["n"] as? JsonPrimitive)?.contentOrNull.orEmpty()
                val url = ((ao["u"] as? JsonPrimitive)?.contentOrNull.orEmpty()).ifEmpty { base + n }
                val count = (ao["c"] as? JsonPrimitive)?.longOrNull ?: 0L
                if ("apk" !in n.lowercase() && ".apk" !in url.lowercase()) null
                else { got += count; Triple(n, url, (ao["s"] as? JsonPrimitive)?.longOrNull) }
            }
            if (assets.isEmpty()) null
            else Release(tag, s("n").ifEmpty { tag }, s("p") == "1", epochIso(s("d").toLongOrNull()), assets, got)
        }
    }

    /** Epoch seconds to the ISO-8601 string [processItem] parses. */
    private fun epochIso(seconds: Long?): String =
        if (seconds == null || seconds <= 0) "" else runCatching { Instant.ofEpochSecond(seconds).toString() }.getOrDefault("")
```

`JsonObject`, `JsonArray`, `JsonPrimitive`, `contentOrNull`, `longOrNull` and `java.time.Instant` are already imported in that file. `REPO_HOST` is a private val in the same object, so it is reachable.

### 3.4 `data/Repository.kt`

**Edit A — imports.** Add `JsonObject` to the kotlinx imports near the top:

```kotlin
import kotlinx.serialization.json.JsonObject
```

**Edit B — the new release-tier loader.** Add this block inside `class Repository(private val ctx: Context)`, immediately **after** the `saveCache` function and **before** `suspend fun loadCatalog(...)`:

```kotlin
    // region release tier
    /** Parsed buckets, kept for the session. A bucket holds a few dozen repositories, so a
     *  second app in the same bucket costs no request. */
    private val bucketCache = java.util.concurrent.ConcurrentHashMap<String, Map<String, List<CatalogProcessor.Release>>>()

    /**
     * One repository's release history from tier 3 of the data plane.
     * Empty when the repository has no releases, or the tier is unreachable.
     */
    suspend fun releasesFor(repo: String): List<CatalogProcessor.Release> {
        val key = repo.trim().trim('/').lowercase()
        if (key.isEmpty()) return emptyList()
        val (h1, h2) = OrionDataPlane.shardOf(key)
        val url = Defaults.DATA_BASE + "releases/$h1/$h2.json"
        bucketCache[url]?.let { return it[key].orEmpty() }
        val root = withContext(Dispatchers.IO) { fetchBucket(url) } ?: return emptyList()
        val parsed = (root as? JsonObject)?.keys.orEmpty().associate { k ->
            k.lowercase() to CatalogProcessor.releasesFromBucket(k, root)
        }
        bucketCache[url] = parsed
        return parsed[key].orEmpty()
    }

    /** Every host that serves raw GitHub, so a network that blocks raw.githubusercontent still works. */
    private suspend fun fetchBucket(url: String): JsonElement? {
        for (u in rawMirrors(url)) {
            val text = runCatching { Net.text(u, c = Net.catalog) }.getOrNull() ?: continue
            return runCatching { json.parseToJsonElement(text) }.getOrNull() ?: continue
        }
        return null
    }
    // endregion
```

**Edit C — make the mirror optional.** Four small signature changes.

1. In `suspend fun loadCatalog(s: Settings, manual: Boolean)`, change the signature to:

```kotlin
    suspend fun loadCatalog(s: Settings, manual: Boolean, withMirror: Boolean = true): CatalogLoad {
```

2. In the dev-config branch of `loadCatalog`, the call
   `fetchSet(cfg, null, null, ts, a)` becomes
   `fetchSet(cfg, null, null, ts, a, mirrorEnabled = withMirror)`.
   The call `loadCatalogFromHosts(ts = ts)` becomes
   `loadCatalogFromHosts(ts = ts, mirrorEnabled = withMirror)`.

3. In `private suspend fun fetchSet(...)` add a parameter after `starsEnabled`:

```kotlin
            mirrorEnabled: Boolean = true,
```

   and change the mirror job to:

```kotlin
            val mirror = async {
                if (!mirrorEnabled) null
                else if (strict) fetchMirrorDirect(mirrorUrl, a, catalogClient)
                else fetchMirror(mirrorUrl, a, catalogClient)
            }
```

4. In `internal suspend fun loadCatalogFromHosts(...)` add a parameter after `starsEnabled`:

```kotlin
            mirrorEnabled: Boolean = true,
```

   and pass it through in the `fetchSet(...)` call:

```kotlin
                        starsEnabled = starsEnabled,
                        mirrorEnabled = mirrorEnabled,
```

Leave `fetchMirror`, `fetchMirrorDirect`, `decodeMirror` and `Defaults.MIRROR_URLS` in place — older builds and the dev-config path still use them.

### 3.5 `ui/MainViewModel.kt`

**Edit A — stop fetching the mirror at boot.** Line ~625:

```kotlin
            val r = repo.loadCatalog(st, manual)
```

becomes

```kotlin
            val r = repo.loadCatalog(st, manual, withMirror = false)
```

**Edit B — kick off the background hydrate.** Immediately after the `process(...)` call that follows it:

```kotlin
            process(if (r.config == null && d.apps.isNotEmpty()) null else r.rawApps, r.mirror, r.stars)
```

add:

```kotlin
            // Release data is no longer part of the boot payload. Resolve the apps this device
            // actually has installed, in the background, so the Updates tab stays correct.
            launch { hydrateInstalled() }
```

**Edit C — the three helpers.** Add them in the `// region catalog` block, after `private suspend fun process(...)` and before `fun reload()`:

```kotlin
    /** Fills in download URLs and version lists for installed apps from the release tier. */
    private suspend fun hydrateInstalled() {
        val installed = s.installedVersions.keys
        if (installed.isEmpty()) return
        val targets = allApps().filter { it.id in installed && it.availableVersions.isEmpty() }
        if (targets.isEmpty()) return
        val resolved = withContext(Dispatchers.IO) {
            targets.mapNotNull { resolveReleases(it) }.associateBy { it.id }
        }
        if (resolved.isNotEmpty()) applyResolved(resolved)
    }

    /**
     * Fetch one app's repository release history and run it through [CatalogProcessor.processItem],
     * so all the version / architecture / stream logic stays in one place. Null when the repo has
     * no releases or the tier could not be reached.
     */
    private suspend fun resolveReleases(app: AppItem): AppItem? {
        val repo = appRepo(app)?.repoPath ?: return null
        val releases = runCatching { repo.releasesFor(repo) }.getOrDefault(emptyList())
        if (releases.isEmpty()) return null
        val keyed = (CatalogProcessor.mirrorKeys(app) + repo.lowercase()).distinct().associateWith { releases }
        val resolved = withContext(Dispatchers.Default) { CatalogProcessor.processItem(app, keyed) }
        return resolved.takeIf { it.availableVersions.isNotEmpty() }
    }

    /** Merges freshly resolved apps back into the visible state. */
    private fun applyResolved(resolved: Map<String, AppItem>) {
        upd { st -> st.copy(apps = st.apps.map { resolved[it.id] ?: it }, importedApps = st.importedApps.map { resolved[it.id] ?: it }) }
        selectedApp?.let { cur -> resolved[cur.id]?.let { selectedApp = it } }
    }
```

**Edit D — resolve on first open.** In `private fun showSelectedApp(app: AppItem, from: String? = null)`, after the existing `syncApp` block, add:

```kotlin
        // Releases are fetched on demand now: a card can be opened before its URL is known.
        if (app.downloadUrl == "#" && app.availableVersions.isEmpty()) viewModelScope.launch {
            val resolved = resolveReleases(app) ?: return@launch
            applyResolved(mapOf(resolved.id to resolved))
        }
```

**Edit E — resolve before an install.** In `fun download(app: AppItem, url: String? = null, auto: Boolean = false, allowMobile: Boolean = false)`, insert directly after the first line (the `externalApps[app.id] = app` line) and **before** `d.readyToInstall[app.id]?.let { ... }`:

```kotlin
        // The URL for an app that has never been opened lives in the release tier, not at boot.
        if (url == null && app.downloadUrl == "#" && app.availableVersions.isEmpty()) {
            if (!initializing.add(app.id)) return
            viewModelScope.launch {
                val resolved = resolveReleases(app)
                initializing.remove(app.id)
                if (resolved == null) { if (!auto) toast("No download link for ${app.name} yet"); return@launch }
                applyResolved(mapOf(resolved.id to resolved))
                download(resolved, null, auto, allowMobile)
            }
            return
        }
```

`initializing` is the existing `private val initializing = mutableSetOf<String>()` at ~line 181; removing the id before recursing is what lets the real body run its own `initializing.add`.

---

## 4. Verification

### 4.1 It compiles

```powershell
$env:JAVA_HOME = 'C:\Program Files\Android\Android Studio\jbr'
cd E:\Orion-Store-main\Orion-RE
.\gradlew.bat :app:compileDebugKotlin
```

Must report `BUILD SUCCESSFUL`. If it fails, fix the compile error — do not weaken the patch to make it compile.

### 4.2 The hash matches the backend

This is the one thing that silently breaks everything if it is wrong, so check it explicitly. Add this temporary test, run it, then delete it:

`app/src/test/java/com/orion/store/PlaneHashTest.kt`

```kotlin
package com.orion.store

import com.orion.store.data.OrionDataPlane
import org.junit.Assert.assertEquals
import org.junit.Test

class PlaneHashTest {
    @Test fun matchesBackendVectors() {
        // Generated by shard_path() in Orion-Data's scripts/orion_data.py
        assertEquals("fossifyorg/contacts" to "7e2a1b", "PLACEHOLDER")
    }
}
```

Get the real vectors from the backend and paste them in:

```powershell
cd E:\Orion-Data-main\Orion-Data-main
python -c "import sys; sys.path.insert(0,'scripts'); import orion_data as od; [print(k, od.shard_path(k,2)) for k in ['fossifyorg/contacts','T8RIN/ImageToolbox','grininja/community-builds','elastic-rock/keepscreenon']]"
```

Format each result as `assertEquals("a" to "b", OrionDataPlane.shardOf(key).let { it.first to it.second })` — or simply assert the concatenation, e.g. for a repo whose pair is `("a4","0c")` write `assertEquals("a4/0c", OrionDataPlane.shardOf(key).let { "${it.first}/${it.second}" })`. All four must pass.

Then run:

```powershell
.\gradlew.bat :app:testDebugUnitTest --tests "*PlaneHashTest*"
```

### 4.3 It still boots and downloads

Install on a device and check, in this order:

1. **Cold start with airplane mode off.** The grid paints. Every card shows a real version (`1.6.0`, `v1.29.1`) — *not* `Latest`. If cards say `Latest`, `data/apps.json` is not being served; go back to Task 1.
2. **Watch the network.** There must be **no** request to `.../data/mirror.json`. `apps.json` should be ~2.5 MB, not ~19.6 MB.
3. **Open any app that says "Latest" on its card.** The detail sheet opens, and within a second or two the download button becomes live. That is the lazy tier-3 fetch.
4. **Install it.** The download starts and completes.
5. **Updates tab.** Installed apps still show available updates after a cold start (that is `hydrateInstalled`).
6. **Offline cold start.** Previously cached catalogue still paints; no crash.

If step 3 or 4 fails, check `Releases` bucket parsing first — log the URL `Defaults.DATA_BASE + "releases/" + h1 + "/" + h2 + ".json"` and open it in a browser. It should contain `{"owner/repo": {"p": "...", "r": [...]}}`.

---

## 5. Rollback

The whole change is reversible by one line. If anything is wrong in production, set the boot call back to:

```kotlin
val r = repo.loadCatalog(st, manual)
```

and `Defaults.APPS_URLS` back to:

```kotlin
val APPS_URLS = CONFIG_URLS.map { it.replace("config.json", "apps.json") }
```

The legacy `mirror.json` is still published on the data branch, so the app returns to exactly its previous behaviour. Nothing in Task 1 needs reverting.

---

## 6. What NOT to do

- Do not touch `catalog/<pp>.bin` or `versions/<pp>.bin`. They are for a later phase; this patch does not read them.
- Do not remove `mirrors/`-era fallbacks, `rawMirrors`, `Net.catalog`'s cache, or `CatalogCache`.
- Do not add per-app release fetching to the storefront/grid rendering path. Only `hydrateInstalled`, `showSelectedApp` and `download` may fetch.
- Do not bump `CACHE_VERSION`. The cached `CatalogCache` shape is unchanged, and bumping it would throw away every user's offline catalogue.
- Do not reformat untouched code. Keep the diff to the five files above.
