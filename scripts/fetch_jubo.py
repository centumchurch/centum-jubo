import os
import io
import json
import re
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin
import requests
from PIL import Image, ImageFilter
from playwright.sync_api import sync_playwright

BOARD_URL = "https://www.centum.org/?idx=c65f8e88d2084f/c65f8e997208a8"
KST = timezone(timedelta(hours=9))
SPLIT_MODE = os.environ.get("SPLIT_MODE", "auto")
PAGE_ORDER = [1, 2, 3, 0]

MAX_FETCH = 10     # 게시판에서 최소 8주 이상 확보하기 위해 최근 10주 확인
MAX_ARCHIVE = 24   # 누적 보관할 최대 주보 개수


def download_image(url: str, cookies: list) -> Image.Image:
    session = requests.Session()
    for c in cookies:
        session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": BOARD_URL,
    }
    resp = session.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    return Image.open(io.BytesIO(resp.content)).convert("RGB")


def split_into_4_pages(images: list) -> list:
    if len(images) >= 4:
        return [images[i] for i in PAGE_ORDER]

    if len(images) == 2:
        pages = []
        for img in images:
            w, h = img.size
            pages.append(img.crop((0, 0, w // 2, h)))
            pages.append(img.crop((w // 2, 0, w, h)))
        return [pages[i] for i in PAGE_ORDER]

    img = images[0]
    w, h = img.size
    ratio = w / h

    mode = SPLIT_MODE
    if mode == "auto":
        if ratio >= 2.3:
            mode = "1x4"
        elif ratio <= 0.45:
            mode = "4x1"
        else:
            mode = "2x2"

    if mode == "1x4":
        step = w // 4
        pages = [img.crop((i * step, 0, (i + 1) * step, h)) for i in range(4)]
    elif mode == "4x1":
        step = h // 4
        pages = [img.crop((0, i * step, w, (i + 1) * step)) for i in range(4)]
    else:
        mw, mh = w // 2, h // 2
        pages = [
            img.crop((0, 0, mw, mh)),
            img.crop((mw, 0, w, mh)),
            img.crop((0, mh, mw, h)),
            img.crop((mw, mh, w, h)),
        ]

    return [pages[i] for i in PAGE_ORDER]


def parse_date(text: str):
    m = re.search(r"(20\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일", text or "")
    if not m:
        return None, None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y:04d}-{mo:02d}-{d:02d}", f"{y}년 {mo}월 {d}일"


UPSCALE = float(os.environ.get("UPSCALE", "2"))   # 선명하게: 2배 확대


def enhance(img: Image.Image) -> Image.Image:
    """글자가 더 또렷하게 보이도록 2배 확대 + 선명하게 처리"""
    if UPSCALE > 1:
        img = img.resize((int(img.width * UPSCALE), int(img.height * UPSCALE)), Image.LANCZOS)
    return img.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=2))


def build_pages_meta(folder_rel: str) -> list:
    return [
        {"id": 1, "label": "1. 예배순서", "file": f"{folder_rel}/page1.png"},
        {"id": 2, "label": "2. 교회소식", "file": f"{folder_rel}/page2.png"},
        {"id": 3, "label": "3. 사랑방·예물", "file": f"{folder_rel}/page3.png"},
        {"id": 4, "label": "4. 봉사안내", "file": f"{folder_rel}/page4.png"},
    ]


def issue_files_exist(date_key: str) -> bool:
    return all(os.path.exists(f"images/{date_key}/page{i}.png") for i in range(1, 5))


def load_existing_issues() -> dict:
    issues_map = {}
    if os.path.exists("data.json"):
        try:
            with open("data.json", "r", encoding="utf-8") as f:
                old = json.load(f)
            for item in old.get("issues", []):
                dk = item.get("date")
                if dk and issue_files_exist(dk):
                    issues_map[dk] = item
        except Exception:
            pass
    return issues_map


def collect_images_from_page(detail_page) -> list:
    detail_url = detail_page.url
    imgs = detail_page.eval_on_selector_all(
        "img",
        """els => els.map(e => ({
            src: e.currentSrc || e.src,
            w: e.naturalWidth,
            h: e.naturalHeight
        }))"""
    )
    img_urls = []
    for item in imgs:
        src = item.get("src", "")
        if not src or src.startswith("data:"):
            continue
        if item.get("w", 0) >= 400 and item.get("h", 0) >= 400:
            full_url = urljoin(detail_url, src)
            if full_url not in img_urls:
                img_urls.append(full_url)
    return img_urls


def main():
    os.makedirs("images", exist_ok=True)
    issues_map = load_existing_issues()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        print(f"[INFO] 게시판 접속: {BOARD_URL}")
        page.goto(BOARD_URL, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(3000)

        btn_locator = page.locator("text=주보보기")
        total_btns = min(btn_locator.count(), MAX_FETCH)
        if total_btns == 0:
            raise RuntimeError("게시판에서 '주보보기' 버튼을 찾지 못했습니다.")

        # 게시판 목록에서 각 카드의 고유 날짜와 링크(href) 먼저 추출
        entries = []
        for idx in range(total_btns):
            info = btn_locator.nth(idx).evaluate("""el => {
                const a = el.closest('a');
                const href = a && a.href && !a.href.startsWith('javascript:') ? a.href : '';
                let cur = el;
                for (let i = 0; i < 8 && cur; i++) {
                    const txt = cur.innerText || '';
                    const matches = txt.match(/20\\d{2}\\s*년\\s*\\d{1,2}\\s*월\\s*\\d{1,2}\\s*일/g);
                    if (matches && matches.length === 1) {
                        return { text: matches[0], href: href };
                    }
                    cur = cur.parentElement;
                }
                return { text: '', href: href };
            }""")
            dk, label = parse_date(info.get("text", ""))
            entries.append((idx, dk, label, info.get("href", "")))
            print(f"[LIST #{idx+1}] date={dk}, label={label}, href={info.get('href', '')[:60]}")

        for idx, date_key, date_label, href in entries:
            # 2번째 항목부터는 이미 저장된 날짜면 건너뛰기 (최신 1개는 수정본 반영 위해 갱신)
            if idx > 0 and date_key and issue_files_exist(date_key):
                print(f"[SKIP] 이미 저장됨: {date_label}")
                issues_map[date_key] = {
                    "date": date_key,
                    "label": date_label,
                    "pages": build_pages_meta(f"images/{date_key}"),
                }
                continue

            detail_page = None
            opened_new_tab = False
            try:
                # 링크(href)가 있으면 새 탭으로 바로 열기 (가장 빠르고 안정적)
                if href and href != BOARD_URL:
                    detail_page = context.new_page()
                    opened_new_tab = True
                    detail_page.goto(href, wait_until="networkidle", timeout=45000)
                else:
                    if page.url != BOARD_URL:
                        page.goto(BOARD_URL, wait_until="networkidle", timeout=60000)
                        page.wait_for_timeout(2000)
                    target_btn = page.locator("text=주보보기").nth(idx)
                    try:
                        with context.expect_page(timeout=5000) as new_page_info:
                            target_btn.click()
                        detail_page = new_page_info.value
                        detail_page.wait_for_load_state("networkidle", timeout=30000)
                        opened_new_tab = True
                    except Exception:
                        detail_page = page
                        detail_page.wait_for_load_state("networkidle", timeout=30000)

                detail_page.wait_for_timeout(2500)

                if not date_key:
                    dk2, lb2 = parse_date(detail_page.inner_text("body"))
                    date_key = dk2 or f"unknown-{idx+1:02d}"
                    date_label = lb2 or f"주보 #{idx+1}"

                img_urls = collect_images_from_page(detail_page)
                cookies = context.cookies()

                if opened_new_tab and detail_page:
                    detail_page.close()
                elif not opened_new_tab:
                    page.goto(BOARD_URL, wait_until="networkidle", timeout=60000)
                    page.wait_for_timeout(1500)

                if not img_urls:
                    print(f"[WARN] 이미지 없음: #{idx+1} {date_label}")
                    continue

                print(f"[INFO] 수집 중: #{idx+1} {date_label} ({len(img_urls)}장)")
                downloaded = [download_image(u, cookies) for u in img_urls]
                pages = split_into_4_pages(downloaded)

                out_dir = f"images/{date_key}"
                os.makedirs(out_dir, exist_ok=True)
                for p_idx, pg in enumerate(pages, start=1):
                    enhance(pg).save(f"{out_dir}/page{p_idx}.png", format="PNG", optimize=True)

                issues_map[date_key] = {
                    "date": date_key,
                    "label": date_label,
                    "pages": build_pages_meta(out_dir),
                }
                print(f"[OK] 저장 완료: {out_dir}")
            except Exception as e:
                print(f"[WARN] 항목 #{idx+1} ({date_label}) 실패: {e}")
                if opened_new_tab and detail_page:
                    try:
                        detail_page.close()
                    except Exception:
                        pass

        browser.close()

    sorted_issues = sorted(issues_map.values(), key=lambda x: x["date"], reverse=True)[:MAX_ARCHIVE]
    if not sorted_issues:
        raise RuntimeError("저장된 주보가 하나도 없습니다.")

    latest = sorted_issues[0]
    meta = {
        "title": latest["label"],
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "source_url": BOARD_URL,
        "pages": latest["pages"],
        "issues": sorted_issues,
    }
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"[DONE] data.json 업데이트 완료 (총 {len(sorted_issues)}주 보관)")


if __name__ == "__main__":
    main()
