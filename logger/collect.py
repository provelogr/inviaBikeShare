#!/usr/bin/env python3
"""Logger fuer den Stationsbestand von invia BikeShare (Chur und Umgebung).

Holt den aktuellen Bestand aller Stationen im Raum Chur - Landquart aus einem oeffentlichen GBFS-Feed
und schreibt nur Aenderungen in CSV-Dateien (spart Platz, bleibt aber exakt):

  data/bestand-JJJJ-MM.csv   eine Zeile pro Aenderung an einer Station; am Monatsanfang zusaetzlich der Ausgangsbestand
                             aller Stationen (damit jede Monatsdatei fuer sich auswertbar ist)
  data/lauf-JJJJ-MM.csv      etwa stuendlich eine Zeile (Lebenszeichen, damit Luecken erkennbar sind)
  data/stationen.csv         Stammdaten der Stationen (Name, Koordinaten, Kapazitaet)
  data/state.json            letzter bekannter Stand (fuer den Vergleich beim naechsten Lauf)
  data/diagnose.txt          nur wenn kein Feed erreichbar war: was versucht wurde und was zurueckkam

Nur Standardbibliothek, laeuft mit jedem Python 3.8+. Alle Zeiten in UTC.
Einstellungen ueber Umgebungsvariablen (alle optional):
  GBFS_URL   eine oder mehrere Discovery-URLs (gbfs.json), durch Komma getrennt, werden zuerst probiert
  BBOX       lat_min,lon_min,lat_max,lon_max (Standard: Raum Chur - Landquart - Felsberg - Passugg)
  NUR_GBFS_URL  1 = keine Ersatzquellen, nur GBFS_URL verwenden
  ID_PREFIX  nur Stationen, deren ID so beginnt (Standard: nextbike, damit Carsharing-Autos aus dem nationalen
             Sammel-Feed wegfallen); gibt es zu wenige solche Stationen, wird nicht gefiltert
  DATA_DIR   Ausgabeordner (Standard: data)
  LOGGER_NOW Zeitstempel fuer Tests (ISO, z. B. 2026-12-02T10:00:00Z)
"""
import csv
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

UA = 'inviaBikeShare-logger/1.0 (+https://github.com/provelogr/inviaBikeShare)'
DATA = os.environ.get('DATA_DIR', 'data')
BBOX = tuple(float(x) for x in os.environ.get('BBOX', '46.78,9.42,47.05,9.66').split(','))
ID_PREFIX = os.environ.get('ID_PREFIX', 'nextbike')
MIN_STATIONS = 8            # so viele Stationen muessen im Suchgebiet liegen, damit der Feed als richtig gilt
HEARTBEAT_MIN = 55          # Minuten zwischen zwei Lebenszeichen
CANDIDATES = [
    'https://sharedmobility.ch/gbfs.json',      # nationaler Sammel-Feed, funktioniert (Test vom 02.12.2026)
    'https://sharedmobility.ch/v2/gbfs',
    'https://gbfs.nextbike.net/maps/gbfs/v2/nextbike_ch/gbfs.json',
]
DIAG = []


def now_utc():
    v = os.environ.get('LOGGER_NOW')
    if v:
        return datetime.datetime.strptime(v, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def get_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
            return json.loads(raw.decode('utf-8'))
        except urllib.error.HTTPError as e:
            last = 'HTTP %s' % e.code
            snippet = ''
            try:
                snippet = e.read(300).decode('utf-8', 'replace')
            except Exception:
                pass
            if snippet:
                last += ' ' + snippet.replace('\n', ' ')
            if e.code in (400, 401, 403, 404, 410):
                break
        except Exception as e:  # Netz, Zeitueberschreitung, kaputtes JSON
            last = '%s: %s' % (type(e).__name__, e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(last or 'unbekannter Fehler')


def feed_map(disc):
    """GBFS-Discovery (v2: Sprache -> feeds, v3: direkt feeds) in {feedname: url} umwandeln."""
    data = disc.get('data', disc)
    feeds = None
    if isinstance(data.get('feeds'), list):
        feeds = data['feeds']
    else:
        langs = [k for k, v in data.items() if isinstance(v, dict) and isinstance(v.get('feeds'), list)]
        for pref in ('de', 'en', 'fr', 'it'):
            if pref in langs:
                feeds = data[pref]['feeds']
                break
        if feeds is None and langs:
            feeds = data[langs[0]]['feeds']
    out = {}
    for f in feeds or []:
        if f.get('name') and f.get('url'):
            out[f['name']] = f['url']
    return out


def text(v):
    """Name kann ein String (GBFS 2) oder eine Liste von {text, language} (GBFS 3) sein."""
    if isinstance(v, list):
        for e in v:
            if isinstance(e, dict) and e.get('text'):
                return str(e['text'])
        return ''
    return '' if v is None else str(v)


def inside(lat, lon):
    return BBOX[0] <= lat <= BBOX[2] and BBOX[1] <= lon <= BBOX[3]


def stations_in_area(info):
    out = {}
    for s in (info.get('data', {}) or {}).get('stations', []) or []:
        try:
            lat, lon = float(s['lat']), float(s['lon'])
        except (KeyError, TypeError, ValueError):
            continue
        if inside(lat, lon):
            out[str(s['station_id'])] = dict(name=text(s.get('name')), lat=lat, lon=lon, capacity=s.get('capacity', ''))
    return out


def type_codes(feeds):
    """vehicle_type_id -> V (Velo), E (E-Bike), C (Cargo), falls der Feed vehicle_types liefert."""
    codes = {}
    url = feeds.get('vehicle_types')
    if not url:
        return codes
    try:
        vt = get_json(url, tries=2)
    except Exception:
        return codes
    for t in (vt.get('data', {}) or {}).get('vehicle_types', []) or []:
        prop = str(t.get('propulsion_type', '')).lower()
        form = str(t.get('form_factor', '')).lower()
        name = (text(t.get('name')) or '').lower()
        if 'cargo' in form or 'cargo' in name or 'lastenvelo' in name:
            c = 'C'
        elif prop.startswith('electric') or 'e-bike' in name or 'ebike' in name:
            c = 'E'
        else:
            c = 'V'
        codes[str(t.get('vehicle_type_id'))] = c
    return codes


def fetch_source(disc_url):
    """Ein Feed komplett holen. Gibt (stationen, status, codes) zurueck oder wirft einen Fehler."""
    feeds = feed_map(get_json(disc_url))
    if 'station_information' not in feeds or 'station_status' not in feeds:
        raise RuntimeError('Discovery ohne station_information/station_status, gefunden: %s' % sorted(feeds))
    st = stations_in_area(get_json(feeds['station_information']))
    if ID_PREFIX:
        only = {k: v for k, v in st.items() if k.startswith(ID_PREFIX)}
        if len(only) >= MIN_STATIONS:
            st = only
    if len(st) < MIN_STATIONS:
        raise RuntimeError('nur %d Stationen im Suchgebiet %s (erwartet mindestens %d)' % (len(st), BBOX, MIN_STATIONS))
    status = {}
    for s in (get_json(feeds['station_status']).get('data', {}) or {}).get('stations', []) or []:
        sid = str(s.get('station_id'))
        if sid in st:
            status[sid] = s
    return st, status, type_codes(feeds)


def types_text(s, codes):
    vt = s.get('vehicle_types_available')
    if not isinstance(vt, list) or not vt:
        return ''
    agg = {}
    for e in vt:
        c = codes.get(str(e.get('vehicle_type_id')), 'T' + str(e.get('vehicle_type_id')))
        agg[c] = agg.get(c, 0) + int(e.get('count', 0) or 0)
    return ';'.join('%s:%d' % (k, agg[k]) for k in sorted(agg))


def flag(v):
    return '' if v is None else str(int(bool(v)))


def reported(s):
    v = s.get('last_reported')
    if isinstance(v, (int, float)) and v > 0:
        return iso(datetime.datetime.fromtimestamp(v, datetime.timezone.utc))
    return '' if v is None else str(v)


def append_rows(path, header, rows):
    if not rows:
        return
    new = not os.path.exists(path)
    with open(path, 'a', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def main():
    os.makedirs(DATA, exist_ok=True)
    now = now_utc()
    sp = os.path.join(DATA, 'state.json')
    state = {}
    if os.path.exists(sp):
        with open(sp, encoding='utf-8') as f:
            state = json.load(f)
    cands = [u.strip() for u in os.environ.get('GBFS_URL', '').split(',') if u.strip()]
    if os.environ.get('NUR_GBFS_URL') != '1':
        # Normalfall: bei Ausfall auf die zuletzt funktionierende Quelle und die Reservelisten ausweichen.
        # NUR_GBFS_URL=1: ausschliesslich GBFS_URL verwenden (fuer den Vergleich mit einer zweiten Quelle,
        # damit nie versehentlich Daten einer anderen Quelle im falschen Ordner landen).
        if state.get('source'):
            cands.append(state['source'])
        cands += CANDIDATES
    seen, got = set(), None
    for u in cands:
        if u in seen:
            continue
        seen.add(u)
        try:
            got = (u,) + fetch_source(u)
            break
        except Exception as e:
            DIAG.append('%s -> %s' % (u, e))
    dpath = os.path.join(DATA, 'diagnose.txt')
    if not got:
        with open(dpath, 'w', encoding='utf-8') as f:
            f.write('Kein Feed erreichbar am %s\nSuchgebiet: %s\n\n' % (iso(now), BBOX) + '\n'.join(DIAG) + '\n')
        print('FEHLER: kein Feed erreichbar, siehe %s' % dpath)
        return 0
    if os.path.exists(dpath):
        os.remove(dpath)
    src, stations, status, codes = got
    known = state.get('stations', {})
    month = now.strftime('%Y-%m')
    bpath = os.path.join(DATA, 'bestand-%s.csv' % month)
    lpath = os.path.join(DATA, 'lauf-%s.csv' % month)
    # Erste Abfrage in einem neuen Monat: Es gibt noch keine Monatsdatei. Dann wird von JEDER Station der aktuelle
    # Stand als Ausgangswert geschrieben, auch wenn er sich seit dem Vormonat nicht geaendert hat. Sonst fehlt
    # der Auswertung pro Monatsdatei bei ruhigen Stationen der Anfangsbestand.
    neuer_monat = not os.path.exists(bpath)
    rows, changes = [], 0
    for sid in sorted(stations, key=lambda k: stations[k]['name']):
        s = status.get(sid)
        if s is None:
            cur = None
        else:
            cur = [s.get('num_bikes_available', ''), s.get('num_docks_available', ''), types_text(s, codes),
                   flag(s.get('is_renting')), flag(s.get('is_returning')), stations[sid]['capacity']]
        if known.get(sid) == cur and not neuer_monat:
            continue
        changes += 1
        known[sid] = cur
        if cur is None:
            rows.append([iso(now), sid, stations[sid]['name'], '', '', '', '', '', '', '', 'fehlt'])
        else:
            rows.append([iso(now), sid, stations[sid]['name']] + cur + [reported(s), 'ok'])
    append_rows(bpath,
                ['abgefragt_utc', 'station_id', 'name', 'velos', 'freie_plaetze', 'typen', 'ausleihe_offen',
                 'rueckgabe_offen', 'kapazitaet', 'zuletzt_gemeldet_utc', 'status'], rows)
    last_hb = state.get('last_heartbeat')
    due = True
    if last_hb and os.path.exists(lpath):
        due = (now - datetime.datetime.strptime(last_hb, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
               ) >= datetime.timedelta(minutes=HEARTBEAT_MIN)
    if due:
        append_rows(lpath, ['abgefragt_utc', 'quelle', 'stationen_im_gebiet', 'stationen_mit_status'],
                    [[iso(now), src, len(stations), len(status)]])
        state['last_heartbeat'] = iso(now)
    # Stammdaten nur schreiben, wenn sie sich geaendert haben
    master = [[sid, stations[sid]['name'], stations[sid]['lat'], stations[sid]['lon'], stations[sid]['capacity']]
              for sid in sorted(stations, key=lambda k: stations[k]['name'])]
    mp = os.path.join(DATA, 'stationen.csv')
    old = None
    if os.path.exists(mp):
        with open(mp, newline='', encoding='utf-8') as f:
            old = [r for r in csv.reader(f)][1:]
    if old != [[str(c) for c in r] for r in master]:
        with open(mp, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['station_id', 'name', 'lat', 'lon', 'kapazitaet'])
            w.writerows(master)
    state.update(source=src, stations=known)
    with open(sp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    print('OK %s: %d Stationen im Gebiet, %d Aenderungen, Quelle %s' % (iso(now), len(stations), changes, src))
    return 0


if __name__ == '__main__':
    sys.exit(main())
