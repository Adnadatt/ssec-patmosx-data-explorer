# l3_utils.py

import io
import base64
import numpy as np
import netCDF4
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import cartopy.crs as ccrs
import cartopy.feature as cfeature
from collections import defaultdict
import tempfile

def fig_to_b64(fig):
    # convert a matplotlib figure to a base64 PNG data url
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=110, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return 'data:image/png;base64,' + base64.b64encode(buf.read()).decode()

def filter_files(df, product, platforms, start, end):
    # subset the l3 file index by product, platform list, and date range
    # returns a filtered dataframe sorted by date
    mask = df['key'] == product
    if platforms:
        mask &= df['platform'].isin(platforms)
    if start:
        mask &= df['date'] >= pd.Timestamp(start)
    if end:
        mask &= df['date'] <= pd.Timestamp(end)
    return df[mask].sort_values('date').reset_index(drop=True)

DIM_LON = 0
DIM_LAT = 1
DIM_CTYPE = 2
DIM_ANGLE = 3
DIM_SURF = 4
DIM_NODE = 5
NODE_IDX = {'asc': 0, 'des': 1}
SURFACE_IDX = {'ocean': 0, 'land': 1}
ANGLE_IDX = {'nadir': 0, 'all': 1}
PHASE_IDX_FRACTION = {'water':1, 'supercooled_water':2, 'ice':3}
TOTAL_IDX = [0,1,2,3]
PHASE_IDX_MEAN = {'water':0, 'supercooled_water':1, 'ice':2}

PRODUCT_META = {
    'cloud_fraction':         {'units': '%',   'long_name': 'Cloud Fraction',         'type': 'fraction',      'counts_var': 'counts_all'},
    'cloud_top_pressure':     {'units': 'hPa', 'long_name': 'Cloud Top Pressure',     'type': 'weighted_mean', 'counts_var': 'counts'},
    'cloud_top_temperature':  {'units': 'K',   'long_name': 'Cloud Top Temperature',  'type': 'weighted_mean', 'counts_var': 'counts'},
    'cloud_top_height':       {'units': 'km',  'long_name': 'Cloud Top Height',       'type': 'weighted_mean', 'counts_var': 'counts'},
    'cloud_optical_depth':    {'units': '1',   'long_name': 'Cloud Optical Depth',    'type': 'weighted_mean', 'counts_var': 'counts'},
    'cloud_effective_radius': {'units': 'um',  'long_name': 'Cloud Effective Radius', 'type': 'weighted_mean', 'counts_var': 'counts'},
}
FILL_VALUE = -999

def read_l3_file(path, nodes, phases=None, surface='all', angle='all', lat_idx=None, lon_idx=None, product='cloud_fraction'):
    # reads a l3 netCDF file
    # returns (lat, lon, data_2d) - arrays optionally sliced to bbox
    meta = get_product_meta(product)
    ptype = meta.get('type', 'fraction')
    
    with netCDF4.Dataset(path) as nc:
        lat = nc.variables['latitude'][:]
        lon = nc.variables['longitude'][:]
        if ptype == 'fraction':
            raw = nc.variables['counts_all'][:]
        else:
            value = load_var_masked(nc, product)
            weight = load_var_masked(nc, meta.get('counts_var', 'counts'))

    # select node(s) along last axis
    node_indices = [NODE_IDX[n] for n in nodes]

    if ptype == 'fraction':
        raw = raw[..., node_indices].sum(axis=-1) # -> (lon, lat, ctype, angle, surf)

        #select surface type
        if surface == 'ocean':
            raw = raw[..., [SURFACE_IDX['ocean']]].sum(axis=-1)
        elif surface == 'land':
            raw = raw[..., [SURFACE_IDX['land']]].sum(axis=-1)
        else:
            raw = raw.sum(axis=-1)

        # select viewing angle
        if angle == 'nadir':
            raw = raw[..., [ANGLE_IDX['nadir']]].sum(axis=-1)
        else:
            raw = raw.sum(axis=-1)

        total = raw[..., TOTAL_IDX].sum(axis=-1).astype(float)
        cloudy_idx = [PHASE_IDX_FRACTION[p] for p in phases] if phases else list(PHASE_IDX_FRACTION.values())
        cloudy = raw[..., cloudy_idx].sum(axis=-1).astype(float)
        with np.errstate(invalid='ignore', divide='ignore'):
            result = np.where(total > 0, 100 * cloudy / total, np.nan)

    else:
        v, w = value[..., node_indices], weight[..., node_indices]
        v, w = weighted_reduce(v, w, axis=-1)
        if surface == 'ocean':
            v,w = weighted_reduce(v[..., [SURFACE_IDX['ocean']]], w[..., [SURFACE_IDX['ocean']]], axis=-1)
        elif surface == 'land':
            v,w = weighted_reduce(v[..., [SURFACE_IDX['land']]], w[..., [SURFACE_IDX['land']]], axis=-1)
        else:
            v,w = weighted_reduce(v, w, axis=-1)

        if angle == 'nadir':
            v,w = weighted_reduce(v[..., [ANGLE_IDX['nadir']]], w[..., [ANGLE_IDX['nadir']]], axis=-1)
        else:
            v,w = weighted_reduce(v, w, axis=-1)

        cloudy_idx = [PHASE_IDX_MEAN[p] for p in phases] if phases else list(PHASE_IDX_MEAN.values())
        result, w = weighted_reduce(v[...,cloudy_idx], w[...,cloudy_idx], axis=-1) # combine phases
    field = np.ma.masked_invalid(result).T

    if lat_idx is not None:
        lat = lat[lat_idx]
        field = field[lat_idx]
    if lon_idx is not None:
        lon = lon[lon_idx]
        field = field[:, lon_idx]
    return lat, lon, field

def load_var_masked(nc, varname, fill=FILL_VALUE):
    arr = nc.variables[varname][:]
    if np.ma.isMaskedArray(arr):
        arr = arr.filled(fill)
    return np.ma.masked_equal(arr, fill)

def weighted_reduce(value, weight, axis):
    # collapse "value" along "axis", weighted by "weight"
    v = np.ma.filled(value, 0.0)
    w = np.ma.filled(weight, 0.0).astype(float)
    if np.ma.isMaskedArray(value):
        w = np.where(np.ma.getmaskarray(value), 0.0, w)

    total_w = w.sum(axis=axis)
    num = (v * w).sum(axis=axis)
    with np.errstate(invalid='ignore', divide='ignore'):
        result = np.where(total_w > 0, num / np.where(total_w == 0, 1, total_w), 0.0)
    result = np.ma.masked_where(total_w <= 0, result)
    return result, total_w

def bbox_indices(path, w, e, s, n):
    # get lat/lon index arrays for a bounding box from the first file
    with netCDF4.Dataset(path) as nc:
        lat = nc.variables['latitude'][:]
        lon = nc.variables['longitude'][:]
    lat_idx = np.where((lat >= s) & (lat <= n))[0]
    lon_idx = np.where((lon >= w) & (lon <= e))[0]
    return lat_idx, lon_idx

# ───────── MEANMAP  ─────────────────────────────────────────────────
def compute_meanmap(subset, product, bbox, nodes, phases=None, surface='all', angle='all', progress=None):
    # returns (lat,lon,meanmap), no plotting, just data
    w,e,s,n = bbox
    lat_idx, lon_idx = bbox_indices(subset['path'].iloc[0], w,e,s,n)

    total = len(subset)
    accumulator = None
    count = 0
    for i, (_, row) in enumerate(subset.iterrows()):
        lat,lon,v = read_l3_file(row['path'], nodes, phases, surface, angle, lat_idx, lon_idx, product=product)
        if accumulator is None:
            accumulator = np.zeros(v.shape)
        accumulator += v.filled(0)
        count += (~np.ma.getmaskarray(v)).astype(int)
        if progress:
            progress(i+1, total)

    meanmap = np.ma.masked_where(count == 0, accumulator / np.maximum(count,1))
    return lat,lon,meanmap

FEATURE_MAP = {
    "coasts": cfeature.COASTLINE,
    "countries": cfeature.BORDERS,
    "states": cfeature.STATES,
}

def render_meanmap(lat, lon, meanmap, subset, product, bbox, cmap="viridis", min=0, max=1, features=None, phases=None):
    import math

    fig = plt.figure(figsize=(10,4.5))
    ax = plt.axes(projection=ccrs.PlateCarree())
    ax.set_extent([bbox[0], bbox[1], bbox[2], bbox[3]], crs=ccrs.PlateCarree())
    im = ax.pcolormesh(lon, lat, meanmap, vmin=min, vmax=max, transform=ccrs.PlateCarree(), cmap=cmap)
    
    if features is None:
        features = []
    for feature in features:
        if feature in FEATURE_MAP:
            ax.add_feature(FEATURE_MAP[feature])

    meta = get_product_meta(product)
    cbar_label = product.replace('_', ' ').title()
    if meta['units'] not in ('1', 'unknown'):
        cbar_label += f" ({meta['units']})"
    plt.colorbar(im, ax=ax, label=cbar_label, shrink=0.8)

    # cols of platforms on the left
    sat_list = subset['platform'].unique()
    if len(sat_list) <= 8:
        sat_text = "\n".join(sorted(sat_list))
        fig.text(0.02,0.5,sat_text,ha='left',va='center',fontsize=11)
        plt.subplots_adjust(left=0.1)
    if len(sat_list) > 8:
        ncol = 2
        nrows = math.ceil(len(sat_list)/ncol)
        cols = []
        for i in range(ncol):
            col = sat_list[i*nrows:(i+1)*nrows]
            cols.append(col)
        lines = []
        for r in range(nrows):
            left = cols[0][r] if r < len(cols[0]) else ""
            right = cols[1][r] if r < len(cols[1]) else ""
            lines.append(f"{left:<9} {right}")
        sat_text = "\n".join(lines)
        fig.text(0.02,0.5,sat_text,family='monospace',fontsize=11,va='center')
        plt.subplots_adjust(left=0.19)

    date_range = f"{subset['date'].min().strftime('%Y-%m')} - {subset['date'].max().strftime('%Y-%m')}"
    cloud_phases = ', '.join(phases) if phases else 'all'
    cloud_phases = cloud_phases.replace('_', ' ').title()
    ax.set_title(f"Mean {product.replace('_', ' ').title()}\nCloud Phase(s): {cloud_phases}\n{date_range}")

    return fig_to_b64(fig)

def build_meanmap_nc(cached):
    lat = cached['lat']
    lon = cached['lon']
    meanmap = cached['meanmap']
    product = cached['product']
    subset = cached['subset']

    tmp = tempfile.NamedTemporaryFile(suffix='.nc', delete=False)
    tmp.close()

    nc = netCDF4.Dataset(tmp.name, 'w')
    nc.title = f'PATMOS-x mean {product}'
    nc.platforms   = ', '.join(sorted(subset['platform'].unique()))
    nc.date_start  = str(subset['date'].min().date())
    nc.date_end    = str(subset['date'].max().date())
    nc.source      = 'SSEC PATMOS-x Data Explorer'

    nc.createDimension('lat', len(lat))
    nc.createDimension('lon', len(lon))

    v_lat = nc.createVariable('lat', 'f4', ('lat',))
    v_lat.units = 'degrees_north'
    v_lat.long_name = 'Latitude'
    v_lat[:] = lat

    v_lon = nc.createVariable('lon', 'f4', ('lon',))
    v_lon.units = 'degrees_east'
    v_lon.long_name = 'Longitude'
    v_lon[:] = lon

    meta = get_product_meta(product)
    v_data = nc.createVariable(product, 'f4', ('lat', 'lon'), fill_value=np.nan)
    v_data.description = 'Time-averaged mean over selected date range and platforms'
    v_data[:] = meanmap.filled(np.nan)
    v_data.long_name = meta['long_name']
    v_data.units = meta['units']

    nc.close()
    return tmp.name

def get_product_meta(product):
    return PRODUCT_META.get(product, {'units':'unknown', 'long_name':product.replace('_',' ').title()})

# ───────── TIMESERIES  ──────────────────────────────────────────────
def compute_timeseries(subset, product, bbox, nodes, phases=None, surface='all', angle='all', progress=None):
    w,e,s,n = bbox
    lat_idx, lon_idx = bbox_indices(subset['path'].iloc[0], w,e,s,n)

    # per satellite raw timeseries
    ts = {}
    total = len(subset)
    done = 0
    for platform in subset['platform'].unique():
        plat_rows = subset[subset['platform'] == platform]
        dates, values = [], []
        for _, row in plat_rows.iterrows():
            _, _, v = read_l3_file(row['path'], nodes, phases, surface, angle, lat_idx, lon_idx, product=product)
            spatial_mean = float(np.ma.mean(v))
            if not np.isnan(spatial_mean):
                dates.append(row['date'])
                values.append(spatial_mean)
            done += 1
            if progress:
                progress(done, total)
        if dates:
            ts[platform] = {'dates':dates, 'values':values}

    # All_Satellites mean, avg across platforms per date
    date_bucket = defaultdict(list)
    for plat, data in ts.items():
        for d, v in zip(data['dates'], data['values']):
            date_bucket[d].append(v)
    all_dates = sorted(date_bucket.keys())
    all_values = [np.mean(date_bucket[d]) for d in all_dates]
    all_series = pd.Series(all_values, index=pd.to_datetime(all_dates))

    overall_mean = float(all_series.mean())
    monthly_mean = all_series.groupby(all_series.index.month).mean().to_dict()

    # mean trendline (fitted once from All_Satellites, doesn't change)
    x_num = (all_series.index - all_series.index[0]).days.values.astype(float)
    coeffs = np.polyfit(x_num, all_values, 1)
    trend = np.polyval(coeffs, x_num).tolist()
    slope_per_decade = coeffs[0] * 365.25 * 10

    precomputed = {
        'all_dates':          [d.isoformat() for d in all_dates],
        'all_values':         all_values,
        'trend':              trend,
        'slope_per_decade':   slope_per_decade,
        'overall_mean':       overall_mean,
        'monthly_mean':       monthly_mean,          # {1: 0.68, 2: 0.66, ..., 12: 0.70}
    }

    return ts, precomputed


LINE_COLOR = '#1a1a1a'  # dark neutral — overall trend line

SATELLITE_COLORS = [
    '#003a7d',  # deep blue
    '#008dff',  # bright blue
    '#00c2c7',  # teal
    '#4ecb8d',  # green
    '#a0d911',  # lime
    '#f9e858',  # yellow
    '#ff9d3a',  # orange
    '#d83034',  # red
    '#ff73b6',  # pink
    '#c701ff',  # magenta/purple
    '#7c4dff',  # violet
    '#5c6bc0',  # indigo
    '#8d6e63',  # brown
    '#78909c',  # blue-grey
    '#00838f',  # dark teal
    '#c2185b',  # dark pink/rose
]

def render_timeseries(ts_data, precomputed, product, active_platforms=None, show_trend_mean=True, show_trend_overall=True, show_trend_monthly=True, mean_range=None, overall_range=None, monthly_range=None, phases=None):
    all_platforms = list(ts_data.keys())
    if active_platforms is None:
        active_platforms = all_platforms
    
    # assign color per satellite chosen
    satellite_colors = {
        s: SATELLITE_COLORS[i % len(SATELLITE_COLORS)]
        for i, s in enumerate(all_platforms)
    }

    all_dates_dt = pd.to_datetime(precomputed['all_dates'])
    all_values = precomputed['all_values']
    trend = precomputed['trend']
    slope_per_decade = precomputed['slope_per_decade']
    overall_mean = precomputed['overall_mean']
    monthly_mean = {int(k): v for k, v in precomputed['monthly_mean'].items()}

    unit = get_product_meta(product)['units']
    unit_str = f' ({unit})' if unit not in ('1', 'unknown') else ''

    ylabel = product.replace('_', ' ').title()

    def make_fig():
        return plt.subplots(figsize=(11.5,3.2))

    def place_legend(ax, n_series):
        ax.legend(fontsize=8, bbox_to_anchor=(1.01,0.5), borderaxespad=0,
                       loc='center left', framealpha=0.7)

    def platform_scatterplots(ax, y_fn):
        for plat in active_platforms:
            if plat not in ts_data:
                continue
            color = satellite_colors[plat]
            ys = [y_fn(v, d) for v, d in zip(ts_data[plat]['values'], ts_data[plat]['dates'])]
            ax.scatter(
                pd.to_datetime(ts_data[plat]['dates']), ys,
                color=color, s=10, alpha=0.55, label=plat.replace('_', '-'), zorder=3)
            

    # PLOT 1: MEAN TIMESERIES ────────────────────────────────
    fig1, ax1 = make_fig()
    platform_scatterplots(ax1, lambda v, d: v)
    ax1.plot(all_dates_dt, all_values, color='#1a1a1a', linewidth=1.2,
             label='All Satellites', zorder=4)
    if show_trend_mean:
        ax1.plot(all_dates_dt, trend, color='#8e1b11', linewidth=1.5, linestyle='--',
             label=f'Trend ({slope_per_decade:+.4f}/decade)', zorder=5)
    ax1.set_ylabel('Time')
    ax1.set_ylabel(f'{ylabel}{unit_str}')
    cloud_phases = ', '.join(phases) if phases else 'all'
    cloud_phases = cloud_phases.replace('_', ' ').title()
    ax1.set_title(f"PATMOS-x Regional Mean {ylabel}\nCloud Phase(s): {cloud_phases}")
    if mean_range is not None:
        ax1.set_ylim(mean_range[0], mean_range[1])
    # ax1.legend(fontsize=8, ncol=min(5, len(active_platforms) + 2), loc='upper left', framealpha=0.7)
    fig1.tight_layout()
    place_legend(ax1, len(active_platforms))
    ax1.grid(alpha=0.2)
    ax1.set_axisbelow(True)
    # fig1.tight_layout()
    img1 = fig_to_b64(fig1)

    # PLOT 2: ANOMALY TIMESERIES, OVERALL ────────────────────
    all_anom = [v - overall_mean for v in all_values]
    fig2, ax2 = make_fig()
    platform_scatterplots(ax2, lambda v, d: v - overall_mean)
    ax2.plot(all_dates_dt, all_anom, 
        color='#1a1a1a', linewidth=1.2, label='All Satellites', zorder=4)
    if show_trend_overall:
        anom_x = (all_dates_dt - all_dates_dt[0]).days.values.astype(float)
        anom_coeffs = np.polyfit(anom_x, all_anom, 1)
        anom_trend = np.polyval(anom_coeffs, anom_x)
        anom_slope = anom_coeffs[0] * 365.25 * 10
        ax2.plot(all_dates_dt, anom_trend, color='#8e1b11', linewidth=1.5, linestyle='--',
             label=f'Trend ({anom_slope:+.4f}/decade)', zorder=5)
    ax2.axhline(0, color='black', linewidth=0.8, linestyle='--')
    ax2.set_xlabel('Time')
    ax2.set_ylabel(f'{ylabel} Anomaly{unit_str}')
    cloud_phases = ', '.join(phases) if phases else 'all'
    cloud_phases = cloud_phases.replace('_', ' ').title()
    ax2.set_title(f"PATMOS-x {ylabel} Anomaly\n(Relative to the All-Satellites Entire Mean)\nCloud Phase(s): {cloud_phases}")
    if overall_range is not None:
        ax2.set_ylim(overall_range[0], overall_range[1])
    # ax2.legend(fontsize=8, ncol=min(5, len(active_platforms) + 1),loc='upper left', framealpha=0.7)
    fig2.tight_layout()
    place_legend(ax2, len(active_platforms))
    ax2.grid(alpha=0.2)
    ax2.set_axisbelow(True)
    # fig2.tight_layout()
    img2 = fig_to_b64(fig2)

    # PLOT 3: ANOMALY TIMESERIES, MONTHLY (deseasonalized) ────────────────────
    all_deseas = [v - monthly_mean.get(d.month, overall_mean) for v, d in zip(all_values, all_dates_dt)]
    fig3, ax3 = make_fig()
    platform_scatterplots(ax3, lambda v, d: v - monthly_mean.get(pd.Timestamp(d).month, overall_mean))
    ax3.plot(all_dates_dt, all_deseas, color='#1a1a1a', linewidth=1.2, label='All Satellites', zorder=4)
    if show_trend_monthly:
        deseas_x = (all_dates_dt - all_dates_dt[0]).days.values.astype(float)
        deseas_coeffs = np.polyfit(deseas_x, all_deseas, 1) # [slope, intercept]
        deseas_trend = np.polyval(deseas_coeffs, deseas_x)
        deseas_slope = deseas_coeffs[0] * 365.25 * 10
        ax3.plot(all_dates_dt, deseas_trend, color='#8e1b11', linewidth=1.5, linestyle='--',
             label=f'Trend ({deseas_slope:+.4f}/decade)', zorder=5)
    ax3.axhline(0, color='#1a1a1a', linewidth=0.8, linestyle='--')
    ax3.set_xlabel('Time')
    ax3.set_ylabel(f'Deseasonalized Anomaly{unit_str}')
    cloud_phases = ', '.join(phases) if phases else 'all'
    cloud_phases = cloud_phases.replace('_', ' ').title()
    ax3.set_title(f"PATMOS-x Deseasonalized {ylabel} Anomaly\n(Using the All-Satellites Monthly Climatology)\nCloud Phase(s): {cloud_phases}")
    if monthly_range is not None:
        ax3.set_ylim(monthly_range[0], monthly_range[1])
    # ax3.legend(fontsize=8, ncol=min(5, len(active_platforms) + 1),loc='upper left', framealpha=0.7)
    fig3.tight_layout()
    place_legend(ax3, len(active_platforms))
    ax3.grid(alpha=0.2)
    ax3.set_axisbelow(True)
    img3 = fig_to_b64(fig3)
    
    return img1, img2, img3, satellite_colors

def build_timeseries_nc(cached):
    """Write per-platform timeseries to a temp NetCDF file. Returns the file path."""
    ts_data = cached['ts_data']
    precomp = cached['precomputed']
    product = cached['product']
    meta = get_product_meta(product)

    tmp = tempfile.NamedTemporaryFile(suffix='.nc', delete=False)
    tmp.close()

    nc = netCDF4.Dataset(tmp.name, 'w')
    nc.title   = f'PATMOS-x {meta["long_name"]} timeseries'
    nc.source  = 'SSEC PATMOS-x Data Explorer'

    # find the union of all dates across platforms, sorted
    all_dates = sorted({d for plat in ts_data for d in ts_data[plat]['dates']})
    # store dates as days since 1970-01-01 (CF convention)
    epoch = pd.Timestamp('1970-01-01')
    date_nums = [(pd.Timestamp(d) - epoch).days for d in all_dates]
    # one variable per platform, filled with NaN where that platform has no data
    date_index = {d: i for i, d in enumerate(all_dates)}

    nc.createDimension('time', len(all_dates))

    v_time = nc.createVariable('time', 'i4', ('time',))
    v_time.units    = 'days since 1970-01-01'
    v_time.calendar = 'standard'
    v_time.long_name = 'Time'
    v_time[:] = date_nums

    # build per platform arrays, keep them to compute all-sat mean
    platform_arrays = {}
    for plat, data in ts_data.items():
        arr = np.full(len(all_dates), np.nan, dtype=np.float32)
        for d, v in zip(data['dates'], data['values']):
            arr[date_index[d]] = v
        platform_arrays[plat] = arr

        varname = plat.replace('-', '_')   # netCDF variable names can't contain hyphens
        v = nc.createVariable(varname, 'f4', ('time',), fill_value=np.nan)
        v.long_name  = f'{plat} {meta["long_name"]} regional mean'
        v.platform   = plat
        v.units      = meta['units']   # cloud fraction is dimensionless
        v[:] = arr

    v_all = nc.createVariable('All_Satellites', 'f4', ('time',), fill_value=np.nan)
    v_all.long_name = f'All satellite mean {meta["long_name"]}'
    v_all.units = meta['units']
    v_all[:] = np.array(precomp['all_values'], dtype=np.float32)

    nc.close()
    return tmp.name

# ───────── TRENDMAP  ────────────────────────────────────────────────
def compute_trendmap(subset, product, bbox, nodes, phases=None, surface='all', angle='all', progress=None):
    w,e,s,n = bbox
    lat_idx, lon_idx = bbox_indices(subset['path'].iloc[0], w,e,s,n)

    # accumulate data per (lat,lon,time)
    dates = pd.to_datetime(subset['date']).reset_index(drop=True)
    paths = subset['path'].tolist()
    t0 = dates.min()

    n_m = sd_m = sx_m = sxd = sx2 = None

    for path, dt in zip(paths, dates):
        lat,lon,v = read_l3_file(path, nodes, phases, surface, angle, lat_idx, lon_idx, product=product)
        d = v.filled(np.nan)
        valid = np.isfinite(d)
        d0 = np.where(valid, d, 0.0)

        if n_m is None:
            shape = d.shape
            n_m = np.zeros((12,) + shape)   # per-month count of valid obs
            sd_m = np.zeros((12,) + shape)  # per-month sum of data
            sx_m = np.zeros((12,) + shape)  # per-month sum of x (days)
            sxd = np.zeros(shape)           # sum(x*d)
            sx2 = np.zeros(shape)           # sum(x^2)

        x = float((dt - t0).days)
        m = dt.month - 1

        n_m[m]  += valid
        sd_m[m] += d0
        sx_m[m] += valid * x
        sxd     += x * d0
        sx2     += valid * x * x

    # monthly climatology per cell, mean for each month
    sd_m / n_m

    # linear fit trend per cell (units/day)
    # x = (dates - dates[0]).days.values.astype(float) # gets number of days
    # x_mean = x.mean()
    # x_var = ((x - x_mean) ** 2).sum()

    # y = deseason
    # y_mean = np.nanmean(y, axis=0)
    # cov = np.nansum((x[:, None, None] - x_mean) * (y - y_mean[None]), axis=0)
    # slope_per_day = cov / x_var
    # slope_per_decade = slope_per_day * 365.25 * 10

    # # mask cells with too few valid observations
    # valid_count = np.sum(np.isfinite(deseason), axis=0)
    # slope_per_decade = np.ma.masked_where(valid_count < 3, slope_per_decade)

    with np.errstate(invalid='ignore', divide='ignore'):
        clim    = sd_m / n_m                              # replaces monthly_clim
        sx_clim = np.nansum(clim * sx_m, axis=0)          # Σ_m c_m · Σx_m
        n_tot   = n_m.sum(axis=0)                         # replaces valid_count
        sx      = sx_m.sum(axis=0)

        num = sxd - sx_clim                               # replaces cov
        den = sx2 - sx ** 2 / n_tot                       # replaces x_var (now per pixel)
        slope_per_decade = (num / den) * 365.25 * 10

    slope_per_decade = np.ma.masked_where(
        (n_tot < 3) | ~np.isfinite(slope_per_decade), slope_per_decade
    )
    
    return lat, lon, slope_per_decade

def render_trendmap(lat, lon, slope, subset, product, bbox, cmap="bwr", vrange=None, features=None, phases=None):
    import math
    
    # symmetric colorbar centered at 0
    if vrange is not None:
        vmin, vmax = vrange
    else:
        abs_max = float (np.nanmax(np.abs(slope)))
        if abs_max == 0 or np.isnan(abs_max):
            abs_max = 0.01
        vmax = abs_max
        vmin = -abs_max

    meta = get_product_meta(product)
    unit = meta['units']
    ylabel = f'Trend ({unit}/decade)' if unit not in ('1', 'unknown') else 'Trend (per decade)'

    fig = plt.figure(figsize=(10, 4.5))
    ax = plt.axes(projection=ccrs.PlateCarree())
    ax.set_extent([bbox[0], bbox[1], bbox[2], bbox[3]], crs=ccrs.PlateCarree())
    im = ax.pcolormesh(lon, lat, slope, vmin=vmin, vmax=vmax, transform=ccrs.PlateCarree(), cmap=cmap)

    if features is None:
            features = []
    for feature in features:
        if feature in FEATURE_MAP:
            ax.add_feature(FEATURE_MAP[feature])

    plt.colorbar(im, ax=ax, label=ylabel, shrink=0.8)

    # cols of platforms on the left
    sat_list = subset['platform'].unique()
    if len(sat_list) <= 8:
        sat_text = "\n".join(sorted(sat_list))
        fig.text(0.02,0.5,sat_text,ha='left',va='center',fontsize=11)
        plt.subplots_adjust(left=0.1)
    if len(sat_list) > 8:
        ncol = 2
        nrows = math.ceil(len(sat_list)/ncol)
        cols = []
        for i in range(ncol):
            col = sat_list[i*nrows:(i+1)*nrows]
            cols.append(col)
        lines = []
        for r in range(nrows):
            left = cols[0][r] if r < len(cols[0]) else ""
            right = cols[1][r] if r < len(cols[1]) else ""
            lines.append(f"{left:<9} {right}")
        sat_text = "\n".join(lines)
        fig.text(0.02,0.5,sat_text,family='monospace',fontsize=11,va='center')
        plt.subplots_adjust(left=0.19)
            
    date_range = f"{subset['date'].min().strftime('%Y-%m')} - {subset['date'].max().strftime('%Y-%m')}"
    cloud_phases = ', '.join(phases) if phases else 'all'
    cloud_phases = cloud_phases.replace('_', ' ').title()
    ax.set_title(f"Deseasonalized trend: {product.replace('_', ' ').title()}\nCloud Phase(s): {cloud_phases}\n{date_range}")

    return fig_to_b64(fig)

def build_trendmap_nc(cached):
    lat = cached['lat']
    lon = cached['lon']
    slope = cached['slope']
    subset = cached['subset']
    product = cached['product']

    tmp = tempfile.NamedTemporaryFile(suffix='.nc', delete=False)
    tmp.close()

    nc = netCDF4.Dataset(tmp.name, 'w')
    nc.title = f'PATMOS-x {product} deseasonalized trend'
    nc.platforms   = ', '.join(sorted(subset['platform'].unique()))
    nc.date_start  = str(subset['date'].min().date())
    nc.date_end    = str(subset['date'].max().date())
    nc.source      = 'SSEC PATMOS-x Data Explorer'

    nc.createDimension('lat', len(lat))
    nc.createDimension('lon', len(lon))

    v_lat = nc.createVariable('lat', 'f4', ('lat',))
    v_lat.units = 'degrees_north'
    v_lat.long_name = 'Latitude'
    v_lat[:] = lat

    v_lon = nc.createVariable('lon', 'f4', ('lon',))
    v_lon.units = 'degrees_east'
    v_lon.long_name = 'Longitude'
    v_lon[:] = lon

    meta = get_product_meta(product)
    unit = meta['units']
    v_data = nc.createVariable('trend', 'f4', ('lat','lon'), fill_value=np.nan)
    v_data.long_name = f'{meta["long_name"]} deseasonalized trend'
    v_data.description = 'Linear trend per decade, fit on deseasonalized (monthly-climatology-removed) values'
    v_data.units = f'{unit}/decade' if unit not in ('1', 'unknown') else 'per decade'
    v_data[:] = slope.filled(np.nan) if hasattr(slope, 'filled') else slope

    nc.close()
    return tmp.name

