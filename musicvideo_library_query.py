"""Read-only music-video source discovery and exact-path verification."""
from library_paths import relative_parts, same_path, split_native

def find_musicvideos(rpc,args,native_paths):
    from library_query import rows
    paths=args.get('paths')
    if not isinstance(paths,list) or not 1<=len(paths)<=512 or any(not isinstance(p,str) or len(p)>4096 for p in paths):
        raise ValueError('Invalid music video paths')
    for p in paths:split_native(p)
    found=set()
    roots=args['media_type']=='musicvideo_sources'
    for row in rows(rpc,'VideoLibrary.GetMusicVideos',{'properties':['file']},'musicvideos'):
        for file in native_paths(row.get('file')):
            if roots:
                candidates=[]
                for p in paths:
                    try:
                        rel=relative_parts(p,file)
                        if rel:candidates.append((len(rel),p))
                    except ValueError:continue
                if candidates:
                    depth=min(n for n,p in candidates)
                    found.update(p for n,p in candidates if n==depth)
            else:
                found.update(p for p in paths if p not in found and same_path(p,file))
        if len(found)==len(set(paths)):break
    return {'paths':[p for p in dict.fromkeys(paths) if p in found]}
