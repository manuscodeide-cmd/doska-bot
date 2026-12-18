# -*- coding: utf-8 -*-
# Эмблемы марок: simpleicons CDN -> mkimg/*.svg; фолбэк — сгенерированный SVG-бейдж
import json, re, os, subprocess, hashlib, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MKDIR = os.path.join(HERE, 'mkimg')
os.makedirs(MKDIR, exist_ok=True)

ALIAS = {'alfa':'Alfa Romeo','land':'Land Rover','rolls':'Rolls-Royce','rollsroyce':'Rolls-Royce','rolls-royce':'Rolls-Royce','cadilac':'Cadillac','mercedes':'Mercedes-Benz','mini':'Mini','mitsubithsi':'Mitsubishi','porshe':'Porsche','tayota':'Toyota','cadilas':'Cadillac','infinity':'Infiniti','laza':'Lada','gazel':'GAZ','dmc':'DMC','hummer':'Hummer','chevrolet':'Chevrolet','citroen':'Citroen','citroën':'Citroen','moskvich':'Moskvich','zaz':'ZAZ','luaz':'Luaz','uaz':'UAZ','gaz':'GAZ','lada':'Lada','ig':'IG','bike':'BIKE','snow':'Snow','motocross':'MotoCross','sherp':'Sherp','ducati':'Ducati','ktm':'KTM','yamaha':'Yamaha','suzuki':'Suzuki','kawasaki':'Kawasaki','harley':'Harley-Davidson','bmw':'BMW','audi':'Audi','volvo':'Volvo','peugeot':'Peugeot','jeep':'Jeep','honda':'Honda','ford':'Ford','volkswagen':'Volkswagen','daewoo':'Daewoo','kia':'KIA','skoda':'Skoda','renault':'Renault','mazda':'Mazda','toyota':'Toyota','nissan':'Nissan','subaru':'Subaru','lexus':'Lexus','mitsubishi':'Mitsubishi','saab':'Saab','tesla':'Tesla','bugatti':'Bugatti','mclaren':'McLaren','lamborghini':'Lamborghini','ferrari':'Ferrari','porsche':'Porsche','bentley':'Bentley','aston':'Aston Martin','acura':'Acura','hyundai':'Hyundai','noble':'Noble','pagani':'Pagani','koenigsegg':'Koenigsegg','austin':'Austin','zeekr':'Zeekr','w':'W'}

def car_make(n):
    w = (n or '').strip().split()[0].lower() if n else ''
    w = re.sub(r'[^a-zа-я0-9-]', '', w)
    if not w: return ''
    return ALIAS.get(w) or (w[:1].upper() + w[1:])

def make_slug(m):
    return re.sub(r'[^a-z0-9]+', '', m.lower())

# марки из нового car_db
s = open(os.path.join(HERE, 'car_db.js'), encoding='utf-8').read()
db = json.loads(s[s.index('{'):s.rindex('}') + 1])
makes = sorted({car_make(e['n']) for e in db.values() if e.get('n') and car_make(e['n'])})
print('makes:', len(makes))

# кандидаты simpleicons slug для марки
CAND = {
 'Mercedes-Benz': ['mercedesbenz','mercedes','dodge'], 'Alfa Romeo': ['alfaromeo','alfa-romeo'],
 'Land Rover': ['landrover','land-rover'], 'Rolls-Royce': ['rollsroyce','rolls-royce'],
 'Harley-Davidson': ['harley-davidson','harley'], 'Volkswagen': ['volkswagen','vw'],
 'KIA': ['kia'], 'Mini': ['mini','bmw'], 'Dodge': ['dodge','chrysler'],
 'Maybach': ['mercedesbenz','mercedes'], 'Chevrolet': ['chevrolet','gm'],
 'Citroen': ['citroen'], 'Skoda': ['skoda'], 'Renault': ['renault'],
 'Mitsubishi': ['mitsubishi'], 'Subaru': ['subaru'], 'Lexus': ['lexus','toyota'],
 'Infiniti': ['infiniti','nissan'], 'Nissan': ['nissan'], 'Mazda': ['mazda'],
 'Toyota': ['toyota'], 'Honda': ['honda'], 'Ford': ['ford'], 'Jeep': ['jeep','fca'],
 'Peugeot': ['peugeot','stellantis'], 'BMW': ['bmw'], 'Audi': ['audi','volkswagen'],
 'Volvo': ['volvo'], 'Porsche': ['porsche','volkswagen'], 'Tesla': ['tesla'],
 'Bugatti': ['bugatti'], 'Ferrari': ['ferrari'], 'Lamborghini': ['lamborghini'],
 'McLaren': ['mclaren'], 'Bentley': ['bentley','vw'], 'Koenigsegg': ['koenigsegg'],
 'Pagani': ['pagani'], 'Noble': ['noble'], 'Austin': ['austin','mg'],
 'Zeekr': ['zeekr'], 'Acura': ['acura','honda'], 'Hyundai': ['hyundai'],
 'Daewoo': ['daewoo'], 'Saab': ['saab','volkswagen'], 'Suzuki': ['suzuki'],
 'Yamaha': ['yamaha'], 'Kawasaki': ['kawasaki'], 'KTM': ['ktm'], 'Ducati': ['ducati'],
 'Hummer': ['hummer','gm'], 'Cadillac': ['cadillac','gm'], 'IG': [], 'Lada': [],
 'Luaz': [], 'UAZ': [], 'GAZ': [], 'ZAZ': [], 'Moskvich': [], 'DMC': [],
 'MotoCross': [], 'BIKE': [], 'Snow': [], 'Sherp': [], 'W': [],
}

FALLBACK_COLORS = ['#2563eb','#dc2626','#059669','#d97706','#7c3aed','#0891b2','#be123c','#4d7c0f']

def badge_svg(make):
    h = int(hashlib.md5(make.encode()).hexdigest(), 16)
    col = FALLBACK_COLORS[h % len(FALLBACK_COLORS)]
    letters = ''.join(w[0] for w in make.replace('-', ' ').split()[:2]).upper() or '?'
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            f'<rect width="64" height="64" rx="14" fill="{col}"/>'
            f'<text x="32" y="42" font-family="Arial,sans-serif" font-size="26" font-weight="700" fill="#fff" text-anchor="middle">{letters}</text></svg>')

mapping = {}
ok, fb = [], []
for m in makes:
    slug = make_slug(m)
    fn = slug + '.svg'
    got = False
    for cand in CAND.get(m, []) + [slug]:
        try:
            req = urllib.request.Request('https://cdn.simpleicons.org/' + cand, headers={'User-Agent': 'Mozilla/5.0'})
            data = urllib.request.urlopen(req, timeout=10).read()
            if data.startswith(b'<svg') and len(data) > 200:
                open(os.path.join(MKDIR, fn), 'wb').write(data)
                got = True; break
        except Exception:
            continue
    if not got:
        open(os.path.join(MKDIR, fn), 'w', encoding='utf-8').write(badge_svg(m))
        fb.append(m)
    mapping[m] = '/mkimg/' + fn
    (ok if got else fb).append(m) if got else None

# MAKE_IMG для index.html: ключ = make_slug(имя марки) как в JS
js = 'const MAKE_IMG=' + json.dumps({make_slug(k): v for k, v in mapping.items()}, ensure_ascii=False, separators=(',', ':')) + ';\n'
open(os.path.join(HERE, 'make_img.js'), 'w', encoding='utf-8').write(js)
print('downloaded:', len(ok), 'fallback:', len(set(fb)))
print('fallback makes:', sorted(set(fb)))
