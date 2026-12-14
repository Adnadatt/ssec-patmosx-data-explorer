# patmosxDataExplorer.py

import io, base64, asyncio, time, uuid, traceback
import pandas as pd
from sanic import Sanic
from sanic.response import raw, file as sanic_file, json as sanic_json
import warnings
warnings.filterwarnings("ignore", message=".*get_event_loop_policy.*")
import os
import plot_utils as pu
import l3_utils
from products_l2bc import PRODUCTS as L2BC_PRODUCTS

from dataclasses import dataclass, field
from typing import Optional
from sanic_ext import validate

PREFIX = '/patmosx/access/data-visualizer'

app = Sanic("PatmosxDataExplorer")
app.static(f'{PREFIX}/static', './static')

# set timeouts
app.config.REQUEST_TIMEOUT = 600
app.config.RESPONSE_TIMEOUT = 600
app.config.KEEP_ALIVE_TIMEOUT = 75

@dataclass
class L3GenerateQuery:
    product: str = 'cloud_fraction'
    platform: str = ''
    start: Optional[str] = None
    end: Optional[str] = None
    plotType: str = 'meanmap'
    node: str = 'both'
    surface: str = 'all'
    angle: str = 'all'
    features: str = ''
    cmap: str = 'viridis'
    min: float = 0.0
    max: float = 1.0
    w: float = -180.0
    e: float = 180.0
    s: float = -90.0
    n: float = 90.0
    cloud_mode: str = 'all'
    cloud_phases: str = ''

@app.get(f'{PREFIX}/api/borders')
async def borders(request):
    # returns a transparent PNG w/ coastlines & borders, fetched once & cached by browser
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    
    w = float(request.args.get('w', -180))
    e = float(request.args.get('e', 180))
    s = float(request.args.get('s', -90))
    n = float(request.args.get('n', 90))

    def render():
        fig = plt.figure(figsize=(10,5))
        ax = plt.axes(projection=ccrs.PlateCarree())
        ax.set_extent([w,e,s,n], crs=ccrs.PlateCarree())
        ax.set_facecolor('none')
        fig.patch.set_alpha(0)
        ax.add_feature(cfeature.COASTLINE)
        ax.add_feature(cfeature.BORDERS)
        buf = io.BytesIO()
        fig.savefig(buf, format='png', dpi=110, bbox_inches='tight', transparent=True)
        plt.close(fig)
        buf.seek(0)
        return buf.read()
    
    loop = asyncio.get_event_loop()
    png = await loop.run_in_executor(None, render)
    return raw(png, content_type='image/png',
               headers={'Cache-Control': 'public, max-age=86400'})

@app.before_server_start
async def load_data(app):
    print("Loading l2bc file index...")
    app.ctx.l2bc_files = pd.read_pickle('l2bc_files.pickle')
    app.ctx.l2bc_products = L2BC_PRODUCTS

    print("Loading l3 file index...")
    app.ctx.l3_files = pd.read_pickle('l3_files.pickle')
    app.ctx.meanmap_cache = {}
    app.ctx.timeseries_cache = {}
    app.ctx.trendmap_cache = {}

    app.ctx.jobs = {} # job_id -> {status, stage, done, total, result, error, updated}

    print(f"L2BC: {len(app.ctx.l2bc_files)} rows | L3: {len(app.ctx.l3_files)} files")

# serves the html page
@app.route(f"{PREFIX}/")
async def index(request):
    return await sanic_file("index.html")

# ───────── LEVEL 2BC  ───────────────────────────────────────────────
@app.get(f'{PREFIX}/api/l2bc/products')
async def l2bc_products(request):
    products = request.app.ctx.l2bc_products;
    return sanic_json([
        {'value': k, 'label': v['label'], 'unit': v['unit']}
        for k, v in products.items()
    ])

@app.get(f'{PREFIX}/api/l2bc/platforms')
async def l2bc_platforms(request):
    files = request.app.ctx.l2bc_files
    return sanic_json(sorted(files.index.get_level_values('platform').unique().tolist()))

@app.get(f'{PREFIX}/api/l2bc/dates')
async def l2bc_dates(request):
    files = request.app.ctx.l2bc_files
    platform, node = request.args.get('platform'), request.args.get('node')
    try:
        loc = files.index.get_loc((platform, node))
    except KeyError:
        return sanic_json([])
    dates = files.index[loc].get_level_values('date')
    return sanic_json(sorted({d.strftime('%Y-%m-%d') for d in dates}))

@app.get(f'{PREFIX}/api/l2bc/generate')
async def l2bc_generate(request):
    files,products = request.app.ctx.l2bc_files, request.app.ctx.l2bc_products
    platform = request.args.get('platform')
    node     = request.args.get('node')
    date     = request.args.get('date')
    product  = request.args.get('product')

    if product not in products:
        return sanic_json({'error': f'Unknown product: {product}'}, status=400)
    variable = products[product]['variable']

    try:
        f = files[variable].loc[platform, node, date]
    except KeyError:
        f = None
    if f is None or pd.isna(f):
        return sanic_json({'error': 'No file for that platform/node/date.'}, status=404)

    loop = asyncio.get_event_loop()
    img = await loop.run_in_executor(None, pu.plot_l2bc, f, 3)
    fp = io.BytesIO()
    img.save(fp, format='PNG')
    fp.seek(0)
    return sanic_json({'img': 'data:image/png;base64' + base64.b64encode(fp.read()).decode()})

@app.get(f'{PREFIX}/api/l2bc/date-range')
async def l2bc_date_range(request):
    files = request.app.ctx.l2bc_files
    dates = files.index.get_level_values('date')
    if len(dates) == 0:
        return sanic_json({'min': None, 'max': None})
    return sanic_json({
        'min': dates.min().strftime('%Y-%m'),
        'max': dates.max().strftime('%Y-%m'),
    })

# ───────── LEVEL 3  ─────────────────────────────────────────────────
@app.get(f"{PREFIX}/api/l3/platforms")
async def l3_platforms(request):
    files = request.app.ctx.l3_files
    return sanic_json(sorted(files['platform'].unique().tolist()))

@app.get(f'{PREFIX}/api/l3/generate')
@validate(query=L3GenerateQuery)
async def l3_generate(request, query:L3GenerateQuery):
    # validates quickly, return job id for progress tracking
    # browser polls /api/l3/progress until job is done
    errors, clean = sanitize_l3_params(request)
    if errors:
        return sanic_json({'error': '; '.join(errors)}, status=400)
    if not clean['platforms']:
        return sanic_json({'error': 'Select at least one platform.'}, status=400)

    w = clamp(float(request.args.get('w', -180)), -180, 180)
    e = clamp(float(request.args.get('e', 180)), -180, 180)
    s = clamp(float(request.args.get('s', -90)), -90, 90)
    n = clamp(float(request.args.get('n', 90)), -90, 90)
    if s >= n:
        return sanic_json({'error': 'South latitude must be less than North latitude.'}, status=400)

    start      = request.args.get('start')
    end        = request.args.get('end')
    subset = l3_utils.filter_files(request.app.ctx.l3_files, clean['product'], clean['platforms'], start, end)
    if subset.empty:
            return sanic_json({'error': 'No files found for those parameters.'}, status=404)

    node = clean['node']
    cloud_mode = request.args.get('cloud_mode', 'all')
    params = {
        'product':   clean['product'],
        'platforms': clean['platforms'],
        'plot_type': clean['plot_type'],
        'surface':   clean['surface'],
        'angle':     clean['angle'],
        'features':  clean['features'],
        'phases':    clean['phases'] if cloud_mode == 'phase' else None, 
        'nodes':     ['asc', 'des'] if node == 'both' else [node],
        'start':     start,
        'end':       end,
        'bbox':      (w, e, s, n),
        'subset':    subset,
        'cmap':      sanitize_cmap(request.args.get('cmap', 'viridis')),
        'min':       float(request.args.get('min', 0)),
        'max':       float(request.args.get('max', 1)),
        'trend_range':   parse_range(request, 'min', 'max'),
        'mean_range':    parse_range(request, 'mean_min', 'mean_max'),
        'overall_range': parse_range(request, 'overall_min', 'overall_max'),
        'monthly_range': parse_range(request, 'monthly_min', 'monthly_max'),
    }

    job_id = uuid.uuid4().hex # server generated, so two user's won't collide
    request.app.ctx.jobs[job_id] = {'status': 'running', 'stage': 'Queued', 'done': 0, 'total': 1,
                                    'result': None, 'error': None, 'updated': time.time()}
    request.app.add_task(run_l3_job(request.app, job_id, params))
    return sanic_json({'job_id': job_id}, status=202)

async def run_l3_job(app, job_id, params):
    # runs in bg after /generate already returned
    job = app.ctx.jobs[job_id]



    def progress(done, total):
        # called from the worker thread by compute_*
        job.update(stage='Reading files', done=done, total=total, updated=time.time())

    try:
        job.update(stage='Reading files')
        result = await _l3_work(app, params, progress, job)
        job.update(status='done', stage='Done', result=result, updated=time.time())

    except Exception as exc:
        traceback.print_exc()
        job.update(status='error', error=f'Server error while generating plot: {exc}', updated=time.time())

async def _l3_work(app, params, progress, job):
    loop = asyncio.get_running_loop()
    product, subset, bbox = params['product'], params['subset'], params['bbox']
    nodes, phases, surface, angle = params['nodes'], params['phases'], params['surface'], params['angle']
    cache_key = make_cache_key(product, phases, params['platforms'], params['start'], params['end'], nodes, surface, angle, bbox)
    plot_type = params['plot_type']

    if plot_type == 'meanmap':
        mm_cache = app.ctx.meanmap_cache
        if cache_key not in mm_cache:
            lat, lon, meanmap = await loop.run_in_executor(None, l3_utils.compute_meanmap, subset, product, bbox, nodes, phases, surface, angle, progress)
            mm_cache[cache_key] = {"lat":lat, "lon":lon, "meanmap":meanmap, "subset":subset, "product":product, "bbox":bbox}
        cached = mm_cache[cache_key]
        job.update(stage='Rendering plot', updated=time.time())
        img = await loop.run_in_executor(None, l3_utils.render_meanmap, cached["lat"], cached["lon"], cached["meanmap"], cached["subset"], cached["product"], cached["bbox"], params['cmap'], params['min'], params['max'], params['features'], phases)
        return {"img": img, "cache_key": cache_key,"plot_type": "meanmap"}
    elif plot_type == 'timeseries':
        ts_cache = app.ctx.timeseries_cache
        if cache_key not in ts_cache:
            ts_data, precomputed = await loop.run_in_executor(None, l3_utils.compute_timeseries, subset, product, bbox, nodes, phases, surface, angle, progress)
            ts_cache[cache_key] = {'ts_data': ts_data, 'precomputed': precomputed, 'product': product}
        cached = ts_cache[cache_key]
        job.update(stage='Rendering plots', updated=time.time())
        img1, img2, img3, colors = await loop.run_in_executor(None, l3_utils.render_timeseries, cached['ts_data'], cached['precomputed'], cached['product'], None, True, True, True, params['mean_range'], params['overall_range'], params['monthly_range'], phases)
        
        return {'plot_type': 'timeseries', 'img_mean': img1, 'img_overall': img2, 'img_monthly': img3, 'platforms': list(cached['ts_data'].keys()), 'colors': colors, 'cache_key': cache_key }
    elif plot_type == 'trendmap':
        tm_cache = app.ctx.trendmap_cache
        if cache_key not in tm_cache:
            lat, lon, slope = await loop.run_in_executor(None, l3_utils.compute_trendmap, subset, product, bbox, nodes, phases, surface, angle, progress)
            tm_cache[cache_key] = {'lat': lat, 'lon': lon, 'slope': slope,
                                    'subset': subset, 'product': product, 'bbox': bbox}
        cached = tm_cache[cache_key]
        job.update(stage='Rendering plot', updated=time.time())
        img = await loop.run_in_executor(None, l3_utils.render_trendmap,  cached['lat'], cached['lon'], cached['slope'], cached['subset'], cached['product'], cached['bbox'], params['cmap'], params['trend_range'], params['features'], phases)
        return {'img': img, 'cache_key': cache_key, 'plot_type': 'trendmap'}

    raise ValueError(f"Unknown plot_type: {plot_type}")

@app.get(f'{PREFIX}/api/l3/progress')
async def l3_progress(request):
    # poll target, returns status/progress, returns plot payload when done
    job_id = sanitize_job_id(request.args.get('job_id'))
    job = request.app.ctx.jobs.get(job_id) if job_id else None
    if job is None:
        return sanic_json({'status': 'error', 'error': 'Job not found (it may have expired or the server restarted). Please generate again.'}, status=404)

    body = {'status': job['status'], 'stage': job['stage'], 'done': job['done'], 'total': job['total']}

    if job['status'] == 'done':
        body['result'] = job['result']
    elif job['status'] == 'error':
        body['error'] = job['error']
    return sanic_json(body)

JOB_TTL_SECONDS = 15*60 # 15 minutes

@app.after_server_start
async def start_job_cleanup(app):
    app.add_task(cleanup_jobs(app))

async def cleanup_jobs(app):
    # drops finished/failed jobs (and their base64 imgs) 15 mins after they last changed
    while True:
        await asyncio.sleep(60)
        now = time.time()
        stale = [jid for jid, job in app.ctx.jobs.items()
                 if job['status'] != 'running' and now - job['updated'] > JOB_TTL_SECONDS]

        for jid in stale:
            app.ctx.jobs.pop(jid, None)

@app.get(f'{PREFIX}/api/l3/rerender-meanmap')
async def rerender_meanmap(request):
    cache = request.app.ctx.meanmap_cache
    cache_key = request.args.get('cache_key')
    if cache_key not in cache:
        return sanic_json({"error":"cache expired"}, status=404)
    
    cmap = request.args.get("cmap", "viridis")
    min = float(request.args.get("min",0))
    max = float(request.args.get("max",1))
    features = request.args.get("features", "")
    features = [f for f in features.split(",") if f]

    cached = cache[cache_key]
    loop = asyncio.get_event_loop()
    img = await loop.run_in_executor(None,l3_utils.render_meanmap,cached["lat"],cached["lon"],cached["meanmap"],cached["subset"],cached["product"],cached["bbox"],cmap,min,max,features)
    return sanic_json({"img":img})
        
@app.get(f'{PREFIX}/api/l3/rerender-timeseries')
async def rerender_timeseries(request):
    cache = request.app.ctx.timeseries_cache
    cache_key = request.args.get('cache_key')
    if cache_key not in cache:
        return sanic_json({"error":"cache expired"}, status=404)
    
    raw = request.args.get('platforms');
    if raw is None:
        active = []
    else:
        active = [p for p in raw.split(',') if p]
    show_trend_mean = request.args.get('show_trend_mean', 'true') == 'true'
    show_trend_overall = request.args.get('show_trend_overall', 'true') == 'true'
    show_trend_monthly = request.args.get('show_trend_monthly', 'true') == 'true'

    mean_range = parse_range(request, 'mean_min', 'mean_max')
    overall_range = parse_range(request, 'overall_min', 'overall_max')
    monthly_range = parse_range(request, 'monthly_min', 'monthly_max')

    cached = cache[cache_key]
    loop = asyncio.get_event_loop()
    img1, img2, img3, _ = await loop.run_in_executor(None, l3_utils.render_timeseries, 
                                                     cached['ts_data'], cached['precomputed'], cached['product'], 
                                                     active, show_trend_mean, show_trend_overall, show_trend_monthly, 
                                                     mean_range, overall_range, monthly_range)

    return sanic_json({'img_mean':img1, 'img_overall':img2, 'img_monthly': img3})
    
def make_cache_key(product, phases, platforms, start, end, nodes, surface, angle, bbox):
    phase_str = ','.join(sorted(phases)) if phases else 'all'
    return '|'.join([
        product, phase_str, ','.join(sorted(platforms)), str(start), str(end),
        ','.join(nodes), surface, angle, ','.join(str(x) for x in bbox)
    ])

@app.get(f'{PREFIX}/api/l3/rerender-trendmap')
async def rerender_trendmap(request):
    cache = request.app.ctx.trendmap_cache
    cache_key = request.args.get('cache_key')
    if cache_key not in cache:
        return sanic_json({"error":"cache expired"}, status=404)

    cmap = request.args.get("cmap", "bwr")
    trend_range = parse_range(request, 'min', 'max')
    features = [f for f in request.args.get('features', '').split(',') if f]
    cached = cache[cache_key]
    loop = asyncio.get_event_loop()
    img = await loop.run_in_executor(None, l3_utils.render_trendmap, cached['lat'], cached['lon'], cached['slope'], cached['subset'], cached['product'], cached['bbox'], cmap, trend_range, features)
    return sanic_json({'img': img})

@app.get(f'{PREFIX}/api/l3/download')
async def l3_download(request):
    cache_key = request.args.get('cache_key')
    plot_type = request.args.get('plotType', 'meanmap')

    if plot_type == 'meanmap':
        cache = request.app.ctx.meanmap_cache
        if cache_key not in cache:
            return sanic_json({"error":"cache expired"}, status=404)
        cached = cache[cache_key]
        loop = asyncio.get_event_loop()
        path = await loop.run_in_executor(None, l3_utils.build_meanmap_nc, cached)
    elif plot_type == 'timeseries':
        cache = request.app.ctx.timeseries_cache
        if cache_key not in cache:
            return sanic_json({"error":"cache expired"}, status=404)
        cached = cache[cache_key]
        loop = asyncio.get_event_loop()
        path = await loop.run_in_executor(None, l3_utils.build_timeseries_nc, cached)
    elif plot_type == 'trendmap':
        cache = request.app.ctx.trendmap_cache
        if cache_key not in cache:
            return sanic_json({"error":"cache expired"}, status=404)
        cached = cache[cache_key]
        loop = asyncio.get_event_loop()
        path = await loop.run_in_executor(None, l3_utils.build_trendmap_nc, cached)
    else:
        return sanic_json({'error': f'Unknown plot type: {plot_type}'}, status=400)
    
    # stream the file, clean up after
    resp = await sanic_file(
        path,
        mime_type='application/x-netcdf',
        headers={'Content-Disposition': f'attachment; filename="patmosx_{plot_type}.nc"'}
    )
    os.unlink(path)
    return resp

def parse_range(request, min_key, max_key):
    # returns (min, max) as floats, or None if either side is blank/missing
    raw_min = request.args.get(min_key, '')
    raw_max = request.args.get(max_key, '')
    if raw_min == '' or raw_max == '':
        return None
    try:
        return (float(raw_min), float(raw_max))
    except ValueError:
        return None

@app.get(f'{PREFIX}/api/l3/date-range')
async def l3_date_range(request):
    files = request.app.ctx.l3_files
    if files.empty:
        return sanic_json({'min': None, 'max': None})
    return sanic_json({
        'min': files['date'].min().strftime('%Y-%m'),
        'max': files['date'].max().strftime('%Y-%m'),
    })

# ───────── SANITIZATION  ────────────────────────────────────────────
ALLOWED_SURFACES = {'all', 'ocean', 'land'}
ALLOWED_ANGLES = {'all', 'nadir'}
ALLOWED_NODES = {'both', 'asc', 'des'}
ALLOWED_PLOT_TYPES = {'meanmap', 'timeseries', 'trendmap'}
ALLOWED_PHASES = {'water', 'supercooled_water', 'ice'}
ALLOWED_FEATURES = {'coasts', 'countries', 'states'}
ALLOWED_PRODUCTS = set(l3_utils.PRODUCT_META.keys())

def sanitize_l3_params(request):
    errors = []

    product = request.args.get('product', 'cloud_fraction')
    if product not in ALLOWED_PRODUCTS:
        errors.append(f"Unknown product: {product}")

    surface = request.args.get('surface', 'all').lower()
    if surface not in ALLOWED_SURFACES:
        errors.append(f"Unknown surface: {surface}")

    angle = request.args.get('angle', 'all')
    if angle not in ALLOWED_ANGLES:
        errors.append(f"Unknown angle: {angle}")

    node = request.args.get('node', 'both')
    if node not in ALLOWED_NODES:
        errors.append(f"Invalid node: {node}")

    plot_type = request.args.get('plotType', 'meanmap')
    if plot_type not in ALLOWED_PLOT_TYPES:
        errors.append(f"Invalid plotType: {plot_type}")

    features = [f for f in request.args.get('features', '').split(',') if f]
    bad_features = set(features) - ALLOWED_FEATURES
    if bad_features:
        errors.append(f"Invalid features: {bad_features}")

    phases_raw = request.args.get('cloud_phases', '')
    phases = [p for p in phases_raw.split(',') if p]
    bad_phases = set(phases) - ALLOWED_PHASES
    if bad_phases:
        errors.append(f"Invalid cloud_phases: {bad_phases}")

    platforms = [p for p in request.args.get('platform', '').split(',') if p]
    known_platforms = set(request.app.ctx.l3_files['platform'].unique())
    bad_platforms = set(platforms) - known_platforms
    if bad_platforms:
        errors.append(f"Unknown platforms: {bad_platforms}")

    return errors, {
        'product': product, 'surface': surface, 'angle': angle, 'node': node,
        'plot_type': plot_type, 'features': features, 'phases': phases, 'platforms': platforms,
    }

ALLOWED_CMAPS = {
    'viridis', 'bwr', 'turbo', 'magma', 'managua', 'gray',
    'RdBu', 'coolwarm', 'PRGn', 'BrBG', 'PuOr',
}

def sanitize_cmap(cmap):
    base = cmap[:-2] if cmap.endswith('_r') else cmap
    if base not in ALLOWED_CMAPS:
        return 'viridis'
    return cmap

def clamp(val, lo, hi):
    return max(lo, min(hi, val))

import re
JOB_ID_RE = re.compile(r'^[a-zA-Z0-9\-]{1,64}$')

def sanitize_job_id(job_id):
    if job_id and JOB_ID_RE.match(job_id):
        return job_id
    return None

if __name__ == "__main__":
    app.run()
