#!/usr/bin/env python3
"""
Met Museum 3D Model Scraper

Discovers all Met objects with 3D scans, fetches model data from the VNTANA API
(the same API the Met's embedded 3D viewer uses), and downloads GLB/USDZ files.

URL construction and API calls are ported directly from the VNTANA embed viewer JS:
  - Product API: embed_291 module 8910, function wv
  - Download URLs: embed_621 module 1381, URL construction in S()
  - Constants: embed_page.html __NEXT_DATA__.runtimeConfig
"""

import argparse
import asyncio
import json
import re
import time
import unicodedata
from pathlib import Path

import httpx

# ---------------------------------------------------------------------------
# Constants — from VNTANA embed viewer JS
# ---------------------------------------------------------------------------

# From embed_page.html __NEXT_DATA__.runtimeConfig
VNTANA_API_URL = "https://api.vntana.com"
VNTANA_ORG_SLUG = "The-Metropolitan-Museum-of-Art"
VNTANA_CLIENT_SLUG = "masters"

# Met website
MET_SEARCH_URL = "https://www.metmuseum.org/art/collection/search"
MET_API_URL = "https://collectionapi.metmuseum.org/public/collection/v1/objects"

USER_AGENT = "met3d-scraper/1.0"
PAGE_SIZE = 26


# ---------------------------------------------------------------------------
# URL builders — ported from embed_621 module 1381
# ---------------------------------------------------------------------------

def model_download_url(product_uuid: str, model_blob_id: str) -> str:
    """
    From embed_621 module 1381, the S() function's inner URL construction:
      `${API_URL}/assets/products/${t.productUuid}/organizations/${t.organizationSlug}/clients/${t.clientSlug}/${n}`
    """
    return (
        f"{VNTANA_API_URL}/assets/products/{product_uuid}"
        f"/organizations/{VNTANA_ORG_SLUG}/clients/{VNTANA_CLIENT_SLUG}/{model_blob_id}"
    )


def thumbnail_url(thumbnail_blob_id: str, size: str = "1080x") -> str:
    """
    From embed_621 module 1381:
      `${API_URL}/assets/organizations/${t.organizationSlug}/clients/${t.clientSlug}/thumbnail/${e.asset.thumbnailBlobId}?options=${r}`
    """
    return (
        f"{VNTANA_API_URL}/assets/organizations/{VNTANA_ORG_SLUG}"
        f"/clients/{VNTANA_CLIENT_SLUG}/thumbnail/{thumbnail_blob_id}?options={size}"
    )


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"[-\s]+", "-", text).strip("-")[:80]


# ---------------------------------------------------------------------------
# Stage 1: Discover object IDs from Met search
# ---------------------------------------------------------------------------

async def discover_object_ids(client: httpx.AsyncClient) -> list[int]:
    """Paginate Met collection search with showOnly=has3d filter."""
    object_ids: set[int] = set()
    offset = 0
    link_pattern = re.compile(r"/art/collection/search/(\d+)")

    while True:
        params = {"q": "", "showOnly": "has3d", "offset": str(offset)}
        print(f"  Fetching search page offset={offset}...")
        resp = await client.get(MET_SEARCH_URL, params=params, follow_redirects=True)
        resp.raise_for_status()

        found = {int(m) for m in link_pattern.findall(resp.text)}
        new_ids = found - object_ids
        if not new_ids:
            break

        object_ids.update(new_ids)
        print(f"    Found {len(new_ids)} new IDs (total: {len(object_ids)})")
        offset += PAGE_SIZE
        await asyncio.sleep(0.5)

    return sorted(object_ids)


# ---------------------------------------------------------------------------
# Stage 2: Extract product UUIDs from Met object pages
# ---------------------------------------------------------------------------

def extract_product_uuid(html: str) -> str | None:
    """
    Extract the VNTANA productUuid from a Met object page.

    The Met page embeds vntanaAssets in its RSC/turbopack payload. The data
    appears as: vntanaAssets\\":[{\\"uuid\\":\\"<UUID>\\"
    When null (no 3D model): vntanaAssets\\":null
    """
    if 'vntanaAssets\\":null' in html:
        return None

    match = re.search(r'vntanaAssets\\":\[{\\"uuid\\":\\"([0-9a-f-]+)\\"', html)
    return match.group(1) if match else None


async def fetch_product_uuid(
    client: httpx.AsyncClient, object_id: int, sem: asyncio.Semaphore
) -> tuple[int, str | None]:
    """Fetch a Met object page and extract the VNTANA productUuid."""
    async with sem:
        try:
            resp = await client.get(
                f"{MET_SEARCH_URL}/{object_id}", follow_redirects=True
            )
            resp.raise_for_status()
        except httpx.HTTPError as e:
            print(f"    Error fetching page for object {object_id}: {e}")
            return object_id, None

        await asyncio.sleep(0.3)
        return object_id, extract_product_uuid(resp.text)


# ---------------------------------------------------------------------------
# Stage 3: Fetch product data from VNTANA API
# ---------------------------------------------------------------------------

async def fetch_vntana_product(
    client: httpx.AsyncClient, product_uuid: str, sem: asyncio.Semaphore
) -> dict | None:
    """
    Call the VNTANA product API — ported from embed_291 module 8910, function wv:
      `${API_URL}/products/${productUuid}/organizations/${orgSlug}/clients/${clientSlug}`

    Returns the product response or None on failure.
    The API returns { success: bool, response: { asset: { models: [...], ... }, ... } }
    """
    url = (
        f"{VNTANA_API_URL}/products/{product_uuid}"
        f"/organizations/{VNTANA_ORG_SLUG}/clients/{VNTANA_CLIENT_SLUG}"
    )
    async with sem:
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                print(f"    VNTANA API returned {resp.status_code} for {product_uuid}")
                return None
            data = resp.json()
            if data.get("success"):
                return data["response"]
            print(f"    VNTANA API returned success=false for {product_uuid}")
            return None
        except (httpx.HTTPError, json.JSONDecodeError) as e:
            print(f"    Error fetching VNTANA product {product_uuid}: {e}")
            return None


def build_manifest_entry(
    object_id: int, product_uuid: str, product: dict, met_data: dict, fmt: str
) -> dict | None:
    """
    Build a manifest entry from VNTANA product data and Met API metadata.

    Model URL construction ported from embed_621 module 1381:
      GLB:  e.asset.models.find(o => "GLB" === o.conversionFormat).modelBlobId
      USDZ: e.asset.models.find(o => "USDZ" === o.conversionFormat).modelBlobId
      URL:  `${API_URL}/assets/products/${productUuid}/organizations/${org}/clients/${client}/${blobId}`
    """
    asset = product.get("asset", {})
    models_data = asset.get("models", [])
    if not models_data:
        return None

    title = met_data.get("title", str(object_id))
    title_slug = slugify(title)

    thumb_blob = asset.get("thumbnailBlobId", "")

    entry = {
        "objectID": object_id,
        "title": title,
        "objectDate": met_data.get("objectDate", ""),
        "medium": met_data.get("medium", ""),
        "department": met_data.get("department", ""),
        "metUrl": f"https://www.metmuseum.org/art/collection/search/{object_id}",
        "primaryImage": met_data.get("primaryImage", ""),
        "vntana": {
            "productUuid": product_uuid,
            "thumbnailUrl": thumbnail_url(thumb_blob) if thumb_blob else "",
        },
        "models": {},
    }

    formats_wanted = ["glb", "usdz", "fbx"] if fmt == "all" else [fmt]
    for model in models_data:
        conv_fmt = model.get("conversionFormat", "").lower()
        if conv_fmt not in formats_wanted:
            continue
        blob_id = model.get("modelBlobId", "")
        if not blob_id:
            continue

        entry["models"][conv_fmt] = {
            "filename": f"{object_id}_{title_slug}.{conv_fmt}",
            "downloadUrl": model_download_url(product_uuid, blob_id),
        }

    return entry if entry["models"] else None


async def fetch_met_api(
    client: httpx.AsyncClient, object_id: int, sem: asyncio.Semaphore
) -> dict:
    """Fetch structured metadata from the Met public API."""
    async with sem:
        try:
            resp = await client.get(f"{MET_API_URL}/{object_id}")
            if resp.status_code == 200:
                return resp.json()
        except (httpx.HTTPError, json.JSONDecodeError):
            pass
        return {}


# ---------------------------------------------------------------------------
# Stage 4: Download model files
# ---------------------------------------------------------------------------

async def download_model(
    client: httpx.AsyncClient,
    entry: dict,
    model_fmt: str,
    output_dir: Path,
    sem: asyncio.Semaphore,
    force: bool,
) -> None:
    model_info = entry["models"].get(model_fmt)
    if not model_info:
        return

    filepath = output_dir / model_info["filename"]

    if not force and filepath.exists() and filepath.stat().st_size > 0:
        print(f"  Skip {model_info['filename']} (exists)")
        return

    async with sem:
        url = model_info["downloadUrl"]
        print(f"  Downloading {model_info['filename']}...")
        try:
            async with client.stream("GET", url, follow_redirects=True) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                downloaded = 0
                with open(filepath, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total:
                            pct = downloaded * 100 // total
                            mb = downloaded / 1_048_576
                            print(f"\r    {mb:.1f} MB ({pct}%)", end="", flush=True)
                if total:
                    print()

            mb = filepath.stat().st_size / 1_048_576
            print(f"    Done: {model_info['filename']} ({mb:.1f} MB)")

        except httpx.HTTPError as e:
            print(f"    Error downloading {model_info['filename']}: {e}")


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

async def run(args: argparse.Namespace) -> None:
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": USER_AGENT}
    timeout = httpx.Timeout(30.0, read=300.0)

    async with httpx.AsyncClient(headers=headers, timeout=timeout) as client:
        # Stage 1: Discover object IDs
        print("Stage 1: Discovering 3D object IDs from Met search...")
        object_ids = await discover_object_ids(client)
        print(f"Found {len(object_ids)} objects with 3D tag\n")

        if not object_ids:
            print("No 3D objects found.")
            return

        # Stage 2: Extract product UUIDs from Met pages
        print("Stage 2: Extracting VNTANA product UUIDs from Met pages...")
        sem = asyncio.Semaphore(args.concurrency)
        uuid_tasks = [fetch_product_uuid(client, oid, sem) for oid in object_ids]
        uuid_results = await asyncio.gather(*uuid_tasks)

        id_to_uuid: dict[int, str] = {}
        for object_id, product_uuid in uuid_results:
            if product_uuid:
                id_to_uuid[object_id] = product_uuid

        print(f"Found {len(id_to_uuid)} objects with VNTANA 3D models "
              f"(out of {len(object_ids)} with 3D tag)\n")

        if not id_to_uuid:
            print("No VNTANA products found.")
            return

        # Stage 3: Fetch product data from VNTANA API + Met API metadata
        print("Stage 3: Fetching VNTANA product data and Met metadata...")
        vntana_sem = asyncio.Semaphore(args.concurrency)
        met_sem = asyncio.Semaphore(args.concurrency)

        oid_list = list(id_to_uuid.keys())

        vntana_coros = [
            fetch_vntana_product(client, id_to_uuid[oid], vntana_sem)
            for oid in oid_list
        ]
        met_coros = [
            fetch_met_api(client, oid, met_sem)
            for oid in oid_list
        ]

        vntana_results = await asyncio.gather(*vntana_coros)
        met_results = await asyncio.gather(*met_coros)

        objects: list[dict] = []
        for oid, product, met_data in zip(oid_list, vntana_results, met_results):
            if not product:
                continue

            entry = build_manifest_entry(oid, id_to_uuid[oid], product, met_data or {}, args.format)
            if entry:
                objects.append(entry)
                print(f"    {oid}: {entry['title'][:60]} "
                      f"({len(entry['models'])} format(s))")

        print(f"\nSuccessfully cataloged {len(objects)} objects\n")

        # Write manifest
        manifest_path = output_dir / "manifest.json"
        manifest = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "total_objects": len(objects),
            "objects": objects,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
        print(f"Manifest written to {manifest_path}")

        # Stage 4: Download
        if args.skip_download:
            print("Skipping downloads (--skip-download)")
            return

        models_dir = output_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)

        formats_to_dl = [args.format] if args.format != "all" else ["glb", "usdz", "fbx"]
        dl_tasks = []
        dl_sem = asyncio.Semaphore(args.concurrency)
        for entry in objects:
            for model_fmt in formats_to_dl:
                if model_fmt in entry["models"]:
                    dl_tasks.append(
                        download_model(client, entry, model_fmt, models_dir, dl_sem, args.force)
                    )

        print(f"\nStage 4: Downloading {len(dl_tasks)} model files...")
        await asyncio.gather(*dl_tasks)
        print("\nDone!")


def main():
    parser = argparse.ArgumentParser(description="Met Museum 3D Model Scraper")
    parser.add_argument("--output-dir", default=".", help="Output directory (default: .)")
    parser.add_argument("--skip-download", action="store_true",
                        help="Only build manifest, skip model downloads")
    parser.add_argument("--format", choices=["glb", "usdz", "all"], default="all",
                        help="Model format(s) to download (default: all)")
    parser.add_argument("--concurrency", type=int, default=3,
                        help="Parallel requests (default: 3)")
    parser.add_argument("--force", action="store_true",
                        help="Re-download even if files exist with matching size")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
