"""Instagram auto publisher (carousel posts).

Rules:
- Only posts whose post.json has "approved": true are published.
- Only posts whose "publish_at" time has passed are published.
- At most ONE post is published per run.
- Already published posts are recorded in published.csv and never re-posted.
- DRY_RUN=true (the default) only prints what would happen.

Environment variables:
  IG_ACCESS_TOKEN  System user access token from the business portfolio (GitHub Secret). Never printed.
  IG_USER_ID       Instagram professional account ID (GitHub Variable).
  DRY_RUN          "false" to really publish. Anything else = dry run.
  IG_API_BASE      default https://graph.facebook.com
  GITHUB_REPOSITORY  owner/name (set automatically by GitHub Actions)
  IMAGE_BRANCH     branch that holds the images (default: main)
"""

import csv
import datetime
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
POSTS = ROOT / "posts"
LOG = ROOT / "published.csv"

API = (os.environ.get("IG_API_BASE") or "https://graph.facebook.com").rstrip("/")
TOKEN = os.environ.get("IG_ACCESS_TOKEN", "")
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "OWNER/REPO")
BRANCH = os.environ.get("IMAGE_BRANCH", "main")
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"


def log(msg):
    print(msg, flush=True)


def call(method, path, params=None):
    params = dict(params or {})
    params["access_token"] = TOKEN
    body = urllib.parse.urlencode(params)
    url = f"{API}/{path}"
    if method == "GET":
        req = urllib.request.Request(f"{url}?{body}")
    else:
        req = urllib.request.Request(url, data=body.encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if TOKEN:
            detail = detail.replace(TOKEN, "***")
        raise RuntimeError(f"{method} /{path} failed ({e.code}): {detail}") from None


def wait_ready(container_id, label, tries=36):
    for _ in range(tries):  # 36 tries = about 3 minutes
        st = call("GET", container_id, {"fields": "status_code"}).get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"{label}: container status {st}")
        time.sleep(5)
    raise RuntimeError(f"{label}: container not ready in time")


MAX_HASHTAGS = 5  # Instagram allows up to 5 hashtags per post/reel (since Dec 2025)
GENERIC_TAGS = {"#生成AI", "#ChatGPT", "#AI活用", "#仕事効率化", "#業務効率化", "#時短術",
                "#会社員", "#公務員", "#事務職", "#AI初心者", "#仕事術"}
CORE_TAGS = ["#ChatGPT", "#AI活用", "#仕事効率化"]


def limit_hashtags(caption, limit=MAX_HASHTAGS):
    """Keep at most `limit` hashtags: up to 2 topic tags first, then the core tags, then the rest in order."""
    lines = caption.splitlines()
    for i, line in enumerate(lines):
        words = line.split()
        if not words or not all(w.startswith("#") for w in words) or len(words) <= limit:
            continue
        topic = [w for w in words if w not in GENERIC_TAGS][:2]
        keep = topic + [t for t in CORE_TAGS if t in words and t not in topic]
        keep += [w for w in words if w not in keep]
        lines[i] = " ".join(keep[:limit])
    return "\n".join(lines)


def published_ids():
    if not LOG.exists():
        return set()
    with LOG.open(encoding="utf-8") as f:
        return {row["post_id"] for row in csv.DictReader(f)}


def append_log(post_id, media_id):
    new = not LOG.exists()
    with LOG.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["post_id", "published_at", "media_id"])
        w.writerow([post_id, datetime.datetime.now(datetime.timezone.utc).isoformat(), media_id])


def image_url(post_id, name):
    return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/posts/{urllib.parse.quote(post_id)}/{urllib.parse.quote(name)}"


def due_posts():
    now = datetime.datetime.now(datetime.timezone.utc)
    done = published_ids()
    for d in sorted(p for p in POSTS.iterdir() if p.is_dir()):
        meta = json.loads((d / "post.json").read_text(encoding="utf-8"))
        pid = d.name
        if pid in done:
            log(f"[skip] {pid}: already published")
            continue
        if meta.get("approved") is not True:
            log(f"[skip] {pid}: not approved")
            continue
        at = datetime.datetime.fromisoformat(meta["publish_at"])
        if at.tzinfo is None:
            raise ValueError(f"{pid}: publish_at needs a timezone, e.g. +09:00")
        if at > now:
            log(f"[wait] {pid}: scheduled for {meta['publish_at']}")
            continue
        videos = sorted(p.name for p in d.glob("*.mp4"))
        if videos:  # a reel: exactly one MP4
            if len(videos) != 1:
                raise ValueError(f"{pid}: a reel needs exactly one MP4, found {len(videos)}")
            images = videos
        else:
            images = sorted(p.name for p in d.glob("*.jpg"))
            if not 2 <= len(images) <= 10:
                raise ValueError(f"{pid}: a carousel needs 2-10 JPEG images, found {len(images)}")
        caption = limit_hashtags((d / "caption.txt").read_text(encoding="utf-8").strip())
        if len(caption) > 2200:
            raise ValueError(f"{pid}: caption is longer than 2200 characters")
        yield pid, images, caption


def publish(pid, images, caption):
    if IG_USER_ID:
        ig_id = IG_USER_ID
        info = call("GET", ig_id, {"fields": "username"})
    else:  # Instagram-login tokens: /me is the Instagram account itself
        info = call("GET", "me", {"fields": "user_id,username"})
        ig_id = info.get("user_id") or info["id"]
    log(f"account: @{info.get('username')}")
    if len(images) == 1 and images[0].endswith(".mp4"):
        c = call("POST", f"{ig_id}/media", {
            "media_type": "REELS",
            "video_url": image_url(pid, images[0]),
            "caption": caption,
            "share_to_feed": "true",  # also show reels on the profile grid and followers' feed
        })
        wait_ready(c["id"], "reel", tries=72)  # video processing: up to about 6 minutes
        res = call("POST", f"{ig_id}/media_publish", {"creation_id": c["id"]})
        return res["id"]
    children = []
    for name in images:
        c = call("POST", f"{ig_id}/media", {"image_url": image_url(pid, name), "is_carousel_item": "true"})
        wait_ready(c["id"], name)
        children.append(c["id"])
        log(f"  uploaded {name}")
    parent = call("POST", f"{ig_id}/media", {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption})
    wait_ready(parent["id"], "carousel")
    res = call("POST", f"{ig_id}/media_publish", {"creation_id": parent["id"]})
    return res["id"]


def main():
    log(f"mode: {'DRY RUN (nothing is posted)' if DRY_RUN else 'LIVE'}")
    if TOKEN and IG_USER_ID:  # read-only connection check, posts nothing
        try:
            info = call("GET", IG_USER_ID, {"fields": "username,media_count"})
            log(f"connection OK: @{info.get('username')} (posts: {info.get('media_count')})")
        except RuntimeError as e:
            log(f"connection FAILED: {e}")
            return 1
    else:
        log("connection check skipped (IG_ACCESS_TOKEN or IG_USER_ID not set)")
    result = publish_one()
    if result is None and not DRY_RUN and TOKEN:
        # GitHub often starts scheduled runs hours late. If a post is due soon,
        # stay in this run and wait for its exact time instead of hoping for a later run.
        nxt = next_scheduled()
        if nxt is not None:
            wait = (nxt - now_utc()).total_seconds()
            if wait <= MAX_WAIT:
                log(f"waiting {int(wait // 60)} min for the post scheduled at {nxt.isoformat()}")
                time.sleep(max(0, wait) + 5)
                result = publish_one()
            elif wait <= CHAIN_WINDOW:
                # Too early: idle here, then hand over to the next run (never a fast loop).
                log(f"next post at {nxt.isoformat()}; idling {MAX_WAIT // 60} min before handing over")
                time.sleep(MAX_WAIT)
    if result is None:
        log("nothing to publish")
        result = 0
    if result == 0:  # after an error, wait for the regular schedule instead of retrying at once
        request_next_run()
    return result


MAX_WAIT = int(os.environ.get("MAX_WAIT_MINUTES", "320")) * 60  # job limit is 6 hours
CHAIN_WINDOW = 36 * 3600  # keep a run going while a post is due within 36 hours


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def next_scheduled():
    """Earliest publish_at among approved posts that are not published yet (or None)."""
    done = published_ids()
    best = None
    for d in POSTS.iterdir():
        if not d.is_dir() or d.name in done:
            continue
        meta = json.loads((d / "post.json").read_text(encoding="utf-8"))
        if meta.get("approved") is not True:
            continue
        at = datetime.datetime.fromisoformat(meta["publish_at"])
        if at.tzinfo and (best is None or at < best):
            best = at
    return best


def request_next_run():
    """Tell the workflow to start the next run right away (so waiting never has gaps)."""
    out = os.environ.get("GITHUB_OUTPUT")
    if DRY_RUN or not TOKEN or not out:
        return
    nxt = next_scheduled()
    if nxt is not None and (nxt - now_utc()).total_seconds() <= CHAIN_WINDOW:
        with open(out, "a", encoding="utf-8") as f:
            f.write("chain=true\n")
        log(f"next post at {nxt.isoformat()}: next run requested")


def publish_one():
    """Publish the first due post. Returns an exit code, or None if nothing was due."""
    for pid, images, caption in due_posts():
        kind = "reel" if images[0].endswith(".mp4") else f"{len(images)} images"
        log(f"[due] {pid}: {kind}")
        for name in images:
            log(f"  {image_url(pid, name)}")
        log("  caption: " + caption.splitlines()[0][:60] + " ...")
        if DRY_RUN:
            log("  (dry run) not posted")
            return 0
        if not TOKEN:
            log("ERROR: IG_ACCESS_TOKEN is not set")
            return 1
        media_id = publish(pid, images, caption)
        append_log(pid, media_id)
        log(f"  published: media_id={media_id}")
        return 0  # one post per run
    return None


if __name__ == "__main__":
    sys.exit(main())
