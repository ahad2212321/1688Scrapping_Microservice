"""
1688 image search using Playwright with Chinese residential proxy.
Uses a persistent browser instance — proxy connects once at startup, reused for all searches.
"""
import asyncio
import os
import re
import tempfile
from typing import List, Dict, Optional
from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from dotenv import load_dotenv

load_dotenv()

PROXY_USER = os.getenv("OXYLABS_RESIDENTIAL_USER")
PROXY_PASS = os.getenv("OXYLABS_RESIDENTIAL_PASS")

# Persistent browser instance — created once, reused for all searches
_browser: Optional[Browser] = None
_playwright_instance = None
_lock = asyncio.Lock()
_keepalive_task = None


async def get_browser() -> Browser:
    """Get or create the persistent browser with verified Chinese proxy."""
    global _browser, _playwright_instance, _keepalive_task
    if _browser and _browser.is_connected():
        return _browser

    print("[Playwright] Starting browser with Chinese residential proxy...")
    _playwright_instance = await async_playwright().start()
    cn_user = f"customer-{PROXY_USER}-cc-cn"

    for attempt in range(5):
        browser = await _playwright_instance.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            proxy={
                "server": "http://pr.oxylabs.io:7777",
                "username": cn_user,
                "password": PROXY_PASS,
            },
        )
        # Verify we have a Chinese IP   before accepting this browser
        try:
            ctx = await browser.new_context()
            page = await ctx.new_page()
            await page.goto("https://ip.oxylabs.io/location", timeout=15000)
            body = await page.evaluate("() => document.body.innerText")
            await ctx.close()
            if '"country":"CN"' in body or '"CN"' in body:
                print(f"[Playwright] ✅ Chinese IP confirmed on attempt {attempt + 1}")
                _browser = browser
                _keepalive_task = asyncio.create_task(_keepalive_loop())
                return _browser
            else:
                print(f"[Playwright] Non-CN IP on attempt {attempt + 1}, retrying...")
                await browser.close()
        except Exception as e:
            print(f"[Playwright] IP check failed attempt {attempt + 1}: {e}")
            await browser.close()

    # Fallback: use whatever we get
    print("[Playwright] Warning: could not verify Chinese IP, using last browser")
    _browser = await _playwright_instance.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
        proxy={
            "server": "http://pr.oxylabs.io:7777",
            "username": cn_user,
            "password": PROXY_PASS,
        },
    )
    return _browser


async def close_browser():
    """Shutdown the persistent browser (call on app shutdown)."""
    global _browser, _playwright_instance, _keepalive_task
    if _keepalive_task:
        _keepalive_task.cancel()
        _keepalive_task = None
    if _browser:
        await _browser.close()
        _browser = None
    if _playwright_instance:
        await _playwright_instance.stop()
        _playwright_instance = None


async def _keepalive_loop():
    """Ping 1688 every 3 minutes to keep proxy connection warm."""
    global _browser
    while True:
        await asyncio.sleep(180)  # 3 minutes
        try:
            if _browser and _browser.is_connected():
                ctx = await _browser.new_context()
                page = await ctx.new_page()
                await page.goto("https://s.1688.com", timeout=30000, wait_until="commit")
                await ctx.close()
                print("[Playwright] Keepalive ping OK")
        except Exception as e:
            print(f"[Playwright] Keepalive failed: {e}")
            _browser = None  # Force reconnect on next search


async def search_1688_by_image_bytes(image_bytes: bytes) -> List[Dict]:
    """Upload image bytes to 1688 image search and return products."""
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp.write(image_bytes)
        tmp_path = tmp.name
    try:
        return await _run_search(tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except:
            pass


async def _run_search(image_path: str) -> List[Dict]:
    """Run search with retry — reuses the persistent browser."""
    global _browser
    async with _lock:  # Prevent concurrent searches
        for attempt in range(3):
            print(f"[Playwright] Attempt {attempt + 1}/3")
            try:
                browser = await get_browser()
                result = await _do_search(browser, image_path)
                if result:
                    return result
                print(f"[Playwright] Attempt {attempt + 1} returned empty, retrying...")
            except Exception as e:
                print(f"[Playwright] Attempt {attempt + 1} failed: {e}")
                # Browser may be broken — reset it
                _browser = None
            await asyncio.sleep(1)
        print("[Playwright] All attempts exhausted")
        return []


async def _do_search(browser: Browser, image_path: str) -> List[Dict]:
    # Create a fresh context (tab) for each search — keeps cookies/state isolated
    context = await browser.new_context(
        viewport={"width": 1440, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
    )
    page = await context.new_page()

    try:
        print("[Playwright] Navigating to 1688 image search...")
        try:
            await page.goto(
                "https://s.1688.com/youyuan/index.htm?tab=imageSearch",
                timeout=60000,
                wait_until="commit",
            )
        except Exception as e:
            print(f"[Playwright] Navigation warning: {e}")

        # Wait for file input
        try:
            await page.wait_for_selector('input[type="file"]', timeout=15000)
        except Exception as e:
            print(f"[Playwright] File input wait failed: {e}")
            return []

        await page.wait_for_timeout(1000)

        # Upload image
        print("[Playwright] Uploading image...")
        await page.locator('input[type="file"]').first.set_input_files(image_path)

        # Wait for 搜索图片 button
        print("[Playwright] Waiting for 搜索图片 button...")
        try:
            await page.wait_for_function(
                """() => {
                    for (const el of document.querySelectorAll('*')) {
                        if (el.textContent.trim() === '搜索图片' && el.getBoundingClientRect().width > 0) return true;
                    }
                    return false;
                }""",
                timeout=15000,
            )
        except Exception as e:
            print(f"[Playwright] Button wait: {e}")

        await page.wait_for_timeout(1000)

        # Click 搜索图片
        clicked = await page.evaluate("""
            () => {
                for (const el of document.querySelectorAll('*')) {
                    if (el.textContent.trim() === '搜索图片' && el.getBoundingClientRect().width > 0) {
                        el.click();
                        return 'clicked: ' + el.className;
                    }
                }
                return 'not found';
            }
        """)
        print(f"[Playwright] Click: {clicked}")

        # Wait for navigation to results URL
        print("[Playwright] Waiting for results navigation...")
        try:
            await page.wait_for_url("**/imageId=**", timeout=20000)
            print(f"[Playwright] Results URL: {page.url[:100]}")
        except Exception as e:
            print(f"[Playwright] URL wait: {e}")

        # Wait for product cards
        try:
            await page.wait_for_selector('[class*="searchOfferWrapper"]', timeout=8000)
        except:
            await page.wait_for_timeout(5000)

        html = await page.content()
        print(f"[Playwright] Page: {len(html)} bytes")

        if "空空如也" in html:
            print("[Playwright] Empty results")
            return []

        products = await _extract_from_dom(page)
        if products:
            return products

        return _extract_from_html(html)

    finally:
        await context.close()


async def _extract_from_dom(page: Page) -> List[Dict]:
    try:
        products = await page.evaluate(r"""
            () => {
                const results = [];
                const seen = new Set();
                const cards = document.querySelectorAll('[class*="searchOfferWrapper"], [class*="offerListLayout"] > div');

                for (const card of Array.from(cards).slice(0, 40)) {
                    try {
                        const renderKey = card.getAttribute('data-renderkey') || '';
                        const offerMatch = renderKey.match(/_(\d{10,})$/);
                        const offerId = offerMatch ? offerMatch[1] : '';
                        if (!offerId || seen.has(offerId)) continue;
                        seen.add(offerId);

                        const source_url = 'https://detail.1688.com/offer/' + offerId + '.html';

                        const imgEl = card.querySelector('[class*="offerImg"] img, [class*="offerImgWrapper"] img, [class*="offerImgInner"] img');
                        let img = imgEl ? (imgEl.getAttribute('src') || '') : '';
                        if (img.startsWith('//')) img = 'https:' + img;
                        img = img.replace(/\.jpg_\d+.*$/, '.jpg').replace(/\.png_\d+.*$/, '.png');

                        const titleEl = card.querySelector('[class*="offerTitle"], [class*="title"]');
                        let title = titleEl ? titleEl.textContent.trim() : '';
                        title = title.replace(/\s+/g, ' ').trim().substring(0, 100);

                        const colDesc = card.querySelector('[class*="colDesc"]');
                        let price = 0;
                        if (colDesc) {
                            const text = colDesc.textContent.replace(/[¥￥\s]/g, '').trim();
                            const match = text.match(/^(\d+\.?\d*)/);
                            if (match) price = parseFloat(match[1]);
                        }
                        if (price === 0) {
                            const priceItem = card.querySelector('[class*="priceItem"]');
                            if (priceItem) {
                                const text = priceItem.textContent.replace(/[¥￥\s]/g, '').trim();
                                const match = text.match(/^(\d+\.?\d*)/);
                                if (match) price = parseFloat(match[1]);
                            }
                        }

                        if (offerId && img) {
                            if (!title) title = '1688 Product ' + offerId;
                            results.push({ title, price_cny: price, image: img, source_url });
                        }

                        if (results.length >= 20) break;
                    } catch(e) {}
                }
                return results;
            }
        """)
        print(f"[DOM Extract] {len(products)} products")
        return products
    except Exception as e:
        print(f"[DOM Extract] Error: {e}")
        return []


def _extract_from_html(html: str) -> List[Dict]:
    results = []
    subjects = re.findall(r'"subject"\s*:\s*"([^"]+)"', html)
    offer_ids = re.findall(r'"offerId"\s*:\s*"(\d+)"', html)
    img_urls = re.findall(r'"imgUrl"\s*:\s*"(//[^"]+)"', html)
    prices = re.findall(r'"price"\s*:\s*"([\d.]+)"', html)

    for i in range(min(20, len(subjects))):
        img = ("https:" + img_urls[i]) if i < len(img_urls) else ""
        price_cny = float(prices[i]) if i < len(prices) else 0.0
        offer_id = offer_ids[i] if i < len(offer_ids) else ""
        source_url = f"https://detail.1688.com/offer/{offer_id}.html" if offer_id else ""
        if subjects[i] and price_cny > 0:
            results.append({
                "image": img,
                "title": subjects[i][:100],
                "price_cny": price_cny,
                "source_url": source_url,
            })
    return results


# ─────────────────────────────────────────────
# Product detail page scraping her
# ─────────────────────────────────────────────

async def fetch_product_detail(source_url: str) -> Dict:
    """
    Fetch full product detail from a 1688 offer page.
    Returns images, variants (skuProps), description, and price range.

    Called by the /product endpoint when a user opens a product detail page.
    Uses the same persistent browser + Chinese residential proxy as image search.

    Return shape:
        {
            "title": str,
            "price_cny": float,
            "images": [str, ...],       # full-res alicdn URLs, up to 10
            "variants": [               # e.g. [{"name": "颜色", "values": ["红", "蓝"]}]
                {"name": str, "values": [str, ...]},
                ...
            ],
            "description": str,
            "source_url": str
        }
    """
    global _browser
    async with _lock:
        for attempt in range(3):
            print(f"[ProductDetail] Attempt {attempt + 1}/3 for {source_url[:60]}")
            try:
                browser = await get_browser()
                result = await _do_fetch_detail(browser, source_url)
                if result:
                    return result
            except Exception as e:
                print(f"[ProductDetail] Attempt {attempt + 1} failed: {e}")
                _browser = None
            await asyncio.sleep(1)
        print("[ProductDetail] All attempts exhausted, returning empty detail")
        return {}


async def _do_fetch_detail(browser: Browser, source_url: str) -> Dict:
    context = await browser.new_context(
        viewport={"width": 1440, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
    )
    page = await context.new_page()

    try:
        print(f"[ProductDetail] Navigating to {source_url[:80]}...")
        try:
            await page.goto(source_url, timeout=60000, wait_until="domcontentloaded")
        except Exception as e:
            print(f"[ProductDetail] Navigation warning: {e}")

        # Wait for product content to load
        await page.wait_for_timeout(3000)

        # Try to wait for key elements
        try:
            await page.wait_for_selector('[class*="detail"], [class*="product"], [class*="offer"]', timeout=10000)
        except Exception:
            pass

        html = await page.content()
        print(f"[ProductDetail] Page size: {len(html)} bytes")

        # Extract via DOM first (most reliable)
        detail = await _extract_detail_from_dom(page)

        # Fill in gaps from HTML/JSON if DOM extraction was incomplete
        if not detail.get("images") or not detail.get("variants"):
            html_detail = _extract_detail_from_html(html)
            if not detail.get("images") and html_detail.get("images"):
                detail["images"] = html_detail["images"]
            if not detail.get("variants") and html_detail.get("variants"):
                detail["variants"] = html_detail["variants"]
            if not detail.get("price_cny") and html_detail.get("price_cny"):
                detail["price_cny"] = html_detail["price_cny"]
            if not detail.get("title") and html_detail.get("title"):
                detail["title"] = html_detail["title"]

        detail["source_url"] = source_url
        return detail

    finally:
        await context.close()


async def _extract_detail_from_dom(page: Page) -> Dict:
    """Extract product detail data from the live DOM."""
    try:
        detail = await page.evaluate(r"""
            () => {
                const result = { images: [], variants: [], title: '', price_cny: 0, description: '' };

                // ── Title ──
                const titleSelectors = [
                    '[class*="title-text"]', '[class*="product-title"]',
                    '[class*="offer-title"]', 'h1', '[class*="detailTitle"]',
                ];
                for (const sel of titleSelectors) {
                    const el = document.querySelector(sel);
                    if (el && el.textContent.trim().length > 3) {
                        result.title = el.textContent.trim().substring(0, 200);
                        break;
                    }
                }

                // ── Images ──
                // Main product images (carousel / thumbnail strip)
                const imgSelectors = [
                    '[class*="mainPic"] img', '[class*="main-pic"] img',
                    '[class*="thumbItem"] img', '[class*="thumb-item"] img',
                    '[class*="imgList"] img', '[class*="img-list"] img',
                    '[class*="detailImg"] img', '[class*="gallery"] img',
                ];
                const seenImgs = new Set();
                for (const sel of imgSelectors) {
                    for (const img of document.querySelectorAll(sel)) {
                        let src = img.getAttribute('src') || img.getAttribute('data-src') || '';
                        if (src.startsWith('//')) src = 'https:' + src;
                        // Strip size suffixes to get full-res
                        src = src.replace(/_\d+x\d+.*?\.(jpg|png|webp)/, '.$1')
                                 .replace(/\.jpg_\d+.*$/, '.jpg')
                                 .replace(/\.png_\d+.*$/, '.png');
                        if (src.startsWith('https://') && !seenImgs.has(src) && src.includes('alicdn')) {
                            seenImgs.add(src);
                            result.images.push(src);
                        }
                    }
                }

                // ── Price ──
                const priceSelectors = [
                    '[class*="price-text"]', '[class*="priceText"]',
                    '[class*="price-num"]', '[class*="priceNum"]',
                    '[class*="price"]',
                ];
                for (const sel of priceSelectors) {
                    const el = document.querySelector(sel);
                    if (el) {
                        const text = el.textContent.replace(/[¥￥,\s]/g, '').trim();
                        const match = text.match(/(\d+\.?\d*)/);
                        if (match) {
                            result.price_cny = parseFloat(match[1]);
                            break;
                        }
                    }
                }

                // ── Variants (skuProps) ──
                // 1688 renders variant groups as prop rows with clickable items
                const propSelectors = [
                    '[class*="sku-prop"]', '[class*="skuProp"]',
                    '[class*="prop-item"]', '[class*="propItem"]',
                    '[class*="sku-item"]', '[class*="skuItem"]',
                    '[class*="attr-item"]', '[class*="attrItem"]',
                ];
                const variantGroups = {};
                for (const sel of propSelectors) {
                    for (const group of document.querySelectorAll(sel)) {
                        // Find the label (e.g. "颜色", "尺寸")
                        const labelEl = group.querySelector('[class*="label"], [class*="name"], dt, th');
                        const label = labelEl ? labelEl.textContent.trim() : '';
                        if (!label) continue;

                        // Find all option values
                        const optionEls = group.querySelectorAll('[class*="value"], [class*="option"], li, dd');
                        const options = [];
                        for (const opt of optionEls) {
                            const text = opt.textContent.trim();
                            if (text && text !== label && text.length < 50) {
                                options.push(text);
                            }
                        }
                        if (options.length > 0) {
                            variantGroups[label] = [...new Set(options)];
                        }
                    }
                }
                result.variants = Object.entries(variantGroups).map(([name, values]) => ({ name, values }));

                // ── Description (first meaningful paragraph) ──
                const descSelectors = [
                    '[class*="description"]', '[class*="detail-desc"]',
                    '[class*="detailDesc"]', '[class*="product-desc"]',
                ];
                for (const sel of descSelectors) {
                    const el = document.querySelector(sel);
                    if (el) {
                        result.description = el.textContent.trim().substring(0, 500);
                        break;
                    }
                }

                return result;
            }
        """)
        print(f"[ProductDetail DOM] title={bool(detail.get('title'))}, images={len(detail.get('images', []))}, variants={len(detail.get('variants', []))}")
        return detail
    except Exception as e:
        print(f"[ProductDetail DOM] Error: {e}")
        return {}


def _extract_detail_from_html(html: str) -> Dict:
    """
    Fallback: extract product detail from raw HTML/embedded JSON.
    1688 detail pages embed data in window.__INIT_DATA__ or similar globals.
    """
    detail: Dict = {"images": [], "variants": [], "title": "", "price_cny": 0}

    # ── Try embedded JSON global ──
    json_patterns = [
        r'window\.__INIT_DATA__\s*=\s*(\{.*?\})\s*;',
        r'window\.detailData\s*=\s*(\{.*?\})\s*;',
        r'window\.offerDetail\s*=\s*(\{.*?\})\s*;',
        r'"skuProps"\s*:\s*(\[.*?\])',
    ]
    for pattern in json_patterns:
        match = re.search(pattern, html, re.DOTALL)
        if not match:
            continue
        try:
            raw = match.group(1)
            data = json.loads(raw)

            # Navigate common paths to find sku/image data
            offer = (
                data.get("offerDetail") or
                data.get("detail") or
                data.get("data", {}).get("offerDetail") or
                data
            )

            # Imagess
            main_imgs = offer.get("mainImgUrl") or offer.get("mainPicUrl") or ""
            if isinstance(main_imgs, str) and main_imgs:
                img = main_imgs if main_imgs.startswith("http") else "https:" + main_imgs
                detail["images"].append(img)

            img_list = offer.get("imageList") or offer.get("imgList") or []
            for img_item in img_list:
                url = img_item if isinstance(img_item, str) else img_item.get("imgUrl", "")
                if url.startswith("//"):
                    url = "https:" + url
                if url and url not in detail["images"]:
                    detail["images"].append(url)

            # Title
            detail["title"] = (offer.get("subject") or offer.get("title") or "")[:200]

            # Price
            price_info = offer.get("priceInfo") or offer.get("price") or {}
            if isinstance(price_info, dict):
                price_str = price_info.get("price") or price_info.get("priceText") or "0"
            else:
                price_str = str(price_info)
            detail["price_cny"] = _parse_price(str(price_str))

            # Variants (skuProps)
            sku_props = offer.get("skuProps") or offer.get("skuModel", {}).get("skuProps") or []
            for prop in sku_props:
                name = prop.get("propName") or prop.get("name") or ""
                values_raw = prop.get("value") or prop.get("values") or []
                values = [
                    (v.get("name") or v.get("valueName") or str(v))
                    for v in values_raw
                    if isinstance(v, dict)
                ] if values_raw and isinstance(values_raw[0], dict) else [str(v) for v in values_raw]
                if name and values:
                    detail["variants"].append({"name": name, "values": values})

            if detail["images"] or detail["variants"]:
                break
        except Exception as e:
            print(f"[ProductDetail HTML] JSON parse error: {e}")
            continue

    # ── Regex fallback for images ──
    if not detail["images"]:
        img_matches = re.findall(r'"(?:imgUrl|mainPicUrl|imageUrl)"\s*:\s*"(//[^"]+)"', html)
        for img in img_matches[:10]:
            url = "https:" + img
            if url not in detail["images"]:
                detail["images"].append(url)

    # ── Regex fallback for title ──
    if not detail["title"]:
        title_match = re.search(r'"subject"\s*:\s*"([^"]{5,200})"', html)
        if title_match:
            detail["title"] = title_match.group(1)

    return detail


def _parse_price(text: str) -> float:
    cleaned = re.sub(r"[¥￥,\s]", "", text)
    match = re.search(r"(\d+\.?\d*)", cleaned)
    try:
        return float(match.group(1)) if match else 0.0
    except ValueError:
        return 0.0
