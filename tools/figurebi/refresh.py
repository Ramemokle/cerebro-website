#!/usr/bin/env python3
"""Refresh figurebi-social-media-ads-report/data.json from the Meta Marketing API.

Runs in GitHub Actions (see .github/workflows/figurebi-refresh.yml).
Needs env META_TOKEN: a long-lived System User access token with ads_read
on the three Figurebi ad accounts. Uses only the Python standard library.

data.json holds:
  presets  - exact numbers (incl. reach) for yesterday / 7 / 14 / 30 days / this month / last month
  daily    - one row per entity per day for the whole account history, for custom calendar ranges
  meta     - names, statuses, budgets, parents of campaigns / ad sets / ads
  thumbs   - small ad thumbnails as data URLs (Meta's thumbnail URLs expire)
"""
import base64, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

GRAPH = 'https://graph.facebook.com/v25.0'
ACCOUNTS = ['993041865330796', '378424101570754', '365413213009858']  # Figurebi, Figurebi / Varketili, Figurebi 2
PRESETS = ['yesterday', 'last_7d', 'last_14d', 'last_30d', 'this_month', 'last_month', 'maximum']
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'figurebi-social-media-ads-report', 'data.json')
TOKEN = os.environ.get('META_TOKEN', '').strip()
if not TOKEN:
    sys.exit('META_TOKEN is not set')
TBS = timezone(timedelta(hours=4))
STARTED = time.time()
DAILY_BUDGET_SEC = 3 * 3600      # stop the daily history after this and publish the presets anyway
AD_DAILY_DAYS = 180              # ad-level daily rows only for the last ~6 months (campaign/ad set: whole history)


class MetaError(Exception):
    pass


RATE_CODES = {4, 17, 32, 613, 80000, 80003, 80004, 80014}


def usage_pause(headers):
    """Slow down before Meta's hourly app/business limits are hit (X-Business-Use-Case-Usage / X-App-Usage)."""
    worst = 0
    for h in ('X-Business-Use-Case-Usage', 'X-App-Usage', 'X-Ad-Account-Usage'):
        raw = headers.get(h)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        items = [v for vs in data.values() for v in vs] if h == 'X-Business-Use-Case-Usage' else [data]
        for it in items:
            if isinstance(it, dict):
                worst = max([worst] + [num(it.get(k)) or 0 for k in ('call_count', 'total_cputime', 'total_time', 'acc_id_util_pct')])
                wait = num(it.get('estimated_time_to_regain_access')) or 0
                if wait:
                    print(f'Meta asks to wait {wait:.0f} min'); time.sleep(min(wait, 30) * 60)
    if worst >= 90:
        print(f'API usage at {worst:.0f}%, pausing 5 min'); time.sleep(300)
    elif worst >= 75:
        time.sleep(20)


def get(path, params, token=None, single=False, stop=None):
    """GET with paging and retries. single=True returns the object itself; stop(item) ends paging early."""
    params = dict(params, access_token=token or TOKEN)
    url = f'{GRAPH}/{path}?' + urllib.parse.urlencode(params)
    out = []
    while url:
        for attempt in range(8):
            try:
                with urllib.request.urlopen(url, timeout=120) as r:
                    data = json.load(r)
                    usage_pause(r.headers)
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode('utf-8', 'replace')
                try:
                    code = json.loads(body).get('error', {}).get('code')
                except ValueError:
                    code = None
                if 'reduce the amount of data' in body:
                    m = re.search(r'([?&]limit=)(\d+)', url)
                    if m and int(m.group(2)) > 25:
                        smaller = max(25, int(m.group(2)) // 4)
                        print(f'{path}: too much data per page, asking for {smaller} at a time')
                        url = url[:m.start(2)] + str(smaller) + url[m.end(2):]
                        continue
                    raise MetaError(f'Meta API error {e.code} on {path}: {body[:500]}')
                if code in RATE_CODES and attempt < 7:
                    print(f'rate limit (code {code}) on {path}, waiting {5 * (attempt + 1)} min')
                    time.sleep(300 * (attempt + 1))
                    continue
                if attempt >= 4 or e.code not in (429, 500, 502, 503):
                    raise MetaError(f'Meta API error {e.code} on {path}: {body[:500]}')
                time.sleep(10 * (attempt + 1))
            except urllib.error.URLError:
                if attempt >= 4:
                    raise
                time.sleep(10 * (attempt + 1))
        if single:
            return data
        items = data.get('data', [])
        if stop:
            for it in items:
                if stop(it):
                    return out
                out.append(it)
        else:
            out.extend(items)
        url = data.get('paging', {}).get('next')
    return out


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


MSG = 'onsite_conversion.messaging_conversation_started_7d'
# Ads Manager's "Results" column follows the campaign objective. The Graph API does not always return
# objective_results, so the same result is rebuilt from the actions list.
BY_OBJECTIVE = {
    'OUTCOME_ENGAGEMENT': [MSG, 'post_engagement'], 'MESSAGES': [MSG],
    'OUTCOME_LEADS': ['lead', MSG], 'LEAD_GENERATION': ['lead', MSG],
    'OUTCOME_TRAFFIC': ['link_click', 'omni_landing_page_view'], 'LINK_CLICKS': ['link_click'],
    'OUTCOME_SALES': ['offsite_conversion.fb_pixel_purchase', 'purchase', MSG], 'CONVERSIONS': ['offsite_conversion.fb_pixel_purchase', MSG],
    'VIDEO_VIEWS': ['video_view'], 'POST_ENGAGEMENT': ['post_engagement'], 'PAGE_LIKES': ['like'],
}
REACH_OBJECTIVES = {'OUTCOME_AWARENESS', 'REACH', 'BRAND_AWARENESS'}
# Ads Manager counts "Results" by each ad set's performance goal (optimization_goal), not the campaign objective:
# a post campaign that also brought a few messages is still counted as post engagement there.
BY_GOAL = {
    'CONVERSATIONS': ('actions:' + MSG, [MSG]),
    'POST_ENGAGEMENT': ('actions:post_engagement', ['post_engagement']),
    'ENGAGED_USERS': ('actions:post_interaction_gross', ['post_interaction_gross', 'post_engagement']),
    'PAGE_LIKES': ('actions:like', ['like']),
    'LINK_CLICKS': ('actions:link_click', ['link_click']),
    'LANDING_PAGE_VIEWS': ('actions:omni_landing_page_view', ['omni_landing_page_view', 'landing_page_view']),
    'PROFILE_VISIT': ('profile_visit_view', ['profile_visit_view', 'onsite_conversion.profile_visit_view', 'ig_profile_visit']),
    'PROFILE_AND_PAGE_ENGAGEMENT': ('profile_visit_view', ['profile_visit_view', 'onsite_conversion.profile_visit_view', 'ig_profile_visit']),
    'VISIT_INSTAGRAM_PROFILE': ('profile_visit_view', ['profile_visit_view', 'onsite_conversion.profile_visit_view', 'ig_profile_visit']),
    'THRUPLAY': ('actions:video_view', ['video_view']),
    'TWO_SECOND_CONTINUOUS_VIDEO_VIEWS': ('actions:video_view', ['video_view']),
    'LEAD_GENERATION': ('actions:lead', ['lead', 'onsite_conversion.lead_grouped']),
    'QUALITY_LEAD': ('actions:lead', ['lead', 'onsite_conversion.lead_grouped']),
    'OFFSITE_CONVERSIONS': ('actions:offsite_conversion.fb_pixel_purchase', ['offsite_conversion.fb_pixel_purchase', 'purchase']),
}


def objective_result(row, objective=None, goal=None):
    """(indicator, value) like Ads Manager's Results column."""
    res = row.get('objective_results') or []
    if isinstance(res, dict):
        res = [res]
    for r in res:
        ind = r.get('indicator') or r.get('action_type')
        vals = r.get('values')
        val = num(vals[0].get('value')) if isinstance(vals, list) and vals else num(r.get('value'))
        if ind:
            return ind, val
    acts = {a.get('action_type'): num(a.get('value')) for a in row.get('actions') or []}
    if goal == 'REACH' or (goal is None and objective in REACH_OBJECTIVES):
        return 'reach', num(row.get('reach'))
    if goal == 'IMPRESSIONS':
        return 'impressions', num(row.get('impressions'))
    if goal in BY_GOAL:
        ind, types = BY_GOAL[goal]
        return ind, next((acts[t] for t in types if acts.get(t)), None)
    for t in BY_OBJECTIVE.get(objective, [MSG, 'link_click', 'post_engagement']):
        if acts.get(t):
            return 'actions:' + t, acts[t]
    return None, None


def budget(obj):
    d, l = num(obj.get('daily_budget')), num(obj.get('lifetime_budget'))
    if d:
        return d / 100, 'daily'      # Meta returns budgets in cents
    if l:
        return l / 100, 'lifetime'
    return None, None


# ---- metadata -------------------------------------------------------------
def listing(act, edge, params):
    # The edges skip archived and deleted objects, but their spend still shows in insights
    # (and Ads Manager still counts their results by goal), so those are fetched too.
    rows = get(f'{act}/{edge}', params)
    seen = {r['id'] for r in rows}
    try:
        extra = get(f'{act}/{edge}', dict(params, filtering=json.dumps([{'field': 'effective_status', 'operator': 'IN', 'value': ['ARCHIVED', 'DELETED']}])))
        rows += [r for r in extra if r['id'] not in seen]
    except MetaError as e:
        print(f'archived {edge} not listed:', str(e)[:200])
    return rows


meta = {'campaigns': {}, 'adsets': {}, 'ads': {}}
creative_ids = set()
thumb_urls = {}
ad_story_ids, ad_ig_media = set(), set()   # posts behind the ads, for the comment counts
story_of_ad, igmedia_of_ad = {}, {}
for acct in ACCOUNTS:
    act = f'act_{acct}'
    for c in listing(act, 'campaigns', {'fields': 'id,name,effective_status,objective,daily_budget,lifetime_budget', 'limit': 500}):
        b, bt = budget(c)
        meta['campaigns'][c['id']] = dict(account=acct, name=c.get('name'), status=c.get('effective_status'), objective=c.get('objective'), budget=b, budget_type=bt)
    for s in listing(act, 'adsets', {'fields': 'id,name,campaign_id,effective_status,daily_budget,lifetime_budget,optimization_goal', 'limit': 500}):
        b, bt = budget(s)
        meta['adsets'][s['id']] = dict(account=acct, name=s.get('name'), status=s.get('effective_status'), campaign_id=s.get('campaign_id'), budget=b, budget_type=bt, goal=s.get('optimization_goal'))
    for a in listing(act, 'ads', {'fields': 'id,name,campaign_id,adset_id,effective_status,creative{id,thumbnail_url,effective_object_story_id,effective_instagram_media_id}', 'limit': 500}):
        cid = (a.get('creative') or {}).get('id')
        if (a.get('creative') or {}).get('effective_object_story_id'):
            ad_story_ids.add(a['creative']['effective_object_story_id'])
            story_of_ad[a['id']] = a['creative']['effective_object_story_id']
        if (a.get('creative') or {}).get('effective_instagram_media_id'):
            ad_ig_media.add(a['creative']['effective_instagram_media_id'])
            igmedia_of_ad[a['id']] = a['creative']['effective_instagram_media_id']
        if cid and (a.get('creative') or {}).get('thumbnail_url'):
            thumb_urls[cid] = a['creative']['thumbnail_url']
        meta['ads'][a['id']] = dict(account=acct, name=a.get('name'), status=a.get('effective_status'), campaign_id=a.get('campaign_id'), adset_id=a.get('adset_id'), creative_id=cid)

def objective_of(r):
    return meta['campaigns'].get(r.get('campaign_id'), {}).get('objective')


campaign_goals = {}
for sid, sm in meta['adsets'].items():
    if sm.get('goal'):
        campaign_goals.setdefault(sm['campaign_id'], []).append(sm['goal'])


def goal_of(r):
    sid = r.get('adset_id')
    if sid and meta['adsets'].get(sid, {}).get('goal'):
        return meta['adsets'][sid]['goal']
    goals = campaign_goals.get(r.get('campaign_id')) or []
    return max(set(goals), key=goals.count) if goals else None


LEVELS = (('campaign', 'campaigns'), ('adset', 'adsets'), ('ad', 'ads'))
INS = 'spend,impressions,reach,clicks,inline_link_clicks,ctr,cpm,actions'


def fields(level, rest):
    # campaign_id is needed for the objective; at campaign level it is already the id field
    return f'{level}_id,' + ('' if level == 'campaign' else 'campaign_id,') + ('adset_id,' if level == 'ad' else '') + rest


def row_from(level, r, acct):
    spend = num(r.get('spend')) or 0
    ind, val = objective_result(r, objective_of(r), goal_of(r))
    out = dict(id=r[f'{level}_id'], account=acct, spend=round(spend, 2),
               impressions=num(r.get('impressions')) or 0, reach=num(r.get('reach')) or 0,
               result_indicator=ind, results=val,
               cost_per_result=round(spend / val * (1000 if ind == 'reach' else 1), 2) if val else None)
    if level == 'campaign':
        out.update(clicks=num(r.get('clicks')) or 0, link_clicks=num(r.get('inline_link_clicks')) or 0, ctr=num(r.get('ctr')), cpm=num(r.get('cpm')))
    return out


# ---- presets (exact, incl. reach) ----------------------------------------
presets = {}
for preset in PRESETS:
    p = {'campaigns': [], 'adsets': [], 'ads': [], 'since': None, 'until': None}
    for acct in ACCOUNTS:
        for level, key in LEVELS:
            for r in get(f'act_{acct}/insights', {'level': level, 'date_preset': preset, 'fields': fields(level, INS), 'limit': 500}):
                if (num(r.get('spend')) or 0) <= 0 and not r.get('actions'):
                    continue      # keep $0 rows that still got results: Ads Manager counts them too
                p['since'], p['until'] = r.get('date_start', p['since']), r.get('date_stop', p['until'])
                p[key].append(row_from(level, r, acct))
                if level == 'ad' and preset != 'maximum':
                    cid = meta['ads'].get(r['ad_id'], {}).get('creative_id')
                    if cid:
                        creative_ids.add(cid)
    presets[preset] = p
    print(preset, p['since'], p['until'], len(p['campaigns']), len(p['adsets']), len(p['ads']))

# ---- daily rows for custom ranges, whole history (reach is not additive, so it is left out) ----
# Asking for the whole history in one call is too much for Meta, so it goes month by month
# and halves a window again if Meta still says it is too big.
def daily_rows(acct, level, since, until):
    try:
        return get(f'act_{acct}/insights', {'level': level, 'time_increment': 1,
                                             'time_range': json.dumps({'since': since.isoformat(), 'until': until.isoformat()}),
                                             'fields': fields(level, 'spend,impressions,clicks,inline_link_clicks,actions'), 'limit': 500})
    except MetaError as e:
        if 'reduce the amount of data' not in str(e) or since >= until:
            raise
        mid = since + (until - since) // 2
        return daily_rows(acct, level, since, mid) + daily_rows(acct, level, mid + timedelta(days=1), until)


def months(start, end):
    cur = start.replace(day=1)
    while cur <= end:
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield max(cur, start), min(nxt - timedelta(days=1), end)
        cur = nxt


hist_start = datetime.fromisoformat(presets['maximum']['since'] or presets['last_30d']['since']).date()
today = datetime.now(TBS).date()
# Incremental: keep the days already in data.json and re-fetch only the last 28 days
# (Meta keeps adjusting recent days for late attribution). The first run loads everything.
kept = {'campaigns': [], 'adsets': [], 'ads': []}
fetch_from = hist_start
try:
    with open(OUT, encoding='utf-8') as f:
        prev = json.load(f).get('daily') or {}
    if prev.get('days') and prev.get('since') == hist_start.isoformat() and prev.get('results_rule') == 'adset_goal_v3':
        cut = max(hist_start, datetime.fromisoformat(prev['until']).date() - timedelta(days=28))
        pdays, pind = prev['days'], prev.get('indicators', [])
        for key in kept:
            for row in prev.get(key, []):
                day = pdays[row[1]]
                if day < cut.isoformat():
                    kept[key].append((row, day, pind[row[6]] if row[6] >= 0 else None))
        fetch_from = cut
        print('incremental daily from', cut, {k: len(v) for k, v in kept.items()})
except (OSError, ValueError, KeyError, IndexError) as e:
    print('full daily history load:', e)
ads_since = max(hist_start, today - timedelta(days=AD_DAILY_DAYS))
kept['ads'] = [k for k in kept['ads'] if k[1] >= ads_since.isoformat()]
raw = {'campaigns': [], 'adsets': [], 'ads': []}
daily_ok = True
try:
    for acct in ACCOUNTS:
        for level, key in LEVELS:
            start = max(fetch_from, ads_since) if level == 'ad' else fetch_from
            for a, b in months(start, today):
                if time.time() - STARTED > DAILY_BUDGET_SEC:
                    raise MetaError('time budget for the daily history used up')
                for r in daily_rows(acct, level, a, b):
                    if ((num(r.get('spend')) or 0) > 0 or r.get('actions')) and r.get('date_start'):
                        raw[key].append(r)
        print('daily rows so far', acct, {k: len(v) for k, v in raw.items()})
except MetaError as e:
    # presets are already complete; publish them and leave custom ranges for the next run
    print('daily history skipped:', e)
    daily_ok = False
    raw = {'campaigns': [], 'adsets': [], 'ads': []}
    kept = {'campaigns': [], 'adsets': [], 'ads': []}
all_days = sorted({r['date_start'] for k in raw for r in raw[k]} | {d for k in kept for _, d, _ in kept[k]})
d0 = datetime.fromisoformat(all_days[0]).date() if all_days else datetime.now(TBS).date()
d1 = datetime.fromisoformat(all_days[-1]).date() if all_days else d0
days = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
day_ix = {d: i for i, d in enumerate(days)}
indicators = []
daily = {'since': days[0], 'until': days[-1], 'ads_since': ads_since.isoformat(), 'results_rule': 'adset_goal_v3', 'days': days, 'indicators': indicators,
         'cols': ['id', 'day', 'spend', 'impressions', 'clicks', 'link_clicks', 'indicator', 'results'],
         'campaigns': [], 'adsets': [], 'ads': []}
for level, key in LEVELS:
    for row, day, ind in kept[key]:
        if ind and ind not in indicators:
            indicators.append(ind)
        daily[key].append([row[0], day_ix[day]] + row[2:6] + [indicators.index(ind) if ind else -1, row[7]])
    for r in raw[key]:
        ind, val = objective_result(r, objective_of(r), goal_of(r))
        if ind == 'reach':
            val = 0          # reach is not additive across days
        if ind and ind not in indicators:
            indicators.append(ind)
        daily[key].append([r[f'{level}_id'], day_ix[r['date_start']], round(num(r.get('spend')), 2), int(num(r.get('impressions')) or 0),
                           int(num(r.get('clicks')) or 0), int(num(r.get('inline_link_clicks')) or 0),
                           indicators.index(ind) if ind else -1, val or 0])
print('daily', daily['since'], daily['until'], len(daily['campaigns']), len(daily['adsets']), len(daily['ads']))
if not daily_ok:
    daily = None

# keep only metadata for entities that appear in the data
used = {k: set() for k in meta}
for p in presets.values():
    for k in used:
        used[k].update(r['id'] for r in p[k])
for k in used:
    used[k].update(r[0] for r in (daily or {}).get(k, []))
for k in meta:
    meta[k] = {i: m for i, m in meta[k].items() if i in used[k]}

# ---- thumbnails -------------------------------------------------------------
# recent ads plus the 150 biggest spenders of all time; the rest show without a picture
for r in sorted(presets['maximum']['ads'], key=lambda r: -r['spend'])[:150]:
    cid = meta['ads'].get(r['id'], {}).get('creative_id')
    if cid:
        creative_ids.add(cid)
thumbs = {}
failed = 0
for cid in sorted(creative_ids):
    t = thumb_urls.get(cid)
    if not t:
        continue
    try:
        with urllib.request.urlopen(t, timeout=30) as r:
            img = r.read()
            ctype = r.headers.get('Content-Type', 'image/jpeg').split(';')[0]
        if len(img) < 60000:
            thumbs[cid] = f'data:{ctype};base64,' + base64.b64encode(img).decode()
    except Exception as e:
        failed += 1
        if failed <= 3:
            print('thumbnail download failed:', cid, e)
print('thumbnails wanted', len(creative_ids), 'with url', sum(1 for c in creative_ids if c in thumb_urls), 'saved', len(thumbs))

# ---- conversations started from ads, per project and platform, per day ----
# All three ad accounts advertise from the same Figurebi page, so the inbox itself can't tell projects apart.
# Ads Manager's "messaging conversations started" split by platform says how many came from each project's ads.
VARK_NAME = re.compile(r'varketil|ვარკეთილ|kupradze|kakheti', re.I)
def project_of(acct, name):
    if acct == '993041865330796':
        return 0                                   # Jikia
    if acct == '378424101570754':
        return 1                                   # Varketili
    return 1 if VARK_NAME.search(name or '') else 0
ads_conv = {}
try:
    try:
        with open(OUT, encoding='utf-8') as f:
            ads_conv = (json.load(f).get('page') or {}).get('ads_conv') or {}
    except (OSError, ValueError):
        ads_conv = {}
    conv_from = (today - timedelta(days=28)) if ads_conv else hist_start
    ads_conv = {d: v for d, v in ads_conv.items() if d < conv_from.isoformat()}
    for acct in ACCOUNTS:
        for a, b in months(conv_from, today):
            for r in get(f'act_{acct}/insights', {'level': 'campaign', 'time_increment': 1, 'breakdowns': 'publisher_platform',
                                                  'time_range': json.dumps({'since': a.isoformat(), 'until': b.isoformat()}),
                                                  'fields': 'campaign_id,campaign_name,actions', 'limit': 500}):
                n = sum(num(x.get('value')) or 0 for x in r.get('actions') or []
                        if x.get('action_type') == 'onsite_conversion.messaging_conversation_started_7d')
                if not n:
                    continue
                ig = r.get('publisher_platform') == 'instagram'
                i = project_of(acct, r.get('campaign_name')) * 2 + (1 if ig else 0)
                ads_conv.setdefault(r['date_start'], [0, 0, 0, 0])[i] += int(n)
    ads_conv = dict(sorted(ads_conv.items()))
    print('ad conversations days', len(ads_conv))
except Exception as e:
    print('ad conversations by platform skipped:', str(e)[:300])

# ---- inbox conversations and comments for the Figurebi page (never blocks the ads data) ----
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'page_state.json')
page = None
try:
    import page_activity
    try:
        with open(STATE, encoding='utf-8') as f:
            pstate = json.load(f)
    except (OSError, ValueError):
        pstate = {}
    try:
        # ads that ran in the last 7 days first, then the last 30 days, then the rest: recent periods fill first
        def prio(of_ad, ids):
            pr = {i: 2 for i in ids}
            for rank, key in ((1, 'last_30d'), (0, 'last_7d')):
                for r in (presets.get(key) or {}).get('ads', []):
                    sid = of_ad.get(r.get('id') or r.get('ad_id'))
                    if sid:
                        pr[sid] = rank
            return pr
        # which project each ad post belongs to (0 Jikia, 1 Varketili), for the per-project ad comments
        proj_of_post = {}
        for aid, am in meta['ads'].items():
            pr = project_of(am.get('account'), meta['campaigns'].get(am.get('campaign_id'), {}).get('name'))
            for of in (story_of_ad, igmedia_of_ad):
                if aid in of:
                    proj_of_post[of[aid]] = pr
        page = page_activity.run(get, MetaError, TBS, pstate, prio(story_of_ad, ad_story_ids), prio(igmedia_of_ad, ad_ig_media), proj_of_post)
    finally:                                # keep progress even if the run stops half way
        with open(STATE, 'w', encoding='utf-8') as f:
            json.dump(pstate, f, separators=(',', ':'))
    print('page activity', page['status'], 'days', len(page['days']))
except Exception as e:                      # e.g. token without page permissions yet
    print('page activity skipped:', str(e)[:300])
    try:                                    # show which permissions the token has (names only, never the token)
        perms = get('me/permissions', {})
        print('token permissions:', sorted(x['permission'] for x in perms if x.get('status') == 'granted'))
        print('pages visible to token:', [a.get('id') for a in get('me/accounts', {'fields': 'id'})])
    except Exception as e2:
        print('permission check failed:', str(e2)[:200])
    try:
        with open(OUT, encoding='utf-8') as f:
            page = json.load(f).get('page')    # keep the last good numbers
    except (OSError, ValueError):
        page = None
if page is not None or ads_conv:
    page = dict(page or {}, ads_conv=ads_conv, ads_conv_cols=['jikia_fb', 'jikia_ig', 'varketili_fb', 'varketili_ig'])

out = dict(version=2, updated_at=datetime.now(TBS).isoformat(timespec='minutes'),
           presets=presets, daily=daily, meta=meta, thumbs=thumbs, page=page)
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
print('thumbs', len(thumbs), 'bytes', os.path.getsize(OUT))
