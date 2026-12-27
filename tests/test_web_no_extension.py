import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from app.adapters import web_playwright as web


class WebWithoutExtension(unittest.IsolatedAsyncioTestCase):
    async def test_manual_browser_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web, "DATA_DIR", Path(tmp)), \
                patch.object(web, "system_browsers", return_value=[("msedge",Path("msedge.exe"))]), \
                patch.object(web.subprocess,"Popen") as launch:
            launch.return_value.poll.return_value=None
            adapter=web.WebPlaywrightAdapter({"provider":"chatgpt"})
            profile=adapter._resolve_profile_dir("chatgpt")
            await adapter.account_action()
            argv=launch.call_args.args[0]
            self.assertEqual(argv[-1],"https://chatgpt.com/")
            self.assertIn("--user-data-dir="+str(profile),argv)
            self.assertEqual(web.selected_channel(profile),"msedge")
            await adapter.account_action(automatic=True)
            self.assertIsNone(web.selected_channel(profile))

    @unittest.skipUnless(list(web.system_browsers()),"Windows Chrome/Edge required")
    async def test_local_pages(self):
        real_launch=web.launch_browser
        async def offline(pw,profile,headless):
            self.assertTrue(headless)
            ctx=await real_launch(pw,profile,headless)
            async def handler(route):
                await route.fulfill(content_type="text/html; charset=utf-8",body="""<textarea></textarea>
<button type="submit" aria-label="Send 发送" onclick="if(document.querySelector('textarea').value==='test-input'){document.querySelector('section').insertAdjacentHTML('beforeend',document.querySelector('section').innerHTML.replaceAll('old','new'))}">Send</button>
<section><model-response><div data-message-author-role="assistant"><div class="font-claude-response ds-markdown markdown">old</div></div></model-response></section>""")
            await ctx.route("**/*",handler)
            return ctx
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.object(web,"DATA_DIR",Path(tmp)), \
             patch.object(web,"launch_browser",offline),patch.dict(web.os.environ,{"MOBIRAIL_BROWSER_CLI":str(Path(tmp)/"missing.js")}):
            async def call(provider):
                adapter=web.WebPlaywrightAdapter({"provider":provider,"timeout_sec":12})
                result=await adapter.execute("","test-input")
                return provider,result.ok,result.output,result.error_message
            results=await asyncio.gather(*(call(k) for k in web.WEB_AI_PROVIDERS))
            for item in results:
                print(item,flush=True)
            self.assertTrue(all(ok and text=="new" for _,ok,text,_ in results))
