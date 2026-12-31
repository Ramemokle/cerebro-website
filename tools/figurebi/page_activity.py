"""Inbox conversations and comments for the Figurebi page (Facebook + Instagram).

These come from the page itself, not from Ads Manager, so they include organic activity:
  new conversations  - people who wrote to the page inbox for the first time, by the day of their first message
  comments           - comments by other people on page posts, ad posts and Instagram posts/ads (the page's own replies left out)

Progress is kept in page_state.json (ids are stored only as short hashes) so every run only looks at
what changed: new conversations, and posts / Instagram media that got new comments.
WhatsApp is not included (it needs the WhatsApp Business API).
"""
import hashlib, time
from datetime import datetime, timezone, timedelta

PAGE_ID = '126731223864010'        # Figurebi • ფიგურები
IG_ID = '17841462396117066'        # @figurebi_development
START = '2024-02-16'               # same start as the ads history
BUDGET_SEC = 50 * 60               # per run; a first full load continues on the next runs


def _h(x):
    return hashlib.sha1(x.encode()).hexdigest()[:16]


def _day(ts, tz):
    t = datetime.strptime(ts[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
    return t.astimezone(tz).date().isoformat()


def run(get, MetaError, tz, state, ad_story_ids=(), ad_ig_media=()):
    t0 = time.time()
    status = state.setdefault('status', {})
    conv = state.setdefault('conv', {'fb': {}, 'ig': {}})
    synced = state.setdefault('synced', {})
    fbposts = state.setdefault('fb_posts', {})
    igmedia = state.setdefault('ig_media', {})
    now = datetime.now(timezone.utc)

    def out_of_time():
        return time.time() - t0 > BUDGET_SEC

    page = get(PAGE_ID, {'fields': 'access_token,name'}, single=True)
    ptok = page.get('access_token')
    if not ptok:
        raise MetaError('no page access token: is the Figurebi page assigned to the system user?')

    # ---- new conversations (Messenger + Instagram DMs) -------------------------------
    for key, platform in (('fb', 'messenger'), ('ig', 'instagram')):
        known = conv.setdefault(key, {})
        since = synced.get('conv_' + key)
        cutoff = (datetime.fromisoformat(since) - timedelta(days=2)).strftime('%Y-%m-%d') if since else START
        try:
            convs = get(f'{PAGE_ID}/conversations', {'platform': platform, 'fields': 'id,updated_time', 'limit': 100},
                        token=ptok, stop=lambda c: c.get('updated_time', '9')[:10] < cutoff)
            complete = True
            for c in convs:
                k = _h(c['id'])
                if k in known:
                    continue
                if out_of_time():
                    complete = False
                    break
                msgs = get(f"{c['id']}/messages", {'fields': 'created_time', 'limit': 100}, token=ptok)
                first = min((m['created_time'] for m in msgs if m.get('created_time')), default=c.get('updated_time'))
                if first:
                    known[k] = _day(first, tz)
            if complete:
                synced['conv_' + key] = now.isoformat()
            status['conv_' + key] = 'ok' if complete else 'partial (continues next run)'
        except MetaError as e:
            status['conv_' + key] = str(e)[:300]
        print('conversations', key, len(known), status['conv_' + key])

    # ---- Facebook comments: page posts + ad posts ---------------------------------------
    try:
        since = synced.get('fb_comments')
        cutoff = (datetime.fromisoformat(since) - timedelta(days=2)).strftime('%Y-%m-%d') if since else START
        posts = {}
        for edge in ('posts', 'ads_posts'):
            for p in get(f'{PAGE_ID}/{edge}', {'fields': 'id,updated_time', 'limit': 100}, token=ptok,
                         stop=lambda p: p.get('updated_time', '9')[:10] < cutoff):
                posts[p['id']] = p.get('updated_time', '')
        for sid in ad_story_ids:                        # ad posts can also be reached through the ads' creatives
            posts.setdefault(sid, '')
        complete = True
        for pid, upd in posts.items():
            k = _h(pid)
            if k in fbposts and fbposts[k].get('u') == upd and upd:
                continue
            if out_of_time():
                complete = False
                break
            try:
                cs = get(f'{pid}/comments', {'filter': 'stream', 'fields': 'created_time,from{id}', 'limit': 100}, token=ptok)
            except MetaError:
                continue
            days = {}
            for c in cs:
                if (c.get('from') or {}).get('id') == PAGE_ID or not c.get('created_time'):
                    continue
                d = _day(c['created_time'], tz)
                days[d] = days.get(d, 0) + 1
            fbposts[k] = {'u': upd, 'd': days}
        if complete:
            synced['fb_comments'] = now.isoformat()
        status['fb_comments'] = 'ok' if complete else 'partial (continues next run)'
    except MetaError as e:
        status['fb_comments'] = str(e)[:300]
    print('fb posts with comments', sum(1 for v in fbposts.values() if v['d']), status['fb_comments'])

    # ---- Instagram comments: posts / reels + ad media -----------------------------------
    try:
        own = get(IG_ID, {'fields': 'username'}, token=ptok, single=True).get('username')
        media = {m['id']: m.get('comments_count', 0) for m in
                 get(f'{IG_ID}/media', {'fields': 'id,comments_count', 'limit': 100}, token=ptok)}
        extra = [m for m in dict.fromkeys(ad_ig_media) if m not in media]
        for i in range(0, len(extra), 50):              # ad-only media: comment counts 50 at a time
            res = get('', {'ids': ','.join(extra[i:i + 50]), 'fields': 'comments_count'}, token=ptok, single=True)
            for mid, v in res.items():
                if isinstance(v, dict):
                    media[mid] = v.get('comments_count', 0)
        complete = True
        for mid, cnt in media.items():
            k = _h(mid)
            if k in igmedia and igmedia[k].get('n') == cnt:
                continue
            if out_of_time():
                complete = False
                break
            days = {}
            if cnt:
                try:
                    cs = get(f'{mid}/comments', {'fields': 'timestamp,username,replies{timestamp,username}', 'limit': 100}, token=ptok)
                except MetaError:
                    continue
                for c in cs:
                    for x in [c] + ((c.get('replies') or {}).get('data') or []):
                        if x.get('username') == own or not x.get('timestamp'):
                            continue
                        d = _day(x['timestamp'], tz)
                        days[d] = days.get(d, 0) + 1
            igmedia[k] = {'n': cnt, 'd': days}
        status['ig_comments'] = 'ok' if complete else 'partial (continues next run)'
    except MetaError as e:
        status['ig_comments'] = str(e)[:300]
    print('ig media with comments', sum(1 for v in igmedia.values() if v['d']), status['ig_comments'])

    # ---- daily totals for the report: day -> [new FB conversations, new IG conversations, FB comments, IG comments]
    per = {}
    def add(d, i, n=1):
        if d >= START:
            per.setdefault(d, [0, 0, 0, 0])[i] += n
    for d in conv.get('fb', {}).values():
        add(d, 0)
    for d in conv.get('ig', {}).values():
        add(d, 1)
    for v in fbposts.values():
        for d, n in v['d'].items():
            add(d, 2, n)
    for v in igmedia.values():
        for d, n in v['d'].items():
            add(d, 3, n)
    return {'cols': ['fb_new_conversations', 'ig_new_conversations', 'fb_comments', 'ig_comments'],
            'days': dict(sorted(per.items())), 'status': dict(status),
            'complete': all(v == 'ok' for v in status.values())}
