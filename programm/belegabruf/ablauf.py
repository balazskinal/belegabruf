"""Das Gerüst: Konten prüfen, Anmeldungen einsammeln, Belege holen, abliefern."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path

from belegabruf import pfade, quellen, zustand
from belegabruf import ziele as ziel_verzeichnis
from belegabruf.browser import BrowserFehlt, ProfilBelegt
from belegabruf.einstellungen import Einstellungen, Konto
from belegabruf.protokoll import Protokoll, altes_protokoll_uebernehmen
from belegabruf.quellen.basis import Beleg, Ergebnis, Quelle, SitzungAbgelaufen, Umgebung
from belegabruf.ziele import mail
from belegabruf.ziele.basis import Abgelehnt, Lieferziel, Sendung, Unklar

Melden = Callable[[str], None]


def quelle_fuer(konto: Konto) -> Quelle:
    klasse = quellen.klasse(konto.quelle)
    return klasse(konto, pfade.profilordner(konto.quelle, konto.name))


def protokoll_fuer(einst: Einstellungen, konto: Konto) -> Protokoll:
    return Protokoll(konto.quelle, konto.name, einst.belegordner)


def uebernahme(einst: Einstellungen) -> int:
    """Einmalig das protokoll.csv aus Version 1 übernehmen (siehe protokoll.py)."""
    return altes_protokoll_uebernehmen(einst.belegordner)


def fehlende_dateien(einst: Einstellungen, konto: Konto) -> int:
    """Wie viele geholte Einzelrechnungen fehlen im Belegordner?"""
    return len(protokoll_fuer(einst, konto).fehlende("rechnung"))


def sitzung_pruefen(konto: Konto) -> str:
    """'angemeldet', 'abgemeldet' oder eine Fehlermeldung."""
    try:
        return "angemeldet" if quelle_fuer(konto).sitzung_pruefen() else "abgemeldet"
    except (BrowserFehlt, ProfilBelegt) as fehler:
        return str(fehler)
    except Exception as fehler:  # noqa: BLE001
        return f"Prüfung fehlgeschlagen: {fehler}"


def anmelden(konto: Konto, melden: Melden) -> bool:
    try:
        return quelle_fuer(konto).anmelden_lassen(melden)
    except (BrowserFehlt, ProfilBelegt) as fehler:
        melden(f"  {fehler}")
        return False


# ── Lieferziele (Mail je Empfänger; später weitere) ──────────────────────────


def lieferziel_namen(einst: Einstellungen) -> list[str]:
    """Die eingeschalteten Lieferziele, wie sie im Protokoll heißen."""
    namen: list[str] = []
    if einst.mail_an:
        for adresse in einst.mail.empfaenger:
            name = mail.ziel_name(adresse)
            if name not in namen:
                namen.append(name)
    return namen


def lieferziele_erstellen(einst: Einstellungen) -> list[Lieferziel]:
    """Baut die Lieferziele. Liest dazu das Passwort aus dem Passwortspeicher."""
    ziele: list[Lieferziel] = []
    if einst.mail_an and einst.mail.empfaenger:
        postausgang = mail.Postausgang(einst.mail, mail.passwort_lesen(*einst.mail.dienst_und_konto))
        gesehen = set()
        for adresse in einst.mail.empfaenger:
            if mail.ziel_name(adresse) not in gesehen:
                gesehen.add(mail.ziel_name(adresse))
                ziele.append(mail.MailZiel(postausgang, adresse))
    return ziele


def _anzeige(name: str) -> str:
    return f"Mail an {name.removeprefix('mail:')}" if name.startswith("mail:") else name


def _sendung(protokoll: Protokoll, schluessel: str) -> Sendung | None:
    zeile = protokoll.eintrag(schluessel) or {}
    datei = protokoll.lokale_datei(schluessel)
    if datei is None or not datei.exists():
        return None
    try:
        datum = date.fromisoformat(zeile.get("rechnungsdatum") or "")
    except ValueError:
        datum = None
    return Sendung(
        quelle=zeile.get("quelle") or protokoll.quelle, schluessel=schluessel,
        rechnungsnummer=zeile.get("rechnungsnummer") or "", rechnungsdatum=datum,
        gutschrift="_Gutschrift" in datei.name, dateiname=datei.name, inhalt=datei.read_bytes(),
        zusatz=protokoll.zusatz,
    )


def liefern(einst: Einstellungen, protokoll: Protokoll, erg: Ergebnis, melden: Melden,
            markiert: dict[str, int] | None = None, ziele: list[Lieferziel] | None = None) -> None:
    """Schickt an jedes Lieferziel, was ihm laut Protokoll noch fehlt — neue
    Rechnungen und solche, bei denen es letztes Mal nicht geklappt hat. Nie doppelt:
    Direkt vor dem Senden steht „unklar“ im Protokoll, erst danach „geliefert“."""
    namen = lieferziel_namen(einst)
    for name in namen:
        erg.lieferungen[name] = {"anzeige": _anzeige(name), "geliefert": 0, "offen": 0, "fehler": "",
                                 "unklar": [], "schon_markiert": (markiert or {}).get(name, 0)}
    if not namen or not any(protokoll.offen_fuer(n) for n in namen):
        return
    if ziele is None:
        try:
            ziele = lieferziele_erstellen(einst)
        except mail.PasswortFehlt as fehler:
            ziele, grund = [], str(fehler)
        except Exception as fehler:  # noqa: BLE001 - Passwortspeicher gesperrt o. Ä.
            ziele, grund = [], (f"Der Passwortspeicher ließ sich nicht lesen ({type(fehler).__name__}). "
                                "Beim nächsten Start noch einmal versuchen.")
        if not ziele:
            for name in namen:
                erg.lieferungen[name]["fehler"] = grund
                erg.lieferungen[name]["offen"] = len(protokoll.offen_fuer(name))
            return

    alle_anhalten = False
    ohne_datei: set[str] = set()
    try:
        for ziel in ziele:
            stand = erg.lieferungen[ziel.name]
            offen = protokoll.offen_fuer(ziel.name)
            if alle_anhalten or not offen:
                continue
            melden(f"{len(offen)} Rechnung(en): {ziel.anzeigename} …")
            for schluessel in offen:
                sendung = _sendung(protokoll, schluessel)
                if sendung is None:
                    ohne_datei.add(schluessel)
                    continue
                try:
                    # Der Rückruf läuft sofort in senden(), also mit den aktuellen Werten.
                    ziel.senden(sendung, lambda: protokoll.als_unklar(schluessel, ziel.name))  # noqa: B023
                except Abgelehnt as fehler:
                    protokoll.als_offen(schluessel, ziel.name)  # sicher nicht angekommen
                    stand["fehler"] = f"Rechnung {sendung.rechnungsnummer}: {fehler}"
                    alle_anhalten = fehler.alle_anhalten
                    break
                except Unklar as fehler:
                    stand["unklar"].append(sendung.rechnungsnummer)
                    stand["fehler"] = f"Rechnung {sendung.rechnungsnummer}: {fehler}"
                    alle_anhalten = True  # Verbindung ist weg; nächster Lauf
                    break
                protokoll.als_geliefert(schluessel, ziel.name)
                stand["geliefert"] += 1
    finally:
        for ziel in ziele:
            try:
                ziel.schliessen()
            except Exception:  # noqa: BLE001 - Aufräumen nach dem Versand, Fehler beim Schließen ändern nichts  # nosec B110
                pass
    for name in namen:
        erg.lieferungen[name]["offen"] = len(protokoll.offen_fuer(name))
    if ohne_datei:
        erg.hinweise.append(
            f"{len(ohne_datei)} Rechnung(en) sind noch nicht überall angekommen, liegen aber nicht mehr im "
            "Belegordner. Mit „Fehlende Dateien neu holen“ kommen sie wieder und werden dann verschickt "
            "(im Terminal-Menü: E)."
        )


def nicht_angemeldet(konto: Konto) -> Ergebnis:
    """Das Ergebnis eines Kontos, das heute nicht geholt wird, weil die Anmeldung fehlt."""
    return Ergebnis(konto.quelle, konto.name, status="anmeldung_noetig", anzeige=konto.anzeige)


def ausgelassen(konto: Konto) -> Ergebnis:
    """Ein Konto, das nicht geholt wird, weil sein früheres Protokoll nicht eindeutig ist."""
    return Ergebnis(konto.quelle, konto.name, status="fehler", fehler=konto.auslassen_grund, anzeige=konto.anzeige)


def _uebernahme_abschliessen(einst: Einstellungen, konto: Konto, protokoll: Protokoll) -> int:
    """Erster Lauf nach der Übernahme eines verwaisten Protokolls: Was darin steht, gilt als
    schon verarbeitet — für jedes Lieferziel, das in diesem Protokoll **noch nie an** war, als
    „schon geliefert“; der erste Lauf als erledigt. So geht der Altbestand nie wegen der
    Übernahme per Mail raus. War ein Ziel schon an, bleibt alles, wie es ist: Was dort offen ist
    (Versand gescheitert), geht beim nächsten Versuch raus. Gibt die Zahl der so markierten
    Rechnungen zurück (0, wenn schon früher übernommen)."""
    if not konto.uebernommen_von or not protokoll.uebernahme_vermerken(konto.uebernommen_von):
        return 0
    markiert = 0
    for name in lieferziel_namen(einst):
        if protokoll.je_eingeschaltet(name):
            continue
        markiert = max(markiert, protokoll.als_schon_markieren(name))
        protokoll.schalten(name, True)
    protokoll.erstlauf_setzen("fertig")
    return markiert


def alle_abrufen(einst: Einstellungen, konten: list[Konto], bereit: Callable[[Konto], bool],
                 melden_fuer: Callable[[Konto], Melden], nachholen: bool = False) -> list[Ergebnis]:
    """Holt die Konten nacheinander — die eine Schleife für Terminal-Menü, ``belege holen``
    und Oberfläche. ``bereit(konto)`` sagt, ob das Konto angemeldet ist (und darf dabei
    melden); sonst steht es als „nicht angemeldet“ im Ergebnis."""
    ergebnisse: list[Ergebnis] = []
    for k in konten:
        if k.auslassen_grund:  # nicht eindeutig zugeordnet: nicht anmelden, nicht holen
            ergebnisse.append(ausgelassen(k))
            continue
        if not bereit(k):
            ergebnisse.append(nicht_angemeldet(k))
            continue
        ergebnisse.append(abrufen(einst, k, melden_fuer(k), nachholen=nachholen))
    return ergebnisse


def mit_co_host(ergebnisse: list[Ergebnis]) -> list[Ergebnis]:
    """Die Ergebnisse der Konten und dahinter je Konto die seiner Eigentümer (Airbnb Co-Host)."""
    return [e for erg in ergebnisse for e in (erg, *erg.co_host)]


def exit_code(ergebnisse: list[Ergebnis]) -> int:
    """0 alles gut, 2 Anmeldung nötig/abgelaufen, nicht alles geholt oder verschickt, 1 Fehler.
    Die Ergebnisse je Eigentümer (Airbnb Co-Host) zählen mit."""
    ergebnisse = mit_co_host(ergebnisse)
    status = {e.status for e in ergebnisse}
    if "fehler" in status:
        return 1
    if status & {"anmeldung_noetig", "abgelaufen", "unvollstaendig"}:
        return 2
    if any(s["fehler"] or s["offen"] or s["unklar"] for e in ergebnisse for s in e.lieferungen.values()):
        return 2
    return 0


def abrufen(einst: Einstellungen, konto: Konto, melden: Melden, nachholen: bool = False) -> Ergebnis:
    """Holt die Belege eines Kontos. Stürzt nie ab, sondern meldet im Ergebnis.

    nachholen=True: zusätzlich alles neu holen, was im Protokoll steht, aber im
    Belegordner fehlt (Menüpunkt „Fehlende Dateien neu holen“).
    """
    uebernahme(einst)
    if konto.auslassen_grund:
        return ausgelassen(konto)
    protokoll = protokoll_fuer(einst, konto)
    uebernommen = _uebernahme_abschliessen(einst, konto, protokoll)
    # Erst die Schalter abgleichen: Beim allerersten Einschalten eines Ziels gilt alles
    # bis jetzt Geholte als geliefert — bevor dieser Lauf Neues holt.
    nur_ablegen = einst.mail.erstversand == "nicht"
    markiert = protokoll.ziele_abgleichen(lieferziel_namen(einst), bestand_markieren=nur_ablegen)
    erstlauf = protokoll.erstlauf_offen()
    if erstlauf:
        protokoll.erstlauf_setzen("offen")
    try:
        # Lokale Ziele (Ordner) beim Abruf; Lieferziele (Mail) schicken danach, was fehlt.
        ziele = _ordnerziele(einst)
        quelle = quelle_fuer(konto)
    except KeyError as fehler:
        return Ergebnis(konto.quelle, konto.name, status="fehler", fehler=str(fehler).strip("'\""),
                        anzeige=konto.anzeige)

    ab = konto.ab()
    if ab is not None:
        melden(f"Zeitraum: Belege ab {ab:%d.%m.%Y} — ältere werden übersprungen.")
    ergebnis = _holen(quelle, konto, _umgebung(einst, protokoll, ziele, melden, nachholen, ab))
    if erstlauf:
        _erstlauf_abschliessen(einst, protokoll, ergebnis, nur_ablegen)
    ergebnis.anzeige = ergebnis.anzeige or konto.anzeige
    if konto.uebernommen_von:
        ergebnis.hinweise.append(
            f"Frühere Anmeldung und Protokoll „{konto.name}“ übernommen (das Konto hatte die Kennung "
            f"„{konto.uebernommen_von}“ bekommen). Schon Geholtes kommt nicht noch einmal"
            + (f"; {uebernommen} Rechnung(en) daraus gelten als verschickt" if uebernommen else "")
            + ". Festgehalten wird das beim nächsten Speichern der Einstellungen.")
    ergebnis.ab = ab.isoformat() if ab else ""
    if ab is not None and ab > date.today():  # z. B. von Hand in die Datei geschrieben
        ergebnis.hinweise.append(f"„Belege ab {ab:%d.%m.%Y}“ liegt in der Zukunft — so wird nichts geholt. "
                                 "Bitte den Zeitraum in den Einstellungen prüfen.")
    if ergebnis.status in {"ok", "unvollstaendig"}:
        zustand.lauf_merken(konto.quelle, konto.name)
    _liefern_ohne_absturz(einst, protokoll, ergebnis, melden, markiert)
    fehlen = len(protokoll.fehlende("rechnung"))
    if fehlen:
        ergebnis.hinweise.append(
            f"{fehlen} schon geholte Rechnung(en) liegen nicht mehr im Belegordner. Das ist in Ordnung, "
            "wenn du sie weitergegeben hast. Sonst holt „Fehlende Dateien neu holen“ sie noch einmal "
            "(im Terminal-Menü: E)."
        )
    if _co_host_an(konto):
        if ergebnis.status in {"abgelaufen", "anmeldung_noetig"}:
            ergebnis.hinweise.append("Co-Host-Rechnungen diesmal nicht geholt, weil die Anmeldung fehlt.")
        else:
            ergebnis.co_host = _co_host_abrufen(einst, konto, quelle, ziele, melden, nachholen, ab)
    return ergebnis


def _ordnerziele(einst: Einstellungen) -> list:
    """Lokale Ziele (Ordner) beim Abruf; Lieferziele (Mail) schicken danach, was fehlt."""
    return [ziel_verzeichnis.erstellen(name, einst.belegordner, ablage=einst.ablage)
            for name in einst.ziele if name not in ziel_verzeichnis.LIEFERZIELE]


# ── Airbnb als Co-Gastgeber:in (2.3.0) ───────────────────────────────────────


def _co_host_an(konto: Konto) -> bool:
    if konto.quelle != "airbnb":
        return False
    from belegabruf.quellen.airbnb import co_host_an

    return co_host_an(konto)


def co_host_protokoll(einst: Einstellungen, konto: Konto, eigentuemer: str) -> Protokoll:
    """Je Eigentümer ein eigenes Protokoll — damit erster Lauf, Zählung und Versand je Eigentümer
    stimmen. Es liegt in einem Unterordner, den die Übernahme verwaister Konten nicht ansieht:

        <Datenordner>/protokolle/airbnb/co-host/<konto>/<eigentümer>-<prüfwert>.csv

    Der Prüfwert (aus dem Ordnernamen) hält die Dateien auseinander, auch wenn ``kurzname`` zwei Namen
    gleich macht (z. B. Namen ohne lateinische Buchstaben → beide „konto“)."""
    import hashlib

    from belegabruf.quellen.airbnb_co_host import ordnername

    name = ordnername(eigentuemer)
    pruefwert = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:8]
    datei = (pfade.datenordner() / "protokolle" / pfade.kurzname(konto.quelle) / "co-host"
             / pfade.kurzname(konto.name) / f"{pfade.kurzname(name)}-{pruefwert}.csv")
    return Protokoll(konto.quelle, konto.name, einst.belegordner, datei=datei, zusatz=name)


def _co_host_abrufen(einst: Einstellungen, konto: Konto, quelle: Quelle, ziele: list, melden: Melden,
                     nachholen: bool, ab: date | None) -> list[Ergebnis]:
    """Holt die Rechnungen der Eigentümer. Je Eigentümer wie ein eigenes Konto: Protokoll,
    erster Lauf (nur ablegen, wenn ``erstversand = "nicht"``), Versand an die Lieferziele."""
    from belegabruf.quellen.airbnb_co_host import ANZEIGE_ALLGEMEIN

    nur_ablegen = einst.mail.erstversand == "nicht"
    laeufe: dict[str, tuple[Protokoll, dict[str, int], bool, Umgebung]] = {}

    def umgebung_fuer(eigentuemer: str) -> Umgebung:
        if eigentuemer not in laeufe:
            protokoll = co_host_protokoll(einst, konto, eigentuemer)
            markiert = protokoll.ziele_abgleichen(lieferziel_namen(einst), bestand_markieren=nur_ablegen)
            erstlauf = protokoll.erstlauf_offen()
            if erstlauf:
                protokoll.erstlauf_setzen("offen")
            laeufe[eigentuemer] = (protokoll, markiert, erstlauf,
                                   _umgebung(einst, protokoll, ziele, melden, nachholen, ab))
        return laeufe[eigentuemer][3]

    def nicht_abliefern(beleg: Beleg) -> list[str]:
        raise RuntimeError("Co-Host: Belege nur über die Umgebung des Eigentümers abliefern")

    basis = Umgebung(bekannt=lambda s: False, abliefern=nicht_abliefern, vorhandene_datei=lambda s: None,
                     melden=melden, sichtbar=einst.sichtbar, ab=ab)
    try:
        ergebnisse = quelle.co_host_holen(umgebung_fuer, basis)  # type: ignore[attr-defined]
    except (BrowserFehlt, ProfilBelegt) as fehler:
        ergebnisse = [Ergebnis(konto.quelle, konto.name, status="fehler", fehler=str(fehler),
                               eigentuemer=ANZEIGE_ALLGEMEIN)]
    except Exception as fehler:  # noqa: BLE001 - nie abstürzen, immer melden (nur der Typ)
        ergebnisse = [Ergebnis(konto.quelle, konto.name, status="fehler", eigentuemer=ANZEIGE_ALLGEMEIN,
                               fehler=f"Co-Host-Rechnungen abgebrochen ({type(fehler).__name__}).")]
    for erg in ergebnisse:
        allgemein = erg.eigentuemer == ANZEIGE_ALLGEMEIN
        erg.anzeige = f"{konto.anzeige} · Co-Host" + ("" if allgemein else f" {erg.eigentuemer}")
        erg.ab = ab.isoformat() if ab else ""
        if erg.eigentuemer not in laeufe:
            continue
        protokoll, markiert, erstlauf, _ = laeufe[erg.eigentuemer]
        if erstlauf:
            _erstlauf_abschliessen(einst, protokoll, erg, nur_ablegen)
        _liefern_ohne_absturz(einst, protokoll, erg, melden, markiert)
        fehlen = len(protokoll.fehlende("rechnung"))
        if fehlen:
            erg.hinweise.append(f"{fehlen} schon geholte Rechnung(en) liegen nicht mehr im Belegordner. Sonst holt "
                                "„Fehlende Dateien neu holen“ sie noch einmal (im Terminal-Menü: E).")
    return ergebnisse


def _umgebung(einst: Einstellungen, protokoll: Protokoll, ziele: list, melden: Melden, nachholen: bool,
              ab: date | None) -> Umgebung:
    """Was eine Quelle beim Holen braucht: Protokoll fragen, Belege abliefern, melden."""

    def bekannt(schluessel: str) -> bool:
        if nachholen and schluessel.startswith("rechnung:") and protokoll.fehlt_lokal(schluessel):
            return False
        return protokoll.bekannt(schluessel)

    def vorhandene_datei(schluessel: str) -> Path | None:
        datei = protokoll.lokale_datei(schluessel)
        return datei if datei is not None and datei.exists() else None

    def abliefern(beleg: Beleg) -> list[str]:
        lokal: Path | None = None
        for ziel in ziele:
            ort = ziel.abliefern(beleg)
            if ort is not None and lokal is None:
                lokal = ort
        if protokoll.eintrag(beleg.schluessel) is None or beleg.art == "rechnung":
            # Was schon verschickt ist, bleibt so — auch wenn die Datei neu geholt wird.
            protokoll.eintragen(beleg, lokal, [z.name for z in ziele]
                                + protokoll.bisherige_lieferungen(beleg.schluessel))
        return [str(lokal)] if lokal else []

    return Umgebung(bekannt=bekannt, abliefern=abliefern, vorhandene_datei=vorhandene_datei,
                    melden=melden, sichtbar=einst.sichtbar, ab=ab)


def _holen(quelle: Quelle, konto: Konto, umgebung: Umgebung) -> Ergebnis:
    """Lässt die Quelle holen; jeder Fehler wird zum Ergebnis, nie zum Absturz."""
    try:
        return quelle.belege_holen(umgebung)
    except SitzungAbgelaufen:
        return Ergebnis(konto.quelle, konto.name, status="abgelaufen")
    except (BrowserFehlt, ProfilBelegt) as fehler:
        return Ergebnis(konto.quelle, konto.name, status="fehler", fehler=str(fehler))
    except Exception as fehler:  # noqa: BLE001 - nie abstürzen, immer melden
        return Ergebnis(konto.quelle, konto.name, status="fehler",
                        fehler=f"{type(fehler).__name__}: {str(fehler).splitlines()[0][:200]}")


def _erstlauf_abschliessen(einst: Einstellungen, protokoll: Protokoll, ergebnis: Ergebnis,
                           nur_ablegen: bool) -> None:
    if nur_ablegen:
        # Erster Lauf eines neuen Kontos: alles Geholte nur ablegen, nicht verschicken.
        gezaehlt = [protokoll.als_schon_markieren(name) for name in lieferziel_namen(einst)]
        ergebnis.erstlauf_abgelegt = max(gezaehlt, default=0)
    if ergebnis.status in {"ok", "unvollstaendig"}:  # Liste gelesen: ab jetzt normal
        protokoll.erstlauf_setzen("fertig")


def _liefern_ohne_absturz(einst: Einstellungen, protokoll: Protokoll, ergebnis: Ergebnis, melden: Melden,
                          markiert: dict[str, int]) -> None:
    try:
        liefern(einst, protokoll, ergebnis, melden, markiert)
    except Exception as fehler:  # noqa: BLE001 - nie abstürzen, immer melden
        for name, stand in ergebnis.lieferungen.items():
            stand["fehler"] = stand["fehler"] or f"Versand abgebrochen ({type(fehler).__name__})."
            stand["offen"] = len(protokoll.offen_fuer(name))


STATUS_TEXT = {
    "ok": "fertig",
    "anmeldung_noetig": "nicht angemeldet — beim nächsten Start anmelden",
    "abgelaufen": "Anmeldung mittendrin abgelaufen — der nächste Lauf holt den Rest nach",
    "unvollstaendig": "nicht alles geholt — einfach später noch einmal starten, der Rest wird nachgeholt",
    "fehler": "Fehler",
    "uebersprungen": "übersprungen",
}


def zusammenfassung(ergebnisse: list[Ergebnis], belegordner: Path) -> str:
    zeilen = ["", "Zusammenfassung", "───────────────"]
    for erg in mit_co_host(ergebnisse):
        zeilen += _block(erg)
    zeilen.append("")
    zeilen.append(f"Belegordner: {belegordner}")
    return "\n".join(zeilen)


def _block(erg: Ergebnis) -> list[str]:
    """Die Zeilen eines Kontos (oder eines Eigentümers bei Airbnb Co-Host) in der Zusammenfassung."""
    zeilen: list[str] = []
    name = erg.anzeige or f"{quellen.anzeigename(erg.quelle)} ({erg.konto})"
    zeilen.append(f"{name}: {STATUS_TEXT.get(erg.status, erg.status)}")
    if erg.status in {"ok", "abgelaufen", "unvollstaendig"} or erg.neu or erg.schon_da:
        zeilen.append(f"  {erg.neu} neu, {erg.schon_da} schon vorhanden"
                      + (f", {erg.uebersprungen} übersprungen (älter als Zeitraum)" if erg.uebersprungen else ""))
        if erg.ab:
            zeilen.append(f"  Zeitraum: Belege ab {date.fromisoformat(erg.ab):%d.%m.%Y}")
        if erg.kontrolle_neu:
            zeilen.append(f"  {erg.kontrolle_neu} Monatsübersicht(en) neu (Ordner kontrolle)")
        if erg.erwartet is not None and erg.vorhanden is not None:
            passt = "✓ passt" if erg.erwartet == erg.vorhanden else "✗ ABWEICHUNG"
            uebersicht = "Monatsübersichten nennen" if erg.quelle == "airbnb" else "Übersicht nennt"
            if erg.eigentuemer:
                zeilen.append(f"  Kontrolle: in den Auszahlungen {erg.erwartet} Buchung(en) gefunden, "
                              f"davon Rechnung geholt: {erg.vorhanden} — {passt}")
            else:
                zeilen.append(
                    f"  Kontrolle: {uebersicht} {erg.erwartet} Rechnungen, "
                    f"davon geholt: {erg.vorhanden} — {passt}"
                )
    if erg.erstlauf_abgelegt:
        zeilen.append(f"  {erg.erstlauf_abgelegt} Beleg(e) abgelegt, nicht verschickt (erster Lauf)")
    for stand in erg.lieferungen.values():
        name = stand["anzeige"]
        if stand["schon_markiert"]:
            zeilen.append(f"  {name}: neu eingeschaltet — {stand['schon_markiert']} schon geholte "
                          "Rechnung(en) gelten als verschickt und gehen nicht raus")
        teile = []
        if stand["geliefert"]:
            teile.append(f"{stand['geliefert']} verschickt")
        if stand["offen"]:
            teile.append(f"{stand['offen']} noch nicht verschickt (liegen im Belegordner, "
                         "der nächste Lauf versucht es erneut)")
        if teile:
            zeilen.append(f"  {name}: " + ", ".join(teile))
        elif not stand["unklar"]:
            zeilen.append(f"  {name}: nichts Neues zu verschicken")
        if stand["fehler"]:
            zeilen.append(f"  ! {name}: {stand['fehler']}")
        for nummer in stand["unklar"]:
            zeilen.append(
                f"  ! {name}: Bei Rechnung {nummer} kam nach dem Senden keine Antwort. Ob die Mail "
                "angekommen ist, ist unklar — bitte beim Empfänger nachsehen und sie notfalls von Hand "
                "schicken. (Das Programm schickt sie nicht noch einmal, damit sie nicht doppelt ankommt.)")
    for abw in erg.abweichungen:
        zeilen.append(f"  ! {abw}")
    for hinweis in erg.hinweise:
        zeilen.append(f"  · {hinweis}")
    if erg.fehler:
        zeilen.append(f"  Fehler: {erg.fehler}")
    return zeilen
