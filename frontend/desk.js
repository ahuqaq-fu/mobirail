function createDesk({$,state,live,apiFetch,showToast,showEditor,renderHistoryPanels,renderSimpleMarkdown,CM,openHistoryTask}){
  const body=document.body, nav=$("railNav"), project=$("project"), key="mobirail.desk.v1";
  const TL=window.DESK_TIMELINE||{};
  const narrow=()=>innerWidth<960;
  let lastDrawerTrigger=null;

  const closeSide=()=>{
    body.classList.remove("sideOpen");
    if(lastDrawerTrigger && !body.classList.contains("inspectOpen")){
      try{lastDrawerTrigger.focus();}catch{}
      lastDrawerTrigger=null;
    }
  };
  const hide=()=>{
    body.classList.remove("inspectOpen");
    if(lastDrawerTrigger && !body.classList.contains("sideOpen")){
      try{lastDrawerTrigger.focus();}catch{}
      lastDrawerTrigger=null;
    }
  };
  const tasks=()=>nav.querySelector('[data-page="tasks"]').click();

  // ---------------- 极简两栏骨架组装（左栏只留新建与任务列表，底部统一放工作流/执行器/设置） ----------------
  const sideTop=document.createElement("div");
  sideTop.className="side-top-bar";
  const sideToggle=document.createElement("button");
  sideToggle.type="button";sideToggle.className="side-icon-btn";sideToggle.title="收起侧栏";sideToggle.setAttribute("aria-label","收起侧栏");
  sideToggle.innerHTML='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/></svg>';
  sideToggle.onclick=()=>$("menuDesk").click();

  const searchToggle=document.createElement("button");
  searchToggle.type="button";searchToggle.id="deskSearchToggle";searchToggle.className="side-icon-btn";searchToggle.title="搜索与筛选 (Ctrl+K)";searchToggle.setAttribute("aria-label","搜索与筛选");
  searchToggle.innerHTML='<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>';

  $("deskBrand").append(document.querySelector(".topbar-brand"));
  sideTop.append($("deskBrand"),sideToggle,searchToggle,$("plRefreshHistoryBtn"));
  $("deskSide").prepend(sideTop);

  const wfBtn=nav.querySelector('[data-page="workflow"]');
  const agBtn=nav.querySelector('[data-page="agents"]');
  const stBtn=nav.querySelector('[data-page="settings"]');
  const tkBtn=nav.querySelector('[data-page="tasks"]');
  if(tkBtn)tkBtn.classList.add("sr-nav-btn");

  // 搜索、状态筛选与本机分组统一收进放大镜折叠抽屉（默认收起，不占左栏空间）
  const filterDrawer=document.createElement("div");
  filterDrawer.id="deskFilterDrawer";
  filterDrawer.className="side-filter-drawer";
  const railTools=document.querySelector("#deskSide .rail-tools");
  const projectsBox=document.querySelector("#deskSide .projects");
  filterDrawer.append(railTools,$("statusFilters"),$("needActionBtn"),projectsBox);

  const railTitle=$("deskSide").querySelector(".rail-title");
  railTitle.after(filterDrawer);

  // 底部统一放：工作流 / 执行器 / 设置 + 连接状态小点
  const footBar=document.createElement("div");
  footBar.className="foot-nav-row";
  const switcher=document.createElement("nav");
  switcher.id="modelNav";
  switcher.setAttribute("aria-label","模型工作流安排");
  wfBtn.textContent="岗位分工";
  agBtn.textContent="接入管理";
  const usageBtn=document.createElement("button");
  usageBtn.type="button";usageBtn.textContent="用量明细";
  usageBtn.onclick=()=>$("headerStats").click();
  switcher.append(wfBtn,agBtn,usageBtn);
  $("developerView").prepend(switcher);
  const modeBar=document.createElement("nav");
  modeBar.id="modeBar";
  modeBar.innerHTML='<button id="taskMode" type="button">任务进度</button><button type="button" id="modelMode">模型工作流安排</button>';
  $("deskTitle").before(modeBar);
  $("taskMode").onclick=()=>tkBtn.click();
  $("modelMode").onclick=()=>wfBtn.click();
  let archiveOnly=false;
  const manage=document.createElement("button");
  manage.type="button";manage.textContent="已归档";manage.id="archiveSwitch";
  manage.setAttribute("aria-pressed","false");
  manage.onclick=()=>{
    archiveOnly=!archiveOnly;
    manage.setAttribute("aria-pressed",String(archiveOnly));
    manage.textContent=archiveOnly?"返回最近":"已归档";
    renderHistoryPanels();
  };
  footBar.append(manage);
  if(stBtn)footBar.append(stBtn);
  const footDot=document.createElement("span");
  footDot.id="deskFootDot";footDot.className="foot-health-dot";footDot.title="本机已连接";
  footBar.append(footDot);
  $("deskFoot").append(footBar,nav,document.querySelector(".topbar-actions"),$("headerStats"));

  $("flow").append(document.querySelector(".pod-progress"));
  $("deskBar").append($("devOpenTaskBtn"));
  $("inspect").textContent="运行任务";

  searchToggle.onclick=()=>{
    const open=filterDrawer.classList.toggle("open");
    searchToggle.classList.toggle("active",open);
    if(open)$("plHistorySearch").focus();
  };

  $("plHistorySearch").placeholder="搜索任务…";
  $("plHistoryList").setAttribute("aria-label","任务记录");
  $("plPromptInput").placeholder="随时输入任务，或拖入参考文件…";
  $("plExtraInput").placeholder="补充要求（可选）";
  $("newTask").title="新建任务 (Ctrl + N)";

  function extra(open){
    $("plExtraInput").hidden=!open;
    $("extraToggle").setAttribute("aria-expanded",String(open));
  }
  $("extraToggle").onclick=()=>{
    extra($("plExtraInput").hidden);
    if(!$("plExtraInput").hidden)$("plExtraInput").focus();
  };
  function autoResizePrompt(){
    const el=$("plPromptInput");
    el.style.height="auto";
    const maxH=Math.min(Math.round(innerHeight*0.32),196);
    el.style.height=Math.min(el.scrollHeight,maxH)+"px";
  }
  $("plPromptInput").addEventListener("input",autoResizePrompt);

  // ---------------- 本机存储（默认纯净浅色白底，支持深色切换） ----------------
  let data={version:1,groups:[],items:{},collapsed:{},prefs:{colorScheme:"light",fontSize:"15",fontFamily:"yahei",customFont:"",density:"normal",autoInspect:false}};
  let volatile=false, current="", logs=[], cursor=0, busy=false, needActionOnly=false;
  let taskScroll=0,historyScroll=0;
  function rememberTaskView(){
    if(body.dataset.page==="settings")return;
    taskScroll=window.scrollY;
    historyScroll=$("plHistoryList").scrollTop;
  }
  let recordsAutoFollow=true, recordsUnread=0, lastRenderedTimelineSig="";

  try{
    const parsed=JSON.parse(localStorage.getItem(key));
    if(parsed && Array.isArray(parsed.groups) && parsed.items){
      data=Object.assign(data,parsed);
      data.collapsed=parsed.collapsed||{};
      data.prefs=Object.assign({colorScheme:"light",fontSize:"15",fontFamily:"yahei",customFont:"",density:"normal",autoInspect:false},parsed.prefs||{});
      if(data.prefs.colorScheme==="warm")data.prefs.colorScheme="light";
    }
  }catch{volatile=true;}

  const FONT_PRESETS={
    yahei:'"Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", sans-serif',
    simhei:'"SimHei", "Microsoft YaHei UI", sans-serif',
    songti:'"SimSun", "Noto Serif SC", serif',
    kaiti:'"KaiTi", "STKaiti", serif',
    mono:'"Cascadia Code", "Consolas", "Microsoft YaHei UI", monospace',
  };

  function applyPrefs(){
    const p=data.prefs||{};
    document.documentElement.dataset.colorScheme=p.colorScheme==="dark"?"dark":"light";
    const sizeNum=Math.min(22,Math.max(12,Number(p.fontSize)||15));
    document.documentElement.style.setProperty("--body-size",sizeNum+"px");
    const custom=(p.customFont||"").trim();
    const stack=p.fontFamily==="custom"&&custom
      ? `"${custom.replace(/"/g,"")}", "Microsoft YaHei UI", sans-serif`
      : (FONT_PRESETS[p.fontFamily]||FONT_PRESETS.yahei);
    document.documentElement.style.setProperty("--font-sans",stack);
    document.documentElement.dataset.density=p.density==="compact"?"compact":"normal";
  }
  applyPrefs();

  // 工作区与权限模式（对齐 Antigravity 底部简洁胶囊：工作区 + 只读/读写）
  state.workspaceDir=data.prefs?.workspaceDir||"";
  state.permissionMode=data.prefs?.permissionMode==="workspace_write"?"workspace_write":"readonly";

  function syncWorkspaceUi(){
    const wsBtn=$("workspacePickBtn"), pmBtn=$("permToggleBtn");
    if(wsBtn){
      const folderName=state.workspaceDir?state.workspaceDir.split(/[\\/]/).filter(Boolean).pop():"";
      wsBtn.textContent=folderName?`📁 ${folderName}`:"📁 工作区";
      wsBtn.classList.toggle("is-active",Boolean(state.workspaceDir));
      wsBtn.title=state.workspaceDir?`当前工作区：${state.workspaceDir}（左键更换，右键清除）`:"选择工作区文件夹";
    }
    if(pmBtn){
      const writable=state.permissionMode==="workspace_write";
      pmBtn.textContent=writable?"🔓 读写":"🛡 只读";
      pmBtn.classList.toggle("is-write",writable);
      pmBtn.title=writable?"已开启读写权限（点击切回只读）":"当前为只读模式（点击切换为读写）";
    }
  }

  async function pickWorkspaceFolder(){
    try{
      const res=await apiFetch("/api/system/pick-folder",{method:"POST"});
      if(res && res.selected && res.file_path){
        state.workspaceDir=res.file_path;
        data.prefs.workspaceDir=res.file_path;
        save();
        syncWorkspaceUi();
        return true;
      }
    }catch(err){
      showToast(err.message||"选择文件夹失败","error");
    }
    return false;
  }

  if($("workspacePickBtn")){
    $("workspacePickBtn").onclick=()=>pickWorkspaceFolder();
    $("workspacePickBtn").oncontextmenu=(e)=>{
      e.preventDefault();
      if(!state.workspaceDir)return;
      state.workspaceDir="";
      state.permissionMode="readonly";
      data.prefs.workspaceDir="";
      data.prefs.permissionMode="readonly";
      save();syncWorkspaceUi();
      showToast("已清除工作区并切回只读","info",2000);
    };
  }
  if($("permToggleBtn")){
    $("permToggleBtn").onclick=()=>{
      state.permissionMode=state.permissionMode==="workspace_write"?"readonly":"workspace_write";
      data.prefs.permissionMode=state.permissionMode;
      save();
      syncWorkspaceUi();
      showToast(state.permissionMode==="workspace_write"?"已切换为「读写」模式":"已切换为「只读」模式","info",1800);
    };
  }
  syncWorkspaceUi();

  function save(){
    try{
      localStorage.setItem(key,JSON.stringify({
        version:1,
        groups:data.groups,
        items:data.items,
        collapsed:data.collapsed,
        prefs:data.prefs,
      }));
      const saveBadge=$("settingsSaveState");
      if(saveBadge)saveBadge.textContent="已保存";
    }catch{
      volatile=true;
      showToast("本机存储不可用，分组与界面偏好仅本次会话有效","error");
    }
  }

  const meta=id=>data.items[id]||{};
  const group=()=>data.groups.find(g=>g.id===project.value);

  // ---------------- 本机项目分组 ----------------
  function options(){
    const selected=project.value;
    project.replaceChildren(new Option("全部任务",""),new Option("未分组","none"));
    for(const g of data.groups)project.add(new Option(g.name,g.id));
    project.value=[...project.options].some(o=>o.value===selected)?selected:"";
    const hasGroup=Boolean(group());
    $("renameGroup").disabled=!hasGroup;
    if($("deleteGroup"))$("deleteGroup").hidden=!hasGroup;
    renderProjectTree();
  }

  function renderProjectTree(){
    const tree=$("projectTree");
    if(!tree)return;
    const allTasks=state.historyTasks||[];
    const counts=new Map();
    const latestTs=new Map();
    let ungroupedCount=0;
    for(const t of allTasks){
      const gid=meta(t.task_id).group||"none";
      const ts=Date.parse(t.updated_at||t.created_at||"")||0;
      if(gid==="none" || !data.groups.some(g=>g.id===gid))ungroupedCount++;
      else{counts.set(gid,(counts.get(gid)||0)+1);latestTs.set(gid,Math.max(latestTs.get(gid)||0,ts));}
    }
    const sortedGroups=[...data.groups].sort((a,b)=>(latestTs.get(b.id)||0)-(latestTs.get(a.id)||0));
    const frag=document.createDocumentFragment();
    const makeRow=(val,label,count)=>{
      const btn=document.createElement("button");
      btn.type="button";
      btn.className="project-tree-item"+(project.value===val?" active":"");
      btn.setAttribute("role","treeitem");
      btn.setAttribute("aria-selected",String(project.value===val));
      const nameSpan=document.createElement("span");nameSpan.className="tree-name";nameSpan.textContent=label;
      const cntSpan=document.createElement("span");cntSpan.className="tree-count";cntSpan.textContent=String(count);
      btn.append(nameSpan,cntSpan);
      btn.onclick=()=>{if(project.value!==val){project.value=val;project.onchange();}};
      return btn;
    };
    frag.append(makeRow("","全部任务",allTasks.length));
    for(const g of sortedGroups)frag.append(makeRow(g.id,g.name,counts.get(g.id)||0));
    if(data.groups.length)frag.append(makeRow("none","未分组",ungroupedCount));
    tree.replaceChildren(frag);
  }

  // ---------------- 草稿内存隔离 ----------------
  const drafts=new Map();
  let draftKey="";
  function saveCurrentDraft(){
    const p=$("plPromptInput"),x=$("plExtraInput"),f=$("fileRows");
    drafts.set(draftKey,[p.value,x.value,[...f.children]]);
  }
  function switchDraft(nextKey){
    const target=nextKey!==undefined?nextKey:project.value;
    if(draftKey===target)return;
    saveCurrentDraft();
    draftKey=target;
    const [promptVal,extraVal,files]=drafts.get(draftKey)||["","",[]];
    $("plPromptInput").value=promptVal;
    $("plExtraInput").value=extraVal;
    $("fileRows").replaceChildren(...files);
    extra(Boolean(extraVal));
    autoResizePrompt();
  }

  project.onchange=()=>{
    if(state.sending){project.value=draftKey;return;}
    needActionOnly=false;syncNeedActionUi();
    switchDraft(project.value);
    const hasGroup=Boolean(group());
    $("renameGroup").disabled=!hasGroup;
    if($("deleteGroup"))$("deleteGroup").hidden=!hasGroup;
    renderProjectTree();renderHistoryPanels();tasks();showEditor();hide();
  };

  function editGroup(g){
    if(state.sending)return;
    const name=prompt(g?"重命名本机项目":"新建本机项目（仅保存在当前电脑）",g?.name||"")?.trim().slice(0,48);
    if(!name)return;
    if(data.groups.some(x=>x!==g&&x.name===name))return showToast("该项目名称已使用","error");
    if(g)g.name=name;
    else{g={name,id:(crypto.randomUUID?crypto.randomUUID():"grp_"+Date.now())};data.groups.unshift(g);}
    save();options();project.value=g.id;project.onchange();
    renderSettingsProjectsList();
  }
  function removeGroup(g){
    if(!g || state.sending)return;
    const count=(state.historyTasks||[]).filter(t=>meta(t.task_id).group===g.id).length;
    if(!confirm(`删除本机项目「${g.name}」？\n\n分组内 ${count} 条真实任务不会被删除，将自动回到「未分组」。`))return;
    data.groups=data.groups.filter(x=>x.id!==g.id);
    for(const id of Object.keys(data.items)){
      if(data.items[id]?.group===g.id)data.items[id].group="none";
    }
    delete data.collapsed[g.id];
    save();project.value="";options();renderHistoryPanels();renderSettingsProjectsList();
    showToast(`已移除分组「${g.name}」`,"info");
  }

  $("addGroup").onclick=()=>editGroup();
  $("renameGroup").onclick=()=>editGroup(group());
  if($("deleteGroup"))$("deleteGroup").onclick=()=>removeGroup(group());

  function syncNeedActionUi(){
    const btn=$("needActionBtn");
    if(!btn)return;
    btn.setAttribute("aria-pressed",String(needActionOnly));
    btn.classList.toggle("active",needActionOnly);
  }
  if($("needActionBtn")){
    $("needActionBtn").onclick=()=>{
      needActionOnly=!needActionOnly;
      syncNeedActionUi();
      tasks();
      renderHistoryPanels();
    };
  }

  $("organize").onclick=()=>{
    const m=meta(current),d=$("sortTask");
    d.dataset.id=current;d.returnValue="";
    $("alias").value=m.alias||"";$("pin").checked=!!m.pin;
    $("destination").replaceChildren(...[...project.options].slice(1).map(o=>o.cloneNode(true)));
    $("destination").value=m.group&&data.groups.some(g=>g.id===m.group)?m.group:"none";
    d.showModal();
  };
  $("sortTask").onclose=function(){
    if(this.returnValue!=="save")return;
    data.items[this.dataset.id]={...meta(this.dataset.id),alias:$("alias").value.trim(),pin:$("pin").checked,group:$("destination").value};
    save();renderProjectTree();renderHistoryPanels();refresh();
  };
  $("deskTitle").ondblclick=()=>{
    if(current && (body.dataset.page||"tasks")==="tasks")$("organize").click();
  };

  // 左右栏抽屉切换
  $("menuDesk").onclick=()=>{
    if(narrow()){
      hide();
      const willOpen=!body.classList.contains("sideOpen");
      lastDrawerTrigger=willOpen?$("menuDesk"):null;
      body.classList.toggle("sideOpen",willOpen);
    }else{
      body.classList.toggle("compactDesk");
    }
  };
  $("veil").onclick=()=>{hide();closeSide();};
  $("inspect").onclick=()=>{
    closeSide();
    const willOpen=!body.classList.contains("inspectOpen");
    lastDrawerTrigger=willOpen?$("inspect"):null;
    body.classList.toggle("inspectOpen",willOpen);
    if(willOpen){selectedExtId="";document.querySelector('#inspector [data-pane="monitor"]').click();}
  };
  $("hideInfo").onclick=hide;

  for(const b of document.querySelectorAll("#inspector [data-pane]"))b.onclick=()=>{
    for(const x of document.querySelectorAll("#inspector [data-pane]")){
      x.setAttribute("aria-selected",String(x===b));
      $(x.dataset.pane).hidden=x!==b;
    }
    if(b.dataset.pane==="monitor"){renderMonitorPane();refreshExternalSessions();}
    if(b.dataset.pane==="records" && recordsAutoFollow)scrollRecordsToBottom();
  };
  document.querySelector("#inspector [data-pane]")?.click();

  // ---------------- 右侧「多任务监视」面板（可点击进入外部会话实时步骤时间线 + 老会话折叠） ----------------
  let extSessions=[], extBusy=false, selectedExtId="", extDetail=null, extDetailBusy=false;
  async function refreshExternalSessions(){
    if(extBusy || document.hidden)return;
    extBusy=true;
    try{
      const res=await apiFetch("/api/system/external-sessions?limit=12");
      extSessions=Array.isArray(res?.sessions)?res.sessions:[];
      if(body.classList.contains("inspectOpen") && !selectedExtId)renderMonitorPane();
    }catch{}
    finally{extBusy=false;}
  }
  async function refreshExternalDetail(){
    if(!selectedExtId || extDetailBusy || document.hidden)return;
    const id=selectedExtId;
    extDetailBusy=true;
    try{
      const res=await apiFetch("/api/system/external-sessions/"+encodeURIComponent(id)+"?limit=25");
      if(selectedExtId!==id)return;
      extDetail=res;
      if(body.classList.contains("inspectOpen"))renderMonitorPane();
    }catch{}
    finally{extDetailBusy=false;}
  }
  setInterval(()=>{
    if(!body.classList.contains("inspectOpen"))return;
    if(selectedExtId)refreshExternalDetail();
    else refreshExternalSessions();
  },2500);

  function formatAge(sec){
    if(sec<15)return "刚刚";
    if(sec<60)return sec+"秒前";
    if(sec<3600)return Math.floor(sec/60)+"分钟前";
    return Math.floor(sec/3600)+"小时前";
  }

  function renderMonitorPane(){
    const pane=$("monitor");
    if(!pane)return;

    // 外部会话详情实时时间线视图
    if(selectedExtId){
      const s=extDetail?.session || extSessions.find(x=>x.session_id===selectedExtId);
      const evts=extDetail?.events || [];
      const tone=s?.status==="running"?"run":"ok";
      const evHtml=evts.length?evts.map(e=>{
        const t=e.time?(TL.formatTimeShort?TL.formatTimeShort(e.time):""):"";
        return `<div class="ext-ev ext-ev-${esc(e.kind||"status")}">
          <div class="ext-ev-head"><strong>${esc(e.label||e.kind)}</strong>${t?`<time>${esc(t)}</time>`:""}</div>
          <div class="ext-ev-body">${esc(e.summary||"")}</div>
        </div>`;
      }).join(""):'<div class="scan-empty">正在读取实时步骤…</div>';

      pane.innerHTML=`<div class="ext-detail-wrap">
        <div class="ext-detail-bar">
          <button type="button" class="btn-neo btn-neo-soft btn-xs" id="extBackBtn">← 返回</button>
          <span class="mon-client-tag">${esc(s?.client||"外部")}</span>
          <span class="mon-dot tone-${tone}" style="margin:0"></span>
          <small>${s?.status==="running"?"实时执行中":"空闲"}</small>
        </div>
        <div class="ext-detail-title">${esc(s?.title||selectedExtId)}</div>
        <div class="ext-ev-list" id="extEvList">${evHtml}</div>
      </div>`;
      const back=$("extBackBtn");
      if(back)back.onclick=()=>{selectedExtId="";extDetail=null;renderMonitorPane();refreshExternalSessions();};
      const listEl=$("extEvList");
      if(listEl)listEl.scrollTop=listEl.scrollHeight;
      return;
    }

    const all=state.historyTasks||[];
    const waiting=all.filter(t=>t.status==="waiting_approval");
    const running=all.filter(t=>t.status==="running"||t.status==="queued"||t.status==="paused");



    // 外部会话按活跃度分层：运行中或 1 小时内活跃置顶，超过 1 小时的老会话折叠
    const activeExt=extSessions.filter(s=>s.status==="running" || (s.age_sec||0)<3600);
    const oldExt=extSessions.filter(s=>s.status!=="running" && (s.age_sec||0)>=3600);

    const renderExtRow=s=>{
      const tone=s.status==="running"?"run":"ok";
      return `<button type="button" class="mon-row tone-${tone}" data-ext-id="${esc(s.session_id)}">
        <span class="mon-dot tone-${tone}"></span>
        <span class="mon-info">
          <strong><span class="mon-client-tag">${esc(s.client)}</span>${esc(s.title)}</strong>
          <small>${esc(s.step_summary)} · ${esc(formatAge(s.age_sec||0))}</small>
        </span>
      </button>`;
    };

    let extHtml="";
    if(activeExt.length || oldExt.length){
      extHtml=`<div class="mon-section">
        <div class="mon-title">官方客户端实时监视 <span>${activeExt.length} 活跃</span></div>
        ${activeExt.length?activeExt.map(renderExtRow).join(""):'<div class="scan-empty" style="padding:6px 4px">当前无活跃官方会话</div>'}
        ${oldExt.length?`<details class="mon-old-fold"><summary>更早的历史会话 (${oldExt.length}) ›</summary><div class="mon-old-list">${oldExt.map(renderExtRow).join("")}</div></details>`:""}
      </div>`;
    }

    const renderGroup=(title,list,tone)=>{
      if(!list.length)return "";
      const rows=list.map(t=>{
        const name=meta(t.task_id).alias||t.original_prompt||"未命名任务";
        const stepInfo=(t.steps&&t.step)?`第 ${t.step}/${t.steps.length} 步 · ${t.steps[t.step-1]||""}`:(CM?CM.mapStatus(t.status):t.status);
        const task=t.task_id===state.activeTaskId?state.activeTaskData:null;
        const step=task?.envelope?.workflow_snapshot?.[Number(t.step)-1];
        const assigned=state.allAgents.find(a=>a.agent_id===(step?.bound_agent_id||t.agent_id));
        const author=state.allAgents.find(a=>a.agent_id===t.author_agent);
        const executor=assigned?.display_name||author?.display_name||t.author_agent||"";
        const activeCls=state.activeTaskId===t.task_id&&body.dataset.detail==="view"?" is-current":"";
        return `<button type="button" class="mon-row tone-${tone}${activeCls}" data-mon-id="${esc(t.task_id)}">
          <span class="mon-dot tone-${tone}"></span>
          <span class="mon-info">
            <strong>${esc(name)}</strong>
            <small>${esc(stepInfo)}</small>${executor?`<small>${assigned?"岗位配置":"最近执行"} · ${esc(executor)}</small>`:""}
          </span>
        </button>`;
      }).join("");
      return `<div class="mon-section"><div class="mon-title">${esc(title)} <span>${list.length}</span></div>${rows}</div>`;
    };

    const html=[
      renderGroup("正在运行",running,"run")||'<div class="scan-empty">暂无运行中的任务</div>',
      renderGroup("待审批",waiting,"warn"),
      extHtml?'<details class="other-sessions"><summary>其他客户端会话</summary>'+extHtml+'</details>':"",
    ].filter(Boolean).join("");

    pane.innerHTML=html||'<div class="scan-empty">当前没有可监视的任务。</div>';
  }
  refreshExternalSessions();

  $("monitor")?.addEventListener("click",(e)=>{
    const extBtn=e.target.closest("[data-ext-id]");
    if(extBtn){
      selectedExtId=extBtn.dataset.extId;
      extDetail=null;
      renderMonitorPane();
      refreshExternalDetail();
      return;
    }
    const row=e.target.closest("[data-mon-id]");
    if(!row)return;
    const tid=row.dataset.monId;
    openHistoryTask(tid);
    if(innerWidth<1280)hide();
  });

  // 点击右侧工作流节点定位到主对话区对应成员反馈
  $("flow").addEventListener("click",(e)=>{
    const card=e.target.closest(".pl-node-card[data-pl-slot-idx]");
    if(!card)return;
    const target=document.querySelector(`#deskThreadTimeline [data-timeline-idx="${card.dataset.plSlotIdx}"]`);
    if(target){
      target.scrollIntoView({behavior:matchMedia("(prefers-reduced-motion:reduce)").matches?"auto":"smooth",block:"center"});
      target.classList.remove("timeline-flash");void target.offsetWidth;target.classList.add("timeline-flash");
      if(innerWidth<1280)hide();
    }
  });

  // 输入框左下角：默认单模型直出，工作流按需选择打开（类似 swarm）
  let userPickedMode=false;
  function ensureDefaultDirectModel(){
    if(userPickedMode)return;
    const active=(state.allAgents||[]).filter(a=>a.status!=="disabled" && a.enabled!==false &&
      a.adapter_type!=="official_api" && a.last_test_ok && a.last_test_msg?.startsWith("实测问答通过"));
    if(!active.length)return;
    // 优先选已验证可用的本机非 GPT 模型作为默认直出模型
    const pref=active.find(a=>/gemini/i.test(a.display_name||"") && a.adapter_type==="cli_mcp")
      || active.find(a=>/antigravity/i.test(a.display_name||""))
      || active.find(a=>!/gpt|codex|openai/i.test(a.display_name||""))
      || active[0];
    if(pref)state.selectedDirectAgentId=pref.agent_id;
  }

  function getModeLabel(slots){
    ensureDefaultDirectModel();
    if(state.selectedDirectAgentId){
      const a=(state.allAgents||[]).find(x=>x.agent_id===state.selectedDirectAgentId);
      const name=TL.resolveAgentLabel?TL.resolveAgentLabel(state.selectedDirectAgentId,state.allAgents):(a?.display_name||state.selectedDirectAgentId);
      return `${name} ▾`;
    }
    return `多步工作流 (${slots.length}步) ▾`;
  }

  function renderWorkflowPreview(){
    const pop=$("workflowPreviewPopover");
    if(!pop)return;
    ensureDefaultDirectModel();
    const slots=(state.slots||[]).filter(s=>s.enabled!==false);
    const activeAgents=(state.allAgents||[]).filter(a=>a.status!=="disabled" && a.enabled!==false &&
        (a.adapter_type!=="web_playwright" || (a.last_test_ok && a.last_test_msg?.startsWith("实测问答通过"))));
    const isWf=!state.selectedDirectAgentId;

    const agentOptions=activeAgents.map(a=>{
      const label=TL.resolveAgentLabel?TL.resolveAgentLabel(a.agent_id,state.allAgents):a.display_name;
      const picked=state.selectedDirectAgentId===a.agent_id;
      return `<button type="button" class="wp-mode-opt${picked?" active":""}" data-pick-agent="${esc(a.agent_id)}">
        <span>${esc(label)}</span>
        <small>${a.adapter_type==="official_api"?"付费 API · ":""}${picked?"已选":""}</small>
      </button>`;
    }).join("");

    const wfOption=`<button type="button" class="wp-mode-opt${isWf?" active":""}" data-pick-agent="">
      <strong>开启多步工作流（${slots.length} 步协作）</strong>
      <span>${isWf?"已开启":"按需启用"}</span>
    </button>`;

    const slotPreview=isWf && slots.length
      ? `<div class="wp-divider"></div><div class="wp-header"><span>当前工作流步骤</span><button type="button" class="wp-edit-link" id="wpJumpBtn">编辑模板 →</button></div>`+
        slots.map((s,idx)=>{
          const leadName=TL.resolveAgentLabel?TL.resolveAgentLabel(s.bound_agent_id,state.allAgents):"自动分配";
          return `<div class="wp-row"><div class="wp-row-head"><strong>${idx+1}. ${esc(s.role_name)}</strong><span>${esc(leadName)}${s.require_approval?" · 需审批":""}</span></div></div>`;
        }).join("")
      : `<div class="wp-divider"></div><div class="wp-header"><span>默认单模型直出 · 可随时开启工作流</span><button type="button" class="wp-edit-link" id="wpJumpBtn">管理工作流 →</button></div>`;

    pop.innerHTML=`
      <div class="wp-sec-label">选择模型（默认直出）</div>
      <div class="wp-agent-grid">${agentOptions||'<div class="wp-empty">暂无可用模型</div>'}</div>
      <div class="wp-sec-label" style="margin-top:8px">多 Agent 协同</div>
      ${wfOption}
      ${slotPreview}
    `;

    pop.querySelectorAll("[data-pick-agent]").forEach(btn=>{
      btn.onclick=()=>{
        userPickedMode=true;
        state.selectedDirectAgentId=btn.dataset.pickAgent||null;
        pop.hidden=true;
        $("workflowPreviewBtn").setAttribute("aria-expanded","false");
        refresh();
      };
    });
    const jump=$("wpJumpBtn");
    if(jump)jump.onclick=()=>{pop.hidden=true;$("workflowPreviewBtn").setAttribute("aria-expanded","false");$("plManageStepsBtn").click();};
  }
  if($("workflowPreviewBtn")){
    $("workflowPreviewBtn").onclick=()=>{
      const pop=$("workflowPreviewPopover");
      const open=pop.hidden;
      if(open)renderWorkflowPreview();
      pop.hidden=!open;
      $("workflowPreviewBtn").setAttribute("aria-expanded",String(open));
    };
  }

  // 底部无缝继续对话（直接原地发起，不跳转新建页；内部引用上轮成果生成新任务 ID，不改写旧记录、不带入原附件）
  if($("deskContinueBtn")){
    let contSending=false;
    $("deskContinueBtn").onclick=async()=>{
      const t=state.activeTaskData;
      const inputEl=$("deskContinueInput");
      const nextAsk=(inputEl?.value||"").trim();
      if(!nextAsk){inputEl?.focus();return;}
      if(!t || contSending || state.sending)return;
      contSending=true;
      $("deskContinueBtn").disabled=true;
      if(inputEl)inputEl.readOnly=true;
      try{
        const refText=String(t.deliverable||t.summary||"").trim().slice(0,1500);
        const contextNote=refText?`【承接上文成果（${(meta(t.task_id).alias||t.original_prompt||t.task_id).slice(0,50)}）】\n${refText}`:"";
        const runBody={
          prompt:nextAsk,
          flow_id:"default",
          attachments:[],
          extra_input:contextNote,
          permission_mode:state.permissionMode||"readonly",
        };
        if(state.selectedDirectAgentId)runBody.agent_id=state.selectedDirectAgentId;
        if(state.workspaceDir)runBody.workspace_dir=state.workspaceDir;
        const res=await apiFetch("/api/tasks/run",{
          method:"POST",
          body:JSON.stringify(runBody),
        });
        if(inputEl){inputEl.value="";inputEl.style.height="";}
        // 继承原分组映射
        const prevGroup=meta(t.task_id).group;
        if(prevGroup&&prevGroup!=="none"){data.items[res.task_id]={group:prevGroup};save();}
        state.activeTaskId=res.task_id;
        state.activeTaskData={task_id:res.task_id,original_prompt:nextAsk,status:"queued",summary:"正在调度执行成员…"};
        state.latestDeliverable="";
        body.dataset.detail="view";
        refresh();
        renderHistoryPanels();
        // 触发 app.js 侧拉取与轮询
        const trigger=async()=>{
          try{
            const list=await apiFetch("/api/tasks?limit=80");
            state.historyTasks=list.tasks||[];
            renderHistoryPanels();
            const cardBtn=document.querySelector(`[data-history-id="${CSS.escape(res.task_id)}"] [data-hist-act="view"]`);
            if(cardBtn)cardBtn.click();
          }catch{}
        };
        trigger();
      }catch(err){
        showToast(err.message||"发送失败，请重试","error");
      }finally{
        contSending=false;
        $("deskContinueBtn").disabled=false;
        if(inputEl)inputEl.readOnly=false;
      }
    };
  }
  if($("deskContinueInput")){
    $("deskContinueInput").addEventListener("input",()=>{
      const el=$("deskContinueInput");
      el.style.height="auto";
      el.style.height=Math.min(el.scrollHeight,140)+"px";
    });
    $("deskContinueInput").addEventListener("keydown",(e)=>{
      if(e.isComposing||e.keyCode===229)return;
      if(e.key==="Enter"&&!e.shiftKey){e.preventDefault();$("deskContinueBtn").click();}
    });
  }

  $("newTask").onclick=()=>{tasks();hide();closeSide();showEditor();renderHistoryPanels();};
  for(const b of [wfBtn,agBtn,stBtn,tkBtn].filter(Boolean)){
    b.addEventListener("click",()=>{
      closeSide();hide();
    });
  }
  $("openMobileRemoteBtn").addEventListener("click",()=>{
    closeSide();
  });
  $("plHistoryList").addEventListener("click",e=>{
    const action=e.target.closest("[data-hist-act]")?.dataset.histAct;
    if(action==="view"||action==="reuse"||(action==="toggle"&&!e.target.closest("i"))){
      tasks();closeSide();if(action==="reuse")hide();
    }
  },true);

  // ---------------- 左栏任务快捷菜单（支持右键 + 右侧 ⋮ 三点一键删除/整理/导出） ----------------
  const taskMenu=document.createElement("div");
  taskMenu.id="deskTaskMenu";
  taskMenu.className="desk-context-menu";
  taskMenu.setAttribute("role","menu");
  taskMenu.hidden=true;
  document.body.append(taskMenu);

  let menuTaskId="";
  function closeTaskMenu(){
    taskMenu.hidden=true;
    menuTaskId="";
  }

  function openTaskMenu(taskId,x,y){
    const item=(state.historyTasks||[]).find(t=>t.task_id===taskId);
    if(!item)return;
    menuTaskId=taskId;
    const isLive=live.has(item.status);
    const isPinned=Boolean(meta(taskId).pin);
    taskMenu.innerHTML=`
      <button type="button" role="menuitem" data-mact="pin">${isPinned?"取消置顶":"置顶任务"}</button>
      <button type="button" role="menuitem" data-mact="archive"${isLive?" disabled":""}>${meta(taskId).archived?"取消归档":"归档任务"}</button>
      <button type="button" role="menuitem" data-mact="organize">整理 / 重命名</button>
      <button type="button" role="menuitem" data-mact="reuse">重新发起</button>
      <button type="button" role="menuitem" data-mact="export">导出 Markdown</button>
      <div class="menu-sep"></div>
      <button type="button" role="menuitem" class="danger" data-mact="delete"${isLive?" disabled title='任务进行中，请先停止后再删除'":""}>删除任务记录</button>
    `;
    taskMenu.hidden=false;
    const rect=taskMenu.getBoundingClientRect();
    const left=Math.min(x,innerWidth-rect.width-10);
    const top=Math.min(y,innerHeight-rect.height-10);
    taskMenu.style.left=Math.max(8,left)+"px";
    taskMenu.style.top=Math.max(8,top)+"px";
  }

  // 右键直接唤出菜单
  $("plHistoryList").addEventListener("contextmenu",(e)=>{
    const card=e.target.closest("article[data-history-id]");
    if(!card)return;
    e.preventDefault();
    openTaskMenu(card.dataset.historyId,e.clientX,e.clientY);
  });

  // 点击任务行右侧 ⋮ 直接唤出菜单（拦截原来的展开小箭头行为）
  $("plHistoryList").addEventListener("click",(e)=>{
    const dotIcon=e.target.closest(".rail-head i");
    if(!dotIcon)return;
    const card=dotIcon.closest("article[data-history-id]");
    if(!card)return;
    e.preventDefault();
    e.stopImmediatePropagation();
    const r=dotIcon.getBoundingClientRect();
    openTaskMenu(card.dataset.historyId,r.right-140,r.bottom+4);
  },true);

  taskMenu.addEventListener("click",(e)=>{
    const btn=e.target.closest("[data-mact]");
    if(!btn || btn.disabled || !menuTaskId)return;
    const tid=menuTaskId;
    const act=btn.dataset.mact;
    closeTaskMenu();
    if(act==="archive"){
      if(live.has(state.historyTasks.find(t=>t.task_id===tid)?.status))return;
      const m=meta(tid);
      data.items[tid]={...m,archived:!m.archived};
      save();renderHistoryPanels();renderProjectTree();return;
    }
    if(act==="pin"){
      const m=Object.assign({},meta(tid));
      m.pin=!m.pin;
      data.items[tid]=m;
      save();renderHistoryPanels();
      return;
    }
    if(act==="organize"){
      current=tid;
      $("organize").click();
      return;
    }
    const card=document.querySelector(`#plHistoryList [data-history-id="${CSS.escape(tid)}"]`);
    if(!card)return;
    if(act==="reuse")card.querySelector('[data-hist-act="reuse"]')?.click();
    else if(act==="export")card.querySelector('[data-hist-act="export"]')?.click();
    else if(act==="delete")card.querySelector('[data-hist-act="delete"]')?.click();
  });

  document.addEventListener("click",(e)=>{
    if(!taskMenu.hidden && !taskMenu.contains(e.target))closeTaskMenu();
  });
  document.addEventListener("keydown",(e)=>{
    if(e.key==="Escape" && !taskMenu.hidden)closeTaskMenu();
  });
  window.addEventListener("resize",closeTaskMenu);
  $("plHistoryList").addEventListener("scroll",closeTaskMenu);

  function esc(str){
    return String(str??"").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;").replaceAll("'","&#39;");
  }

  // ---------------- 右侧日志：筛选 + 上翻暂停跟随 ----------------
  const recordsBody=$("recordsBody"), recordsNewBtn=$("recordsNewBtn");
  const slotFilter=$("recordsSlotFilter"), agentFilter=$("recordsAgentFilter");

  function scrollRecordsToBottom(){
    if(!recordsBody)return;
    recordsBody.scrollTop=recordsBody.scrollHeight;
    recordsAutoFollow=true;recordsUnread=0;
    if(recordsNewBtn)recordsNewBtn.hidden=true;
  }
  if(recordsBody){
    recordsBody.addEventListener("scroll",()=>{
      const nearBottom=recordsBody.scrollTop+recordsBody.clientHeight>=recordsBody.scrollHeight-28;
      recordsAutoFollow=nearBottom;
      if(nearBottom && recordsNewBtn){recordsUnread=0;recordsNewBtn.hidden=true;}
    });
  }
  if(recordsNewBtn)recordsNewBtn.onclick=scrollRecordsToBottom;
  if(slotFilter)slotFilter.onchange=renderRecordsFiltered;
  if(agentFilter)agentFilter.onchange=renderRecordsFiltered;

  const eventLabel={
    "task.state":"任务状态","call.started":"开始调用","call.finished":"调用结束",
    "tool.updated":"工具","output.progress":"已输出","plan.updated":"计划",
    "workflow.log":"工作流","permission.denied":"已拒绝额外权限",
    "session.ready":"会话已就绪","call.truncated":"事件数量达到上限",
  };

  function syncRecordFilters(t,slots){
    if(!slotFilter || !agentFilter)return;
    const prevSlot=slotFilter.value, prevAgent=agentFilter.value;
    const slotOpts=[new Option("全部岗位","")];
    for(const s of slots)slotOpts.push(new Option(s.role_name||s.slot_id,s.slot_id));
    slotFilter.replaceChildren(...slotOpts);
    slotFilter.value=[...slotFilter.options].some(o=>o.value===prevSlot)?prevSlot:"";

    const usedAgents=new Set();
    for(const e of logs)if(e.agent_id)usedAgents.add(e.agent_id);
    for(const l of (t?.logs||[]))if(l.agent_id)usedAgents.add(l.agent_id);
    const agentOpts=[new Option("全部执行器","")];
    for(const aid of usedAgents){
      const a=state.allAgents.find(x=>x.agent_id===aid);
      agentOpts.push(new Option(a?.display_name||aid,aid));
    }
    agentFilter.replaceChildren(...agentOpts);
    agentFilter.value=[...agentFilter.options].some(o=>o.value===prevAgent)?prevAgent:"";
  }

  function renderRecordsFiltered(){
    if(!recordsBody)return;
    const t=state.activeTaskData;
    const fSlot=slotFilter?.value||"", fAgent=agentFilter?.value||"";
    const lines=logs
      .filter(e=>(!fSlot||e.slot_id===fSlot)&&(!fAgent||e.agent_id===fAgent))
      .map(e=>{
        const d=e.data||{};
        const a=state.allAgents.find(x=>x.agent_id===e.agent_id);
        const detail=d.characters!=null?d.characters+" 字符":d.total!=null?d.completed+"/"+d.total:[d.category,d.status,d.transport].filter(Boolean).join(" ");
        return [TL.formatTimeShort?TL.formatTimeShort(e.created_at):new Date(e.created_at).toLocaleTimeString(),a?.display_name,e.member,eventLabel[e.kind]||e.kind,detail].filter(Boolean).join(" · ");
      });
    const oldLogs=(t?.logs||[])
      .filter(l=>(!fSlot||l.slot_id===fSlot)&&(!fAgent||l.agent_id===fAgent))
      .map(l=>[TL.formatTimeShort?TL.formatTimeShort(l.created_at):l.created_at,l.slot_id,l.status,l.summary].filter(Boolean).join(" · "));
    const content=lines.join("\n\n")||oldLogs.join("\n\n")||"暂无执行记录";
    if(recordsBody.textContent!==content){
      recordsBody.textContent=content;
      if(recordsAutoFollow)recordsBody.scrollTop=recordsBody.scrollHeight;
      else if(recordsNewBtn){recordsUnread++;recordsNewBtn.textContent=`↓ 有新进展 (${recordsUnread})`;recordsNewBtn.hidden=false;}
    }
  }

  async function updateEvents(){
    const id=current;
    if(!id||busy)return;
    busy=true;
    try{
      let page;
      do{
        page=await apiFetch("/api/tasks/"+encodeURIComponent(id)+"/events?limit=200&after="+cursor);
        if(current!==id)return;
        if(!page || !Array.isArray(page.events))break;
        cursor=page.cursor||cursor;
        logs.push(...page.events);logs=logs.slice(-300);
      }while(page.more);
      const t=state.activeTaskData;
      const slots=(t?.envelope?.workflow_snapshot||state.slots||[]).filter(s=>s.enabled!==false);
      syncRecordFilters(t,slots);
      renderRecordsFiltered();
    }catch{renderRecordsFiltered();}
    finally{busy=false;if(current!==id)updateEvents();}
  }

  const names={workflow:"",agents:"",settings:"设置"};
  const text=(id,value)=>{const el=$(id);if(el&&el.textContent!==value)el.textContent=value;};

  // ---------------- 主对话流：成员完成到哪一步，就自然逐条反馈到哪一步（无硬卡片套框） ----------------
  function enhanceCodeBlocks(root){
    if(!root)return;
    root.querySelectorAll("pre").forEach(pre=>{
      if(pre.querySelector(".code-copy-btn"))return;
      const btn=document.createElement("button");
      btn.type="button";btn.className="code-copy-btn";btn.textContent="复制";
      btn.onclick=async()=>{
        const code=pre.querySelector("code")?.textContent||pre.textContent||"";
        try{await navigator.clipboard.writeText(code);btn.textContent="已复制";setTimeout(()=>btn.textContent="复制",1500);}
        catch{btn.textContent="失败";setTimeout(()=>btn.textContent="复制",1500);}
      };
      pre.classList.add("desk-code-block");
      pre.append(btn);
    });
  }

  function modelBadge(id,name=""){
    const src=data.prefs.avatars?.[id];
    if(typeof src==="string" && /^data:image\/png;base64,[a-z0-9+/=]+$/i.test(src))
      return '<img class="mr-face" alt="" src="'+src+'">';
    const marks=[[/gemini/i,"✦","#2265d0"],[/deepseek/i,"◒","#2877bf"],[/codex/i,"⌘","#147560"],
      [/antigravity|agy/i,"△","#803cc0"],[/claude/i,"✳","#b74d22"],[/kimi/i,"◈","#374bb3"],
      [/豆包|doubao/i,"☁","#087ea8"],[/千问|qwen/i,"⬡","#7250c4"],[/workbuddy/i,"◉","#785225"]];
    const [,symbol,color]=marks.find(([rx])=>rx.test(name))||[null,"◇","#566686"];
    return `<span class="mr-face" aria-hidden="true" style="background:${color}">${symbol}</span>`;
  }
  async function changeAvatar(a){
    const input=document.createElement("input");
    input.type="file";input.accept="image/png,image/jpeg,image/webp";
    input.onchange=async()=>{
      const f=input.files[0];if(!f)return;
      if(f.size>4194304||!["image/png","image/jpeg","image/webp"].includes(f.type))return showToast("请选择 4 MB 以内的 PNG、JPG 或 WebP","error");
      try{
        const bmp=await createImageBitmap(f),cv=document.createElement("canvas");
        cv.width=cv.height=80;
        const n=Math.min(bmp.width,bmp.height);
        cv.getContext("2d").drawImage(bmp,(bmp.width-n)/2,(bmp.height-n)/2,n,n,0,0,80,80);
        bmp.close();
        data.prefs.avatars??={};data.prefs.avatars[a.agent_id]=cv.toDataURL();
        save();lastRenderedTimelineSig="";renderHistoryPanels();refresh();
        document.querySelectorAll("[data-act=avatar]").forEach(b=>{if(b.dataset.id===a.agent_id)b.innerHTML=modelBadge(a.agent_id,a.display_name)});
      }catch{showToast("无法读取这张图片","error")}
    };
    if(data.prefs.avatars?.[a.agent_id] && confirm("恢复默认头像？选择取消可换一张图片。")){
      delete data.prefs.avatars[a.agent_id];save();lastRenderedTimelineSig="";refresh();
      document.querySelectorAll("[data-act=avatar]").forEach(b=>{if(b.dataset.id===a.agent_id)b.innerHTML=modelBadge(a.agent_id,a.display_name)});
      return;
    }
    input.click();
  }
  function renderThreadTimeline(t,slots){
    const box=$("deskThreadTimeline");
    if(!box)return;
    if(!t || body.dataset.detail!=="view"){
      box.hidden=true;
      if(lastRenderedTimelineSig!==""){box.replaceChildren();lastRenderedTimelineSig="";}
      return;
    }
    box.hidden=false;
    const entries=TL.buildTaskTimeline?TL.buildTaskTimeline(t,slots,state.allAgents,logs):[];
    const sig=JSON.stringify([t.task_id,t.status,t.version,t.current_slot_id,(t.step_results||[]).length,(t.logs||[]).length,logs.length]);
    if(sig===lastRenderedTimelineSig)return;
    lastRenderedTimelineSig=sig;

    const reqEntry=entries.find(e=>e.kind==="user_request");
    // 只展示已经开始、已完成、待审批或失败的步骤，未轮到的步骤不堆砌空占位框
    const reachedEntries=entries.filter(e=>e.kind!=="user_request" && e.status!=="pending");
    const st=String(t.status||"").toLowerCase();

    const userHtml=reqEntry?`<article class="tl-msg tl-msg-user" data-entry-id="${esc(reqEntry.id)}">
      <div class="tl-bubble">
        <div class="tl-prompt">${esc(reqEntry.summary)}</div>
        ${reqEntry.extraInput?`<div class="tl-extra">${esc(reqEntry.extraInput)}</div>`:""}
        ${reqEntry.attachments.length?`<div class="tl-files">${reqEntry.attachments.map(n=>`<span class="tl-file-chip">${esc(n)}</span>`).join("")}</div>`:""}
      </div>
    </article>`:"";

    const statusIcon={completed:"✓",running:"◉",waiting_approval:"⏸",failed:"✕",stopped:"■"};

    const feedHtml=reachedEntries.map(entry=>{
      const ic=statusIcon[entry.status]||"•";
      const memberList=(entry.members||[]).map(m=>m.agentName).filter((v,i,a)=>a.indexOf(v)===i).join("、");
      const timeStr=entry.time?(TL.formatTimeShort?TL.formatTimeShort(entry.time):""):"";

      let bodyHtml="";
      if(entry.kind==="approval"){
        bodyHtml=`<div class="tl-feed-text">${esc(entry.summary||"已完成当前阶段产出，等待你确认是否继续。")}</div>
          <div class="tl-approval-box" role="region" aria-label="岗位审批操作">
            <div class="tl-inline-actions">
              <button type="button" class="btn-neo btn-neo-primary btn-xs" data-tl-act="approve">批准并继续</button>
              ${(entry.stepIndex||0)>0?'<button type="button" class="btn-neo btn-neo-soft btn-xs" data-tl-act="rollback">返回上一步</button>':""}
              <button type="button" class="btn-neo btn-neo-danger btn-xs" data-tl-act="stop">停止任务</button>
            </div>
          </div>`;
      }else if(entry.kind==="error"){
        const errLabel=entry.errorCategory?.label||"原因待核实";
        const trailHtml=(entry.logTrail&&entry.logTrail.length>1)
          ? `<div class="tl-trail-list">${entry.logTrail.map(item=>`<div class="tl-trail-item"><span class="tl-trail-agent">${esc(item.agentName)}</span><span>${esc(CM?CM.humanizeError(item.summary):item.summary)}</span></div>`).join("")}</div>`
          : `<div class="tl-error-msg">${esc(CM?CM.humanizeError(entry.summary):entry.summary)}</div>`;
        bodyHtml=`<div class="tl-error-box" role="alert">
          <span class="tl-error-tag">${esc(errLabel)}</span>
          ${trailHtml}
          <div class="tl-inline-actions">
            <button type="button" class="btn-neo btn-neo-soft btn-xs" data-tl-act="retry">重新发起</button>
          </div>
        </div>`;
      }else if(entry.status==="running"){
        bodyHtml=`<div class="tl-running-note">
          <span>${esc(entry.summary||"正在处理中…")}</span>
          <button type="button" class="tl-link-btn danger" data-tl-act="stop">停止</button>
        </div>`;
      }else{
        bodyHtml=`<div class="tl-feed-text">${esc(entry.summary||"已完成")}</div>
          ${entry.deliverable?`<details class="tl-output-details"><summary>展开该步产出 ›</summary><div class="tl-output-md">${renderSimpleMarkdown(entry.deliverable)}</div></details>`:""}`;
      }

      return `<article class="tl-step tl-feed-item tl-step-${esc(entry.status)}" data-entry-id="${esc(entry.id)}" data-timeline-idx="${entry.stepIndex??""}">
        <div class="tl-feed-meta">
          ${modelBadge(entry.agentId,memberList||entry.agentName)}
          <span class="tl-feed-icon status-${esc(entry.status)}">${ic}</span>
          <strong>${esc(memberList||entry.agentName||"执行成员")}</strong>
          <span>· ${entry.stepTitle?esc(entry.stepTitle):"任务状态"}</span>
          ${timeStr?`<time>${esc(timeStr)}</time>`:""}
        </div>
        ${bodyHtml}
      </article>`;
    }).join("");

    const pendingNote=reachedEntries.length===0 && live.has(st)
      ? `<div class="tl-feed-meta"><span class="tl-feed-icon status-running">◉</span><strong>mobirail</strong><span>· 正在调度执行成员…</span></div>`
      : "";

    // 若已有成果，在对话流底部呈现精致「成果卡片」（点击右侧查看 / 存到桌面 / 打开）
    const delivText=String(t.deliverable||"").trim();
    const artifactCardHtml=delivText?`<div class="tl-artifact-card" data-tl-act="open-artifact" role="button" tabindex="0" title="点击在右侧栏预览完整成果">
      <div class="tl-art-icon">📄</div>
      <div class="tl-art-info">
        <strong>${esc((meta(t.task_id).alias||t.original_prompt||"任务成果").slice(0,48))}</strong>
        <small>${esc(delivText.replace(/[#*`>\n]+/g," ").trim().slice(0,72))}</small>
      </div>
      <div class="tl-art-btns">
        <button type="button" class="btn-neo btn-neo-soft btn-xs" data-tl-act="save-desktop">存到桌面</button>
        <button type="button" class="btn-neo btn-neo-soft btn-xs" data-tl-act="open-pc">打开</button>
      </div>
    </div>`:"";

    box.innerHTML=`${userHtml}<div class="tl-assistant-stream">${feedHtml}${pendingNote}${artifactCardHtml}</div>`;
    enhanceCodeBlocks(box);
  }

  async function openDeliverableOnPc(tid){
    if(!tid)return;
    try{
      const res=await apiFetch(`/api/tasks/${encodeURIComponent(tid)}/open-deliverable`,{method:"POST"});
      showToast(`已打开 ${res.name||"成果文档"}`,"success",2400);
    }catch(err){showToast(err.message||"打开失败","error");}
  }
  async function saveDeliverableDesktop(tid){
    if(!tid)return;
    try{
      const res=await apiFetch(`/api/tasks/${encodeURIComponent(tid)}/save-desktop`,{method:"POST"});
      showToast(`已保存到桌面：${res.name}`,"success",2800);
    }catch(err){showToast(err.message||"保存失败","error");}
  }

  $("deskThreadTimeline")?.addEventListener("click",(e)=>{
    const act=e.target.closest("[data-tl-act]")?.dataset.tlAct;
    if(!act)return;
    if(act==="approve")$("plApproveBtn")?.click();
    else if(act==="rollback")$("plRollbackBtn")?.click();
    else if(act==="stop")$("plStopBtn")?.click();
    else if(act==="retry")$("plRetryBtn")?.click();
    else if(act==="open-artifact"){
      closeSide();
      body.classList.add("inspectOpen");
      document.querySelector('#inspector [data-pane="outputs"]')?.click();
    }else if(act==="open-pc"){
      e.stopPropagation();openDeliverableOnPc(current);
    }else if(act==="save-desktop"){
      e.stopPropagation();saveDeliverableDesktop(current);
    }
  });

  // 将「生成配对码」放回手机配对区块内，不让它飘到设置顶栏
  const phoneHubEl=$("phoneHub"), phoneIssueBtn=$("phoneIssue");
  if(phoneHubEl && phoneIssueBtn){
    const firstP=phoneHubEl.querySelector("p");
    if(firstP)firstP.after(phoneIssueBtn);
    else phoneHubEl.prepend(phoneIssueBtn);
  }

  sideToggle.title="切换左侧栏 (Ctrl+B)";
  $("inspect").title="切换右侧栏 (Ctrl+J / Ctrl+.)";
  if(stBtn)stBtn.title="打开设置 (Ctrl+,)";

  // ---------------- 设置大面板（4 个简洁实料分类 + 自定义字体字号 + 快捷键一览） ----------------
  const settingsExtra=$("settingsExtraPanels");
  const settingsNav=$("settingsNav");
  let activeSettingsCat="general";

  function buildSettingsExtraPanels(){
    if(!settingsExtra || settingsExtra.dataset.built)return;
    settingsExtra.dataset.built="1";
    settingsExtra.innerHTML=`
      <section class="sc-panel" data-sc-panel="general">
        <h4 class="sc-group-title">外观与字体</h4>
        <div class="sc-row" data-search="浅色 深色 外观 主题 light dark">
          <div class="sc-row-info"><strong>主题外观</strong><span>切换浅色或深色界面</span></div>
          <div class="sc-row-ctrl">
            <select id="prefColorScheme" class="neu-input neu-input-sm sc-select">
              <option value="light">浅色</option>
              <option value="dark">深色</option>
            </select>
          </div>
        </div>
        <div class="sc-row" data-search="字体 微软雅黑 黑体 宋体 楷体 自定义 font">
          <div class="sc-row-info"><strong>界面字体</strong><span>选择预设字体，或选「自定义」填写本机任意字体名</span></div>
          <div class="sc-row-ctrl" style="flex-wrap:wrap;justify-content:flex-end">
            <select id="prefFontFamily" class="neu-input neu-input-sm sc-select">
              <option value="yahei">微软雅黑（默认）</option>
              <option value="simhei">黑体（SimHei）</option>
              <option value="songti">宋体（SimSun）</option>
              <option value="kaiti">楷体（KaiTi）</option>
              <option value="mono">等宽代码体</option>
              <option value="custom">自定义字体…</option>
            </select>
            <input id="prefCustomFont" class="neu-input neu-input-sm sc-select" type="text" placeholder="如 霞鹜文楷" hidden>
          </div>
        </div>
        <div class="sc-row" data-search="字号 字体 大小 缩放 size">
          <div class="sc-row-info"><strong>正文字号</strong><span>自由调节 12–22 px，实时生效</span></div>
          <div class="sc-row-ctrl">
            <input id="prefFontSize" type="range" min="12" max="22" step="1" class="sc-range">
            <span id="prefFontSizeVal" class="sc-size-val">15 px</span>
          </div>
        </div>
        <div class="sc-row" data-search="密度 间距 紧凑 标准">
          <div class="sc-row-info"><strong>列表密度</strong><span>控制左侧任务列表行距</span></div>
          <div class="sc-row-ctrl">
            <select id="prefDensity" class="neu-input neu-input-sm sc-select">
              <option value="normal">标准</option>
              <option value="compact">紧凑</option>
            </select>
          </div>
        </div>
        <div class="sc-row" data-search="快捷键 侧栏 设置 搜索 shortcut">
          <div class="sc-row-info"><strong>快捷键</strong><span>Ctrl+B 左侧栏 · Ctrl+J / Ctrl+. 右侧栏 · Ctrl+, 设置 · Ctrl+N 新建 · Ctrl+K 搜索</span></div>
        </div>
      </section>

      <section class="sc-panel" data-sc-panel="projects" hidden>
        <h4 class="sc-group-title">本机项目分组</h4>
        <div class="sc-row" data-search="项目 分组 新建">
          <div class="sc-row-info"><strong>分组管理</strong><span>仅用于整理本机侧栏任务，不影响后端文件与目录</span></div>
          <div class="sc-row-ctrl"><button type="button" class="btn-neo btn-neo-primary btn-xs" id="scAddGroupBtn">＋ 新建分组</button></div>
        </div>
        <div id="scProjectsList" class="sc-projects-list"></div>
      </section>

      <section class="sc-panel" data-sc-panel="advanced" hidden>
        <h4 class="sc-group-title">服务与诊断</h4>
        <div class="sc-row" data-search="状态 健康 连接 本机">
          <div class="sc-row-info"><strong>本机服务状态</strong><span id="scHealthText">正在检查…</span></div>
          <div class="sc-row-ctrl"><button type="button" class="btn-neo btn-neo-soft btn-xs" id="scRecheckHealthBtn">重新检测</button></div>
        </div>
        <div class="sc-danger-zone" data-search="危险 清空 分组 重置">
          <div class="sc-row">
            <div class="sc-row-info"><strong>清空本机分组与别名</strong><span>仅重置侧栏分组与置顶，不删除历史任务</span></div>
            <div class="sc-row-ctrl"><button type="button" class="btn-neo btn-neo-danger btn-xs" id="scClearGroupsBtn">清空分组</button></div>
          </div>
        </div>
      </section>
    `;

    $("prefColorScheme").value=data.prefs.colorScheme||"light";
    $("prefFontFamily").value=data.prefs.fontFamily||"yahei";
    $("prefCustomFont").value=data.prefs.customFont||"";
    $("prefCustomFont").hidden=data.prefs.fontFamily!=="custom";
    const curSz=Math.min(22,Math.max(12,Number(data.prefs.fontSize)||15));
    $("prefFontSize").value=String(curSz);
    $("prefFontSizeVal").textContent=curSz+" px";
    $("prefDensity").value=data.prefs.density||"normal";

    $("prefColorScheme").onchange=(e)=>{data.prefs.colorScheme=e.target.value;applyPrefs();save();};
    $("prefFontFamily").onchange=(e)=>{
      data.prefs.fontFamily=e.target.value;
      $("prefCustomFont").hidden=e.target.value!=="custom";
      applyPrefs();save();
      if(e.target.value==="custom")$("prefCustomFont").focus();
    };
    $("prefCustomFont").oninput=(e)=>{data.prefs.customFont=e.target.value;applyPrefs();save();};
    $("prefFontSize").oninput=(e)=>{
      data.prefs.fontSize=e.target.value;
      $("prefFontSizeVal").textContent=e.target.value+" px";
      applyPrefs();save();
    };
    $("prefDensity").onchange=(e)=>{data.prefs.density=e.target.value;applyPrefs();save();};

    $("scAddGroupBtn").onclick=()=>editGroup();
    $("scRecheckHealthBtn").onclick=()=>health();
    $("scClearGroupsBtn").onclick=()=>{
      if(!confirm("确定清空所有本机项目分组、别名和置顶？\n历史任务不会被删除。"))return;
      data.groups=[];data.items={};data.collapsed={};
      save();project.value="";options();renderHistoryPanels();renderSettingsProjectsList();
      showToast("已清空本机分组","info");
    };
    renderSettingsProjectsList();
  }

  function renderSettingsProjectsList(){
    const list=$("scProjectsList");
    if(!list)return;
    if(!data.groups.length){list.innerHTML='<div class="sc-empty">暂无分组，点击右上角「新建分组」创建。</div>';return;}
    list.replaceChildren(...data.groups.map(g=>{
      const row=document.createElement("div");row.className="sc-row";
      const cnt=(state.historyTasks||[]).filter(t=>meta(t.task_id).group===g.id).length;
      row.innerHTML=`<div class="sc-row-info"><strong>${esc(g.name)}</strong><span>${cnt} 条任务</span></div>`;
      const ctrl=document.createElement("div");ctrl.className="sc-row-ctrl";
      const ren=document.createElement("button");ren.type="button";ren.className="btn-neo btn-neo-soft btn-xs";ren.textContent="重命名";ren.onclick=()=>editGroup(g);
      const del=document.createElement("button");del.type="button";del.className="btn-neo btn-neo-danger btn-xs";del.textContent="删除";del.onclick=()=>removeGroup(g);
      ctrl.append(ren,del);row.append(ctrl);return row;
    }));
  }

  function selectSettingsCategory(cat){
    buildSettingsExtraPanels();
    activeSettingsCat=cat;
    $("settingsSearchInput").value="";
    $("settingsMain").scrollTop=0;
    for(const row of settingsExtra.querySelectorAll(".sc-row,.sc-danger-zone"))row.hidden=false;
    const mobile=cat==="mobile";
    const rights=$("mobileRemoteModal").querySelector(".abilities");
    if(rights)rights.hidden=!mobile;
    $("mobileModalTitle").textContent=settingsNav.querySelector('[data-sc="'+cat+'"]').textContent;
    for(const b of settingsNav.children){
      if(b.dataset.sc===cat)b.setAttribute("aria-current","page");
      else b.removeAttribute("aria-current");
    }
    if(settingsNav){
      for(const b of settingsNav.children)b.classList.toggle("active",b.dataset.sc===cat);
    }
    for(const p of settingsExtra.querySelectorAll("[data-sc-panel]"))p.hidden=p.dataset.scPanel!==cat;
    for(const id of ["phoneHub","mobilePairingSection","displayPanel","directProbePanel"]){
      const el=$(id);if(!el)continue;
      const visible=(cat==="mobile" && (id==="phoneHub"||id==="mobilePairingSection")) ||
                    (cat==="general" && id==="displayPanel") ||
                    (cat==="advanced" && id==="directProbePanel");
      el.hidden=!visible;if(el.tagName==="DETAILS")el.open=visible;
    }
    if($("phoneIssue"))$("phoneIssue").hidden=cat!=="mobile";
    if(cat==="projects")renderSettingsProjectsList();
  }

  if(settingsNav){
    for(const b of settingsNav.children)b.onclick=()=>selectSettingsCategory(b.dataset.sc);
  }
  $("settingTabs")?.addEventListener("click",(e)=>{
    const btn=e.target.closest("[data-tab]");
    if(!btn)return;
    buildSettingsExtraPanels();
    for(const p of settingsExtra.querySelectorAll("[data-sc-panel]"))p.hidden=true;
    if(btn.dataset.tab==="displayPanel"){
      const gp=settingsExtra.querySelector('[data-sc-panel="general"]');
      if(gp)gp.hidden=false;
    }
  });
  if($("settingsSearchInput")){
    $("settingsSearchInput").oninput=(e)=>{
      buildSettingsExtraPanels();
      const q=e.target.value.trim().toLowerCase();
      if(!q){selectSettingsCategory(activeSettingsCat);return;}
      $("mobileModalTitle").textContent="搜索结果";
      $("settingsMain").scrollTop=0;
      const rights=$("mobileRemoteModal").querySelector(".abilities");
      if(rights)rights.hidden=!rights.textContent.includes(q);
      $("phoneIssue").hidden=!$("phoneHub").textContent.toLowerCase().includes(q);
      for(const p of settingsExtra.querySelectorAll("[data-sc-panel]"))p.hidden=false;
      for(const row of settingsExtra.querySelectorAll(".sc-row,.sc-danger-zone")){
        const hay=(row.dataset.search||"")+" "+(row.textContent||"");
        row.hidden=!hay.toLowerCase().includes(q);
      }
      for(const id of ["displayPanel","phoneHub","mobilePairingSection","directProbePanel"]){
        const el=$(id);if(!el)continue;
        const match=(el.textContent||"").toLowerCase().includes(q);
        el.hidden=!match;if(el.tagName==="DETAILS")el.open=match;
      }
    };
  }
  document.addEventListener("click",e=>{if(e.target.closest('[data-page="settings"],#openMobileRemoteBtn'))rememberTaskView()},true);
  if($("settingsBackBtn")){
    $("settingsBackBtn").onclick=()=>{
      $("settingsSearchInput").value="";
      tasks();
      requestAnimationFrame(()=>{
        $("plHistoryList").scrollTop=historyScroll;
        window.scrollTo(0,taskScroll);
      });
    };
  }

  let observedLive="";
  function syncSidebar(){
    const activeIds=(state.historyTasks||[]).filter(t=>["running","queued"].includes(t.status)).map(t=>t.task_id).sort().join("|");
    if(body.dataset.page==="tasks" && activeIds!==observedLive){
      observedLive=activeIds;
      if(activeIds && innerWidth>=1280 && !body.classList.contains("inspectOpen")){
        body.classList.add("inspectOpen");
        document.querySelector('#inspector [data-pane="monitor"]').click();
      }
    }
    const needCnt=(state.historyTasks||[]).filter(x=>x.status==="waiting_approval"||x.status==="failed").length;
    text("needActionBadge",String(needCnt));
    if($("needActionBtn"))$("needActionBtn").classList.toggle("has-items",needCnt>0);
    renderProjectTree();
    if(body.classList.contains("inspectOpen"))renderMonitorPane();
  }

  // ---------------- 主刷新函数 ----------------
  function refresh(){
    const view=body.dataset.detail==="view", t=view?state.activeTaskData:null;
    const id=t?.task_id||"", m=meta(id);
    const page=body.dataset.page||"tasks";
    $("devOpenTaskBtn").hidden=page!=="workflow";
    if(!view && $("plExtraInput").value)extra(true);

    syncSidebar();

    const title=t?(m.alias||t.original_prompt||"任务详情").slice(0,80):"新任务";
    const folder=t?data.groups.find(g=>g.id===m.group):group();
    text("deskTitle",names[page]??[folder?.name,title].filter(Boolean).join(" / "));
    $("taskMode").setAttribute("aria-pressed",String(page==="tasks"));
    $("modelMode").setAttribute("aria-pressed",String(page==="agents"||page==="workflow"));
    $("organize").hidden=!id||page!=="tasks";
    $("inspect").hidden=page!=="tasks";
    if(page!=="tasks")hide();

    const slots=(t?.envelope?.workflow_snapshot||state.slots||[]).filter(s=>s.enabled!==false);
    text("planHint","");
    text("workflowPreviewBtn",getModeLabel((state.slots||[]).filter(s=>s.enabled!==false)));
    text("plManageStepsBtn","模型工作流安排"+(slots.length?" · "+slots.length:""));

    const delivPod=document.querySelector('#pipelineView [data-flip-id="pl-pod-deliverable"]');
    const hasDeliverable=Boolean(view && t && (t.deliverable || (String(t.status).toLowerCase()==="completed" && t.summary)));
    if(delivPod)delivPod.classList.toggle("desk-has-deliverable",hasDeliverable);

    const contBar=$("deskContinueBar");
    if(contBar)contBar.hidden=!(view && t);

    const changed=id!==current;
    if(changed){
      current=id;logs=[];cursor=0;recordsAutoFollow=true;recordsUnread=0;
      if(recordsBody)recordsBody.textContent="暂无执行记录";
      if(recordsNewBtn)recordsNewBtn.hidden=true;
      window.scrollTo(0,0);
    }

    renderThreadTimeline(t,slots);
    enhanceCodeBlocks($("plDeliverableMarkdown"));

    if(id&&(changed||live.has(t.status)||$("records").dataset.version!==String(t.version)))updateEvents();
    $("records").dataset.version=String(t?.version);

    const signature=JSON.stringify([id,t?.version,t?.step_results?.length,Boolean(t?.deliverable)]);
    if($("outputs").dataset.signature!==signature){
      $("outputs").dataset.signature=signature;
      const cards=[];
      if(t?.deliverable){
        const mainArt=document.createElement("article");mainArt.className="output-step-card output-final-card";
        const head=document.createElement("div");head.className="output-step-head";
        const h=document.createElement("h3");h.textContent="最终成果";
        const btns=document.createElement("div");btns.style.display="flex";btns.style.gap="6px";btns.style.flexWrap="wrap";
        const deskBtn=document.createElement("button");deskBtn.type="button";deskBtn.className="btn-neo btn-neo-soft btn-xs";deskBtn.textContent="存到桌面";
        deskBtn.onclick=()=>saveDeliverableDesktop(id);
        const openBtn=document.createElement("button");openBtn.type="button";openBtn.className="btn-neo btn-neo-soft btn-xs";openBtn.textContent="打开";
        openBtn.onclick=()=>openDeliverableOnPc(id);
        const cpBtn=document.createElement("button");cpBtn.type="button";cpBtn.className="btn-neo btn-neo-soft btn-xs";cpBtn.textContent="复制";
        cpBtn.onclick=async()=>{try{await navigator.clipboard.writeText(t.deliverable);showToast("已复制","success",1600);}catch{}};
        btns.append(deskBtn,openBtn,cpBtn);head.append(h,btns);
        const bodyDiv=document.createElement("div");bodyDiv.innerHTML=renderSimpleMarkdown(t.deliverable);
        enhanceCodeBlocks(bodyDiv);mainArt.append(head,bodyDiv);cards.push(mainArt);
      }
      const outputs=(t?.step_results||[]).map(r=>{
        const article=document.createElement("article");article.className="output-step-card";
        const head=document.createElement("div");head.className="output-step-head";
        const h=document.createElement("h3");h.textContent=slots.find(s=>s.slot_id===r.slot_id)?.role_name||r.slot_id;
        const cp=document.createElement("button");cp.type="button";cp.className="btn-neo btn-neo-soft btn-xs";cp.textContent="复制";
        cp.onclick=async()=>{try{await navigator.clipboard.writeText(r.deliverable||r.summary||"");showToast("已复制","success",1600);}catch{}};
        head.append(h,cp);
        const bodyDiv=document.createElement("div");bodyDiv.innerHTML=renderSimpleMarkdown(r.deliverable||r.summary||"暂无成果");
        enhanceCodeBlocks(bodyDiv);article.append(head,bodyDiv);return article;
      });
      cards.push(...outputs);
      $("outputs").replaceChildren(...(cards.length?cards:[Object.assign(document.createElement("div"),{className:"scan-empty",textContent:"暂无岗位成果"})]));
    }
  }

  body.dataset.detail="edit";
  new MutationObserver(()=>{
    if(body.dataset.page==="settings" && !$("settingsSearchInput").value)selectSettingsCategory(activeSettingsCat);
    refresh();
  }).observe(body,{attributes:true,attributeFilter:["data-page","data-detail"]});

  // 全局阻止 WebView2 默认将拖入的本地文件当作网页打开
  window.addEventListener("dragover",(e)=>{e.preventDefault();});
  window.addEventListener("drop",(e)=>{e.preventDefault();});

  document.addEventListener("keydown",e=>{
    if(e.isComposing||e.keyCode===229)return;
    const hasModal=Boolean(document.querySelector("dialog[open],.modal-backdrop:not(.hidden):not(#mobileRemoteModal)"));
    if(hasModal)return;
    if(e.key==="Escape"){
      const pop=$("workflowPreviewPopover");
      if(pop && !pop.hidden){pop.hidden=true;$("workflowPreviewBtn")?.setAttribute("aria-expanded","false");return;}
      closeSide();hide();
    }
    const k=e.key.toLowerCase();
    // 左侧栏：Ctrl+B 或 Ctrl+Shift+S（ChatGPT / Codex 习惯）
    if((e.ctrlKey&&!e.shiftKey&&!e.altKey&&k==="b") || (e.ctrlKey&&e.shiftKey&&k==="s")){
      e.preventDefault();$("menuDesk").click();return;
    }
    // 右侧栏：Ctrl+J 或 Ctrl+. 或 Ctrl+Alt+B
    if((e.ctrlKey&&!e.shiftKey&&!e.altKey&&(k==="j"||e.key===".")) || (e.ctrlKey&&e.altKey&&k==="b")){
      e.preventDefault();if(!$("inspect").hidden)$("inspect").click();return;
    }
    // 设置：Ctrl+,（桌面应用与 GPT/Codex 通用）
    if(e.ctrlKey&&!e.shiftKey&&!e.altKey&&e.key===","){
      e.preventDefault();
      if(body.dataset.page==="settings")$("settingsBackBtn")?.click();
      else stBtn?.click();
      return;
    }
    if(e.ctrlKey&&!e.shiftKey&&k==="n"){e.preventDefault();$("newTask").click();}
    if(e.ctrlKey&&!e.shiftKey&&k==="k"){
      e.preventDefault();hide();body.classList.remove("compactDesk");
      if(narrow())body.classList.add("sideOpen");
      filterDrawer.classList.add("open");searchToggle.classList.add("active");
      $("plHistorySearch").focus();
    }
    if(e.target===$("plPromptInput")&&e.key==="Enter"&&!e.shiftKey&&!e.repeat){
      e.preventDefault();$("plDispatchBtn").click();
    }
  });

  async function health(){
    try{
      const r=await fetch("/health",{cache:"no-store",signal:AbortSignal.timeout(4000)});
      if(!r.ok)throw Error();
      footDot.dataset.state="ok";footDot.title=volatile?"本机已连接（分组仅本次有效）":"本机已连接";
      text("scHealthText","本机服务连接正常（/health 200 OK）");
    }catch{
      footDot.dataset.state="err";footDot.title="连接中断";
      text("scHealthText","当前无法连接到本机服务，已保留最后一次成功状态。");
    }
  }
  options();health();setInterval(health,15000);refresh();

  return {
    meta,
    refresh,
    syncSidebar,
    closeSide,
    modelBadge,changeAvatar,
    matches:t=>{
      if(Boolean(meta(t.task_id).archived)!==archiveOnly)return false;
      if(needActionOnly && !(t.status==="waiting_approval"||t.status==="failed"))return false;
      return !project.value||(meta(t.task_id).group||"none")===project.value;
    },
    order:rows=>rows.sort((a,b)=>Number(!!meta(b.task_id).pin)-Number(!!meta(a.task_id).pin)),
    created:id=>{
      extra(false);$("plPromptInput").style.height="";drafts.delete(draftKey);
      if(group()){data.items[id]={group:project.value};save();}
      renderProjectTree();
    },
  };
}
