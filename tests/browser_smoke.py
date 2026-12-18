"""Optional real Edge/Chromium smoke test; entirely isolated data and Telegram stub.

Run: python tests/browser_smoke.py (Windows Edge), or set EDGE_BINARY.
Uses the browser's DevTools protocol for test assertions, not a production bypass.
"""
import asyncio
import base64
import json
import os
import pathlib
import subprocess
import tempfile

import aiohttp
from test_e2e import bot, webapp, StubBot, init_data, ad_form, _fresh_bot


async def main():
    _fresh_bot()
    bot.init_db()
    stub = StubBot()
    port = 18791
    base = f'http://127.0.0.1:{port}'
    runner = await webapp.start(bot, stub, port)
    seller, buyer = 91001, 91002
    for uid in (seller, buyer):
        bot.q('INSERT INTO users(user_id,access,rules_accepted,first_seen,last_seen) VALUES(?,1,1,0,0)', (uid,))
    edge = os.getenv('EDGE_BINARY', r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
    profile = tempfile.TemporaryDirectory(prefix='kp-browser-')
    process = None
    try:
        async with aiohttp.ClientSession() as session:
            async def post(path, uid, **kwargs):
                async with session.post(base+path, headers={'X-Init-Data':init_data(uid)}, **kwargs) as resp:
                    result = await resp.json()
                    assert resp.status == 200, (path,resp.status,result)
                    return result
            await post('/api/profile',seller,json={'name':'Browser Test','game_nick':'Browser_Player','game_id':'33-44-55'})
            ad = await post('/api/ads',seller,data=ad_form(title='Browser smoke item'))
            ok,msg = await bot.approve_ad(stub,bot.get_ad(ad['id']),111)
            assert ok,msg
            await post('/api/offer',buyer,json={'id':ad['id'],'at_price':True})
            oid=bot.q('SELECT id FROM offers WHERE ad_id=?',(ad['id'],),'one')['id']
            await post('/api/offer/act',seller,json={'id':oid,'action':'accept'})
            process = subprocess.Popen([edge,'--headless=new','--disable-gpu','--no-first-run','--disable-extensions',
                '--remote-debugging-port=0','--user-data-dir='+profile.name,'about:blank'],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            fp=pathlib.Path(profile.name,'DevToolsActivePort')
            for _ in range(100):
                if fp.exists(): break
                await asyncio.sleep(.1)
            assert fp.exists(),'Edge DevTools did not start'
            debug_port=fp.read_text().splitlines()[0]
            async with session.get(f'http://127.0.0.1:{debug_port}/json/list') as resp:
                targets=await resp.json(content_type=None)
            target=next(t for t in targets if t['type']=='page')
            async with session.ws_connect(target['webSocketDebuggerUrl']) as ws:
                seq=0
                async def cdp(method,**params):
                    nonlocal seq
                    seq+=1; await ws.send_json({'id':seq,'method':method,'params':params})
                    while True:
                        msg=await ws.receive_json(timeout=30)
                        if msg.get('id')==seq:
                            assert 'error' not in msg,msg
                            return msg.get('result',{})
                async def evaluate(expression):
                    result=await cdp('Runtime.evaluate',expression=expression,returnByValue=True,awaitPromise=True)
                    assert 'exceptionDetails' not in result,result
                    return result['result'].get('value')
                async def until(expression, timeout=15):
                    for _ in range(timeout*10):
                        if await evaluate(expression): return
                        await asyncio.sleep(.1)
                    raise AssertionError('Timed out: '+expression)
                await cdp('Page.enable')
                await cdp('Network.enable')
                await cdp('Network.setBlockedURLs',urls=['https://telegram.org/*','https://fonts.googleapis.com/*','https://fonts.gstatic.com/*'])
                init=json.dumps(init_data(seller))
                await cdp('Page.addScriptToEvaluateOnNewDocument',source='''window.__errors=[];
                 addEventListener('error',e=>{if(e.message)window.__errors.push(e.message)});
                 addEventListener('unhandledrejection',e=>window.__errors.push(String(e.reason)));
                 window.Telegram={WebApp:{initData:'''+init+''',initDataUnsafe:{user:{username:'tester'}},ready(){},expand(){},BackButton:{show(){},hide(){},onClick(){}},showConfirm(m,cb){cb(true)}}};''')
                await cdp('Emulation.setDeviceMetricsOverride',width=390,height=844,deviceScaleFactor=1,mobile=True)
                await cdp('Page.navigate',url=base)
                await until("typeof S!=='undefined' && S.loaded && !document.getElementById('splash')")
                assert await evaluate("document.querySelectorAll('.tile').length>=1")
                screenshot_dir=os.getenv('KP_SCREENSHOT_DIR')
                async def screenshot(name):
                    if screenshot_dir:
                        path=pathlib.Path(screenshot_dir,name)
                        path.write_bytes(base64.b64decode((await cdp('Page.captureScreenshot',format='png'))['data']))
                await screenshot('feed.png')
                await evaluate("document.querySelector('.theme-btn').click()")
                await until("document.querySelectorAll('.theme-choice').length===6")
                for i,name in enumerate(('light','dark','minimal','premium','mint','violet')):
                    await evaluate(f"document.querySelectorAll('.theme-choice')[{i}].click()")
                    await until(f"document.documentElement.dataset.theme==='{name}' && !document.querySelector('.theme-choice').disabled")
                    assert bot.q('SELECT theme FROM users WHERE user_id=?',(seller,),'one')['theme']==name
                await evaluate("document.querySelectorAll('.theme-choice')[3].click()")
                await until("document.documentElement.dataset.theme==='premium' && !document.querySelector('.theme-choice').disabled")
                assert bot.q('SELECT theme FROM users WHERE user_id=?',(seller,),'one')['theme']=='premium'
                await asyncio.sleep(.35)
                await screenshot('themes.png')
                await cdp('Page.navigate',url=base)
                await until("typeof S!=='undefined' && S.loaded && document.documentElement.dataset.theme==='premium'")
                await until("!document.getElementById('splash')")
                await evaluate("Array.from(document.querySelectorAll('.nav button')).find(b=>b.textContent==='Сделки').click()")
                await until("document.querySelectorAll('.deal-card').length===1")
                await evaluate("document.querySelector('.sheet .top button').click()")
                await asyncio.sleep(.35)
                await evaluate("go('mine')")
                await until("Array.from(document.querySelectorAll('.pf-link')).some(b=>b.textContent.includes('Мои сделки'))")
                await evaluate("Array.from(document.querySelectorAll('.pf-link')).find(b=>b.textContent.includes('Мои сделки')).click()")
                await until("document.querySelectorAll('.deal-card').length===1")
                await asyncio.sleep(.35)
                await screenshot('deals.png')
                for w,h in [(320,640),(390,844),(768,1024),(1440,900)]:
                    await cdp('Emulation.setDeviceMetricsOverride',width=w,height=h,deviceScaleFactor=1,mobile=w<768)
                    await asyncio.sleep(.15)
                    layout=await evaluate("""({width:innerWidth,doc:document.documentElement.scrollWidth,sheet:document.querySelector('.sheet').scrollWidth,client:document.querySelector('.sheet').clientWidth})""")
                    assert layout['doc']<=layout['width']+1 and layout['sheet']<=layout['client']+1,layout
                    print(f'{w}x{h}: layout OK')
                await evaluate("document.querySelector('.deal-actions .btn').click()")
                await until("document.querySelector('.deal-status').textContent.includes('Передача')")
                assert bot.q('SELECT status FROM deals WHERE ad_id=?',(ad['id'],),'one')['status']=='handed_over'
                errors=await evaluate('window.__errors')
                assert not errors,errors
                print('Browser: theme, feed, real HTTP deal action, responsive layout and JS errors OK')
    finally:
        if process:
            process.terminate()
            try: process.wait(timeout=10)
            except subprocess.TimeoutExpired: process.kill()
        await runner.cleanup()
        try: profile.cleanup()
        except OSError: pass


if __name__=='__main__':
    asyncio.run(main())
