"""Airbnb als Co-Gastgeber:in: die Mehrwertsteuerrechnungen der Eigentümer (ab 2.3.0).

Nur, wenn beim Airbnb-Konto „Auch Rechnungen als Co-Gastgeber holen“ an ist (``co_host = true``).
Die eigenen Rechnungen holt weiter ``airbnb.Airbnb.belege_holen``; dieser Teil läuft danach.

Weg (nachgebaut nach einem Termin mit einer Co-Gastgeberin, ohne eigenes Testkonto):

1. ``/earnings`` („Einkünfte“). Hier fragt Airbnb oft nach einem Code (Zwei-Faktor, Adresse
   ``/airlock/…``), teils zusätzlich nach einer PIN.
2. Linke Leiste „Als Co-Gastgeber:in ansehen“ → Dialog „View co-host earnings“ mit einem
   Radio-Knopf je Konto (das eigene steht mit drin) → „Einkünfte anzeigen“. Danach heißt die
   Überschrift „Einkünfte von <Name>“; die Adresse bleibt ``/earnings``, deshalb wird jeder
   Eigentümer über den Dialog gewählt.
3. „Ausgezahlt“: eine Zeile je Auszahlung (Datum, Betrag, Anzahl Buchungen, Pfeil).
4. Auszahlung → Buchung „Details“ → Betrag → Dialog „Einkünfte“ → „Mehrwertsteuerrechnung“.
   Das ist ein Link ``/invoice/<Kennung>`` wie bei den eigenen Rechnungen.
5. Jede noch nicht vorhandene Rechnung prüft und speichert ``Airbnb._einzelrechnung`` — dieselbe
   Prüfung wie bei den eigenen Rechnungen (Adresse nur Airbnb, Seite ist ein Beleg, PDF enthält
   die Rechnungsnummer), dazu Pflicht: Rechnungsnummer und Buchungscode.

Ablage je Eigentümer: ``airbnb/Co-Host/<Eigentümer>/<Jahr>/<Datum>_<Eigentümer>_<Buchung>_<Nummer>.pdf``.
Jeder Eigentümer hat ein eigenes Protokoll (siehe ``ablauf._co_host_abrufen``), damit Zählung,
erster Lauf und Versand je Eigentümer stimmen.

Fragt Airbnb nach einem Code, öffnet sich das Fenster sichtbar, Belegabruf meldet
``CODE_HINWEIS`` und wartet bis zu ``CODE_WARTEN_MINUTEN`` Minuten. Ohne Code endet der Teil als
„abgelaufen“; Geholtes bleibt, der nächste Lauf holt nur, was fehlt.

Jeder Schritt, der nicht klappt, wird als Abweichung gemeldet — nie still „fertig“.
"""

from __future__ import annotations

import contextlib
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from belegabruf import __version__, browser, pfade, pruefung
from belegabruf.quellen import airbnb as _airbnb
from belegabruf.quellen.basis import Ergebnis, SitzungAbgelaufen, Umgebung
from belegabruf.quellen.booking import MONATE as MONATSKUERZEL
from belegabruf.quellen.booking import datum_lesen as _datum_deutsch

EINKUENFTE_PFAD = "/earnings"
CO_HOST_ORDNER = "Co-Host"
CODE_WARTEN_MINUTEN = 5
#: Fenstergröße für den Co-Host-Teil: breit genug, dass Airbnb die linke Leiste unter „Einkünfte“ zeigt.
FENSTER_BREITE, FENSTER_HOEHE = 1440, 960
#: So viele Prüfungen (etwa je Sekunde) am Stück ohne Abfrage, bis der Code als erledigt gilt.
CODE_FREI_PRUEFUNGEN = 6
#: So oft darf Airbnb in einem Lauf nach einem Code fragen. Die erste Frage im unsichtbaren Fenster
#: zählt mit (dann öffnet es sich sichtbar), danach Zwei-Faktor, PIN und einmal später noch.
HOECHSTENS_BESTAETIGUNGEN = 4
#: Wartezeit auf Seitenelemente (ms). Airbnb ist manchmal langsam.
WARTEN_MS = 30000
#: Faktor für die festen Ruhepausen nach Klicks (Seite baut sich auf). Tests setzen ihn kleiner.
RUHE = 1.0
#: Höchstens so oft „Mehr anzeigen“ in der Liste „Ausgezahlt“.
HOECHSTENS_NACHLADEN = 60

CODE_HINWEIS = "Airbnb fragt nach einem Code, bitte im Fenster eingeben."
CODE_ABGELAUFEN = ("Airbnb hat für die Co-Host-Rechnungen nach einem Code gefragt, er kam nicht innerhalb von "
                   f"{CODE_WARTEN_MINUTEN} Minuten. Schon Geholtes bleibt — der nächste Lauf holt nur, was fehlt.")
ANZEIGE_ALLGEMEIN = "Co-Host"

# ── Texte auf der Seite (deutsch und englisch) ──────────────────────────────
RE_CO_HOST_LINK = re.compile(r"Als\s+Co-?Gastgeber\S*\s+an(?:sehen|zeigen)|View\s+as\s+(?:a\s+)?co-?host", re.I)
RE_DIALOG = re.compile(r"co-?host|Co-?Gastgeber", re.I)
RE_EINKUENFTE_ANZEIGEN = re.compile(r"^\s*(?:Einkünfte\s+anzeigen|View\s+earnings|Show\s+earnings)\s*$", re.I)
RE_AUSGEZAHLT = re.compile(r"^\s*(?:Ausgezahlt|Paid)\s*$", re.I)
RE_MEHR = re.compile(r"^\s*(?:Mehr\s+anzeigen|Weitere\s+anzeigen|Mehr\s+laden|Show\s+more|Load\s+more)\s*$", re.I)
RE_SCHLIESSEN = re.compile(r"^\s*(?:Schließen|Close|Nicht jetzt|Not now|Später|Later)\s*$", re.I)
#: So sagt Airbnb, dass es (noch) keine Auszahlung gibt — nur dann ist eine leere Liste in Ordnung.
RE_LEER = re.compile(r"noch keine Auszahlung|keine Auszahlungen (?:erhalten|vorhanden)|bisher nichts ausgezahlt|"
                     r"no payouts yet|haven['’]t received any payouts|you have no payouts", re.I)
#: „9 von 9 Auszahlungen“ unter „Ausgezahlt“ (so am echten Konto) — zeigt, ob die Liste vollständig ist.
RE_GESAMT = re.compile(r"(\d+)\s+(?:von|of)\s+(\d+)\s+(?:Auszahlung|payout)", re.I)
RE_DETAILS = re.compile(r"^\s*(?:Details(?:\s+anzeigen)?|View\s+details|Show\s+details)\s*$", re.I)
RE_MWST = re.compile(r"Mehrwertsteuerrechnung|MwSt\.?-?Rechnung|VAT\s+invoice", re.I)
RE_BETRAG = re.compile(r"^\s*-?(?:€\s?)?\d{1,3}(?:[.\s ]?\d{3})*(?:,\d{2})?\s?€?\s*$|^\s*-?€\s?\d[\d,.]*\s*$")
#: „Einkünfte von/für X“, „Einnahmen von/für X“, „Earnings of/for X“, „X's earnings“ (auch typografische Apostrophe).
RE_UEBERSCHRIFT = re.compile(
    r"(?:Einkünfte|Einkuenfte|Einnahmen|Earnings)\s*:?\s+(?:von|für|fuer|of|for)\s+(.+)"
    r"|(.+?)['’‘`´]s\s+(?:earnings|Einkünfte|Einnahmen)", re.I)
#: Überschrift aus dem bloßen Wort („Einkünfte“) — so zeigt sich das eigene Konto.
RE_NUR_WORT = re.compile(r"\s*(?:Einkünfte|Einkuenfte|Einnahmen|Earnings)[\s:.,;!]*", re.I)
RE_UEBERSCHRIFT_WORT = re.compile(r"Einkünfte|Einkuenfte|Einnahmen|Earnings", re.I)
RE_BUCHUNGSCODE = re.compile(r"\b(HM[A-Z0-9]{8})\b")
RE_INVOICE_LINK = re.compile(r"/invoice/([A-Za-z0-9_-]+)")
RE_ANZAHL = re.compile(r"(?<![\d.,])(\d{1,3})(?![\d.,])")
RE_DATUM_EN = re.compile(r"\b([A-Za-z]{3,})\.?\s+(\d{1,2}),?\s+(20\d{2})\b")
RE_DATUM_ZAHLEN = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b")

#: Merkmale einer Bestätigungsseite (Zwei-Faktor, PIN). Adresse ``/airlock/`` reicht allein.
BESTAETIGUNG_ADRESSEN = ("/airlock", "/account-verification", "/verify", "/two_factor", "/2fa")
BESTAETIGUNG_TEXTE = (
    # Nicht „Bestätigungscode“: So heißt bei Airbnb auch der Buchungscode (HM…) auf jeder Buchung.
    "zwei-faktor", "bestätige deine identität", "sicherheitscode", "gib den code ein",
    "pin eingeben", "gib deine pin", "two-factor", "confirm it's you", "verify your identity",
    "verification code", "enter the code", "enter your pin",
)
WINDOWS_RESERVIERT = {"con", "prn", "aux", "nul",
                      *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
RE_BETRAG_TEXT = re.compile(r"\d[,.]\d{2}\s?€|€\s?\d")


class BestaetigungNoetig(SitzungAbgelaufen):
    """Airbnb zeigt statt der Einkünfte eine Bestätigung (Code, PIN). ``adresse``: die Seite, auf der die Frage
    kam, wenn es nicht der Einkünfte-Tab war (z. B. eine Rechnung) — dort wird dann auf den Code gewartet."""

    def __init__(self, adresse: str = ""):
        super().__init__()
        self.adresse = adresse


class SchrittFehlt(Exception):
    """Ein Schritt auf der Seite klappt nicht (Knopf, Dialog oder Tabelle nicht gefunden).
    Die Meldung ist für Menschen und nennt nie Adressen oder Sitzungswerte."""


# ── Reine Hilfen (ohne Browser, getestet) ────────────────────────────────────


def menuetext(text: str) -> str:
    """Text eines Menüpunkts vergleichbar machen: Unicode vereinheitlichen, weiche Trennstriche und
    unsichtbare Zeichen weg, alle Bindestrich-Arten (z. B. geschützter Bindestrich U+2011) zu „-“,
    Leerraum zusammenfassen, Kleinschreibung."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"[\u00ad\u200b-\u200d\u2060\ufeff]", "", text)
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    return " ".join(text.split()).casefold()


#: Der Menüpunkt zur Co-Gastgeber-Ansicht, wie auch immer geschrieben: „Als Co-Gastgeber:in ansehen“,
#: „… Co-Gastgeberin …“, „Co-Gastgeber*in“, „anzeigen“, englisch „View as co-host“ oder „Co-host earnings“.
RE_CO_HOST_PUNKT = re.compile(r"\bco-? ?(?:gastgeber|host)")
#: Andere Co-Host-Punkte bei Airbnb (Co-Gastgeber finden, einladen, verwalten, Netzwerk …) — nie anklicken.
RE_CO_HOST_ANDERS = re.compile(r"\b(?:finden|find|suchen|search|hinzufügen|add|einladen|invite|werde|werden|become|"
                               r"netzwerk|network|entfernen|remove|verwalten|manage)")
#: Der gesuchte Punkt zeigt etwas an — oder steht in der linken Leiste von „Einkünfte“.
RE_CO_HOST_ANSEHEN = re.compile(r"\b(?:ansehen|anzeigen|view|einkünfte|earnings)")


def ist_co_host_punkt(text: str, in_leiste: bool = False) -> bool:
    norm = menuetext(text)
    if not RE_CO_HOST_PUNKT.search(norm) or RE_CO_HOST_ANDERS.search(norm):
        return False
    return in_leiste or bool(RE_CO_HOST_ANSEHEN.search(norm))


def _ruhe(seite, ms: int) -> None:
    """Kurz warten, bis Airbnb nach einem Klick fertig aufgebaut hat."""
    seite.wait_for_timeout(int(ms * RUHE))


def ordnername(name: str) -> str:
    """Name eines Eigentümers als Ordnername, auf Mac und Windows gültig. Buchstaben mit Akzent
    bleiben, Leerzeichen auch; verboten sind ``<>:"/\\|?*``, Steuerzeichen, Punkt oder Leerzeichen
    am Ende und reservierte Windows-Namen."""
    text = unicodedata.normalize("NFC", str(name or ""))
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', " ", text)
    text = " ".join(text.split())[:60].strip(" .")
    if not text:
        return "Eigentuemer"
    if text.split(".")[0].lower() in WINDOWS_RESERVIERT:
        text = "_" + text
    return text


def dateiteil(name: str) -> str:
    """Name eines Eigentümers für den Dateinamen: wie ``ordnername``, aber ohne Leerzeichen und
    Unterstrich (der trennt die Teile des Dateinamens)."""
    teil = re.sub(r"[^\w-]|_", "-", ordnername(name))
    return re.sub(r"-{2,}", "-", teil).strip("-") or "Eigentuemer"


def unterordner(name: str) -> str:
    return f"{CO_HOST_ORDNER}/{ordnername(name)}"


def datum_lesen(text: str) -> date | None:
    """Datum einer Auszahlung: „14. Nov. 2026“, „14.11.2026“, „Nov 14, 2026“, „2026-11-14“."""
    gefunden = _datum_deutsch(text)
    if gefunden:
        return gefunden
    m = RE_DATUM_ZAHLEN.search(text or "")
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    m = RE_DATUM_EN.search(text or "")
    if m and m.group(1)[:3].lower() in MONATSKUERZEL:
        try:
            return date(int(m.group(3)), MONATSKUERZEL[m.group(1)[:3].lower()], int(m.group(2)))
        except ValueError:
            return None
    return None


#: Überschriften, die immer eine Code-Abfrage bedeuten — auch mitten in „Ausgezahlt“ (so am echten Konto
#: gesehen: nach einer Pause fragt Airbnb dort in der Seite selbst, ohne Adresse /airlock).
BESTAETIGUNG_UEBERSCHRIFTEN = re.compile(
    r"Zwei-Faktor|bestätige deine Identität|Two-factor|Confirm it['’]s you|Verify your identity|"
    r"Gib (?:den Code|deine PIN) ein|Enter (?:the code|your PIN)", re.I)
#: Die Schritte danach (Code eingeben, PIN): Überschriften, die von einem Code oder einer PIN sprechen — nur auf
#: Seiten ohne Buchung (dort heißt der Buchungscode „Bestätigungscode“).
BESTAETIGUNG_UEBERSCHRIFTEN_SCHWACH = re.compile(r"\b(?:Code|PIN|Sicherheitscode)\b", re.I)


def bestaetigung_erkannt(url: str, text: str, ueberschriften: list[str] | tuple[str, ...] = ()) -> bool:
    """Fragt Airbnb gerade nach einem Code oder einer PIN?"""
    pfad = (url or "").lower().split("?")[0]
    if any(a in pfad for a in BESTAETIGUNG_ADRESSEN):
        return True
    if any(BESTAETIGUNG_UEBERSCHRIFTEN.search(u or "") for u in ueberschriften):
        return True
    buchung = "/reservations/" in pfad or bool(buchungscode_finden(text or ""))
    if not buchung and any(BESTAETIGUNG_UEBERSCHRIFTEN_SCHWACH.search(u or "") for u in ueberschriften):
        return True
    klein = " ".join((text or "").lower().split())
    # Nur, wenn die Seite weder Einkünfte noch eine Buchung zeigt (dort könnte „PIN“ oder „Code“ stehen).
    if re.search(r"\b(ausgezahlt|anstehend|paid|upcoming)\b", klein) or RE_BUCHUNGSCODE.search(text or ""):
        return False
    return any(t in klein for t in BESTAETIGUNG_TEXTE)


def buchungscode_finden(text: str) -> str:
    """Buchungscode (HM…) im Text. In den Auszahlungsdetails schreibt Airbnb ihn mit Leerzeichen zwischen
    den Zeichen („H M A B …“) — auch das wird erkannt."""
    m = RE_BUCHUNGSCODE.search(text or "")
    if m:
        return m.group(1)
    zusammen = re.sub(r"(?<=\b[A-Z0-9]) (?=[A-Z0-9]\b)", "", text or "")
    m = RE_BUCHUNGSCODE.search(zusammen)
    return m.group(1) if m else ""


def eindeutige_namen(namen: list[str]) -> list[tuple[str, str]]:
    """Je Platz im Auswahlfenster (Schlüssel, Name). Gleiche Namen (auch nach Bereinigung für Ordner) bekommen
    ab dem zweiten „ (2)“, „ (3)“ … — damit jedes Konto einen eigenen Ordner und ein eigenes Protokoll hat."""
    gesehen: dict[str, int] = {}
    liste = []
    for name in namen:
        schluessel = ordnername(name).casefold() if name else ""
        gesehen[schluessel] = gesehen.get(schluessel, 0) + 1
        nr = gesehen[schluessel]
        liste.append((name if nr == 1 else f"{name} ({nr})", name))
    return liste


def name_aus_ueberschrift(text: str) -> str:
    """„Einkünfte von Erika Muster“ → „Erika Muster“; ohne Namen → ""."""
    m = RE_UEBERSCHRIFT.search(" ".join((text or "").split()))
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip(" \t:,;")


def gleicher_name(a: str, b: str) -> bool:
    def norm(t: str) -> str:
        return " ".join(unicodedata.normalize("NFC", t or "").casefold().split())

    return bool(norm(a)) and norm(a) == norm(b)


@dataclass
class Auszahlung:
    """Eine Zeile unter „Ausgezahlt“ (nur Datum und Anzahl — keine Beträge im Ergebnis)."""

    nummer: int  # Position in der Liste (0 = oben)
    datum: date | None
    anzahl: int | None  # so viele Buchungen nennt die Zeile


RE_TAG_MONAT = re.compile(r"\b(\d{1,2})\.\s*([A-Za-zÄÖÜäöü]{3,})\.?")


def tag_monat(text: str) -> tuple[int, int] | None:
    """Erstes „14. Nov.“ / „3. Juli“ im Text (ohne Jahr) → (Tag, Monat)."""
    for m in RE_TAG_MONAT.finditer(text or ""):
        monat = MONATSKUERZEL.get(m.group(2)[:3].lower())
        if monat and 1 <= int(m.group(1)) <= 31:
            return int(m.group(1)), monat
    return None


def auszahlungen_lesen(texte: list[str], heute: date | None = None) -> list[Auszahlung]:
    """Liest die Zeilen unter „Ausgezahlt“. Airbnb zeigt dort das Datum ohne Jahr („14. Nov.“), neueste
    oben: Das Jahr ergibt sich aus heute und springt zurück, sobald der Monat nach unten größer wird."""
    heute = heute or date.today()
    jahr, vorher = heute.year, None
    liste: list[Auszahlung] = []
    for i, text in enumerate(texte):
        auszahlung = auszahlung_lesen(i, text)
        if auszahlung.datum is not None:
            jahr, vorher = auszahlung.datum.year, auszahlung.datum.month
        elif (tm := tag_monat(text)) is not None:
            tag, monat = tm
            if (vorher is None and monat > heute.month) or (vorher is not None and monat > vorher):
                jahr -= 1
            vorher = monat
            try:
                auszahlung.datum = date(jahr, monat, tag)
            except ValueError:
                auszahlung.datum = None
        liste.append(auszahlung)
    return liste


def auszahlung_lesen(nummer: int, text: str) -> Auszahlung:
    """Liest Datum und die Anzahl Buchungen aus dem Text einer Zeile. Die Anzahl ist die einzige
    alleinstehende kleine Zahl ohne Komma/Punkt, die nicht zum Datum gehört."""
    datum = datum_lesen(text)
    ohne_datum = text
    for muster in (RE_DATUM_EN, RE_DATUM_ZAHLEN, re.compile(r"\b\d{1,2}\.?\s*[A-Za-zÄÖÜäöü]{3,}\.?\s+20\d{2}\b")):
        ohne_datum = muster.sub(" ", ohne_datum)
    ohne_betrag = re.sub(r"[-€$]?\s?\d[\d.,\s ]*[,.]\d{2}\s?€?", " ", ohne_datum)
    zahlen = RE_ANZAHL.findall(ohne_betrag)
    return Auszahlung(nummer=nummer, datum=datum, anzahl=int(zahlen[-1]) if len(zahlen) == 1 else None)


@dataclass
class Fund:
    """Eine Buchung aus einer Auszahlung und der Link auf ihre Mehrwertsteuerrechnung."""

    buchungscode: str
    link: str = ""  # leer = kein Link gefunden (dann steht der Grund in ``grund``)
    grund: str = ""

    @property
    def kennung(self) -> str:
        m = RE_INVOICE_LINK.search(self.link)
        return m.group(1) if m else ""


@dataclass
class Stand:
    """Was je Eigentümer in diesem Lauf passiert ist (auch über einen Neustart nach dem Code hinweg)."""

    erg: Ergebnis
    position: int = 0  # Platz im Auswahlfenster
    roh: str = ""  # Name, wie er im Auswahlfenster steht (der Schlüssel kann „ (2)“ tragen)
    neu_geholt: set[str] = field(default_factory=set)
    fertig: bool = False


# ── Browser ──────────────────────────────────────────────────────────────────

_RADIOS_JS = """d => [...d.querySelectorAll('input[type=radio], [role=radio]')].map(e => {
  let name = e.getAttribute('aria-label') || '';
  if (!name && e.labels && e.labels.length) name = e.labels[0].innerText;
  if (!name && e.getAttribute('aria-labelledby')) {
    name = e.getAttribute('aria-labelledby').split(/\\s+/)
      .map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
  }
  if (!name) { const l = e.closest('label'); if (l) name = l.innerText; }
  if (!name && e.getAttribute('role') === 'radio') name = e.innerText;
  if (!name && e.parentElement) name = e.parentElement.innerText;
  const an = e.checked === true || e.getAttribute('aria-checked') === 'true';
  return [(name || '').split('\\n').map(t => t.trim()).filter(Boolean)[0] || '', an];
})"""

# Zeilen unter „Ausgezahlt“. Am echten Konto: div[role=row] mit einem Knopf „Show details. Gesendet, 14. Nov.,
# <Betrag>“, ohne Jahr. Sonst (ältere Bauart) Tabellen-/Listenzeilen mit Jahr und Betrag.
_ZEILEN_FINDEN = r"""
  const datum = /\d{1,2}\.\s*[A-Za-zÄÖÜäöü]{3,}|20\d\d/;
  let zeilen = [...document.querySelectorAll('[role=row]')]
    .filter(e => e.querySelector('button, a[href], [role=button], [role=link]'))
    .filter(e => datum.test(e.innerText || '') && /\d[,.]\d\d/.test(e.innerText || ''))
    .filter(e => !e.querySelector('[role=row]'));
  if (!zeilen.length) {
    const k = [...document.querySelectorAll('tr, li, a[href]')]
      .filter(e => /20\d\d/.test(e.innerText || '') && /\d[,.]\d\d/.test(e.innerText || ''))
      .filter(e => !e.querySelector('[role=row], tr'));
    zeilen = k.filter(e => !k.some(a => a !== e && e.contains(a)));
  }
"""
_ZEILEN_JS = "() => {" + _ZEILEN_FINDEN + r"""
  return zeilen.map(e => (e.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300));
}"""
_ZEILE_KLICKEN_JS = "n => {" + _ZEILEN_FINDEN + """
  const z = zeilen[n]; if (!z) return false;
  const ziele = [...z.querySelectorAll('a[href], button, [role=button], [role=link]')];
  (ziele[ziele.length - 1] || z).click();
  return true;
}"""


# ── Diagnose, wenn der Menüpunkt fehlt (datenschutzsicher) ───────────────────

#: Nur diese Wörter (Airbnb-Menübegriffe, deutsch und englisch) stehen im Klartext in der Diagnose-Datei.
#: Alles andere wird zu „…“ — so kommen keine Namen, Inseratstitel, Beträge oder Codes hinein.
DIAGNOSE_WOERTER = frozenset(menuetext(w) for w in [
    "Einkünfte", "Performance", "Anstehend", "Ausgezahlt", "Berichte", "Als", "Co-Gastgeber:in", "Co-Gastgeberin",
    "Co-Gastgeber*in", "Co-Gastgeber", "Co-Gastgeber_in", "Gastgeber", "Gastgeberin", "Gastgeber:in", "ansehen",
    "anzeigen", "Einstellungen", "und", "Dokumente", "Steuerdokumente", "Zurück", "Weiter", "Menü", "Schließen",
    "Hilfe", "Feedback", "geben", "exportieren", "CSV", "Alle", "Inserate", "Inserat", "Zeiträume", "Arten", "von",
    "Einkünften", "Auszahlungsmethoden", "Auszahlungen", "Auszahlung", "Heute", "Kalender", "Nachrichten", "Profil",
    "Konto", "wechseln", "Mehr", "Tipps", "Details", "Entdecke", "Möglichkeiten", "Show", "View", "as", "co-host",
    "cohost", "host", "hosting", "earnings", "Earnings", "upcoming", "paid", "reports", "settings", "and",
    "documents", "menu", "back", "next", "close", "help", "listings", "all", "messages", "calendar", "today",
    "switch", "account", "more", "details", "Navigation", "Seitenleiste", "sidebar", "In", "den", "Reisemodus",
    "wechseln", "Reisemodus", "Einblicke", "Benachrichtigungen", "Abmelden", "Startseite", "Zur", "Startseite",
    "Gastgeber-Modus", "Erlebnisse", "Unterkünfte", "Dienstleistungen", "Inbox", "Überblick", "Übersicht",
    "Dashboard", "Insights", "Auswählen", "auswählen", "choose", "co-hosts", "co-gastgeber:innen",
    "Co-Gastgeber:innen", "Gastgeber:innen", "für", "fuer", "for", "of", "Einnahmen", "’s", "‘s"
])
#: Pfadteile der Adresse, die im Klartext stehen dürfen.
DIAGNOSE_PFADTEILE = frozenset({"earnings", "paid", "upcoming", "reports", "performance", "airlock",
                                "account-verification", "hosting", "reservations", "details", "co-host",
                                "cohost", "settings", "documents", "users", "show", "dashboard", "today"})
_DIAGNOSE_JS = r"""() => {
  const sichtbar = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const auswahl = '[data-testid*=navigation], nav a, nav button, aside a, aside button, a, button, '
    + '[role=button], [role=link], [role=tab], [role=menuitem], [role=navigation], h1, h2';
  const punkte = [...new Set(document.querySelectorAll(auswahl))].filter(sichtbar).slice(0, 200).map(e => ({
    tag: e.tagName.toLowerCase(), rolle: e.getAttribute('role') || '', testid: e.getAttribute('data-testid') || '',
    offen: e.getAttribute('aria-expanded') || '', text: (e.innerText || '').slice(0, 120),
    aria: (e.getAttribute('aria-label') || '').slice(0, 120), in_dialog: !!e.closest('[role=dialog]')}));
  return {pfad: location.pathname, breite: innerWidth, hoehe: innerHeight, pixel: devicePixelRatio,
          dialoge: document.querySelectorAll('[role=dialog]').length, punkte};
}"""


def _diagnose_wort(wort: str) -> str:
    roh = wort.strip(".,;()„“\"'!?·|›»<>[]{}")
    if not roh:
        return ""
    if re.fullmatch(r"\d+", roh):
        return "<Zahl>"
    if roh in {"€", "$", "EUR"}:
        return ""
    if re.fullmatch(r"[\d.,]+\s?€?|€[\d.,]+", roh) or "€" in roh or "$" in roh:
        return "<Betrag>" if re.search(r"\d", roh) else "…"
    norm = menuetext(roh)
    if norm not in DIAGNOSE_WOERTER:
        return "…"
    besondere = sorted({f"U+{ord(z):04X}" for z in unicodedata.normalize("NFC", roh)
                        if not (z.isascii() or z in "äöüÄÖÜß")})
    return norm + (f"[{' '.join(besondere)}]" if besondere else "")


def diagnose_maskieren(text: str) -> str:
    """Text für die Diagnose: nur Wörter aus DIAGNOSE_WOERTER, Zahlen als <Zahl>, Beträge als <Betrag>, Rest „…“."""
    woerter = [_diagnose_wort(w) for w in (text or "").split()]
    return re.sub(r"(?:… ?){2,}", "… ", " ".join(w for w in woerter if w)).strip()


#: Bestandteile von data-testid, die im Klartext stehen dürfen (alles andere, und jeder Teil mit Ziffer, wird „…“).
DIAGNOSE_TESTID_TEILE = frozenset([
    "sidebar", "navigation", "nav", "row", "label", "menu", "item", "items", "link", "button", "btn", "header",
    "footer", "main", "content", "container", "wrapper", "modal", "dialog", "close", "tab", "tabs", "list", "title",
    "heading", "earnings", "paid", "upcoming", "reports", "performance", "co", "host", "cohost", "dls", "card",
    "section", "icon", "toggle", "expand", "collapse", "back", "next", "primary", "secondary", "root", "page",
    "panel", "drawer"
])


def diagnose_testid(testid: str) -> str:
    teile = re.split(r"[-_]", (testid or "").lower())[:12]
    sicher = [t if t in DIAGNOSE_TESTID_TEILE else "…" for t in teile if t]
    return re.sub(r"(?:…-){2,}", "…-", "-".join(sicher))[:80]


def _diagnose_pfad(pfad: str) -> str:
    teile = []
    for teil in (pfad or "").split("/"):
        if not teil:
            continue
        teile.append(teil if teil in DIAGNOSE_PFADTEILE else ("<Zahl>" if teil.isdigit() else "…"))
    return "/" + "/".join(teile)


def diagnose_ueberschrift(text: str, namen=()) -> str:
    """Eine gelesene Überschrift für die Diagnose: der Name des Eigentümers (auch Teile davon) wird zu „X“,
    alle anderen Wörter laufen durch ``diagnose_maskieren`` (Fremdnamen werden „…“)."""
    text = " ".join((text or "").split())
    teile = sorted({t for n in namen for t in [n, *str(n).split()] if len(t) > 1}, key=len, reverse=True)
    if teile:
        muster = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in teile) + r")(?!\w)", re.I)
        stuecke = muster.split(text)
    else:
        stuecke = [text]
    return " X ".join(diagnose_maskieren(st) for st in stuecke).strip()


def diagnose_text(daten: dict, grund: str, zeitpunkt: str = "", ueberschriften=None, namen=()) -> str:
    """Die Diagnose als Text (rein, ohne Browser — getestet)."""
    zeilen = [
        f"Belegabruf {__version__} — Diagnose Airbnb Co-Host",
        f"Grund: {grund}",
        f"Zeitpunkt: {zeitpunkt}",
        "Diese Datei enthält nur Airbnb-Menübegriffe; Namen, Beträge und Codes sind als …, <Betrag>, <Zahl> ersetzt.",
        "",
        f"Adresse (nur Pfad): {_diagnose_pfad(str(daten.get('pfad', '')))}",
        f"Fenster: {int(daten.get('breite') or 0)} x {int(daten.get('hoehe') or 0)}, "
        f"Pixelverhältnis {daten.get('pixel') or '?'}",
        f"Offene Dialoge: {int(daten.get('dialoge') or 0)}",
        "",
        "Sichtbare Navigationspunkte, Knöpfe, Links und Überschriften:",
    ]
    gesehen: set[str] = set()
    for punkt in daten.get("punkte") or []:
        testid = diagnose_testid(str(punkt.get("testid", "")))
        teile = [f"{punkt.get('tag', '?')}" + (f"[{punkt.get('rolle')}]" if punkt.get("rolle") else "")]
        if testid:
            teile.append(f"testid={testid}")
        if punkt.get("offen"):
            teile.append(f"aufgeklappt={punkt['offen']}")
        if punkt.get("in_dialog"):
            teile.append("im Dialog")
        teile.append(f"„{diagnose_maskieren(str(punkt.get('text', '')))}“")
        if punkt.get("aria"):
            teile.append(f"aria „{diagnose_maskieren(str(punkt['aria']))}“")
        zeile = "  " + " ".join(teile)
        if zeile not in gesehen:
            gesehen.add(zeile)
            zeilen.append(zeile)
    if ueberschriften is not None:
        zeilen += ["", "Gelesene Überschriften der Einkünfte-Seite (Name des Eigentümers = X):"]
        zeilen += [f"  „{diagnose_ueberschrift(t, namen)}“" for t in ueberschriften] or ["  (keine gefunden)"]
    return "\n".join(zeilen) + "\n"


def diagnose_schreiben(seite, grund: str, ueberschriften=None, namen=()):
    """Schreibt die Diagnose in den Protokollordner und gibt den Pfad zurück (None, wenn es nicht geht)."""
    from datetime import datetime

    try:
        daten = seite.evaluate(_DIAGNOSE_JS)
        jetzt = datetime.now()
        ordner = pfade.datenordner() / "protokolle" / "airbnb" / "co-host"
        ordner.mkdir(parents=True, exist_ok=True)
        datei = ordner / f"diagnose-{jetzt:%Y-%m-%d_%H%M%S}-{jetzt.microsecond:06d}.txt"
        inhalt = diagnose_text(daten, grund, jetzt.isoformat(timespec="seconds"), ueberschriften, namen)
        nummer = 1
        while True:  # mehrere Eigentümer in derselben Mikrosekunde: nie überschreiben ("x" scheitert, wenn es sie gibt)
            datei = ordner / (f"diagnose-{jetzt:%Y-%m-%d_%H%M%S}-{jetzt.microsecond:06d}"
                              + (f"-{nummer}" if nummer > 1 else "") + ".txt")
            try:
                with open(datei, "x", encoding="utf-8") as f:
                    f.write(inhalt)
                break
            except FileExistsError:
                nummer += 1
        return datei
    except Exception:  # noqa: BLE001 - die Diagnose darf den Lauf nie aufhalten
        return None


# Sucht den Menüpunkt zur Co-Gastgeber-Ansicht in allen sichtbaren Navigationspunkten, Knöpfen und Links
# (auch den Beschriftungen der linken Leiste, data-testid=sidebar-navigation-row-label, so am echten Konto),
# normalisiert wie ``menuetext``. Markiert den anklickbaren Teil mit data-belegabruf="co-host".
_CO_HOST_SUCHEN_JS = r"""() => {
  const norm = t => (t || '').normalize('NFKC').replace(/[\u00ad\u200b-\u200d\u2060\ufeff]/g, '')
    .replace(/[\u2010-\u2015\u2212]/g, '-').replace(/\s+/g, ' ').trim().toLowerCase();
  if (!location.pathname.includes('/earnings')) return false;
  const anders = new RegExp(__ANDERS__);
  const ansehen = new RegExp(__ANSEHEN__);
  const passtText = (t, leiste) => { const n = norm(t);
    return /\bco-? ?(gastgeber|host)/.test(n) && !anders.test(n) && (leiste || ansehen.test(n)); };
  const inLeiste = e => !!e.closest('[data-testid*=sidebar], aside, nav');
  const passt = (t, e) => passtText(t, inLeiste(e));
  const sichtbar = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  document.querySelectorAll('[data-belegabruf=co-host]').forEach(e => e.removeAttribute('data-belegabruf'));
  const auswahl = '[data-testid*=navigation], nav a, nav button, aside a, aside button, a, button, '
    + '[role=button], [role=link], [role=tab], [role=menuitem], [role=option]';
  const treffer = [...document.querySelectorAll(auswahl)]
    .filter(e => !e.closest('[role=dialog]') && sichtbar(e))
    .filter(e => passt(e.innerText, e) || passt(e.getAttribute('aria-label'), e))
    .filter(e => (e.innerText || '').length < 80);
  if (!treffer.length) return false;
  const innerster = treffer.find(e => !treffer.some(a => a !== e && e.contains(a))) || treffer[0];
  const ziel = innerster.closest('a, button, [role=button], [role=link], [role=tab], [role=menuitem]') || innerster;
  ziel.setAttribute('data-belegabruf', 'co-host');
  return true;
}""".replace("__ANDERS__", json.dumps(RE_CO_HOST_ANDERS.pattern)).replace(
    "__ANSEHEN__", json.dumps(RE_CO_HOST_ANSEHEN.pattern))

# Eingeklappte Navigation (schmales Fenster) aufklappen: ein Knopf „Menü“/„Navigation“ mit aria-expanded=false.
_MENUE_AUFKLAPPEN_JS = r"""() => {
  if (!location.pathname.includes('/earnings')) return false;
  const k = [...document.querySelectorAll('button, [role=button]')].find(e =>
    e.getAttribute('aria-expanded') === 'false'
    && /men(u|ü)|navigation|seitenleiste|sidebar/i.test(
      (e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')));
  if (!k) return false;
  k.click();
  return true;
}"""


class CoHostAbruf:
    """Holt für jedes Konto im Auswahlfenster (außer dem eigenen) die Mehrwertsteuerrechnungen."""

    def __init__(self, quelle: _airbnb.Airbnb, umgebung_fuer: Callable[[str], Umgebung], basis: Umgebung):
        self.quelle = quelle
        self.umgebung_fuer = umgebung_fuer
        self.basis = basis
        self.staende: dict[str, Stand] = {}
        # Platz des eigenen Kontos im Auswahlfenster: None = noch nicht gelesen, -1 = nicht vorgewählt
        self.eigene_position: int | None = None
        self.breite_suche = False  # Menüpunkt kam aus der breiten Suche (nicht aus dem genauen Text)
        self.liste_luecke = ""  # von _ausgezahlt_oeffnen: Liste leer ohne Hinweis oder nicht vollständig
        self.allgemein = Ergebnis(quelle.name, quelle.konto.name, eigentuemer=ANZEIGE_ALLGEMEIN)

    def _melden(self, text: str) -> None:
        self.basis.melden(f"Co-Host: {text}")

    # Gesamtablauf -----------------------------------------------------------
    def holen(self) -> list[Ergebnis]:
        sichtbar = self.basis.sichtbar
        bestaetigungen = 0
        while True:
            try:
                with browser.profil_oeffnen(self.quelle.profil, sichtbar=sichtbar) as kontext:
                    seite = browser.neue_seite(kontext)
                    while True:
                        try:
                            self._durchlauf(kontext, seite)
                            return self._ergebnisse()
                        except BestaetigungNoetig as frage:
                            bestaetigungen += 1
                            if bestaetigungen > HOECHSTENS_BESTAETIGUNGEN:
                                return self._abgelaufen(CODE_ABGELAUFEN)
                            if not sichtbar:
                                raise  # sichtbar neu öffnen (unten)
                            if not self._auf_code_warten(kontext, seite, frage.adresse):
                                return self._abgelaufen(CODE_ABGELAUFEN)
            except BestaetigungNoetig:
                sichtbar = True  # Fenster sichtbar neu öffnen, dort fragt Airbnb wieder
                continue
            except SitzungAbgelaufen:
                return self._abgelaufen("Die Anmeldung bei Airbnb ist abgelaufen. Bitte neu anmelden — der "
                                        "nächste Lauf holt die Co-Host-Rechnungen nach.")
            except SchrittFehlt as fehler:
                self._abweichung(self.allgemein, str(fehler))
                return self._ergebnisse()

    def _auf_code_warten(self, kontext, seite, adresse: str = "") -> bool:
        """Im sichtbaren Fenster auf den Code warten. True, wenn danach keine Bestätigung mehr offen ist."""
        with contextlib.suppress(Exception):  # nur Komfort
            seite.bring_to_front()
        def fertig(s) -> bool:
            return not _airbnb._ist_anmeldeseite(s.url) and not self._bestaetigung(s)

        # Steht die Frage in diesem Tab (/airlock oder mitten in „Ausgezahlt“), hier bleiben — ein Neuladen
        # würde sie verstecken. Sonst kam sie in einem anderen Tab (Rechnung): deren Adresse hier öffnen
        # (sonst „Einkünfte“); fragt Airbnb dann nicht mehr, ist nichts zu tun.
        if adresse and not pruefung.adresse_erlaubt(adresse, self.quelle._hosts()):
            adresse = ""  # nur Airbnb selbst öffnen
        if fertig(seite):
            with contextlib.suppress(Exception):  # die Prüfung unten entscheidet
                _airbnb._aufrufen(seite, adresse or self.quelle._adresse() + EINKUENFTE_PFAD)
                _ruhe(seite, 1500)
            if fertig(seite):
                return True

        # Die Abfrage hat mehrere Schritte (SMS wählen → „Weiter“ → Code, evtl. PIN); dazwischen ist sie kurz
        # weg (so am echten Konto gesehen). Erst wenn sie einige Prüfungen am Stück weg ist, gilt sie als erledigt.
        frei = {"am_stueck": 0}

        def stabil_fertig(s) -> bool:
            frei["am_stueck"] = frei["am_stueck"] + 1 if fertig(s) else 0
            return frei["am_stueck"] >= CODE_FREI_PRUEFUNGEN

        browser.auf_mensch_warten(kontext, seite, stabil_fertig, self.basis.melden,
                                  hoechstens_minuten=CODE_WARTEN_MINUTEN, text=CODE_HINWEIS)
        offen = [s for s in kontext.pages if not s.is_closed()]
        if not offen:
            return False
        try:
            return fertig(offen[0])
        except Exception:  # noqa: BLE001 - Fenster gerade zu
            return False

    def _durchlauf(self, kontext, seite) -> None:
        namen = self._eigentuemer_lesen(seite)
        if not namen:
            raise SchrittFehlt("Im Fenster „Als Co-Gastgeber:in ansehen“ steht kein Eigentümer außer dem "
                               "eigenen Konto.")
        for name in namen:
            stand = self.staende[name]
            if stand.fertig:
                continue
            try:
                self._eigentuemer_holen(kontext, seite, name, stand)
            except SitzungAbgelaufen:
                raise
            except SchrittFehlt as fehler:
                self._abweichung(stand.erg, str(fehler))
            except Exception as fehler:  # noqa: BLE001 - nur der Typ, nie der Text (könnte Adressen enthalten)
                self._abweichung(stand.erg, f"abgebrochen ({type(fehler).__name__}).")
            stand.fertig = True
        if not self.staende:
            raise SchrittFehlt("Im Fenster „Als Co-Gastgeber:in ansehen“ steht kein Eigentümer außer dem "
                               "eigenen Konto.")

    def _ergebnisse(self) -> list[Ergebnis]:
        liste = [s.erg for s in self.staende.values()]
        if self.allgemein.status != "ok" or self.allgemein.abweichungen or self.allgemein.hinweise or not liste:
            liste.insert(0, self.allgemein)
        return liste

    def _abgelaufen(self, hinweis: str) -> list[Ergebnis]:
        offen = [s for s in self.staende.values() if not s.fertig]
        for stand in offen:
            stand.erg.status = "abgelaufen"
        self.allgemein.status = "abgelaufen"
        self.allgemein.hinweise.append(hinweis)
        self.basis.melden(hinweis)
        return self._ergebnisse()

    @staticmethod
    def _abweichung(erg: Ergebnis, text: str) -> None:
        erg.abweichungen.append(text)
        if erg.status == "ok":
            erg.status = "unvollstaendig"

    # Seiten -----------------------------------------------------------------
    def _bestaetigung(self, seite) -> bool:
        try:
            text = seite.inner_text("body", timeout=5000)
            # nur sichtbare Überschriften (Airbnb lässt Teile der Abfrage versteckt im Seitenaufbau stehen)
            ueberschriften = seite.evaluate(
                "() => [...document.querySelectorAll('h1, h2, h3')].filter(h => h.getClientRects().length"
                " && getComputedStyle(h).visibility !== 'hidden').map(h => h.innerText)")
            codefeld = seite.locator("input[autocomplete=one-time-code]:visible").count() > 0
        except Exception:  # noqa: BLE001 - Seite lädt gerade
            text, ueberschriften, codefeld = "", [], False
        return codefeld or bestaetigung_erkannt(seite.url, text, ueberschriften)

    def _pruefen(self, seite) -> None:
        """Nach jedem Seitenwechsel: Code-Abfrage oder Anmeldeseite?"""
        if self._bestaetigung(seite):
            raise BestaetigungNoetig()
        if _airbnb._ist_anmeldeseite(seite.url):
            raise SitzungAbgelaufen()

    def _einkuenfte_oeffnen(self, seite):
        """„Einkünfte“ öffnen und den Menüpunkt „Als Co-Gastgeber:in ansehen“ finden. Robust gegen: Landen auf
        einer anderen Seite (z. B. Startseite nach dem Code), langsames Laden, Hinweis-Dialoge, eingeklappte
        Navigation und abweichende Schreibweisen. Klappt es nicht, schreibt es eine Diagnose-Datei."""
        with contextlib.suppress(Exception):  # breites Fenster: die linke Leiste klappt nicht zum Menü ein
            seite.set_viewport_size({"width": FENSTER_BREITE, "height": FENSTER_HOEHE})
        ziel = self.quelle._adresse() + EINKUENFTE_PFAD
        _airbnb._aufrufen(seite, ziel)
        _ruhe(seite, 1500)
        self._pruefen(seite)
        neu_geoeffnet = aufgeklappt = False
        gewartet = 0
        while True:
            self._werbung_schliessen(seite)
            link = self._element(seite, RE_CO_HOST_LINK)
            if self._sichtbar(link):
                self.breite_suche = False
                return link
            if seite.evaluate(_CO_HOST_SUCHEN_JS):
                self.breite_suche = True
                return seite.locator("[data-belegabruf=co-host]").first
            pfad = seite.url.split("?")[0].split("#")[0]
            if not neu_geoeffnet and EINKUENFTE_PFAD not in pfad and gewartet >= min(3000, WARTEN_MS // 2):
                neu_geoeffnet = True  # z. B. auf der Startseite gelandet: „Einkünfte“ noch einmal öffnen
                _airbnb._aufrufen(seite, ziel)
                _ruhe(seite, 1500)
                self._pruefen(seite)
                continue
            if not aufgeklappt and gewartet >= min(5000, WARTEN_MS // 2):
                aufgeklappt = bool(seite.evaluate(_MENUE_AUFKLAPPEN_JS))
                if aufgeklappt:
                    _ruhe(seite, 1000)
                    continue
            if gewartet >= WARTEN_MS:
                break
            if gewartet % 5000 == 0:
                self._pruefen(seite)
            seite.wait_for_timeout(1000)
            gewartet += 1000
        self._pruefen(seite)
        raise SchrittFehlt("„Als Co-Gastgeber:in ansehen“ unter „Einkünfte“ nicht gefunden."
                           + self._diagnose_hinweis(seite, "Menüpunkt „Als Co-Gastgeber:in ansehen“ nicht gefunden"))

    @staticmethod
    def _diagnose_hinweis(seite, grund: str, ueberschriften=None, namen=()) -> str:
        """Schreibt die Diagnose und gibt den Satz für die Zusammenfassung zurück. Der Pfad steht relativ zum
        Datenordner — ein absoluter Pfad könnte den Benutzernamen enthalten (z. B. umgeleitetes %APPDATA%)."""
        datei = diagnose_schreiben(seite, grund, ueberschriften, namen)
        if datei is None:
            return ""
        try:
            relativ = datei.relative_to(pfade.datenordner()).as_posix()
        except ValueError:
            relativ = datei.name
        return (f" Eine Beschreibung der Seite (ohne Namen, Beträge und Codes) liegt im Datenordner von Belegabruf "
                f"unter {relativ} (siehe README, „Wo was liegt“) — bitte diese Datei mitschicken, wenn du dich "
                "deswegen meldest.")

    @staticmethod
    def _werbung_schliessen(seite) -> None:
        """Airbnb legt über „Einkünfte“ manchmal einen Hinweis-Dialog („Entdecke Möglichkeiten …“), der
        jeden Klick abfängt. Solche Dialoge ohne Eingabefeld schließen („Schließen“, sonst Escape)."""
        for _ in range(3):
            dialog = seite.locator("[role=dialog][aria-modal=true], [role=dialog]").filter(
                has_not=seite.locator("input")).first
            try:
                if not dialog.is_visible(timeout=1500):
                    return
            except Exception:  # noqa: BLE001 - kein Dialog
                return
            knopf = dialog.get_by_role("button", name=RE_SCHLIESSEN).first
            try:
                knopf.click(timeout=3000)
            except Exception:  # noqa: BLE001 - kein Knopf: Escape
                seite.keyboard.press("Escape")
            _ruhe(seite, 800)

    @staticmethod
    def _element(bereich, muster: re.Pattern):
        """Erstes sichtbares Element mit diesem Text: Link, Knopf, Reiter oder einfach Text."""
        return (bereich.get_by_role("link", name=muster)
                .or_(bereich.get_by_role("button", name=muster))
                .or_(bereich.get_by_role("tab", name=muster))
                .or_(bereich.get_by_role("menuitem", name=muster))
                .or_(bereich.get_by_text(muster))).first

    def _auswahl_oeffnen(self, seite):
        self._einkuenfte_oeffnen(seite).click()
        dialog = seite.get_by_role("dialog").filter(has_text=RE_DIALOG).last
        try:
            dialog.wait_for(timeout=WARTEN_MS)
            dialog.locator("input[type=radio], [role=radio]").first.wait_for(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
            # Kam der Menüpunkt aus der breiten Suche, war es vielleicht der falsche: Diagnose für die Fehlersuche.
            hinweis = self._diagnose_hinweis(seite, "Auswahlfenster nach dem gefundenen Menüpunkt ausgeblieben") \
                if self.breite_suche else ""
            raise SchrittFehlt("Das Fenster „View co-host earnings“ hat sich nicht geöffnet oder zeigt keine "
                               "Konten." + hinweis) from None
        return dialog

    def _eigentuemer_lesen(self, seite) -> list[str]:
        """Liest die Konten im Auswahlfenster. Das eigene Konto ist beim ersten Öffnen ausgewählt
        (es werden gerade die eigenen Einkünfte gezeigt) und wird übersprungen."""
        dialog = self._auswahl_oeffnen(seite)
        konten = [(str(n).strip(), bool(an)) for n, an in dialog.evaluate(_RADIOS_JS)]
        erstes_mal = self.eigene_position is None
        if erstes_mal:
            gewaehlt = [i for i, (_, an) in enumerate(konten) if an]
            self.eigene_position = gewaehlt[0] if len(gewaehlt) == 1 else -1
            if self.eigene_position < 0:
                self.allgemein.hinweise.append(
                    "Das eigene Konto war im Auswahlfenster nicht vorgewählt. Ein Konto, dessen Einkünfte "
                    "ohne Namen in der Überschrift erscheinen, gilt als das eigene und wird übersprungen.")
        seite.keyboard.press("Escape")
        namen: list[str] = []
        for position, (schluessel, roh) in enumerate(eindeutige_namen([n for n, _ in konten])):
            if position == self.eigene_position:
                continue
            if not roh:
                self._abweichung(self.allgemein, f"Ein Konto im Auswahlfenster (Platz {position + 1}) hat keinen "
                                                 "lesbaren Namen — übersprungen.")
                continue
            namen.append(schluessel)
            if schluessel not in self.staende:
                self.staende[schluessel] = Stand(Ergebnis(self.quelle.name, self.quelle.konto.name,
                                                          eigentuemer=schluessel), position=position, roh=roh)
        if erstes_mal:
            self._melden(f"{len(namen)} Eigentümer im Auswahlfenster (das eigene Konto wird übersprungen).")
        return namen

    def _eigentuemer_waehlen(self, seite, name: str) -> bool:
        """Wählt einen Eigentümer im Auswahlfenster (nach seinem Platz, gleiche Namen sind möglich). False,
        wenn es sich als das eigene Konto zeigt."""
        stand = self.staende[name]
        dialog = self._auswahl_oeffnen(seite)
        konten = [str(n).strip() for n, _ in dialog.evaluate(_RADIOS_JS)]
        platz = stand.position
        if platz >= len(konten) or not gleicher_name(konten[platz], stand.roh):
            treffer = [i for i, n in enumerate(konten) if gleicher_name(n, stand.roh)]
            if len(treffer) != 1:
                raise SchrittFehlt("steht nicht mehr eindeutig im Auswahlfenster (Liste hat sich geändert).")
            platz = stand.position = treffer[0]
        name = stand.roh  # für die Überschrift: der Name, wie Airbnb ihn zeigt
        radio = dialog.locator("input[type=radio], [role=radio]").nth(platz)
        try:
            radio.check(timeout=10000, force=True)
        except Exception:  # noqa: BLE001 - manche Radio-Knöpfe sind versteckt: dann das Etikett
            radio.evaluate("e => (e.closest('label') || e).click()")
        knopf = dialog.get_by_role("button", name=RE_EINKUENFTE_ANZEIGEN).first
        try:
            knopf.click(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
            raise SchrittFehlt("Knopf „Einkünfte anzeigen“ im Auswahlfenster nicht gefunden.") from None
        # Die Überschrift muss den Namen nennen — sonst wären es die Einkünfte eines anderen Kontos.
        ueberschrift = seite.locator("h1, h2").filter(has_text=RE_UEBERSCHRIFT_WORT)
        try:
            ueberschrift.first.wait_for(timeout=WARTEN_MS)
            _ruhe(seite, 1500)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
        texte = ueberschrift.all_inner_texts()
        if any(gleicher_name(name_aus_ueberschrift(t), name) for t in texte):
            return True
        self._pruefen(seite)
        if (self.eigene_position == -1 and any(RE_NUR_WORT.fullmatch(t or "") for t in texte)
                and not any(name_aus_ueberschrift(t) for t in texte)):
            # eine Überschrift nur „Einkünfte“, keine mit Namen: das eigene Konto (sonst Fehler + Diagnose)
            return False
        raise SchrittFehlt("Die Einkünfte dieses Eigentümers ließen sich nicht öffnen (Überschrift nennt "
                           "den Namen nicht)."
                           + self._diagnose_hinweis(
                               seite, "Überschrift der Einkünfte nennt den gewählten Eigentümer nicht",
                               texte, (name, stand.roh)))

    def _ausgezahlt_oeffnen(self, seite, name: str) -> list[Auszahlung]:
        """„Ausgezahlt“ öffnen und die Zeilen lesen — bis vor „Belege ab“ (ältere zählen nicht)."""
        reiter = self._element(seite, RE_AUSGEZAHLT)
        try:
            reiter.click(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
            raise SchrittFehlt("„Ausgezahlt“ nicht gefunden.") from None
        _ruhe(seite, 2500)
        self._pruefen(seite)
        zeilen = self._zeilen(seite, warten=True)
        for _ in range(HOECHSTENS_NACHLADEN):
            daten = [a.datum for a in auszahlungen_lesen(zeilen)]
            aelteste = min((d for d in daten if d), default=None)
            if self.basis.ab is not None and aelteste is not None and aelteste < self.basis.ab:
                break
            mehr = seite.get_by_role("button", name=RE_MEHR).first
            try:
                if not mehr.is_visible():
                    break
                mehr.click(timeout=10000)
            except Exception:  # noqa: BLE001 - kein „Mehr anzeigen“: alles da
                break
            _ruhe(seite, 2000)
            neu = self._zeilen(seite)
            if len(neu) <= len(zeilen):
                break
            zeilen = neu
        auszahlungen = auszahlungen_lesen(zeilen)
        self.liste_luecke = ""
        aelteste = min((a.datum for a in auszahlungen if a.datum), default=None)
        zeitraum_erreicht = self.basis.ab is not None and aelteste is not None and aelteste < self.basis.ab
        try:
            text = seite.inner_text("body")
        except Exception:  # noqa: BLE001
            text = ""
        gesamt = RE_GESAMT.search(text)
        try:  # der Leer-Hinweis zählt nur im Inhaltsbereich (nicht in einem Banner oben)
            bereich = seite.locator("main, [role=main]").first.inner_text(timeout=3000)
        except Exception:  # noqa: BLE001 - kein Inhaltsbereich: dann kein Leer-Hinweis
            bereich = ""
        if not auszahlungen and not RE_LEER.search(bereich):
            self.liste_luecke = ("Unter „Ausgezahlt“ wurde keine Zeile erkannt und auch kein Hinweis „keine "
                                 "Auszahlungen“ — vielleicht hat Airbnb die Seite geändert.")
        elif gesamt and int(gesamt.group(2)) > len(auszahlungen) and not zeitraum_erreicht:
            self.liste_luecke = (f"Unter „Ausgezahlt“ nennt Airbnb {gesamt.group(2)} Auszahlungen, gelesen wurden "
                                 f"{len(auszahlungen)} — weitere ließen sich nicht laden.")
        return auszahlungen

    def _zeilen(self, seite, warten: bool = False) -> list[str]:
        ende = WARTEN_MS if warten else 0
        gewartet = 0
        while True:
            zeilen = [z for z in seite.evaluate(_ZEILEN_JS) if datum_lesen(z) or tag_monat(z)]
            if zeilen or gewartet >= ende:
                if not zeilen:
                    self._pruefen(seite)  # leer, weil Airbnb in der Seite nach dem Code fragt?
                return zeilen
            if gewartet and gewartet % 5000 == 0:
                self._pruefen(seite)
            _ruhe(seite, 1000)
            gewartet += 1000

    def _zeile_oeffnen(self, seite, name: str, auszahlung: Auszahlung) -> None:
        """Zur Liste „Ausgezahlt“ dieses Eigentümers und die Zeile öffnen (Pfeil „>“)."""
        if not self._eigentuemer_waehlen(seite, name):
            raise SchrittFehlt("ist plötzlich das eigene Konto.")
        auszahlungen = self._ausgezahlt_oeffnen(seite, name)
        if auszahlung.nummer >= len(auszahlungen):
            raise SchrittFehlt("Die Liste „Ausgezahlt“ ist kürzer geworden.")
        nummer = auszahlung.nummer
        ok = seite.evaluate(_ZEILE_KLICKEN_JS, nummer)
        if not ok:
            raise SchrittFehlt("Eine Zeile unter „Ausgezahlt“ ließ sich nicht öffnen.")
        _ruhe(seite, 2500)
        self._pruefen(seite)

    def _eigentuemer_holen(self, kontext, seite, name: str, stand: Stand) -> None:
        erg = stand.erg
        self._melden(f"{name}: Einkünfte werden geöffnet …")
        if not self._eigentuemer_waehlen(seite, name):
            # Doch das eigene Konto (es war nicht vorgewählt): kein Eintrag, kein Ordner, kein Protokoll.
            self.eigene_position = self.staende.pop(name).position
            return
        umgebung = self.umgebung_fuer(name)
        auszahlungen = self._ausgezahlt_oeffnen(seite, name)
        im_zeitraum = [a for a in auszahlungen if not umgebung.zu_alt(a.datum)]
        zu_alt = len(auszahlungen) - len(im_zeitraum)
        self._melden(f"{name}: {len(im_zeitraum)} Auszahlung(en)"
                     + (f" ab {umgebung.ab:%d.%m.%Y}" if umgebung.ab else "") + ".")
        if zu_alt:
            erg.hinweise.append(f"{zu_alt} Auszahlung(en) vor dem Zeitraum nicht angesehen.")
        if self.liste_luecke:
            self._abweichung(erg, self.liste_luecke)
        elif not auszahlungen:
            erg.hinweise.append("Unter „Ausgezahlt“ steht keine Auszahlung.")
        funde: dict[str, Fund] = {}
        for auszahlung in im_zeitraum:
            browser.pause()
            try:
                neue = self._auszahlung_lesen(kontext, seite, name, auszahlung)
            except SitzungAbgelaufen:
                raise
            except SchrittFehlt as fehler:
                self._abweichung(erg, f"Auszahlung {self._datum(auszahlung)}: {fehler}")
                continue
            except Exception as fehler:  # noqa: BLE001
                self._abweichung(erg, f"Auszahlung {self._datum(auszahlung)}: abgebrochen ({type(fehler).__name__}).")
                continue
            if auszahlung.anzahl is not None and auszahlung.anzahl != len(neue):
                self._abweichung(erg, f"Auszahlung {self._datum(auszahlung)}: {auszahlung.anzahl} Buchung(en) "
                                      f"genannt, {len(neue)} gefunden.")
            for fund in neue:
                schluessel = fund.buchungscode or fund.kennung or f"ohne-{len(funde)}"
                if schluessel not in funde or (fund.link and not funde[schluessel].link):
                    funde[schluessel] = fund
        self._rechnungen(kontext, name, list(funde.values()), umgebung, stand)

    @staticmethod
    def _datum(auszahlung: Auszahlung) -> str:
        return f"vom {auszahlung.datum:%d.%m.%Y}" if auszahlung.datum else f"Nr. {auszahlung.nummer + 1}"

    def _auszahlung_lesen(self, kontext, seite, name: str, auszahlung: Auszahlung) -> list[Fund]:
        """Öffnet eine Auszahlung und je Buchung „Details“ → Betrag → „Mehrwertsteuerrechnung“."""
        self._zeile_oeffnen(seite, name, auszahlung)
        funde = self._buchungen_per_link(kontext, seite)
        if funde is not None:
            return funde
        details = seite.get_by_role("link", name=RE_DETAILS).or_(seite.get_by_role("button", name=RE_DETAILS))
        try:
            details.first.wait_for(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
            raise SchrittFehlt("keine Buchung mit „Details“ gefunden.") from None
        anzahl = details.count()
        funde: list[Fund] = []
        for nr in range(anzahl):
            if nr:  # zurück zur Auszahlung (die Adresse trägt den Eigentümer nicht: notfalls neu wählen)
                self._zurueck_zur_auszahlung(seite, name, auszahlung, anzahl)
                details = seite.get_by_role("link", name=RE_DETAILS).or_(seite.get_by_role("button", name=RE_DETAILS))
            funde.append(self._buchung_lesen(kontext, seite, details.nth(nr)))
        return funde

    def _buchungen_per_link(self, kontext, seite) -> list[Fund] | None:
        """Am echten Konto zeigt die geöffnete Auszahlung je Buchung einen Link „Details“ auf
        ``/hosting/reservations/details/<Buchungscode>`` (neuer Tab). Diese Adressen werden der Reihe nach
        in einem eigenen Tab geöffnet — der Einkünfte-Tab bleibt, wie er ist. None, wenn es keine gibt."""
        links = seite.locator("a[href*='/reservations/details/']")
        try:
            links.first.wait_for(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001 - dann der Weg über die Knöpfe „Details“
            self._pruefen(seite)
            return None
        adressen: list[str] = []
        for href in links.evaluate_all("l => l.map(e => e.href)"):
            if href and href not in adressen:
                adressen.append(href)
        funde: list[Fund] = []
        for href in adressen:
            pruefung.adresse_pruefen(href, self.quelle._hosts())  # nur zu Airbnb selbst
            browser.pause()
            funde.append(self._buchung_lesen_adresse(kontext, href))
        return funde

    @contextlib.contextmanager
    def _code_frage_mit_adresse(self, tab, adresse: str):
        """Für eine Seite in einem eigenen Tab: Fragt Airbnb dort nach dem Code, wird mit der Adresse gemeldet,
        damit im sichtbaren Tab genau dort gewartet wird (sonst wäre „Einkünfte“ frei und es gäbe weder Hinweis
        noch Warten). Hält ``_einzelrechnung`` o. Ä. die Code-Seite für eine Anmeldeseite, zählt sie trotzdem."""
        try:
            yield
        except BestaetigungNoetig as frage:
            raise BestaetigungNoetig(frage.adresse or adresse) from None
        except SitzungAbgelaufen:
            if self._bestaetigung(tab):
                raise BestaetigungNoetig(adresse) from None
            raise

    def _buchung_lesen_adresse(self, kontext, href: str) -> Fund:
        tab = kontext.new_page()
        try:
            with self._code_frage_mit_adresse(tab, href):
                _airbnb._aufrufen(tab, href)
                _ruhe(tab, 2500)
                self._pruefen(tab)
                fund = Fund(buchungscode=buchungscode_finden(href) or buchungscode_finden(tab.inner_text("body")))
                fund.link, fund.grund = self._mwst_link(kontext, tab)
                return fund
        finally:
            with contextlib.suppress(Exception):  # Tab schon zu
                tab.close()

    def _zurueck_zur_auszahlung(self, seite, name: str, auszahlung: Auszahlung, anzahl: int) -> None:
        details = seite.get_by_role("link", name=RE_DETAILS).or_(seite.get_by_role("button", name=RE_DETAILS))
        for _ in range(3):
            try:
                if details.count() == anzahl:
                    return
                seite.go_back(wait_until="domcontentloaded", timeout=WARTEN_MS)
                _ruhe(seite, 2000)
            except Exception:  # noqa: BLE001 - dann neu wählen
                break
        self._pruefen(seite)
        if details.count() != anzahl:
            self._zeile_oeffnen(seite, name, auszahlung)
            details.first.wait_for(timeout=WARTEN_MS)

    def _buchung_lesen(self, kontext, seite, details) -> Fund:
        """„Details“ (Bestätigung) → auf den Betrag klicken → Dialog „Einkünfte“ → Link der Rechnung."""
        ziel = self._klicken(kontext, seite, details)
        # Im selben Tab braucht es keine Adresse: dort steht die Frage dann ohnehin.
        adresse = ziel.url if ziel is not seite else ""
        try:
            with contextlib.ExitStack() as stapel:
                if adresse:
                    stapel.enter_context(self._code_frage_mit_adresse(ziel, adresse))
                ziel.wait_for_load_state("domcontentloaded", timeout=WARTEN_MS)
                _ruhe(ziel, 2500)
                self._pruefen(ziel)
                fund = Fund(buchungscode=buchungscode_finden(ziel.inner_text("body")))
                fund.link, fund.grund = self._mwst_link(kontext, ziel)
                return fund
        finally:
            if ziel is not seite:
                with contextlib.suppress(Exception):  # Tab schon zu
                    ziel.close()

    def _mwst_link(self, kontext, seite) -> tuple[str, str]:
        """Klickt auf den Betrag und liest den Link „Mehrwertsteuerrechnung“. (link, grund)"""
        mwst = self._element(seite, RE_MWST)
        if not self._sichtbar(mwst):
            betrag = (seite.get_by_role("button", name=RE_BETRAG)
                      .or_(seite.get_by_role("link", name=RE_BETRAG))
                      .or_(seite.locator("button, a, [role=button]").filter(has_text=RE_BETRAG_TEXT)))
            try:
                betrag.first.click(timeout=WARTEN_MS)
            except Exception:  # noqa: BLE001
                self._pruefen(seite)
                return "", "Betrag in den Buchungsdetails nicht gefunden"
            dialog = seite.get_by_role("dialog").last
            try:
                dialog.wait_for(timeout=WARTEN_MS)
            except Exception:  # noqa: BLE001
                self._pruefen(seite)
                return "", "Fenster „Einkünfte“ öffnete sich nicht"
            mwst = self._element(dialog, RE_MWST)
        try:
            mwst.wait_for(timeout=WARTEN_MS)
        except Exception:  # noqa: BLE001
            self._pruefen(seite)
            return "", "Knopf „Mehrwertsteuerrechnung“ nicht gefunden"
        href = mwst.evaluate("e => (e.closest('a[href]') || {}).href || ''") or ""
        if RE_INVOICE_LINK.search(href):
            return href, ""
        # Ein Knopf ohne Link: klicken und die Adresse des neuen Tabs (oder dieses Tabs) nehmen.
        tab = self._klicken(kontext, seite, mwst, neuer_tab_moeglich=True)
        try:
            tab.wait_for_load_state("commit", timeout=WARTEN_MS)
            _ruhe(tab, 1500)
            href = tab.url
        finally:
            if tab is not seite:
                with contextlib.suppress(Exception):  # Tab schon zu
                    tab.close()
        if RE_INVOICE_LINK.search(href):
            return href, ""
        return "", "Link der Mehrwertsteuerrechnung nicht erkannt"

    @staticmethod
    def _klicken(kontext, seite, element, neuer_tab_moeglich: bool = False):
        """Klickt ein Element. Öffnet es einen neuen Tab (Link mit target=_blank, oder bei Knöpfen
        ohne Link möglich), wird dieser zurückgegeben, sonst ``seite``. Ohne Anzeichen für einen neuen
        Tab wird nicht darauf gewartet (sonst kostete jede Buchung Sekunden)."""
        neuer_tab = neuer_tab_moeglich or element.evaluate(
            "e => ((e.closest('a') || {}).target || '') === '_blank'")
        if not neuer_tab:
            element.click(timeout=WARTEN_MS)
            return seite
        try:
            with kontext.expect_page(timeout=8000) as neu:
                element.click(timeout=WARTEN_MS)
            return neu.value
        except Exception:  # noqa: BLE001 - doch kein neuer Tab: es ging im selben Tab weiter
            return seite

    @staticmethod
    def _sichtbar(element) -> bool:
        try:
            return element.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _rechnungen(self, kontext, name: str, funde: list[Fund], umgebung: Umgebung, stand: Stand) -> None:
        """Holt die noch fehlenden Rechnungen in einem eigenen Tab (der Einkünfte-Tab behält den
        gewählten Eigentümer) und zählt nach."""
        erg = stand.erg
        for fund in funde:
            if not fund.link:
                self._abweichung(erg, f"Buchung {fund.buchungscode or '(ohne Code)'}: keine Mehrwertsteuerrechnung "
                                      f"({fund.grund}).")
        mit_link = [f for f in funde if f.link]
        offen = [f for f in mit_link if not umgebung.bekannt(f"rechnung:{f.kennung}")]
        if offen:
            self._melden(f"{name}: {len(offen)} neue Rechnung(en) werden geholt …")
        zu_alt: set[str] = set()
        tab = kontext.new_page()
        try:
            for fund in offen:
                browser.pause()
                zeile = _airbnb.Zeile(kennung=fund.kennung, url=fund.link, buchungscode=fund.buchungscode)
                vorher = erg.neu
                try:
                    grund = self.quelle._einzelrechnung(tab, zeile, umgebung, erg, eigentuemer=name)
                except BestaetigungNoetig:
                    raise
                except SitzungAbgelaufen:
                    # _einzelrechnung hält auch /account-verification und Code-Seiten für eine Anmeldeseite.
                    if self._bestaetigung(tab):
                        raise BestaetigungNoetig(fund.link) from None
                    raise
                except pruefung.FremdeAdresse as fehler:
                    grund = str(fehler)
                except Exception as fehler:  # noqa: BLE001 - eine Rechnung darf scheitern
                    grund = _airbnb._kurz(fehler)
                if grund and grund != _airbnb.ZU_ALT and self._bestaetigung(tab):
                    raise BestaetigungNoetig(fund.link)  # Code-Frage statt Rechnung: warten, dann weiter
                if grund == _airbnb.ZU_ALT:
                    zu_alt.add(fund.kennung)
                elif grund:
                    self._abweichung(erg, f"Rechnung zur Buchung {fund.buchungscode or fund.kennung}: nicht "
                                          f"gespeichert ({grund}).")
                elif erg.neu > vorher:
                    stand.neu_geholt.add(fund.kennung)
        finally:
            with contextlib.suppress(Exception):  # Tab schon zu
                tab.close()
        erg.uebersprungen = len(zu_alt)
        gezaehlt = [f for f in funde if f.kennung not in zu_alt]
        erg.erwartet = len(gezaehlt)
        erg.vorhanden = sum(1 for f in gezaehlt if f.link and umgebung.bekannt(f"rechnung:{f.kennung}"))
        erg.schon_da = sum(1 for f in gezaehlt if f.link and f.kennung not in stand.neu_geholt
                           and umgebung.bekannt(f"rechnung:{f.kennung}"))
