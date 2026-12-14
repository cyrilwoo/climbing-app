"""
Firebase Cloud Function: Sync climbing app schedule to Google Calendar (teamlanovka@gmail.com)
Runs on schedule: 3x daily (6:30, 12:30, 18:30)

Reads CAL from GitHub source, reads Firestore data, syncs to Google Calendar.
"""

import functions_framework
import requests
import re
from datetime import datetime, timedelta
from google.cloud import firestore
import googleapiclient.discovery

# Firebase Firestore
db = firestore.Client()

# Google Calendar API
SCOPES = ['https://www.googleapis.com/auth/calendar']
CALENDAR_ID = 'teamlanovka@gmail.com'

# Sector definitions (from index.html CAL)
SECTORS_MON = {
    'L1': 'Převis + Bizár',
    'L2': 'Dole kout + Strop',
    'L3': 'Nový profil + nahoře kolmice',
    'L4': 'Hříbek',
    'L5': 'Dole kolmice + převis',
}

SECTORS_WED = {
    'D': 'Dětská',
    'P': 'Přední převis',
    'Z': 'Zadní převis',
    'K': 'Kolmice',
}


# ─── helpers ────────────────────────────────────────────────────────────────

def parse_cal_from_github():
    """Fetch index.html and parse CAL object"""
    try:
        resp = requests.get(
            'https://raw.githubusercontent.com/cyrilwoo/climbing-app/main/index.html',
            timeout=10
        )
        resp.raise_for_status()
        html = resp.text

        match = re.search(r"const CAL = \{(.*?)\n    \};", html, re.DOTALL)
        if not match:
            print("ERROR: CAL not found in index.html")
            return {}

        cal = {}
        for line in match.group(1).split('\n'):
            line = line.strip()
            if not line or line.startswith('//'):
                continue
            m = re.match(r"'(\d{4}-\d{2}-\d{2})':\s*\{(.*?)\}", line)
            if not m:
                continue
            week_id = m.group(1)
            fields_str = m.group(2)
            entry = {}
            for field in ['mon', 'wed', 'thu']:
                fm = re.search(rf"{field}:\s*([A-Z0-9]+)?", fields_str)
                if fm and fm.group(1):
                    entry[field] = fm.group(1)
            cal[week_id] = entry

        return cal

    except Exception as e:
        print(f"ERROR parsing CAL from GitHub: {e}")
        return {}


def get_calendar_service():
    return googleapiclient.discovery.build('calendar', 'v3')


def list_events_on_date(service, date_str):
    """List events on a date. Vrací None při chybě (fail-closed: volající NESMÍ
    při None nic vytvářet ani mazat — jinak by se na transientní API chybě
    naskládal duplikát / smazal špatný event)."""
    start = f"{date_str}T00:00:00Z"
    end   = f"{date_str}T23:59:59Z"
    try:
        result = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=start, timeMax=end,
            singleEvents=True, orderBy='startTime'
        ).execute()
        return result.get('items', [])
    except Exception as e:
        print(f"ERROR listing events on {date_str}: {e}")
        return None


def _matches(summary, prefix):
    """True jen pro eventy, které tenhle sync sám vyrábí — ne ruční eventy.
    Sync tituly: '{prefix} — …' (stavění), '{prefix} | …' (sundavání) nebo
    přesně '{prefix}' (Tělocvična). 'Lanovka otevřená' apod. se NEsmaže."""
    return summary == prefix or summary.startswith(prefix + ' — ') or summary.startswith(prefix + ' | ')


def find_events(events, prefix):
    """VŠECHNY shody (kvůli dedupu duplicit), ne jen první."""
    return [ev for ev in events if _matches(ev.get('summary', ''), prefix)]


def _delete(service, event_id):
    try:
        service.events().delete(calendarId=CALENDAR_ID, eventId=event_id).execute()
        return True
    except Exception as e:
        print(f"ERROR deleting {event_id}: {e}")
        return False


def _create(service, summary, date_str, start_time, end_time):
    try:
        event = {
            'summary': summary,
            'start': {'dateTime': f"{date_str}T{start_time}", 'timeZone': 'Europe/Prague'},
            'end':   {'dateTime': f"{date_str}T{end_time}",   'timeZone': 'Europe/Prague'},
            'colorId': '3',
            'reminders': {'useDefault': False},
        }
        service.events().insert(calendarId=CALENDAR_ID, body=event).execute()
        return True
    except Exception as e:
        print(f"ERROR creating '{summary}' on {date_str}: {e}")
        return False


def _update(service, event_id, summary):
    try:
        event = service.events().get(calendarId=CALENDAR_ID, eventId=event_id).execute()
        event['summary'] = summary
        service.events().update(calendarId=CALENDAR_ID, eventId=event_id, body=event).execute()
        return True
    except Exception as e:
        print(f"ERROR updating {event_id}: {e}")
        return False


def sync_event(service, prefix, date, title, start_time, end_time, stats):
    """
    Ensure an event with `prefix` on `date` matches `title`.
    If title is None → delete the event if it exists.
    Returns nothing; mutates stats dict.
    """
    events = list_events_on_date(service, date)
    if events is None:
        return  # listing selhal → fail-closed (nic nevytvářej/nemaž)
    matches = find_events(events, prefix)
    if title is None:
        for ev in matches:
            if _delete(service, ev['id']):
                stats['deleted'] += 1
    else:
        if matches:
            keep = matches[0]
            if keep.get('summary') != title:
                if _update(service, keep['id'], title):
                    stats['updated'] += 1
            for ev in matches[1:]:  # smaž duplicity (self-heal)
                if _delete(service, ev['id']):
                    stats['deleted'] += 1
        else:
            if _create(service, title, date, start_time, end_time):
                stats['created'] += 1


def clear_on_dates(service, prefix, *dates, stats):
    """Smaž VŠECHNY sync-eventy s `prefix` na daných datech (deduped vstup)."""
    for d in dict.fromkeys(d for d in dates if d):  # dedup, preserve order
        events = list_events_on_date(service, d)
        if events is None:
            continue  # fail-closed
        for ev in find_events(events, prefix):
            if _delete(service, ev['id']):
                stats['deleted'] += 1


def day_before(date_str):
    return (datetime.strptime(date_str, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')


def firestore_value(val):
    """Extract value from Firestore field (supports both REST dict wrappers and native Python SDK types)"""
    if val is None:
        return None
    if isinstance(val, list):
        return [firestore_value(v) for v in val]
    if isinstance(val, str):
        return None if val == '__NULL__' else val
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        if 'nullValue' in val:
            return None
        if 'stringValue' in val:
            v = val['stringValue']
            return None if v == '__NULL__' else v
        if 'arrayValue' in val:
            return [firestore_value(v) for v in val['arrayValue'].get('values', [])]
        if 'booleanValue' in val:
            return val['booleanValue']
        if 'mapValue' in val:
            fields = val['mapValue'].get('fields', {})
            return {k: firestore_value(v) for k, v in fields.items()}
    return val


# Rytmus lanových profilů — výchozí hodnoty = LANO_DEFAULT v index.html (start, rhythm).
# Appka je může změnit v panelu Lanové profily → doc settings/lano; sync ho načte na začátku běhu.
LANO_DEFAULT = {'start': '2026-11-23', 'rhythm': '2-1', 'shifts': []}


def load_lano_cfg():
    try:
        d = db.collection('settings').document('lano').get()
        v = d.to_dict() if d.exists else None
    except Exception:
        v = None
    cfg = dict(LANO_DEFAULT)
    if v and isinstance(v.get('profiles'), list):
        cfg.update({k: v[k] for k in ('start', 'rhythm') if v.get(k)})
        if isinstance(v.get('shifts'), list):
            cfg['shifts'] = v['shifts']
    return cfg


def has_lano_build(week_id, cfg=LANO_DEFAULT):
    """Od startu lanových profilů rytmus „2 týdny ano, 1 ne" (rhythm '2-1');
    jinak (a před startem) lano po 14 dnech. Červen: ref 2026-06-08 (8.6., 22.6.).
    Od července: ref 2026-07-13, aby lano padlo na letní Lanovka stavění
    (14.7., 28.7., 11.8., 25.8., 7.9. …). Před červnem 2026: každý Lanovka týden.
    (parita s hasLanoBuild v index.html)"""
    week_dt = datetime.strptime(week_id, '%Y-%m-%d')
    if cfg.get('rhythm') == '2-1':
        start = datetime.strptime(cfg['start'], '%Y-%m-%d')
        if week_dt >= start:
            return ((week_dt - start).days // 7) % 3 < 2
    if week_dt < datetime(2026, 6, 1):
        return True
    ref = datetime(2026, 6, 8) if week_dt < datetime(2026, 7, 1) else datetime(2026, 7, 13)
    return (week_dt - ref).days % 14 == 0


def thu_effective(cal_thu, override):
    """Tělocvična v týdnu: CAL kód (TG) přebije nepovinné pole thuSectorOverride z appky (Cyril 19. 11.):
    {isOff: true, ...} = zrušeno nebo přesunuto jinam → None; {sector, kind: 'move', from} = sem přesunuto → 'TG'.
    (parita s effThu v index.html; bez pole beze změny)"""
    if isinstance(override, dict):
        if override.get('isOff'):
            return None
        if override.get('sector'):
            return 'TG'
    return cal_thu


def lano_on(week_id, fw, cfg=LANO_DEFAULT):
    """Staví se ten týden lano? Pole monLanoSlotCount z nové appky přebíjí rozpis:
    1 = lano navíc i mimo rozpis, 0 = lano ten týden ubrané, chybí = podle has_lano_build.
    (parita s lanoOn v index.html; stará appka pole nezapisuje → chování beze změny)"""
    if week_id in (cfg.get('shifts') or []):   # Správa posunula jen lano → ten týden se nestaví
        return False
    # Akce lana z appky (Cyril 2. 12.): monLanoCancelled = zrušené; monLanoMove {to} = přesunuté jinam,
    # {from} = sem přesunuté (staví se i mimo rytmus). Bez polí beze změny.
    if firestore_value(fw.get('monLanoCancelled')) is True:
        return False
    # Do týdne, odkud lano odešlo (to), může přijít jiné (from) → přesun sem má přednost (Cyril 14. 12.).
    mv = firestore_value(fw.get('monLanoMove'))
    if isinstance(mv, dict) and mv.get('from'):
        return True
    if isinstance(mv, dict) and mv.get('to'):
        return False
    c = firestore_value(fw.get('monLanoSlotCount'))
    if isinstance(c, dict) and 'integerValue' in c:   # REST tvar
        c = int(c['integerValue'])
    if c == 1:
        return True
    if c == 0:
        return False
    return has_lano_build(week_id, cfg)


def format_setters(setters, lano=None):
    active = [s for s in (setters or []) if s and s != '__NULL__']
    parts = []
    if active:
        parts.append(', '.join(active))
    if lano and lano != '__NULL__':
        parts.append(f"lano: {lano}")
    return ' | '.join(parts) if parts else None


# ─── main sync ──────────────────────────────────────────────────────────────

@functions_framework.http
def sync_calendar(request):
    try:
        cal = parse_cal_from_github()
        if not cal:
            return "ERROR: Could not parse CAL", 500

        # Kanonické sekvence týdnů (kde se daná stěna staví) — pro výpočet rotace.
        LANOVKA_WEEKS = sorted([w for w in cal if cal[w].get('mon')])
        LIMIT_WEEKS   = sorted([w for w in cal if cal[w].get('wed')])

        # rotationShifts: seznam posunutých týdnů per stěna (doc rotation/state).
        try:
            rdoc = db.collection('rotation').document('state').get()
            rstate = rdoc.to_dict() or {}
        except Exception:
            rstate = {}
        shifts_lanovka = rstate.get('lanovka') or []
        shifts_limit   = rstate.get('limit') or []
        lano_cfg = load_lano_cfg()

        service = get_calendar_service()
        # Porovnávej KALENDÁŘNÍ dny (ne datetime s časem) — jinak (midnight − now)
        # floorem zaokrouhlí týden „přesně −7 dní" na −8 a vypadne podle denní doby.
        today = datetime.now().date()
        stats = {'created': 0, 'updated': 0, 'deleted': 0}

        weeks_to_sync = [
            wid for wid in sorted(cal.keys())
            if -7 <= (datetime.strptime(wid, '%Y-%m-%d').date() - today).days <= 130
        ]

        for week_id in weeks_to_sync:
            cal_entry = cal[week_id]

            # ── Firestore data ──────────────────────────────────────────────
            try:
                doc = db.collection('weeks').document(week_id).get()
                fw = doc.to_dict() or {}
            except:
                fw = {}

            mon_setters  = firestore_value(fw.get('monday'))          or []
            mon_lano     = firestore_value(fw.get('mondayLano'))
            wed_setters  = firestore_value(fw.get('wednesday'))        or []
            thu_setters  = firestore_value(fw.get('thursday'))         or []
            mon_sun      = firestore_value(fw.get('mondaySundavaci'))  or []
            wed_sun      = firestore_value(fw.get('wednesdaySundavaci')) or []
            mon_myti     = firestore_value(fw.get('mondayMyti'))
            mon_lano_sun = firestore_value(fw.get('mondayLanoSundavac'))   # sundávání lana — jeden člověk
            wed_myti     = firestore_value(fw.get('wednesdayMyti'))
            mon_cancelled = firestore_value(fw.get('_monCancelled'))
            wed_cancelled = firestore_value(fw.get('_wedCancelled'))
            mon_shifted   = firestore_value(fw.get('_monShifted'))
            wed_shifted   = firestore_value(fw.get('_wedShifted'))

            week_dt = datetime.strptime(week_id, '%Y-%m-%d')

            # ── Efektivní sektor (replikuje effSector v index.html) ──────────
            # Priorita: per-week override (Nahradit/Smazat/legacy pin)
            #   → shift-list (Volný) → výpočet z CAL sekvence posunutý o shifty.
            def resolve_sector(venue, override_field, sector_dict, seq, shift_list):
                """venue: 'mon'|'wed'. Vrací (sector_name, is_off)."""
                override = firestore_value(fw.get(override_field))
                if isinstance(override, dict) and (override.get('isOff') or override.get('sector')):
                    if override.get('isOff'):
                        return None, True
                    sec = override.get('sector')  # override ukládá NÁZEV
                    return (sec, False) if sec else (None, False)
                if week_id in shift_list:
                    return None, True  # posunutý týden = Volný
                if week_id in seq:
                    i = seq.index(week_id)
                    before = sum(1 for s in shift_list if s < week_id)
                    src = seq[max(0, i - before)]
                else:
                    src = week_id
                code = cal.get(src, {}).get(venue)
                if code and code not in ('V', 'M'):
                    return sector_dict.get(code), False
                return None, (code == 'V')

            mon_sector, mon_is_off = resolve_sector(
                'mon', 'monSectorOverride', SECTORS_MON, LANOVKA_WEEKS, shifts_lanovka)
            wed_sector, wed_is_off = resolve_sector(
                'wed', 'wedSectorOverride', SECTORS_WED, LIMIT_WEEKS, shifts_limit)
            thu_code = thu_effective(cal_entry.get('thu'), firestore_value(fw.get('thuSectorOverride')))

            # ── Effective dates ─────────────────────────────────────────────
            # Pomocná pole _monDate/_wedDate/_thuDate se ZÁMĚRNĚ NEČTOU.
            # Je to odvozená (duplicitní) informace `override ?? default`, kterou do
            # DB zapisuje klient. Stačí jeden klient s načtenou STAROU verzí appky
            # (tab/tablet otevřený od jara, před přechodem na zářijový rozvrh) —
            # při flushi přepíše _*Date starými offsety (Po/St) a sync pak založí
            # event na špatný den, přestože appka i tady počítají správně.
            # Jediný skutečný zdroj pravdy je week_id + explicitní *DateOverride;
            # default si spočítáme sami hned pod tím.
            raw_mon = firestore_value(fw.get('monDateOverride'))
            raw_wed = firestore_value(fw.get('wedDateOverride'))
            raw_thu = firestore_value(fw.get('thuDateOverride'))

            # Od září 2026 se mění rozvrh: Lanovka úterý (+1), Limit vždy čtvrtek (+3).
            # (parita s isNewSchedule/lanovkaOffset/limitOffset v index.html)
            new_schedule = week_dt.year > 2026 or (week_dt.year == 2026 and week_dt.month >= 9)
            mon_default = (week_dt + timedelta(days=1 if new_schedule else 0)).strftime('%Y-%m-%d')
            mon_date = raw_mon if raw_mon else mon_default
            # Dětská čtvrtek (+3); od září vše čtvrtek (+3); jinak středa (+2) — dle EFEKTIVNÍHO sektoru
            wed_default = (week_dt + timedelta(days=3 if (new_schedule or wed_sector == 'Dětská') else 2)).strftime('%Y-%m-%d')
            wed_date = raw_wed if raw_wed else wed_default
            # Tělocvična: od září 2026 v PÁTEK (+4), předtím čtvrtek (+3).
            # (parita s gymOffset v index.html)
            thu_default = (week_dt + timedelta(days=4 if new_schedule else 3)).strftime('%Y-%m-%d')
            thu_date = raw_thu if raw_thu else thu_default

            # ── LANOVKA ─────────────────────────────────────────────────────
            lanovka_active = mon_sector and not mon_is_off and not (mon_cancelled or mon_shifted)
            # Lano má vlastní rytmus: když se bouldry posunou nebo zruší, lano se staví i tak
            # (Cyril 17. 11.). Jen v týdnu, kdy Lanovka v kalendáři vůbec staví (ne V/M).
            # (parita s lanoWeek v index.html)
            lano_alone = (not lanovka_active and cal_entry.get('mon') not in (None, 'V', 'M')
                          and lano_on(week_id, fw, lano_cfg))

            if lanovka_active or lano_alone:
                # Lano se staví jen v určené týdny (rytmus z settings/lano),
                # pokud Správa lano pro týden nepřidala / neubrala (monLanoSlotCount) nebo neposunula.
                # V „no-lano" týdnech ignorujeme případný mondayLano ze starých dat.
                lano_for_title = mon_lano if lano_on(week_id, fw, lano_cfg) else None
                if lano_alone:
                    setters_str = format_setters([], lano_for_title)
                    title = "Lanovka — jen lano"
                else:
                    setters_str = format_setters(mon_setters, lano_for_title)
                    title = f"Lanovka — {mon_sector}"
                if setters_str:
                    title += f" | {setters_str}"

                # Smaž stale Lanovka eventy na VŠECH možných default pozicích kromě
                # skutečného mon_date: pondělí (+0 = week_id) i úterý (+1, od září).
                # (symetrické s Limit větví; bez toho posunutý zářijový build nechá duplikát)
                mon_tue = (week_dt + timedelta(days=1)).strftime('%Y-%m-%d')
                for d in {week_id, mon_default, mon_tue}:
                    if d != mon_date:
                        clear_on_dates(service, 'Lanovka', d, stats=stats)

                sync_event(service, 'Lanovka', mon_date, title, '07:15:00', '15:00:00', stats)

                # Sundavání — smaž stale na den-před všemi default pozicemi kromě aktuální
                sun = day_before(mon_date)
                for old in {day_before(week_id), day_before(mon_default), day_before(mon_tue)}:
                    if old != sun:
                        clear_on_dates(service, 'Sundavání Lanovka', old, stats=stats)

                lano_sun = mon_lano_sun if lano_on(week_id, fw, lano_cfg) and mon_lano_sun not in (None, '__NULL__') else None
                if mon_sun or lano_sun:
                    s = format_setters(mon_sun)
                    sun_title = "Sundavání Lanovka" + (f" | {s}" if s else "")
                    if lano_sun:
                        sun_title += f" | lano: {lano_sun}"
                    if mon_myti:
                        sun_title += f" | mytí: {mon_myti}"
                    sync_event(service, 'Sundavání Lanovka', sun, sun_title, '20:00:00', '22:00:00', stats)
                else:
                    sync_event(service, 'Sundavání Lanovka', sun, None, '', '', stats)

            else:
                # No Lanovka — smaž event i sundavání na VŠECH možných pozicích
                # (pondělí +0, úterý +1 od září, plus override datum)
                mon_tue = (week_dt + timedelta(days=1)).strftime('%Y-%m-%d')
                clear_on_dates(service, 'Lanovka',
                               mon_date, week_id, mon_tue,
                               stats=stats)
                clear_on_dates(service, 'Sundavání Lanovka',
                               day_before(mon_date), day_before(week_id), day_before(mon_tue),
                               stats=stats)

            # ── LIMIT ───────────────────────────────────────────────────────
            limit_active = wed_sector and not wed_is_off and not (wed_cancelled or wed_shifted)

            if limit_active:
                setters_str = format_setters(wed_setters)
                title = f"Limit — {wed_sector}"
                if setters_str:
                    title += f" | {setters_str}"

                # Smaž stale Limit eventy na VŠECH možných default pozicích kromě
                # skutečného wed_date: středa (+2) i čtvrtek (+3). Pokryje i nesoulad
                # starého _wedDate (St +2) vs wed_default pro Dětskou (Čt +3).
                for d in {wed_default,
                          (week_dt + timedelta(days=2)).strftime('%Y-%m-%d'),
                          (week_dt + timedelta(days=3)).strftime('%Y-%m-%d')}:
                    if d != wed_date:
                        clear_on_dates(service, 'Limit', d, stats=stats)

                sync_event(service, 'Limit', wed_date, title, '07:15:00', '15:00:00', stats)

                # Sundavání — smaž stale na den-před všemi default pozicemi (St +2 i
                # Čt +3) kromě aktuální (symetrie s Lanovka větví; jinak orphan u
                # Dětské, když se staré _wedDate=St vs nové wed_default=Čt).
                sun = day_before(wed_date)
                for d in {wed_default,
                          (week_dt + timedelta(days=2)).strftime('%Y-%m-%d'),
                          (week_dt + timedelta(days=3)).strftime('%Y-%m-%d')}:
                    od = day_before(d)
                    if od != sun:
                        clear_on_dates(service, 'Sundavání Limit', od, stats=stats)

                if wed_sun:
                    s = format_setters(wed_sun)
                    sun_title = f"Sundavání Limit | {s}"
                    if wed_myti:
                        sun_title += f" | mytí: {wed_myti}"
                    sync_event(service, 'Sundavání Limit', sun, sun_title, '20:00:00', '22:00:00', stats)
                else:
                    sync_event(service, 'Sundavání Limit', sun, None, '', '', stats)

            else:
                # No Limit — delete at ALL possible positions
                # (overridden date, default +2, +3, and the old +2/+3 around week start)
                all_limit_dates = {
                    wed_date,
                    wed_default,
                    (week_dt + timedelta(days=2)).strftime('%Y-%m-%d'),
                    (week_dt + timedelta(days=3)).strftime('%Y-%m-%d'),
                }
                for d in all_limit_dates:
                    clear_on_dates(service, 'Limit', d, stats=stats)
                    clear_on_dates(service, 'Sundavání Limit', day_before(d), stats=stats)

            # ── TĚLOCVIČNA ──────────────────────────────────────────────────
            # Možné pozice: čtvrtek (+3, starý rozvrh) i pátek (+4, od září 2026).
            thu_thu = (week_dt + timedelta(days=3)).strftime('%Y-%m-%d')
            thu_fri = (week_dt + timedelta(days=4)).strftime('%Y-%m-%d')
            if thu_code:
                setters_str = format_setters(thu_setters)
                title = "Tělocvična"
                if setters_str:
                    title += f" | {setters_str}"

                # Smaž stale na VŠECH pozicích kromě aktuální (pokrývá přesun Čt→Pá).
                for d in {thu_thu, thu_fri, thu_default}:
                    if d != thu_date:
                        clear_on_dates(service, 'Tělocvična', d, stats=stats)

                sync_event(service, 'Tělocvična', thu_date, title, '08:00:00', '12:00:00', stats)
            else:
                # Žádná Tělocvična — smaž na všech možných pozicích (Čt +3 i Pá +4).
                clear_on_dates(service, 'Tělocvična', thu_date, thu_default, thu_thu, thu_fri, stats=stats)

        result = f"✓ Sync completed: created={stats['created']}, updated={stats['updated']}, deleted={stats['deleted']}"
        print(result)
        return result, 200

    except Exception as e:
        print(f"FATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        return f"ERROR: {e}", 500
