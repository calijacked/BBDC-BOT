import asyncio
import yaml
import requests
import logging
from datetime import datetime
from playwright.async_api import async_playwright

logging.basicConfig(format="%(asctime)s %(message)s", level=logging.INFO)

# ─── Config ───────────────────────────────────────────────────────────────────

def load_config(path="config.yaml"):
    with open(path, "r") as f:
        return yaml.safe_load(f)

# ─── Telegram ─────────────────────────────────────────────────────────────────

def send_telegram(message, token, chat_id):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        r = requests.post(url, data={"chat_id": chat_id, "text": message, "parse_mode": "HTML"})
        if not r.ok:
            logging.error(f"Telegram error: {r.text}")
    except Exception as e:
        logging.error(f"Telegram send failed: {e}")

# ─── Main Bot ─────────────────────────────────────────────────────────────────

async def run_bot(config):
    username  = config["login"]["username"]
    password  = config["login"]["password"]
    month     = config["pref"]["month"]       # e.g. "202604"
    subject   = config["pref"]["subject"]     # e.g. "3.1"
    bot_token   = config["telegram"]["token"]
    chat_id     = config["telegram"]["chat_id"]
    tele_on     = config["telegram"]["enabled"]
    interval    = config["interval"]
    watch_dates = set(config.get("watch_dates") or [])

    month_label = datetime(int(month[:4]), int(month[4:]), 1).strftime("%B %Y")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = await context.new_page()

        # ── Login (auto-fills form, you type captcha once) ────────────────────
        async def do_login():
            logging.info("Opening BBDC login page...")
            await page.goto("https://booking.bbdc.sg/#/login",
                            wait_until="domcontentloaded", timeout=60000)

            # Handle Imperva if it appears
            if "security check" in (await page.title()).lower():
                logging.info("⚠️  Imperva — please tick 'I am human' in the browser...")
                await page.wait_for_function(
                    "() => !document.title.toLowerCase().includes('security check')",
                    timeout=120000
                )
                await page.wait_for_load_state("domcontentloaded", timeout=30000)
                await asyncio.sleep(3)

            # Wait for form and auto-fill credentials
            await page.get_by_label("Login ID").first.wait_for(timeout=15000)
            logging.info("Filling credentials automatically...")
            await page.get_by_label("Login ID").first.fill(username)
            await page.get_by_label("Password").first.fill(password)

            # Click submit, then just wait — user handles captcha in the browser themselves
            await page.get_by_role("button", name="Access to Booking System").click()
            logging.info("Credentials submitted — complete any captcha in the browser, waiting for home page...")
            await page.wait_for_url("**/home**", timeout=120000)  # 2 min for user to solve captcha
            logging.info("✅ Logged in!")

        await do_login()

        # ── Slot checker: navigates UI, reads calendar ────────────────────────
        async def check_slots():
            import calendar as cal_module
            from datetime import timedelta
            from collections import defaultdict

            now_str    = datetime.now().strftime("%H:%M:%S")
            today      = datetime.now().date()
            window_end = today + timedelta(days=13)
            urgent_end = today + timedelta(days=6)

            logging.info(f"[{now_str}] Checking Subject {subject} — window {today} → {window_end}")

            # JS: clicks every blue date button that falls within today..windowEnd,
            # waiting 1.5 s between clicks so Vue can render the slot cards.
            # Month header is a bare <span> inside <p class="title"> e.g. "APR 2026".
            # Next-month button has class "right" on the <button> element.
            CLICK_DATES_JS = """
                async (args) => {
                    const today     = new Date(args.today);     today.setHours(0,0,0,0);
                    const windowEnd = new Date(args.windowEnd); windowEnd.setHours(0,0,0,0);
                    const MONTHS = {JAN:0,FEB:1,MAR:2,APR:3,MAY:4,JUN:5,
                                    JUL:6,AUG:7,SEP:8,OCT:9,NOV:10,DEC:11};

                    const monthSpan = [...document.querySelectorAll('p.title span')]
                        .find(el => /^[A-Z]{3} \\d{4}$/.test(el.innerText.trim()));
                    if (!monthSpan) return { error: 'month header not found' };

                    const [mon, yr] = monthSpan.innerText.trim().split(' ');
                    const calYear = parseInt(yr), calMonth = MONTHS[mon];

                    const toClick = [...document.querySelectorAll('button.primary--text')]
                        .filter(b => {
                            const day = parseInt(b.innerText.trim());
                            if (isNaN(day)) return false;
                            const d = new Date(calYear, calMonth, day);
                            return d >= today && d <= windowEnd;
                        });

                    // Wait until sessionCard count grows (i.e. slots loaded), max 5s
                    async function waitForNewCards(prevCount) {
                        const deadline = Date.now() + 5000;
                        while (Date.now() < deadline) {
                            const n = document.querySelectorAll('.sessionCard').length;
                            if (n > prevCount) return n;
                            await new Promise(r => setTimeout(r, 200));
                        }
                        return document.querySelectorAll('.sessionCard').length;
                    }

                    let cardCount = document.querySelectorAll('.sessionCard').length;
                    for (const btn of toClick) {
                        btn.click();
                        cardCount = await waitForNewCards(cardCount);
                        await new Promise(r => setTimeout(r, 400)); // small buffer after cards appear
                    }
                    return { clicked: toClick.map(b => b.innerText.trim()),
                             month: monthSpan.innerText.trim() };
                }
            """

            # JS: reads all visible sessionCards after all clicks are done (deduped)
            READ_SLOTS_JS = """
                () => {
                    const results = []; const seen = new Set();
                    [...document.querySelectorAll('p.title.d-flex')].forEach(title => {
                        const dateText = title.querySelector('.left')?.textContent.trim();
                        if (!dateText || !/\\d{2} \\w+ \\d{4}/.test(dateText)) return;
                        [...title.parentElement.querySelectorAll('.sessionCard')].forEach(c => {
                            const t = c.innerText.trim();
                            const session = t.match(/SESSION\\s+(\\d+)/i)?.[1];
                            const time    = t.match(/(\\d{2}:\\d{2} - \\d{2}:\\d{2})/)?.[1];
                            const price   = t.match(/(\\$[\\d.]+)/)?.[1];
                            if (!session || !time) return;
                            const key = dateText + '|' + session + '|' + time;
                            if (seen.has(key)) return;
                            seen.add(key);
                            results.push({ date: dateText, session, time, price: price || '' });
                        });
                    });
                    return results;
                }
            """

            try:
                await page.goto("https://booking.bbdc.sg/#/booking/practical",
                                wait_until="domcontentloaded", timeout=30000)
                await page.get_by_role("button", name="Book Slot").first.wait_for(timeout=15000)

                book_btn = page.locator(f":text('Subject {subject}')").locator(
                    "xpath=ancestor::*[3]"
                ).get_by_role("button", name="Book Slot")
                if await book_btn.count() == 0:
                    book_btn = page.get_by_role("button", name="Book Slot").first
                await book_btn.click()
                logging.info(f"Clicked 'Book Slot' for Subject {subject}")

                try:
                    continue_btn = page.get_by_role("button", name="Continue")
                    await continue_btn.wait_for(timeout=6000)
                    await continue_btn.click()
                    logging.info("Dismissed active booking dialog ✓")
                except Exception:
                    pass

                logging.info("Waiting for calendar to render...")
                await asyncio.sleep(3)

                blue_count = await page.locator("button.primary--text").count()
                logging.info(f"Calendar ready — {blue_count} blue date(s) visible")

                # Click all in-window dates in the current month via JS
                result = await page.evaluate(
                    CLICK_DATES_JS,
                    {"today": str(today), "windowEnd": str(window_end)}
                )
                logging.info(f"Current month clicks: {result}")

                # If the 14-day window spills into next month, navigate and click again
                if window_end.month != today.month or window_end.year != today.year:
                    logging.info("Window crosses into next month — clicking right arrow...")
                    nav_ok = await page.evaluate("""
                        () => { const b = document.querySelector('button.right');
                                if (b) { b.click(); return true; } return false; }
                    """)
                    logging.info(f"Next-month arrow clicked: {nav_ok}")
                    await asyncio.sleep(2)
                    result2 = await page.evaluate(
                        CLICK_DATES_JS,
                        {"today": str(today), "windowEnd": str(window_end)}
                    )
                    logging.info(f"Next month clicks: {result2}")

                # Read all accumulated slots from the DOM
                all_slot_data = await page.evaluate(READ_SLOTS_JS)
                logging.info(f"Total slots read from DOM: {len(all_slot_data)}")

            except Exception as e:
                msg = f"⚠️ BBDC ({now_str}) — Error: {str(e)[:80]}"
                logging.warning(msg)
                if tele_on:
                    send_telegram(msg, bot_token, chat_id)
                return

            # ── Build Telegram message ────────────────────────────────────────────
            if not all_slot_data:
                message = (f"🔍 <b>BBDC Subject {subject}</b> — No slots in next 14 days\n"
                           f"<i>({now_str})</i>")
            else:
                by_date = defaultdict(list)
                for s in all_slot_data:
                    by_date[s["date"]].append(s)

                urgent_found = False
                lines = [f"🟢 <b>BBDC Subject {subject} — Next 14 Days</b>  <i>({now_str})</i>\n"]

                for date_str in sorted(by_date.keys(),
                                       key=lambda d: datetime.strptime(d, "%d %b %Y")):
                    slot_date = datetime.strptime(date_str, "%d %b %Y").date()
                    day_label = slot_date.strftime("%a %d %b")
                    if today <= slot_date <= urgent_end:
                        urgent_found = True
                        lines.append(f"🔥 <b>{day_label}</b>")
                    else:
                        lines.append(f"📅 <b>{day_label}</b>")
                    for s in sorted(by_date[date_str], key=lambda x: x["time"]):
                        lines.append(f"   Session {s['session']}  {s['time']}  {s['price']}")

                total = sum(len(v) for v in by_date.values())
                lines.append(f"\n<i>{total} slot(s) across {len(by_date)} date(s)</i>")

                # @mention logic: watched dates take priority, then 7-day urgency
                watched_hits = [d for d in by_date if d in watch_dates]
                if watched_hits:
                    lines.append(f"@tzjjack — 📌 watched date(s) open: {', '.join(watched_hits)}")
                elif urgent_found:
                    lines.append("There's slots in the next 7 days!")

                message = "\n".join(lines)

            logging.info(message)
            if tele_on:
                send_telegram(message, bot_token, chat_id)

        # ── Main loop ─────────────────────────────────────────────────────────
        logging.info(f"✅ Bot running — checking Subject {subject} every {interval} min. Ctrl+C to stop.")
        while True:
            try:
                await check_slots()
            except Exception as e:
                logging.error(f"Check failed: {e}")
            logging.info(f"⏱  Next check in {interval} minute(s)...")
            await asyncio.sleep(interval * 60)

if __name__ == "__main__":
    config = load_config("config.yaml")
    try:
        asyncio.run(run_bot(config))
    except KeyboardInterrupt:
        logging.info("Bot stopped.")
