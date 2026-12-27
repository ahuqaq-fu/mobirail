from pathlib import Path
from playwright.sync_api import sync_playwright
import os,urllib.parse
base=Path(__file__).resolve().parents[1]/"frontend"
capture=Path(os.environ['TEMP'])/'mobi-tools'
def task(i,status="failed"):
 return dict(task_id=f"t{i}",original_prompt="整理本周项目周报" if i==0 else "汇总客户反馈 "+str(i),status=status,updated_at="2026-12-20T14:32:00+08:00",step=3,steps=["需求拆解","内容撰写","内容审核","最终交付"],summary="执行器响应超时",version=1)
rows=[task(0),task(1),task(2,"running"),task(3,"stopped")]+[task(i) for i in range(4,16)]
def route(r):
 u=urllib.parse.urlparse(r.request.url)
 if u.hostname!="127.0.0.1":return r.abort()
 if u.path=="/":return r.fulfill(content_type="text/html; charset=utf-8",body=(base/"index.html").read_text(encoding="utf8").replace("__DSH_TOKEN__","preview-only"))
 if u.path.startswith("/static/"):return r.fulfill(path=base/Path(u.path).name)
 if r.request.method!="GET":raise RuntimeError(u.path)
 d={"/api/system/info":{"version":"1.0.3-mobile.4"},"/api/settings":{"view_mode":"pipeline","ui_theme":"comic"},"/api/mobile/changes":{"changes":0,"admin":0,"online":True,"revision":"r1"},"/api/mobile":{"devices":{"test-device":2},"state":"已联网"},"/api/tasks":{"tasks":rows},"/api/tasks/t0":rows[0],"/api/workflows/default":{"revision":"r1","slots":[dict(slot_id="s1",role_name="并行验收",step_order=1,bots=[dict(duty="校验数据",agent_id=None),dict(duty="复核文字",agent_id=None)])]},"/api/agents":{"agents":[]}}
 r.fulfill(json=d.get(u.path,{}))
with sync_playwright() as p:
 b=p.chromium.launch(channel="chrome",headless=True)
 page=b.new_page(viewport={"width":1200,"height":800})
 page.route("**/*",route)
 errors=[]
 page.on("pageerror",lambda e:errors.append(str(e)))
 page.set_default_timeout(5500)
 page.clock.install()
 page.goto("http://127.0.0.1:19478/")
 page.wait_for_timeout(400)
 print('initial',errors,page.locator('#toastContainer').inner_text())
 page.locator('#statusFilters button').nth(2).click()
 card=page.locator('[data-history-id="t0"]')
 card.locator('.rail-head').click()
 page.screenshot(path=capture/'ui-tasks.png')
 page.locator('#plHistorySearch').fill('汇总')
 page.locator('#plHistorySearch').fill('')
 assert card.locator('.rail-content').is_visible()
 page.locator('#plHistoryList').evaluate("el=>el.scrollTop=40")
 page.evaluate("window.card=document.querySelector('[data-history-id=t0]')")
 for i in range(1,4):
  rows[0].update(summary='更新 '+str(i),version=i+1)
  rows[1],rows[5]=rows[5],rows[1]
  page.clock.fast_forward(4100)
  page.wait_for_function("n=>window.card.querySelector('.rail-result').textContent==='更新 '+n",arg=i)
  assert page.evaluate("document.querySelector('[data-history-id=t0]')===window.card")
  assert card.locator('.rail-content').is_visible()
  assert page.locator('#statusFilters button').nth(2).get_attribute("aria-pressed")=="true"
  assert page.locator('#plHistoryList').evaluate("el=>el.scrollTop")==40
  assert page.locator('[data-status=stopped],[data-status=running]').count()==0
  print('refresh',i,'PASS')
 page.locator('[data-hist-act=view]').first.click()
 page.locator('#backToList').click()
 assert card.locator('.rail-content').is_visible()
 page.locator('#newTask').click()
 assert page.locator('#plPromptInput').is_visible()
 page.locator('#backToList').click()
 for tab in ('workflow','agents','settings'):
  page.locator('#railNav [data-page='+tab+']').click()
  page.wait_for_timeout(200)
  if tab=="workflow":
   frame=page.locator("#slotsContainer .team-frame.parallel")
   assert frame.count()==1 and frame.locator(".member-row").count()==3
   assert frame.locator("[data-bot] input").first.is_visible()
   for width in (800,1100,1440):
    page.set_viewport_size({"width":width,"height":800})
    assert frame.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    assert frame.locator(".member-row").evaluate_all("(rows)=>rows.every(el=>el.scrollWidth<=el.clientWidth+1)")
   page.set_viewport_size({"width":1200,"height":800})
   frame.locator("[data-add-bot]").click()
   assert frame.locator(".member-row").count()==4
   member=frame.locator("[data-bot]").last
   assert member.locator("[data-auto-tip]").is_visible() and not member.locator("input").is_visible()
   member.locator("[data-mode]").select_option("custom")
   member.locator("input").fill("核对来源")
   member.locator("[data-mode]").select_option("auto")
   member.locator("[data-mode]").select_option("custom")
   assert member.locator("input").input_value()=="核对来源"
   frame.locator("[data-delete-bot]").last.click()
   assert frame.locator(".member-row").count()==3
  page.screenshot(path=capture/('ui-'+tab+'.png'))
 assert page.locator('#phoneHelp').is_visible()
 page.locator('[data-tab=displayPanel]').click()
 assert page.locator('#checkUpdateBtn').is_visible()
 page.locator('#railNav [data-page=tasks]').click()
 assert card.locator('.rail-content').is_visible()
 page.locator('#newTask').click()
 assert page.locator('#taskFiles').is_visible()
 page.evaluate("paths=>window.addTaskFiles(paths)",["C:/a.txt","C:/b.pdf","C:/a.txt"])
 assert page.locator('#fileRows>div').count()==2
 page.locator('#fileRows button').first.click()
 assert page.locator('#fileRows>div span').inner_text()=="b.pdf"
 assert "C:/" not in page.locator('#fileRows').inner_html()
 page.set_viewport_size({"width":800,"height":720})
 page.evaluate("""() => {
   const clipboardData=new DataTransfer();
   clipboardData.setData('text/plain','D:/other/b.pdf');
   document.querySelector('#plExtraInput').dispatchEvent(new ClipboardEvent('paste',{clipboardData,cancelable:true}));
 }""")
 assert page.locator('#plExtraInput').input_value()==""
 assert page.locator('#fileRows>div span').all_inner_texts()==["b.pdf","b.pdf"]
 assert "D:/" not in page.locator("#fileRows").inner_html()
 page.evaluate("""() => {
   const files=document.querySelectorAll('#fileRows>div');
   const dataTransfer=new DataTransfer();
   files[1].dispatchEvent(new DragEvent('dragstart',{dataTransfer}));
   files[0].dispatchEvent(new DragEvent('drop',{dataTransfer,clientY:0}));
   files[1].dispatchEvent(new DragEvent('dragend',{dataTransfer}));
 }""")
 page.locator('#plPromptInput').fill("test")
 page.route("**/api/tasks/run",lambda r:r.fulfill(status=400,json={"detail":"test"}))
 with page.expect_request("**/api/tasks/run") as sent:
  page.locator("#plDispatchBtn").click()
 assert sent.value.post_data_json["attachments"]==["D:/other/b.pdf","C:/b.pdf"]
 assert not errors,errors
 print("PASS navigation, status, scroll, expansion, ID reuse")
 b.close()

