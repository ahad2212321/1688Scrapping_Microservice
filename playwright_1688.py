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

        # Try to wait for SKU props to render (React components)
        try:
            await page.wait_for_selector(
                '[class*="sku"], [class*="prop"], [class*="variant"], [class*="attr"]',
                timeout=8000
            )
        except Exception:
            pass

        # Scroll to trigger lazy-loaded content
        try:
            await page.evaluate("window.scrollTo(0, 500)")
            await page.wait_for_timeout(1500)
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
    """
    Extract product detail from the live DOM.
    1688 detail pages use React-rendered components — we wait for them to settle
    then extract via multiple selector strategies.
    """
    try:
        # Wait longer for React to render SKU props
        await page.wait_for_timeout(2000)

        # Try to trigger SKU prop rendering by scrolling
        try:
            await page.evaluate("window.scrollTo(0, 400)")
            await page.wait_for_timeout(1000)
        except Exception:
            pass

        detail = await page.evaluate(r"""
            () => {
                const result = { images: [], variants: [], title: '', price_cny: 0, description: '' };

                // ── Title ──
                const titleSelectors = [
                    '[class*="title-text"]',
                    '[class*="product-title"]',
                    '[class*="offer-title"]',
                    '[class*="detailTitle"]',
                    '.title-text',
                    'h1',
                ];
                for (const sel of titleSelectors) {
                    const el = document.querySelector(sel);
                    if (el && el.textContent.trim().length > 3) {
                        result.title = el.textContent.trim().substring(0, 200);
                        break;
                    }
                }

                // ── Images ──
                const seenImgs = new Set();
                const addImg = (src) => {
                    if (!src) return;
                    if (src.startsWith('//')) src = 'https:' + src;
                    // Strip thumbnail size suffixes to get full-res
                    src = src.replace(/_\d+x\d+q\d+\.(jpg|png|webp)/i, '.$1')
                             .replace(/_\d+x\d+\.(jpg|png|webp)/i, '.$1')
                             .replace(/\.jpg_\d+.*$/, '.jpg')
                             .replace(/\.png_\d+.*$/, '.png')
                             .replace(/\.webp_\d+.*$/, '.webp');
                    if (src.startsWith('https://') && !seenImgs.has(src) &&
                        (src.includes('alicdn') || src.includes('1688'))) {
                        seenImgs.add(src);
                        result.images.push(src);
                    }
                };

                const imgSelectors = [
                    '[class*="mainPic"] img',
                    '[class*="main-pic"] img',
                    '[class*="thumbItem"] img',
                    '[class*="thumb-item"] img',
                    '[class*="imgList"] img',
                    '[class*="img-list"] img',
                    '[class*="detailImg"] img',
                    '[class*="gallery"] img',
                    '[class*="imageGallery"] img',
                    '[class*="image-gallery"] img',
                ];
                for (const sel of imgSelectors) {
                    for (const img of document.querySelectorAll(sel)) {
                        addImg(img.getAttribute('src') || img.getAttribute('data-src') || img.getAttribute('data-lazy') || '');
                    }
                }

                // ── Price ──
                const priceSelectors = [
                    '[class*="price-text"]',
                    '[class*="priceText"]',
                    '[class*="price-num"]',
                    '[class*="priceNum"]',
                    '[class*="price-range"]',
                    '[class*="priceRange"]',
                    '[class*="price"]',
                ];
                for (const sel of priceSelectors) {
                    const el = document.querySelector(sel);
                    if (el) {
                        const text = el.textContent.replace(/[¥￥,\s]/g, '').trim();
                        const match = text.match(/(\d+\.?\d*)/);
                        if (match && parseFloat(match[1]) > 0) {
                            result.price_cny = parseFloat(match[1]);
                            break;
                        }
                    }
                }

                // ── Variants — Strategy 1: skuProp rows (most common on 1688) ──
                // 1688 renders variants as: label row + clickable value chips
                const variantMap = {};

                // Try multiple container selectors
                const containerSelectors = [
                    '[class*="sku-prop"]',
                    '[class*="skuProp"]',
                    '[class*="prop-item"]',
                    '[class*="propItem"]',
                    '[class*="sku-item"]',
                    '[class*="skuItem"]',
                    '[class*="attr-item"]',
                    '[class*="attrItem"]',
                    '[class*="sku-list"]',
                    '[class*="skuList"]',
                ];

                for (const sel of containerSelectors) {
                    const groups = document.querySelectorAll(sel);
                    if (groups.length === 0) continue;

                    for (const group of groups) {
                        // Find label — try multiple patterns
                        let label = '';
                        const labelSelectors = [
                            '[class*="label"]',
                            '[class*="name"]',
                            '[class*="title"]',
                            'dt',
                            'th',
                            'span:first-child',
                        ];
                        for (const lSel of labelSelectors) {
                            const lEl = group.querySelector(lSel);
                            if (lEl) {
                                const t = lEl.textContent.trim().replace(/:$/, '').replace(/：$/, '');
                                if (t && t.length < 30) { label = t; break; }
                            }
                        }
                        if (!label) continue;

                        // Find values — try multiple patterns
                        const valueSelectors = [
                            '[class*="value"]',
                            '[class*="option"]',
                            '[class*="item"]',
                            'li',
                            'dd',
                            'button',
                            'span',
                        ];
                        const values = new Set();
                        for (const vSel of valueSelectors) {
                            for (const vEl of group.querySelectorAll(vSel)) {
                                // Skip if it's the label itself
                                if (vEl.textContent.trim() === label) continue;
                                // Skip if it contains child elements that are also value containers
                                const text = vEl.textContent.trim();
                                if (text && text.length > 0 && text.length < 60 &&
                                    text !== label && !text.includes('\n')) {
                                    values.add(text);
                                }
                            }
                            if (values.size > 0) break;
                        }

                        if (values.size > 0) {
                            variantMap[label] = [...values];
                        }
                    }
                    if (Object.keys(variantMap).length > 0) break;
                }

                // ── Variants — Strategy 2: scan for color/size image chips ──
                // 1688 sometimes renders color variants as image thumbnails
                if (Object.keys(variantMap).length === 0) {
                    const skuImgContainers = document.querySelectorAll(
                        '[class*="sku-img"], [class*="skuImg"], [class*="color-item"], [class*="colorItem"]'
                    );
                    if (skuImgContainers.length > 0) {
                        const colorValues = [];
                        for (const el of skuImgContainers) {
                            const title = el.getAttribute('title') || el.getAttribute('data-value') || el.textContent.trim();
                            if (title && title.length < 50) colorValues.push(title);
                        }
                        if (colorValues.length > 0) variantMap['颜色'] = colorValues;
                    }
                }

                // ── Variants — Strategy 3: extract from page JSON data ──
                // 1688 embeds SKU data in script tags as JSON
                if (Object.keys(variantMap).length === 0) {
                    const scripts = document.querySelectorAll('script');
                    for (const script of scripts) {
                        const content = script.textContent || '';
                        if (!content.includes('skuProps') && !content.includes('sku_props')) continue;

                        // Try to find skuProps array in script content
                        const skuMatch = content.match(/"skuProps"\s*:\s*(\[[\s\S]*?\])\s*[,}]/);
                        if (skuMatch) {
                            try {
                                const skuProps = JSON.parse(skuMatch[1]);
                                for (const prop of skuProps) {
                                    const name = prop.propName || prop.name || '';
                                    const vals = (prop.value || prop.values || []).map(v =>
                                        v.name || v.valueName || String(v)
                                    ).filter(v => v && v.length < 60);
                                    if (name && vals.length > 0) variantMap[name] = vals;
                                }
                                if (Object.keys(variantMap).length > 0) break;
                            } catch(e) {}
                        }
                    }
                }

                result.variants = Object.entries(variantMap).map(([name, values]) => ({ name, values }));

                // ── Description ──
                const descSelectors = [
                    '[class*="description"]',
                    '[class*="detail-desc"]',
                    '[class*="detailDesc"]',
                    '[class*="product-desc"]',
                    '[class*="offer-detail"]',
                ];
                for (const sel of descSelectors) {
                    const el = document.querySelector(sel);
                    if (el) {
                        const text = el.textContent.trim();
                        if (text.length > 10) {
                            result.description = text.substring(0, 500);
                            break;
                        }
                    }
                }

                return result;
            }
        """)
        print(f"[ProductDetail DOM] title={bool(detail.get('title'))}, "
              f"images={len(detail.get('images', []))}, "
              f"variants={len(detail.get('variants', []))}, "
              f"price={detail.get('price_cny', 0)}")
        return detail
    except Exception as e:
        print(f"[ProductDetail DOM] Error: {e}")
        return {}


def _extract_detail_from_html(html: str) -> Dict:
    """
    Fallback: extract product detail from raw HTML/embedded JSON.
    1688 detail pages embed SKU data in multiple script tag patterns.
    Tries several known structures in order of reliability.
    """
    import json as _json
    detail: Dict = {"images": [], "variants": [], "title": "", "price_cny": 0}

    # ── Strategy 1: window.__INIT_DATA__ (most complete — has full skuProps) ──
    init_patterns = [
        r'window\.__INIT_DATA__\s*=\s*(\{.*?\})\s*;',
        r'window\.detailData\s*=\s*(\{.*?\})\s*;',
        r'window\.offerDetail\s*=\s*(\{.*?\})\s*;',
        r'window\._init_data_\s*=\s*(\{.*?\})\s*;',
    ]
    for pattern in init_patterns:
        match = re.search(pattern, html, re.DOTALL)
        if not match:
            continue
        try:
            data = _json.loads(match.group(1))
            offer = (
                data.get("offerDetail") or
                data.get("detail") or
                data.get("data", {}).get("offerDetail") or
                data.get("data", {}).get("detail") or
                data
            )

            # Title
            detail["title"] = (offer.get("subject") or offer.get("title") or "")[:200]

            # Price
            price_info = offer.get("priceInfo") or offer.get("price") or {}
            if isinstance(price_info, dict):
                price_str = price_info.get("price") or price_info.get("priceText") or "0"
            else:
                price_str = str(price_info)
            detail["price_cny"] = _parse_price(str(price_str))

            # Images
            for key in ["mainImgUrl", "mainPicUrl", "imgUrl"]:
                val = offer.get(key, "")
                if val:
                    url = val if val.startswith("http") else "https:" + val
                    if url not in detail["images"]:
                        detail["images"].append(url)
            for img_list_key in ["imageList", "imgList", "images"]:
                for item in offer.get(img_list_key, []):
                    url = item if isinstance(item, str) else item.get("imgUrl", "")
                    if url.startswith("//"): url = "https:" + url
                    if url and url not in detail["images"]:
                        detail["images"].append(url)

            # Variants — skuProps
            sku_props = (
                offer.get("skuProps") or
                offer.get("skuModel", {}).get("skuProps") or
                data.get("skuProps") or
                []
            )
            for prop in sku_props:
                name = prop.get("propName") or prop.get("name") or ""
                values_raw = prop.get("value") or prop.get("values") or []
                if not values_raw:
                    continue
                if isinstance(values_raw[0], dict):
                    values = [v.get("name") or v.get("valueName") or str(v) for v in values_raw]
                else:
                    values = [str(v) for v in values_raw]
                values = [v for v in values if v and len(v) < 60]
                if name and values:
                    detail["variants"].append({"name": name, "values": values})

            if detail["images"] or detail["variants"] or detail["title"]:
                break
        except Exception as e:
            print(f"[ProductDetail HTML] Init data parse error: {e}")
            continue

    # ── Strategy 2: standalone skuProps JSON array in any script ──
    if not detail["variants"]:
        sku_match = re.search(r'"skuProps"\s*:\s*(\[[\s\S]*?\])\s*[,}]', html)
        if sku_match:
            try:
                sku_props = _json.loads(sku_match.group(1))
                for prop in sku_props:
                    name = prop.get("propName") or prop.get("name") or ""
                    values_raw = prop.get("value") or prop.get("values") or []
                    if isinstance(values_raw, list) and values_raw:
                        if isinstance(values_raw[0], dict):
                            values = [v.get("name") or v.get("valueName") or "" for v in values_raw]
                        else:
                            values = [str(v) for v in values_raw]
                        values = [v for v in values if v and len(v) < 60]
                        if name and values:
                            detail["variants"].append({"name": name, "values": values})
            except Exception as e:
                print(f"[ProductDetail HTML] skuProps parse error: {e}")

    # ── Strategy 3: regex fallback for images ──
    if not detail["images"]:
        img_matches = re.findall(r'"(?:imgUrl|mainPicUrl|imageUrl|mainImgUrl)"\s*:\s*"((?:https?:)?//[^"]+)"', html)
        seen = set()
        for img in img_matches[:10]:
            url = ("https:" + img) if img.startswith("//") else img
            if url not in seen:
                seen.add(url)
                detail["images"].append(url)

    # ── Strategy 4: regex fallback for title ──
    if not detail["title"]:
        for pattern in [r'"subject"\s*:\s*"([^"]{5,200})"', r'"title"\s*:\s*"([^"]{5,200})"']:
            m = re.search(pattern, html)
            if m:
                detail["title"] = m.group(1)
                break

    # ── Strategy 5: regex fallback for price ──
    if not detail["price_cny"]:
        for pattern in [r'"price"\s*:\s*"([\d.]+)"', r'"priceText"\s*:\s*"([\d.]+)"']:
            m = re.search(pattern, html)
            if m:
                detail["price_cny"] = float(m.group(1))
                break

    return detail


def _parse_price(text: str) -> float:
    cleaned = re.sub(r"[¥￥,\s]", "", text)
    match = re.search(r"(\d+\.?\d*)", cleaned)
    try:
        return float(match.group(1)) if match else 0.0
    except ValueError:
        return 0.0
