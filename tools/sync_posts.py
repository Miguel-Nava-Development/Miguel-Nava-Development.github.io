#!/usr/bin/env python3
"""Copies the newest posts from Facebook and Instagram into this site.

What it does, for each project listed in PROJECTS below:
  1. Asks the Meta Graph API for the newest posts on the project's Facebook Page and on the Instagram
     account linked to that Page. It needs a Page access token, read from an environment variable.
  2. Downloads each new post's pictures into assets/social/<project>/, resized to at most 1080 px wide
     and re-saved as JPEG without any camera or location data.
  3. Keeps the posts in data/social-posts.json (so old posts stay on the site after they scroll out of
     the API's newest-posts window) and writes js/posts.js, which volunteering.html reads.

It runs every day through .github/workflows/sync-posts.yml. You can also run it by hand:

    pip install pillow
    META_TOKEN_POKEMON=... python3 tools/sync_posts.py

A project with no token set is skipped and its saved posts stay as they are. The token is never printed.
Posts you add by hand live in js/content.js (volunteeringPosts) and are not touched by this script.

Test it without Facebook: set GRAPH_BASE to a local test server and SYNC_ROOT to a copy of the site.
"""
import datetime
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    sys.exit("This script needs Pillow: pip install pillow")

ROOT = os.environ.get("SYNC_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAPH = (os.environ.get("GRAPH_BASE") or "https://graph.facebook.com").rstrip("/") + "/" + (os.environ.get("GRAPH_VERSION") or "v25.0")

# Each key matches data-posts="..." in volunteering.html. A project is skipped when its token variable is empty.
PROJECTS = {
    "pokemon": {
        "page": "61596685379381",            # the Facebook Page (its number, or its username)
        "token_env": "META_TOKEN_POKEMON",   # name of the repository secret that holds the Page token
        "instagram": True,                   # also copy the Instagram account linked to that Page
        "max_posts": 40,                     # newest posts to read from each site on every run
        "keep": 60,                          # most posts kept on the site for this project
    },
    # The theatre runs its own Page, so this only works if they give you a role on it (Editor or Analyst).
    # Then add its token as the secret META_TOKEN_PORCHLIGHT and it starts working with no other change.
    "porchlight": {
        "page": "porchlighttheatrecompany",
        "token_env": "META_TOKEN_PORCHLIGHT",
        "instagram": True,
        "max_posts": 40,
        "keep": 60,
    },
}

MAX_WIDTH = 1080
JPEG_QUALITY = 85
SUMMARY_LIMIT = 700
TITLE_LIMIT = 60
LOCAL_TZ_NAME = "America/Toronto"

STATE_FILE = os.path.join(ROOT, "data", "social-posts.json")
FEED_FILE = os.path.join(ROOT, "js", "posts.js")
IMAGE_DIR = os.path.join(ROOT, "assets", "social")
PAGE_FILE = os.path.join(ROOT, "volunteering.html")

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍⃣]")
SKIP_STORY = re.compile(r"cover photo|profile picture|profile photo", re.I)
SKIP_STATUS = {"updated_cover_photo", "updated_profile_picture"}

problems = []


def say(text):
    print(text, flush=True)


def warn(text):
    problems.append(text)
    print("::warning::" + text, flush=True)


def scrub(text):
    return re.sub(r"(access_token=)[^&\s]+", r"\1***", str(text))


# ---------------------------------------------------------------- network

def fetch(url, tries=3):
    last = None
    for attempt in range(tries):
        request = urllib.request.Request(url, headers={"User-Agent": "portfolio-post-sync/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", "replace")
            try:
                detail = json.loads(body).get("error", {}).get("message", body)
            except ValueError:
                detail = body
            last = "HTTP %s: %s" % (error.code, scrub(detail)[:300])
            if error.code < 500 and error.code != 429:
                break
        except (urllib.error.URLError, TimeoutError) as error:
            last = scrub(error)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(last)


def graph(path_or_url, token, **params):
    if path_or_url.startswith("http"):
        url = path_or_url          # a paging link from the API: it already carries the token
    else:
        params["access_token"] = token
        url = GRAPH + "/" + path_or_url.lstrip("/") + "?" + urllib.parse.urlencode(params)
    return json.loads(fetch(url).decode("utf-8"))


def pages(first, token, wanted):
    """Follows the API's paging links until `wanted` items are collected. Returns (items, complete)."""
    items = []
    page = first
    while True:
        items.extend(page.get("data", []))
        nxt = page.get("paging", {}).get("next")
        if len(items) >= wanted:
            return items[:wanted], False
        if not nxt or not page.get("data"):
            return items, True
        page = graph(nxt, token)


# ---------------------------------------------------------------- text and dates

def local_date(iso):
    """'2026-12-09T22:03:00+0000' -> (datetime in Sudbury time, UTC timestamp text)."""
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", iso.replace("Z", "+00:00"))
    moment = datetime.datetime.fromisoformat(text)
    try:
        from zoneinfo import ZoneInfo
        local = moment.astimezone(ZoneInfo(LOCAL_TZ_NAME))
    except Exception:  # no time zone data: stay in UTC
        local = moment.astimezone(datetime.timezone.utc)
    return local, moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_text(text):
    text = EMOJI.sub("", text or "")
    text = text.replace("\r", "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    # drop lines that are only hashtags
    lines = [line for line in lines if not (line and all(word.startswith("#") for word in line.split()))]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def calm(text):
    """If a title shouts (two or more ALL-CAPS words in a row), writes its capital-only words as normal words."""
    words = text.split(" ")

    def shouted(word):
        letters = re.sub(r"[^A-Za-z]", "", word)
        return len(letters) >= 4 and letters.isupper()

    if not any(shouted(a) and shouted(b) for a, b in zip(words, words[1:])):
        return text
    return " ".join(w.capitalize() if shouted(w) else w for w in words)


def cut(text, limit):
    if len(text) <= limit:
        return text, False
    short = text[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
    return short + "…", True


def make_title_and_summary(message, fallback_title, site_name):
    text = clean_text(message)
    lines = [line for line in text.split("\n") if line.strip()]
    if lines:
        first = lines[0]
        title, was_cut = cut(calm(first), TITLE_LIMIT)
        rest = text if was_cut else "\n".join(lines[1:])
    else:
        title = clean_text(fallback_title or "") or ("Post on " + site_name)
        title, _ = cut(title, TITLE_LIMIT)
        rest = ""
    summary, _ = cut(rest.strip(), SUMMARY_LIMIT) if rest.strip() else ("", False)
    return title, summary


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# ---------------------------------------------------------------- reading the two sites

FB_FIELDS = (
    "id,created_time,message,story,status_type,permalink_url,full_picture,"
    "attachments{type,media_type,title,url,media{image{src,width,height}},"
    "subattachments.limit(20){type,media_type,media{image{src,width,height}}}}"
)
IG_FIELDS = (
    "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,"
    "children{media_type,media_url,thumbnail_url}"
)


def read_facebook(page, token, wanted):
    first = graph(page + "/published_posts", token, fields=FB_FIELDS, limit=min(25, wanted))
    raw, complete = pages(first, token, wanted)
    posts = []
    for item in raw:
        attachment = ((item.get("attachments") or {}).get("data") or [{}])[0]
        kind = (attachment.get("type") or "") + " " + (item.get("status_type") or "")
        if item.get("status_type") in SKIP_STATUS or re.search(r"cover_photo|profile_media|profile_picture", kind):
            continue
        if not item.get("message") and SKIP_STORY.search(item.get("story") or ""):
            continue
        urls = []
        for sub in (attachment.get("subattachments") or {}).get("data", []):
            src = ((sub.get("media") or {}).get("image") or {}).get("src")
            if src:
                urls.append(src)
        if not urls:
            src = ((attachment.get("media") or {}).get("image") or {}).get("src") or item.get("full_picture")
            if src:
                urls.append(src)
        if not urls:
            continue
        posts.append({
            "source": "Facebook",
            "native_id": item["id"],
            "time": item.get("created_time"),
            "message": item.get("message") or "",
            "fallback_title": attachment.get("title") or "",
            "link": item.get("permalink_url") or "",
            "image_urls": urls,
            "is_video": (attachment.get("media_type") or "") == "video",
        })
    return posts, complete


def read_instagram(page, token, wanted):
    account = graph(page, token, fields="instagram_business_account").get("instagram_business_account")
    if not account:
        say("  no Instagram account is linked to this Page, skipping Instagram")
        return [], True
    first = graph(account["id"] + "/media", token, fields=IG_FIELDS, limit=min(25, wanted))
    raw, complete = pages(first, token, wanted)
    posts = []
    for item in raw:
        kind = item.get("media_type")
        urls = []
        if kind == "CAROUSEL_ALBUM":
            for child in (item.get("children") or {}).get("data", []):
                src = child.get("thumbnail_url") if child.get("media_type") == "VIDEO" else child.get("media_url")
                if src:
                    urls.append(src)
        else:
            src = item.get("thumbnail_url") if kind == "VIDEO" else item.get("media_url")
            if src:
                urls.append(src)
        if not urls:
            continue
        posts.append({
            "source": "Instagram",
            "native_id": item["id"],
            "time": item.get("timestamp"),
            "message": item.get("caption") or "",
            "fallback_title": "",
            "link": item.get("permalink") or "",
            "image_urls": urls,
            "is_video": kind == "VIDEO",
        })
    return posts, complete


# ---------------------------------------------------------------- pictures

def save_picture(url, destination):
    """Downloads one picture and saves it as a JPEG, at most MAX_WIDTH wide, without metadata.
    Returns (width, height)."""
    if not os.path.exists(destination):
        picture = Image.open(io.BytesIO(fetch(url)))
        picture = ImageOps.exif_transpose(picture)
        if picture.mode in ("RGBA", "LA", "P"):
            picture = picture.convert("RGBA")
            flat = Image.new("RGB", picture.size, (255, 255, 255))
            flat.paste(picture, mask=picture.getchannel("A"))
            picture = flat
        else:
            picture = picture.convert("RGB")
        if picture.width > MAX_WIDTH:
            picture = picture.resize((MAX_WIDTH, round(picture.height * MAX_WIDTH / picture.width)), Image.LANCZOS)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        picture.save(destination, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    with Image.open(destination) as saved:
        return saved.size


def describe(raw):
    """Date, title and caption of a post, worked out before any picture is downloaded."""
    local, stamp = local_date(raw["time"])
    title, summary = make_title_and_summary(raw["message"], raw["fallback_title"], raw["source"])
    return {"local": local, "stamp": stamp, "title": title, "summary": summary}


def build_post(project, raw, meta):
    local, stamp, title, summary = meta["local"], meta["stamp"], meta["title"], meta["summary"]
    prefix = "fb" if raw["source"] == "Facebook" else "ig"
    post_id = "%s-%s-%s" % (project, prefix, hashlib.sha1(raw["native_id"].encode()).hexdigest()[:10])
    folder = os.path.join(IMAGE_DIR, project)
    images = []
    sizes = []
    total = len(raw["image_urls"])
    for n, url in enumerate(raw["image_urls"], 1):
        name = "%s-%s-%d.jpg" % (local.strftime("%Y-%m-%d"), post_id.split("-", 1)[1], n)
        destination = os.path.join(folder, name)
        try:
            sizes.append(save_picture(url, destination))
        except Exception as error:  # a picture that cannot be read: skip it, keep the post if others work
            warn("%s: picture %d of %s could not be saved (%s)" % (post_id, n, raw["source"], scrub(error)))
            continue
        if total > 1:
            alt = "Slide %d of %d of the %s post: %s" % (len(images) + 1, total, raw["source"], title)
        else:
            alt = "%s post: %s" % (raw["source"], title)
        if raw["is_video"]:
            alt = "Video thumbnail. " + alt
        images.append({"src": "assets/social/%s/%s" % (project, name), "alt": alt})
    if not images:
        return None
    # the "Slide i of n" counts only pictures that were saved; fix n if some failed
    if total > 1 and len(images) != total:
        for i, image in enumerate(images, 1):
            image["alt"] = "Slide %d of %d of the %s post: %s" % (i, len(images), raw["source"], title)
    width, height = sizes[0]
    return {
        "id": post_id,
        "title": title,
        "category": raw["source"],
        "source": raw["source"],
        "year": "%s %d, %d" % (MONTHS[local.month - 1], local.day, local.year),
        "date": local.strftime("%Y-%m-%d"),
        "ratio": "%d / %d" % (width, height),
        "summary": summary,
        "link": raw["link"],
        "linkLabel": raw["source"],
        "images": images,
        "ts": stamp,
    }


def same_words(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()[:80]


# ---------------------------------------------------------------- main

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def timestamp(post):
    return post.get("ts") or post["date"] + "T00:00:00Z"


def sync_project(project, config, token, stored):
    say("%s: reading %s" % (project, config["page"]))
    fresh = []          # new/updated posts, built
    windows = {}        # site name -> oldest timestamp read, or None when the whole history was read
    attempted = []
    readers = [("Facebook", read_facebook)]
    if config.get("instagram"):
        readers.append(("Instagram", read_instagram))
    raw_posts = []
    for site, reader in readers:
        try:
            raws, complete = reader(config["page"], token, config["max_posts"])
        except Exception as error:
            warn("%s: could not read %s (%s)" % (project, site, scrub(error)))
            continue
        attempted.append(site)
        say("  %s: %d posts with pictures" % (site, len(raws)))
        raw_posts.extend(raws)
        times = [local_date(r["time"])[1] for r in raws if r.get("time")]
        if not raws:
            continue        # an empty answer never deletes saved posts (it can mean a token problem)
        windows[site] = None if complete else min(times)
    if not attempted:
        return stored, False

    metas = [describe(raw) for raw in raw_posts]

    # An Instagram post that repeats a Facebook post (cross-posted) is shown once, from Facebook.
    facebook = [(r, m) for r, m in zip(raw_posts, metas) if r["source"] == "Facebook"]
    for raw, meta in zip(raw_posts, metas):
        if raw["source"] == "Instagram":
            words = same_words(meta["summary"] or meta["title"])
            twin = next((f for f, fm in facebook
                         if words and same_words(fm["summary"] or fm["title"]) == words
                         and abs((fm["local"].date() - meta["local"].date()).days) <= 2
                         and len(f["image_urls"]) == len(raw["image_urls"])), None)
            if twin:
                say("  an Instagram post repeats the Facebook post \"%s\", shown once" % meta["title"])
                continue
        post = build_post(project, raw, meta)
        if post:
            fresh.append(post)
    fresh_ids = {p["id"] for p in fresh}

    merged = {}
    for post in stored:
        site = post["source"]
        floor = windows.get(site, "unread")
        inside = site in windows and (floor is None or timestamp(post) >= floor)
        if inside and post["id"] not in fresh_ids:
            say("  removed %s (no longer on %s)" % (post["id"], site))   # deleted on the site
            continue
        merged[post["id"]] = post
    for post in fresh:
        merged[post["id"]] = post
    ordered = sorted(merged.values(), key=timestamp, reverse=True)[:config["keep"]]
    changed = ordered != stored
    return ordered, changed


def write_outputs(state, now):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=1, ensure_ascii=False)
        handle.write("\n")

    feed = {"synced": now}
    for project in PROJECTS:
        feed[project] = [{k: v for k, v in p.items() if k != "ts"} for p in state.get(project, [])]
    header = (
        "/*\n  Posts copied from Facebook and Instagram. Do not edit by hand: tools/sync_posts.py writes this file.\n"
        "  Posts added by hand are in js/content.js (volunteeringPosts).\n*/\n"
    )
    body = "window.SOCIAL_FEED = " + json.dumps(feed, indent=2, ensure_ascii=False) + ";\n"
    with open(FEED_FILE, "w", encoding="utf-8") as handle:
        handle.write(header + body)



def remove_unused_pictures(state):
    """Keeps only the pictures that saved posts still use."""
    used = {os.path.normpath(os.path.join(ROOT, i["src"])) for posts in state.values() for p in posts for i in p["images"]}
    for folder, _, files in os.walk(IMAGE_DIR):
        for name in files:
            path = os.path.normpath(os.path.join(folder, name))
            if path not in used:
                os.remove(path)
                say("  deleted unused picture " + os.path.relpath(path, ROOT))


def bump_page_version(stamp):
    """So browsers fetch the new js/posts.js: js/posts.js?v=... on the Volunteering page."""
    try:
        with open(PAGE_FILE, encoding="utf-8") as handle:
            page = handle.read()
    except OSError:
        return
    updated = re.sub(r"(js/posts\.js\?v=)[\w]+", r"\g<1>" + stamp, page)
    if updated != page:
        with open(PAGE_FILE, "w", encoding="utf-8") as handle:
            handle.write(updated)


def main():
    state = load_state()
    ran = False
    changed_any = False
    for project, config in PROJECTS.items():
        token = os.environ.get(config["token_env"], "").strip()
        if not token:
            say("%s: no token in %s, skipped" % (project, config["token_env"]))
            continue
        ran = True
        before = json.dumps(state.get(project, []), sort_keys=True)
        state[project], changed = sync_project(project, config, token, state.get(project, []))
        changed_any = changed_any or json.dumps(state[project], sort_keys=True) != before
    if not ran:
        say("No tokens are set, nothing to do.")
        return 0
    remove_unused_pictures(state)
    if changed_any or not os.path.exists(FEED_FILE):
        now = datetime.datetime.now(datetime.timezone.utc)
        write_outputs(state, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        bump_page_version(now.strftime("%Y%m%d%H%M"))
        say("Posts updated.")
    else:
        # nothing new: leave every file alone so no commit is made
        say("No changes.")
    return 2 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
