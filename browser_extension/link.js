(()=>{
 if(location.origin!=="http://127.0.0.1:12450"||location.pathname!=="/browser-link"||window!==top)return;
 const key=document.querySelector("main")?.dataset.link;
 if(!key)return;
 const on=document.getElementById("on"),off=document.getElementById("off"),status=document.getElementById("status");
 let lease="",timer,pending=false;
 async function request(op,data={}){
   const r=await fetch("/browser-link/"+op,{method:"POST",headers:{"Content-Type":"application/json","X-MobiRail-Link":key},body:JSON.stringify({...data,lease})});
   if(!r.ok)throw Error(r.status===409?"另一个浏览器已连接，请先断开":"本机连接失效，请刷新后重新连接");
   return r.json();
 }
 function stop(msg){clearInterval(timer);lease="";on.hidden=false;on.disabled=false;off.hidden=true;status.textContent=msg}
 async function dispatch(job){
   const token=lease;
   status.textContent="正在调用 "+job.provider+"，请勿切换该标签内的对话。";
   let reply;
   try{reply=await chrome.runtime.sendMessage(job)}catch{}
   if(lease!==token)return;
   try{
     await request("answer",{id:job.id,text:reply?.text||"",error:reply?.error||(!reply?.text?"layout":"")});
     status.textContent=reply?.text?"已收到网站回复":"未收到有效回复，请检查登录或验证页面";
   }catch(e){stop(e.message)}
 }
 async function poll(){
   if(!lease||pending)return;
   pending=true;
   try{const job=await request("poll");if(job.id&&lease)dispatch(job)}
   catch(e){stop(e.message)}finally{pending=false}
 }
 on.onclick=async e=>{
   if(!e.isTrusted)return;
   on.disabled=true;
   try{lease=(await request("connect")).lease;on.hidden=true;off.hidden=false;status.textContent="已连接 · 请保持本页打开";timer=setInterval(poll,1600);poll()}
   catch(err){stop(err.message)}
 };
 off.onclick=async()=>{try{await request("off")}finally{stop("已断开。已发送的请求无法撤回。")}};
 stop("已检测到扩展。请确认此浏览器登录的是你需要的账号。");
})();
