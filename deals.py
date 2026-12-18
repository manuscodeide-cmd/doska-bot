"""Persistent in-game transactions. No money or assets are moved by this service."""
import logging
import sqlite3
import time
from contextlib import contextmanager

from aiohttp import web


def migrate(B):
    B.q("""CREATE TABLE IF NOT EXISTS deals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, offer_id INTEGER NOT NULL UNIQUE,
        ad_id INTEGER NOT NULL, seller_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
        title TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount>0),
        status TEXT NOT NULL CHECK(status IN ('agreed','handed_over','completed','cancelled')),
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
    B.q("CREATE UNIQUE INDEX IF NOT EXISTS deals_one_open ON deals(ad_id) WHERE status IN ('agreed','handed_over')")
    B.q("CREATE INDEX IF NOT EXISTS deals_buyer ON deals(buyer_id,id)")
    B.q("CREATE INDEX IF NOT EXISTS deals_seller ON deals(seller_id,id)")
    B.q("""CREATE TABLE IF NOT EXISTS deal_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, deal_id INTEGER NOT NULL,
        actor_id INTEGER NOT NULL, status TEXT NOT NULL, ts INTEGER NOT NULL)""")
    B.q("CREATE INDEX IF NOT EXISTS deal_events_deal ON deal_events(deal_id,id)")


class DealError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


@contextmanager
def transaction(B):
    conn = sqlite3.connect(B.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('BEGIN IMMEDIATE')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


LABELS = {'agreed': 'Сделка согласована', 'handed_over': 'Продавец подтвердил передачу',
          'completed': 'Покупатель подтвердил получение', 'cancelled': 'Сделка отменена'}


def event(conn, deal_id, actor, status, target, ad_id, now):
    conn.execute('INSERT INTO deal_events(deal_id,actor_id,status,ts) VALUES(?,?,?,?)',
                 (deal_id, actor, status, now))
    conn.execute('INSERT INTO notifications(user_id,kind,title,text,link,ts,read) VALUES(?,?,?,?,?,?,0)',
                 (target, 'deal', LABELS[status], f'Сделка №{deal_id}. Откройте раздел «Мои сделки».',
                  '', now))


def accept(B, offer_id, seller):
    """Accept one offer and create exactly one deal atomically, including retry."""
    now = int(time.time())
    with transaction(B) as conn:
        row = conn.execute('''SELECT o.*, a.user_id AS seller, a.title, a.kind,
            a.status AS ad_status, a.expires_at FROM offers o JOIN ads a ON a.id=o.ad_id
            WHERE o.id=?''', (offer_id,)).fetchone()
        if not row or row['seller'] != seller:
            raise DealError('Нет доступа', 403)
        old = conn.execute('SELECT id FROM deals WHERE offer_id=?', (offer_id,)).fetchone()
        if old:
            return old['id'], False
        if row['status'] != 'new' or row['ad_status'] != 'active' or (row['expires_at'] and row['expires_at'] <= now):
            raise DealError('Предложение или объявление уже недоступно')
        if row['kind'] not in (None, '', 'sell'):
            raise DealError('Сделки доступны для объявлений о продаже')
        if conn.execute("SELECT 1 FROM deals WHERE ad_id=? AND status IN ('agreed','handed_over','completed')", (row['ad_id'],)).fetchone():
            raise DealError('По этому объявлению уже есть сделка')
        did = conn.execute('''INSERT INTO deals(offer_id,ad_id,seller_id,buyer_id,title,amount,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,'agreed',?,?)''', (offer_id,row['ad_id'],seller,row['buyer_id'],row['title'],row['amount'],now,now)).lastrowid
        conn.execute("UPDATE offers SET status='accepted',decided_ts=? WHERE id=?", (now,offer_id))
        conn.execute("UPDATE offers SET status='declined',decided_ts=? WHERE ad_id=? AND id<>? AND status='new'", (now,row['ad_id'],offer_id))
        event(conn,did,seller,'agreed',row['buyer_id'],row['ad_id'],now)
        return did, True


def transition(B, did, uid, action):
    now = int(time.time())
    with transaction(B) as conn:
        row = conn.execute('SELECT * FROM deals WHERE id=?', (did,)).fetchone()
        if not row or uid not in (row['seller_id'], row['buyer_id']):
            raise DealError('Сделка не найдена', 404)
        seller = uid == row['seller_id']
        target = row['buyer_id'] if seller else row['seller_id']
        prev = row['status']
        new = {'handover':'handed_over','confirm':'completed','cancel':'cancelled'}.get(action)
        if new == prev and (action == 'cancel' or (action == 'handover' and seller) or (action == 'confirm' and not seller)):
            return dict(row), False
        if not ((action == 'handover' and seller and prev == 'agreed') or
                (action == 'confirm' and not seller and prev == 'handed_over') or
                (action == 'cancel' and prev == 'agreed')):
            raise DealError('Действие недоступно в текущем статусе')
        conn.execute('UPDATE deals SET status=?,updated_at=? WHERE id=?', (new,now,did))
        if new == 'completed':
            conn.execute("UPDATE ads SET status='sold',buyer_id=?,sold_at=? WHERE id=? AND status IN ('active','expired')",
                         (row['buyer_id'],now,row['ad_id']))
            conn.execute('UPDATE users SET coins=COALESCE(coins,0)+20 WHERE user_id=?',(row['seller_id'],))
        event(conn,did,uid,new,target,row['ad_id'],now)
        result = dict(row); result.update(status=new,updated_at=now)
        return result, True


def routes(B, bot):
    def serialize(row, uid, admin=False):
        info = dict(row)
        info['title'] = B.dec(info['title']) or 'Объявление'
        info['role'] = 'seller' if uid == info['seller_id'] else 'buyer'
        info['history'] = B.q('SELECT status,ts FROM deal_events WHERE deal_id=? ORDER BY id', (info['id'],), 'all')
        if not admin:
            info.pop('seller_id'); info.pop('buyer_id')
        return info

    async def listing(request):
        uid = request['user']['id']; admin = request.path.startswith('/api/admin/')
        if admin and not B.is_admin(uid):
            return web.json_response({'error':'Нет доступа'},status=403)
        try:
            before = int(request.query.get('before', 2**63-1))
            if not 0 < before < 2**63: raise ValueError()
        except ValueError:
            return web.json_response({'error':'Некорректная страница'},status=400)
        rows = B.q('SELECT * FROM deals WHERE id<? '+('' if admin else 'AND (seller_id=? OR buyer_id=?) ')+'ORDER BY id DESC LIMIT 51',
                   (before,) if admin else (before,uid,uid),'all')
        return web.json_response({'items':[serialize(r,uid,admin) for r in rows[:50]], 'next':rows[49]['id'] if len(rows)>50 else None})

    async def action(request):
        uid = request['user']['id']
        try:
            data = await request.json(); did = data['id']; act = data['action']
            if type(did) is not int or did < 1 or did >= 2**63 or act not in ('handover','confirm','cancel'): raise ValueError()
        except (ValueError,TypeError,KeyError):
            return web.json_response({'error':'Некорректное действие'},status=400)
        try:
            row, changed = transition(B,did,uid,act)
        except DealError as exc:
            return web.json_response({'error':str(exc)},status=exc.status)
        if changed:
            if row['status'] == 'completed':
                try:
                    ad = B.get_ad(row['ad_id'])
                    if ad:
                        await B.remove_from_channel(bot,ad)
                        B.award_xp(row['seller_id'], f"ad_sold:{row['ad_id']}", 15, ad['title'])
                        B.award_xp(row['buyer_id'], f"ad_bought:{row['ad_id']}:{row['buyer_id']}", 5, ad['title'])
                        B.log_activity('sold',ad,row['seller_id'])
                except Exception: logging.exception('deal channel cleanup')
            target = row['buyer_id'] if uid == row['seller_id'] else row['seller_id']
            try: await bot.send_message(target, f"{LABELS[row['status']]} · сделка №{did}. Откройте «Мои сделки».")
            except Exception: logging.warning('Deal Telegram notification failed: %s',did)
        return web.json_response({'ok':True,'deal':serialize(row,uid)})

    return [web.get('/api/deals',listing),web.get('/api/admin/deals',listing),web.post('/api/deals/action',action)]
