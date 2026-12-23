"""Fetch verified breed photographs from Wikipedia/Wikimedia Commons.

For each breed, use the lead image of the English Wikipedia article. The
Commons file page supplies the author and licence. Images are centre-cropped
to a 4:3 frame and saved as WebP. This script records attribution metadata so
the source, author, licence and download date can be audited.
"""

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT_DOGS = ROOT / "static" / "images" / "breeds" / "dogs"
OUT_CATS = ROOT / "static" / "images" / "breeds" / "cats"
METADATA = ROOT / "static" / "images" / "breeds" / "attribution.json"
MARKDOWN = ROOT / "static" / "images" / "breeds" / "ATTRIBUTION.md"
UA = {"User-Agent": "PetHubSiteBuild/1.0 (https://pet-hub-alpha.vercel.app/; contact: support@pethub.local)"}

DOGS = {
    "labrador-retriever": "Labrador Retriever",
    "golden-retriever": "Golden Retriever",
    "german-shepherd": "German Shepherd",
    "beagle": "Beagle",
    "pomeranian": "Pomeranian dog",
    "siberian-husky": "Siberian Husky",
    "shih-tzu": "Shih Tzu",
    "pug": "Pug",
    "rottweiler": "Rottweiler",
    "dachshund": "Dachshund",
    "boxer": "Boxer (dog)",
    "doberman": "Doberman Pinscher",
    "indian-pariah-dog": "Indian pariah dog",
    "rajapalayam": "Rajapalayam dog",
    "indian-spitz": "Indian Spitz",
    "cocker-spaniel": "English Cocker Spaniel",
    "great-dane": "Great Dane",
    "border-collie": "Border Collie",
    "chihuahua": "Chihuahua (dog)",
    "dalmatian": "Dalmatian (dog)",
}
CATS = {
    "persian-cat": "Persian cat",
    "siamese-cat": "Siamese cat",
    "maine-coon": "Maine Coon",
    "bengal-cat": "Bengal cat",
    "ragdoll-cat": "Ragdoll",
    "british-shorthair": "British Shorthair",
    "himalayan-cat": "Himalayan cat",
    "indian-domestic-shorthair": "Domestic shorthair",
}


def api(params):
    url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def commons_info(file_name):
    params = {
        "action": "query",
        "format": "json",
        "prop": "imageinfo",
        "iiprop": "url|extmetadata",
        "titles": file_name,
    }
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.load(response)
    page = next(iter(data["query"]["pages"].values()))
    return page["imageinfo"][0]


def strip_html(value):
    return re.sub(r"<[^>]+>", "", value or "").strip()


def fetch_one(wiki_title):
    data = api({
        "action": "query",
        "format": "json",
        "redirects": 1,
        "prop": "pageimages",
        "piprop": "original|name",
        "titles": wiki_title,
    })
    page = next(iter(data["query"]["pages"].values()))
    original = page.get("original")
    if not original:
        raise RuntimeError(f"No lead image for {wiki_title}")
    info = commons_info("File:" + page["pageimage"])
    meta = info.get("extmetadata", {})
    download_url = original["source"].split("?")[0]
    request = urllib.request.Request(download_url, headers=UA)
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    tmp = ROOT / "static" / "images" / "breeds" / "_download.tmp"
    tmp.write_bytes(raw)
    try:
        with Image.open(tmp) as image:
            image = image.convert("RGB")
            width, height = image.size
            target = 4 / 3
            if width / height > target:
                new_width = int(height * target)
                left = (width - new_width) // 2
                image = image.crop((left, 0, left + new_width, height))
            else:
                new_height = int(width / target)
                top = (height - new_height) // 2
                image = image.crop((0, top, width, top + new_height))
            image = image.resize((800, 600), Image.LANCZOS)
            return image
    finally:
        tmp.unlink(missing_ok=True)


def licence_short(meta):
    value = meta.get("LicenseShortName", {}).get("value", "")
    return strip_html(value) or "See source page"


def main():
    OUT_DOGS.mkdir(parents=True, exist_ok=True)
    OUT_CATS.mkdir(parents=True, exist_ok=True)
    records = []
    today = date.today().isoformat()
    for folder, mapping, category in ((OUT_DOGS, DOGS, "dogs"), (OUT_CATS, CATS, "cats")):
        for slug, wiki_title in mapping.items():
            try:
                image = fetch_one(wiki_title)
            except Exception as error:  # noqa: BLE001
                print(f"FAILED {slug} ({wiki_title}): {error}")
                records.append({
                    "slug": slug, "category": category, "file": None,
                    "status": "missing", "error": str(error),
                })
                continue
            target = folder / f"{slug}.webp"
            image.save(target, "WEBP", quality=82, method=6)
            data = api({
                "action": "query", "format": "json", "redirects": 1,
                "prop": "pageimages", "piprop": "name", "titles": wiki_title,
            })
            page = next(iter(data["query"]["pages"].values()))
            info = commons_info("File:" + page["pageimage"])
            meta = info.get("extmetadata", {})
            artist = strip_html(meta.get("Artist", {}).get("value", "")) or "Unknown"
            record = {
                "slug": slug,
                "category": category,
                "file": f"static/images/breeds/{category}/{slug}.webp",
                "original_file": page["pageimage"],
                "source": info.get("descriptionurl", ""),
                "author": artist,
                "licence": licence_short(meta),
                "licence_url": meta.get("LicenseUrl", {}).get("value", ""),
                "download_date": today,
                "status": "ok",
            }
            records.append(record)
            print(f"OK {slug} <- {page['pageimage']} ({record['licence']}, {artist[:60]})")
            time.sleep(0.3)

    METADATA.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    lines = [
        "# Breed photograph attribution", "",
        "Breed photos were taken from the lead image of the linked English Wikipedia",
        "article. Each file page on Wikimedia Commons lists the author and licence.",
        "The source URL below is the Commons file description page.", "",
        "| Breed file | Source | Author | Licence | Download date |",
        "|---|---|---|---|---|",
    ]
    for record in records:
        if record["status"] != "ok":
            continue
        lines.append(
            f"| `{record['file'].split('/')[-1]}` | {record['source']} | "
            f"{record['author']} | {record['licence']} | {record['download_date']} |"
        )
    lines.append("")
    MARKDOWN.write_text("\n".join(lines), encoding="utf-8")
    missing = [record["slug"] for record in records if record["status"] != "ok"]
    print("Missing:", missing)


if __name__ == "__main__":
    main()
