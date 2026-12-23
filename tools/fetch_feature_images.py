"""Fetch verified editorial/feature photographs from Wikipedia/Commons."""

import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "static" / "images" / "features"
UA = {"User-Agent": "PetHubSiteBuild/1.0 (https://pet-hub-alpha.vercel.app/; contact: support@pethub.local)"}

PAGES = {
    "pet-food": "Dog food",
    "grooming-session": "Dog grooming",
    "training": "Dog training",
    "exercise": "Dog walking",
    "clean-home": "Cat litter",
    "vaccination": None,
    "pet-bath": "Dog bath",
}
EXPLICIT = {
    "vaccination": "File:US Navy 070810-N-4954I-038 Lt. Col. Raveesh Chhajed, a veterinarian from the Indian Army, gives a rabies vaccination to a family dog during a veterinarian civil-assistance program.jpg",
}


def get_json(url):
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def strip_html(value):
    return re.sub(r"<[^>]+>", "", value or "").strip()


def commons_info(file_title):
    params = {
        "action": "query", "format": "json", "prop": "imageinfo",
        "iiprop": "url|extmetadata", "titles": file_title,
    }
    data = get_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params))
    page = next(iter(data["query"]["pages"].values()))
    return page["imageinfo"][0]


def page_image(title):
    params = {
        "action": "query", "format": "json", "redirects": 1,
        "prop": "pageimages", "piprop": "original|name", "titles": title,
    }
    data = get_json("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params))
    page = next(iter(data["query"]["pages"].values()))
    if not page.get("original"):
        raise RuntimeError(f"No image for {title}")
    return page["pageimage"], page["original"]["source"].split("?")[0]


def crop_webp(raw, target):
    tmp = ROOT / "static" / "images" / "_dl.tmp"
    tmp.write_bytes(raw)
    try:
        with Image.open(tmp) as image:
            image = image.convert("RGB")
            width, height = image.size
            ratio = 4 / 3
            if width / height > ratio:
                nw = int(height * ratio)
                image = image.crop(((width - nw) // 2, 0, (width - nw) // 2 + nw, height))
            else:
                nh = int(width / ratio)
                image = image.crop((0, (height - nh) // 2, width, (height - nh) // 2 + nh))
            image = image.resize((800, 600), Image.LANCZOS)
            image.save(target, "WEBP", quality=82, method=6)
    finally:
        tmp.unlink(missing_ok=True)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    records = []
    today = date.today().isoformat()
    for slug, title in PAGES.items():
        try:
            if slug in EXPLICIT:
                file_title = EXPLICIT[slug]
                info = commons_info(file_title)
                raw = urllib.request.urlopen(urllib.request.Request(info["url"], headers=UA), timeout=60).read()
            else:
                file_title, url = page_image(title)
                info = commons_info("File:" + file_title)
                raw = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()
            crop_webp(raw, OUT / f"{slug}.webp")
            meta = info.get("extmetadata", {})
            record = {
                "file": f"static/images/features/{slug}.webp",
                "original_file": file_title,
                "source": info.get("descriptionurl", ""),
                "author": strip_html(meta.get("Artist", {}).get("value", "")) or "Unknown",
                "licence": strip_html(meta.get("LicenseShortName", {}).get("value", "")) or "See source",
                "licence_url": meta.get("LicenseUrl", {}).get("value", ""),
                "download_date": today,
            }
            records.append(record)
            print("OK", slug, "<-", file_title, "|", record["author"], "|", record["licence"])
        except Exception as error:  # noqa: BLE001
            print("FAILED", slug, error)
    (ROOT / "static" / "images" / "feature-attribution.json").write_text(
        json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
