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
    """Rossz e-mail vagy jelszó: ezt neked kell javítani."""


class SiteUnavailable(Exception):
    """A WebInfo épp nem elérhető (karbantartás, szerverhiba): nincs teendő."""


class PageChanged(Exception):
    """A WebInfo felülete megváltozott: a kódot kell igazítani."""


def _escape(text, title=False):
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if title:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def notify(level, title, message):
    """Üzenet a naplóba, a GitHub futás összefoglalójába és az értesítő e-mailbe.

    level: "notice" (siker), "warning" (nincs teendő) vagy "error" (teendő van).
    """
    print(f"{title}: {message}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level} title={_escape(title, True)}::{_escape(message)}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        icon = {"notice": "✅", "warning": "⚠️", "error": "❌"}[level]
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(f"## {icon} {title}\n\n{message}\n")


def finish(level, title, message):
    notify(level, title, message)
    sys.exit(1 if level == "error" else 0)


def describe_page(page, response):
    """Rövid leírás a betöltött oldalról, hogy a naplóból látszódjon, mit kaptunk."""
    status = response.status if response else "?"
    try:
        title = page.title()
    except Exception:
        title = "?"
    return f"HTTP {status}, cím: {page.url}, oldalcím: \"{title}\""


def open_page(page, url, what):
    try:
        response = page.goto(url, wait_until="domcontentloaded")
    except Exception as e:
        raise SiteUnavailable(f"A(z) {what} nem töltődött be: {str(e).splitlines()[0]}")
    if response and (response.status >= 500 or response.status == 429):
        raise SiteUnavailable(f"A szerver hibát adott vissza a(z) {what} betöltésekor ({describe_page(page, response)})")
    return response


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
            response = open_page(page, LOGIN_URL, "bejelentkező oldal")
            # Az űrlap elején egy rejtett csrf mező van, ezért név szerint keressük a mezőket
            email_field = page.locator("#emailcim")
            password_field = page.locator("#password")
            try:
                email_field.wait_for(state="visible", timeout=30000)
            except Exception:
                try:
                    body = page.locator("body").inner_text(timeout=5000)[:200].replace("\n", " ")
                except Exception:
                    body = ""
                details = f"{describe_page(page, response)}, szöveg: \"{body}\""
                if "karbantart" in body.lower() or "maintenance" in body.lower():
                    raise SiteUnavailable(f"A WebInfo karbantartás alatt van ({details})")
                raise PageChanged(f"Nem található a bejelentkező űrlap ({details})")

            email_field.fill(EMAIL)
            password_field.fill(PASSWORD)

            try:
                with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                    page.locator('input[type="submit"]').first.click()
            except Exception as e:
                raise SiteUnavailable(f"Bejelentkezés után nem válaszolt a szerver: {str(e).splitlines()[0]}")

            if page.locator("#password").count() > 0:
                raise LoginError("A WebInfo nem fogadta el az e-mail címet vagy a jelszót.")

            print("📅 Webinfo megnyitása...")
            response = open_page(page, SCHEDULE_URL, "beosztás oldal")
            try:
                page.wait_for_selector(TABLE_SELECTOR, timeout=30000)
            except Exception:
                raise PageChanged(f"Nem található a beosztás táblázat ({describe_page(page, response)})")

            return page.content()
        finally:
            browser.close()


def run_sync():
    print("BeoSync futtatása...")

    if not EMAIL or not PASSWORD:
        finish("error", "Hiányzó bejelentkezési adatok",
               "A MY_EMAIL vagy MY_PASSWORD titok nincs beállítva. "
               "Teendő: GitHubon a repó Settings → Secrets and variables → Actions oldalán add meg őket.")

    html_content = None
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            html_content = download_schedule()
            break
        except LoginError as e:
            # Rossz jelszónál nem próbálkozunk újra, nehogy zárolják a fiókot
            finish("error", "Sikertelen bejelentkezés",
                   f"{e} Teendő: ellenőrizd, hogy be tudsz-e lépni a WebInfóba, és ha jelszót cseréltél, "
                   "frissítsd a MY_PASSWORD titkot a repó Settings → Secrets and variables → Actions oldalán.")
        except Exception as e:
            last_error = e
            print(f"Hiba a letöltéskor ({attempt}/{MAX_ATTEMPTS}. próbálkozás): {e}")
            if attempt < MAX_ATTEMPTS:
                wait = RETRY_DELAY_SECONDS * attempt
                print(f"Újrapróbálkozás {wait} mp múlva...")
                time.sleep(wait)

    if html_content is None:
        if isinstance(last_error, SiteUnavailable):
            finish("warning", "A WebInfo most nem elérhető",
                   f"Valószínűleg karbantartás vagy átmeneti szerverhiba. Nincs teendő: a naptár nem változott, "
                   f"a következő futás pótolja. Részletek: {last_error}")
        if isinstance(last_error, PageChanged):
            finish("error", "Megváltozott a WebInfo felülete",
                   f"A szkript nem ismeri fel az oldalt, a kódot igazítani kell. A naptár nem változott. "
                   f"Részletek: {last_error}")
        finish("error", "Ismeretlen hiba",
               f"Váratlan hiba történt, érdemes megnézni a futás naplóját. A naptár nem változott. "
               f"Részletek: {last_error}")

    soup = BeautifulSoup(html_content, "html.parser")
    table = soup.select_one(TABLE_SELECTOR)

    if not table:
        finish("error", "Megváltozott a WebInfo felülete",
               "Nem található a beosztás táblázat. A naptár nem változott.")

    calendar = Calendar()
    rows = table.find_all("tr")

    current_date_str = None
    added_events = 0
    day_rows = 0

    for row in rows:
        cols = row.find_all(["td", "th"])
        col_texts = [c.get_text(strip=True) for c in cols]

        if not col_texts or "Datum" in col_texts[0] or "Dátum" in col_texts[0]:
            continue

        first_col = col_texts[0]
        date_match = re.search(r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\.", first_col)

        if date_match:
            day_rows += 1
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
        if day_rows > 0:
            finish("warning", "Nincs műszak a beosztásban",
                   f"A WebInfo havi beosztásában {day_rows} nap szerepel, de mind pihenőnap. "
                   "Ha ez így helyes, nincs teendő. A naptár nem változott.")
        finish("error", "Megváltozott a WebInfo felülete",
               "A beosztás táblázatából egyetlen nap sem olvasható ki, a kódot igazítani kell. "
               "A naptár nem változott.")

    with open(OUTPUT_FILENAME, "w", encoding="utf-8") as f:
        f.writelines(calendar.serialize_iter())

    notify("notice", "Naptár frissítve", f"{added_events} műszak mentve a(z) {OUTPUT_FILENAME} fájlba.")


if __name__ == "__main__":
    run_sync()
