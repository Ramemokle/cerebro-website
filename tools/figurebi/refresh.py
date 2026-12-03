#!/usr/bin/env python3
"""Refresh figurebi/data.json from the Meta Marketing API.

Runs in GitHub Actions (see .github/workflows/figurebi-refresh.yml).
Needs env META_TOKEN: a long-lived System User access token with ads_read
on the three Figurebi ad accounts. Uses only the Python standard library.
"""
import base64, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

GRAPH = 'https://graph.facebook.com/v25.0'
ACCOUNTS = ['993041865330796', '378424101570754', '365413213009858']  # Figurebi, Figurebi / Varketili, Figurebi 2
PRESET = 'last_30d'
OUT = os.path.join(os.path.dirname(__file__), '..', '..', 'figurebi', 'data.json')
TOKEN = os.environ.get('META_TOKEN', '').strip()
if not TOKEN:
    sys.exit('META_TOKEN is not set')


def get(path, params):
    params = dict(params, access_token=TOKEN)
    url = f'{GRAPH}/{path}?' + urllib.parse.urlencode(params)
    out = []
    while url:
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    data = json.load(r)
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode('utf-8', 'replace')
                if attempt == 3 or e.code not in (429, 500, 502, 503):
                    sys.exit(f'Meta API error {e.code} on {path}: {body[:500]}')
                time.sleep(5 * (attempt + 1))
        out.extend(data.get('data', []))
        url = data.get('paging', {}).get('next')
    return out


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def objective_result(row):
    """Return (indicator, value) from objective_results, like Ads Manager's Results column."""
    res = row.get('objective_results') or []
    if isinstance(res, dict):
        res = [res]
    for r in res:
        ind = r.get('indicator') or r.get('action_type')
        vals = r.get('values')
        val = None
        if isinstance(vals, list) and vals:
            val = num(vals[0].get('value'))
        elif 'value' in r:
            val = num(r.get('value'))
        if ind:
            return ind, val
    return None, None


def budget(obj):
    d, l = num(obj.get('daily_budget')), num(obj.get('lifetime_budget'))
    if d:
        return d / 100, 'daily'      # Meta returns budgets in cents
    if l:
        return l / 100, 'lifetime'
    return None, None


INS_FIELDS = 'spend,impressions,reach,clicks,inline_link_clicks,ctr,cpm,objective_results'
campaigns, adsets, ads, creative_ids = [], [], [], set()
since = until = None

for acct in ACCOUNTS:
    act = f'act_{acct}'
    meta_c = {c['id']: c for c in get(f'{act}/campaigns', {'fields': 'id,name,effective_status,objective,daily_budget,lifetime_budget', 'limit': 500})}
    meta_s = {s['id']: s for s in get(f'{act}/adsets', {'fields': 'id,name,campaign_id,effective_status,daily_budget,lifetime_budget', 'limit': 500})}
    meta_a = {a['id']: a for a in get(f'{act}/ads', {'fields': 'id,name,campaign_id,adset_id,effective_status,creative{id}', 'limit': 500})}

    for level, store in (('campaign', campaigns), ('adset', adsets), ('ad', ads)):
        rows = get(f'{act}/insights', {'level': level, 'date_preset': PRESET, 'fields': f'{level}_id,{INS_FIELDS}', 'limit': 500})
        for r in rows:
            spend = num(r.get('spend')) or 0
            if spend <= 0:
                continue
            since, until = r.get('date_start', since), r.get('date_stop', until)
            ind, val = objective_result(r)
            base = dict(id=r[f'{level}_id'], account=acct, spend=round(spend, 2),
                        impressions=num(r.get('impressions')) or 0, reach=num(r.get('reach')) or 0,
                        result_indicator=ind, results=val,
                        cost_per_result=round(spend / val * (1000 if ind == 'reach' else 1), 2) if val else None)
            if level == 'campaign':
                m = meta_c.get(base['id'], {})
                b, bt = budget(m)
                base.update(name=m.get('name', base['id']), status=m.get('effective_status'), objective=m.get('objective'),
                            clicks=num(r.get('clicks')) or 0, link_clicks=num(r.get('inline_link_clicks')) or 0,
                            ctr=num(r.get('ctr')), cpm=num(r.get('cpm')), budget=b, budget_type=bt)
            elif level == 'adset':
                m = meta_s.get(base['id'], {})
                b, bt = budget(m)
                base.update(name=m.get('name', base['id']), status=m.get('effective_status'), campaign_id=m.get('campaign_id'), budget=b, budget_type=bt)
            else:
                m = meta_a.get(base['id'], {})
                cid = (m.get('creative') or {}).get('id')
                if cid:
                    creative_ids.add(cid)
                base.update(name=m.get('name', base['id']), status=m.get('effective_status'), campaign_id=m.get('campaign_id'),
                            adset_id=m.get('adset_id'), creative_id=cid)
            store.append(base)

# Thumbnails: Meta's thumbnail URLs expire, so embed small copies as data URLs.
thumbs = {}
ids = sorted(creative_ids)
for i in range(0, len(ids), 50):
    chunk = ids[i:i + 50]
    url = f'{GRAPH}/?' + urllib.parse.urlencode({'ids': ','.join(chunk), 'fields': 'thumbnail_url', 'thumbnail_width': 96, 'thumbnail_height': 96, 'access_token': TOKEN})
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            res = json.load(r)
    except Exception as e:
        print('thumbnail lookup failed:', e)
        continue
    for cid, obj in res.items():
        t = obj.get('thumbnail_url')
        if not t:
            continue
        try:
            with urllib.request.urlopen(t, timeout=30) as r:
                img = r.read()
                ctype = r.headers.get('Content-Type', 'image/jpeg').split(';')[0]
            if len(img) < 60000:
                thumbs[cid] = f'data:{ctype};base64,' + base64.b64encode(img).decode()
        except Exception:
            pass

tbs = timezone(timedelta(hours=4))
out = dict(updated_at=datetime.now(tbs).isoformat(timespec='minutes'),
           period=dict(preset=PRESET, since=since, until=until),
           campaigns=campaigns, adsets=adsets, ads=ads, thumbs=thumbs)
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
print(f'campaigns={len(campaigns)} adsets={len(adsets)} ads={len(ads)} thumbs={len(thumbs)} period={since}..{until}')
