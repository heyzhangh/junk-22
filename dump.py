import json,sys,os,plistlib,re
os.makedirs('out',exist_ok=True)
L=('en','zh_CN','zh-Hans','zh_Hans','fr','fr_CA','fr-CA')
pat=re.compile(r'always|when.?in.?use|while using|allow|始终|使用|允许|询问|从不|永不|toujours|lorsque|autoriser|jamais|demander|never|ask next|精确|precise',re.I)
for r in json.load(open(sys.argv[1]))['runtimes']:
    root=r.get('runtimeRoot')
    if not root or 'iOS' not in r['name']: continue
    o=open(f"out/{r['version']}.txt",'w')
    for d,_,fs in os.walk(root+'/System/Library'):
        for f in fs:
            p=os.path.join(d,f)
            if not f.endswith(('.strings','.loctable')) or not re.search(r'location|privacy',p,re.I): continue
            try: x=plistlib.load(open(p,'rb'))
            except Exception:
                try: x=plistlib.loads(os.popen(f'plutil -convert xml1 -o - "{p}"').read().encode())
                except Exception: continue
            if f.endswith('.strings'):
                l=os.path.basename(d).replace('.lproj','')
                if l not in L: continue
                x={l:x}
            for l in L:
                for k,v in (x.get(l) or {}).items():
                    if isinstance(v,str) and (pat.search(v) or pat.search(k)): o.write(f"{p[len(root):].split('/System/Library/')[1]}\t{l}\t{k}\t{v}\n")
    o.close()
