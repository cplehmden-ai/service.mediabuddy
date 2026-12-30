"""Draft adapter read-only movie ID lookup (batch; no database writes)."""
from library_query import rows
import re


def ids_of(value):
    if not isinstance(value,dict):return {}
    ids={}
    for k,v in value.items():
        k=str(k).lower();v=str(v or '').strip().lower()
        if k=='imdb' and re.fullmatch(r'tt\d+',v):ids[k]=v
        elif k=='tmdb' and v.isdigit() and int(v)>0:ids[k]=str(int(v))
    return ids


def find_movies(rpc, requests, native_paths):
    if not isinstance(requests,list) or not 1<=len(requests)<=128:
        raise ValueError('Invalid movie lookup batch')
    wanted=[ids_of(item) for item in requests]
    if any(not item for item in wanted):raise ValueError('IMDb/TMDB ID required')
    results=[{'matches':[],'conflicts':0} for item in wanted]
    index={}
    for i,ids in enumerate(wanted):
        for pair in ids.items():index.setdefault(pair,set()).add(i)
    props=['title','file','uniqueid','imdbnumber','playcount','lastplayed','resume','userrating','dateadded']
    for row in rows(rpc,'VideoLibrary.GetMovies',{'properties':props},'movies'):
        ids=ids_of(row.get('uniqueid'))
        if 'imdb' not in ids:ids.update(ids_of({'imdb':row.get('imdbnumber')}))
        hits=set()
        for pair in ids.items():hits.update(index.get(pair,()))
        for i in hits:
            item=wanted[i];common=set(item)&set(ids);result=results[i]
            if any(item[k]!=ids[k] for k in common):
                result['conflicts']+=1;continue
            paths=native_paths(row.get('file'))
            if not paths or type(row.get('movieid')) is not int:
                result['conflicts']+=1;continue
            result['matches'].append({'item_id':row['movieid'],'title':str(row.get('title') or '')[:512],
                'paths':paths,'ids':ids,'playback':{k:row[k] for k in ('playcount','lastplayed','resume','userrating','dateadded') if k in row}})
            if len(result['matches'])>64:raise ValueError('Too many matching movies')
    return {'results':results}
