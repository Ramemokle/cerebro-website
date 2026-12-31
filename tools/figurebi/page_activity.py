"""Inbox conversations and comments for the Figurebi page (Facebook + Instagram).

These come from the page itself, not from Ads Manager, so they include organic activity:
  new conversations  - people who wrote to the page inbox for the first time, by the day of their first message
  comments           - comments by other people on page posts, ad posts and Instagram posts/ads (the page's own replies left out)

Progress is kept in page_state.json (ids are stored only as short hashes) so every run only looks at
what changed: new conversations, and posts / Instagram media that got new comments.
WhatsApp is not included (it needs the WhatsApp Business API).
"""
import hashlib, json, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

PAGE_ID = '126731223864010'        # Figurebi • ფიგურები
IG_ID = '17841462396117066'        # @figurebi_development
START = '2024-02-16'               # same start as the ads history
BUDGET_SEC = 50 * 60               # per run; a first full load continues on the next runs
GRAPH = 'https://graph.facebook.com/v25.0'


def batch(urls, token):
    """Up to 50 GETs in one Graph batch call; returns parsed bodies (None for failed items)."""
    body = urllib.parse.urlencode({'access_token': token, 'include_headers': 'false',
                                   'batch': json.dumps([{'method': 'GET', 'relative_url': u} for u in urls])}).encode()
    for attempt in range(5):
        try:
            with urllib.request.urlopen(GRAPH + '/', data=body, timeout=180) as r:
                res = json.load(r)
            break
        except Exception as e:
            if attempt == 4:
                raise
            time.sleep(30 * (attempt + 1))
    out = []
    for it in res:
        try:
            out.append(json.loads(it['body']) if it and it.get('code') == 200 else None)
        except (TypeError, ValueError, KeyError):
            out.append(None)
    return out


def _h(x):
    return hashlib.sha1(x.encode()).hexdigest()[:16]


def _day(ts, tz):
    t = datetime.strptime(ts[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
    return t.astimezone(tz).date().isoformat()


def run(get, MetaError, tz, state, ad_story_ids=(), ad_ig_media=(), proj_of_post=None):
    t0 = time.time()
    ad_rank = dict(ad_story_ids) if isinstance(ad_story_ids, dict) else {i: 2 for i in ad_story_ids}
    ig_rank = dict(ad_ig_media) if isinstance(ad_ig_media, dict) else {i: 2 for i in ad_ig_media}
    ad_story_ids, ad_ig_media = list(ad_rank), list(ig_rank)
    proj = {_h(k): v for k, v in (proj_of_post or {}).items()}   # hashed post id -> 0 Jikia / 1 Varketili
    status = state.setdefault('status', {})
    conv = state.setdefault('conv', {'fb': {}, 'ig': {}})
    synced = state.setdefault('synced', {})
    fbposts = state.setdefault('fb_posts', {})
    igmedia = state.setdefault('ig_media', {})
    now = datetime.now(timezone.utc)

    deadline = [t0 + BUDGET_SEC]

    def out_of_time():
        return time.time() > min(deadline[0], t0 + BUDGET_SEC)

    def section(minutes):
        """Give the next part its own slice of time, so a long backfill can't starve the others."""
        deadline[0] = time.time() + minutes * 60

    page = get(PAGE_ID, {'fields': 'access_token,name'}, single=True)
    ptok = page.get('access_token')
    if not ptok:
        raise MetaError('no page access token: is the Figurebi page assigned to the system user?')

    # ---- new conversations (Messenger + Instagram DMs) -------------------------------
    def list_convs(platform, cutoff):
        stop = lambda c: c.get('updated_time', '9')[:10] < cutoff
        f = 'id,updated_time'
        if platform == 'messenger':
            return get(f'{PAGE_ID}/conversations', {'platform': platform, 'fields': f, 'limit': 100}, token=ptok, stop=stop)
        # Instagram's inbox times out when asked for everything at once: read it folder by folder, in small pages
        out, errs = {}, []
        for folder in ('inbox', 'other', 'pending', 'page_done'):
            for lim in (25, 5):
                try:
                    for c in get(f'{PAGE_ID}/conversations', {'platform': platform, 'folder': folder, 'fields': f, 'limit': lim},
                                 token=ptok, stop=stop):
                        out[c['id']] = c
                    break
                except MetaError as e:
                    errs.append(f'{folder}/{lim}: {str(e)[:200]}')
        if not out and errs:
            raise MetaError(' | '.join(errs)[:900])
        return list(out.values())

    def conversations(key, platform):
        known = conv.setdefault(key, {})
        since = synced.get('conv_' + key)
        cutoff = (datetime.fromisoformat(since) - timedelta(days=2)).strftime('%Y-%m-%d') if since else START
        try:
            convs = list_convs(platform, cutoff)
            todo = [c for c in convs if _h(c['id']) not in known]
            complete = True
            for i in range(0, len(todo), 50):
                if out_of_time():
                    complete = False
                    break
                part = todo[i:i + 50]
                res = batch([f"{c['id']}/messages?fields=created_time&limit=100" for c in part], ptok)
                for c, r in zip(part, res):
                    if r is None:
                        continue
                    msgs = r.get('data', [])
                    if r.get('paging', {}).get('next'):       # long conversation: page back to its first message
                        try:
                            msgs += get(f"{c['id']}/messages", {'fields': 'created_time', 'limit': 100}, token=ptok)
                        except MetaError:
                            pass
                    first = min((m['created_time'] for m in msgs if m.get('created_time')), default=c.get('updated_time'))
                    if first:
                        known[_h(c['id'])] = _day(first, tz)
            if complete:
                synced['conv_' + key] = now.isoformat()
            status['conv_' + key] = 'ok' if complete else 'partial (continues next run)'
        except MetaError as e:
            status['conv_' + key] = str(e)[:900]
        print('conversations', key, len(known), status['conv_' + key])

    section(10)
    conversations('ig', 'instagram')

    # ---- Facebook comments: page posts + ad posts ---------------------------------------
    section(25)
    try:
        since = synced.get('fb_comments')
        cutoff = (datetime.fromisoformat(since) - timedelta(days=2)).strftime('%Y-%m-%d') if since else START
        posts = {}
        for edge in ('posts', 'ads_posts'):
            try:
                for p in get(f'{PAGE_ID}/{edge}', {'fields': 'id,updated_time', 'limit': 100}, token=ptok,
                             stop=lambda p: p.get('updated_time', '9')[:10] < cutoff):
                    posts[p['id']] = p.get('updated_time', '')
            except MetaError as e:
                print(edge, 'not listed:', str(e)[:150])     # ad posts still come in through the ads' creatives
        for sid in ad_story_ids:                        # ad posts can also be reached through the ads' creatives
            posts.setdefault(sid, '')
        # recent first: the last 7 days, then the last 30 days, then the rest of the history
        d7, d30 = (now - timedelta(days=8)).strftime('%Y-%m-%d'), (now - timedelta(days=31)).strftime('%Y-%m-%d')
        def rank(pid):
            upd = posts[pid][:10]
            r = 0 if upd >= d7 else 1 if upd >= d30 else 2
            return min(r, ad_rank.get(pid, 2))
        complete = True
        for pid in sorted(posts, key=rank):
            upd, r = posts[pid], rank(pid)
            k = _h(pid)
            if k in fbposts and ((upd and fbposts[k].get('u') == upd) or (not upd and r == 2)):
                continue                                # unchanged, or an old ad post already counted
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
    section(10)
    try:
        own = get(IG_ID, {'fields': 'username'}, token=ptok, single=True).get('username')
        media = {m['id']: m.get('comments_count', 0) for m in
                 get(f'{IG_ID}/media', {'fields': 'id,comments_count', 'limit': 100}, token=ptok)}
        extra = sorted((m for m in dict.fromkeys(ad_ig_media) if m not in media), key=lambda m: ig_rank.get(m, 2))
        for i in range(0, len(extra), 50):              # ad-only media: comment counts 50 at a time
            part = extra[i:i + 50]
            for mid, v in zip(part, batch([f'{m}?fields=comments_count' for m in part], ptok)):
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

    # ---- Messenger backfill last: it is the biggest and gets the rest of the time
    section(BUDGET_SEC / 60)
    conversations('fb', 'messenger')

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
    # comments on each project's ad posts: day -> [Jikia FB, Jikia IG, Varketili FB, Varketili IG]
    ad_com = {}
    for col, store in ((0, fbposts), (1, igmedia)):
        for k, v in store.items():
            if k in proj:
                for d, n in v['d'].items():
                    if d >= START:
                        ad_com.setdefault(d, [0, 0, 0, 0])[proj[k] * 2 + col] += n
    return {'ad_comments': dict(sorted(ad_com.items())), 'cols': ['fb_new_conversations', 'ig_new_conversations', 'fb_comments', 'ig_comments'],
            'days': dict(sorted(per.items())), 'status': dict(status),
            'complete': all(v == 'ok' for v in status.values())}
