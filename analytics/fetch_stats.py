"""Pull GA4 numbers for justinbclose.com and write an encrypted stats file.

Runs in GitHub Actions (see .github/workflows/stats.yml). Signs in to GA4 keyless
(Workload Identity Federation, set up by analytics/gcp.sh). Needs one secret: DASH_KEY.
The output is AES-GCM encrypted, so the public repo never shows visitor data.
Run with --sample to write made-up data for testing the dashboard.
"""
import base64, datetime as dt, json, os, random, sys
from collections import defaultdict

OUT = os.environ.get("STATS_OUT", "stats.enc.json")
RANGES = {"7": 7, "30": 30, "90": 90}

ISP_WORDS = ["comcast", "xfinity", "charter", "spectrum", "cox ", "cox communications", "at&t", "att services", "verizon",
             "t-mobile", "tmobile", "frontier", "centurylink", "lumen", "google fiber", "starlink", "space exploration",
             "akamai", "cloudflare", "fastly", "apple inc", "icloud", "zscaler", "amazon", "microsoft", "google llc",
             "digitalocean", "ovh", "hetzner", "linode", "rcn", "wow", "mediacom", "optimum", "altice", "windstream",
             "sprint", "cellco", "telus", "rogers", "bell canada", "shaw", "vodafone", "orange", "telefonica",
             "hughes", "viasat", "sonic telecom", "astound", "wave", "ziply", "consolidated", "brightspeed", "metronet",
             "cable", "wireless", "broadband", "telecom", "communications", "mobile", "internet", "isp", "fiber", "datacenter",
             "hosting", "vpn", "private relay"]

def is_isp(org):
    o = (org or "").lower()
    return any(w in o for w in ISP_WORDS)

def channel(src, med, camp):
    s, m = (src or "").lower(), (med or "").lower()
    if is_app(src, med, camp) or s == "application": return "Job applications"
    if s == "resume": return "Resume"
    if s == "email" and m == "signature": return "Email signature"
    if "linkedin" in s or "lnkd" in s: return "LinkedIn"
    if "canva" in s: return "Old Canva link"
    if s in ("google", "bing", "duckduckgo", "yahoo", "ecosia") and m == "organic": return "Search"
    if s == "(direct)": return "Direct"
    if "instagram" in s or s in ("ig", "l.instagram.com"): return "Instagram"
    if "mail" in s or m == "email": return "Email"
    return "Other"

# ---------- GA4 ----------
def ga_client(transport="rest"):
    from google.analytics.data_v1beta import BetaAnalyticsDataClient
    from google.oauth2 import service_account
    scopes = ["https://www.googleapis.com/auth/analytics.readonly"]
    if os.environ.get("GA4_SA_KEY"):  # optional key file; the workflow normally signs in keyless
        creds = service_account.Credentials.from_service_account_info(json.loads(os.environ["GA4_SA_KEY"]), scopes=scopes)
    else:
        import google.auth
        creds, _ = google.auth.default(scopes=scopes)
    return BetaAnalyticsDataClient(credentials=creds, transport=transport)

_ALT = {}
import time as _time
_T0 = _time.time()  # the other transport, created only if the first one keeps failing

# Towns that are mostly cloud data centers (AWS, Google, Microsoft, Meta). Visits from here are
# almost always bots: link-preview crawlers, uptime checkers, scrapers. They are counted separately.
BOT_CITIES = ["Boardman", "Ashburn", "Council Bluffs", "The Dalles", "Quincy", "Prineville", "Forest City",
              "Lenoir", "Moncks Corner", "Pryor", "Altoona", "Los Lunas", "Papillion", "Mayes County",
              # Microsoft's email-security scanners (they open every link in incoming mail, sometimes faking scrolls and taps)
              "Moses Lake", "Des Moines", "West Des Moines"]

def bot_filter(include_bots=False):
    from google.analytics.data_v1beta.types import FilterExpression, Filter
    f = FilterExpression(filter=Filter(field_name="city", in_list_filter=Filter.InListFilter(values=BOT_CITIES)))
    return f if include_bots else FilterExpression(not_expression=f)

def run(client, prop, dims, mets, days, limit=2000, filt=None, bots=False):
    from google.analytics.data_v1beta.types import RunReportRequest, Dimension, Metric, DateRange, FilterExpression, FilterExpressionList
    req = RunReportRequest(property=f"properties/{prop}", dimensions=[Dimension(name=d) for d in dims],
                           metrics=[Metric(name=m) for m in mets],
                           date_ranges=[DateRange(start_date=f"{n-1}daysAgo", end_date="today", name=k) for k, n in days.items()]
                           if isinstance(days, dict) else [DateRange(start_date=f"{days-1}daysAgo", end_date="today")], limit=limit)
    bf = bot_filter(bots)
    req.dimension_filter = bf if filt is None else FilterExpression(and_group=FilterExpressionList(expressions=[bf, filt]))
    import time
    if time.time() - _T0 > 15 * 60: raise RuntimeError("GA4 too slow: gave up after 15 minutes")
    for attempt in range(5):  # GA4 sometimes times out or returns 502/503; retry, switching between REST and gRPC
        cl = client if attempt % 2 == 0 else _ALT.setdefault("c", ga_client("grpc"))
        try:
            resp = cl.run_report(req, timeout=75); break
        except Exception as e:
            if attempt == 4 or time.time() - _T0 > 15 * 60 or not any(k in str(e) for k in ("Deadline", "502", "504", "503", "Unavailable", "429", "Internal", "Bad Gateway")): raise
            print(f"GA4 retry {attempt+1} after: {str(e)[:80]}", flush=True); time.sleep(10 * (attempt + 1))
    out = {k: [] for k in days} if isinstance(days, dict) else []
    for r in resp.rows:
        row = {d: v.value for d, v in zip(dims, r.dimension_values)}
        for m, v in zip(mets, r.metric_values):
            row[m] = float(v.value) if "." in v.value else int(v.value)
        if isinstance(days, dict): out[r.dimension_values[len(dims)].value].append(row)  # extra dateRange dimension
        else: out.append(row)
    return out

def event_filter(name):
    from google.analytics.data_v1beta.types import FilterExpression, Filter
    return FilterExpression(filter=Filter(field_name="eventName", string_filter=Filter.StringFilter(value=name)))

def dim_filter(field, value):
    from google.analytics.data_v1beta.types import FilterExpression, Filter
    return FilterExpression(filter=Filter(field_name=field, string_filter=Filter.StringFilter(value=value)))

# Where a job-application link was clicked (utm_source on links with utm_medium=job_app).
# "application" = older ?ref=app-… links, which don't say which document they were in.
APP_SOURCES = ["resume", "cover_letter", "email", "follow_up", "linkedin", "application_form", "application"]
GENERIC_CAMPAIGNS = ("", "(not set)", "(direct)", "(organic)", "(referral)")

def is_app(src, med, camp):
    """An application link: utm_medium=job_app, or a document source with a company code whose medium was
    stripped on the way (some mail systems drop utm_medium, and GA then reports it as "(not set)")."""
    s, m = (src or "").lower(), (med or "").lower()
    return m == "job_app" or (m == "(not set)" and s in APP_SOURCES and (camp or "").lower() not in GENERIC_CAMPAIGNS)

def app_filter():
    from google.analytics.data_v1beta.types import FilterExpression, FilterExpressionList, Filter
    return FilterExpression(and_group=FilterExpressionList(expressions=[
        FilterExpression(filter=Filter(field_name="sessionMedium", in_list_filter=Filter.InListFilter(values=["job_app", "(not set)"]))),
        FilterExpression(filter=Filter(field_name="sessionSource", in_list_filter=Filter.InListFilter(values=APP_SOURCES)))]))

def _blank():
    return {"sessions": 0, "users": 0, "engSec": 0, "events": {}, "places": [], "via": {}}

def app_detail(c, prop):
    """Per-application-link detail (last 90 days): what each company read, time spent, how many people,
    and which document the link was clicked in (via: resume / cover_letter / email / linkedin / application_form)."""
    f, D = app_filter, ["sessionCampaignName", "sessionSource", "sessionMedium"]
    ok = lambda r: is_app(r["sessionSource"], r["sessionMedium"], r["sessionCampaignName"])
    out = {}
    # per company and per document; rows are summed because a link can arrive with and without its medium
    for r in run(c, prop, D, ["sessions", "activeUsers", "userEngagementDuration"], 90, 2000, f()):
        if not ok(r): continue
        d = out.setdefault(r["sessionCampaignName"], _blank())
        v = d["via"].setdefault(r["sessionSource"], {"sessions": 0, "users": 0, "engSec": 0, "events": {}})
        for o in (d, v):
            o["sessions"] += r["sessions"]; o["users"] += r["activeUsers"]; o["engSec"] += r["userEngagementDuration"]
    for r in run(c, prop, D + ["eventName"], ["eventCount"], 90, 5000, f()):
        if not ok(r): continue
        d = out.setdefault(r["sessionCampaignName"], _blank())
        d["events"][r["eventName"]] = d["events"].get(r["eventName"], 0) + r["eventCount"]
        ve = d["via"].setdefault(r["sessionSource"], {"sessions": 0, "users": 0, "engSec": 0, "events": {}})["events"]
        ve[r["eventName"]] = ve.get(r["eventName"], 0) + r["eventCount"]
    places = {}
    for r in run(c, prop, D + ["city", "region", "countryId", "deviceCategory"], ["sessions", "userEngagementDuration"], 90, 3000, f()):
        if not ok(r) or r["sessionCampaignName"] not in out: continue
        k = (r["sessionCampaignName"], r["city"], r["region"], r["countryId"], r["deviceCategory"])
        p = places.setdefault(k, {"city": r["city"], "region": r["region"], "countryId": r["countryId"], "deviceCategory": r["deviceCategory"], "sessions": 0, "engSec": 0})
        p["sessions"] += r["sessions"]; p["engSec"] += r["userEngagementDuration"]
    for k, p in places.items(): out[k[0]]["places"].append(p)
    return out

def coords():
    """(city, country) -> lat/lon of the biggest city by that name, plus (city, country, state) for US cities."""
    try:
        import geonamescache
        gc = geonamescache.GeonamesCache(min_city_population=5000)
        states = {v["code"]: v["name"].lower() for v in gc.get_us_states().values()}
        best = {}
        for c in gc.get_cities().values():
            keys = [(c["name"].lower(), c["countrycode"])]
            if c["countrycode"] == "US" and c.get("admin1code") in states: keys.append((c["name"].lower(), "US", states[c["admin1code"]]))
            for k in keys:
                if k not in best or c["population"] > best[k][2]: best[k] = (c["latitude"], c["longitude"], c["population"])
        return best
    except Exception as e:
        print("no geonamescache:", e); return {}

def locate(geo, city, region, country_id):
    if country_id == "US" and region and region != "(not set)":
        # no state match: better no dot than a dot in the wrong state ("New York" is listed as "New York City")
        return geo.get((city.lower(), "US", region.lower())) or geo.get((city.lower() + " city", "US", region.lower()))
    return geo.get((city.lower(), country_id))

def pull():
    prop = os.environ["GA4_PROPERTY_ID"].strip()
    c = ga_client()
    geo = coords()
    U = ["activeUsers", "sessions"]
    ranges = {}
    R, n = RANGES, len(RANGES)  # one GA4 call per report covers 7, 30 and 90 days (fewer calls = fewer chances to hit a Google hiccup)
    tot_all = run(c, prop, [], ["activeUsers", "newUsers", "sessions", "screenPageViews", "engagedSessions", "userEngagementDuration", "averageSessionDuration"], R)
    nvr_all = run(c, prop, ["newVsReturning"], ["activeUsers"], R)
    cities_all = run(c, prop, ["city", "region", "country", "countryId"], U, R, 300 * n)
    countries_all = run(c, prop, ["country", "countryId"], U, R, 250 * n)
    regions_all = run(c, prop, ["region", "country"], U, R, 300 * n)
    src_all = run(c, prop, ["sessionSource", "sessionMedium", "sessionCampaignName"], U, R, 500 * n)
    dev_all = run(c, prop, ["deviceCategory"], U, R)
    br_all = run(c, prop, ["browser"], U, R, 50 * n)
    os_all = run(c, prop, ["operatingSystem"], U, R, 50 * n)
    evs_all = run(c, prop, ["eventName"], ["eventCount", "totalUsers"], R, 500 * n)
    try:  # needs the "Visitor org" custom dimension; skip quietly until GA4 has it
        orgs_all = run(c, prop, ["customEvent:visitor_org"], ["totalUsers", "eventCount"], R, 300 * n, event_filter("visitor_org"))
    except Exception as e:
        print("visitor_org not available yet:", str(e)[:200]); orgs_all = {k: [] for k in R}
    bots_all = run(c, prop, ["city"], ["activeUsers", "sessions"], R, 50 * n, bots=True)
    for key in R:
        t = tot_all[key][0] if tot_all[key] else {}
        nvr = {r["newVsReturning"]: r["activeUsers"] for r in nvr_all[key]}
        cities = cities_all[key]
        for r in cities:
            g = locate(geo, r["city"], r["region"], r["countryId"])
            if g: r["lat"], r["lon"] = round(g[0], 3), round(g[1], 3)
        countries, regions, src = countries_all[key], regions_all[key], src_all[key]
        ch = defaultdict(lambda: {"activeUsers": 0, "sessions": 0})
        for r in src:
            k = channel(r["sessionSource"], r["sessionMedium"], r["sessionCampaignName"])
            r["channel"] = k; ch[k]["activeUsers"] += r["activeUsers"]; ch[k]["sessions"] += r["sessions"]
        dev, br, os_, evs = dev_all[key], br_all[key], os_all[key], evs_all[key]
        orgs = [{"org": r["customEvent:visitor_org"], "users": r["totalUsers"], "isp": is_isp(r["customEvent:visitor_org"])}
                for r in orgs_all[key] if r["customEvent:visitor_org"] not in ("(not set)", "")]
        bot_rows = bots_all[key]
        bots = {"users": sum(r["activeUsers"] for r in bot_rows), "sessions": sum(r["sessions"] for r in bot_rows),
                "cities": [{"city": r["city"], "users": r["activeUsers"]} for r in bot_rows]}
        ranges[key] = {
            "bots": bots,
            "totals": t, "newVsReturning": nvr, "cities": cities, "countries": countries, "regions": regions,
            "sources": src, "channels": [{"channel": k, **v} for k, v in sorted(ch.items(), key=lambda x: -x[1]["activeUsers"])],
            "devices": dev, "browsers": br, "os": os_, "events": {r["eventName"]: {"count": r["eventCount"], "users": r["totalUsers"]} for r in evs},
            "orgs": orgs,
        }
    daily = run(c, prop, ["date", "newVsReturning"], ["activeUsers", "sessions", "screenPageViews"], 90, 1000)
    apps = run(c, prop, ["date", "sessionCampaignName", "sessionMedium", "sessionSource"], U, 90, 2000)
    apps = [r for r in apps if is_app(r["sessionSource"], r["sessionMedium"], r["sessionCampaignName"])]
    recent = run(c, prop, ["dateHour", "city", "region", "countryId", "sessionSource", "sessionMedium", "sessionCampaignName", "deviceCategory"], ["sessions", "userEngagementDuration"], 30, 1000)  # 30 days so the dashboard can match visits to emails you sent
    return ranges, daily, apps, recent, app_detail(c, prop)

# ---------- sample data (for testing) ----------
def sample():
    random.seed(7)
    today = dt.date.today()
    cities = [("San Diego","California","United States","US",32.716,-117.165,30),("La Jolla","California","United States","US",32.847,-117.274,12),
              ("Denver","Colorado","United States","US",39.739,-104.985,9),("Broomfield","Colorado","United States","US",39.920,-105.087,6),
              ("Salt Lake City","Utah","United States","US",40.761,-111.891,8),("Park City","Utah","United States","US",40.646,-111.498,5),
              ("Los Angeles","California","United States","US",34.052,-118.244,7),("Bozeman","Montana","United States","US",45.680,-111.039,3),
              ("New York","New York","United States","US",40.713,-74.006,4),("Seattle","Washington","United States","US",47.606,-122.332,2),
              ("Breckenridge","Colorado","United States","US",39.482,-106.038,3),("Vancouver","British Columbia","Canada","CA",49.283,-123.121,1),("London","England","United Kingdom","GB",51.507,-0.128,1)]
    srcs = [("linkedin","social","featured",28),("(direct)","(none)","(direct)",22),("google","organic","(organic)",9),("canva","redirect","old-portfolio",5),
            ("resume","pdf","resume",6),("email","signature","email-signature",4),("application","job_app","vail-resorts",4),("resume","job_app","alterra-ikon",2),
            ("email","job_app","alterra-ikon",1),("cover_letter","job_app","ucsd-extended-studies",2),("email","job_app","big-sky",1),("lnkd.in","referral","(referral)",3)]
    ranges = {}
    for key, days in RANGES.items():
        f = days / 30
        sc = lambda n: max(1, round(n * f * random.uniform(.8, 1.2))) if n * f >= .5 else 0
        cs = [{"city":a,"region":b,"country":c_,"countryId":d,"lat":la,"lon":lo,"activeUsers":sc(n),"sessions":sc(n*1.3)} for a,b,c_,d,la,lo,n in cities]
        cs = [x for x in cs if x["activeUsers"]]
        users = sum(x["activeUsers"] for x in cs)
        sr = [{"sessionSource":a,"sessionMedium":b,"sessionCampaignName":cc,"activeUsers":sc(n),"sessions":sc(n*1.3)} for a,b,cc,n in srcs]
        sr = [x for x in sr if x["activeUsers"]]
        ch = defaultdict(lambda: {"activeUsers":0,"sessions":0})
        for r in sr:
            k = channel(r["sessionSource"], r["sessionMedium"], r["sessionCampaignName"]); r["channel"]=k
            ch[k]["activeUsers"]+=r["activeUsers"]; ch[k]["sessions"]+=r["sessions"]
        cn = defaultdict(lambda: {"activeUsers":0,"sessions":0}); rg = defaultdict(lambda: {"activeUsers":0,"sessions":0})
        for x in cs:
            cn[(x["country"],x["countryId"])]["activeUsers"]+=x["activeUsers"]; cn[(x["country"],x["countryId"])]["sessions"]+=x["sessions"]
            rg[(x["region"],x["country"])]["activeUsers"]+=x["activeUsers"]; rg[(x["region"],x["country"])]["sessions"]+=x["sessions"]
        ev = {"page_view":(users*1.4,users),"user_engagement":(users*1.2,users),"scroll_25":(users*.8,users*.8),"scroll_50":(users*.62,users*.62),
              "scroll_75":(users*.44,users*.44),"scroll_100":(users*.29,users*.29),"work_email":(users*.5,users*.42),"work_social":(users*.33,users*.3),
              "work_print":(users*.18,users*.17),"work_web":(users*.2,users*.18),"work_brand":(users*.12,users*.11),"click_book_call":(users*.07,users*.06),
              "click_email":(users*.05,users*.05),"copy_email":(users*.03,users*.03),"click_linkedin":(users*.09,users*.08),"lightbox_open":(users*.6,users*.3),
              "reels_open":(users*.21,users*.2),"contact_form_submit":(users*.02,users*.02),"view_work":(users*.7,users*.7),"view_photos":(users*.45,users*.45),"view_contact":(users*.32,users*.32)}
        orgs = [("Comcast Cable Communications, LLC",9),("T-Mobile USA, Inc.",8),("Vail Resorts Inc",2),("University of California, San Diego",2),("Charter Communications Inc",5),("Alterra Mountain Company",1),("Akamai Technologies, Inc.",4)]
        ranges[key] = {
            "bots":{"users":sc(3),"sessions":sc(4),"cities":[{"city":"Boardman","users":sc(2)},{"city":"Ashburn","users":sc(1)}]},
            "totals":{"activeUsers":users,"newUsers":round(users*.78),"sessions":round(users*1.3),"screenPageViews":round(users*1.45),"engagedSessions":round(users*.9),
                      "userEngagementDuration":round(users*96),"averageSessionDuration":104.0},
            "newVsReturning":{"new":round(users*.78),"returning":users-round(users*.78)},
            "cities":cs,"countries":[{"country":k[0],"countryId":k[1],**v} for k,v in cn.items()],"regions":[{"region":k[0],"country":k[1],**v} for k,v in rg.items()],
            "sources":sr,"channels":[{"channel":k,**v} for k,v in sorted(ch.items(), key=lambda x:-x[1]["activeUsers"])],
            "devices":[{"deviceCategory":"mobile","activeUsers":round(users*.58),"sessions":0},{"deviceCategory":"desktop","activeUsers":round(users*.39),"sessions":0},{"deviceCategory":"tablet","activeUsers":max(1,round(users*.03)),"sessions":0}],
            "browsers":[{"browser":b,"activeUsers":round(users*p),"sessions":0} for b,p in [("Safari",.46),("Chrome",.38),("Edge",.08),("Firefox",.04),("Samsung Internet",.02)]],
            "os":[{"operatingSystem":b,"activeUsers":round(users*p),"sessions":0} for b,p in [("iOS",.47),("Macintosh",.22),("Windows",.19),("Android",.11)]],
            "events":{k:{"count":round(a),"users":round(b)} for k,(a,b) in ev.items()},
            "orgs":[{"org":o,"users":sc(n),"isp":is_isp(o)} for o,n in orgs if sc(n)],
        }
    daily = []
    for i in range(90):
        d = today - dt.timedelta(days=89-i); base = 2 + (i/90)*5 + (6 if i in (70,71,84) else 0)
        n = max(0, round(random.gauss(base, 1.6))); r = max(0, round(random.gauss(base*.25, .8)))
        for k, v in (("new", n), ("returning", r)):
            if v: daily.append({"date":d.strftime("%Y%m%d"),"newVsReturning":k,"activeUsers":v,"sessions":round(v*1.25),"screenPageViews":round(v*1.4)})
    apps = []
    for camp, ds in (("vail-resorts",[(2,"application"),(2,"application"),(5,"application"),(11,"application")]),("alterra-ikon",[(1,"email"),(6,"resume"),(6,"resume")]),
                     ("ucsd-extended-studies",[(3,"cover_letter"),(20,"resume")]),("big-sky",[(40,"email")])):
        for back, src in ds:
            apps.append({"date":(today-dt.timedelta(days=back)).strftime("%Y%m%d"),"sessionCampaignName":camp,"sessionMedium":"job_app","sessionSource":src,"activeUsers":1,"sessions":1})
    recent = []
    for h, city, reg, cid, s, m, cp, dv in [(1,"Broomfield","Colorado","US","application","job_app","vail-resorts","desktop"),(2,"Denver","Colorado","US","email","job_app","alterra-ikon","desktop"),(3,"San Diego","California","US","linkedin","social","featured","mobile"),
                                            (5,"Denver","Colorado","US","(direct)","(none)","(direct)","mobile"),(9,"Salt Lake City","Utah","US","resume","pdf","resume","desktop"),
                                            (20,"La Jolla","California","US","google","organic","(organic)","mobile"),(27,"Park City","Utah","US","canva","redirect","old-portfolio","mobile")]:
        t = dt.datetime.now() - dt.timedelta(hours=h)
        recent.append({"dateHour":t.strftime("%Y%m%d%H"),"city":city,"region":reg,"countryId":cid,"sessionSource":s,"sessionMedium":m,"sessionCampaignName":cp,"deviceCategory":dv,"sessions":1,"userEngagementDuration":random.randint(20,300)})
    ev = lambda names, extra={}: {**{n: 1 for n in names}, **extra}
    via = lambda **kw: {k: {"sessions": a, "users": b, "engSec": c_, "events": ev(e)} for k, (a, b, c_, e) in kw.items()}
    detail = {
        "vail-resorts": {"sessions": 4, "users": 2, "engSec": 412, "events": ev(["view_highlights","view_about","view_experience","view_work","view_contact","work_email","work_social","scroll_25","scroll_50","scroll_75"], {"click_book_call": 1, "lightbox_open": 3}),
                         "places": [{"city":"Broomfield","region":"Colorado","countryId":"US","deviceCategory":"desktop","sessions":3},{"city":"Denver","region":"Colorado","countryId":"US","deviceCategory":"mobile","sessions":1}],
                         "via": via(application=(4, 2, 412, ["view_highlights","view_about","view_work","click_book_call"]))},
        "alterra-ikon": {"sessions": 3, "users": 1, "engSec": 236, "events": ev(["view_highlights","view_about","view_work","view_photos","reels_open","work_social","scroll_25","scroll_50"]),
                         "places": [{"city":"Denver","region":"Colorado","countryId":"US","deviceCategory":"desktop","sessions":3}],
                         "via": via(resume=(2, 1, 180, ["view_highlights","view_about","view_work","work_social"]), email=(1, 1, 56, ["view_highlights","view_photos","reels_open"]))},
        "ucsd-extended-studies": {"sessions": 2, "users": 1, "engSec": 48, "events": ev(["view_highlights","view_about","scroll_25"]),
                         "places": [{"city":"La Jolla","region":"California","countryId":"US","deviceCategory":"desktop","sessions":2}],
                         "via": via(cover_letter=(1, 1, 30, ["view_highlights","view_about"]), resume=(1, 1, 18, ["view_highlights"]))},
        "big-sky": {"sessions": 1, "users": 1, "engSec": 14, "events": ev(["view_highlights"]),
                         "places": [{"city":"Bozeman","region":"Montana","countryId":"US","deviceCategory":"mobile","sessions":1}],
                         "via": via(email=(1, 1, 14, ["view_highlights"]))},
    }
    return ranges, daily, apps, recent, detail

# ---------- encrypt ----------
def encrypt(obj, passphrase):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
    salt, iv, it = os.urandom(16), os.urandom(12), 250000
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(passphrase.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(obj, separators=(",", ":")).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "alg": "AES-GCM/PBKDF2-SHA256", "iter": it, "salt": b(salt), "iv": b(iv), "data": b(ct),
            "generated_at": obj["generated_at"]}

if __name__ == "__main__":
    is_sample = "--sample" in sys.argv
    if not is_sample and not (os.environ.get("GA4_PROPERTY_ID") and os.environ.get("DASH_KEY")):
        print("DASH_KEY secret not set yet. Skipping."); sys.exit(0)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    status_path = os.path.join(os.path.dirname(OUT) or ".", "status.json")
    try:
        ranges, daily, apps, recent, detail = sample() if is_sample else pull()
    except Exception as e:  # Google was down: keep the last good numbers, record why, and don't fail the run (no failure emails)
        msg = str(e).splitlines()[0][:160]
        print("GA4 unavailable, keeping last stats:", msg)
        with open(status_path, "w") as f: json.dump({"ok": False, "checked_at": now, "error": msg}, f)
        sys.exit(0)
    with open(status_path, "w") as f: json.dump({"ok": True, "checked_at": now, "error": ""}, f)
    stats = {"generated_at": now, "sample": is_sample, "site": "justinbclose.com", "ranges": ranges, "daily": daily, "applications": apps, "appDetail": detail, "recent": recent}
    key = os.environ.get("DASH_KEY") or ("sample" if is_sample else None)
    if not key: sys.exit("DASH_KEY secret is missing")
    with open(OUT, "w") as f: json.dump(encrypt(stats, key), f)
    if "--plain" in sys.argv:
        with open(OUT.replace(".enc", ""), "w") as f: json.dump(stats, f, indent=1)
    print("wrote", OUT, "at", now)
