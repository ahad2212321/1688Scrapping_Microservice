import os
import re
import json
import base64
import asyncio
import urllib.parse
import httpx
import uvicorn
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Dict, Optional
from contextlib import asynccontextmanager
from playwright_1688 import search_1688_by_image_bytes, fetch_product_detail, get_browser, close_browser

load_dotenv()


@asynccontextmanager
async def lifespan(app):
    await get_browser()
    yield
    await close_browser()


app = FastAPI(title="SpainBuy Scraper Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# Web Scraper API credentials (for 1688 scraping)
SCRAPER_USER = os.getenv("OXYLABS_SCRAPER_USER")
SCRAPER_PASS = os.getenv("OXYLABS_SCRAPER_PASS")

# Web Unblocker credentials (for JS rendering)
UNBLOCKER_USER = os.getenv("OXYLABS_UNBLOCKER_USER")
UNBLOCKER_PASS = os.getenv("OXYLABS_UNBLOCKER_PASS")

SERPAPI_KEY     = os.getenv("SERPAPI_KEY")
IMGBB_KEY       = os.getenv("IMGBB_KEY")

# Oxylabs Web Unblocker API — renders JS and handles bot detection
SCRAPER_API_URL = "https://realtime.oxylabs.io/v1/queries"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.1688.com",
}

# ─────────────────────────────────────────────
# 1688 product extraction helpers
# ─────────────────────────────────────────────

def extract_products_from_json(html: str) -> List[Dict]:
    """
    1688 embeds product data as JSON in window.data.offerresultData.
    Extract it directly instead of parsing HTML elements.
    Enhanced with additional patterns for edge cases after JavaScript rendering.
    """
    results = []

    # All known patterns where 1688 embeds offer data
    # Patterns are tried in order - more specific patterns first
    patterns = [
        # Pattern 1: Standard successDataCheck wrapper
        r'window\.data\.offerresultData\s*=\s*successDataCheck\((\{.*?\})\)\s*;',
        # Pattern 2: Direct assignment to offerresultData
        r'window\.data\.offerresultData\s*=\s*(\{.*?\})\s*;',
        # Pattern 3: Direct offerList array in JSON context
        r'"offerList"\s*:\s*(\[[\s\S]*?\])\s*,\s*"(?:totalCount|pageSize)"',
        # Pattern 4: __INIT_DATA__ pattern (some 1688 pages use this)
        r'window\.__INIT_DATA__\s*=\s*(\{.*?\})\s*;',
        # Pattern 5: window.data with offerList
        r'window\.data\s*=\s*(\{.*?"offerList".*?\})\s*;',
        # Pattern 6: var offerData assignment
        r'var\s+offerData\s*=\s*(\{.*?\})\s*;',
        # Pattern 7: Alternative data structure (data.data.offerList)
        r'window\.data\.data\s*=\s*(\{.*?"offerList".*?\})\s*;',
        # Pattern 8: JSON.parse pattern (sometimes data is stringified)
        r'JSON\.parse\(["\'](\{.*?"offerList".*?\})["\']',
        # Pattern 9: Offer data in global config
        r'window\.g_config\s*=\s*(\{.*?"offerList".*?\})\s*;',
    ]

    for idx, pattern in enumerate(patterns):
        match = re.search(pattern, html, re.DOTALL)
        if not match:
            continue
        try:
            raw = match.group(1)
            # If it's already an array (Pattern 3 captures just the array)
            if raw.strip().startswith("["):
                offer_list = json.loads(raw)
                print(f"  [JSON Extraction] Pattern {idx+1} matched: direct array with {len(offer_list)} items")
            else:
                data = json.loads(raw)
                # Try multiple paths to find offerList
                offer_list = (
                    data.get("offerList") or
                    data.get("data", {}).get("offerList") or
                    data.get("result", {}).get("offerList") or
                    []
                )
                print(f"  [JSON Extraction] Pattern {idx+1} matched: found {len(offer_list)} offers")

            if not offer_list:
                continue

            for offer in offer_list[:10]:
                try:
                    # Handle both dict and non-dict items in offer_list
                    if not isinstance(offer, dict):
                        print(f"  [JSON Extraction] Skipping non-dict offer item: {type(offer)}")
                        continue
                    
                    # Extract image URL - try multiple field names
                    img = (
                        offer.get("image", {}).get("imgUrl") if isinstance(offer.get("image"), dict) else
                        offer.get("image") if isinstance(offer.get("image"), str) else
                        offer.get("imgUrl") or
                        offer.get("mainPic") or
                        offer.get("picUrl") or
                        offer.get("img") or ""
                    )
                    if img.startswith("//"):
                        img = "https:" + img

                    # Extract title - try multiple field names
                    title = (
                        offer.get("subject") or
                        offer.get("title") or
                        offer.get("name") or
                        offer.get("productName") or "Product"
                    )[:100]

                    # Extract price - try multiple field names and structures
                    price_str = (
                        offer.get("priceInfo", {}).get("price") if isinstance(offer.get("priceInfo"), dict) else
                        offer.get("price", {}).get("priceText") if isinstance(offer.get("price"), dict) else
                        offer.get("tradePrice") or
                        offer.get("price") or
                        offer.get("salePrice") or
                        offer.get("priceRange") or "0"
                    )
                    price_cny = extract_price(str(price_str))

                    # Extract detail URL - try multiple field names
                    detail_url = (
                        offer.get("detailUrl") or
                        offer.get("offerDetailUrl") or
                        offer.get("url") or
                        offer.get("link") or ""
                    )
                    if detail_url.startswith("//"):
                        detail_url = "https:" + detail_url

                    if img and price_cny > 0:
                        results.append({
                            "image": img,
                            "title": title,
                            "price_cny": price_cny,
                            "source_url": detail_url,
                        })

                    if len(results) >= 5:
                        break

                except Exception as e:
                    print(f"  [JSON Extraction] Error parsing offer: {e}")
                    continue

            if results:
                print(f"  [JSON Extraction] Successfully extracted {len(results)} products using pattern {idx+1}")
                return results

        except (json.JSONDecodeError, Exception) as e:
            print(f"  [JSON Extraction] JSON parse error (pattern {idx+1}): {e}")
            continue

    print("  [JSON Extraction] No JSON data found in HTML")
    return []


def parse_1688_html_fallback(html: str) -> List[Dict]:
    """
    Fallback HTML parser if JSON extraction fails.
    Tries common 1688 CSS class patterns.
    """
    soup = BeautifulSoup(html, "lxml")
    results = []

    selectors = [
        "div.offer-item",
        "div.offerItem",
        "div[class*='offer-item']",
        "div[class*='offerItem']",
        "div[class*='grid-item']",
    ]

    cards = []
    for sel in selectors:
        cards = soup.select(sel)
        if len(cards) > 1:
            print(f"  HTML fallback: found {len(cards)} cards with '{sel}'")
            break

    for card in cards[:10]:
        try:
            img = card.find("img")
            img_src = ""
            if img:
                img_src = img.get("src") or img.get("data-src") or img.get("data-lazy-src") or ""
                if img_src.startswith("//"):
                    img_src = "https:" + img_src

            price_el = card.find(class_=re.compile(r"price", re.I))
            price_cny = extract_price(price_el.get_text()) if price_el else 0.0

            title_el = card.find(class_=re.compile(r"title", re.I)) or card.find("a")
            title = (title_el.get("title") or title_el.get_text()).strip()[:100] if title_el else "Product"

            link = card.find("a", href=True)
            href = link["href"] if link else ""
            if href.startswith("//"):
                href = "https:" + href

            if img_src and price_cny > 0:
                results.append({
                    "image": img_src,
                    "title": title,
                    "price_cny": price_cny,
                    "source_url": href,
                })

            if len(results) >= 5:
                break

        except Exception:
            continue

    return results


# ─────────────────────────────────────────────
# ImgBB upload
# ─────────────────────────────────────────────

async def upload_to_imgbb(image_bytes: bytes) -> str:
    b64 = base64.b64encode(image_bytes).decode()
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.post("https://api.imgbb.com/1/upload", data={
            "key": IMGBB_KEY,
            "image": b64,
        })
        data = res.json()
    if not data.get("success"):
        raise HTTPException(status_code=500, detail=f"ImgBB upload failed: {data}")
    return data["data"]["url"]


# ─────────────────────────────────────────────
# Google Lens (identification + fallback)
# ─────────────────────────────────────────────

async def _lens_call(image_url: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.get("https://serpapi.com/search", params={
            "engine": "google_lens",
            "url": image_url,
            "api_key": SERPAPI_KEY,
        })
    return res.json()


async def get_keyword_from_google_lens(image_url: str) -> str:
    data = await _lens_call(image_url)

    # Try knowledge graph first — usually cleaner product name
    kg = data.get("knowledge_graph", {})
    if kg.get("title"):
        title = kg["title"]
        # Clean up the title
        title = clean_product_keyword(title)
        if title:
            return title[:50]

    matches = data.get("visual_matches", [])
    if matches:
        # Collect candidate titles and pick the shortest clean one
        candidates = []
        for m in matches[:5]:
            if m.get("title"):
                cleaned = clean_product_keyword(m.get("title"))
                if cleaned:
                    candidates.append(cleaned)
        
        if candidates:
            # Sort by length — shorter titles are usually cleaner product names
            candidates.sort(key=len)
            return candidates[0][:50]

    raise HTTPException(status_code=404, detail="Could not identify product from image")


def clean_product_keyword(title: str) -> str:
    """
    Clean product title to extract generic product name.
    Removes brand names, store names, and noise words.
    """
    # Remove common noise patterns
    title = re.sub(r'\s*[-|]\s*.*?(Amazon|Walmart|ZARA|Etsy|eBay|AliExpress|Alibaba).*$', '', title, flags=re.I)
    title = re.sub(r'\s*\|.*$', '', title)  # Remove everything after |
    title = re.sub(r'\s*-\s*[A-Z][a-z]+\s*$', '', title)  # Remove "- Color" at end
    
    # Remove noise words
    noise_words = [
        'buy', 'shop', 'store', 'online', 'sale', 'price', 'free shipping', 
        'new', 'used', 'best', 'top', 'cheap', 'discount', 'deal',
        'amazon.com', 'walmart.com', 'ebay.com', 'etsy.com',
        'men\'s', 'women\'s', 'unisex', 'adult', 'kids',
    ]
    for word in noise_words:
        title = re.sub(r'\b' + re.escape(word) + r'\b', '', title, flags=re.I)
    
    # Clean up whitespace
    title = re.sub(r'\s+', ' ', title).strip()
    
    return title


async def get_products_from_google_lens(image_url: str) -> List[Dict]:
    data = await _lens_call(image_url)
    matches = data.get("visual_matches", [])
    products = []
    for match in matches[:5]:
        try:
            price_cny = 0.0
            price_info = match.get("price", {})
            if isinstance(price_info, dict):
                try:
                    price_cny = float(price_info.get("extracted_value", 0) or 0)
                except (ValueError, TypeError):
                    pass
            if price_cny == 0:
                price_cny = 50.0

            products.append({
                "image": match.get("thumbnail", ""),
                "title": match.get("title", "Product")[:100],
                "price_cny": price_cny,
                "source_url": match.get("link", ""),
            })
        except Exception:
            continue
    if not products:
        raise HTTPException(status_code=404, detail="No products from Google Lens")
    return products


# ─────────────────────────────────────────────
# Main search orchestrator
# ─────────────────────────────────────────────

async def search_products(image_bytes: bytes) -> List[Dict]:
    """
    Search 1688 via Playwright + Chinese residential proxy.
    Returns empty list if no products found.
    """
    # Search 1688 via Playwright (direct image upload — no ImgBB needed)
    print("Searching 1688 via Playwright...")
    try:
        products = await search_1688_by_image_bytes(image_bytes)
        if products:
            print(f"✅ 1688 Playwright: {len(products)} products")
            return products
    except Exception as e:
        print(f"Playwright search failed: {e}")

    print("No products found")
    return []


async def search_1688_by_image(image_url: str) -> List[Dict]:
    """
    Search 1688 using image search only.
    Image search does NOT require authentication (unlike keyword search).
    """
    print(f"[1688 Image Search] Using image: {image_url[:60]}...")
    
    try:
        encoded_url = urllib.parse.quote(image_url, safe='')
        search_url = f"https://s.1688.com/youyuan/index.htm?tab=imageSearch&imageAddress={encoded_url}&spm=a26352.13672862.searchbox.input"
        html = await fetch_1688_with_unblocker(search_url)
        
        products = extract_products_from_json(html)
        if products:
            print(f"  ✅ Image search: Extracted {len(products)} products from JSON")
            return products
        
        if len(html) > 50000:
            print("  JSON extraction failed but HTML is large - trying HTML parser fallback")
            products = parse_1688_html_fallback(html)
            if products:
                print(f"  ✅ Image search: Extracted {len(products)} products from HTML fallback")
                return products
            
        print("  No products found in response")
        return []
        
    except Exception as e:
        print(f"  1688 image search error: {e}")
        return []


async def translate_to_chinese(english_text: str) -> str:
    """
    Translate English product name to Chinese using Google Translate.
    Falls back to original text if translation fails.
    """
    try:
        # Use Google Translate via httpx
        url = "https://translate.googleapis.com/translate_a/single"
        params = {
            "client": "gtx",
            "sl": "en",  # source language: English
            "tl": "zh-CN",  # target language: Chinese (Simplified)
            "dt": "t",
            "q": english_text,
        }
        
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, params=params)
        
        if response.status_code == 200:
            result = response.json()
            # Google Translate API returns: [[[translated_text, original_text, ...]]]
            if result and len(result) > 0 and len(result[0]) > 0:
                translated = result[0][0][0]
                print(f"  Translated '{english_text}' → '{translated}'")
                return translated
        
        print(f"  Translation failed, using original: {english_text}")
        return english_text
        
    except Exception as e:
        print(f"  Translation error: {e}, using original text")
        return english_text



async def fetch_1688_with_unblocker(url: str) -> str:
    """
    Fetch 1688 using Oxylabs Web Unblocker with JavaScript rendering.
    Handles bot detection automatically without manual CAPTCHA solving.
    
    Uses proxy-based approach for Web Unblocker free trial.
    """
    # Web Unblocker proxy endpoint
    proxy_url = f"http://{UNBLOCKER_USER}:{UNBLOCKER_PASS}@unblock.oxylabs.io:60000"
    
    for attempt in range(2):
        print(f"  [Attempt {attempt+1}] Fetching via Web Unblocker (proxy mode)...")
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=90,
                verify=False,  # Ignore SSL verification for proxy
            ) as client:
                # Add render parameter via custom header for JS rendering
                # x-oxylabs-render-wait tells unblocker to wait for JS to finish
                headers = {
                    **HEADERS,
                    "X-Oxylabs-Render": "html",          # Enable JS rendering
                    "X-Oxylabs-Render-Wait": "5000",     # Wait 5s for AJAX calls
                    "X-Oxylabs-Geo-Location": "China",
                    "X-Oxylabs-User-Agent-Type": "desktop",
                }
                
                res = await client.get(url, headers=headers)
            
            html = res.text
            print(f"    Status: {res.status_code}, Size: {len(html)} bytes")
            
            if res.status_code != 200:
                print(f"    HTTP error: {res.status_code}")
                await asyncio.sleep(3)
                continue
            
            # Validate we got full rendered page, not bot detection
            if len(html) < 50000:
                print("    Response too small (no-JS shell) - retrying...")
                await asyncio.sleep(3)
                continue
            
            if "rgv587_flag" in html or "data-sitekey" in html:
                print("    Bot detection markers found - retrying...")
                await asyncio.sleep(3)
                continue
            
            # Success - got full rendered page
            return html
            
        except Exception as e:
            print(f"    Error: {e}")
            await asyncio.sleep(3)
            continue
    
    # All attempts failed
    raise HTTPException(status_code=500, detail="Failed to fetch from 1688 after all attempts")
    
    raise HTTPException(status_code=500, detail="Failed to fetch from 1688 after all attempts")


def extract_price(text: str) -> float:
    cleaned = re.sub(r"[¥￥,\s]", "", str(text))
    # Take the first number (handles ranges like "10.00-20.00")
    match = re.search(r"(\d+\.?\d*)", cleaned)
    try:
        return float(match.group(1)) if match else 0.0
    except ValueError:
        return 0.0


# ─────────────────────────────────────────────
# API endpoints
# ─────────────────────────────────────────────

@app.post("/search")
async def image_search(file: UploadFile = File(...)):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")
    image_bytes = await file.read()
    if len(image_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Image too large (max 10MB)")
    if len(image_bytes) < 100:
        raise HTTPException(status_code=400, detail="Image too small or corrupted")
    try:
        products = await search_products(image_bytes)
        return {"products": products, "count": len(products)}
    except Exception as e:
        print(f"Unexpected error: {e}")
        raise HTTPException(status_code=500, detail="Search failed. Please try again.")


@app.get("/product")
async def product_detail(url: str):
    """
    Fetch full product detail from a 1688 offer page.
    Returns: title, images[], variants[], price_cny, description, source_url
    """
    if not url or "1688.com" not in url:
        raise HTTPException(status_code=400, detail="Valid 1688 product URL required")
    try:
        detail = await fetch_product_detail(url)
        return detail
    except Exception as e:
        print(f"[/product] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch product detail")


@app.get("/proxy-image")
async def proxy_image(url: str):
    """Proxy alicdn images — they block direct browser access without a 1688 referer."""
    from fastapi.responses import Response
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            res = await client.get(url, headers={
                "Referer": "https://www.1688.com/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })
        content_type = res.headers.get("content-type", "image/jpeg")
        return Response(content=res.content, media_type=content_type,
                        headers={"Cache-Control": "public, max-age=86400"})
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Image proxy failed: {e}")


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run("index:app", host="0.0.0.0", port=8000, reload=False)
