"""Read-only Kodi library lookup, by provider IDs rather than title."""
from library_paths import same_path

PROVIDERS = ('imdb','tmdb','tvdb')


def ids_of(value):
    if not isinstance(value, dict):return {}
    return {str(k).lower():str(v).strip().lower() for k,v in value.items()
            if str(k).lower() in PROVIDERS and v is not None and str(v).strip()}


def rows(rpc, method, params, key):
    start=0
    while True:
        reply=rpc(method, dict(params, limits={'start':start,'end':start+200}))
        values=reply.get(key, [])
        limits=reply.get('limits')
        if not isinstance(values,list) or not isinstance(limits,dict):
            raise ValueError('Invalid Kodi result')
        yield from values
        stop=limits.get('end')
        total=limits.get('total')
        if type(stop) is not int or type(total) is not int:
            raise ValueError('Invalid Kodi limits')
        if stop>=total:return
        if stop<=start:raise ValueError('Kodi pagination did not advance')
        start=stop


def matching_shows(rpc, ids, native_paths):
    matches=[]; conflicts=0
    for row in rows(rpc,'VideoLibrary.GetTVShows',{'properties':['title','uniqueid','file','imdbnumber']},'tvshows'):
        known=ids_of(row.get('uniqueid'))
        # Only use a legacy imdbnumber when it is unambiguously an IMDb ID.
        legacy=str(row.get('imdbnumber') or '').strip().lower()
        if legacy.startswith('tt') and 'imdb' not in known:known['imdb']=legacy
        common=set(ids)&set(known)
        if not any(ids[k]==known[k] for k in common):continue
        if any(ids[k]!=known[k] for k in common):
            conflicts+=1
            continue
        paths=native_paths(row.get('file'))
        if not paths or type(row.get('tvshowid')) is not int:
            conflicts+=1
            continue
        matches.append({'item_id':row['tvshowid'],'name':str(row.get('title') or row.get('label') or '')[:512],
                        'paths':paths,'ids':known})
        if len(matches)>64:raise ValueError('Too many matching series')
    return matches,conflicts


def find(rpc, args, native_paths):
    if args.get('media_type') in ('songs','music_settings'):
        from music_library_query import find_songs, artist_information_folder, download_additional_info
        if args['media_type']=='music_settings':
            return {'artist_information_folder':artist_information_folder(rpc),
                    'download_additional_info':download_additional_info(rpc)}
        return find_songs(rpc,args,native_paths)
    if args.get('media_type') in ('musicvideo_sources','musicvideos'):
        from musicvideo_library_query import find_musicvideos
        return find_musicvideos(rpc,args,native_paths)
    if args.get('media_type')=='movies':
        from movie_library_query import find_movies
        return find_movies(rpc,args.get('ids_batch'),native_paths)
    ids=ids_of(args.get('ids'))
    if not ids:raise ValueError('Provider ID required')
    kind=args.get('media_type')
    if kind not in ('tvshows','episodes','episode_paths'):
        raise ValueError('Unsupported lookup')
    matches,conflicts=matching_shows(rpc,ids,native_paths)
    if kind=='tvshows':
        return {'matches':matches,'conflicts':conflicts}
    expected=args.get('path')
    eps=args.get('episodes')
    if (kind=='episodes' and (not isinstance(expected,str) or not expected)) or not isinstance(eps,list) or not 1<=len(eps)<=(256 if kind=='episode_paths' else 32):
        raise ValueError('Invalid episode verification')
    wanted=set()
    for ep in eps:
        if (not isinstance(ep,(list,tuple)) or len(ep)!=2 or
            any(type(n) is not int or n<0 for n in ep)):
            raise ValueError('Invalid episode numbers')
        wanted.add(tuple(ep))
    if kind=='episode_paths':
        # Read all episode rows for the identified show, so an existing
        # multi-episode file cannot accidentally be replaced by only one part.
        groups={}
        for show in matches:
            for row in rows(rpc,'VideoLibrary.GetEpisodes',
                            {'tvshowid':show['item_id'],'properties':['file','season','episode']},'episodes'):
                pair=(row.get('season'),row.get('episode'))
                if any(type(n) is not int or n<0 for n in pair):continue
                for path in native_paths(row.get('file')):
                    groups.setdefault(path,set()).add(pair)
        paths=[{'path':path,'episodes':[list(ep) for ep in sorted(numbers)]}
               for path,numbers in groups.items() if numbers & wanted]
        if len(paths)>512:raise ValueError('Too many matching episode files')
        return {'paths':paths,'conflicts':conflicts}
    found=set()
    for show in matches:
        for season in sorted({s for s,e in wanted}):
            for row in rows(rpc,'VideoLibrary.GetEpisodes',
                            {'tvshowid':show['item_id'],'season':season,
                             'properties':['file','season','episode']},'episodes'):
                pair=(row.get('season'),row.get('episode'))
                if pair in wanted and any(same_path(expected,p) for p in native_paths(row.get('file'))):
                    found.add(pair)
    return {'verified':found==wanted and not conflicts,
            'found':[list(x) for x in sorted(found)],'missing':[list(x) for x in sorted(wanted-found)],
            'conflicts':conflicts}
