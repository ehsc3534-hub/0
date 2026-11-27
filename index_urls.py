#!/usr/bin/env python3
"""
Sitemap থেকে নতুন URL পড়ে Google Indexing API, Bing Webmaster API
এবং Yandex Webmaster API-তে পাঠায়।

সব গোপন তথ্য Environment Variables (GitHub Secrets) থেকে আসে।
কোন URL কোন সার্চ ইঞ্জিনে পাঠানো হয়েছে তা state/submitted_urls.json এ জমা থাকে,
তাই পরের রানে শুধু নতুন URL যায় এবং ব্যর্থ URL আবার চেষ্টা হয়।
"""

import gzip
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

# ---------------------------------------------------------------------------
# কনফিগারেশন (Environment Variables)
# ---------------------------------------------------------------------------
SITE_URL = os.getenv("SITE_URL", "").rstrip("/")
# একাধিক সাইটম্যাপ থাকলে কমা দিয়ে আলাদা করুন
SITEMAP_URLS = [u.strip() for u in os.getenv("SITEMAP_URL", "").split(",") if u.strip()]

GOOGLE_SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")
BING_API_KEY = os.getenv("BING_API_KEY", "")
YANDEX_OAUTH_TOKEN = os.getenv("YANDEX_OAUTH_TOKEN", "")
YANDEX_USER_ID = os.getenv("YANDEX_USER_ID", "")
YANDEX_HOST_ID = os.getenv("YANDEX_HOST_ID", "")

# প্রতি রানে প্রতি ইঞ্জিনে সর্বোচ্চ কত URL পাঠানো হবে (কোটা অনুযায়ী)
GOOGLE_LIMIT = int(os.getenv("GOOGLE_LIMIT", "190"))   # ডিফল্ট কোটা ২০০/দিন
BING_LIMIT = int(os.getenv("BING_LIMIT", "100"))
YANDEX_LIMIT = int(os.getenv("YANDEX_LIMIT", "50"))

# true হলে শুধু বর্তমান সব URL "জমা হয়েছে" হিসেবে চিহ্নিত হবে, কিছু পাঠানো হবে না
INIT_BASELINE = os.getenv("INIT_BASELINE", "false").lower() == "true"

STATE_FILE = Path(os.getenv("STATE_FILE", "state/submitted_urls.json"))
USER_AGENT = "Mozilla/5.0 (compatible; IndexSubmitter/1.0)"
TIMEOUT = 30


# ---------------------------------------------------------------------------
# Sitemap পার্সিং
# ---------------------------------------------------------------------------
def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def fetch_sitemap(url: str, depth: int = 0) -> list[tuple[str, str]]:
    """(url, lastmod) এর তালিকা ফেরত দেয়। sitemapindex ও .gz সাপোর্ট করে।"""
    if depth > 3:
        return []
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"[sitemap] লোড করা যায়নি {url}: {e}")
        return []

    content = resp.content
    if url.endswith(".gz") or content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except OSError:
            pass

    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        print(f"[sitemap] XML পার্স ব্যর্থ {url}: {e}")
        return []

    results: list[tuple[str, str]] = []
    root_name = local_name(root.tag)

    if root_name == "sitemapindex":
        for sm in root:
            loc = next((c.text.strip() for c in sm if local_name(c.tag) == "loc" and c.text), None)
            if loc:
                results.extend(fetch_sitemap(loc, depth + 1))
    elif root_name == "urlset":
        for u in root:
            loc, lastmod = None, ""
            for c in u:
                name = local_name(c.tag)
                if name == "loc" and c.text:
                    loc = c.text.strip()
                elif name == "lastmod" and c.text:
                    lastmod = c.text.strip()
            if loc:
                results.append((loc, lastmod))
    return results


def get_all_urls() -> list[str]:
    seen: dict[str, str] = {}
    for sm in SITEMAP_URLS:
        for loc, lastmod in fetch_sitemap(sm):
            seen[loc] = lastmod
    # নতুন (lastmod বড়) আগে
    ordered = sorted(seen.items(), key=lambda x: x[1], reverse=True)
    return [u for u, _ in ordered]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def load_state() -> dict[str, set]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return {k: set(data.get(k, [])) for k in ("google", "bing", "yandex")}
        except (json.JSONDecodeError, OSError):
            pass
    return {"google": set(), "bing": set(), "yandex": set()}


def save_state(state: dict[str, set]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    out = {k: sorted(v) for k, v in state.items()}
    STATE_FILE.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Google Indexing API
# ---------------------------------------------------------------------------
def submit_google(urls: list[str]) -> set[str]:
    done: set[str] = set()
    if not GOOGLE_SA_JSON:
        print("[google] GOOGLE_SERVICE_ACCOUNT_JSON নেই, বাদ দেওয়া হলো")
        return done
    if not urls:
        print("[google] নতুন URL নেই")
        return done

    try:
        info = json.loads(GOOGLE_SA_JSON)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/indexing"]
        )
        session = AuthorizedSession(creds)
    except Exception as e:
        print(f"[google] প্রমাণীকরণ ব্যর্থ: {e}")
        return done

    endpoint = "https://indexing.googleapis.com/v3/urlNotifications:publish"
    for url in urls:
        try:
            r = session.post(endpoint, json={"url": url, "type": "URL_UPDATED"}, timeout=TIMEOUT)
        except requests.RequestException as e:
            print(f"[google] নেটওয়ার্ক ত্রুটি: {e}")
            continue

        if r.status_code == 200:
            done.add(url)
            print(f"[google] OK  {url}")
        elif r.status_code == 429:
            print("[google] কোটা শেষ, থামানো হলো")
            break
        elif r.status_code == 403:
            print(f"[google] 403: সার্ভিস অ্যাকাউন্ট Search Console-এ Owner কিনা দেখুন। {r.text[:200]}")
            break
        else:
            print(f"[google] FAIL {r.status_code} {url} {r.text[:200]}")
        time.sleep(0.2)
    return done


# ---------------------------------------------------------------------------
# Bing Webmaster API
# ---------------------------------------------------------------------------
def submit_bing(urls: list[str]) -> set[str]:
    done: set[str] = set()
    if not BING_API_KEY:
        print("[bing] BING_API_KEY নেই, বাদ দেওয়া হলো")
        return done
    if not urls:
        print("[bing] নতুন URL নেই")
        return done

    endpoint = f"https://ssl.bing.com/webmaster/api.svc/json/SubmitUrlBatch?apikey={BING_API_KEY}"
    batch_size = 500
    for i in range(0, len(urls), batch_size):
        chunk = urls[i:i + batch_size]
        try:
            r = requests.post(
                endpoint,
                json={"siteUrl": SITE_URL, "urlList": chunk},
                headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            print(f"[bing] নেটওয়ার্ক ত্রুটি: {e}")
            continue

        if r.status_code == 200:
            done.update(chunk)
            print(f"[bing] OK  {len(chunk)} টি URL")
        else:
            print(f"[bing] FAIL {r.status_code} {r.text[:300]}")
            if r.status_code in (400, 429):
                break
    return done


# ---------------------------------------------------------------------------
# Yandex Webmaster API
# ---------------------------------------------------------------------------
def submit_yandex(urls: list[str]) -> set[str]:
    done: set[str] = set()
    if not (YANDEX_OAUTH_TOKEN and YANDEX_USER_ID and YANDEX_HOST_ID):
        print("[yandex] OAuth টোকেন/User ID/Host ID অসম্পূর্ণ, বাদ দেওয়া হলো")
        return done
    if not urls:
        print("[yandex] নতুন URL নেই")
        return done

    endpoint = (
        f"https://api.webmaster.yandex.net/v4/user/{YANDEX_USER_ID}"
        f"/hosts/{YANDEX_HOST_ID}/recrawl/queue"
    )
    headers = {
        "Authorization": f"OAuth {YANDEX_OAUTH_TOKEN}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    for url in urls:
        try:
            r = requests.post(endpoint, json={"url": url}, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            print(f"[yandex] নেটওয়ার্ক ত্রুটি: {e}")
            continue

        if r.status_code in (200, 201, 202):
            done.add(url)
            print(f"[yandex] OK  {url}")
        elif r.status_code == 429:
            print("[yandex] দৈনিক কোটা শেষ, থামানো হলো")
            break
        elif r.status_code in (401, 403):
            print(f"[yandex] অনুমতি ত্রুটি {r.status_code}: টোকেন/ID পরীক্ষা করুন। {r.text[:200]}")
            break
        else:
            print(f"[yandex] FAIL {r.status_code} {url} {r.text[:200]}")
        time.sleep(0.3)
    return done


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    if not SITEMAP_URLS:
        print("ত্রুটি: SITEMAP_URL সেট করা নেই")
        return 1
    if not SITE_URL:
        print("ত্রুটি: SITE_URL সেট করা নেই")
        return 1

    all_urls = get_all_urls()
    print(f"সাইটম্যাপে মোট URL: {len(all_urls)}")
    if not all_urls:
        return 0

    state = load_state()

    if INIT_BASELINE:
        for engine in state:
            state[engine].update(all_urls)
        save_state(state)
        print("বেসলাইন সেভ হয়েছে। এখন থেকে শুধু নতুন URL যাবে।")
        return 0

    new_google = [u for u in all_urls if u not in state["google"]][:GOOGLE_LIMIT]
    new_bing = [u for u in all_urls if u not in state["bing"]][:BING_LIMIT]
    new_yandex = [u for u in all_urls if u not in state["yandex"]][:YANDEX_LIMIT]

    state["google"] |= submit_google(new_google)
    state["bing"] |= submit_bing(new_bing)
    state["yandex"] |= submit_yandex(new_yandex)

    save_state(state)
    print("সম্পন্ন।")
    return 0


if __name__ == "__main__":
    sys.exit(main())
