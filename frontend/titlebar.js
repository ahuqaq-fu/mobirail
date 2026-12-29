function installTitlebar({$,state,apiFetch,showToast,live,openBoard,exportHistoryMarkdown}) {
  const bar=document.createElement("header");
  bar.id="windowBar";
  bar.innerHTML='<strong>MobiRail</strong><nav aria-label="主菜单" role="menubar"></nav><div class="drag-space"></div><div class="caption-buttons" hidden></div>';
  document.body.prepend(bar);
  const nav=bar.querySelector("nav"),drag=bar.querySelector(".drag-space"),controls=bar.lastElementChild;
  const click=id=>()=>$(id).click();
  const page=name=>()=>document.querySelector('button[data-page="'+name+'"]').click();
  const onTasks=fn=>()=>{if(document.body.dataset.page!=="tasks")page("tasks")();fn();};
  const settings=cat=>()=>{
    if(document.body.dataset.page!=="settings")page("settings")();
    $("settingsSearchInput").value="";
    document.querySelector('#settingsNav [data-sc="'+cat+'"]').click();
  };
  const active=()=>document.body.dataset.page==="tasks" && document.body.dataset.detail==="view" && state.activeTaskData?.task_id===state.activeTaskId && !!state.activeTaskId;
  const can=id=>()=>active()&&!$(id).disabled&&!$(id).classList.contains("hidden");
  const edit=cmd=>async()=>{
    if(cmd==="paste"){
      try{document.execCommand("insertText",false,await navigator.clipboard.readText());}
      catch{showToast("请使用 Ctrl+V 粘贴","info");}
    }else document.execCommand(cmd);
  };
  function sidebar(){
    if(innerWidth<960?!document.body.classList.contains("sideOpen"):document.body.classList.contains("compactDesk"))$("menuDesk").click();
  }
  function search(){
    sidebar();
    if(!$("deskFilterDrawer").classList.contains("open"))$("deskSearchToggle").click();
    $("plHistorySearch").focus();
  }
  const changeSize=delta=>()=>{
    const el=$("prefFontSize");
    el.value=delta?Number(el.value)+delta:15;
    el.dispatchEvent(new Event("input"));
  };
  const menus=[
    ["文件",[
      ["新建任务",click("newTask"),"Ctrl+N"],["添加附件",onTasks(click("pickFiles"))],
      ["选择工作区",onTasks(click("workspacePickBtn"))],["导出 Markdown",()=>exportHistoryMarkdown(state.activeTaskId),"",active],
      ["退出 MobiRail",async()=>{if(confirm("退出后后台任务和手机连接会中断，确认退出？"))await apiFetch("/api/system/quit",{method:"POST"});},"",()=>!!window.pywebview?.api?.window_command]
    ]],
    ["编辑",[["撤销",edit("undo"),"Ctrl+Z"],["重做",edit("redo"),"Ctrl+Y"],["剪切",edit("cut"),"Ctrl+X"],["复制",edit("copy"),"Ctrl+C"],["粘贴",edit("paste"),"Ctrl+V"],["全选",edit("selectAll"),"Ctrl+A"],["查找任务",onTasks(search)]]],
    ["视图",[["返回对话",page("tasks")],["切换任务列表",onTasks(click("menuDesk")),"Ctrl+B"],["运行监视",onTasks(click("inspect")),"Ctrl+J"],["横屏总览",onTasks(openBoard)],["已归档",onTasks(()=>{sidebar();$("archiveSwitch").click();})],["放大字体",changeSize(1)],["缩小字体",changeSize(-1)],["默认字号",changeSize(0)]]],
    ["任务",[["工作流与分工",page("workflow")],["整理当前任务",click("organize"),"",active],["批准并继续",click("plApproveBtn"),"",can("plApproveBtn")],["返回上一步",click("plRollbackBtn"),"",can("plRollbackBtn")],["重新发起",click("plRetryBtn"),"",can("plRetryBtn")],["停止任务",click("plStopBtn"),"",()=>active()&&live.has(state.activeTaskData.status)],["刷新列表",click("plRefreshHistoryBtn")]]],
    ["工具",[["模型与执行器",page("agents")],["用量明细",click("headerStats")],["项目分组",settings("projects")],["插件",settings("plugins")],["手机连接",settings("mobile")],["高级设置",settings("advanced")],["设置",settings("general"),"Ctrl+,"]]],
    ["帮助",[["使用说明",()=>alert("输入消息后按 Enter 发送，Shift+Enter 换行。\n选择左侧任务继续对话，Ctrl+N 新建任务。\n在任务菜单中设置分工，在视图菜单中查看运行进度。\n点击成果文件名打开，点击旁边的更多菜单复制或保存。")],["检查更新",click("checkUpdateBtn")],["关于 MobiRail",()=>alert("MobiRail  "+(state.appVersion||"")+"\n本地任务与多模型协作")]]]
  ];
  const popup=document.createElement("div");popup.className="menu-popup";popup.hidden=true;
  popup.setAttribute("role","menu");bar.append(popup);
  let index=-1,origin;
  function close(restore=false){
    if(index<0)return;
    popup.hidden=true;nav.children[index].setAttribute("aria-expanded","false");index=-1;
    if(restore&&origin?.isConnected)origin.focus({preventScroll:true});
  }
  function open(i,keyboard=false){
    if(index<0)origin=document.activeElement;
    close();index=i;
    const trigger=nav.children[i];trigger.setAttribute("aria-expanded","true");
    popup.replaceChildren();
    popup.setAttribute("aria-label",menus[i][0]);
    for(const [label,run,hint,allowed] of menus[i][1]){
      const b=document.createElement("button");b.type="button";b.textContent=label;b.setAttribute("role","menuitem");
      if(hint){const k=document.createElement("kbd");k.textContent=hint;b.append(k);}
      b.disabled=!!allowed&&!allowed();
      b.onclick=async()=>{close(true);try{await run();}catch(err){showToast(err.message||"操作未完成","error");}};
      popup.append(b);
    }
    popup.hidden=false;
    popup.style.left=Math.max(4,Math.min(trigger.getBoundingClientRect().left,innerWidth-popup.offsetWidth-6))+"px";
    if(keyboard)popup.querySelector("button:enabled")?.focus();
  }
  menus.forEach(([label],i)=>{
    const b=document.createElement("button");b.textContent=label;b.type="button";
    b.setAttribute("role","menuitem");b.setAttribute("aria-haspopup","menu");b.setAttribute("aria-expanded","false");
    b.onclick=e=>index===i?close(true):open(i,e.detail===0);
    b.onpointerenter=()=>{if(index>=0&&index!==i)open(i);};
    nav.append(b);
  });
  bar.addEventListener("mousedown",e=>{if(e.target.closest("button"))e.preventDefault();});
  document.addEventListener("pointerdown",e=>{if(!nav.contains(e.target)&&!popup.contains(e.target))close();},true);
  window.addEventListener("blur",()=>close());
  window.addEventListener("resize",()=>close());
  document.addEventListener("keydown",e=>{
    if(e.isComposing)return;
    if(e.key==="F10"&&!e.shiftKey){e.preventDefault();index<0?open(0,true):close(true);return;}
    if(index<0)return;
    const items=[...popup.querySelectorAll("button:enabled")],pos=items.indexOf(document.activeElement);
    if(e.key==="Tab"){close(true);return;}
    if(e.key==="Escape")close(true);
    else if(["ArrowLeft","ArrowRight"].includes(e.key))open((index+(e.key==="ArrowLeft"?-1:1)+menus.length)%menus.length,true);
    else if(["ArrowDown","ArrowUp"].includes(e.key))items[(pos+(e.key==="ArrowDown"?1:-1)+items.length)%items.length]?.focus();
    else return;
    e.preventDefault();e.stopImmediatePropagation();
  },true);
  function native(){
    const call=window.pywebview?.api?.window_command;
    if(!call||!controls.hidden)return;
    controls.hidden=false;
    const sync=async()=>{const max=await call("state");bar.classList.toggle("maximized",max);buttons[1].title=max?"还原":"最大化";buttons[1].setAttribute("aria-label",buttons[1].title);};
    const buttons=["最小化","最大化","关闭"].map((label,i)=>{
      const btn=document.createElement("button");btn.type="button";btn.title=label;btn.setAttribute("aria-label",label);
      btn.onclick=()=>call(["minimize","toggle","hide"][i]);controls.append(btn);return btn;
    });
    drag.ondblclick=()=>call("toggle");
    drag.onmousedown=e=>{if(e.button===0&&e.detail===1)call("drag");};
    for(const edge of ["n","s","e","w","nw","ne","sw","se"]){
      const hit=document.createElement("div");hit.className="edge "+edge;
      hit.onmousedown=e=>{if(!e.button)call(edge);};bar.append(hit);
    }
    window.addEventListener("resize",sync);sync();
  }
  window.addEventListener("pywebviewready",native);native();
}
