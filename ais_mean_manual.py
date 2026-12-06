"""Semi-manual mean paths, elapsed-time profiles and enclosing corridors.

Run from the QGIS Python console editor. Click polygon vertices around one
coherent route family in already loaded point layers. No raw CSV scan or
automatic all-pairs clustering is performed. Source layers are not edited.
"""
from pathlib import Path
from dataclasses import dataclass,asdict
from collections import defaultdict,Counter
from datetime import datetime,timezone
from bisect import bisect_left,bisect_right
from statistics import median
import csv
import html
import json
import math
import re
import traceback


@dataclass
class Options:
    metric_crs: str = 'EPSG:32632'
    step_metres: float = 100
    corridor_extra_factor: float = 1.75
    expansion_fraction: float = 0.475
    spike_window: int = 5
    spike_threshold_metres: float = 50
    reverse_tolerance_metres: float = 25
    width_window: int = 2
    min_references: int = 2
    max_reference_separation_metres: float = 5000
    split_gap_minutes: float = 30
    max_interpolation_minutes: float = 30
    max_interpolation_metres: float = 20000
    direction: str = 'both'
    start_date: str = ''
    end_date: str = ''
    time_field: str = ''
    trip_field: str = ''
    mmsi_field: str = ''


@dataclass
class Observation:
    x: float
    y: float
    t: float
    layer: str
    fid: int
    mmsi: str
    trip: str
    key: tuple


@dataclass
class Reference:
    key: str
    mmsi: str
    trip: str
    origin: float
    origin_basis: str
    chunks: list

    @property
    def points(self):
        return [p for chunk in self.chunks for p in chunk]


class NoMeanData(ValueError):
    """Expected selection outcome, not a processing failure."""


def stop_if(cancel):
    if cancel():
        raise InterruptedError('Cancelled; this output is incomplete.')


def parse_time(value):
    if value is None:
        raise ValueError('Missing time')
    if hasattr(value,'isValid') and hasattr(value,'toSecsSinceEpoch'):
        if not value.isValid():
            raise ValueError('Invalid date/time')
        from qgis.PyQt.QtCore import Qt
        if value.timeSpec()!=Qt.LocalTime:
            return value.toMSecsSinceEpoch()/1000
        # QGIS fields parsed without a time zone retain their visible clock values.
        return parse_time(value.toString('yyyy-MM-ddTHH:mm:ss.zzz'))
    if isinstance(value,datetime):
        dt=value
    else:
        text=str(value).strip()
        if len(text)>=10 and text[2:3]=='/' and text[5:6]=='/':
            day,month,year=text[:10].split('/')
            text=f'{year}-{month}-{day}'+text[10:]
        try:
            dt=datetime.fromisoformat(text.replace('Z','+00:00'))
        except ValueError:
            dt=None
            for fmt in ('%d.%m.%Y %H:%M:%S','%d.%m.%Y %H:%M','%d.%m.%Y %H:%M:%S.%f'):
                try:
                    dt=datetime.strptime(text,fmt)
                    break
                except ValueError:
                    pass
            if dt is None:
                raise ValueError('Unsupported time: '+text)
    if dt.tzinfo is None:
        dt=dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def stamp(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def clean_id(value):
    text=str(value).strip() if value is not None else ''
    return '' if text.lower() in ('','null','none') else text


def normal(value):
    return re.sub('[^a-z0-9]','',value.lower())


def choose_field(fields,explicit,candidates,required=False):
    names=fields.names()
    if explicit:
        if explicit not in names:
            raise ValueError(f'Field {explicit!r} is missing; available fields: {names}')
        return explicit
    lookup={normal(n):n for n in names}
    found=next((lookup[n] for n in candidates if n in lookup),'')
    if required and not found:
        raise ValueError('No usable time or identity field was found. Set field names in Settings.')
    return found


def source_specs(layers,options):
    """Snapshot feature sources on the main thread; workers never use project layers."""
    from qgis.core import QgsVectorLayerFeatureSource
    specs=[]
    for layer in layers:
        fields=layer.fields()
        time=choose_field(fields,options.time_field,('time','timestamp','basedatetime','datetime'),True)
        trip=choose_field(fields,options.trip_field,('tripid','refid','voyageid','pathid'))
        mmsi=choose_field(fields,options.mmsi_field,('mmsi','vesselid'))
        if not trip and not mmsi:
            raise ValueError(layer.name()+': supply a trip identifier or MMSI field.')
        # Daily subset layers on the same result table share a voyage namespace.
        namespace=layer.source().split('?')[0].split('|')[0]
        table_name=re.search(r'\|layername=([^|]+)',layer.source())
        if table_name:
            namespace+='|layername='+table_name.group(1)
        if not namespace or layer.providerType()=='memory':
            namespace=layer.id()
        if not trip:
            namespace='loaded_mmsi_records'
        specs.append({'source':QgsVectorLayerFeatureSource(layer),'name':layer.name(),
                      'crs':layer.crs().authid() or layer.crs().toWkt(),
                      'time':time,'trip':trip,'mmsi':mmsi,'namespace':namespace})
    return specs


def read_selection(specs,selection_wkb,selection_crs,options,cancel=lambda:False,log=lambda s:None,progress=lambda p:None):
    """Expand only qualifying MMSI/UTC-day groups among checked loaded layers."""
    from qgis.core import (QgsGeometry,QgsCoordinateReferenceSystem,QgsCoordinateTransform,
        QgsCoordinateTransformContext,QgsFeatureRequest,QgsExpression,QgsUnitTypes)
    context=QgsCoordinateTransformContext();metric=QgsCoordinateReferenceSystem(options.metric_crs)
    if not metric.isValid() or metric.isGeographic() or metric.mapUnits()!=QgsUnitTypes.DistanceMeters:
        raise ValueError('The calculation CRS must be projected and use metres.')
    select=QgsGeometry();select.fromWkb(selection_wkb)
    first=parse_time(options.start_date+'T00:00:00Z') if options.start_date else -math.inf
    last=parse_time(options.end_date+'T00:00:00Z')+86400 if options.end_date else math.inf
    selected={};stats=Counter();target_mmsi=set();target_keys=set()
    def identity(spec,f,t):
        mmsi=clean_id(f[spec['mmsi']]) if spec['mmsi'] else ''
        trip=clean_id(f[spec['trip']]) if spec['trip'] else ''
        day=stamp(t)[:10]
        return mmsi,trip,day,(spec['namespace'],mmsi,trip,day)
    def read_point(spec,f,transform):
        t=parse_time(f[spec['time']])
        if not first<=t<last:return None
        mmsi,trip,day,key=identity(spec,f,t)
        if not mmsi and not trip:return None
        g=f.geometry()
        if g.isEmpty() or g.isMultipart():return None
        q=transform.transform(g.asPoint())
        if not math.isfinite(q.x()) or not math.isfinite(q.y()):return None
        return Observation(q.x(),q.y(),t,spec['name'],f.id(),mmsi,trip,key)
    def fingerprint(p):return (p.mmsi,p.trip,p.t,round(p.x,5),round(p.y,5))
    for si,spec in enumerate(specs):
        stop_if(cancel);source=spec['source'];crs=QgsCoordinateReferenceSystem(spec['crs'])
        poly=QgsGeometry(select)
        poly.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem(selection_crs),crs,context))
        engine=QgsGeometry.createGeometryEngine(poly.constGet());engine.prepareGeometry()
        transform=QgsCoordinateTransform(crs,metric,context)
        request=QgsFeatureRequest().setFilterRect(poly.boundingBox())
        request.setSubsetOfAttributes([spec[n] for n in ('time','trip','mmsi') if spec[n]],source.fields())
        for i,f in enumerate(source.getFeatures(request)):
            if i%5000==0:stop_if(cancel)
            if f.geometry().isEmpty() or not engine.intersects(f.geometry().constGet()):continue
            try:q=read_point(spec,f,transform)
            except (ValueError,TypeError,OverflowError):stats['invalid_records']+=1;continue
            if q is None:continue
            selected[fingerprint(q)]=q;target_keys.add(q.key)
            if q.mmsi:target_mmsi.add(q.mmsi)
        progress(15*(si+1)/len(specs))
    all_points=dict(selected)
    for si,spec in enumerate(specs):
        stop_if(cancel);source=spec['source'];crs=QgsCoordinateReferenceSystem(spec['crs'])
        request=QgsFeatureRequest()
        if spec['mmsi'] and target_mmsi:
            request.setFilterExpression(QgsExpression.quotedColumnRef(spec['mmsi'])+' IN ('+','.join(QgsExpression.quotedValue(v) for v in sorted(target_mmsi))+')')
        elif not any(k[0]==spec['namespace'] for k in target_keys):continue
        transform=QgsCoordinateTransform(crs,metric,context)
        request.setSubsetOfAttributes([spec[n] for n in ('time','trip','mmsi') if spec[n]],source.fields())
        log('Reading selected MMSI day groups: '+spec['name'])
        for i,f in enumerate(source.getFeatures(request)):
            if i%5000==0:stop_if(cancel)
            try:q=read_point(spec,f,transform)
            except (ValueError,TypeError,OverflowError):continue
            if q and (q.mmsi in target_mmsi or q.key in target_keys):all_points[fingerprint(q)]=q
        progress(15+20*(si+1)/len(specs))
    day_all=defaultdict(set);day_selected=defaultdict(set)
    for fp,q in all_points.items():
        if q.mmsi:day_all[(q.mmsi,q.key[3])].add((q.t,round(q.x,5),round(q.y,5)))
    for fp,q in selected.items():
        if q.mmsi:day_selected[(q.mmsi,q.key[3])].add((q.t,round(q.x,5),round(q.y,5)))
    expansion=[];qualified=set()
    for key,chosen in sorted(day_selected.items()):
        total=len(day_all[key]);ratio=len(chosen)/total if total else 0
        qualifies=ratio+1e-12>=options.expansion_fraction
        if qualifies:qualified.add(key)
        expansion.append({'mmsi':key[0],'date_utc':key[1],'selected_count':len(chosen),'available_count':total,
                          'selected_fraction':ratio,'threshold':options.expansion_fraction,'expanded':qualifies})
    groups=defaultdict(list);timelines=defaultdict(list)
    for fp,q in all_points.items():
        timelines[q.key].append(q.t)
        if fp in selected or (q.mmsi,q.key[3]) in qualified:groups[q.key].append(q)
    refs=[];seen=set()
    for key,pts in sorted(groups.items()):
        ordered=sorted(pts,key=lambda p:(p.t,p.x,p.y));origin=min(timelines[key])
        chunks=[];chunk=[];previous=None
        for q in ordered:
            if previous:
                dt=q.t-previous.t;distance=math.hypot(q.x-previous.x,q.y-previous.y)
                if dt<=0:continue
                # Relaxed gap limits and a generous physical jump guard; no ranks test.
                if dt>options.max_interpolation_minutes*60 or distance>options.max_interpolation_metres or distance/dt>60:
                    if len(chunk)>=2:chunks.append(chunk)
                    chunk=[];stats['split_edges']+=1
            chunk.append(q);previous=q
        if len(chunk)>=2:chunks.append(chunk)
        if not chunks:continue
        fp=(key[1],key[2],key[3],tuple((q.t,round(q.x,3),round(q.y,3)) for c in chunks for q in c))
        if fp in seen:continue
        seen.add(fp)
        refs.append(Reference(f'ref_{len(refs)+1}',key[1],key[2] or key[3],origin,'first_loaded_trip_day_record',chunks))
    stats['manual_points']=len(selected);stats['included_points']=sum(len(r.points) for r in refs)
    stats['references']=len(refs)
    return refs,dict(stats,day_expansion=expansion,day_basis='UTC; loaded checked layers only')


def line_geometry(points):
    from qgis.core import QgsGeometry,QgsPointXY
    return QgsGeometry.fromPolylineXY([QgsPointXY(p.x,p.y) for p in points])


def route_geometry(ref):
    from qgis.core import QgsGeometry,QgsPointXY
    return QgsGeometry.fromMultiPolylineXY([[QgsPointXY(p.x,p.y) for p in c] for c in ref.chunks])


def closest(components,x,y):
    """Return distance, signed lateral offset, chainage and component/edge IDs."""
    from qgis.core import QgsGeometry,QgsPointXY
    point=QgsGeometry.fromPointXY(QgsPointXY(x,y))
    options=[];offset=0
    for i,g in enumerate(components):
        result=g.closestSegmentWithContext(QgsPointXY(x,y))
        squared,near,next_vertex=result[:3]
        vertices=g.asPolyline()
        j=min(max(int(next_vertex)-1,0),len(vertices)-2)
        a,b=vertices[j],vertices[j+1]
        cross=(b.x()-a.x())*(y-near.y())-(b.y()-a.y())*(x-near.x())
        distance=math.sqrt(max(squared,0))
        local=g.lineLocatePoint(point)
        options.append((distance,distance if cross>=0 else -distance,offset+local,i,j,local))
        offset+=g.length()
    return min(options,key=lambda r:r[0])


def format_elapsed(seconds):
    if seconds is None or not math.isfinite(seconds):return ''
    total=int(math.floor(abs(seconds)*100+0.5))
    hours,remainder=divmod(total,360000);minutes,remainder=divmod(remainder,6000)
    secs,hundredths=divmod(remainder,100)
    return ('-' if seconds<0 else '')+f'{hours:02d}:{minutes:02d}:{secs:02d},{hundredths:02d}'


def continuous_profile(parts,options,cancel=lambda:False):
    source=sorted([dict(row) for part in parts for row in part],key=lambda row:row['station'])
    if len(source)<2:raise NoMeanData('At least two supported locations are needed to estimate a path.')
    # Robust local straight trends detect short excursions; coherent turns with
    # stable contributors are preserved. No global straight-line fit is applied.
    notes=[];fixed=[];window=options.spike_window
    for i,row in enumerate(source):
        stop_if(cancel)
        row=dict(row);row.setdefault('raw_y',row['y']);row.setdefault('was_adjusted',False)
        if window<=i<len(source)-window:
            nearby=source[i-window:i]+source[i+1:i+window+1]
            slopes=[(b['y']-a['y'])/(b['x']-a['x']) for j,a in enumerate(nearby) for b in nearby[j+1:] if abs(b['x']-a['x'])>1e-8]
            slope=median(slopes) if slopes else 0
            intercept=median(v['y']-slope*(v['x']-row['x']) for v in nearby)
            residuals=[abs(v['y']-(intercept+slope*(v['x']-row['x']))) for v in nearby]
            scale=1.4826*median(residuals)
            keys={ref.key for ref,value in row['votes']}
            neighbours=[{ref.key for ref,value in source[j]['votes']} for j in (i-window,i+window)]
            stable=len(keys)>=2 and all(len(keys & other)/max(len(keys | other),1)>=0.7 for other in neighbours)
            if not stable and abs(row['y']-intercept)>max(options.spike_threshold_metres,3*scale):
                row['y']=intercept;row['was_adjusted']=True
        fixed.append(row)
    rows=[]
    fields=['y','elapsed_mean_s','elapsed_min_s','elapsed_max_s','elapsed_std_s','mean_abs_dev_m','max_dev_m']
    for a,b in zip(fixed,fixed[1:]):
        rows.append(a)
        for station in range(a['station']+1,b['station']):
            stop_if(cancel)
            f=(station-a['station'])/(b['station']-a['station'])
            row={name:a[name]+f*(b[name]-a[name]) for name in fields}
            row.update(station=station,x=a['x']+f*(b['x']-a['x']),n_refs=0,votes=[],
                       is_estimated=True,was_adjusted=False,gap_metres=abs(b['x']-a['x']),raw_y=None)
            rows.append(row)
    rows.append(fixed[-1])
    for row in rows:
        row.setdefault('is_estimated',row['n_refs']<options.min_references)
        row.setdefault('gap_metres',0.0)
        if row['votes']:
            distances=[math.hypot(value[0]-row['x'],value[1]-row['y']) for ref,value in row['votes']]
            row['mean_abs_dev_m']=sum(distances)/len(distances);row['max_dev_m']=max(distances)
        row['mean_elapsed']=format_elapsed(row['elapsed_mean_s'])
    notes.append(f"Continuous profile: {sum(r['n_refs']==0 for r in rows)} gap estimates, {sum(r['was_adjusted'] for r in rows)} local shape repairs. Long gaps carry higher uncertainty and are not observations.")
    return [rows],notes


def build_mean(refs,options,cancel=lambda:False,excluded=None,used_refs=None):
    """Match east/west paths at common projected eastings without guide projection."""
    from qgis.core import QgsGeometry,QgsPointXY
    if options.step_metres<=0 or options.max_reference_separation_metres<=0:
        raise ValueError('Section spacing and reference separation must be positive.')
    excluded=excluded if excluded is not None else []
    vote=sum(1 if r.points[-1].x>=r.points[0].x else -1 for r in refs)
    direction=1 if vote>0 else -1 if vote<0 else (1 if refs[0].points[-1].x>=refs[0].points[0].x else -1)
    samples={};warnings=[];accepted=[];sample_runs={}
    for ref in refs:
        stop_if(cancel)
        runs=[]
        # Split at reverse edges. Keep the longest forward passage in each
        # observed chunk so repeat visits never receive extra votes or mixed times.
        for chunk in ref.chunks:
            candidates=[];run=[]
            for a,b in zip(chunk,chunk[1:]):
                if run and direction*(b.x-run[-1].x)>=-options.reverse_tolerance_metres:
                    if direction*(b.x-run[-1].x)>1e-8:
                        if b.t-run[-1].t<=options.max_interpolation_minutes*60:
                            run.append(b)
                        else:
                            if len(run)>=2:candidates.append(run)
                            run=[b]
                    continue
                if direction*(b.x-a.x)>1e-8:
                    if not run:run=[a]
                    run.append(b)
                else:
                    if len(run)>=2:candidates.append(run)
                    run=[]
            if len(run)>=2:candidates.append(run)
            if candidates:
                runs.append(max(candidates,key=lambda c:direction*(c[-1].x-c[0].x)))
        # Prefer longer observed passages when different chunks cover the same
        # easting; one voyage still contributes at most one vote per section.
        runs.sort(key=lambda c:direction*(c[-1].x-c[0].x),reverse=True)
        values={};run_ids={}
        for run_id,run in enumerate(runs):
            for a,b in zip(run,run[1:]):
                sa,sb=direction*a.x,direction*b.x
                for k in range(math.ceil(sa/options.step_metres),math.floor(sb/options.step_metres)+1):
                    if k in values:continue
                    f=(k*options.step_metres-sa)/(sb-sa)
                    values[k]=(a.x+f*(b.x-a.x),a.y+f*(b.y-a.y),a.t+f*(b.t-a.t)-ref.origin)
                    run_ids[k]=run_id
        original_edges=sum(len(c)-1 for c in ref.chunks)
        retained_edges=sum(len(c)-1 for c in runs)
        action='excluded' if not values else 'partial' if retained_edges<original_edges else ''
        if action:
            excluded.append({'ref_id':ref.key,'mmsi':ref.mmsi,'trip_id':ref.trip,
                             'reason':'no_supported_forward_section' if not values else 'longest_forward_passage_per_chunk',
                             'action':action,'original_edges':original_edges,'retained_edges':retained_edges})
            warnings.append(f'{action}: MMSI {ref.mmsi}, trip {ref.trip}; retained {retained_edges}/{original_edges} observed edges. Original voyage time origin was preserved.')
        if values:
            accepted.append(Reference(ref.key,ref.mmsi,ref.trip,ref.origin,ref.origin_basis,runs))
            samples[ref.key]=values;sample_runs[ref.key]=run_ids
    refs=accepted
    if len(refs)<options.min_references:
        raise NoMeanData(f'Only {len(refs)} voyage(s) contain supported forward sections; {options.min_references} are required. See excluded_references.csv.')
    # A local mean requires independent voyages at this section, not every
    # selected voyage to cover the entire selection. Distant branches are not mixed.
    required=options.min_references
    previous_y=None
    def nearby_votes(votes):
        ordered=sorted(votes,key=lambda pair:pair[1][1])
        left=0;best=[];best_score=None
        for right in range(len(ordered)):
            while ordered[right][1][1]-ordered[left][1][1]>options.max_reference_separation_metres:
                left+=1
            group=ordered[left:right+1]
            centre=sum(value[1] for ref,value in group)/len(group)
            score=(len(group),-abs(centre-previous_y) if previous_y is not None else 0)
            if best_score is None or score>best_score:
                best=group;best_score=score
        return best
    stations=sorted({k for values in samples.values() for k in values})
    rows=[];parts=[];part=[];last=None;previous_runs={}
    for k in stations:
        votes=nearby_votes([(ref,samples[ref.key][k]) for ref in refs if k in samples[ref.key]])
        current_runs={ref.key:sample_runs[ref.key][k] for ref,value in votes}
        changed_run=any(key in previous_runs and previous_runs[key]!=value for key,value in current_runs.items())
        disconnected=bool(previous_runs and current_runs and not (previous_runs.keys() & current_runs.keys()))
        if len(votes)<1 or (last is not None and k!=last+1) or changed_run or disconnected:
            if len(part)>=1:
                parts.append(part)
            part=[]
        if len(votes)>=1:
            x=sum(v[0] for r,v in votes)/len(votes);y=sum(v[1] for r,v in votes)/len(votes)
            times=[v[2] for r,v in votes]
            deviations=[math.hypot(v[0]-x,v[1]-y) for r,v in votes]
            mean=sum(times)/len(times)
            row={'station':k,'x':x,'y':y,'n_refs':len(votes),'elapsed_mean_s':mean,
                 'elapsed_min_s':min(times),'elapsed_max_s':max(times),
                 'elapsed_std_s':math.sqrt(sum((t-mean)**2 for t in times)/len(times)),
                 'mean_abs_dev_m':sum(deviations)/len(deviations),'max_dev_m':max(deviations),
                 'votes':votes}
            row['is_estimated']=len(votes)<required
            row['was_adjusted']=False;row['gap_metres']=0.0;row['raw_y']=y
            part.append(row);previous_y=y
        last=k;previous_runs=current_runs
    if len(part)>=1:
        parts.append(part)
    if not parts or not any(row['n_refs']>=required for part in parts for row in part):
        for ref in refs:
            excluded.append({'ref_id':ref.key,'mmsi':ref.mmsi,'trip_id':ref.trip,
                'reason':'no_two_adjacent_locally_supported_sections','action':'excluded',
                'original_edges':sum(len(c)-1 for c in ref.chunks),'retained_edges':0})
        raise NoMeanData('No two adjacent sections have enough nearby independent voyages after filtering. No mean was fabricated.')
    cohort={ref.key for part in parts for row in part if row['n_refs']>=required for ref,value in row['votes']}
    parts=[[row for row in part if any(ref.key in cohort for ref,value in row['votes'])] for part in parts]
    parts=[part for part in parts if part]
    parts,repair_notes=continuous_profile(parts,options,cancel)
    warnings.extend(repair_notes)
    for part_no,part in enumerate(parts,1):
        for j,row in enumerate(part):
            row['part']=part_no;row['sequence']=len(rows)+1
            rows.append(row)
            if j and row['elapsed_mean_s']<part[j-1]['elapsed_mean_s']-1e-6:
                warnings.append('Mean elapsed time decreases where contributor support changes. Inspect the time profile; no monotonic time values were fabricated.')
    intervals=defaultdict(list)
    for part in parts:
        for row in part:
            for ref,value in row['votes']:
                centre=row['station']*options.step_metres
                intervals[ref.key].append((centre-1e-5,centre+1e-5))
        for a,b in zip(part,part[1:]):
            keys_a={ref.key for ref,value in a['votes']}
            keys_b={ref.key for ref,value in b['votes']}
            for key in keys_a & keys_b:
                intervals[key].append((a['station']*options.step_metres,b['station']*options.step_metres))
    contributors=[]
    for ref in refs:
        ranges=[]
        for lo,hi in sorted(intervals[ref.key]):
            if ranges and lo<=ranges[-1][1]+1e-8:ranges[-1]=(ranges[-1][0],max(hi,ranges[-1][1]))
            else:ranges.append((lo,hi))
        ends=[hi for lo,hi in ranges]
        chunks=[]
        for chunk in ref.chunks:
            run=[]
            for a,b in zip(chunk,chunk[1:]):
                lo,hi=sorted((direction*a.x,direction*b.x))
                index=bisect_right(ends,lo+1e-8)
                keep=index<len(ranges) and ranges[index][0]<hi-1e-8
                if keep:
                    if not run:run=[a]
                    run.append(b)
                elif run:
                    chunks.append(run);run=[]
            if run:chunks.append(run)
        retained=sum(len(chunk)-1 for chunk in chunks)
        original=sum(len(chunk)-1 for chunk in ref.chunks)
        if retained<original:
            excluded.append({'ref_id':ref.key,'mmsi':ref.mmsi,'trip_id':ref.trip,
                'reason':'no_local_overlap_or_distant_branch','action':'partial' if retained else 'excluded',
                'original_edges':original,'retained_edges':retained})
        if chunks:contributors.append(Reference(ref.key,ref.mmsi,ref.trip,ref.origin,ref.origin_basis,chunks))
    if used_refs is not None:used_refs.extend(contributors)
    warnings.append('Local support uses at least '+str(required)+' independent voyages per section; all selected voyages need not overlap. Maximum northing spread is '+str(options.max_reference_separation_metres)+' m. Unsupported tails and distant branches were excluded from reference outputs and corridor. Original endpoints bracketing an interpolated section are retained.')
    components=[QgsGeometry.fromPolylineXY([QgsPointXY(r['x'],r['y']) for r in part]) for part in parts]
    return rows,parts,components,'projected_easting_sections',samples,list(dict.fromkeys(warnings))


def aligned_time(part,local):
    travelled=0.0
    for a,b in zip(part,part[1:]):
        length=math.hypot(b['x']-a['x'],b['y']-a['y'])
        if local<=travelled+length or b is part[-1]:
            f=min(1,max(0,(local-travelled)/max(length,1e-12)))
            return a['elapsed_mean_s']+f*(b['elapsed_mean_s']-a['elapsed_mean_s'])
        travelled+=length
    return part[0]['elapsed_mean_s']


def build_corridor(refs,rows,parts,components,options,cancel=lambda:False):
    """A symmetric point-connected envelope, with no circular buffers or unions."""
    from qgis.core import QgsGeometry,QgsPointXY
    ordered=sorted(rows,key=lambda r:r['x']);xs=[r['x'] for r in ordered]
    raw=[r['max_dev_m'] for r in ordered]
    def at_x(x,name):
        j=max(0,min(len(xs)-2,bisect_right(xs,x)-1))
        f=(x-xs[j])/max(xs[j+1]-xs[j],1e-12)
        return ordered[j][name]+f*(ordered[j+1][name]-ordered[j][name])
    chain=0.0
    for j,row in enumerate(rows):
        if j:chain+=math.hypot(row['x']-rows[j-1]['x'],row['y']-rows[j-1]['y'])
        row['chainage_m']=chain
    # Include observed reference deviations in neighbouring section envelopes.
    deviations=[]
    for ref in refs:
        for point in ref.points:
            stop_if(cancel)
            transverse=abs(point.y-at_x(point.x,'y'))
            j=max(0,min(len(xs)-2,bisect_right(xs,point.x)-1))
            for index in (j,j+1):raw[index]=max(raw[index],transverse)
            d,signed,loc,component,edge,local=closest(components,point.x,point.y)
            elapsed=aligned_time(parts[component],local)
            deviations.append(dict(ref_id=ref.key,mmsi=ref.mmsi,trip_id=ref.trip,source_layer=point.layer,
                source_fid=point.fid,time=stamp(point.t),origin_time=stamp(ref.origin),origin_basis=ref.origin_basis,
                elapsed_s=point.t-ref.origin,mean_elapsed_s=elapsed,time_diff_s=point.t-ref.origin-elapsed,
                distance_m=d,signed_distance_m=signed,transverse_distance_m=transverse,chainage_m=loc,x=point.x,y=point.y))
    # Test every observed edge at each crossed section too. This prevents a long
    # reference edge from escaping where the mean bends between its endpoints.
    for ref in refs:
        for chunk in ref.chunks:
            for a,b in zip(chunk,chunk[1:]):
                stop_if(cancel)
                if abs(b.x-a.x)<1e-12:continue
                lo,hi=sorted((a.x,b.x))
                for index in range(bisect_left(xs,lo),bisect_right(xs,hi)):
                    f=(xs[index]-a.x)/(b.x-a.x)
                    y=a.y+f*(b.y-a.y)
                    raw[index]=max(raw[index],abs(y-ordered[index]['y']))
    for j,row in enumerate(ordered):
        local=raw[max(0,j-options.width_window):min(len(raw),j+options.width_window+1)]
        row['reference_envelope_m']=max(local)
        # 0.01 m only prevents a degenerate polygon when all references coincide.
        row['radius_m']=max(0.01,(1+options.corridor_extra_factor)*row['reference_envelope_m'])
        row['left_m']=row['right_m']=row['radius_m']
    all_x=[d['x'] for d in deviations]
    start=min([xs[0]]+all_x)-options.step_metres
    end=max([xs[-1]]+all_x)+options.step_metres
    upper=[QgsPointXY(start,at_x(start,'y')+ordered[0]['radius_m'])]
    lower=[QgsPointXY(start,at_x(start,'y')-ordered[0]['radius_m'])]
    for row in ordered:
        upper.append(QgsPointXY(row['x'],row['y']+row['radius_m']))
        lower.append(QgsPointXY(row['x'],row['y']-row['radius_m']))
    upper.append(QgsPointXY(end,at_x(end,'y')+ordered[-1]['radius_m']))
    lower.append(QgsPointXY(end,at_x(end,'y')-ordered[-1]['radius_m']))
    ring=upper+list(reversed(lower))+[upper[0]]
    corridor=QgsGeometry.fromPolygonXY([ring])
    boundary=QgsGeometry.fromMultiPolylineXY([upper,lower,[upper[0],lower[0]],[upper[-1],lower[-1]]])
    reference=QgsGeometry.unaryUnion([route_geometry(ref) for ref in refs])
    uncovered=reference.difference(corridor)
    verified=corridor.isGeosValid() and uncovered.isEmpty()
    for item in deviations:
        item['boundary_clearance_m']=QgsGeometry.fromPointXY(QgsPointXY(item['x'],item['y'])).distance(boundary)
    coverage=dict(verified=verified,minimum_reference_clearance_m=reference.distance(boundary),
        final_area_m2=corridor.area(),method='point_connected_easting_envelope',extra_factor=options.corridor_extra_factor,
        total_factor=1+options.corridor_extra_factor,zero_spread_epsilon_m=0.01,
        estimated_points=sum(row['is_estimated'] for row in rows),repaired_points=sum(row['was_adjusted'] for row in rows))
    return corridor,boundary,deviations,coverage


def write_csv(path,rows,fields):
    with open(path,'w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore')
        writer.writeheader();writer.writerows(rows)


def output_layers(folder,number,refs,rows,parts,components,corridor,boundary,deviations,selection_wkb,selection_crs,options):
    from qgis.core import (QgsVectorLayer,QgsField,QgsFeature,QgsGeometry,QgsPointXY,
                           QgsVectorFileWriter,QgsCoordinateTransformContext,QgsCoordinateReferenceSystem,QgsCoordinateTransform)
    from qgis.PyQt.QtCore import QVariant
    context=QgsCoordinateTransformContext()
    gpkg=folder/'manual_mean_results.gpkg'
    names=[]
    def layer(kind,name,fields,features):
        result=QgsVectorLayer(f'{kind}?crs={options.metric_crs}',name,'memory')
        result.dataProvider().addAttributes([QgsField(n,t) for n,t in fields]);result.updateFields()
        batch=[]
        for geom,attrs in features:
            f=QgsFeature(result.fields());f.setGeometry(geom);f.setAttributes(attrs);batch.append(f)
        if not result.dataProvider().addFeatures(batch)[0]:
            raise RuntimeError('Could not create features: '+name)
        result.updateExtents()
        save=QgsVectorFileWriter.SaveVectorOptions();save.driverName='GPKG';save.layerName=name
        save.actionOnExistingFile=QgsVectorFileWriter.CreateOrOverwriteLayer if gpkg.exists() else QgsVectorFileWriter.CreateOrOverwriteFile
        error=QgsVectorFileWriter.writeAsVectorFormatV3(result,str(gpkg),context,save)
        if error[0]!=QgsVectorFileWriter.NoError:
            raise RuntimeError(str(error))
        names.append(name)
    mean_fields=[('sequence',QVariant.Int),('part',QVariant.Int),('chainage_m',QVariant.Double),
                 ('raw_y',QVariant.Double),('reference_envelope_m',QVariant.Double),('n_refs',QVariant.Int),('mean_elapsed',QVariant.String),('is_estimated',QVariant.Bool),('was_adjusted',QVariant.Bool),('gap_metres',QVariant.Double),('elapsed_mean_s',QVariant.Double),('elapsed_mean_min',QVariant.Double),
                 ('elapsed_min_s',QVariant.Double),('elapsed_max_s',QVariant.Double),('elapsed_std_s',QVariant.Double),
                 ('mean_abs_dev_m',QVariant.Double),('max_dev_m',QVariant.Double),('radius_m',QVariant.Double),
                 ('left_m',QVariant.Double),('right_m',QVariant.Double)]
    for row in rows:
        row['elapsed_mean_min']=row['elapsed_mean_s']/60
    to_wgs=QgsCoordinateTransform(QgsCoordinateReferenceSystem(options.metric_crs),QgsCoordinateReferenceSystem('EPSG:4326'),context)
    for row in rows+deviations:
        p=to_wgs.transform(row['x'],row['y'])
        row['lon'],row['lat']=p.x(),p.y()
    mean_fields += [('lon',QVariant.Double),('lat',QVariant.Double)]
    layer('Point',f'mean_ais-{number}',mean_fields,
          [(QgsGeometry.fromPointXY(QgsPointXY(r['x'],r['y'])),[r[n] for n,t in mean_fields]) for r in rows])
    line=QgsGeometry.fromMultiPolylineXY([g.asPolyline() for g in components])
    layer('MultiLineString',f'mean_path{number}',[('result_id',QVariant.Int),('references',QVariant.Int),('parts',QVariant.Int),('length_m',QVariant.Double)],
          [(line,[number,len(refs),len(parts),line.length()])])
    layer('MultiLineString',f'coridor_{number}',[('result_id',QVariant.Int),('extra_factor',QVariant.Double)],[(boundary,[number,options.corridor_extra_factor])])
    boundary_features=[]
    boundary_rows=[]
    for ring_no,ring in enumerate(boundary.asMultiPolyline()[:2],1):
        for seq,p in enumerate(ring,1):
            d,side,chain,part_id,edge,local=closest(components,p.x(),p.y())
            elapsed=aligned_time(parts[part_id],local)
            boundary_features.append((QgsGeometry.fromPointXY(p),[number,ring_no,seq,d,chain,elapsed]))
            boundary_rows.append({'ring':ring_no,'sequence':seq,'x':p.x(),'y':p.y(),'to_mean_m':d,'chainage_m':chain,'mean_elapsed_s':elapsed})
    layer('Point',f'coridor_points_{number}',[('result_id',QVariant.Int),('ring',QVariant.Int),('sequence',QVariant.Int),
          ('to_mean_m',QVariant.Double),('chainage_m',QVariant.Double),('mean_elapsed_s',QVariant.Double)],boundary_features)
    write_csv(folder/'corridor_boundary.csv',boundary_rows,['ring','sequence','x','y','to_mean_m','chainage_m','mean_elapsed_s'])
    area=QgsGeometry(corridor);area.convertToMultiType()
    layer('MultiPolygon',f'coridor_area_{number}',[('result_id',QVariant.Int),('area_m2',QVariant.Double)],[(area,[number,area.area()])])
    selection=QgsGeometry();selection.fromWkb(selection_wkb)
    selection.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem(selection_crs),QgsCoordinateReferenceSystem(options.metric_crs),context))
    selection.convertToMultiType()
    layer('MultiPolygon',f'selection_{number}',[('result_id',QVariant.Int)],[(selection,[number])])
    return names,str(gpkg)


def report_files(folder,number,refs,rows,parts,deviations,coverage,options,stats,warnings):
    def table(items,fields):
        return '<table><tr>'+''.join('<th>'+html.escape(name)+'</th>' for name in fields)+'</tr>'+''.join('<tr>'+''.join('<td>'+html.escape(str(item.get(name,'')))+'</td>' for name in fields)+'</tr>' for item in items)+'</table>'
    point_fields=['ref_id','mmsi','trip_id','source_layer','source_fid','time','origin_time','origin_basis',
                  'elapsed_s','mean_elapsed_s','time_diff_s','distance_m','transverse_distance_m','chainage_m','boundary_clearance_m','x','y']
    write_csv(folder/'reference_deviations.csv',deviations,point_fields)
    mean_fields=['sequence','chainage_m','x','y','lon','lat','n_refs','mean_elapsed','elapsed_mean_s','is_estimated','was_adjusted','gap_metres','raw_y','mean_abs_dev_m','max_dev_m','reference_envelope_m','radius_m']
    write_csv(folder/'mean_points.csv',rows,mean_fields)
    comparisons=[]
    for row in rows:
        for ref,value in row['votes']:
            comparisons.append(dict(sequence=row['sequence'],ref_id=ref.key,mmsi=ref.mmsi,elapsed_s=value[2],
                mean_elapsed_s=row['elapsed_mean_s'],time_diff_s=value[2]-row['elapsed_mean_s'],
                matched_distance_m=math.hypot(value[0]-row['x'],value[1]-row['y'])))
    write_csv(folder/'section_comparison.csv',comparisons,['sequence','ref_id','mmsi','elapsed_s','mean_elapsed_s','time_diff_s','matched_distance_m'])
    summary=[]
    for ref in refs:
        values=[item for item in deviations if item['ref_id']==ref.key]
        if not values:continue
        summary.append(dict(ref_id=ref.key,mmsi=ref.mmsi,trip_id=ref.trip,origin_time=stamp(ref.origin),
            points=len(values),mean_distance_m=sum(item['distance_m'] for item in values)/len(values),max_distance_m=max(item['distance_m'] for item in values)))
    fields=['ref_id','mmsi','trip_id','origin_time','points','mean_distance_m','max_distance_m']
    write_csv(folder/'reference_summary.csv',summary,fields)
    write_csv(folder/'day_expansion.csv',stats.get('day_expansion',[]),['mmsi','date_utc','selected_count','available_count','selected_fraction','threshold','expanded'])
    text='''<!doctype html><html lang="tr"><meta charset="utf-8"><title>Kesintisiz ortalama rota</title><style>body{font:15px Arial;margin:35px;line-height:1.5}table{border-collapse:collapse}td,th{border:1px solid #bbb;padding:6px}pre{white-space:pre-wrap}</style><h1>Kesintisiz ortalama rota ve noktalardan oluşturulan koridor</h1>'''
    text+=f'<p>Sonuç {number}: {len(refs)} referans sefer, {len(rows)} ortalama nokta. Tahmini nokta: {sum(r["is_estimated"] for r in rows)}. Yerel olarak düzeltilen nokta: {sum(r["was_adjusted"] for r in rows)}.</p>'
    text+='''<h2>Seçim ve gün bazında tamamlama</h2><p>Seçilen geçerli kayıtların aynı MMSI ve UTC günündeki yüklü kayıtlara oranı en az %47,5 ise, o MMSI ve güne ait alan dışındaki kayıtlar da aday olur. Farklı günler karıştırılmaz. Pay ve payda, seçilen yüklü katmanlardaki geçerli ve tekrarsız konum kayıtlarından hesaplanır; diskteki yüklenmemiş CSV dosyaları taranmaz. trip_id varsa farklı seferler ayrı tutulur. Tamamlanan kayıtlar yine konum, zaman ve yön kontrolünden geçer.</p>
<h2>Ortalama ve süre</h2><p>Metre cinsinden ortak doğu koordinatı kesitlerinde her sefer bir oy verir. En az iki seferin desteklediği rota ailesi esas alınır; bu ailedeki tek seferli uçlar düşük destekli tahmin olarak işaretlenir. Boşluklar komşu kesitlerden doğrusal konum ve süre enterpolasyonu ile doldurulur. is_estimated=true gözlem eksikliği veya tek referans desteğini, n_refs=0 doğrudan aralık tahminini gösterir. Uzun boşluklarda tahmini rota belirsizdir ve deniz/kara maskesiyle doğrulanmış sayılmaz. Aynı gün ve seferin yüklü ilk kaydı süre başlangıcıdır; doğrulanmış liman kalkışı değildir.</p>
<p>mean_elapsed biçimi saat:dakika:saniye,salise şeklindedir; örnek 00:12:32,44. Sayısal elapsed_mean_s hesaplama ve sıralama için korunur. Süreler gerçek zamana dayalı referans ortalamalarıdır; yeni gemi için doğrulanmış ETA değildir.</p>
<h2>Yerel şekil kontrolü</h2><p>Kısa ve ani sapmalar komşu kesitlerin dayanıklı yerel eğilimiyle karşılaştırılır. Referans kümesi değişirken oluşan belirgin sıçramalar hafifletilir. Katkı veren seferler tutarlı biçimde aynı gerçek kıvrımı gösteriyorsa kıvrım korunur. was_adjusted ve raw_y, yapılan düzeltmeyi izlenebilir kılar. Rota genel bir düz çizgiye oturtulmaz.</p>
<h2>Koridor matematiği</h2><pre>m_k = (x_k, ortalama_y_k)
x = |referans_y(x_k) - ortalama_y_k|
D_k = ilgili kesit ve komşuluğundaki en büyük x
R_k = (1 + 1.75) D_k = 2.75 D_k
üst_k = (x_k, ortalama_y_k + R_k)
alt_k = (x_k, ortalama_y_k - R_k)</pre>
<p>Üst ve alt noktalar ayrı ayrı sırayla çizgilerle birleştirilir. Koridor simetrik olarak ortalama merkezlidir. Her kesitte en dış referansın mesafesi esas alınır; bunun 1,75 katı kadar ek dış pay bırakılır. Doğu–batı çalışması için mesafe, aynı doğu koordinatındaki kuzey–güney kesitinde ölçülür; en kısa dik mesafe ile aynı olmak zorunda değildir. Komşuluk maksimumu genişliği dışarı doğru düzenleyebilir. Tam çakışan referanslarda geometrinin sıfır genişliğe çökmesini önlemek için yalnızca 0,01 m sayısal taban kullanılır. Uçlar düz çizgilerle kapatılır; dairesel tampon ve referans çevresinde ek tampon birleşimi yoktur.</p>
<p>Reference nokta ve çizgi katmanı oluşturulmaz. Uzaklıklar CSV dökümlerinde ve ortalama nokta özniteliklerinde bulunur. Koridor kapsama kontrolü, yalnızca hesaba katılan referans kesimlerine aittir; tahmini aralıklarda gerçek gözlem veya güvenli seyir garantisi değildir.</p>'''
    text+='<h2>Kapsama kontrolü</h2><pre>'+html.escape(json.dumps(coverage,ensure_ascii=False,indent=2))+'</pre>'
    text+='<h2>Referans özeti</h2>'+table(summary,fields)
    text+='<h2>Gün bazında tamamlama</h2>'+table(stats.get('day_expansion',[]),['mmsi','date_utc','selected_count','available_count','selected_fraction','expanded'])
    text+='<h2>Kontrol notları</h2><ul>'+''.join('<li>'+html.escape(w)+'</li>' for w in warnings)+'</ul><h2>İşlem bilgileri</h2><pre>'+html.escape(json.dumps(stats,ensure_ascii=False,indent=2))+'</pre></html>'
    (folder/'report.html').write_text(text,encoding='utf-8')
    return summary


def run_analysis(refs,folder,first_number,selection_wkb,selection_crs,options,stats=None,cancel=lambda:False,log=lambda s:None,progress=lambda p:None):
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    write_csv(folder/'day_expansion.csv',(stats or {}).get('day_expansion',[]),['mmsi','date_utc','selected_count','available_count','selected_fraction','threshold','expanded'])
    groups=defaultdict(list)
    for ref in refs:
        dx=ref.points[-1].x-ref.points[0].x
        direction='east' if dx>=0 else 'west'
        if options.direction=='both' or direction==options.direction:
            groups[direction].append(ref)
    number=first_number;outputs=[];all_warnings=[];excluded=[];skipped_groups=[]
    if not groups:
        note='No selected voyage matches the requested direction.'
        log(note);all_warnings.append(note);skipped_groups.append(note)
    exclusion_fields=['direction','ref_id','mmsi','trip_id','action','reason','original_edges','retained_edges']
    for direction,group in sorted(groups.items()):
        stop_if(cancel)
        if len(group)<options.min_references:
            note=f'{direction}: skipped; only {len(group)} voyage(s), {options.min_references} required.'
            log(note);all_warnings.append(note);skipped_groups.append(note);continue
        log(f'Computing {direction} group: {len(group)} references')
        group_excluded=[];prepared=[]
        try:
            rows,parts,components,anchor,samples,warnings=build_mean(group,options,cancel,group_excluded,prepared)
        except NoMeanData as exc:
            note=f'{direction}: skipped; {exc}'
            log(note);all_warnings.append(note);skipped_groups.append(note);continue
        finally:
            for item in group_excluded:
                item['direction']=direction
                log(f"{item['action']}: MMSI {item['mmsi']}, trip {item['trip_id']}: {item['reason']}")
            excluded.extend(group_excluded)
            write_csv(folder/'excluded_references.csv',excluded,exclusion_fields)
        selected_count=len(group)
        group=prepared
        log(f'Using {len(group)} of {selected_count} references after alignment checks')
        progress(55)
        corridor,boundary,deviations,coverage=build_corridor(group,rows,parts,components,options,cancel)
        progress(80)
        target=folder/f'result_{number}';target.mkdir()
        names,gpkg=output_layers(target,number,group,rows,parts,components,corridor,boundary,deviations,selection_wkb,selection_crs,options)
        write_csv(target/'excluded_references.csv',group_excluded,exclusion_fields)
        per_stats=dict(stats or {},direction=direction,alignment_method=anchor,selected_references=selected_count,used_references=len(group),excluded_references=group_excluded)
        report_files(target,number,group,rows,parts,deviations,coverage,options,per_stats,warnings)
        result={'number':number,'direction':direction,'references':len(group),'mean_points':len(rows),
                'excluded_references':group_excluded,'parts':len(parts),'layers':names,'geopackage':gpkg,'coverage':coverage,'warnings':warnings,
                'report':str(target/'report.html')}
        (target/'summary.json').write_text(json.dumps(dict(result,settings=asdict(options),status='complete'),indent=2),encoding='utf-8')
        outputs.append(result);number+=1;all_warnings.extend(warnings)
    write_csv(folder/'excluded_references.csv',excluded,exclusion_fields)
    summary={'status':'complete','has_mean':bool(outputs),'first_output_number':first_number,'last_output_number':number-1,
             'outputs':outputs,'settings':asdict(options),'selection_stats':stats or {},'warnings':all_warnings,'excluded_references':excluded,'skipped_groups':skipped_groups}
    (folder/'summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
    notes=''.join('<li>'+html.escape(note)+'</li>' for note in skipped_groups)
    if not outputs:notes='<li>Filtreleme tamamlandı; yeterli yerel örtüşme bulunmadığından ortalama üretilmedi.</li>'+notes
    links=''.join(f'<li><a href="result_{out["number"]}/report.html">Sonuç {out["number"]} — {out["direction"]}: {out["references"]} referans</a></li>' for out in outputs)
    (folder/'report.html').write_text('<!doctype html><meta charset="utf-8"><title>Ortalama rota sonuçları</title><body style="font:16px Arial;margin:40px"><h1>Ortalama rota ve koridor sonuçları</h1><p>Hesaplama, süre tanımları, matematik ve referans dökümleri için sonuç raporunu açın. Kesim seçimi ve çıkarılan bölümler <a href="excluded_references.csv">excluded_references.csv</a> dosyasında listelenir.</p><ul>'+links+'</ul><ul>'+notes+'</ul></body>',encoding='utf-8')
    progress(100)
    return summary


def next_number(parent,project):
    maximum=0
    for layer in project.mapLayers().values():
        match=re.fullmatch(r'(?:mean_ais-|mean_path|coridor_)(\d+)',layer.name())
        if match:
            maximum=max(maximum,int(match[1]))
    for path in Path(parent).glob('manual_mean_*/summary.json'):
        try:
            maximum=max(maximum,int(json.loads(path.read_text())['last_output_number']))
        except (OSError,ValueError,KeyError):
            pass
    return maximum+1


def load_results(folder,project=None):
    from qgis.core import QgsProject,QgsVectorLayer,QgsMarkerSymbol,QgsLineSymbol,QgsFillSymbol
    project=project or QgsProject.instance()
    folder=Path(folder);summary=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
    if summary['status']!='complete':
        raise ValueError('The result is incomplete.')
    created=[]
    for out in summary['outputs']:
        target=folder/f'result_{out["number"]}'
        gpkg=target/'manual_mean_results.gpkg'
        group=project.layerTreeRoot().insertGroup(0,f'Mean result {out["number"]}')
        ordered=sorted(out['layers'],key=lambda n:0 if n.startswith('mean_ais-') else 1 if n.startswith('mean_path') else 2 if n.startswith('coridor_points') else 3 if n.startswith('coridor_') else 4)
        for name in ordered:
            layer=QgsVectorLayer(str(gpkg)+'|layername='+name,name,'ogr')
            if not layer.isValid():
                raise RuntimeError('Unable to load '+name)
            if name.startswith('mean_ais-'):
                symbol=QgsMarkerSymbol.createSimple({'color':'230,25,35','size':'2','outline_style':'no'})
            elif name.startswith('mean_path'):
                symbol=QgsLineSymbol.createSimple({'line_color':'230,25,35','line_width':'0.7'})
            elif name.startswith('coridor_points'):
                symbol=QgsMarkerSymbol.createSimple({'color':'0,155,65','size':'0.8','outline_style':'no'})
            elif name.startswith('coridor_area'):
                symbol=QgsFillSymbol.createSimple({'style':'no','outline_color':'0,155,65','outline_width':'0.5'})
            elif name.startswith('coridor_'):
                symbol=QgsLineSymbol.createSimple({'line_color':'0,155,65','line_width':'0.65'})
            elif name.startswith('reference_ais'):
                symbol=QgsMarkerSymbol.createSimple({'color':'65,65,65','size':'0.85','outline_style':'no'})
            elif name.startswith('reference_path'):
                symbol=QgsLineSymbol.createSimple({'line_color':'100,100,100','line_width':'0.25'})
            else:
                symbol=QgsFillSymbol.createSimple({'style':'no','outline_color':'210,160,0','outline_width':'0.4'})
            layer.renderer().setSymbol(symbol)
            layer.setCustomProperty('manual_mean/result',out['number'])
            project.addMapLayer(layer,False);node=group.addLayer(layer)
            if name.startswith(('selection_','coridor_area_')):
                node.setItemVisibilityChecked(False)
            created.append(layer)
    return created


def task_is_active(task):
    """QGIS owns tasks and may already have deleted the underlying C++ object."""
    if task is None:
        return False
    try:
        from qgis.core import QgsTask
        return task.status() in (QgsTask.Queued,QgsTask.OnHold,QgsTask.Running)
    except RuntimeError:
        return False


def launch():
    """Create a small drawing controller; left clicks add polygon vertices."""
    from qgis.core import (QgsProject,QgsWkbTypes,QgsGeometry,QgsPointXY,QgsTask,QgsApplication,
                           QgsCoordinateReferenceSystem,QgsCoordinateTransform)
    from qgis.gui import QgsMapTool,QgsRubberBand
    from qgis.PyQt.QtCore import Qt,QObject,pyqtSignal,QUrl
    from qgis.PyQt.QtGui import QColor,QDesktopServices
    from qgis.PyQt.QtWidgets import (QAction,QDialog,QFormLayout,QVBoxLayout,QHBoxLayout,QLabel,
        QLineEdit,QPushButton,QFileDialog,QListWidget,QListWidgetItem,QAbstractItemView,
        QDoubleSpinBox,QSpinBox,QComboBox,QDialogButtonBox,QMessageBox,QScrollArea,QWidget)
    from qgis.utils import iface
    global manual_mean_controller
    old=globals().get('manual_mean_controller')
    if old is not None:
        if task_is_active(old.task):
            QMessageBox.information(iface.mainWindow(),'Mean path','A drawing analysis is still running.')
            return
        old.cleanup()

    class LassoTool(QgsMapTool):
        completed=pyqtSignal(object,str)
        def __init__(self,canvas):
            super().__init__(canvas)
            self.canvas=canvas;self.points=[]
            self.band=QgsRubberBand(canvas,QgsWkbTypes.PolygonGeometry)
            self.band.setColor(QColor(210,150,0,220));self.band.setFillColor(QColor(240,185,0,35));self.band.setWidth(2)
            self.setCursor(Qt.CrossCursor)
        def canvasPressEvent(self,event):
            if event.button()==Qt.RightButton:
                self.finish()
            elif event.button()==Qt.LeftButton:
                point=self.toMapCoordinates(event.pos())
                if not self.points or point!=self.points[-1]:
                    self.points.append(point)
                self.preview()
        def preview(self,cursor=None):
            self.band.reset(QgsWkbTypes.PolygonGeometry)
            vertices=list(self.points)
            if cursor is not None and vertices:
                vertices.append(cursor)
            for index,point in enumerate(vertices):
                self.band.addPoint(point,index==len(vertices)-1)
        def canvasMoveEvent(self,event):
            if self.points:
                self.preview(self.toMapCoordinates(event.pos()))
        def canvasReleaseEvent(self,event):
            # Vertices are committed on clicks only; releasing never completes a polygon.
            pass
        def finish(self):
            if len(set((point.x(),point.y()) for point in self.points))<3:
                return
            geom=QgsGeometry.fromPolygonXY([self.points+[self.points[0]]])
            if not geom.isGeosValid():
                geom=geom.makeValid()
            if geom.isEmpty() or geom.area()<=0:
                return
            self.band.setToGeometry(geom,None)
            self.completed.emit(bytes(geom.asWkb()),self.canvas.mapSettings().destinationCrs().authid() or self.canvas.mapSettings().destinationCrs().toWkt())
        def keyPressEvent(self,event):
            if event.key()==Qt.Key_Escape:
                self.reset();self.canvas.unsetMapTool(self)
            elif event.key() in (Qt.Key_Return,Qt.Key_Enter):
                self.finish()
            elif event.key() in (Qt.Key_Backspace,Qt.Key_Delete):
                if self.points:
                    self.points.pop()
                self.preview()
        def reset(self):
            self.points=[]
            self.band.reset(QgsWkbTypes.PolygonGeometry)
        def deactivate(self):
            self.reset()
            super().deactivate()
        def dispose(self):
            self.reset();self.canvas.scene().removeItem(self.band)

    class Controller(QObject):
        def __init__(self):
            super().__init__(iface.mainWindow())
            self.task=None;self.tool=None;self.previous=None;self.options=Options();self.layers=[];self.output=None;self.last_report=None
            self.toolbar=iface.addToolBar('Manual AIS mean')
            self.draw_action=QAction('Draw AIS area',self.toolbar)
            self.settings_action=QAction('Mean settings',self.toolbar)
            self.report_action=QAction('Open last report',self.toolbar)
            self.toolbar.addAction(self.draw_action);self.toolbar.addAction(self.settings_action);self.toolbar.addAction(self.report_action)
            self.draw_action.triggered.connect(self.arm)
            self.settings_action.triggered.connect(self.configure)
            self.report_action.triggered.connect(self.open_report)
        def configure(self):
            if task_is_active(self.task):
                return False
            dialog=QDialog(iface.mainWindow());dialog.setWindowTitle('Manual AIS mean settings - continuous v4');dialog.resize(780,740)
            outer=QVBoxLayout(dialog);scroll=QScrollArea();scroll.setWidgetResizable(True);body=QWidget();form=QFormLayout(body)
            scroll.setWidget(body);outer.addWidget(scroll)
            form.addRow(QLabel('Use already loaded AIS point layers. Draw one coherent route family.\nLeft click adds a vertex. Right click or Enter finishes. Backspace undoes. Esc cancels.'))
            available=[l for l in QgsProject.instance().mapLayers().values() if hasattr(l,'geometryType') and l.geometryType()==QgsWkbTypes.PointGeometry and not l.name().startswith(('mean_','coridor_'))]
            if not available:
                QMessageBox.warning(iface.mainWindow(),'No AIS points','Load your AIS point layer first. CSV archive selection is not needed.');return False
            listing=QListWidget();listing.setMinimumHeight(150)
            selected_ids={l.id() for l in self.layers}
            for layer in available:
                item=QListWidgetItem(layer.name());item.setData(Qt.UserRole,layer.id());item.setFlags(item.flags()|Qt.ItemIsUserCheckable)
                default=layer.id() in selected_ids if selected_ids else layer==iface.activeLayer() or layer.name().startswith('ais_')
                item.setCheckState(Qt.Checked if default else Qt.Unchecked);listing.addItem(item)
            form.addRow('AIS point layers',listing)
            folder=QLineEdit(str(self.output) if self.output else '')
            browse=QPushButton('Browse');row=QHBoxLayout();row.addWidget(folder);row.addWidget(browse)
            def choose():
                chosen=QFileDialog.getExistingDirectory(dialog,'Select output parent folder',folder.text())
                if chosen:folder.setText(chosen)
            browse.clicked.connect(choose);form.addRow('Output parent folder',row)
            texts={}
            for name,label in [('metric_crs','Calculation CRS in metres'),('time_field','Time field (blank = auto)'),
                               ('trip_field','Trip field (blank = auto)'),('mmsi_field','MMSI field (blank = auto)'),
                               ('start_date','Optional start date: yyyy-MM-dd'),('end_date','Optional end date: yyyy-MM-dd')]:
                edit=QLineEdit(getattr(self.options,name));form.addRow(label,edit);texts[name]=edit
            direction=QComboBox()
            for label,value in [('Both, split opposite directions','both'),('Westbound only','west'),('Eastbound only','east')]:
                direction.addItem(label,value)
            direction.setCurrentIndex(max(0,direction.findData(self.options.direction)));form.addRow('Travel direction',direction)
            controls={}
            for name,label,minimum,maximum,decimals in [('step_metres','Mean point spacing (m)',5,10000,0),
                  ('corridor_extra_factor','Extra distance beyond reference (multiple of x)',0,10,2),
                  ('expansion_fraction','MMSI/day selection fraction for expansion',0.01,1,3),
                  ('spike_threshold_metres','Minimum short-excursion correction threshold (m)',1,5000,0),
                  ('reverse_tolerance_metres','Small reverse movement tolerance (m)',0,1000,0),
                  ('max_reference_separation_metres','Maximum northing spread within one route family (m)',50,100000,0),
                  ('max_interpolation_minutes','Maximum supported report interval (minutes)',1,1440,0),
                  ('max_interpolation_metres','Maximum supported reference edge (m)',10,100000,0)]:
                widget=QDoubleSpinBox();widget.setRange(minimum,maximum);widget.setDecimals(decimals);widget.setValue(getattr(self.options,name))
                controls[name]=widget;form.addRow(label,widget)
            for name,label,minimum,maximum in [('min_references','Minimum independent voyages',2,1000),('spike_window','Local shape review radius (sections)',2,20),('width_window','Outward width smoothing: neighbour sections',0,20)]:
                widget=QSpinBox();widget.setRange(minimum,maximum);widget.setValue(getattr(self.options,name));controls[name]=widget;form.addRow(label,widget)
            buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel);outer.addWidget(buttons)
            buttons.accepted.connect(dialog.accept);buttons.rejected.connect(dialog.reject)
            if dialog.exec_()!=QDialog.Accepted:
                return False
            layers=[QgsProject.instance().mapLayer(listing.item(i).data(Qt.UserRole)) for i in range(listing.count()) if listing.item(i).checkState()==Qt.Checked]
            if not layers or not folder.text().strip() or not Path(folder.text()).is_dir():
                QMessageBox.warning(iface.mainWindow(),'Missing input','Select point layers and an existing output folder.');return False
            for name,edit in texts.items():setattr(self.options,name,edit.text().strip())
            for name,widget in controls.items():setattr(self.options,name,widget.value())
            self.options.direction=direction.currentData();self.output=Path(folder.text());self.layers=layers
            try:
                source_specs(self.layers,self.options)
                if self.options.start_date and self.options.end_date and self.options.start_date>self.options.end_date:
                    raise ValueError('The start date follows the end date.')
                for value in (self.options.start_date,self.options.end_date):
                    if value:parse_time(value+'T00:00:00Z')
            except Exception as exc:
                QMessageBox.warning(iface.mainWindow(),'Input fields',str(exc));return False
            return True
        def arm(self):
            if task_is_active(self.task):
                iface.messageBar().pushWarning('Mean path','Wait for the current selection analysis.');return
            if not self.layers or self.output is None:
                if not self.configure():return
            if self.tool is None:
                self.tool=LassoTool(iface.mapCanvas());self.tool.completed.connect(self.compute)
            self.tool.reset();self.previous=iface.mapCanvas().mapTool();iface.mapCanvas().setMapTool(self.tool)
            iface.messageBar().pushInfo('Draw AIS area','Left click around the desired AIS points. Right click or Enter finishes; Backspace removes the last vertex; Esc cancels.')
        def compute(self,wkb,crs):
            if task_is_active(self.task):
                iface.messageBar().pushWarning('Mean path','Wait for the current analysis.');return
            if self.previous and self.previous!=self.tool:
                iface.mapCanvas().setMapTool(self.previous)
            self.tool.reset()
            try:
                specs=source_specs(self.layers,self.options)
            except Exception as exc:
                QMessageBox.warning(iface.mainWindow(),'Selected layers',str(exc));return
            options=Options(**asdict(self.options))
            folder=self.output/('manual_mean_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'));folder.mkdir()
            number=next_number(self.output,QgsProject.instance())
            controller=self
            class AnalysisTask(QgsTask):
                def __init__(self):
                    super().__init__('Manual AIS mean and corridor',QgsTask.CanCancel);self.result=None;self.error=None
                def run(self):
                    try:
                        with open(folder/'processing_log.txt','w',encoding='utf-8',buffering=1) as f:
                            def log(message):f.write(datetime.now().isoformat(timespec='seconds')+' '+message+'\n')
                            refs,stats=read_selection(specs,wkb,crs,options,self.isCanceled,log,self.setProgress)
                            self.result=run_analysis(refs,folder,number,wkb,crs,options,stats,self.isCanceled,log,self.setProgress)
                        return True
                    except Exception:
                        self.error=traceback.format_exc();(folder/'error.txt').write_text(self.error,encoding='utf-8');return False
                def finished(self,ok):
                    try:
                        if not ok:
                            QMessageBox.warning(iface.mainWindow(),'Manual mean not completed',f'{self.error}\n\nDetails: {folder / "error.txt"}');return
                        if not self.result['outputs']:
                            controller.last_report=str(folder/'report.html')
                            QMessageBox.information(iface.mainWindow(),'Selection filtered',f'Filtering completed, but no nearby voyages overlap sufficiently to form a mean. No artificial path was created.\nInspect the report and excluded_references.csv.\n{folder}')
                            return
                        try:
                            load_results(folder)
                        except Exception:
                            (folder/'loading_error.txt').write_text(traceback.format_exc(),encoding='utf-8')
                            QMessageBox.warning(iface.mainWindow(),'Results saved',f'Load the saved GeoPackage manually.\n{folder}');return
                        controller.last_report=str(folder/'report.html')
                        QMessageBox.information(iface.mainWindow(),'Mean and corridor ready',f'Result groups: {len(self.result["outputs"])}\nSection adjustment records: {len(self.result.get("excluded_references",[]))}\n{folder}\n\nUse Open last report to read the calculations and deviation tables.')
                    finally:
                        if controller.task is self:
                            controller.task=None
            self.task=AnalysisTask();QgsApplication.taskManager().addTask(self.task)
        def open_report(self):
            if self.last_report:
                QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_report))
        def cleanup(self):
            if self.tool:
                if iface.mapCanvas().mapTool()==self.tool:
                    iface.mapCanvas().unsetMapTool(self.tool)
                self.tool.dispose()
            iface.mainWindow().removeToolBar(self.toolbar);self.toolbar.deleteLater()
    manual_mean_controller=Controller()
    if manual_mean_controller.configure():
        manual_mean_controller.arm()


if __name__ in ('__main__','__console__'):
    launch()
