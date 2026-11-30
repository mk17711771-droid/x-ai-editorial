# 効果測定（主役・時間帯・形式などの24時間後の表示の中央値）。点検の分析で使う: python3 scripts/effect_measure.py
import json,re,statistics as st,collections
m=json.load(open('data/metrics.json'))
top=[l.strip().upper() for l in open('config/top_names.txt') if l.strip() and not l.startswith('#')]
big=[l.strip().upper() for l in open('config/big_names.txt') if l.strip() and not l.startswith('#')]
rows=[]
for l in open('data/posts.jsonl'):
    p=json.loads(l)
    if p.get('deleted'): continue
    h=(m.get(p['tweet_id'],{}) or {}).get('24h')
    if not h: continue
    t=p['text']; f=t.split('\n')[0]; F=f.upper()
    sk=str(p.get('slot_key',''))
    tk=str(p.get('topic_key',''))
    subj='top' if any(re.search(rf'(?<![A-Z]){re.escape(x)}(?![A-Z])',F) for x in top) or re.search('ナスダック|S&P|SP500',f) else ('big' if any(re.search(rf'(?<![A-Z]){re.escape(x)}(?![A-Z])',F) for x in big) else 'other')
    rows.append(dict(imp=h['impressions'],likes=h['likes'],pc=h['profile_clicks'],hour=int(p['posted_at_jst'][11:13]),
      fmt=p.get('format','short'),kind='news' if '-news' in sk else 'note' if 'note' in sk else 'regular',
      subj=subj, funding='資金調達率' in f, oi='建玉' in f, q=f.rstrip().endswith(('か','？','?','のか')), label=f.startswith('【'),
      num=bool(re.search(r'\d',f)), img=p.get('has_image'), neg=bool(re.search(r'-\d',f)),
      trader='上位トレーダー' in t or tk.startswith('traders'), dow=p['posted_at_jst'][:10]))
def show(name,key):
    g=collections.defaultdict(list)
    for r in rows: g[key(r)].append(r['imp'])
    print(name, {k:(len(v),int(st.median(v))) for k,v in sorted(g.items(),key=lambda x:str(x[0]))})
print('n',len(rows))
show('kind',lambda r:r['kind'])
show('subject',lambda r:r['subj'])
show('format',lambda r:r['fmt'])
show('hour',lambda r:r['hour'])
show('funding first',lambda r:r['funding'])
show('oi first',lambda r:r['oi'])
show('question',lambda r:r['q'])
show('label【】',lambda r:r['label'])
show('number in 1st',lambda r:r['num'])
show('negative number 1st',lambda r:r['neg'])
show('image',lambda r:r['img'])
show('trader',lambda r:r['trader'])
show('subj x fmt',lambda r:(r['subj'],r['fmt']))
import datetime
show('weekend',lambda r:datetime.date.fromisoformat(r['dow']).weekday()>=5)
