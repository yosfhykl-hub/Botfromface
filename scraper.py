import os, re, json, hashlib
import requests
from playwright.sync_api import sync_playwright

PAGE_URL = os.environ["FB_PAGE_URL"]
BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
CHAT_ID = os.environ["TG_CHAT_ID"]
RAW_COOKIES = os.environ.get("FB_COOKIES", "").strip()
COOKIES = json.loads(RAW_COOKIES) if RAW_COOKIES else []
STATE_FILE = "state.json"
MAX_SEND_PER_RUN = 3

LINK_RE = re.compile(r"(/posts/|/permalink|story_fbid|/photos/|/videos/|/reel/)")

SEE_MORE = re.compile(r"^\W*(See more|عرض المزيد)\W*$")
JUNK = re.compile(
    r"^(All reactions:?|جميع التفاعلات:?|Like|Comment|Share|Send|Reply|"
    r"View more comments|عرض المزيد من التعليقات|أعجبني|تعليق|مشاركة|إرسال|رد|"
    r"·|[\d.,KM]+|\d+[hdwmy]|\d+ (Replies|Reply|comments?|shares?)|"
    r"\d+ (ردود|رد|تعليقات?))$",
    re.I,
)


def get_text(art):
    # افتح كل "عرض المزيد" (في المنشور وفي الكومنتات)
    for _ in range(5):
        try:
            btn = art.locator('div[role="button"]').filter(has_text=SEE_MORE).first
            btn.click(timeout=1200)
            art.page.wait_for_timeout(500)
        except Exception:
            break

    text = art.inner_text(timeout=3000)
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l and not JUNK.match(l)]
    return "\n".join(lines).strip()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(ids):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_ids": ids[-50:]}, f)


def fix_cookies(cookies):
    same = {"no_restriction": "None", "lax": "Lax", "strict": "Strict",
            "none": "None", "unspecified": "Lax"}
    out = []
    for c in cookies:
        c = dict(c)
        c["sameSite"] = same.get(str(c.get("sameSite", "lax")).lower(), "Lax")
        for k in ("hostOnly", "session", "storeId", "id"):
            c.pop(k, None)
        if "expirationDate" in c:
            c["expires"] = c.pop("expirationDate")
        out.append(c)
    return out


def scrape():
    posts = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 1800},
            locale="en-US",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        )
        if COOKIES:
            ctx.add_cookies(fix_cookies(COOKIES))
        page = ctx.new_page()
        page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        # close login popup if it shows up
        try:
            page.keyboard.press("Escape")
            page.locator('div[aria-label="Close"], div[aria-label="إغلاق"]').first.click(timeout=3000)
        except Exception:
            pass
        page.wait_for_timeout(2000)
        page.mouse.wheel(0, 1500)
        page.wait_for_timeout(3000)

        for art in page.locator('div[role="article"]').all()[:6]:
            label = art.get_attribute("aria-label") or ""
            if label.startswith(("Comment", "Reply", "تعليق", "رد")):
                continue  # الكومنت جزء من المنشور مش منشور لوحده
            try:
                text = get_text(art)
            except Exception:
                continue
            if len(text) < 15:
                continue

            link = None
            for a in art.locator("a[href]").all():
                href = a.get_attribute("href") or ""
                if LINK_RE.search(href):
                    link = href.split("&__cft__")[0].split("?__cft__")[0]
                    if link.startswith("/"):
                        link = "https://www.facebook.com" + link
                    break

            m = re.search(r"(?:/posts/|story_fbid=|/videos/|/reel/|/photos/[^/]+/)(\w+)", link or "")
            pid = m.group(1) if m else hashlib.md5(text[:200].encode()).hexdigest()

            img = None
            for im in art.locator("img").all():
                src = im.get_attribute("src") or ""
                try:
                    w = im.evaluate("e => e.naturalWidth")
                except Exception:
                    w = 0
                if "scontent" in src and w and w > 250:
                    img = src
                    break

            posts.append({"id": pid, "text": text[:6000], "link": link, "img": img})
        print("Page title:", page.title(), "| articles found:", page.locator('div[role="article"]').count())
        if not posts:
            body = page.inner_text("body")[:600].replace("\n", " | ")
            print("DEBUG page text:", body)
            print("DEBUG url:", page.url)
        browser.close()
    return posts


def send(post):
    full = post["text"]
    if post["link"]:
        full += "\n\n" + post["link"]
    api = f"https://api.telegram.org/bot{BOT_TOKEN}"

    if post["img"]:
        if len(full) <= 1024:
            # النص يتساع في الكابشن
            r = requests.post(f"{api}/sendPhoto",
                              data={"chat_id": CHAT_ID, "photo": post["img"], "caption": full})
            if r.ok:
                return
        else:
            # النص طويل: الصورة لوحدها والنص في رسالة
            requests.post(f"{api}/sendPhoto",
                          data={"chat_id": CHAT_ID, "photo": post["img"]})

    # تيليجرام حد الرسالة 4096 حرف، فنقسم لو أطول
    for i in range(0, len(full), 4000):
        requests.post(f"{api}/sendMessage",
                      data={"chat_id": CHAT_ID, "text": full[i:i + 4000]})


def main():
    posts = scrape()
    state = load_state()
    if not posts:
        print("No posts found (page empty, or Facebook blocked the view)")
        if state is None:
            save_state([])  # so the first future post gets sent
        return
    ids_now = [p["id"] for p in posts]

    if state is None:
        print("First run: saving current posts without sending.")
        save_state(list(reversed(ids_now)))
        return

    seen = set(state["last_ids"])
    new = [p for p in posts if p["id"] not in seen]
    for p in list(reversed(new))[:MAX_SEND_PER_RUN]:
        send(p)
        state["last_ids"].append(p["id"])
    save_state(state["last_ids"])
    print(f"Sent {min(len(new), MAX_SEND_PER_RUN)} new post(s).")


if __name__ == "__main__":
    main()
