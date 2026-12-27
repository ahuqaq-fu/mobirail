const home="http://127.0.0.1:12450/browser-link";
chrome.action.onClicked.addListener(()=>chrome.tabs.create({url:home}));
const sites={
 gemini:["https://gemini.google.com/app",'rich-textarea [contenteditable=true],.ql-editor[contenteditable=true]','model-response'],
 deepseek:["https://chat.deepseek.com/",'textarea#chat-input,textarea[placeholder*="DeepSeek"]','.ds-markdown'],
 claude:["https://claude.ai/new",'[contenteditable=true].ProseMirror,div[contenteditable=true][role=textbox]','.font-claude-response,.font-claude-message'],
 chatgpt:["https://chatgpt.com/",'#prompt-textarea','[data-message-author-role="assistant"]'],
 kimi:["https://www.kimi.com/",'div[contenteditable=true][role=textbox],.chat-input-editor[contenteditable=true],textarea','[class*="markdown"]']
};
const sleep=n=>new Promise(resolve=>setTimeout(resolve,n));
async function sendToSite(spec,text,deadline){
 const wait=n=>new Promise(resolve=>setTimeout(resolve,n));
 const visible=e=>e&&e.getClientRects().length>0;
 const allowed=()=>location.origin===new URL(spec[0]).origin||(spec[0]==="https://www.kimi.com/"&&location.origin==="https://kimi.com");
 const answers=()=>[...document.querySelectorAll(spec[2])].filter(visible);
 for(let i=0;i<28&&Date.now()+5000<deadline;i++){
   if(!allowed())return {error:"navigation"};
   if(/just a moment|请稍候|challenge|access denied/i.test(document.title))return {error:'login'};
   if([...document.querySelectorAll('a,button,[role=button]')].some(e=>visible(e)&&/^(log in|sign in|登录|登录\/注册|立即登录|注册或登录)$/i.test(e.innerText?.trim()))||
      /verify you are human|人机验证|安全验证/i.test(document.body.innerText))return {error:"login"};
   const input=[...document.querySelectorAll(spec[1])].find(visible);
   if(!input){await wait(500);continue}
   if((input.value||input.innerText||"").trim())return {error:"layout"};
   input.focus();
   if(input.tagName==="TEXTAREA"){
     Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(input,text);
     input.dispatchEvent(new Event('input',{bubbles:true}));
   }else if(!document.execCommand('insertText',false,text))return {error:"layout"};
   await wait(550);
   const btn=[...document.querySelectorAll('button[data-testid=send-button],button.send-button,button[aria-label*="发送"],button[aria-label*="Send"],button[type=submit],div[role=button][aria-label*="发送"],[class*="sendButton"]')]
      .find(b=>visible(b)&&!b.disabled&&b.getAttribute("aria-disabled")!=="true"&&(!b.matches('button[type=submit]')||b.closest('form')?.contains(input)||b.matches('[data-testid=send-button]')));
   if(!btn||!allowed()||Date.now()>deadline)return {error:"layout"};
   const before=answers(),url=location.href;
   btn.click();
   let last="",ticks=0;
   while(Date.now()<deadline){
     await wait(950);
     if(!allowed())return {error:"navigation"};
     const rows=answers(),el=rows.at(-1);
     if(rows.length<=before.length||before.includes(el)||el.closest('[data-message-author-role="user"]')||
        [...document.querySelectorAll('[data-testid="stop-button"],button[aria-label*="Stop"],button[aria-label*="停止"],[class*="stopButton"]')].some(visible)){ticks=0;continue}
     const reply=el.innerText.trim();
     if(!reply||reply===text.trim()||/^(error:|activation-log|please sign in)/i.test(reply)){ticks=0;continue}
     ticks=last===reply?ticks+1:0;
     last=reply;
     if(ticks>=4)return {text:reply}
   }
   return {error:"timeout"}
 }
 return {error:"layout"}
}
async function execute({provider,prompt,ttl}){
 const spec=sites[provider];
 if(!Array.isArray(spec)||typeof prompt!=="string"||ttl<6000)return {error:"timeout"};
 const deadline=Date.now()+ttl-1000;
 const tab=await chrome.tabs.create({url:spec[0],active:false});
 for(let i=0;i<65&&Date.now()<deadline;i++){
  await sleep(400);
  const state=await chrome.tabs.get(tab.id);
  if(state.status!=="complete")continue;
  const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:sendToSite,args:[spec,prompt,deadline]});
  if(result?.text)await chrome.tabs.remove(tab.id).catch(()=>{});
  return result||{error:"layout"};
 }
 return {error:"timeout"};
}
chrome.runtime.onMessage.addListener((job,sender,reply)=>{
 if(sender.url!==home||sender.id!==chrome.runtime.id||sender.frameId!==0)return false;
 execute(job).then(reply,()=>reply({error:"navigation"}));return true;
});
