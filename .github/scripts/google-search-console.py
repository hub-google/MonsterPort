"""Submit and verify MonsterPort sitemaps using the native Google API only."""
import json
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import quote, urlparse
import requests
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

SITE = "sc-domain:monsterport.com"
SITES = "https://searchconsole.googleapis.com/webmasters/v3/sites"
BASE = SITES + "/" + quote(SITE, safe="")
SITEMAPS = [
    "https://monsterport.com/sitemap.xml",
    "https://queue.monsterport.com/sitemap.xml",
]
EXPECTED_ACCOUNT = "monsterport-seo@strange-analog-219407.iam.gserviceaccount.com"
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"

class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical = []
        self.robots = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and "canonical" in (attrs.get("rel") or "").lower().split():
            self.canonical.append(attrs.get("href"))
        if tag == "meta" and (attrs.get("name") or "").lower() in ("robots", "googlebot"):
            self.robots.append(attrs.get("content") or "")

def public_get(url):
    r = requests.get(url, timeout=30, headers={"User-Agent": "MonsterPort-Sitemap-Verification/1.0"})
    if r.status_code != 200:
        raise RuntimeError(f"Public URL failed: {url} HTTP {r.status_code}")
    return r

def check_site(sitemap):
    root = "https://" + urlparse(sitemap).netloc + "/"
    robots = public_get(root + "robots.txt").text
    if sitemap not in robots:
        raise RuntimeError(f"Sitemap missing from robots.txt: {sitemap}")
    r = public_get(sitemap)
    document = ET.fromstring(r.content)
    locs = [e.text for e in document.findall(NS + "url/" + NS + "loc")]
    if document.tag != NS + "urlset" or root not in locs:
        raise RuntimeError(f"Invalid sitemap or missing homepage: {sitemap}")
    if any(not u or urlparse(u).netloc != urlparse(root).netloc for u in locs):
        raise RuntimeError(f"Unexpected sitemap host: {sitemap}")
    p = public_get(root)
    html = Page()
    html.feed(p.text)
    if html.canonical != [root]:
        raise RuntimeError(f"Homepage canonical mismatch: {root}")
    if "noindex" in (",".join(html.robots) + "," + p.headers.get("X-Robots-Tag", "")).lower():
        raise RuntimeError(f"Homepage is noindex: {root}")
    print(f"PUBLIC CHECK OK: {root}; sitemap URLs={len(locs)}; canonical={root}", flush=True)
    return locs

def call(session, method, url, **kwargs):
    r = session.request(method, url, timeout=45, **kwargs)
    if not r.ok:
        # Avoid logging response bodies, credentials or bearer tokens.
        try:
            status = r.json().get("error", {}).get("status", "")
        except (ValueError, AttributeError):
            status = ""
        raise RuntimeError(f"Google API {method} {urlparse(url).netloc}{urlparse(url).path}: HTTP {r.status_code} {status}")
    return r.json() if r.content.strip() else {}

def verify_domain(creds, search_session):
    verifier = AuthorizedSession(creds.with_scopes(["https://www.googleapis.com/auth/siteverification"]))
    endpoint = "https://www.googleapis.com/siteVerification/v1"
    site = {"type": "INET_DOMAIN", "identifier": "monsterport.com"}
    token = call(verifier, "POST", endpoint + "/token",
        json={"site": site, "verificationMethod": "DNS_TXT"}).get("token", "")
    if not token.startswith("google-site-verification="):
        raise RuntimeError("Unexpected DNS verification token format")
    # This value is a public DNS TXT record, NOT the OAuth token or service account key.
    print("DNS VERIFICATION TXT: " + token, flush=True)
    resource = call(verifier, "POST", endpoint + "/webResource",
        params={"verificationMethod": "DNS_TXT"}, json={"site": site})
    print("DOMAIN VERIFIED: " + str(resource.get("site", {}).get("identifier")), flush=True)
    # Ensure the verified property is registered for this account.
    call(search_session, "PUT", BASE)
    print("SEARCH CONSOLE PROPERTY REGISTERED", flush=True)

def needs_sitemap_submit(previous, count):
    if previous is None:
        return True
    # Do not resubmit while Google has not fetched the last submission.
    if previous.get("isPending") or not previous.get("lastDownloaded"):
        return False
    if (previous.get("lastSubmitted") or "") > previous["lastDownloaded"]:
        return False
    reported = [int(x["submitted"]) for x in previous.get("contents", [])
                if x.get("type") == "web" and x.get("submitted") is not None]
    return bool(reported) and sum(reported) != count

def report_search(session):
    # Search Console dates use Pacific time; final data can lag by days.
    end = datetime.now(ZoneInfo("America/Los_Angeles")).date() - timedelta(days=3)
    start = end - timedelta(days=27)
    filters = [{"dimension": "page", "operator": "contains",
                "expression": "https://queue.monsterport.com/"}]
    base = {"startDate": start.isoformat(), "endDate": end.isoformat(),
            "type": "web", "dataState": "final", "rowLimit": 100}
    for label, extra in [
        ("ALL_QUEUE_SEARCH", []),
        ("BRAND_SEARCH", [{"dimension": "query", "operator": "contains",
                           "expression": "排隊怪獸"}]),
        ("SERVICE_SEARCH", [{"dimension": "query", "operator": "includingRegex",
                             "expression": "(排隊|叫號|候位|取號|預約).*(系統|軟體)|(系統|軟體).*(排隊|叫號|候位|取號|預約)"}]),
    ]:
        body = {**base, "dimensionFilterGroups": [{"filters": filters + extra}]}
        if extra:
            body["dimensions"] = ["query"]
        result = call(session, "POST", BASE + "/searchAnalytics/query", json=body)
        rows = result.get("rows", [])
        print("SEARCH PERFORMANCE: " + json.dumps({
            "label": label, "start": base["startDate"], "end": base["endDate"],
            "rows": rows, "note": "No rows means no reportable data; not proof of no rankings."
        }, ensure_ascii=False), flush=True)

def main():
    raw = os.environ.pop("GOOGLE_SEARCH_CONSOLE_JSON", "")
    if not raw:
        raise RuntimeError("Missing repository secret GOOGLE_SEARCH_CONSOLE_JSON")
    info = json.loads(raw)
    if info.get("type") != "service_account" or info.get("client_email") != EXPECTED_ACCOUNT:
        raise RuntimeError("Unexpected Google service account")
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/webmasters"])
    session = AuthorizedSession(creds)
    del raw, info
    sites = call(session, "GET", SITES).get("siteEntry", [])
    print("Visible MonsterPort properties: " + json.dumps([{"siteUrl": x.get("siteUrl"), "permissionLevel": x.get("permissionLevel")} for x in sites if "monsterport.com" in x.get("siteUrl", "")], ensure_ascii=False), flush=True)
    # Account rename audit: custom MonsterPort domain is unchanged.
    old_host = "hub-" + "google.github.io"
    new_host = "lab-google.github.io"
    print("GITHUB PAGES PROPERTY COUNTS: " + json.dumps({
        "old_host": sum(old_host in x.get("siteUrl", "") for x in sites),
        "new_host": sum(new_host in x.get("siteUrl", "") for x in sites)
    }), flush=True)
    site = next((x for x in sites if x.get("siteUrl") == SITE), None)
    if site is None:
        verify_domain(creds, session)
        sites = call(session, "GET", SITES).get("siteEntry", [])
        site = next((x for x in sites if x.get("siteUrl") == SITE), None)
        if site is None:
            raise RuntimeError("Verified domain not yet visible in Search Console")
    print(f"PROPERTY: {site.get('siteUrl')} permission={site.get('permissionLevel')}", flush=True)
    if site.get("permissionLevel") not in ("siteFullUser", "siteOwner"):
        raise RuntimeError("Search Console Full or Owner permission required")
    existing = {s.get("path"): s for s in call(session, "GET", BASE + "/sitemaps").get("sitemap", [])}
    # Verify every public sitemap first. Never submit a broken sitemap.
    sitemap_urls = {sitemap: check_site(sitemap) for sitemap in SITEMAPS}
    all_urls = [url for urls in sitemap_urls.values() for url in urls]
    for sitemap, urls in sitemap_urls.items():
        endpoint = BASE + "/sitemaps/" + quote(sitemap, safe="")
        previous = existing.get(sitemap)
        if needs_sitemap_submit(previous, len(urls)):
            call(session, "PUT", endpoint)
            print(f"{'UPDATED AND RESUBMITTED' if previous else 'SUBMITTED'}: {sitemap}; URLs={len(urls)}", flush=True)
        else:
            print(f"ALREADY SUBMITTED: {sitemap}; URLs={len(urls)}", flush=True)
        status = call(session, "GET", endpoint)
        print("SITEMAP STATUS: " + json.dumps({k:status.get(k) for k in ("path","lastSubmitted","lastDownloaded","isPending","errors","warnings","contents")}, ensure_ascii=False), flush=True)
    counts = {"indexed": 0, "other": 0}
    for url in dict.fromkeys(all_urls):
        result = call(session, "POST", "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect",
            json={"inspectionUrl":url,"siteUrl":SITE,"languageCode":"zh-TW"})
        index = result.get("inspectionResult", {}).get("indexStatusResult", {})
        if url.startswith("https://queue.monsterport.com/"):
            counts["indexed" if index.get("verdict") == "PASS" else "other"] += 1
        print("INDEX STATUS: " + json.dumps({"url":url, **{k:index.get(k) for k in ("verdict","coverageState","lastCrawlTime","googleCanonical","userCanonical","robotsTxtState","indexingState")}}, ensure_ascii=False), flush=True)
    print("QUEUE INDEX SUMMARY: " + json.dumps(counts), flush=True)
    report_search(session)
    print("SUCCESS: native Google Search Console submission and verification completed.", flush=True)
    print("Index inspection is read-only; submission is not a guarantee of indexing.", flush=True)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # For unexpected errors print only the class, not credential-bearing data.
        print("FAILED: " + (str(e) if type(e) is RuntimeError else type(e).__name__), file=sys.stderr)
        sys.exit(1)
