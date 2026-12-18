"""Airbnb als Co-Gastgeber:in — mit nachgebautem Einkünfte-Bereich, nie gegen das echte Airbnb.

Alle Namen, Buchungscodes, Rechnungsnummern und Kennungen sind erfunden.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from belegabruf import ablauf, browser, einstellungen, pfade
from belegabruf.einstellungen import Konto
from belegabruf.quellen import airbnb, airbnb_co_host
from belegabruf.quellen.basis import Beleg, Ergebnis, Quelle, Umgebung
from belegabruf.ziele import mail
from belegabruf.ziele.basis import Sendung

EIGENES = "Max Mustermann"  # das eigene Konto im Auswahlfenster (erfunden)
ERIKA = "Erika Musterfrau"
JUERGEN = "Jürgen Beispiel"
ADRESSE = "https://www.airbnb.de"


@pytest.fixture(autouse=True)
def datenordner(tmp_path, monkeypatch):
    monkeypatch.setenv("BELEGABRUF_DATEN", str(tmp_path / "daten"))
    monkeypatch.setattr(ablauf.zustand, "lauf_merken", lambda *a: None)
    yield tmp_path / "daten"
    assert str(pfade.datenordner()).startswith(str(tmp_path)), "Test lief gegen den echten Datenordner"


# ── Reine Hilfen ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name, ordner, teil", [
    ("Erika Musterfrau", "Erika Musterfrau", "Erika-Musterfrau"),
    ("Jürgen  Beispiel", "Jürgen Beispiel", "Jürgen-Beispiel"),
    ("Jürgen", "Jürgen", "Jürgen"),  # macOS liefert manchmal zerlegte Umlaute
    ('A/B:C*D?"E"<F>|G\\H', "A B C D E F G H", "A-B-C-D-E-F-G-H"),
    ("Anna_Lena O'Neil.", "Anna_Lena O'Neil", "Anna-Lena-O-Neil"),
    ("CON", "_CON", "CON"),
    ("  ...  ", "Eigentuemer", "Eigentuemer"),
    ("Zeile\nUmbruch", "Zeile Umbruch", "Zeile-Umbruch"),
])
def test_namen_fuer_dateisysteme(name, ordner, teil):
    assert airbnb_co_host.ordnername(name) == ordner
    assert airbnb_co_host.dateiteil(name) == teil
    assert airbnb_co_host.unterordner(name) == f"Co-Host/{ordner}"


def test_dateiname_ohne_eigentuemer_wie_bisher():
    assert airbnb.dateiname("2026-10-05", "HMTEST0001", "MWST-2026-DE-0001") == (
        "2026-10-05_HMTEST0001_MWST-2026-DE-0001.pdf")
    assert airbnb.dateiname("2026-10-05", "HMTEST0001", "MWST-2026-DE-0001", eigentuemer=JUERGEN) == (
        "2026-10-05_Jürgen-Beispiel_HMTEST0001_MWST-2026-DE-0001.pdf")


@pytest.mark.parametrize("text, erwartet", [
    ("14. Nov. 2026", date(2026, 11, 14)),
    ("Gesendet 3. März 2026 120,00 €", date(2026, 3, 3)),
    ("14.11.2026", date(2026, 11, 14)),
    ("Sent Nov 14, 2026 €120.00", date(2026, 11, 14)),
    ("2026-11-14", date(2026, 11, 14)),
    ("ohne Datum", None),
])
def test_datum_lesen(text, erwartet):
    assert airbnb_co_host.datum_lesen(text) == erwartet


@pytest.mark.parametrize("text, datum, anzahl", [
    ("Gesendet 14. Nov. 2026 250,00 € 250,00 € 2 >", date(2026, 11, 14), 2),
    ("Gesendet 1. Okt. 2026 1.234,56 € 1.234,56 € 11", date(2026, 10, 1), 11),
    ("Sent Nov 14, 2026 €250.00 €250.00 3", date(2026, 11, 14), 3),
    ("Gesendet 14.11.2026 250,00 €", date(2026, 11, 14), None),
])
def test_auszahlung_lesen(text, datum, anzahl):
    a = airbnb_co_host.auszahlung_lesen(4, text)
    assert (a.nummer, a.datum, a.anzahl) == (4, datum, anzahl)


@pytest.mark.parametrize("url, text, erwartet", [
    (f"{ADRESSE}/airlock/123456", "", True),
    (f"{ADRESSE}/earnings", "Zwei-Faktor-Authentifizierung Bitte bestätige deine Identität", True),
    (f"{ADRESSE}/earnings", "Gib deine PIN ein", True),
    (f"{ADRESSE}/earnings", "Einkünfte Performance Anstehend Ausgezahlt Berichte", False),
    (f"{ADRESSE}/earnings", "Ausgezahlt … Auszahlungs-PIN ändern", False),
    (f"{ADRESSE}/hosting/reservations/details/x", "Bestätigungscode HMTEST0001 Gib den Code ein", False),
])
def test_bestaetigung_erkannt(url, text, erwartet):
    assert airbnb_co_host.bestaetigung_erkannt(url, text) is erwartet


@pytest.mark.parametrize("text", [
    "Einkünfte für Erika Musterfrau", "Einkünfte von Erika Musterfrau", "Einnahmen von Erika Musterfrau",
    "Einnahmen für Erika Musterfrau", "Earnings of Erika Musterfrau", "Earnings for Erika Musterfrau",
    "Erika Musterfrau's earnings", "Erika Musterfrau\u2019s earnings", "Erika Musterfrau\u2018s earnings",
    "Einkünfte:  für  Erika   Musterfrau", "EINKÜNFTE FÜR Erika Musterfrau",
])
def test_name_aus_ueberschrift_formen(text):
    assert airbnb_co_host.gleicher_name(airbnb_co_host.name_aus_ueberschrift(text), ERIKA)


@pytest.mark.parametrize("text", ["Einkünfte", "Einkünfte – Erika Musterfrau", "Earnings", ""])
def test_name_aus_ueberschrift_ohne_erkennbaren_namen(text):
    assert airbnb_co_host.name_aus_ueberschrift(text) == ""


def test_fremder_name_in_ueberschrift_wird_abgelehnt():
    name = airbnb_co_host.name_aus_ueberschrift("Einkünfte für Anna Fremdkonto")
    assert not airbnb_co_host.gleicher_name(name, ERIKA)


def test_diagnose_ueberschrift_maskiert_namen():
    text = airbnb_co_host.diagnose_ueberschrift("Einkünfte für Erika Musterfrau", (ERIKA,))
    assert text == "einkünfte für X" and "Erika" not in text
    fremd = airbnb_co_host.diagnose_ueberschrift("Einkünfte für Anna Fremdkonto", (ERIKA,))
    assert "Anna" not in fremd and "Fremdkonto" not in fremd


def test_name_aus_ueberschrift():
    assert airbnb_co_host.name_aus_ueberschrift("Einkünfte von Erika Musterfrau") == ERIKA
    assert airbnb_co_host.name_aus_ueberschrift("Erika Musterfrau's earnings") == ERIKA
    assert airbnb_co_host.name_aus_ueberschrift("Earnings for Erika Musterfrau") == ERIKA
    assert airbnb_co_host.name_aus_ueberschrift("Einkünfte") == ""
    assert airbnb_co_host.gleicher_name("erika  MUSTERFRAU", ERIKA)
    assert not airbnb_co_host.gleicher_name("", "")


@pytest.mark.parametrize("wert, an", [(None, False), (False, False), (True, True), ("ja", True), ("nein", False)])
def test_einstellung_standard_aus(wert, an):
    optionen = {} if wert is None else {"co_host": wert}
    assert airbnb.co_host_an(Konto("airbnb", "a", optionen=optionen)) is an


def test_einstellung_ueberlebt_speichern(tmp_path):
    einst = einstellungen.Einstellungen(belegordner=tmp_path, konten=[
        Konto("airbnb", "geschaeft", optionen={"co_host": True}), Konto("airbnb", "privat")])
    text = einstellungen.als_text(einst)
    assert text.count("co_host = true") == 1
    neu = einstellungen.aus_text(text)
    assert [airbnb.co_host_an(k) for k in neu.konten] == [True, False]


# ── Mail-Betreff ─────────────────────────────────────────────────────────────


def _sendung(zusatz=""):
    return Sendung(quelle="airbnb", schluessel="rechnung:inv1", rechnungsnummer="MWST-2026-DE-0001",
                   rechnungsdatum=date(2026, 10, 5), gutschrift=False, dateiname="x.pdf", inhalt=b"%PDF",
                   zusatz=zusatz)


def test_betreff_nennt_eigentuemer():
    ohne = mail.nachricht("ich@example.com", "b@example.com", _sendung())
    assert ohne["Subject"] == "Beleg Airbnb MWST-2026-DE-0001 vom 05.10.2026"  # wie bisher
    mit = mail.nachricht("ich@example.com", "b@example.com", _sendung(JUERGEN + "\r\nBcc: x@example.com"))
    assert mit["Subject"] == "Beleg Airbnb MWST-2026-DE-0001 vom 05.10.2026 – Eigentümer Jürgen Beispiel Bcc: x@example.com"
    assert mit["Bcc"] is None


# ── Ablauf mit Attrappe: Ordner, Protokoll je Eigentümer, Versand, zweiter Lauf ──


class _MailZiel:
    def __init__(self):
        self.name = "mail:belege@example.com"
        self.anzeigename = "Mail an belege@example.com"
        self.gesendet: list[Sendung] = []

    def senden(self, sendung, vor_senden):
        vor_senden()
        self.gesendet.append(sendung)

    def schliessen(self):
        pass


class _Attrappe(Quelle):
    """Eigene Rechnung a1; Co-Host: je Eigentümer Rechnungen, wie sie die echte Quelle abliefert."""

    name = "airbnb"
    anzeigename = "Airbnb"
    co_host_aufrufe = 0
    rechnungen = {ERIKA: [("e1", "2026-10-05")], JUERGEN: [("j1", "2026-11-02"), ("j2", "2025-06-01")]}

    def sitzung_pruefen(self):
        return True

    def anmelden_lassen(self, melden):
        return True

    def belege_holen(self, umgebung):
        erg = Ergebnis(self.name, self.konto.name)
        if umgebung.bekannt("rechnung:a1"):
            erg.schon_da += 1
        else:
            umgebung.abliefern(Beleg(quelle="airbnb", konto=self.konto.name, art="rechnung", schluessel="rechnung:a1",
                                     dateiname="2026-10-01_HMTEST0000_EIGEN-2026-DE-0001.pdf", inhalt=b"%PDF a1",
                                     jahr=2026, rechnungsdatum=date(2026, 10, 1), rechnungsnummer="EIGEN-2026-DE-0001"))
            erg.neu += 1
        return erg

    def co_host_holen(self, umgebung_fuer, basis):
        _Attrappe.co_host_aufrufe += 1
        ergebnisse = []
        for name, liste in self.rechnungen.items():
            umgebung = umgebung_fuer(name)
            erg = Ergebnis(self.name, self.konto.name, eigentuemer=name, erwartet=0, vorhanden=0)
            for kennung, datum in liste:
                tag = date.fromisoformat(datum)
                if umgebung.zu_alt(tag):
                    erg.uebersprungen += 1
                    continue
                erg.erwartet += 1
                if umgebung.bekannt(f"rechnung:{kennung}"):
                    erg.schon_da += 1
                else:
                    umgebung.abliefern(Beleg(
                        quelle="airbnb", konto=self.konto.name, art="rechnung", schluessel=f"rechnung:{kennung}",
                        dateiname=airbnb.dateiname(datum, "HMTEST0001", f"MWST-2026-DE-{kennung}", eigentuemer=name),
                        inhalt=f"%PDF {kennung}".encode(), jahr=tag.year, rechnungsdatum=tag,
                        rechnungsnummer=f"MWST-2026-DE-{kennung}", unterordner=airbnb_co_host.unterordner(name)))
                    erg.neu += 1
                erg.vorhanden += 1
            ergebnisse.append(erg)
        return ergebnisse


def _lauf(tmp_path, monkeypatch, co_host: bool, erstversand="auch", belege_ab="01.01.2026"):
    ziel = _MailZiel()
    monkeypatch.setattr(ablauf, "quelle_fuer", lambda konto: _Attrappe(konto, Path("/gibt-es-nicht")))
    monkeypatch.setattr(ablauf, "lieferziele_erstellen", lambda einst: [ziel])
    optionen = {"co_host": True} if co_host else {}
    konto = Konto(quelle="airbnb", name="standard", titel="", belege_ab=belege_ab, optionen=optionen)
    einst = einstellungen.Einstellungen(
        belegordner=tmp_path / "B", konten=[konto], ziele=["ordner", "mail"],
        mail=einstellungen.MailEinstellung(server="smtp.example.com", benutzer="ich@example.com",
                                           absender="ich@example.com", empfaenger=["belege@example.com"],
                                           erstversand=erstversand))
    ergebnisse = ablauf.alle_abrufen(einst, [konto], lambda k: True, lambda k: lambda t: None)
    return ergebnisse, ziel


def test_einstellung_aus_wie_bisher(tmp_path, monkeypatch):
    _Attrappe.co_host_aufrufe = 0
    (erg,), ziel = _lauf(tmp_path, monkeypatch, co_host=False)
    assert _Attrappe.co_host_aufrufe == 0 and erg.co_host == []
    assert [s.rechnungsnummer for s in ziel.gesendet] == ["EIGEN-2026-DE-0001"]
    assert not (tmp_path / "B" / "airbnb" / "Co-Host").exists()
    assert not (pfade.datenordner() / "protokolle" / "airbnb" / "co-host").exists()
    text = ablauf.zusammenfassung([erg], tmp_path)
    assert "Co-Host" not in text and json.dumps(erg.als_dict(), ensure_ascii=False)
    assert ablauf.exit_code([erg]) == 0


def test_einstellung_an_ordner_je_eigentuemer_und_zweiter_lauf(tmp_path, monkeypatch):
    (erg,), ziel = _lauf(tmp_path, monkeypatch, co_host=True)
    assert len(ergebnisse := ablauf.mit_co_host([erg])) == 3  # Konto + zwei Eigentümer
    erika, juergen = erg.co_host
    assert (erika.neu, juergen.neu, juergen.uebersprungen) == (1, 1, 1)
    assert erika.anzeige == "Airbnb · Co-Host Erika Musterfrau"
    b = tmp_path / "B" / "airbnb"
    assert (b / "Co-Host" / ERIKA / "2026" / "2026-10-05_Erika-Musterfrau_HMTEST0001_MWST-2026-DE-e1.pdf").exists()
    assert (b / "Co-Host" / JUERGEN / "2026" / "2026-11-02_Jürgen-Beispiel_HMTEST0001_MWST-2026-DE-j1.pdf").exists()
    assert sorted(p.name for p in (b / "Co-Host").iterdir()) == [ERIKA, JUERGEN]  # kein eigenes Konto
    assert (b / "2026" / "2026-10-01_HMTEST0000_EIGEN-2026-DE-0001.pdf").exists()  # eigene wie bisher
    # Protokoll je Eigentümer, außerhalb der Übernahme verwaister Konten
    protokolle = pfade.datenordner() / "protokolle" / "airbnb"
    assert sorted(p.name for p in protokolle.glob("*.csv")) == ["standard.csv"]
    dateien = sorted(p.name for p in (protokolle / "co-host" / "standard").glob("*.csv"))
    assert [d.rsplit("-", 1)[0] for d in dateien] == ["erika-musterfrau", "juergen-beispiel"]
    # Versand: Name im Betreff
    betreffe = sorted(mail.nachricht("i@example.com", "b@example.com", s)["Subject"] for s in ziel.gesendet)
    assert betreffe == ["Beleg Airbnb EIGEN-2026-DE-0001 vom 01.10.2026",
                        "Beleg Airbnb MWST-2026-DE-e1 vom 05.10.2026 – Eigentümer Erika Musterfrau",
                        "Beleg Airbnb MWST-2026-DE-j1 vom 02.11.2026 – Eigentümer Jürgen Beispiel"]
    text = ablauf.zusammenfassung([erg], tmp_path)
    assert "Airbnb · Co-Host Erika Musterfrau: fertig" in text
    assert "Kontrolle: in den Auszahlungen 1 Buchung(en) gefunden, davon Rechnung geholt: 1 — ✓ passt" in text
    assert json.loads(json.dumps(erg.als_dict(), ensure_ascii=False))["co_host"][0]["eigentuemer"] == ERIKA
    assert ablauf.exit_code([erg]) == 0 and all(e.status == "ok" for e in ergebnisse)

    # zweiter Lauf direkt danach: nichts Neues, nichts doppelt verschickt
    (erg2,), ziel2 = _lauf(tmp_path, monkeypatch, co_host=True)
    assert [e.neu for e in ablauf.mit_co_host([erg2])] == [0, 0, 0]
    assert ziel2.gesendet == []
    assert "0 neu, 1 schon vorhanden" in ablauf.zusammenfassung([erg2], tmp_path)


def test_erster_lauf_je_eigentuemer_nur_ablegen(tmp_path, monkeypatch):
    """Wie bei einem neuen Konto: Beim ersten Co-Host-Lauf eines Eigentümers wird bei
    erstversand = "nicht" nur abgelegt; was danach neu kommt, geht raus."""
    (erg,), ziel = _lauf(tmp_path, monkeypatch, co_host=True, erstversand="nicht")
    assert [e.erstlauf_abgelegt for e in erg.co_host] == [1, 1]
    assert all(s.zusatz == "" for s in ziel.gesendet)  # nur ggf. eigene, keine Co-Host-Rechnung
    monkeypatch.setitem(_Attrappe.rechnungen, ERIKA, [("e1", "2026-10-05"), ("e2", "2026-11-20")])
    (erg2,), ziel2 = _lauf(tmp_path, monkeypatch, co_host=True, erstversand="nicht")
    assert [(s.rechnungsnummer, s.zusatz) for s in ziel2.gesendet] == [("MWST-2026-DE-e2", ERIKA)]


def test_co_host_status_zaehlt_im_exit_code(tmp_path):
    erg = Ergebnis("airbnb", "standard", co_host=[Ergebnis("airbnb", "standard", status="abgelaufen",
                                                           eigentuemer="Co-Host", anzeige="Airbnb · Co-Host",
                                                           hinweise=[airbnb_co_host.CODE_ABGELAUFEN])])
    assert ablauf.exit_code([erg]) == 2
    text = ablauf.zusammenfassung([erg], tmp_path)
    assert "Airbnb · Co-Host: Anmeldung mittendrin abgelaufen" in text and "fertig" not in text.split("Co-Host")[1]


def test_co_host_absturz_wird_gemeldet(tmp_path, monkeypatch):
    class Kaputt(_Attrappe):
        def co_host_holen(self, umgebung_fuer, basis):
            raise ValueError("geheime Adresse https://www.airbnb.de/x?ses=geheim")

    monkeypatch.setattr(ablauf, "quelle_fuer", lambda konto: Kaputt(konto, Path("/x")))
    konto = Konto(quelle="airbnb", name="standard", titel="", optionen={"co_host": True})
    einst = einstellungen.Einstellungen(belegordner=tmp_path / "B", konten=[konto])
    erg = ablauf.abrufen(einst, konto, lambda t: None)
    (teil,) = erg.co_host
    assert teil.status == "fehler" and "ValueError" in teil.fehler and "geheim" not in teil.fehler
    assert ablauf.exit_code([erg]) == 1


def test_anmeldung_abgelaufen_kein_co_host(tmp_path, monkeypatch):
    class Abgelaufen(_Attrappe):
        def belege_holen(self, umgebung):
            return Ergebnis(self.name, self.konto.name, status="abgelaufen")

    _Attrappe.co_host_aufrufe = 0
    monkeypatch.setattr(ablauf, "quelle_fuer", lambda konto: Abgelaufen(konto, Path("/x")))
    konto = Konto(quelle="airbnb", name="standard", titel="", optionen={"co_host": True})
    erg = ablauf.abrufen(einstellungen.Einstellungen(belegordner=tmp_path / "B", konten=[konto]), konto,
                         lambda t: None)
    assert _Attrappe.co_host_aufrufe == 0 and erg.co_host == [] and any("Co-Host" in h for h in erg.hinweise)


# ── Mit Browser: nachgebauter Einkünfte-Bereich ──────────────────────────────

AUSZAHLUNGEN = {
    # Eigentümer → Liste (Kennung, Datum, Anzahl laut Zeile, Buchungen)
    ERIKA: [("P-E1", "14. Nov. 2026", 2, ["HMTESTE001", "HMTESTE002"]),
            ("P-E2", "3. Okt. 2026", 1, ["HMTESTE003"]),
            ("P-E0", "2. Feb. 2025", 1, ["HMTESTE000"])],  # vor „Belege ab“, kommt erst nach „Mehr anzeigen“
    JUERGEN: [("P-J1", "20. Nov. 2026", 1, ["HMTESTJ001"])],
    EIGENES: [("P-X1", "21. Nov. 2026", 1, ["HMTESTX001"])],
}
BUCHUNGEN = [code for liste in AUSZAHLUNGEN.values() for *_, codes in liste for code in codes]
BUCHUNG_ZU_RECHNUNG = {code: f"inv{i:04d}" for i, code in enumerate(BUCHUNGEN, 1)}  # E001 → inv0001 usw.
RECHNUNGSDATUM = {"HMTESTE003": "2025-12-30", "HMTESTE000": "2025-02-01"}  # Rechnung älter als „Belege ab“, Auszahlung aber nicht


def _einkuenfte_html(echt: bool = False, werbung: bool = False, code_in_der_seite: bool = False,
                     konten: list[str] | None = None, leer: str = "", mehr_text: str = "Mehr anzeigen",
                     gesamt: bool = False, co_host_text: str | None = "Als Co-Gastgeber:in ansehen",
                     eingeklappt: bool = False, falscher_punkt: bool = False, punkt_tot: bool = False,
                     kopf_form: str = "Einkünfte von {}", keine_vorwahl: bool = False,
                     kopf_eigen: str = "Einkünfte") -> str:
    """``echt``: Bauart wie am echten Konto gesehen — div[role=row] mit Knopf „Show details. …“, Datum ohne
    Jahr. ``werbung``: Hinweis-Dialog über allem. ``code_in_der_seite``: „Ausgezahlt“ zeigt die Code-Abfrage.
    ``konten``: Namen im Auswahlfenster (Platz 0 = eigenes Konto). ``leer``: „ohne_hinweis“ / „mit_hinweis“ =
    „Ausgezahlt“ ohne Zeilen. ``mehr_text``: Beschriftung des Nachlade-Knopfs. ``gesamt``: „x von y Auszahlungen“.
    ``co_host_text``: Beschriftung des Menüpunkts (None = fehlt; sonst wie die echte linke Leiste gebaut).
    ``eingeklappt``: Leiste erst nach Klick auf „Menü“ sichtbar. ``kopf_form``: Überschrift eines Eigentümers
    ({} = sein Name); ``kopf_eigen``: die des eigenen Kontos, mehrere Überschriften mit „|“ getrennt."""
    falsch = ('<a href="/co-hosting/find">Co-Gastgeber:in finden</a><a href="/co-hosting/network">'
              'Co-Host-Netzwerk</a>') if falscher_punkt else ""
    if co_host_text is None:
        punkt = ""
    elif co_host_text == "Als Co-Gastgeber:in ansehen":
        punkt = '<button id="cohost">Als Co-Gastgeber:in ansehen</button>'
    else:  # wie am echten Konto: div[role=button] mit Beschriftung in einem eigenen div
        punkt = ('<div role="button" tabindex="0" id="cohost"><div data-testid="sidebar-navigation-row-label">'
                 f'<span>{co_host_text}</span></div></div>')
    leiste = ('<button aria-label="Menü" aria-expanded="false" id="menue">☰</button>' if eingeklappt else "") + (
        '<nav id="leiste"' + (' style="display:none"' if eingeklappt else "") + '><a href="#">Performance</a>'
        '<a href="#">Anstehend</a><button id="ausgezahlt">Ausgezahlt</button><a href="#">Berichte</a>'
        + punkt + falsch + '<a href="#">Einstellungen und Dokumente</a><a href="#">Erika Musterfrau Profil 1.234,56 €</a></nav>')
    schalter = json.dumps({"tot": punkt_tot, "echt": echt, "werbung": werbung, "code": code_in_der_seite, "leer": leer,
                           "mehr": mehr_text, "gesamt": gesamt, "kopf": kopf_form, "keine": keine_vorwahl, "eigen": kopf_eigen})
    daten = json.dumps({n: [[k, d, a] for k, d, a, _ in zeilen] for n, zeilen in AUSZAHLUNGEN.items()})
    return """<html><body>
<div id="banner"></div>""" + leiste + """
<h1 id="kopf">Einkünfte</h1><main id="inhalt"></main>
<script>
const KONTEN = """ + json.dumps(konten or [EIGENES, ERIKA, JUERGEN]) + """, DATEN = """ + daten + """, S = """ + schalter + r""";
if (S.werbung) {
  const w = document.createElement("div");
  w.setAttribute("role", "dialog"); w.setAttribute("aria-modal", "true");
  w.innerHTML = "<h2>Entdecke Möglichkeiten</h2><button>Tipps anzeigen</button><button aria-label='Schließen'>×</button>";
  w.style = "position:fixed;inset:0;background:white;z-index:9";
  document.body.append(w);
  w.querySelector("[aria-label=Schließen]").onclick = () => w.remove();
}
const platz = () => +(sessionStorage.getItem("platz") || 0);
function kopf() {
  const teile = (platz() === 0 ? S.eigen : S.kopf.replace("{}", KONTEN[platz()])).split("|");
  document.querySelectorAll(".kopf-extra").forEach(e => e.remove());
  document.getElementById("kopf").textContent = teile[0];
  teile.slice(1).forEach(t => { const h = document.createElement("h2"); h.className = "kopf-extra"; h.textContent = t;
    document.getElementById("kopf").after(h); });
}
kopf();
let alle = false;
function liste() {
  const inhalt = document.getElementById("inhalt");
  if (S.code) {
    inhalt.innerHTML = "<h2>Zwei-Faktor-Authentifizierung</h2><h2>Bitte bestätige deine Identität</h2>"
      + "<button>Weiter</button>";
    return;
  }
  if (S.leer === "banner") {  // Banner oben spricht von „noch keine Auszahlung“, die Liste selbst ist unbekannt
    document.getElementById("banner").textContent = "Tipp: Du hast noch keine Auszahlungsmethode für Euro? "
      + "Du hast noch keine Auszahlung in USD erhalten.";
    inhalt.innerHTML = "<div role=table><div>neue Bauart, nicht erkannt</div></div>";
    return;
  }
  if (S.leer) {
    inhalt.innerHTML = S.leer === "mit_hinweis" ? "<p>Du hast noch keine Auszahlungen erhalten.</p>" : "<div role=table></div>";
    return;
  }
  const alleZeilen = DATEN[KONTEN[platz()]] || [];
  const zeilen = alleZeilen.filter((z, i) => alle || i < 2);
  const mehrKnopf = alle ? "" : "<button id='mehr'>" + S.mehr + "</button>";
  const summe = S.gesamt ? "<p>" + zeilen.length + " von " + alleZeilen.length + " Auszahlungen</p>" : "";
  if (S.echt) {
    let html = summe + "<div role=table>";
    for (const [k, d] of zeilen) {
      const kurz = d.replace(/ 20\d\d$/, "");
      html += "<div role=row tabindex=0><div>" + kurz + " Gesendet · Überweisung bis zum 20. Dez.</div><div>250,00 €"
        + "</div><div><button aria-label='Show details. Gesendet, " + kurz + ", 250,00 €' "
        + "data-ziel='" + k + "'></button></div></div>";
    }
    inhalt.innerHTML = html + "</div>" + mehrKnopf;
    document.querySelectorAll("[data-ziel]").forEach(b => b.onclick = () => location.href = "/earnings/payouts/" + b.dataset.ziel);
  } else {
    let html = summe + "<table><tr><th>Status</th><th>Datum</th><th>Betrag</th><th>Ausgezahlt</th><th></th><th></th></tr>";
    for (const [k, d, a] of zeilen) html += "<tr><td>Gesendet</td><td>" + d + "</td><td>250,00 €</td><td>250,00 €</td><td>"
      + a + "</td><td><a href='/earnings/payouts/" + k + "' aria-label='Auszahlung öffnen'>&gt;</a></td></tr>";
    inhalt.innerHTML = html + "</table>" + mehrKnopf;
  }
  const mehr = document.getElementById("mehr");
  if (mehr) mehr.onclick = () => { alle = true; liste(); };
}
document.getElementById("ausgezahlt").onclick = liste;
const menue = document.getElementById("menue");
if (menue) menue.onclick = () => { document.getElementById("leiste").style.display = ""; menue.setAttribute("aria-expanded", "true"); };
(S.tot ? {} : document.getElementById("cohost") || {}).onclick = () => {
  const d = document.createElement("div");
  d.setAttribute("role", "dialog"); d.setAttribute("aria-label", "View co-host earnings");
  let html = "<h2>View co-host earnings</h2><p>Choose a co-host to see their paid and upcoming earnings and "
    + "download reports.</p>";
  KONTEN.forEach((n, i) => html += "<label><img alt=''><span>" + n + "</span><input type=radio name=k value=" + i
    + (i === platz() && !S.keine ? " checked" : "") + "></label>");
  d.innerHTML = html + "<button id='anzeigen'>Einkünfte anzeigen</button>";
  document.body.append(d);
  d.querySelector("#anzeigen").onclick = () => {
    const w = d.querySelector("input:checked");
    sessionStorage.setItem("platz", w.value); d.remove(); kopf();
    document.getElementById("inhalt").innerHTML = "";
  };
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") d.remove(); }, { once: true });
};
</script></body></html>"""


def _auszahlung_html(kennung: str) -> str:
    for liste in AUSZAHLUNGEN.values():
        for k, _, _, codes in liste:
            if k == kennung:
                eintraege = "".join(f"<li>Buchung {c} <a href='/hosting/reservations/details/{c}'>Details</a></li>"
                                    for c in codes)
                return f"<html><body><h1>Auszahlung</h1><ul>{eintraege}</ul></body></html>"
    return "<html><body>404</body></html>"


def _buchung_html(code: str, echt: bool = False) -> str:
    angabe = f"Bestätigung {' '.join(code)}" if echt else f"Bestätigungscode {code}"  # echt: mit Leerzeichen
    return f"""<html><body><h1>Buchung</h1><p>{angabe}</p>
<p>Einkünfte gesamt</p><button id="betrag">125,00 €</button>
<div role="dialog" aria-label="Einkünfte" hidden><h2>Einkünfte</h2><button>Einkünfte anzeigen</button>
<a href="/invoice/{BUCHUNG_ZU_RECHNUNG[code]}">Mehrwertsteuerrechnung</a></div>
<script>document.getElementById("betrag").onclick = () => document.querySelector("[role=dialog]").hidden = false;
</script></body></html>"""


def _rechnung_html(kennung: str) -> str:
    code = next(c for c, k in BUCHUNG_ZU_RECHNUNG.items() if k == kennung)
    datum = RECHNUNGSDATUM.get(code, "2026-10-05")
    return f"""<html><body><h1>Mehrwertsteuerrechnung</h1>
<p>Rechnungsnummer MWST-2026-DE-{kennung[-4:]}</p><p>Ausstellungsdatum {datum}</p>
<p>Buchungscode {code}</p><p>Rechnungsempfänger: erfundener Eigentümer, Musterstraße 1, 12345 Musterstadt</p>
<p>Servicegebühr 10,00 € zzgl. Mehrwertsteuer 1,90 € — Gesamtbetrag 11,90 €</p></body></html>"""


def _chromium_da() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            pw.chromium.launch(channel="chromium", headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
def falsches_airbnb(monkeypatch):
    if not _chromium_da():
        pytest.skip("Chromium nicht installiert")
    zustand = {"airlock": 0, "code_kommt": True, "seiten": [], "wartezeiten": [], "echt": False, "werbung": False,
               "code_in_der_seite": 0, "konten": None, "leer": "", "mehr_text": "Mehr anzeigen", "gesamt": False,
               "rechnung_code": 0, "buchung_code": 0, "co_host_text": "Als Co-Gastgeber:in ansehen",
               "eingeklappt": False, "umleitung_startseite": 0, "falscher_punkt": False,
               "punkt_tot": False, "kopf_form": "Einkünfte von {}",
               "keine_vorwahl": False, "kopf_eigen": "Einkünfte"}
    original = browser.profil_oeffnen

    def html(route, text):
        return route.fulfill(content_type="text/html; charset=utf-8", body=text)

    def airbnb_seiten(route):
        pfad = urlsplit(route.request.url).path
        zustand["seiten"].append(pfad)
        if pfad == "/earnings" and zustand["airlock"]:
            return html(route, "<script>location.replace('/airlock/123456')</script>")
        if pfad.startswith("/airlock/"):
            return html(route, "<html><body><h1>Zwei-Faktor-Authentifizierung</h1><h2>Bitte bestätige deine "
                               "Identität</h2><label><input type=radio name=w>SMS</label><button>Weiter</button>"
                               "</body></html>")
        if pfad == "/earnings" and zustand["umleitung_startseite"]:
            zustand["umleitung_startseite"] -= 1  # wie nach dem Code: Airbnb landet auf der Startseite
            return html(route, "<script>location.replace('/')</script>")
        if pfad == "/":
            return html(route, "<html><body><h1>Airbnb-Homepage</h1><h2>Reiseziele für dich</h2></body></html>")
        if pfad == "/earnings":
            return html(route, _einkuenfte_html(zustand["echt"], zustand["werbung"], zustand["code_in_der_seite"] > 0,
                                                zustand["konten"], zustand["leer"], zustand["mehr_text"],
                                                zustand["gesamt"], zustand["co_host_text"], zustand["eingeklappt"],
                                                zustand["falscher_punkt"], zustand["punkt_tot"], zustand["kopf_form"],
                                                zustand["keine_vorwahl"], zustand["kopf_eigen"]))
        if pfad.startswith("/earnings/payouts/"):
            return html(route, _auszahlung_html(pfad.rsplit("/", 1)[-1]))
        if pfad.startswith("/hosting/reservations/details/") and zustand["buchung_code"]:
            return html(route, "<html><body><h1>Zwei-Faktor-Authentifizierung</h1><h2>Bitte bestätige deine "
                               "Identität</h2><button>Weiter</button></body></html>")
        if pfad.startswith("/hosting/reservations/details/"):
            return html(route, _buchung_html(pfad.rsplit("/", 1)[-1], zustand["echt"]))
        if pfad.startswith("/invoice/") and zustand["rechnung_code"]:
            # (der Hinweis auf die Rechnungsnummer erspart dem Test das Warten auf sie — 20 Sekunden)
            return html(route, "<html><body><h1>Zwei-Faktor-Authentifizierung</h1><h2>Bitte bestätige deine "
                               "Identität</h2><p>Um die Rechnungsnummer zu sehen, bestätige dich.</p>"
                               "<button>Weiter</button></body></html>")
        if pfad.startswith("/invoice/"):
            return html(route, _rechnung_html(pfad.rsplit("/", 1)[-1]))
        return route.fulfill(status=404, body="404")

    @contextmanager
    def profil_mit_umleitung(profil, sichtbar):
        zustand.setdefault("sichtbar", []).append(sichtbar)
        with original(profil, sichtbar=False) as kontext:
            kontext.route("https://www.airbnb.de/**", airbnb_seiten)
            yield kontext

    def code_eingeben(kontext, seite, fertig, hinweis, hoechstens_minuten=15, text=None):
        """Statt eines Menschen: Code „eingeben“ (oder nicht) und wie Airbnb zurück zu den Einkünften."""
        zustand["wartezeiten"].append(hoechstens_minuten)
        hinweis(text)
        if not zustand["code_kommt"]:
            return "zeit"
        zustand.setdefault("code_auf", []).append(urlsplit(seite.url).path)
        if zustand["buchung_code"]:
            zustand["buchung_code"] -= 1
        elif zustand["rechnung_code"]:
            zustand["rechnung_code"] -= 1
        elif zustand["code_in_der_seite"]:
            zustand["code_in_der_seite"] -= 1
        else:
            zustand["airlock"] -= 1
        seite.goto(f"{ADRESSE}/earnings")
        return "erkannt"

    monkeypatch.setattr(browser, "profil_oeffnen", profil_mit_umleitung)
    monkeypatch.setattr(browser, "pause", lambda *a, **k: None)
    monkeypatch.setattr(browser, "auf_mensch_warten", code_eingeben)
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    monkeypatch.setattr(airbnb_co_host, "RUHE", 0.1)
    return zustand


def _browser_lauf(tmp_path, ab=date(2026, 1, 1)):
    """Co-Host-Teil mit echter Quelle gegen das nachgebaute Airbnb; Ablage in einen Ordner je Eigentümer."""
    abgeliefert: dict[str, list[Beleg]] = {}
    bekannt: dict[str, set[str]] = {}
    meldungen: list[str] = []

    def umgebung_fuer(name):
        bekannt.setdefault(name, set())

        def abliefern(beleg):
            abgeliefert.setdefault(name, []).append(beleg)
            bekannt[name].add(beleg.schluessel)
            return [beleg.dateiname]

        return Umgebung(bekannt=lambda s: s in bekannt[name], abliefern=abliefern,
                        vorhandene_datei=lambda s: None, melden=meldungen.append, ab=ab)

    basis = Umgebung(bekannt=lambda s: False, abliefern=None, vorhandene_datei=lambda s: None,
                     melden=meldungen.append, ab=ab)
    quelle = airbnb.Airbnb(Konto("airbnb", "standard"), tmp_path / "profil")
    return quelle, umgebung_fuer, basis, abgeliefert, bekannt, meldungen


def test_browser_eigentuemer_einzeln_durchgehen(tmp_path, falsches_airbnb):
    quelle, umgebung_fuer, basis, abgeliefert, bekannt, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert [e.eigentuemer for e in ergebnisse] == [ERIKA, JUERGEN]  # das eigene Konto fehlt
    erika, juergen = ergebnisse
    assert sorted(b.rechnungsnummer for b in abgeliefert[ERIKA]) == ["MWST-2026-DE-0001", "MWST-2026-DE-0002"]
    assert [b.buchungscode for b in abgeliefert[JUERGEN]] == ["HMTESTJ001"]
    beleg = abgeliefert[JUERGEN][0]
    assert beleg.unterordner == "Co-Host/Jürgen Beispiel"
    assert beleg.dateiname == "2026-10-05_Jürgen-Beispiel_HMTESTJ001_MWST-2026-DE-0005.pdf"
    assert beleg.inhalt.startswith(b"%PDF-") and beleg.art == "rechnung"
    # Rechnung vor „Belege ab“ (HMTESTE003) nicht gespeichert, Auszahlung von 2025 nie geöffnet
    assert (erika.neu, erika.uebersprungen, erika.erwartet, erika.vorhanden) == (2, 1, 2, 2)
    assert erika.status == "ok" and erika.abweichungen == [], erika.abweichungen
    assert (juergen.neu, juergen.erwartet, juergen.vorhanden, juergen.status) == (1, 1, 1, "ok")
    assert "/earnings/payouts/P-E0" not in falsches_airbnb["seiten"]
    assert "/earnings/payouts/P-X1" not in falsches_airbnb["seiten"]  # eigenes Konto nie geöffnet
    assert not any("HMTESTX001" in s for s in falsches_airbnb["seiten"])

    # zweiter Lauf: 0 neu, alles schon da
    abgeliefert.clear()
    zweite = quelle.co_host_holen(umgebung_fuer, basis)
    assert abgeliefert == {} and [(e.neu, e.schon_da, e.vorhanden) for e in zweite] == [(0, 2, 2), (0, 1, 1)]


def test_browser_code_mitten_im_lauf_geht_weiter(tmp_path, falsches_airbnb):
    falsches_airbnb["airlock"] = 1
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert airbnb_co_host.CODE_HINWEIS in meldungen
    assert falsches_airbnb["sichtbar"][:2] == [False, True]  # unsichtbar begonnen, sichtbar weiter
    assert falsches_airbnb["wartezeiten"] == [5]
    assert [e.status for e in ergebnisse] == ["ok", "ok"]
    assert sum(len(v) for v in abgeliefert.values()) == 3


def test_browser_ohne_code_abgelaufen(tmp_path, falsches_airbnb):
    falsches_airbnb["airlock"] = 1
    falsches_airbnb["code_kommt"] = False
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert abgeliefert == {}
    assert ergebnisse[0].status == "abgelaufen" and airbnb_co_host.CODE_ABGELAUFEN in ergebnisse[0].hinweise
    assert ablauf.exit_code([Ergebnis("airbnb", "standard", co_host=ergebnisse)]) == 2


def test_browser_ohne_co_host_bereich_meldet_abweichung(tmp_path, falsches_airbnb, monkeypatch):
    falsches_airbnb["co_host_text"] = None  # Konto ohne Co-Gastgeber-Ansicht
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    (erg,) = quelle.co_host_holen(umgebung_fuer, basis)
    assert erg.status == "unvollstaendig" and "Als Co-Gastgeber:in ansehen" in erg.abweichungen[0]


def test_browser_echte_bauart_werbung_und_code_in_der_seite(tmp_path, falsches_airbnb):
    """So am echten Konto gesehen: Hinweis-Dialog über „Einkünfte“, Zeilen als div[role=row] mit „Show details“
    und Datum ohne Jahr, Buchungscode mit Leerzeichen, Code-Abfrage mitten in „Ausgezahlt“ (ohne /airlock)."""
    falsches_airbnb.update(echt=True, werbung=True, code_in_der_seite=1)
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    erika, juergen = quelle.co_host_holen(umgebung_fuer, basis)
    assert airbnb_co_host.CODE_HINWEIS in meldungen and falsches_airbnb["wartezeiten"] == [5]
    assert sorted(b.buchungscode for b in abgeliefert[ERIKA]) == ["HMTESTE001", "HMTESTE002"]
    assert [b.buchungscode for b in abgeliefert[JUERGEN]] == ["HMTESTJ001"]
    assert (erika.status, erika.abweichungen, juergen.status) == ("ok", [], "ok")
    assert erika.vorhanden == erika.erwartet == 2


@pytest.mark.parametrize("texte, heute, erwartet", [
    (["14. Nov. Gesendet · bis zum 9. Dezember 1,00 €", "3. Juni Gesendet 2,00 €", "20. Dez. Gesendet 1,00 €",
      "2. Feb. Gesendet 1,00 €"], date(2026, 11, 30),
     [date(2026, 11, 14), date(2026, 6, 3), date(2025, 12, 20), date(2025, 2, 2)]),
    (["20. Dez. Gesendet 1,00 €"], date(2026, 11, 30), [date(2025, 12, 20)]),
    (["14. Nov. 2025 1,00 €", "3. Okt. 1,00 €"], date(2026, 11, 30), [date(2025, 11, 14), date(2025, 10, 3)]),
])
def test_auszahlungen_ohne_jahr(texte, heute, erwartet):
    assert [a.datum for a in airbnb_co_host.auszahlungen_lesen(texte, heute)] == erwartet


def test_buchungscode_auch_mit_leerzeichen():
    assert airbnb_co_host.buchungscode_finden("Bestätigung H M T E S T 0 0 0 1 Details") == "HMTEST0001"
    assert airbnb_co_host.buchungscode_finden("Code HMTEST0001.") == "HMTEST0001"
    assert airbnb_co_host.buchungscode_finden("A B C") == ""


def test_code_abfrage_in_der_seite_erkannt():
    text = "Einkünfte Ausgezahlt Zwei-Faktor-Authentifizierung Bitte bestätige deine Identität"
    assert airbnb_co_host.bestaetigung_erkannt(f"{ADRESSE}/earnings/1/paid", text,
                                               ["Ausgezahlt", "Zwei-Faktor-Authentifizierung"])
    assert not airbnb_co_host.bestaetigung_erkannt(f"{ADRESSE}/earnings/1/paid", "Ausgezahlt", ["Ausgezahlt"])
    for schritt in ["Gib den Code ein, den wir dir geschickt haben", "PIN eingeben", "Sicherheitscode eingeben"]:
        assert airbnb_co_host.bestaetigung_erkannt(f"{ADRESSE}/earnings/1/paid", "Ausgezahlt", [schritt])
    # Buchungsseite: „Bestätigungscode“ ist dort der Buchungscode, keine Abfrage
    assert not airbnb_co_host.bestaetigung_erkannt(f"{ADRESSE}/hosting/reservations/details/x", "Bestätigungscode",
                                                   ["Bestätigungscode"])
    assert not airbnb_co_host.bestaetigung_erkannt(f"{ADRESSE}/x", "Bestätigung H M T E S T 0 0 0 1", ["Code"])


def test_code_erst_nach_mehreren_freien_pruefungen_erledigt(tmp_path, monkeypatch):
    """Zwischen den Schritten (SMS wählen → Code → PIN) ist die Abfrage kurz weg: erst mehrere freie
    Prüfungen am Stück zählen als erledigt."""
    quelle = airbnb.Airbnb(Konto("airbnb", "standard"), tmp_path / "profil")
    meldungen: list[str] = []
    basis = Umgebung(bekannt=lambda s: False, abliefern=None, vorhandene_datei=lambda s: None, melden=meldungen.append)
    abruf = airbnb_co_host.CoHostAbruf(quelle, lambda n: basis, basis)
    folge = iter([True, False, True, True, False] + [False] * 20)  # True = Abfrage sichtbar
    monkeypatch.setattr(abruf, "_bestaetigung", lambda s: next(folge))

    class Seite:
        url = f"{ADRESSE}/earnings/1/paid"

        def bring_to_front(self):
            pass

        def is_closed(self):
            return False

    gesehen = []

    def warten(kontext, seite, fertig, hinweis, hoechstens_minuten=15, text=None):
        for nr in range(25):
            if fertig(seite):
                gesehen.append(nr)
                return "erkannt"
        return "zeit"

    monkeypatch.setattr(browser, "auf_mensch_warten", warten)
    kontext = type("K", (), {"pages": [Seite()]})()
    assert abruf._auf_code_warten(kontext, Seite()) is True
    assert gesehen == [airbnb_co_host.CODE_FREI_PRUEFUNGEN + 2]  # nicht beim ersten kurzen „frei“


def test_browser_code_erst_im_rechnungs_tab(tmp_path, falsches_airbnb):
    """Fragt Airbnb erst beim Öffnen einer Rechnung nach dem Code: Hinweis, warten (auf der Rechnungsseite),
    danach weiter — nicht sofort „abgelaufen“."""
    falsches_airbnb["rechnung_code"] = 1
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert airbnb_co_host.CODE_HINWEIS in meldungen
    assert falsches_airbnb["code_auf"][0].startswith("/invoice/")  # dort gewartet, wo gefragt wurde
    assert [e.status for e in ergebnisse] == ["ok", "ok"]
    assert sum(len(v) for v in abgeliefert.values()) == 3


def test_browser_gleiche_namen_eindeutig(tmp_path, falsches_airbnb):
    """Zwei Konten mit demselben Namen und ein Eigentümer, der heißt wie das eigene Konto: jeder bekommt einen
    eigenen Schlüssel (Ordner, Protokoll); übersprungen wird nur das eigene Konto (nach Platz)."""
    falsches_airbnb["konten"] = [EIGENES, ERIKA, ERIKA, EIGENES]
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert [e.eigentuemer for e in ergebnisse] == [ERIKA, f"{ERIKA} (2)", f"{EIGENES} (2)"]
    assert all(e.status == "ok" for e in ergebnisse), [e.abweichungen for e in ergebnisse]
    assert abgeliefert[f"{EIGENES} (2)"][0].unterordner == f"Co-Host/{EIGENES} (2)"
    assert len(abgeliefert[f"{ERIKA} (2)"]) == 2


def test_eindeutige_namen():
    assert airbnb_co_host.eindeutige_namen(["A", "B", "a", "A", ""]) == [
        ("A", "A"), ("B", "B"), ("a (2)", "a"), ("A (3)", "A"), ("", "")]


@pytest.mark.parametrize("leer, status", [("ohne_hinweis", "unvollstaendig"), ("mit_hinweis", "ok"),
                                          ("banner", "unvollstaendig")])
def test_browser_leere_liste(tmp_path, falsches_airbnb, leer, status):
    falsches_airbnb["leer"] = leer
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert [e.status for e in ergebnisse] == [status, status]
    if status == "unvollstaendig":
        assert "keine Zeile erkannt" in ergebnisse[0].abweichungen[0]


def test_browser_liste_laesst_sich_nicht_nachladen(tmp_path, falsches_airbnb):
    """Heißt „Mehr anzeigen“ anders, bleibt die Liste kurz — „2 von 3 Auszahlungen“ verrät es: Abweichung."""
    falsches_airbnb.update(echt=True, gesamt=True, mehr_text="Ältere laden")
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    erika, juergen = quelle.co_host_holen(umgebung_fuer, basis)
    assert erika.status == "unvollstaendig" and any("nennt Airbnb 3 Auszahlungen" in a for a in erika.abweichungen)
    assert juergen.status == "ok"


def test_protokoll_je_eigentuemer_auch_ohne_lateinische_buchstaben(tmp_path):
    konto = Konto(quelle="airbnb", name="standard", titel="")
    einst = einstellungen.Einstellungen(belegordner=tmp_path / "B", konten=[konto])
    a = ablauf.co_host_protokoll(einst, konto, "Иван Петров")
    b = ablauf.co_host_protokoll(einst, konto, "Мария Иванова")
    assert a.datei != b.datei and a.datei.parent == b.datei.parent
    assert ablauf.co_host_protokoll(einst, konto, "Иван Петров").datei == a.datei  # stabil von Lauf zu Lauf


def test_browser_code_erst_auf_der_buchungsseite(tmp_path, falsches_airbnb):
    """Fragt Airbnb erst auf der Buchungsseite (eigener Tab) nach dem Code: Hinweis, dort warten, danach weiter."""
    falsches_airbnb["buchung_code"] = 1
    quelle, umgebung_fuer, basis, abgeliefert, _, meldungen = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert airbnb_co_host.CODE_HINWEIS in meldungen
    assert falsches_airbnb["code_auf"][0].startswith("/hosting/reservations/details/")
    assert [e.status for e in ergebnisse] == ["ok", "ok"]
    assert sum(len(v) for v in abgeliefert.values()) == 3


def test_code_warten_oeffnet_nur_airbnb(tmp_path, monkeypatch):
    quelle = airbnb.Airbnb(Konto("airbnb", "standard"), tmp_path / "profil")
    basis = Umgebung(bekannt=lambda s: False, abliefern=None, vorhandene_datei=lambda s: None, melden=lambda t: None)
    abruf = airbnb_co_host.CoHostAbruf(quelle, lambda n: basis, basis)
    monkeypatch.setattr(abruf, "_bestaetigung", lambda s: False)
    aufgerufen = []
    monkeypatch.setattr(airbnb, "_aufrufen", lambda seite, url: aufgerufen.append(url))
    seite = type("S", (), {"url": f"{ADRESSE}/earnings", "bring_to_front": lambda self: None,
                           "wait_for_timeout": lambda self, ms: None})()
    assert abruf._auf_code_warten(None, seite, "https://andere.example/hosting/reservations/details/x") is True
    assert aufgerufen == [f"{ADRESSE}/earnings"]



@pytest.mark.parametrize("text", [
    "Als Co-Gastgeber:in ansehen", "Als Co‑Gastgeber­in ansehen", "Als Co-Gastgeber*in anzeigen",
    "Als Co-Gastgeberin ansehen", "View as co-host", "Co-host earnings",
])
def test_co_host_punkt_schreibweisen(text):
    assert airbnb_co_host.ist_co_host_punkt(text)


@pytest.mark.parametrize("text", [
    "Ausgezahlt", "Gastgeber werden", "Einstellungen und Dokumente", "",
    "Co-Gastgeber:in finden", "Find a co-host", "Co-Host-Netzwerk", "Werde Co-Gastgeber:in",
    "Co-Gastgeber:innen verwalten", "Co-Gastgeber:in entfernen", "Co-Gastgeber:in einladen", "Add a co-host",
])
def test_kein_co_host_punkt(text):
    assert not airbnb_co_host.ist_co_host_punkt(text)
    assert not airbnb_co_host.ist_co_host_punkt(text, in_leiste=True)


def test_co_host_punkt_in_der_leiste_auch_ohne_ansehen():
    assert airbnb_co_host.ist_co_host_punkt("Co-Gastgeber:in", in_leiste=True)
    assert not airbnb_co_host.ist_co_host_punkt("Co-Gastgeber:in")


@pytest.mark.parametrize("testid, erwartet", [
    ("sidebar-navigation-row-label", "sidebar-navigation-row-label"),
    ("row-HMABCD1234", "row-…"),
    ("host-avatar-erika-musterfrau", "host-…"),
    ("dls_modal_container", "dls-modal-container"),
])
def test_diagnose_testid_nur_feste_teile(testid, erwartet):
    ergebnis = airbnb_co_host.diagnose_testid(testid)
    assert ergebnis.startswith(erwartet) and "erika" not in ergebnis and "hmabcd" not in ergebnis
    assert not any(ch.isdigit() for ch in ergebnis)


def test_diagnose_nur_menuebegriffe():
    daten = {"pfad": "/earnings/123456789/paid", "breite": 1440, "hoehe": 960, "pixel": 1.25, "dialoge": 1,
             "punkte": [
                 {"tag": "div", "rolle": "button", "testid": "sidebar-navigation-row-label", "text": "Ausgezahlt"},
                 {"tag": "a", "text": "Erika Musterfrau Profil", "aria": "Profil von Erika Musterfrau"},
                 {"tag": "button", "text": "Show details. Gesendet, 14. Nov., 1.234,56 € HMTEST0001"},
                 {"tag": "div", "rolle": "button", "text": "Als Co‑Gastgeber:in ansehen"},
                 {"tag": "button", "offen": "false", "aria": "Menü", "text": "☰"},
             ]}
    text = airbnb_co_host.diagnose_text(daten, "Test", "2026-12-03T10:00:00")
    assert "Erika" not in text and "Musterfrau" not in text and "HMTEST0001" not in text
    assert "1.234" not in text and "123456789" not in text
    assert "/earnings/<Zahl>/paid" in text and "1440 x 960" in text
    assert "ausgezahlt" in text and "testid=sidebar-navigation-row-label" in text
    assert "als co-gastgeber:in[U+2011] ansehen" in text and "<Betrag>" in text
    assert "aufgeklappt=false" in text and "aria „menü“" in text


@pytest.mark.parametrize("variante", [
    {"co_host_text": "Als Co‑Gastgeber­in ansehen"},  # anders geschrieben, in der echten Leisten-Bauart
    {"eingeklappt": True},  # schmales Fenster: Leiste hinter „Menü“
    {"umleitung_startseite": 1},  # nach dem Code auf der Startseite gelandet
])
def test_browser_co_host_punkt_robust(tmp_path, falsches_airbnb, variante):
    falsches_airbnb.update(variante)
    quelle, umgebung_fuer, basis, abgeliefert, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert [e.status for e in ergebnisse] == ["ok", "ok"], [e.abweichungen for e in ergebnisse]
    assert sum(len(v) for v in abgeliefert.values()) == 3


def test_browser_co_host_punkt_fehlt_diagnose(tmp_path, falsches_airbnb, monkeypatch, datenordner):
    falsches_airbnb["co_host_text"] = None
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 6000)
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    (erg,) = quelle.co_host_holen(umgebung_fuer, basis)
    assert erg.status == "unvollstaendig"
    (meldung,) = erg.abweichungen
    assert "nicht gefunden" in meldung and "bitte diese Datei mitschicken" in meldung
    (datei,) = (datenordner / "protokolle" / "airbnb" / "co-host").glob("diagnose-*.txt")
    assert datei.name in meldung and "protokolle/airbnb/co-host/" in meldung
    assert str(datenordner) not in meldung and str(Path.home()) not in meldung  # kein Benutzername im Pfad
    inhalt = datei.read_text(encoding="utf-8")
    assert "ausgezahlt" in inhalt and "berichte" in inhalt and "/earnings" in inhalt
    assert "Erika" not in inhalt and "Musterfrau" not in inhalt and "1.234" not in inhalt


def test_browser_falscher_co_host_punkt_wird_nie_geklickt(tmp_path, falsches_airbnb, monkeypatch, datenordner):
    """Fehlt „Als Co-Gastgeber:in ansehen“, stehen aber „Co-Gastgeber:in finden“ und „Co-Host-Netzwerk“ da:
    nichts davon anklicken, sondern Abweichung mit Diagnose."""
    falsches_airbnb.update(co_host_text=None, falscher_punkt=True)
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 6000)
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    (erg,) = quelle.co_host_holen(umgebung_fuer, basis)
    assert not any(s.startswith("/co-hosting/") for s in falsches_airbnb["seiten"])
    assert erg.status == "unvollstaendig" and "diagnose-" in erg.abweichungen[0]


def test_browser_breite_suche_ohne_auswahlfenster_diagnose(tmp_path, falsches_airbnb, monkeypatch, datenordner):
    """Ein Punkt aus der breiten Suche (andere Schreibweise) öffnet kein Auswahlfenster: Abweichung mit Diagnose."""
    falsches_airbnb.update(co_host_text="Als Co\u2011Gastgeber\u00adin ansehen", punkt_tot=True)
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    (erg,) = quelle.co_host_holen(umgebung_fuer, basis)
    assert erg.status == "unvollstaendig"
    assert "nicht geöffnet" in erg.abweichungen[0] and "diagnose-" in erg.abweichungen[0]
    assert list((datenordner / "protokolle" / "airbnb" / "co-host").glob("diagnose-*.txt"))


@pytest.mark.parametrize("form", ["Einkünfte für {}", "Einnahmen von {}", "Earnings for {}", "{}\u2019s earnings"])
def test_browser_ueberschrift_andere_formen(tmp_path, falsches_airbnb, form):
    falsches_airbnb["kopf_form"] = form
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    namen = [e.eigentuemer for e in ergebnisse]
    assert ERIKA in namen and JUERGEN in namen and EIGENES not in namen
    assert all(e.status == "ok" for e in ergebnisse), [(e.eigentuemer, e.abweichungen) for e in ergebnisse]


def test_browser_fremder_name_in_ueberschrift_wird_abgelehnt(tmp_path, falsches_airbnb, monkeypatch, datenordner):
    falsches_airbnb["kopf_form"] = "Einkünfte für Anna Fremdkonto"
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    quelle, umgebung_fuer, basis, abgeliefert, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert ergebnisse and all(e.status == "unvollstaendig" for e in ergebnisse)
    assert not any(abgeliefert.values())
    assert all("nicht öffnen" in e.abweichungen[0] for e in ergebnisse)


def test_browser_ueberschrift_unlesbar_schreibt_diagnose(tmp_path, falsches_airbnb, monkeypatch, datenordner):
    falsches_airbnb["kopf_form"] = "Einkünfte – {}"
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    assert ergebnisse and all(e.status == "unvollstaendig" for e in ergebnisse)
    meldung = ergebnisse[0].abweichungen[0]
    assert "nicht öffnen" in meldung and "bitte diese Datei mitschicken" in meldung
    dateien = sorted((datenordner / "protokolle" / "airbnb" / "co-host").glob("diagnose-*.txt"))
    (datei,) = [d for d in dateien if d.name in meldung]
    assert "protokolle/airbnb/co-host/" in meldung
    assert str(datenordner) not in meldung and str(Path.home()) not in meldung
    inhalt = "".join(d.read_text(encoding="utf-8") for d in dateien)
    assert "Gelesene Überschriften" in inhalt and "„einkünfte … X“" in datei.read_text(encoding="utf-8")
    for echt in ("Erika", "Musterfrau", "Jürgen", "Beispiel", "Mustermann"):
        assert echt not in inhalt


@pytest.mark.parametrize("name", ["Erika M.", "Erika Musterfrau Jr."])
def test_name_mit_schlusspunkt_wird_erkannt(name):
    # Vor 025074c traf „Einkünfte von Erika M.“ den Eigentümer „Erika M.“; das neue strip(" \t:.,;") schneidet
    # den Punkt ab, der Abgleich mit dem Namen aus dem Auswahlfenster scheitert dann.
    for form in ("Einkünfte von {}", "Einkünfte für {}", "Earnings for {}"):
        assert airbnb_co_host.gleicher_name(airbnb_co_host.name_aus_ueberschrift(form.format(name)), name), form


def test_browser_eigenes_konto_ohne_vorwahl_nur_bei_blossem_wort(tmp_path, falsches_airbnb):
    """Nicht vorgewähltes eigenes Konto mit der Überschrift „Einkünfte“ wird still übersprungen (wie bisher)."""
    falsches_airbnb["keine_vorwahl"] = True
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    namen = [e.eigentuemer for e in ergebnisse]
    assert ERIKA in namen and JUERGEN in namen and EIGENES not in namen
    assert all(e.status == "ok" for e in ergebnisse), [(e.eigentuemer, e.abweichungen) for e in ergebnisse]


@pytest.mark.parametrize("eigen", ["Einkünfte \u2013 Max Mustermann", "Einkünfte für Dezember"])
def test_browser_unbekannte_form_ohne_vorwahl_ist_fehler_mit_diagnose(
        tmp_path, falsches_airbnb, monkeypatch, datenordner, eigen):
    """Ohne vorgewähltes eigenes Konto darf eine unbekannte Überschriftsform nicht still als „eigenes Konto“
    gelten und auch nicht als fremder Eigentümer durchgehen: Fehler mit Diagnosedatei."""
    falsches_airbnb.update(keine_vorwahl=True, kopf_eigen=eigen)
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    quelle, umgebung_fuer, basis, abgeliefert, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    fehler = [e for e in ergebnisse if e.status == "unvollstaendig"]
    assert fehler and "nicht öffnen" in fehler[0].abweichungen[0] and "diagnose-" in fehler[0].abweichungen[0]
    assert not abgeliefert.get(EIGENES)
    inhalt = "".join(d.read_text(encoding="utf-8")
                     for d in (datenordner / "protokolle" / "airbnb" / "co-host").glob("diagnose-*.txt"))
    assert "Gelesene Überschriften" in inhalt and "Max" not in inhalt and "Mustermann" not in inhalt


def test_diagnose_ueberschrift_nur_ganze_woerter():
    text = airbnb_co_host.diagnose_ueberschrift("Einkünfte für Anna", ("Erika An",))
    assert text == "einkünfte für …"  # ohne Wortgrenze stünde dort „… X …“ (Teil „An“ aus „Anna“ ersetzt)
    assert airbnb_co_host.diagnose_ueberschrift("Einkünfte für Erika An", ("Erika An",)).endswith("X")


def test_diagnose_dateien_gleicher_zeit_ueberschreiben_sich_nicht(datenordner, monkeypatch):
    class Seite:
        def evaluate(self, js):
            return {}
    pfade_ = {airbnb_co_host.diagnose_schreiben(Seite(), "t") for _ in range(5)}
    assert len(pfade_) == 5 and None not in pfade_


def test_browser_eigenes_konto_mit_zusaetzlicher_ueberschrift_ohne_namen(tmp_path, falsches_airbnb):
    """„Einkünfte“ neben „Einkünfte nach Inserat“ (kein Name): weiter das eigene Konto, still übersprungen."""
    falsches_airbnb.update(keine_vorwahl=True, kopf_eigen="Einkünfte|Einkünfte nach Inserat")
    quelle, umgebung_fuer, basis, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    namen = [e.eigentuemer for e in ergebnisse]
    assert ERIKA in namen and JUERGEN in namen and EIGENES not in namen
    assert all(e.status == "ok" for e in ergebnisse), [(e.eigentuemer, e.abweichungen) for e in ergebnisse]


def test_browser_bloesses_wort_plus_fremder_name_ist_nicht_eigenes_konto(
        tmp_path, falsches_airbnb, monkeypatch, datenordner):
    falsches_airbnb.update(keine_vorwahl=True, kopf_eigen="Einkünfte|Einkünfte für Anna Fremdkonto")
    monkeypatch.setattr(airbnb_co_host, "WARTEN_MS", 4000)
    quelle, umgebung_fuer, basis, abgeliefert, *_ = _browser_lauf(tmp_path)
    ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)
    fehler = [e for e in ergebnisse if e.status == "unvollstaendig"]
    assert fehler and "nicht öffnen" in fehler[0].abweichungen[0] and "diagnose-" in fehler[0].abweichungen[0]
    assert not abgeliefert.get(EIGENES)
