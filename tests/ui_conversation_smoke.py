from pathlib import Path
from playwright.sync_api import sync_playwright
import urllib.parse, json
base=Path(__file__).resolve().parents[1]/'frontend'
out=Path(__file__).resolve().parents[2]/'.localbuild/review9'
out.mkdir(exist_ok=True,parents=True)
def task(i,status='completed'):
 return dict(task_id=f't{i}',original_prompt=['整理本周项目周报','核对合同文件','生成图表','校对图片','输出验收文档'][i%5],status=status,updated_at='2026-12-20T14:32:00+08:00',step=1,steps=['核对数据','交付'],summary='已核对',version=3,deliverable='核对了 45 条记录，其中 3 条需要再确认。' if status=='completed' else '',envelope={},step_results=[],logs=[])
rows=[task(0),task(1,'running'),task(2,'waiting_approval'),task(3,'failed')]+[task(i) for i in range(4,13)]
hits=[]
turns=[]
def route(r):
 u=urllib.parse.urlparse(r.request.url)
 if u.hostname!='127.0.0.1':return r.abort()
 if u.path=='/':return r.fulfill(content_type='text/html; charset=utf-8',body=(base/'index.html').read_text(encoding='utf8').replace('__DSH_TOKEN__','preview-only'))
 if u.path.startswith('/static/'):
  f=(base/u.path[8:]).resolve()
  if f.is_relative_to(base) and f.is_file():return r.fulfill(path=f)
  return r.abort()
 if r.request.method!='GET':
  hits.append((r.request.method,u.path,u.query))
  if u.path=='/api/tasks/t0/turns':
   d=rows[0]
   turns.append(dict(prompt=d['original_prompt'],deliverable=d['deliverable'],turn_no=1))
   d.update(original_prompt=r.request.post_data_json['prompt'],deliverable='第二轮回答',version=6,envelope={'turn_no':2,'thread_title':turns[0]['prompt']})
   return r.fulfill(json={'task_id':'t0','version':4,'status':'queued'})
  return r.fulfill(json={'ok':True,'name':'任务.md'})
 d={'/api/system/info':{'version':'preview'},'/api/settings':{'view_mode':'pipeline','ui_theme':'comic'},'/api/mobile/changes':{'changes':0,'admin':0,'online':False,'revision':'r1'},'/api/mobile':{'devices':{}},'/api/tasks':{'tasks':rows},'/api/workflows/default':{'revision':'r1','slots':[dict(slot_id='s1',role_name='核对数据',step_order=1,bots=[])]},'/api/agents':{'agents':[]},'/api/tasks/t0/turns':{'turns':turns}}
 d.update({'/api/tasks/'+t['task_id']:t for t in rows})
 r.fulfill(json=d.get(u.path,{}))
with sync_playwright() as p:
 b=p.chromium.launch(executable_path=str(next(Path.home().glob('AppData/Local/ms-playwright/chromium-*/chrome-win*/chrome.exe'))))
 page=b.new_page(viewport={'width':1280,'height':800})
 page.route('**/*',route)
 errors=[]
 page.on('pageerror',lambda e:errors.append(str(e)))
 page.set_default_timeout(2500)
 page.goto('http://127.0.0.1:19478/')
 page.wait_for_timeout(500)
 loc=page.locator
 def snap(name):
  page.screenshot(path=out/(name+'.png'))
  print(name,errors,loc('#taskComposer').bounding_box(),loc('#plPromptInput').bounding_box(),flush=True)
 snap('start')
 assert loc('#taskComposer').count()==1
 origin=loc('#taskComposer').bounding_box()
 def fixed():
  now=loc('#taskComposer').bounding_box()
  assert all(abs(now[k]-origin[k])<=1 for k in ('x','y','width','height')),(origin,now)
  assert loc('#plPromptInput').is_visible() and loc('#plDispatchBtn').is_visible()
  assert loc('#taskComposer').evaluate('el=>getComputedStyle(el).position')=='fixed'
  assert abs(now['height']+now['y']-800)<=16
  assert loc('#taskComposer').evaluate('el=>el.scrollWidth<=el.clientWidth')
 fixed()
 def select(i):
  loc(f'#plHistoryList [data-history-id="t{i}"] .rail-head').click()
  page.wait_for_timeout(230)
 select(0)
 snap('detail');fixed()
 loc('#plPromptInput').fill('继续核对')
 select(1)
 snap('run');fixed()
 assert loc('#plPromptInput').input_value()==''
 select(0)
 assert loc('#plPromptInput').input_value()=='继续核对'
 line=loc('#deskThreadTimeline .file-line')
 line.locator('.file-link').click(button='right')
 assert line.get_by_text('复制成果').is_visible()
 page.keyboard.press('Escape')
 line.locator('.file-link').click()
 loc('#plPromptInput').press('Enter')
 page.wait_for_timeout(1200)
 snap('more');fixed()
 print(hits,flush=True)
 assert ('POST','/api/tasks/t0/turns','') in hits and not any('/run' in h[1] for h in hits)
 assert ('POST','/api/tasks/t0/open-deliverable','turn=1') in hits
 assert loc('#previousTurns .file-link').count()==1
 for width in [1050,720,390]:
  page.set_viewport_size({'width':width,'height':800})
  page.wait_for_timeout(250)
  snap('w'+str(width))
  assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
 page.set_viewport_size({'width':1280,'height':800})
 page.wait_for_timeout(200)
 page.evaluate('window.scrollTo(0,document.documentElement.scrollHeight)')
 fixed()
 page.locator('#newTask').click()
 fixed()
 assert loc('#previousTurns').inner_text()==''
 assert not errors
 b.close()
