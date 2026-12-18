# -*- coding: utf-8 -*-
# Раунд 4: worldvectorlogo CDN + icons8 для оставшихся марок
import json, re, os, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MKDIR = os.path.join(HERE, 'mkimg')
UA = {'User-Agent': 'Mozilla/5.0 (catalog-build)'}

def http(url, timeout=12):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None

# slug -> (wvl slugs, icons8 slugs)
TARGET = {
 'citron':    (['citroen','citroën'], ['citroen']),
 'daewoo':    (['daewoo'], ['daewoo']),
 'gaz':       (['gaz','gorkovsky-avtomobilny-zavod','gaz-avtomobil'], ['gaz']),
 'landrover': (['land-rover','land-rover-2','land-rover-automotive'], ['land-rover']),
 'luaz':      (['luaz','zaz-luaz'], ['luaz']),
 'moskvich':  (['moskvich','moskvitch','azlk'], ['moskvich']),
 'noble':     (['noble','noble-automotive','noble-m600'], []),
 'pagani':    (['pagani','pagani-automobili'], ['pagani']),
 'uaz':       (['uaz','uaz-469'], ['uaz']),
 'w':         (['w-company','w-motors','w-motors-2'], ['w-motors']),
 'zaz':       (['zaz','zaporozhets','zaz-968'], ['zaz']),
 'austin':    (['austin','austin-motor-company','austin-healey'], ['austin']),
}

def is_svg(d): return d and d[:200].lstrip().startswith(b'<svg') or (d and b'<svg' in d[:400])
def is_png(d): return d and d[:8] == b'\x89PNG\r\n\x1a\n'

made, failed = [], []
for slug, (wvls, i8s) in TARGET.items():
    got = None; ext = None; used = None
    for base in wvls:
        for i in range(1, 7):
            cand = f'{base}-{i}.svg' if not base.endswith('.svg') else base
            d = http('https://cdn.worldvectorlogo.com/logos/' + cand)
            if is_svg(d):
                got, ext, used = d, 'svg', cand; break
        if got: break
        d = http('https://cdn.worldvectorlogo.com/logos/' + base + '.svg')
        if is_svg(d):
            got, ext, used = d, 'svg', base + '.svg'; break
    if not got:
        for base in i8s:
            d = http(f'https://img.icons8.com/color/96/{base}.png')
            if is_png(d):
                got, ext, used = d, 'png', base + '.png'; break
    if got:
        p = os.path.join(MKDIR, slug + ('.svg' if ext == 'svg' else '.png'))
        open(p, 'wb').write(got)
        old = os.path.join(MKDIR, slug + ('.png' if ext == 'svg' else '.svg'))
        if os.path.exists(old): os.remove(old)
        made.append(f'{slug} <- {used}')
    else:
        failed.append(slug)

print('got:', len(made))
for m in made: print(' ', m)
print('failed:', failed)

# rebuild make_img.js
s = open(os.path.join(HERE, 'car_db.js'), encoding='utf-8').read()
db = json.loads(s[s.index('{'):s.rindex('}') + 1])
ALIAS = {'alfa':'Alfa Romeo','land':'Land Rover','rolls':'Rolls-Royce','rollsroyce':'Rolls-Royce','rolls-royce':'Rolls-Royce','cadilac':'Cadillac','mercedes':'Mercedes-Benz','mini':'Mini','mitsubithsi':'Mitsubishi','porshe':'Porsche','tayota':'Toyota','cadilas':'Cadillac','infinity':'Infiniti','laza':'Lada','gazel':'GAZ','dmc':'DMC','hummer':'Hummer','chevrolet':'Chevrolet','citroen':'Citroen','citroën':'Citroen','moskvich':'Moskvich','zaz':'ZAZ','luaz':'Luaz','uaz':'UAZ','gaz':'GAZ','lada':'Lada','ig':'IG','bike':'BIKE','snow':'Snow','motocross':'MotoCross','sherp':'Sherp','ducati':'Ducati','ktm':'KTM','yamaha':'Yamaha','suzuki':'Suzuki','kawasaki':'Kawasaki','harley':'Harley-Davidson','bmw':'BMW','audi':'Audi','volvo':'Volvo','peugeot':'Peugeot','jeep':'Jeep','honda':'Honda','ford':'Ford','volkswagen':'Volkswagen','daewoo':'Daewoo','kia':'KIA','skoda':'Skoda','renault':'Renault','mazda':'Mazda','toyota':'Toyota','nissan':'Nissan','subaru':'Subaru','lexus':'Lexus','mitsubishi':'Mitsubishi','saab':'Saab','tesla':'Tesla','bugatti':'Bugatti','mclaren':'McLaren','lamborghini':'Lamborghini','ferrari':'Ferrari','porsche':'Porsche','bentley':'Bentley','aston':'Aston Martin','acura':'Acura','hyundai':'Hyundai','noble':'Noble','pagani':'Pagani','koenigsegg':'Koenigsegg','austin':'Austin','zeekr':'Zeekr','w':'W'}
def car_make(n):
    w = (n or '').strip().split()[0].lower() if n else ''
    w = re.sub(r'[^a-zа-я0-9-]', '', w)
    return ALIAS.get(w) or (w[:1].upper() + w[1:] if w else '')
def make_slug(m): return re.sub(r'[^a-z0-9]+', '', m.lower())
makes = sorted({car_make(e['n']) for e in db.values() if e.get('n') and car_make(e['n'])})
mapping = {}
for m in makes:
    sl = make_slug(m)
    for ext in ('.svg', '.png'):
        if os.path.exists(os.path.join(MKDIR, sl + ext)):
            mapping[sl] = '/mkimg/' + sl + ext
            break
open(os.path.join(HERE, 'make_img.js'), 'w', encoding='utf-8').write(
    'const MAKE_IMG=' + json.dumps(mapping, ensure_ascii=False, separators=(',', ':')) + ';\n')
print('make_img.js:', len(mapping))
