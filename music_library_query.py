"""Read-only exact-path lookup of Kodi songs."""
from library_paths import same_path, split_native

def find_songs(rpc,args,native_paths):
    from library_query import rows
    paths=args.get('paths')
    if not isinstance(paths,list) or not 1<=len(paths)<=128 or any(not isinstance(p,str) or len(p)>4096 for p in paths):
        raise ValueError('Invalid audio paths')
    for p in paths:split_native(p)
    found=set()
    for row in rows(rpc,'AudioLibrary.GetSongs',{'properties':['file']},'songs'):
        for file in native_paths(row.get('file')):
            found.update(p for p in paths if p not in found and same_path(p,file))
        if len(found)==len(set(paths)):break
    return {'paths':[p for p in dict.fromkeys(paths) if p in found]}

def artist_information_folder(rpc):
    """Report only whether Kodi has configured an artist information folder.
    Do not send credentials, directory names, or access the folder itself.
    Unknown settings are distinct from an explicitly empty folder."""
    try:
        result=rpc('Settings.GetSettingValue',{'setting':'musiclibrary.artistsfolder'})
        value=result.get('value')
        return bool(value.strip()) if isinstance(value,str) else None
    except Exception:
        return None

def download_additional_info(rpc):
    """Read the Kodi preference, never change it or infer a missing value."""
    try:
        value=rpc('Settings.GetSettingValue',{'setting':'musiclibrary.downloadinfo'}).get('value')
        return value if type(value) is bool else None
    except Exception:
        return None
