#!/usr/bin/env python3
"""Publish due Reels straight to Instagram, Facebook and YouTube (replaces Metricool).

Queue: posts/queue/<id>.json
{
  "id": "2026-11-17-chatgpt-wallet",
  "publish_at": "2026-11-17T13:30:00Z",          # UTC; published on the first run at/after this time
  "video_url": "https://github.com/.../<id>.mp4",
  "caption": "...", "first_comment": "...",
  "networks": ["instagram", "facebook", "youtube"],
  "youtube": {"title": "... #Shorts", "tags": ["..."], "category": "28"}   # 28 Sci&Tech, 25 News&Politics
}
Results go to posts/done/<id>.json. A network whose secrets are missing is skipped (status "skipped").
Secrets (env): FB_PAGE_ID, FB_PAGE_TOKEN, IG_USER_ID, YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN.
FB_PAGE_TOKEN can be a Page token or a never-expiring system-user token (swapped for the Page token at run time).
`python3 tools/publish.py --check` only reads (page name, IG username, YouTube token) and posts nothing.
"""
import datetime as dt
import glob
import json
import os
import sys
import tempfile
import time

import requests

GRAPH = "https://graph.facebook.com/v24.0"
ENV = os.environ.get


def log(*a):
    print(*a, flush=True)


def mask(value):
    """Hide a derived secret (not itself a GitHub secret) from the Actions log."""
    if value and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{value}", flush=True)


_PAGE_TOKEN = None


def page_token():
    """FB_PAGE_TOKEN may be a Page token or a (never-expiring) system-user token.
    For a system-user token, swap it for the Page's own token, which then never expires either."""
    global _PAGE_TOKEN
    if _PAGE_TOKEN is None:
        tok, page = ENV("FB_PAGE_TOKEN"), ENV("FB_PAGE_ID")
        _PAGE_TOKEN = tok
        if tok and page:
            try:
                _PAGE_TOKEN = graph("GET", page, fields="access_token", access_token=tok).get("access_token") or tok
            except Exception as e:
                log("page token lookup failed, using FB_PAGE_TOKEN as is:", e)
        mask(_PAGE_TOKEN)
    return _PAGE_TOKEN


def graph(method, path, **params):
    try:
        r = requests.request(method, f"{GRAPH}/{path}", data=params if method == "POST" else None,
                             params=params if method == "GET" else None, timeout=120)
        j = r.json()
    except Exception as e:  # never let a URL with a token reach the log
        raise RuntimeError(f"Graph {path}: {type(e).__name__}") from None
    if r.status_code >= 400 or "error" in j:
        raise RuntimeError(f"Graph {path}: {j.get('error', j)}")
    return j


def post_instagram(p):
    ig = ENV("IG_USER_ID")
    tok = page_token() if ENV("FB_PAGE_TOKEN") else None
    if not (ig and tok):
        return {"status": "skipped", "reason": "IG_USER_ID / FB_PAGE_TOKEN not set"}
    c = graph("POST", f"{ig}/media", media_type="REELS", video_url=p["video_url"],
              caption=p.get("caption", ""), share_to_feed="true", access_token=tok)["id"]
    for _ in range(60):  # up to ~10 min
        s = graph("GET", c, fields="status_code,status", access_token=tok)
        if s.get("status_code") == "FINISHED":
            break
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing failed: {s}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram processing timed out")
    mid = graph("POST", f"{ig}/media_publish", creation_id=c, access_token=tok)["id"]
    link = graph("GET", mid, fields="permalink", access_token=tok).get("permalink")
    if p.get("first_comment"):
        try:
            graph("POST", f"{mid}/comments", message=p["first_comment"], access_token=tok)
        except Exception as e:  # never fail the post over the comment
            log("instagram first comment failed:", e)
    return {"status": "published", "id": mid, "url": link}


def post_facebook(p):
    page = ENV("FB_PAGE_ID")
    tok = page_token() if ENV("FB_PAGE_TOKEN") else None
    if not (page and tok):
        return {"status": "skipped", "reason": "FB_PAGE_ID / FB_PAGE_TOKEN not set"}
    st = graph("POST", f"{page}/video_reels", upload_phase="start", access_token=tok)
    vid = st["video_id"]
    up = requests.post(st["upload_url"], headers={"Authorization": f"OAuth {tok}", "file_url": p["video_url"]},
                       timeout=300)
    if up.status_code >= 400:
        raise RuntimeError(f"Facebook upload: {up.text[:300]}")
    graph("POST", f"{page}/video_reels", upload_phase="finish", video_id=vid, video_state="PUBLISHED",
          description=p.get("caption", ""), access_token=tok)
    if p.get("first_comment"):
        try:
            time.sleep(20)
            graph("POST", f"{vid}/comments", message=p["first_comment"], access_token=tok)
        except Exception as e:
            log("facebook first comment failed:", e)
    return {"status": "published", "id": vid, "url": f"https://www.facebook.com/reel/{vid}"}


def post_youtube(p):
    cid, sec, ref = ENV("YT_CLIENT_ID"), ENV("YT_CLIENT_SECRET"), ENV("YT_REFRESH_TOKEN")
    if not (cid and sec and ref):
        return {"status": "skipped", "reason": "YT_* secrets not set"}
    t = requests.post("https://oauth2.googleapis.com/token", timeout=60, data={
        "client_id": cid, "client_secret": sec, "refresh_token": ref, "grant_type": "refresh_token"}).json()
    if "access_token" not in t:
        raise RuntimeError(f"YouTube token: {t}")
    mask(t["access_token"])
    auth = {"Authorization": f"Bearer {t['access_token']}"}
    y = p.get("youtube", {})
    meta = {"snippet": {"title": y.get("title", p["id"])[:100], "description": p.get("caption", "")[:4900],
                        "tags": y.get("tags", []), "categoryId": str(y.get("category", "25"))},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": False}}
    with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
        with requests.get(p["video_url"], stream=True, timeout=300) as r:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
        f.flush()
        size = os.path.getsize(f.name)
        init = requests.post("https://www.googleapis.com/upload/youtube/v3/videos"
                             "?uploadType=resumable&part=snippet,status", json=meta, timeout=60,
                             headers={**auth, "X-Upload-Content-Type": "video/mp4",
                                      "X-Upload-Content-Length": str(size)})
        if init.status_code >= 400:
            raise RuntimeError(f"YouTube init: {init.text[:400]}")
        with open(f.name, "rb") as fh:
            up = requests.put(init.headers["Location"], data=fh, timeout=600,
                              headers={**auth, "Content-Type": "video/mp4"})
    j = up.json()
    if up.status_code >= 400 or "id" not in j:
        raise RuntimeError(f"YouTube upload: {str(j)[:400]}")
    return {"status": "published", "id": j["id"], "url": f"https://www.youtube.com/shorts/{j['id']}",
            "privacy": j.get("status", {}).get("privacyStatus")}


def check():
    """Read-only key check: never posts anything."""
    ok = True
    page, ig = ENV("FB_PAGE_ID"), ENV("IG_USER_ID")
    if ENV("FB_PAGE_TOKEN") and page:
        try:
            tok = page_token()
            j = graph("GET", page, fields="name,link", access_token=tok)
            log(f"facebook OK: page '{j.get('name')}' {j.get('link', '')}")
            for label, t in (("FB_PAGE_TOKEN", ENV("FB_PAGE_TOKEN")), ("page token in use", tok)):
                try:
                    d = graph("GET", "debug_token", input_token=t, access_token=t).get("data", {})
                    exp = d.get("expires_at", 0)
                    when = "never" if not exp else dt.datetime.fromtimestamp(exp, dt.timezone.utc).isoformat()
                    log(f"  {label}: type={d.get('type')} expires={when} valid={d.get('is_valid')}")
                except Exception as e:
                    log(f"  {label}: expiry check failed: {e}")
            if ig:
                j = graph("GET", ig, fields="username,followers_count", access_token=tok)
                log(f"instagram OK: @{j.get('username')} ({j.get('followers_count')} followers)")
            else:
                log("instagram SKIPPED: IG_USER_ID not set")
        except Exception as e:
            ok = False
            log("facebook/instagram FAILED:", e)
    else:
        log("facebook/instagram SKIPPED: FB_PAGE_ID / FB_PAGE_TOKEN not set")
    cid, sec, ref = ENV("YT_CLIENT_ID"), ENV("YT_CLIENT_SECRET"), ENV("YT_REFRESH_TOKEN")
    if cid and sec and ref:
        t = requests.post("https://oauth2.googleapis.com/token", timeout=60, data={
            "client_id": cid, "client_secret": sec, "refresh_token": ref, "grant_type": "refresh_token"}).json()
        if "access_token" in t:
            mask(t["access_token"])
            info = requests.get("https://oauth2.googleapis.com/tokeninfo", timeout=60,
                                params={"access_token": t["access_token"]}).json()
            log(f"youtube OK: refresh token works, scope = {info.get('scope')}")
        else:
            ok = False
            log("youtube FAILED:", t.get("error"), t.get("error_description"))
    else:
        log("youtube SKIPPED: YT_* secrets not set")
    sys.exit(0 if ok else 1)


POSTERS = {"instagram": post_instagram, "facebook": post_facebook, "youtube": post_youtube}


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        return check()
    now = dt.datetime.now(dt.timezone.utc)
    only = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None
    os.makedirs("posts/done", exist_ok=True)
    failed = False
    for path in sorted(glob.glob("posts/queue/*.json")):
        p = json.load(open(path))
        if only and p["id"] != only:
            continue
        when = dt.datetime.fromisoformat(p["publish_at"].replace("Z", "+00:00"))
        if when > now and not only:
            log(f"{p['id']}: due {p['publish_at']}, waiting")
            continue
        done_path = f"posts/done/{p['id']}.json"
        done = json.load(open(done_path)) if os.path.exists(done_path) else {"id": p["id"], "results": {}}
        for net in p.get("networks", list(POSTERS)):
            prev = done["results"].get(net, {})
            if prev.get("status") == "published" or prev.get("attempts", 0) >= 3:
                continue
            try:
                res = POSTERS[net](p)
            except Exception as e:
                res, failed = {"status": "error", "error": str(e)[:500]}, True
            res["at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            res["attempts"] = prev.get("attempts", 0) + 1
            done["results"][net] = res
            log(f"{p['id']} {net}: {res}")
        json.dump(done, open(done_path, "w"), indent=1)
        if all(r.get("status") in ("published", "skipped") or r.get("attempts", 0) >= 3
               for r in done["results"].values()):
            os.remove(path)  # finished; keep only the result file
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
