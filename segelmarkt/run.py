"""Ein Suchlauf ueber alle Plattformen.

    python -m segelmarkt.run              # normaler Lauf (mit Push)
    python -m segelmarkt.run --dry-run    # ohne Push, zeigt nur an, was gesendet wuerde
    python -m segelmarkt.run --only soaringmarket.eu
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback

from . import alarm, db, notify
from .export import export
from .muster import classify as classify_muster
from .sources import flugzeugmarkt, segelflug, soaringmarket
from .util import Http, clean, load_config, now_iso, price_eur

SOURCES = [segelflug, flugzeugmarkt, soaringmarket]

# Pausen (Sekunden) vor erneuten Versuchen, wenn eine Plattform nicht antwortet
RETRY_PAUSES = [60, 120]

# notified: 0 = noch nicht, 1 = neu gemeldet, 2 = Alarm gemeldet, 9 = Erstbefuellung (still)
SILENT = 9


def muster_of(title, hint, details) -> tuple:
    muster, maker, antrieb = classify_muster(title, hint, details)
    if not muster and hint:
        muster = clean(hint)[:40]
    return muster, maker, antrieb


def classify(item: dict) -> None:
    details = item.get("details") or {}
    hint = item.get("muster_hint") or details.get("_muster_hint")
    muster, maker, antrieb = muster_of(item.get("title"), hint, details)
    item["muster"] = muster
    item["antrieb"] = antrieb
    item["hersteller"] = item.get("hersteller_hint") or details.get("Hersteller") or maker
    item["price_eur"] = price_eur(item.get("price"), item.get("currency") or "EUR")


def merge_detail(item: dict, detail: dict) -> None:
    for k, v in detail.items():
        if v in (None, "", {}):
            continue
        if k == "details":
            item["details"] = {**(item.get("details") or {}), **v}
        else:
            item[k] = v
    d = item.setdefault("details", {})
    if item.get("muster_hint"):
        d["_muster_hint"] = item["muster_hint"]
    if item.get("condition"):
        d["_zustand"] = item["condition"]
    item["detail_fetched"] = 1


def wants_push(item: dict, cfg: dict) -> bool:
    return item.get("kind") == "Biete" or not cfg["benachrichtigen_bei"].get("nur_biete", True)


def is_watched(item: dict, cfg: dict) -> bool:
    watch = [w.lower().replace("-", "").replace(" ", "") for w in cfg.get("beobachtete_muster", [])]
    m = (item.get("muster") or "").lower().replace("-", "").replace(" ", "")
    return bool(m) and m in watch


def run_source(con, http, mod, cfg, args, budget: list[int], last_try: bool = True) -> bool:
    """Eine Plattform durchsuchen. False = nicht erreichbar; protokolliert wird das erst beim letzten Versuch."""
    ts = now_iso()
    name = mod.NAME
    terms = cfg["alarm_begriffe"]
    print(f"\n=== {name} ===")
    try:
        items = mod.list_items(http, cfg)
    except Exception as e:  # Plattform nicht erreichbar oder Layout geaendert
        if last_try:
            traceback.print_exc()
            db.log_run(con, ts, name, False, error=f"{type(e).__name__}: {e}"[:500])
            con.commit()
        else:
            print(f"  nicht erreichbar, neuer Versuch folgt: {type(e).__name__}")
        return False
    if not items:
        if last_try:
            db.log_run(con, ts, name, False, error="0 Inserate gefunden – Seitenlayout geändert?")
            con.commit()
        print("  WARNUNG: keine Inserate gefunden")
        return False

    seeding = db.source_count(con, name) == 0
    new = changed = push_fail = 0
    seed_alarms: list[dict] = []
    retry: list[dict] = []  # Inserate, deren Push noch aussteht
    seen: set[str] = set()

    for it in items:
        lid = f"{name}:{it['ext_id']}"
        seen.add(lid)
        it.update(id=lid, source=name)
        row = db.get(con, lid)

        if row is None:  # ---------- neues Inserat
            if budget[0] > 0:
                budget[0] -= 1
                try:
                    merge_detail(it, mod.fetch_detail(http, it))
                except Exception as e:
                    print(f"  Detailseite fehlgeschlagen ({it['url']}): {e}")
            classify(it)
            hits = alarm.check(it, terms)
            it["alarm"] = int(bool(hits))
            it["alarm_terms"] = ", ".join(hits) or None
            db.insert(con, it, ts)
            new += 1
            print(f"  NEU {'🚨 ' if hits else ''}{it.get('muster') or '?':<16} {it.get('price_text') or '':<14} {it['title'][:60]}")
            if seeding:
                db.update(con, lid, {"notified": SILENT})
                if hits and wants_push(it, cfg):
                    seed_alarms.append(it)
            elif wants_push(it, cfg) and (hits or cfg["benachrichtigen_bei"].get("neues_inserat", True)):
                if notify.new_listing(it, hits, cfg, dry_run=args.dry_run, watched=is_watched(it, cfg)) or args.dry_run:
                    db.update(con, lid, {"notified": 2 if hits else 1})
                else:
                    push_fail += 1  # bleibt notified=0 -> wird im naechsten Lauf erneut versucht
            continue

        # ---------- bekanntes Inserat
        upd: dict = {"last_seen": ts}
        if not row["active"]:
            upd.update(active=1, removed_at=None)
        if it.get("title") and it["title"] != row["title"] and not row["detail_fetched"]:
            upd["title"] = it["title"]
        if it.get("price") is not None and row["price"] is not None and abs(it["price"] - row["price"]) >= 1:
            pe = price_eur(it["price"], it.get("currency") or row["currency"] or "EUR")
            upd.update(price=it["price"], price_text=it.get("price_text"), currency=it.get("currency"), price_eur=pe)
            db.add_price(con, lid, ts, it["price"], it.get("currency"), pe)
            changed += 1
            full = {**dict(row), **upd}
            print(f"  PREIS {row['price']:.0f} -> {it['price']:.0f}  {row['title'][:60]}")
            # Korrektur eines Platzhalter-/Tippfehlerpreises (z. B. 275 -> 275.000) ist keine echte Preisaenderung
            correction = min(row["price"], it["price"]) < 200 or max(row["price"], it["price"]) / max(min(row["price"], it["price"]), 1) > 20
            if cfg["benachrichtigen_bei"].get("preisaenderung", True) and wants_push(full, cfg) and not correction:
                notify.price_change(full, row["price"], cfg, dry_run=args.dry_run)
        elif it.get("price") is not None and row["price"] is None:
            upd.update(price=it["price"], price_text=it.get("price_text"),
                       price_eur=price_eur(it["price"], it.get("currency") or "EUR"))

        # Push nachholen, falls er beim Fund fehlgeschlagen ist (nur fuer Inserate der letzten 3 Tage)
        if (row["notified"] == 0 and not args.dry_run and row["first_seen"] >= _days_ago(3)
                and wants_push(dict(row), cfg) and (row["alarm"] or cfg["benachrichtigen_bei"].get("neues_inserat", True))):
            retry.append({**dict(row), **upd})

        # Detailseite nachholen, falls beim ersten Mal das Limit erreicht war
        if not row["detail_fetched"] and budget[0] > 0:
            budget[0] -= 1
            full = {**dict(row), **it, **upd, "details": json.loads(row["details"] or "{}")}
            try:
                merge_detail(full, mod.fetch_detail(http, full))
                classify(full)
                hits = alarm.check(full, terms)
                for k in ("title", "description", "details", "published", "location", "year", "hours",
                          "muster", "antrieb", "hersteller", "detail_fetched"):
                    upd[k] = full.get(k)
                upd["alarm"] = int(bool(hits))
                upd["alarm_terms"] = ", ".join(hits) or None
                if hits and row["notified"] in (0, 1) and wants_push(full, cfg):
                    notify.new_listing(full, hits, cfg, dry_run=args.dry_run)
                    upd["notified"] = 2
            except Exception as e:
                print(f"  Detailseite fehlgeschlagen ({it['url']}): {e}")
        db.update(con, lid, upd)

    # ausstehende Pushes nachholen: Alarme einzeln, sonst bis 3 einzeln, darueber eine Sammelnachricht
    if retry:
        alarms = [r for r in retry if r.get("alarm")]
        normal = [r for r in retry if not r.get("alarm")]
        for r in alarms + (normal if len(normal) <= 3 else []):
            terms_hit = [t.strip() for t in (r.get("alarm_terms") or "").split(",") if t.strip()]
            if notify.new_listing(r, terms_hit, cfg, watched=is_watched(r, cfg)):
                db.update(con, r["id"], {"notified": 2 if terms_hit else 1})
            else:
                push_fail += 1
        if len(normal) > 3:
            lines = [f"• {r.get('muster') or '?'} – {notify._fmt_price(r)}: {(r.get('title') or '')[:50]}" for r in normal[:20]]
            if notify.send(f"{len(normal)} neue Inserate auf {name}", "\n".join(lines), priority=3, tags=["airplane"],
                           click=notify.DASHBOARD_URL or normal[0]["url"]):
                for r in normal:
                    db.update(con, r["id"], {"notified": 1})
            else:
                push_fail += 1

    # nicht mehr gelistete Inserate als entfernt markieren (verkauft / geloescht)
    gone = [r["id"] for r in con.execute("SELECT id FROM listings WHERE source = ? AND active = 1", (name,)) if r["id"] not in seen]
    for lid in gone:
        db.update(con, lid, {"active": 0, "removed_at": ts})
    print(f"  {len(items)} gefunden, {new} neu, {changed} Preisänderungen, {len(gone)} entfernt")
    if push_fail:
        print(f"  WARNUNG: {push_fail} Push-Nachrichten fehlgeschlagen")
    db.log_run(con, ts, name, True, len(items), new, changed, len(gone),
               error=f"{push_fail} Push-Nachrichten fehlgeschlagen" if push_fail else None)
    con.commit()

    if seeding:
        msg = f"{new} Inserate erstmals gespeichert. Ab jetzt wirst du bei neuen Inseraten benachrichtigt."
        if seed_alarms:
            msg += "\n\nBereits vorhanden mit Alarm-Begriff:\n" + "\n".join(
                f"• {a.get('muster') or '?'}: {a['title'][:60]} ({a.get('alarm_terms')})" for a in seed_alarms[:15])
        notify.send(f"Segelflugmarkt: {name} eingerichtet", msg, priority=4 if seed_alarms else 2,
                    tags=["white_check_mark"], click=notify.DASHBOARD_URL or None, dry_run=args.dry_run)
    return True


def _days_ago(n: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=n)).replace(microsecond=0).isoformat()


def reclassify_all(con, terms: list[str]) -> None:
    """Muster- und Alarm-Erkennung auf alle Inserate neu anwenden (z. B. nach Aenderung von muster.py
    oder der Alarm-Begriffe). Verschickt keine Nachrichten."""
    for r in con.execute("SELECT id, title, snippet, description, details FROM listings").fetchall():
        details = json.loads(r["details"] or "{}")
        muster, _, antrieb = muster_of(r["title"], details.get("_muster_hint"), details)
        hits = alarm.check({"title": r["title"], "snippet": r["snippet"], "description": r["description"],
                            "condition": details.get("_zustand")}, terms)
        con.execute("UPDATE listings SET muster = ?, antrieb = ?, alarm = ?, alarm_terms = ? WHERE id = ?",
                    (muster, antrieb, int(bool(hits)), ", ".join(hits) or None, r["id"]))
    con.commit()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="keine Push-Nachrichten senden")
    ap.add_argument("--only", help="nur diese Plattform, z. B. segelflug.de")
    ap.add_argument("--max-details", type=int, help="max. Detailseiten pro Lauf")
    ap.add_argument("--no-export", action="store_true")
    ap.add_argument("--test-push", action="store_true", help="nur eine Testnachricht senden")
    args = ap.parse_args(argv)
    if args.test_push:
        ok = notify.send("Segelflugmarkt Monitor: Test aus der Cloud",
                         "Diese Nachricht kommt direkt aus GitHub Actions. Neue Inserate und Alarme erreichen dich.",
                         priority=4, tags=["airplane", "white_check_mark"], click=notify.DASHBOARD_URL or None)
        print("Testnachricht gesendet" if ok else "Testnachricht FEHLGESCHLAGEN")
        return 0 if ok else 1

    cfg = load_config()
    con = db.connect()
    http = Http(cfg.get("pause_zwischen_abrufen_sekunden", 1.5))
    budget = [args.max_details if args.max_details is not None else cfg.get("max_detailabrufe_pro_lauf", 400)]
    todo = [m for m in SOURCES if (not args.only or m.NAME == args.only) and cfg["quellen"].get(m.NAME, True)]
    for pause in [0, *RETRY_PAUSES]:
        if pause:
            print(f"\nWarte {pause} s, dann erneut: {', '.join(m.NAME for m in todo)}")
            time.sleep(pause)
        last = pause == RETRY_PAUSES[-1]
        todo = [m for m in todo if not run_source(con, http, m, cfg, args, budget, last_try=last)]
        if not todo:
            break
    reclassify_all(con, cfg["alarm_begriffe"])
    if not args.no_export:
        export(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
