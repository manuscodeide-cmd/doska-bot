# -*- coding: utf-8 -*-
# Парсер wiki_*.txt -> car_db.js (CAR_DB) + car_img.js (CAR_IMG с наследованием фото)
import json, re, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))

def norm(s):
    s = (s or '').lower().replace('ё', 'е')
    return re.sub(r'\s+', ' ', re.sub(r'[^a-zа-я0-9]+', ' ', s)).strip()

def price_num(s):
    return int(re.sub(r'\D', '', s or '0') or 0)

SOURCES = [
    ('wiki_ekonom_raw.txt', 'Низкий класс', 0),
    ('wiki_sredniy_p1.txt', 'Средний класс', 0),
    ('wiki_sredniy_p2.txt', 'Средний класс', 0),
    ('wiki_premium_p1.txt', 'Премиум класс', 0),
    ('wiki_premium_p2.txt', 'Премиум класс', 0),
    ('wiki_moto.txt', '', 1),
]

FIELD_RES = [
    ('d', re.compile(r'Привод:\s*([^|]+)')),
    ('s', re.compile(r'Максимальная скорость:\s*([\d.,]+)\s*км/ч')),
    ('t', re.compile(r'Объем (?:бензобака|аккумулятора):\s*([\d.,]+%?|[\d.,]+\s*л\.?)')),
    ('f', re.compile(r'Тип топлива:\s*([^|]+)')),
    ('id', re.compile(r'ID транспорта:\s*(\d+)')),
]

# опечатки вики в названиях марок -> правильные
NAME_FIX = [
    (re.compile(r'\bPeugeout\b', re.I), 'Peugeot'),
    (re.compile(r'\bMitsubithsi\b', re.I), 'Mitsubishi'),
    (re.compile(r'\bPorshe\b', re.I), 'Porsche'),
    (re.compile(r'\bTayota\b', re.I), 'Toyota'),
    (re.compile(r'\bCadilas\b', re.I), 'Cadillac'),
    (re.compile(r'\bInfinity\b', re.I), 'Infiniti'),
    (re.compile(r'\bLaza\b', re.I), 'Lada'),
    (re.compile(r'\bRolls ?Royce\b', re.I), 'Rolls-Royce'),
]
def fix_name(n):
    for rx, rep in NAME_FIX:
        n = rx.sub(rep, n)
    return n

cars = []
for fn, cls, moto in SOURCES:
    path = os.path.join(HERE, fn)
    if not os.path.exists(path):
        print('skip missing', fn); continue
    raw = open(path, encoding='utf-8').read()
    st = raw.strip()
    if st.startswith('"'):
        try:
            raw = json.loads(st)  # overflow-файл: JSON-строка с \n и \" escapes
        except Exception:
            pass
    if raw.count('\\n') > raw.count('\n'):
        raw = raw.replace('\\n', '\n')
    lines = [l.strip() for l in raw.split('\n') if l.strip()]
    i = 0
    while i < len(lines):
        name = lines[i]
        if name.startswith('Цена:') or name.startswith('Страница') or name in ('Ассортимент',):
            i += 1; continue
        spec = lines[i + 1] if i + 1 < len(lines) and lines[i + 1].startswith('Цена:') else ''
        if spec:
            e = {'n': fix_name(name), 'c': cls, 'p': price_num(re.search(r'Цена:\s*([\d.]+)', spec).group(1) if re.search(r'Цена:\s*([\d.]+)', spec) else '0'),
                 'd': '', 's': '', 't': '', 'f': '', 'id': ''}
            for k, rx in FIELD_RES:
                m = rx.search(spec)
                if m: e[k] = m.group(1).strip()
            if moto: e['m'] = 1
            cars.append(e)
            i += 2
        else:
            i += 1

# дедуп по slug: одинаковые имена -> суффикс
db = {}
order = []
for e in cars:
    slug = norm(e['n'])
    base = slug
    n = 2
    while slug in db:
        e['n'] = e['n'] + ' (' + str(e['id'] or n) + ')'
        slug = norm(e['n'])
        n += 1
    db[slug] = e
    order.append(slug)

# t: нормализация '46 л' -> '46 л.'
for e in db.values():
    t = e['t']
    if t.endswith(' л'):
        e['t'] = t + '.'
    e['f'] = e['f'].strip()

# --- наследование фото: старый CAR_DB name -> CAR_IMG ---
old_db = {}
old_img = {}
try:
    s = open(os.path.join(HERE, 'car_db.js'), encoding='utf-8').read()
    old_db = json.loads(s[s.index('{'):s.rindex('}') + 1])
except Exception as ex:
    print('old car_db parse fail', ex)
try:
    s = open(os.path.join(HERE, 'car_img.js'), encoding='utf-8').read()
    old_img = json.loads(s[s.index('const CAR_IMG=') + len('const CAR_IMG='):s.index(';', s.index('const CAR_IMG='))])
except Exception as ex:
    print('old car_img parse fail', ex)

# name -> img
name2img = {}
for slug, e in old_db.items():
    img = old_img.get(slug)
    if img:
        name2img[norm(e.get('n', ''))] = img
        name2img.setdefault(norm(fix_name(e.get('n', ''))), img)  # старые имена с опечатками -> исправленные
for slug, img in old_img.items():
    name2img.setdefault(slug, img)

def tokens(s):
    return set(norm(s).split())

new_img = {}
missing = []
for slug, e in db.items():
    img = old_img.get(slug) or name2img.get(norm(e['n']))
    if not img:
        # fuzzy: старые машины с максимальным пересечением токенов
        best, bs = None, 0
        tt = tokens(e['n'])
        for on, oi in name2img.items():
            ot = tokens(on)
            if not tt or not ot: continue
            sc = len(tt & ot) / max(len(tt | ot), 1)
            # первый токен (марка) должен совпадать (с учётом опечаток вики)
            if norm(fix_name(e['n'])).split()[0:1] != fix_name(on).lower().split()[0:1]: continue
            if sc > bs: bs, best = sc, oi
        if best and bs >= 0.5:
            img = best
    if img:
        new_img[slug] = img
    else:
        missing.append(e['n'])

out_db = 'const CAR_DB=' + json.dumps(db, ensure_ascii=False, separators=(',', ':')) + ';\n'
open(os.path.join(HERE, 'car_db.js'), 'w', encoding='utf-8').write(out_db)
# car_img.js: заменяем только блок CAR_IMG, остальные const (CASE_IMG/SUB_IMG/BIZ_IMG) сохраняем
img_path = os.path.join(HERE, 'car_img.js')
old_txt = open(img_path, encoding='utf-8').read()
start = old_txt.index('const CAR_IMG=')
end = old_txt.index(';', start) + 1
new_img_js = 'const CAR_IMG=' + json.dumps(new_img, ensure_ascii=False, separators=(',', ':')) + ';'
open(img_path, 'w', encoding='utf-8').write(old_txt[:start] + new_img_js + old_txt[end:])
print('cars:', len(db), 'with photo:', len(new_img), 'missing:', len(missing))
print('missing sample:', missing[:25])
