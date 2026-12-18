# -*- coding: utf-8 -*-
# Раунд 3: поиск реальных эмблем через Commons API (file namespace)
import json, re, os, urllib.request, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
MKDIR = os.path.join(HERE, 'mkimg')
UA = {'User-Agent': 'Mozilla/5.0 (catalog-build)'}

def http(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None

Q = {
 'alfaromeo': 'Alfa Romeo logo', 'citron': 'Citroën logo', 'daewoo': 'Daewoo logo',
 'gaz': 'GAZ automobile logo', 'hummer': 'Hummer logo', 'landrover': 'Land Rover logo',
 'luaz': 'LuAZ logo', 'mercedesbenz': 'Mercedes-Benz logo', 'moskvich': 'Moskvich logo',
 'noble': 'Noble Automotive logo', 'pagani': 'Pagani logo', 'uaz': 'UAZ logo',
 'w': 'W Company automobile logo', 'zaz': 'ZAZ automobile logo', 'austin': 'Austin Motor Company logo',
}

def api_search(q):
    url = ('https://commons.wikimedia.org/w/api.php?action=query&list=search&format=json'
           '&srnamespace=6&srlimit=8&srsearch=' + urllib.parse.quote(q))
    data = http(url)
    if not data: return []
    try:
        return [x['title'] for x in json.loads(data)['query']['search']]
    except Exception:
        return []

def fetch_file(title):
    data = http('https://commons.wikimedia.org/wiki/Special:FilePath/' + urllib.parse.quote(title.replace('File:','',1)))
    if not data: return None, ''
    if data[:8] == b'\x89PNG\r\n\x1a\n': return data, 'png'
    if b'<svg' in data[:800]: return data, 'svg'
    return None, ''

made, failed = [], []
for slug, q in Q.items():
    titles = api_search(q)
    got = None; ext = None; used = None
    # предпочитаем svg, потом png; название с 'logo'
    cands = sorted(titles, key=lambda t: (0 if t.lower().endswith('.svg') else 1, 0 if 'logo' in t.lower() else 1))
    for t in cands[:5]:
        got, ext = fetch_file(t)
        if got:
            used = t; break
    if got:
        # удалить старый badge svg если качаем png
        p = os.path.join(MKDIR, slug + ('.svg' if ext=='svg' else '.png'))
        open(p, 'wb').write(got)
        if ext == 'png':
            old = os.path.join(MKDIR, slug + '.svg')
            if os.path.exists(old): os.remove(old)
        made.append(f'{slug} <- {used}')
    else:
        failed.append(slug + ' titles=' + str(titles[:3]))

print('got:', len(made))
for m in made: print(' ', m)
print('failed:', len(failed))
for f in failed: print(' ', f)
