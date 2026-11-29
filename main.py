import os
import re
import sys
import time
import warnings
from datetime import datetime
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

from bs4 import BeautifulSoup
from ics import Calendar, Event
from playwright.sync_api import sync_playwright

EMAIL = os.environ.get("MY_EMAIL")
PASSWORD = os.environ.get("MY_PASSWORD")

BASE_URL = "https://webinfo.melodepo.hu"
LOGIN_URL = f"{BASE_URL}/"
SCHEDULE_URL = f"{BASE_URL}/beosztasom"

# A nyári/téli időszámítást a zóna automatikusan kezeli
TIMEZONE = ZoneInfo("Europe/Budapest")
OUTPUT_FILENAME = "beosztasom.ics"
# A havi beosztás táblázata (az oldal tetején van egy másik, "topinfo" táblázat is)
TABLE_SELECTOR = "table.havibeo"
# Ha a WebInfo épp lassú vagy elérhetetlen, ennyiszer próbálkozunk
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 60


class LoginError(Exception):
    pass


def describe_page(page, response):
    """Rövid leírás a betöltött oldalról, hogy a naplóból látszódjon, mit kaptunk."""
    status = response.status if response else "?"
    try:
        title = page.title()
    except Exception:
        title = "?"
    return f"HTTP {status}, cím: {page.url}, oldalcím: \"{title}\""


def download_schedule():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
            )
            page = context.new_page()
            page.set_default_timeout(30000)

            print("Bejelentkezés...")
            response = page.goto(LOGIN_URL, wait_until="domcontentloaded")
            # Az űrlap elején egy rejtett csrf mező van, ezért név szerint keressük a mezőket
            email_field = page.locator("#emailcim")
            password_field = page.locator("#password")
            try:
                email_field.wait_for(state="visible", timeout=30000)
            except Exception:
                body = page.locator("body").inner_text(timeout=5000)[:200].replace("\n", " ")
                raise RuntimeError(f"Nem jelent meg a bejelentkező űrlap ({describe_page(page, response)}, szöveg: \"{body}\")")

            email_field.fill(EMAIL)
            password_field.fill(PASSWORD)

            with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                page.locator('input[type="submit"]').first.click()

            if page.locator("#password").count() > 0:
                raise LoginError("Sikertelen bejelentkezés (rossz e-mail/jelszó?)")

            print("📅 Webinfo megnyitása...")
            response = page.goto(SCHEDULE_URL, wait_until="domcontentloaded")
            try:
                page.wait_for_selector(TABLE_SELECTOR, timeout=30000)
            except Exception:
                raise RuntimeError(f"Nem található a beosztás táblázat ({describe_page(page, response)})")

            return page.content()
        finally:
            browser.close()


def run_sync():
    print("BeoSync futtatása...")

    if not EMAIL or not PASSWORD:
        print("Hiba: Nem találhatók a bejelentkezési adatok a környezeti változókban.")
        sys.exit(1)

    html_content = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            html_content = download_schedule()
            break
        except LoginError as e:
            # Rossz jelszónál nem próbálkozunk újra, nehogy zárolják a fiókot
            print(f"Hiba: {e}")
            sys.exit(1)
        except Exception as e:
            print(f"Hiba a letöltéskor ({attempt}/{MAX_ATTEMPTS}. próbálkozás): {e}")
            if attempt < MAX_ATTEMPTS:
                wait = RETRY_DELAY_SECONDS * attempt
                print(f"Újrapróbálkozás {wait} mp múlva...")
                time.sleep(wait)

    if html_content is None:
        print("Hiba: a WebInfo oldal többszöri próbálkozásra sem volt elérhető.")
        sys.exit(1)

    soup = BeautifulSoup(html_content, "html.parser")
    table = soup.select_one(TABLE_SELECTOR)

    if not table:
        print("Hiba: Nem található táblázat.")
        sys.exit(1)

    calendar = Calendar()
    rows = table.find_all("tr")

    current_date_str = None
    added_events = 0

    for row in rows:
        cols = row.find_all(["td", "th"])
        col_texts = [c.get_text(strip=True) for c in cols]

        if not col_texts or "Datum" in col_texts[0] or "Dátum" in col_texts[0]:
            continue

        first_col = col_texts[0]
        date_match = re.search(r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\.", first_col)

        if date_match:
            current_date_str = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
            group_text = col_texts[1] if len(col_texts) > 1 else ""
            shift_text = col_texts[2] if len(col_texts) > 2 else ""
        else:
            group_text = col_texts[0] if len(col_texts) > 0 else ""
            shift_text = col_texts[1] if len(col_texts) > 1 else ""

        if "Pihenőnap" in shift_text or not shift_text or shift_text == "-":
            continue

        time_matches = re.findall(r"(\d{1,2}:\d{2})(?::\d{2})?\s*-\s*(\d{1,2}:\d{2})(?::\d{2})?", shift_text)

        for match in time_matches:
            start_time = match[0].zfill(5)
            end_time = match[1].zfill(5)

            if current_date_str:
                start_dt = datetime.strptime(f"{current_date_str} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)
                end_dt = datetime.strptime(f"{current_date_str} {end_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)

                try:
                    event = Event()
                    event.name = f"Műszak: {group_text}" if group_text and group_text != "-" else "Beosztás"
                    event.begin = start_dt
                    event.end = end_dt
                    calendar.events.add(event)

                    added_events += 1
                except Exception:
                    continue

    if added_events == 0:
        # Ne írjuk felül a meglévő naptárat üres eredménnyel
        print("Hiba: egyetlen műszak sem olvasható ki, a naptárfájl nem változik.")
        sys.exit(1)

    with open(OUTPUT_FILENAME, "w", encoding="utf-8") as f:
        f.writelines(calendar.serialize_iter())

    print(f"Mentve: {OUTPUT_FILENAME} ({added_events} műszak)")


if __name__ == "__main__":
    run_sync()
