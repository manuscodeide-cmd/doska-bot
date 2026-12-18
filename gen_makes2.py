# -*- coding: utf-8 -*-
# Реальные эмблемы марок с Wikimedia Commons (Special:FilePath)
# Для марок без реальной эмблемы оставляет существующий файл.
import json, re, os, urllib.request, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
MKDIR = os.path.join(HERE, 'mkimg')
os.makedirs(MKDIR, exist_ok=True)

# make_slug -> кандидаты имён файлов на Commons
CAND = {
 'alfaromeo': ['Alfa Romeo logo.svg','Alfa Romeo 2020 logo.svg','Alfa Romeo Automobiles logo.svg'],
 'audi': ['Audi logo.svg','Audi Logo.svg'],
 'austin': ['Austin Motor Company logo.svg','Austin logo.svg','Morris Austin logo.svg'],
 'bentley': ['Bentley Motors logo.svg','Bentley logo.svg'],
 'bmw': ['BMW logo.svg','BMW.svg'],
 'bugatti': ['Bugatti logo.svg','Bugatti Automobiles logo.svg'],
 'cadillac': ['Cadillac logo.svg','Cadillac Motor Car Division logo.svg'],
 'chevrolet': ['Chevrolet logo.svg','Chevrolet bowtie logo.svg'],
 'citron': ['Citroën logo.svg','Citroen logo.svg','Citroën 2020 logo.svg'],
 'daewoo': ['Daewoo logo.svg','Daewoo Motors logo.svg'],
 'dmc': ['DeLorean logo.svg','DeLorean Motor Company logo.svg'],
 'dodge': ['Dodge logo.svg','Dodge Ram logo.svg'],
 'ducati': ['Ducati logo.svg','Ducati Motor Holding logo.svg'],
 'ferrari': ['Ferrari logo.svg','Scuderia Ferrari logo.svg'],
 'ford': ['Ford logo.svg','Ford Motor Company logo.svg'],
 'gaz': ['GAZ logo.svg','Gorkovsky Avtomobilny Zavod logo.svg','GAZ-21 Volga logo.svg'],
 'harleydavidson': ['Harley-Davidson logo.svg','Harley Davidson logo.svg','Harley-Davidson Bar and Shield logo.svg'],
 'honda': ['Honda logo.svg','Honda Motor Co., Ltd. logo.svg'],
 'hummer': ['Hummer logo.svg','AM General Hummer logo.svg','GMC Hummer logo.svg'],
 'hyundai': ['Hyundai logo.svg','Hyundai Motor Company logo.svg'],
 'infiniti': ['Infiniti logo.svg','Infiniti Motor logo.svg'],
 'jeep': ['Jeep logo.svg','Jeep Brand logo.svg'],
 'kia': ['Kia logo.svg','Kia Corporation logo.svg'],
 'koenigsegg': ['Koenigsegg logo.svg','Koenigsegg Automotive logo.svg'],
 'ktm': ['KTM logo.svg','KTM Sportmotorcycle logo.svg'],
 'lada': ['Lada logo.svg','LADA logo.svg','AvtoVAZ logo.svg'],
 'lamborghini': ['Lamborghini logo.svg','Automobili Lamborghini logo.svg'],
 'landrover': ['Land Rover logo.svg','Land Rover Logo.svg','Land Rover 2013 logo.svg'],
 'lexus': ['Lexus logo.svg','Lexus division logo.svg'],
 'luaz': ['LuAZ logo.svg','ZAZ LuAZ logo.svg','LuAZ-969 logo.svg'],
 'maybach': ['Maybach logo.svg','Mercedes-Maybach logo.svg','Maybach Manufaktur logo.svg'],
 'mazda': ['Mazda logo.svg','Mazda Motor Corporation logo.svg'],
 'mclaren': ['McLaren logo.svg','McLaren Automotive logo.svg'],
 'mercedesbenz': ['Mercedes-Benz logo.svg','Mercedes-Benz Logo.svg','Mercedes-Benz 2010 logo.svg','Mercedes-Benz star logo.svg'],
 'mini': ['Mini logo.svg','Mini (BMW) logo.svg','MINI logo.svg'],
 'mitsubishi': ['Mitsubishi logo.svg','Mitsubishi Motors logo.svg'],
 'moskvich': ['Moskvich logo.svg','AZLK Moskvich logo.svg','Moskvitch logo.svg'],
 'nissan': ['Nissan logo.svg','Nissan Motor Co., Ltd. logo.svg'],
 'noble': ['Noble Automotive logo.svg','Noble M600 logo.svg'],
 'pagani': ['Pagani logo.svg','Pagani Automobili logo.svg','Pagani Automobili S.p.A. logo.svg'],
 'peugeot': ['Peugeot logo.svg','Peugeot Automobiles logo.svg'],
 'porsche': ['Porsche logo.svg','Porsche Automobil Holding logo.svg','Porsche crest logo.svg'],
 'renault': ['Renault logo.svg','Renault Group logo.svg'],
 'rollsroyce': ['Rolls-Royce logo.svg','Rolls-Royce Motor Cars logo.svg','Rolls-Royce Motor Cars Limited logo.svg'],
 'saab': ['Saab logo.svg','Saab Automobile logo.svg','Saab Automobile AB logo.svg'],
 'skoda': ['Škoda logo.svg','Skoda logo.svg','Škoda Auto logo.svg'],
 'subaru': ['Subaru logo.svg','Subaru Corporation logo.svg'],
 'suzuki': ['Suzuki logo.svg','Suzuki Motor Corporation logo.svg'],
 'tesla': ['Tesla Motors logo.svg','Tesla logo.svg','Tesla, Inc. logo.svg'],
 'toyota': ['Toyota logo.svg','Toyota Motor Corporation logo.svg'],
 'uaz': ['UAZ logo.svg','UAZ-469 logo.svg','Ulyanovsk Automobile Plant logo.svg'],
 'volkswagen': ['Volkswagen logo.svg','Volkswagen AG logo.svg','VW logo.svg'],
 'volvo': ['Volvo logo.svg','Volvo Cars logo.svg','Volvo Group logo.svg'],
 'yamaha': ['Yamaha logo.svg','Yamaha Motor Company logo.svg','Yamaha Motor logo.svg'],
 'zaz': ['ZAZ logo.svg','Zaporozhets logo.svg','ZAZ-965 logo.svg'],
 'zeekr': ['Zeekr logo.svg','Zeekr Automotive logo.svg'],
 'kawasaki': ['Kawasaki logo.svg','Kawasaki Heavy Industries logo.svg','Kawasaki Motor logo.svg'],
 'ducati': ['Ducati logo.svg'],
}

# slug -> реальное имя марки (для лога)
def fetch(fname):
    url = 'https://commons.wikimedia.org/wiki/Special:FilePath/' + urllib.parse.quote(fname)
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (catalog-build)'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read()
            ct = r.headers.get('Content-Type', '')
        if b'<svg' in data[:500] or 'svg' in ct:
            return data
    except Exception:
        return None
    return None

def norm_svg(data):
    # Commons SVG может быть огромным — оставляем как есть, object-fit справится
    return data

made, kept, failed = [], [], []
for slug, cands in CAND.items():
    fn = os.path.join(MKDIR, slug + '.svg')
    got = None
    for c in cands:
        got = fetch(c)
        if got:
            break
    if got:
        open(fn, 'wb').write(norm_svg(got))
        made.append(slug + ' <- ' + c)
    else:
        failed.append(slug)

print('replaced/added:', len(made))
for m in made: print(' ', m)
print('still fallback/missing:', len(failed), failed)
