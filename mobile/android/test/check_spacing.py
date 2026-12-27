"""Check the visible mobirail screen only. Does not tap, scroll, or log user content."""
import os
import re
import subprocess
import xml.etree.ElementTree as ET

adb = os.environ.get("ADB", "adb")
def shell(*args):
    return subprocess.check_output([adb, *args], env=dict(os.environ, ADB_LIBUSB="1")).decode("utf8")

xml = shell("exec-out", "uiautomator", "dump", "/dev/tty")
tree = ET.fromstring(xml[xml.index("<?xml"):xml.rindex("</hierarchy>")+12])
nodes = [node for node in tree.iter("node") if node.get("package") in ("net.mobirail.mobile","net.mobirail.mobile.preview")]
assert nodes, "Open mobirail first"
dpi = int(re.findall(r"density: (\d+)",shell("shell","wm","density"))[-1])
def px(dp):
    return int(dp*dpi/160)
def bounds(node):
    return list(map(int,re.findall(r"\d+",node.get("bounds"))))
def named(name):
    return [n for n in nodes if n.get("text")==name]
if named("工作流与分工") and named("保存分工"):
    assert not named("↑") and not named("↓")
    assert any(n.get("content-desc","").startswith("长按拖动岗位") for n in nodes)
    for edit in named("编辑"):
        x,y,r,b=bounds(edit)
        if b-y<px(48):continue  # partially scrolled out
        remove=next(n for n in named("移除") if bounds(n)[1]==y)
        assert bounds(remove)[0]-r>=px(8)
    print("PASS workflow controls")
elif named("删除任务记录") and named("再次提问"):
    first,last=sorted([bounds(named(n)[0]) for n in ("删除任务记录","再次提问")],key=lambda b:b[1])
    assert last[1]-first[3]>=px(10)
    print("PASS detail action spacing")
elif named("最近任务"):
    tabs=[bounds(named(n)[-1]) for n in ("任务","工作流","模型","设置")]
    assert all(bottom-top>=px(48) for _,top,_,bottom in tabs)
    print("PASS navigation")
else:
    raise AssertionError("Open tasks, workflow, or a finished task showing both actions")
