"""Small, closed information broker for confirmed Quick turns only."""
import ast
from datetime import datetime
from decimal import Decimal, localcontext
import json
import operator
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

FRESH = re.compile(r"\b(weather|temperature|rain\w*|windy?|forecast|tomorrow|tonight|today|now|currently|current|newest|latest|live|news|results?|scores?|won|prices?|costs?|rate[s]?|exchange|research|search|check|verify|online|internet|look up|web|calculate|percent|yesterday|last night|this week|next week|convert)\b|[\d%]", re.I)
PRIVATE = re.compile(r'@|://|[/\\]|\d{7}|(?:\d+\.){2}|\w{35}|\b(?:localhost|password|passcode|pin|token|secret|api key|address|medical record|bank account|credential|e-?mail|phone number|private key|otp)\b',re.I)


def function(name, description, *keys):
    return dict(type='function',name=name,description=description,strict=True,
                parameters=dict(type='object',properties={k:{'type':'string'} for k in keys},
                                required=list(keys),additionalProperties=False))


TOOLS = [function('forecast','Current weather and next seven days. City name only and two-letter country code (empty if unknown). Ask if city unknown.', 'city','country'),
         function('public_search','Look up current facts or research. Short public keywords from the user, no personal details or URLs.', 'query'),
         function('exchange','Reference currency conversion. ISO codes, decimal amount as a string or 1 for rate.', 'base','target','amount'),
         function('calculate','Arithmetic. Use decimal digits, parentheses, + - * / ** only. Express percentages as /100.', 'expression')]


def calculate(expression):
    if not isinstance(expression,str) or not re.fullmatch(r'[0-9.()+*/ -]{1,150}',expression):
        raise ValueError('invalid expression')
    expression=expression.strip()
    try: tree=ast.parse(expression,mode='eval')
    except SyntaxError: raise ValueError('invalid expression') from None
    if sum(1 for _ in ast.walk(tree))>72: raise ValueError('too complex')
    ops={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,ast.Div:operator.truediv,ast.Pow:operator.pow}
    def visit(n):
        if isinstance(n,ast.Constant) and type(n.value) in (int,float):
            x=Decimal(ast.get_source_segment(expression,n))
        elif isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.UAdd,ast.USub)):
            a=visit(n.operand); x=-a if isinstance(n.op,ast.USub) else a
        elif isinstance(n,ast.BinOp) and type(n.op) in ops:
            a,b=visit(n.left),visit(n.right)
            if isinstance(n.op,ast.Pow) and (abs(b)>32 or b!=int(b)): raise ValueError('exponent')
            x=ops[type(n.op)](a,b)
        else: raise ValueError('invalid expression')
        if not x.is_finite() or abs(x.adjusted())>100: raise ValueError('limit')
        return x
    with localcontext() as ctx:
        ctx.prec=32
        return format(visit(tree.body).normalize(),'f')


def _get(url,**params):
    import httpx
    with httpx.stream('GET',url,params=params,timeout=5,follow_redirects=False,trust_env=False) as r:
        r.raise_for_status()
        data=bytearray()
        for buf in r.iter_bytes():
            if len(buf)+len(data)>65536: raise ValueError('oversized')
            data.extend(buf)
    return json.loads(data)


def _validate_location(city,country):
    if not re.fullmatch('[A-Z]{2}|',country) or not re.fullmatch(r"[^\W\d_][^\d_]{1,69}",city):
        raise ValueError('location')


def forecast(city,country):
    _validate_location(city,country)
    params={'countryCode':country} if country else {}
    places=_get('https://geocoding-api.open-meteo.com/v1/search',name=city,language='en',count=3,**params).get('results',[])
    if not places: return {'clarify':'Ask for the city and country.'}
    place=places[0]
    if country and place['country_code']!=country: raise ValueError('wrong place')
    data=_get('https://api.open-meteo.com/v1/forecast',latitude=float(place['latitude']),longitude=float(place['longitude']),
              current='temperature_2m,weather_code,wind_speed_10m,precipitation',timezone='auto',forecast_days=8,
              daily='weather_code,temperature_2m_min,temperature_2m_max,precipitation_probability_max,wind_speed_10m_max,wind_gusts_10m_max,uv_index_max')
    local=datetime.now(ZoneInfo(data['timezone'])).date().isoformat()
    if data['daily']['time'][0]!=local or not data['current']['time'].startswith(local): raise ValueError('stale forecast')
    return dict(source='Open-Meteo',location=[place['name'],place.get('admin1'),place['country_code']],
                local_today=local,current=data['current'],daily=data['daily'],units='Celsius, km/h, mm, percent, WMO codes')


def search(query):
    # Only result metadata. Never visit a returned link, expose a browser or extract arbitrary URLs.
    import logging
    from tools.web_tools import web_search_tool
    # The isolated synchronous text worker must not log queries via the provider.
    previous=logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        raw=json.loads(web_search_tool(query,limit=6))
    finally:
        logging.disable(previous)
    if raw.get('success') is not True: raise ValueError('search unavailable')
    hits=[]
    for item in raw['data']['web'][:6]:
        link=urlsplit(item.get('url') or '')
        if link.scheme not in ('http','https') or not link.hostname or not item.get('description'): continue
        hits.append(dict(domain=link.hostname[:120],title=(item.get('title') or '')[:150],snippet=item['description'][:750]))
    if not hits: raise ValueError('no evidence')
    return hits


def _tracked(activity,code,fn,*args):
    # Called only at dispatch, after the broker's input and privacy checks.
    if activity is not None: activity(code)
    try:
        result=fn(*args)
    except Exception:
        if activity is not None: activity('lookup_failed')
        raise
    if activity is not None:
        activity('lookup_failed' if isinstance(result,dict) and 'clarify' in result else 'thinking')
    return result


def _exchange(base,target,amount):
    # Only currency codes leave the worker, not the transaction amount.
    data=_get('https://api.frankfurter.dev/v1/latest',base=base,symbols=target)
    day=datetime.fromisoformat(data['date']).date()
    if data['base']!=base or not 0<=(datetime.now(ZoneInfo('Europe/Berlin')).date()-day).days<=7:
        raise ValueError('stale or mismatched rates')
    rate=Decimal(str(data['rates'][target]))
    if not rate.is_finite() or rate<=0: raise ValueError('bad rate')
    return dict(source='Frankfurter reference rate, not a live bank quote',date=data['date'],base=base,
                target=target,amount=amount,rate=str(rate),converted=str(rate*Decimal(amount)))


def lookup(name,args,turns,*,activity=None):
    if not isinstance(args,dict): raise ValueError('arguments')
    if name=='calculate' and set(args)=={'expression'}:
        return dict(expression=args['expression'],result=_tracked(activity,'calculate',calculate,args['expression']))
    if name=='exchange' and set(args)=={'base','target','amount'}:
        base,target,amount=args['base'],args['target'],args['amount']
        if not all(re.fullmatch('[A-Z]{3}',c) for c in (base,target)) or not re.fullmatch(r'\d{1,13}(?:\.\d{1,6})?',amount):
            raise ValueError('currency inputs')
        return _tracked(activity,'exchange',_exchange,base,target,amount)
    if name=='forecast' and set(args)=={'city','country'}:
        value=args['city']
    elif name=='public_search' and set(args)=={'query'}:
        value=args['query']
    else: raise ValueError('not allowed')
    if not isinstance(value,str) or not re.fullmatch(r"[\w .,'’+%\-]{2,180}",value) or PRIVATE.search(value):
        raise ValueError('not public')
    # Require a connection to recent *user* words. Never export background, TTS context or a private turn.
    spoken=[t.rsplit('not confirmed heard.]\n',1)[-1] for t in turns[::2][-3:]]
    if PRIVATE.search(spoken[-1]): raise ValueError('sensitive turn')
    def words(s): return set(re.findall(r'\w+',s.casefold().replace('’','').replace("'",'')))
    origin=words(' '.join(x for x in spoken if not PRIVATE.search(x)))
    tokens=words(value)
    if not tokens & origin: raise ValueError('unrelated')
    if name=='forecast':
        if not tokens <= origin: raise ValueError('unknown place')
        city=place_name(value)
        _validate_location(city,args['country'])  # reject before announcing any external lookup
        return _tracked(activity,'weather',forecast,city,args['country'])
    public=words('news latest current today results date official government facts science data name names rate rates exchange price prices cost comparison review reviews dollar dollars usd gbp eur currency to in of on for')
    public.add(str(datetime.now().year))
    if not tokens <= origin | public: raise ValueError('private keywords')
    return _tracked(activity,'search',search,value)


def place_name(city):
    # Normalize typography without inferring a location.
    return city.replace("’", "'")


def simple_weather(text,*,activity=None):
    # Full matches only. Let the model handle qualifiers, corrections and complex advice.
    match=re.fullmatch(r"(?:what(?:'s|’s| is| will) (?:the )?|how(?:'s|’s| is) (?:the )?|(?:the )?)"
                       r"(?:weather|temperature|forecast)(?: be)?(?: like)? (?:in|for|at) "
                       r"([^\W_\d]+(?:[ '’\-][^\W_\d]+){0,4}) (today|tomorrow)[?.!]*",text.strip(),re.I)
    if not match or PRIVATE.search(text): return None
    city,day=match.groups()
    city=place_name(city)
    if re.search(r'\b(my|here|there|us|at|the|near|actually|but|and|not|if|tomorrow|today|or)\b',city,re.I): return None
    try:
        data=lookup('forecast',dict(city=city,country=''),[text],activity=activity)
        place,region,cc=data['location']
        if place.casefold()!=city.casefold(): raise ValueError('location')
        location=f'{place}, {region or cc}'
        daily=data['daily']; i=int(day.lower()=='tomorrow')
        low,high,rain,wind,gust,uv=(daily[k][i] for k in ('temperature_2m_min','temperature_2m_max',
            'precipitation_probability_max','wind_speed_10m_max','wind_gusts_10m_max','uv_index_max'))
        return (f'In {location} {day.lower()}, expect a high of {high:.0f} and a low of {low:.0f} degrees Celsius. '
                f'Open-Meteo puts the chance of rain at {rain:.0f}%, with winds up to {wind:.0f} kilometres per hour '
                f'and gusts to {gust:.0f}. The UV index peaks at {uv:.1f}.')
    except Exception:
        # Matching request already had its one attempt; no second lookup.
        return "I couldn't verify the forecast. Which city and country should I check?"
