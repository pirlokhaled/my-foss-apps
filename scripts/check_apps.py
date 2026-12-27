#!/usr/bin/env python3
"""Verify curated open-source Android apps and generate Obtainium bundles + README.

Uses only the Python 3 standard library. Uses GITHUB_TOKEN via urllib when present
(GitHub Actions), otherwise delegates API reads to the local authenticated `gh` CLI.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request

REPO_SLUG = "pirlokhaled/my-foss-apps"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO_SLUG}/main"
REPO_URL = f"https://github.com/{REPO_SLUG}"

MAX_WORKERS = 6
MIN_VALID_APPS = 15
FETCH_TIMEOUT = 20


@dataclass
class AppResult:
    repo: str
    name: str
    category: str
    arabic_desc: str
    english_desc: str
    stars: int
    archived: bool
    tag: str
    published_at: str
    release_url: str
    apk_name: str
    apk_url: str
    apk_count: int
    universal_apk_name: str = ""
    universal_apk_url: str = ""
    error: str = ""

    @property
    def is_valid_bundle_entry(self) -> bool:
        return not self.error and not self.archived and self.apk_count > 0 and bool(self.apk_url)


def github_get_json(endpoint: str, token: str | None) -> dict | None:
    if token:
        url = f"https://api.github.com/{endpoint.lstrip('/')}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "my-foss-apps/1.0 (+https://github.com/pirlokhaled/my-foss-apps)",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            print(f"[warn] API fetch failed for {endpoint}: {exc}", file=sys.stderr)
            return None

    try:
        proc = subprocess.run(
            ["gh", "api", endpoint.lstrip("/")],
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[warn] gh api failed for {endpoint}: {exc}", file=sys.stderr)
        return None
    if proc.returncode != 0:
        print(f"[warn] gh api exited {proc.returncode} for {endpoint}: {proc.stderr.strip()[:160]}", file=sys.stderr)
        return None
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        print(f"[warn] invalid JSON for {endpoint}: {exc}", file=sys.stderr)
        return None


def score_apk(name: str) -> tuple[int, int, str]:
    lower = name.lower()
    # Lower score is better.
    penalty = 0
    if any(bad in lower for bad in ("debug", "androidtest", "unsigned", "unaligned", "systemwebview", "webview")):
        penalty += 100
    if "fdroid" in lower or "f-droid" in lower:
        penalty += 10
    if "no-google" in lower or "foss" in lower:
        penalty += 2

    if "arm64-v8a" in lower or "arm64" in lower:
        arch_score = 0
    elif "universal" in lower:
        arch_score = 1
    elif not any(arch in lower for arch in ("armeabi", "armv7", "arm7", "x86_64", "x86", "amd64")):
        # Generic single APK (e.g., app-release.apk, quran-3.6.5.apk)
        arch_score = 2
    elif "armeabi-v7a" in lower or "armv7" in lower or "arm7" in lower:
        arch_score = 5
    else:
        # x86 / x86_64 last
        arch_score = 8

    return (penalty, arch_score, lower)


def pick_best_apk(assets: list[dict]) -> tuple[str, str, int]:
    apks = [
        a
        for a in assets
        if isinstance(a, dict)
        and isinstance(a.get("name"), str)
        and a["name"].lower().endswith(".apk")
        and isinstance(a.get("browser_download_url"), str)
    ]
    if not apks:
        return "", "", 0
    apks.sort(key=lambda a: score_apk(a["name"]))
    best = apks[0]
    return best["name"], best["browser_download_url"], len(apks)


def pick_universal_apk(assets: list[dict]) -> tuple[str, str]:
    apks = [
        a
        for a in assets
        if isinstance(a, dict)
        and isinstance(a.get("name"), str)
        and a["name"].lower().endswith(".apk")
        and isinstance(a.get("browser_download_url"), str)
        and "debug" not in a["name"].lower()
        and "fdroid" not in a["name"].lower()
    ]
    for a in apks:
        lower = a["name"].lower()
        if "universal" in lower:
            return a["name"], a["browser_download_url"]
    for a in apks:
        lower = a["name"].lower()
        if not any(arch in lower for arch in ("arm64", "armeabi", "armv7", "arm7", "x86", "amd64")):
            return a["name"], a["browser_download_url"]
    return "", ""


def fetch_app_info(entry: dict, token: str | None) -> AppResult:
    repo = entry["repo"]
    repo_data = github_get_json(f"repos/{repo}", token)
    if not isinstance(repo_data, dict):
        return AppResult(
            repo=repo,
            name=entry["name"],
            category=entry.get("category", "installer"),
            arabic_desc=entry["arabic_desc"],
            english_desc=entry["english_desc"],
            stars=0,
            archived=False,
            tag="",
            published_at="",
            release_url="",
            apk_name="",
            apk_url="",
            apk_count=0,
            error="repo metadata unavailable",
        )

    rel_data = github_get_json(f"repos/{repo}/releases/latest", token)
    if not isinstance(rel_data, dict):
        return AppResult(
            repo=repo,
            name=entry["name"],
            category=entry.get("category", "installer"),
            arabic_desc=entry["arabic_desc"],
            english_desc=entry["english_desc"],
            stars=int(repo_data.get("stargazers_count", 0)),
            archived=bool(repo_data.get("archived", False)),
            tag="",
            published_at="",
            release_url="",
            apk_name="",
            apk_url="",
            apk_count=0,
            error="latest release unavailable",
        )

    assets = rel_data.get("assets") or []
    apk_name, apk_url, apk_count = pick_best_apk(assets)
    univ_name, univ_url = pick_universal_apk(assets)
    pub = str(rel_data.get("published_at") or "")[:10]

    return AppResult(
        repo=repo,
        name=entry["name"],
        category=entry.get("category", "installer"),
        arabic_desc=entry["arabic_desc"],
        english_desc=entry["english_desc"],
        stars=int(repo_data.get("stargazers_count", 0)),
        archived=bool(repo_data.get("archived", False)),
        tag=str(rel_data.get("tag_name") or ""),
        published_at=pub,
        release_url=str(rel_data.get("html_url") or f"https://github.com/{repo}/releases/latest"),
        apk_name=apk_name,
        apk_url=apk_url,
        apk_count=apk_count,
        universal_apk_name=univ_name,
        universal_apk_url=univ_url,
    )


def format_stars(stars: int) -> str:
    if stars >= 1000:
        return f"{stars / 1000:.1f}k"
    return str(stars)


def write_url_list(path: Path, repos: list[str]) -> None:
    # Pure newline-separated GitHub repo URLs with ZERO comments or blank lines
    # so Obtainium's ImportFromURLListController.validate accepts every line.
    content = "\n".join(f"https://github.com/{repo}" for repo in repos)
    if content:
        content += "\n"
    path.write_text(content, encoding="utf-8")


def render_readme(
    installer: AppResult,
    categories: list[dict],
    windows_tools: list[dict],
    results_by_repo: dict[str, AppResult],
    updated_at: str,
    total_valid: int,
) -> str:
    obtainium_arm64 = (
        f"[`{installer.apk_name}`]({installer.apk_url})"
        if installer.apk_url
        else f"[صفحة الإصدار](https://github.com/{installer.repo}/releases/latest)"
    )
    obtainium_univ = (
        f"[`{installer.universal_apk_name}`]({installer.universal_apk_url})"
        if installer.universal_apk_url
        else ""
    )
    obtainium_univ_line = (
        f"- **نسخة شاملة لكل الهواتف (Universal):** {obtainium_univ}\n"
        if obtainium_univ
        else ""
    )

    sections: list[str] = []
    for cat in categories:
        cat_id = cat["id"]
        rows: list[str] = []
        for entry in cat["apps"]:
            res = results_by_repo.get(entry["repo"])
            if not res or not res.is_valid_bundle_entry:
                continue
            app_link = f"[{res.name}](https://github.com/{res.repo})"
            ver_link = f"[`{res.tag}`]({res.release_url})" if res.tag else "-"
            apk_link = f"[APK مباشر]({res.apk_url})"
            rows.append(
                f"| **{app_link}** | {res.arabic_desc} | {ver_link} | ⭐ {format_stars(res.stars)} | {apk_link} |"
            )
        if not rows:
            continue
        extra_note = (
            "\n\n> **ملاحظة:** لتطبيق **OSS Document Scanner** (بديل CamScanner المجاني بدون علامة مائية)، يُحمَّل آخر إصدار أندرويد له مباشرة من **Google Play** أو **F-Droid**."
            if cat_id == "power-tools"
            else ""
        )
        sections.append(
            f"""### {cat['title_ar']} (`{cat_id}`)

> رابط حزمة Obtainium لهذه الفئة: `{RAW_BASE}/obtainium/{cat_id}.txt`

| التطبيق | الوصف | آخر إصدار | النجوم | التحميل المباشر |
|---|---|---:|---:|---|
"""
            + "\n".join(rows)
            + extra_note
        )

    all_sections = "\n\n---\n\n".join(sections)

    win_rows: list[str] = []
    for entry in windows_tools:
        res = results_by_repo.get(entry["repo"])
        if not res or res.archived:
            continue
        repo_link = f"[{res.name}](https://github.com/{res.repo})"
        ver_link = (
            f"[`{res.tag}`]({res.release_url})"
            if res.tag and res.release_url
            else f"[الإصدارات](https://github.com/{res.repo}/releases)"
        )
        stars_str = f"⭐ {format_stars(res.stars)}" if res.stars else "—"
        win_rows.append(f"| **{repo_link}** | {res.arabic_desc} | {ver_link} | {stars_str} |")

    win_section = ""
    if win_rows:
        win_section = (
            "\n---\n\n"
            "## برامج الكمبيوتر والـ Windows والخدمات الذاتية\n\n"
            "> هذه القائمة مخصصة للكمبيوتر والسيرفرات المنزلية (ليست مضافة في ملفات `obtainium/*.txt` الخاصة بأندرويد).\n\n"
            "| البرنامج | الوصف | آخر إصدار | النجوم |\n"
            "|---|---|---:|---:|\n"
            + "\n".join(win_rows)
            + "\n"
        )

    return f"""# My FOSS Android Apps (`my-foss-apps`)

مجموعة منتقاة ومفحوصة تلقائياً من أفضل **تطبيقات أندرويد مفتوحة المصدر بدون إعلانات**، جاهزة للاستيراد بضغطة واحدة داخل **[Obtainium](https://github.com/ImranR98/Obtainium)** لتحديث كل برامجك مباشرة من GitHub، مع ملف اشتراكات أخبار وتقنية (**OPML**) جاهز لتطبيق **ReadYou**، وقسم مستقل لأفضل **برامج الويندوز والكمبيوتر**.

- **آخر تحديث وفحص تلقائي (UTC):** `{updated_at}`
- **إجمالي تطبيقات أندرويد الجاهزة (بملفات APK نشطة):** `{total_valid}`
- **برامج الكمبيوتر / الخدمات الذاتية:** `{len(win_rows)}`
- **حزمة كل تطبيقات أندرويد لـ Obtainium:** `{RAW_BASE}/obtainium/all-apps.txt`
- **ملف الأخبار والتحديثات لـ ReadYou:** `{RAW_BASE}/feeds/khaled-rss.opml`

---

## الخطوة 0: تحميل وتثبيت Obtainium (مرة واحدة)

الإصدار الحالي: **`{installer.tag or 'latest'}`** (⭐ {format_stars(installer.stars)})

- **أغلب الهواتف الحديثة (`arm64`):** {obtainium_arm64}
{obtainium_univ_line}- **أو من صفحة الإصدارات الرسمية:** [Obtainium Latest Release](https://github.com/{installer.repo}/releases/latest)

### طريقة استيراد كل التطبيقات في Obtainium (في 20 ثانية)
1. افتح الرابط الخام للحزمة التي تريدها واحفظها كملف نصي (`.txt`) أو انسخ الروابط:
   - **الكل ({total_valid} تطبيق):** `{RAW_BASE}/obtainium/all-apps.txt`
   - **التطبيقات العملية اليومية القوية (10 تطبيقات):** `{RAW_BASE}/obtainium/power-tools.txt`
   - **الخرائط والرحلات والأمان والكتب (8 تطبيقات):** `{RAW_BASE}/obtainium/travel-lifestyle-security.txt`
   - **الشطرنج وتطبيقات S26 Ultra وقلم S Pen (7 تطبيقات):** `{RAW_BASE}/obtainium/chess-and-s26-ultra.txt`
   - **يوتيوب بدون إعلانات والميديا فقط:** `{RAW_BASE}/obtainium/youtube-and-media.txt`
   - **الأساسيات وحظر الإعلانات فقط:** `{RAW_BASE}/obtainium/essentials.txt`
   - **القرآن والذكاء الاصطناعي والألعاب فقط:** `{RAW_BASE}/obtainium/quran-ai-games.txt`
2. داخل **Obtainium** افتح تبويب **Settings ← Import/Export ← Import from URL list**.
3. الصق الروابط (أو اضغط **Import from URLs in file** واختر ملف `.txt`) ثم اضغط **Import**.
4. سيسحب لك Obtainium كل التطبيقات، ومع وجود **Seal** و **Hiddify** في القائمة سيبقي البرامج المثبتة عندك محدّثة دائماً!

---

## اشتراكات الأخبار والتقنية والذكاء الاصطناعي (ReadYou RSS)

ملفان بصيغة OPML 2.0 جاهزان للاستيراد داخل **ReadYou** (كل الروابط مفحوصة وتعمل مباشرة بدون مواقع فبركة):

- **الأخبار الموثوقة فقط (40 مصدراً — مصرية، إماراتية وخليجية، إذاعات دولية، وصحف عالمية وسياسية):**
  ```text
  {RAW_BASE}/feeds/khaled-news.opml
  ```
- **الملف الشامل (54 مصدراً — كل الأخبار بالأعلى + التقنية والذكاء الاصطناعي + تنبيهات إصدارات التطبيقات):**
  ```text
  {RAW_BASE}/feeds/khaled-rss.opml
  ```

1. ثبّت تطبيق **ReadYou** من الحزمة بالأعلى.
2. افتح أحد الرابطين في المتصفح واحفظ الملف على هاتفك (`.opml`).
3. من داخل ReadYou افتح **الإعدادات ← استيراد ← استيراد OPML** واختر الملف.

---

## قائمة تطبيقات أندرويد (محدّثة أسبوعياً عبر GitHub Actions)

{all_sections}
{win_section}
---

## English Summary

Curated open-source, ad-free Android app bundles formatted as pure newline-separated GitHub URL lists for **Obtainium** (`obtainium/*.txt`), a ready-to-import **OPML 2.0** feed pack for **ReadYou** (`feeds/khaled-rss.opml`), plus a separate **Windows / PC / Self-Hosted** tools table (not included in Obtainium lists). Versions, star counts, and direct links are refreshed weekly via GitHub Actions.
"""


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    config = json.loads((repo_root / "apps.json").read_text(encoding="utf-8"))
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None

    installer_entry = config["installer"]
    categories = config["categories"]
    windows_tools = config.get("windows_tools", [])
    win_repos = {e["repo"] for e in windows_tools}

    all_entries = [installer_entry]
    for cat in categories:
        all_entries.extend(cat["apps"])
    for wt in windows_tools:
        all_entries.append({**wt, "category": "windows"})

    results_by_repo: dict[str, AppResult] = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(fetch_app_info, entry, token): entry["repo"]
            for entry in all_entries
        }
        for fut in as_completed(futures):
            repo = futures[fut]
            res = fut.result()
            results_by_repo[repo] = res
            if repo in win_repos:
                status = (
                    f"WIN OK {res.tag or 'no-release'} ({res.stars} stars)"
                    if not res.archived and res.stars > 0
                    else f"WIN SKIP ({res.error or 'archived'})"
                )
            else:
                status = (
                    f"OK {res.tag} ({res.apk_count} apk, {res.stars} stars)"
                    if res.is_valid_bundle_entry
                    else f"SKIP ({res.error or ('archived' if res.archived else 'no apk')})"
                )
            print(f"[info] {repo}: {status}")

    installer_res = results_by_repo[installer_entry["repo"]]
    obtainium_dir = repo_root / "obtainium"
    obtainium_dir.mkdir(parents=True, exist_ok=True)

    all_valid_repos: list[str] = []
    for cat in categories:
        cat_valid = [
            entry["repo"]
            for entry in cat["apps"]
            if results_by_repo.get(entry["repo"]) and results_by_repo[entry["repo"]].is_valid_bundle_entry
        ]
        write_url_list(obtainium_dir / f"{cat['id']}.txt", cat_valid)
        all_valid_repos.extend(cat_valid)

    if len(all_valid_repos) < MIN_VALID_APPS:
        print(
            f"[error] only {len(all_valid_repos)} valid apps resolved (< {MIN_VALID_APPS}); aborting write",
            file=sys.stderr,
        )
        return 1

    write_url_list(obtainium_dir / "all-apps.txt", all_valid_repos)

    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    readme = render_readme(installer_res, categories, windows_tools, results_by_repo, updated_at, len(all_valid_repos))
    (repo_root / "README.md").write_text(readme, encoding="utf-8")

    print(
        f"[ok] wrote {len(all_valid_repos)} valid Android apps across {len(categories)} bundles "
        f"(+ {len(windows_tools)} Windows/PC tools in README)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
