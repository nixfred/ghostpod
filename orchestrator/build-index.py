#!/usr/bin/env python3
"""
Build a self-contained index.html at Docker build time.
Starts ttyd briefly, fetches its built-in HTML (which has CSS/JS inlined),
then injects a mobile toolbar with control key shortcuts and clipboard support.
"""
import os
import re
import subprocess
import time
import urllib.request

proc = subprocess.Popen(
    ["ttyd", "--port", "19999", "true"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)

html = None
deadline = time.monotonic() + 10.0
try:
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:19999/", timeout=1.0) as resp:
                html = resp.read().decode("utf-8")
                break
        except Exception:
            time.sleep(0.1)
    if html is None:
        raise RuntimeError("Timed out waiting for ttyd on 127.0.0.1:19999")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)

toolbar_css = (
    ":root{--toolbar-h:44px;--safe-b:env(safe-area-inset-bottom,0px);--app-h:100%;--kb-offset:0px}"
    "@media(pointer:coarse){:root{--toolbar-h:56px}}"
    "html,body{height:100%;margin:0;padding:0;overflow:hidden;background:#1e1e2e}"
    "#terminal-container{height:calc(var(--app-h) - var(--toolbar-h) - var(--safe-b)) !important}"
    "#toolbar{position:fixed;bottom:var(--kb-offset);left:0;right:0;z-index:9999;"
    "height:calc(var(--toolbar-h) + var(--safe-b));display:flex;align-items:center;"
    "gap:3px;padding:0 5px var(--safe-b);background:#181825;border-top:1px solid #313244;"
    "box-sizing:border-box;touch-action:manipulation}"
    "#toolbar button{background:#313244;color:#cdd6f4;border:none;padding:6px 8px;"
    "border-radius:4px;cursor:pointer;font-size:12px;font-family:monospace;font-weight:600;"
    "flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:clip}"
    "@media(pointer:coarse){#toolbar button{font-size:12px;padding:8px 1px;border-radius:6px}}"
    "#toolbar button:active{background:#45475a}"
    "#toolbar button.accent,#toolbar button.active{background:#89b4fa;color:#1e1e2e}"
    "#toolbar button.warn{background:#f9e2af;color:#1e1e2e}"
    "#pod-badge{display:none;color:#a6adc8;font-family:monospace;font-size:11px;"
    "padding:4px 8px;background:#1e1e2e;border:1px solid #313244;border-radius:4px;"
    "white-space:nowrap;flex:0 0 auto;max-width:160px;overflow:hidden;text-overflow:ellipsis}"
    "@media(min-width:640px){#pod-badge.ready{display:inline-block}}"
    "#reconnect-bar{position:fixed;top:10px;left:50%;transform:translateX(-50%);z-index:10000;"
    "display:none;align-items:center;gap:10px;background:#181825;color:#cdd6f4;"
    "border:1px solid #f38ba8;border-radius:8px;padding:8px 14px;font-family:monospace;"
    "font-size:12px;box-shadow:0 8px 24px rgba(0,0,0,.45);max-width:92vw}"
    "#reconnect-bar.show{display:flex}"
    "#reconnect-bar button{background:#89b4fa;color:#1e1e2e;border:none;border-radius:4px;"
    "padding:4px 10px;font-family:monospace;font-size:12px;font-weight:700;cursor:pointer}"
    # Sel button only shown on touch devices
    "#sel-btn{display:none}"
    "@media(pointer:coarse){#sel-btn{display:block}}"
)

toolbar_html = (
    '<div id="reconnect-bar"><span id="reconnect-msg">Disconnected</span>'
    '<button type="button" onclick="reconnectNow()">Reconnect</button></div>'
    '<div id="toolbar" onmousedown="event.preventDefault()">'
    '<span id="pod-badge" title="Active ghostpod container"></span>'
    '<button id="ctrl-btn" type="button" onclick="toggleCtrl()">Ctrl</button>'
    '<button type="button" onclick="sendKey(\'\\x1b\')">Esc</button>'
    '<button type="button" onclick="sendKey(\'\\x09\')">Tab</button>'
    '<button type="button" onclick="sendKey(\'\\x1b[A\')">↑</button>'
    '<button type="button" onclick="sendKey(\'\\x1b[B\')">↓</button>'
    '<button type="button" onclick="sendKey(\'\\x1b[D\')">←</button>'
    '<button type="button" onclick="sendKey(\'\\x1b[C\')">→</button>'
    '<button id="sel-btn" type="button" onclick="toggleSel()">Sel</button>'
    '<button id="paste-btn" type="button" onclick="pasteClip()" title="Paste from clipboard">Pst</button>'
    '<button type="button" onclick="resetTerm()" title="Reset and redraw terminal">Rst</button>'
    '<button id="new-btn" type="button" onclick="newSession()" title="Start a fresh session container">New</button>'
    "</div>"
)

toolbar_js = (
    "<script>"

    # Send raw control sequences to PTY
    "function sendKey(s){"
    "if(window.term){window.term._core.coreService.triggerDataEvent(s);window.term.focus()}"
    "}"

    # Reset xterm.js state, refit viewport, and send Ctrl-L to trigger a shell/tmux redraw
    "function resetTerm(){"
    "if(!window.term)return;"
    "window.term.reset();"
    "if(window.term.fit)window.term.fit();"
    "window.term._core.coreService.triggerDataEvent('\\x0c');"
    "window.term.focus()"
    "}"

    # Flash a toolbar button briefly to confirm action
    "function _flashBtn(id,bg){"
    "var b=document.getElementById(id);if(!b)return;"
    'b.style.background=bg;b.style.color="#1e1e2e";'
    'setTimeout(function(){b.style.background="";b.style.color="";},550)'
    "}"

    # Paste clipboard text directly into PTY (works cleanly on iOS user gesture)
    "function pasteClip(){"
    "if(!navigator.clipboard||!navigator.clipboard.readText){_flashBtn('paste-btn','#f38ba8');return}"
    "navigator.clipboard.readText().then(function(t){"
    "if(t){sendKey(t);_flashBtn('paste-btn','#a6e3a1')}"
    "else{_flashBtn('paste-btn','#f9e2af')}"
    "}).catch(function(){_flashBtn('paste-btn','#f38ba8')})"
    "}"

    # Double-tap New Session button (drops gp_persist container and reloads fresh)
    "var _newArm=null;"
    "function newSession(){"
    'var b=document.getElementById("new-btn");'
    "if(!_newArm){"
    'b.classList.add("warn");b.textContent="New?";'
    "_newArm=setTimeout(function(){"
    '_newArm=null;b.classList.remove("warn");b.textContent="New";'
    "},3000);"
    "return"
    "}"
    "clearTimeout(_newArm);_newArm=null;"
    "window.__gpIntentionalReset=true;"
    'b.textContent="...";'
    'fetch("/api/session/reset",{method:"POST",credentials:"same-origin"})'
    ".finally(function(){window.location.reload()})"
    "}"

    # Fetch and display the active pod hostname in the toolbar badge
    "function _refreshPodBadge(){"
    'fetch("/api/session",{credentials:"same-origin",cache:"no-store"})'
    ".then(function(r){return r.ok?r.json():null})"
    ".then(function(d){"
    "if(!d||!d.name)return;"
    'var el=document.getElementById("pod-badge");'
    "if(!el)return;"
    "el.textContent=d.name;"
    'el.classList.add("ready");'
    'document.title=d.name+" - ghostpod";'
    "}).catch(function(){})"
    "}"

    # Auto-reconnect banner + exponential backoff when /ws drops unexpectedly
    "var _rcTimer=null,_rcCountTimer=null,_rcDelay=1500;"
    "function _hideReconnect(){"
    "clearTimeout(_rcTimer);clearInterval(_rcCountTimer);_rcTimer=null;_rcCountTimer=null;_rcDelay=1500;"
    'var bar=document.getElementById("reconnect-bar");if(bar)bar.classList.remove("show");'
    "}"
    "function reconnectNow(){"
    "clearTimeout(_rcTimer);clearInterval(_rcCountTimer);"
    'var msg=document.getElementById("reconnect-msg");if(msg)msg.textContent="Reconnecting...";'
    'fetch("/healthz",{cache:"no-store"}).then(function(r){'
    "if(r.ok){window.location.reload()}else{_scheduleReconnect()}"
    "}).catch(function(){_scheduleReconnect()})"
    "}"
    "function _scheduleReconnect(){"
    "if(window.__gpIntentionalReset)return;"
    'var bar=document.getElementById("reconnect-bar");'
    'var msg=document.getElementById("reconnect-msg");'
    "if(bar)bar.classList.add('show');"
    "var sec=Math.max(1,Math.round(_rcDelay/1000));"
    "var left=sec;"
    "if(msg)msg.textContent='Disconnected - reconnecting in '+left+'s';"
    "clearInterval(_rcCountTimer);"
    "_rcCountTimer=setInterval(function(){"
    "left=Math.max(0,left-1);"
    "if(msg&&left>0)msg.textContent='Disconnected - reconnecting in '+left+'s';"
    "},1000);"
    "clearTimeout(_rcTimer);"
    "_rcTimer=setTimeout(reconnectNow,_rcDelay);"
    "_rcDelay=Math.min(10000,Math.round(_rcDelay*1.7));"
    "}"
    "window.__gpOnWsOpen=function(){_hideReconnect();setTimeout(_refreshPodBadge,400);};"
    "window.__gpOnWsClose=function(){_scheduleReconnect();};"
    'window.addEventListener("online",function(){'
    'var bar=document.getElementById("reconnect-bar");'
    'if(bar&&bar.classList.contains("show"))reconnectNow();'
    "});"
    'document.addEventListener("visibilitychange",function(){'
    'if(!document.hidden){var bar=document.getElementById("reconnect-bar");'
    'if(bar&&bar.classList.contains("show"))reconnectNow();}'
    "});"

    # Sticky Ctrl modifier — tap Ctrl (turns blue), then tap any key to send Ctrl+key
    "var _ctrlPending=false;"
    "function toggleCtrl(){"
    "_ctrlPending=!_ctrlPending;"
    'document.getElementById("ctrl-btn").classList.toggle("active",_ctrlPending);'
    "if(window.term)window.term.focus()"
    "}"
    "function _ctrlByte(ch){"
    "if(!ch||ch.length!==1)return 0;"
    "var u=ch.toUpperCase().charCodeAt(0);"
    "if(u>=65&&u<=90)return u-64;"
    'var extra={"[":27,"\\\\":28,"]":29,"^":30,"_":31};'
    "return extra[ch]||0"
    "}"
    "function _consumeCtrl(ch,e){"
    "var code=_ctrlByte(ch);"
    "if(!code)return false;"
    "_ctrlPending=false;"
    'document.getElementById("ctrl-btn").classList.remove("active");'
    "e.preventDefault();e.stopImmediatePropagation();"
    "if(window.term)window.term._core.coreService.triggerDataEvent(String.fromCharCode(code));"
    "return true"
    "}"

    # Desktop clipboard fallback via temporary textarea
    "function _clipWrite(s){"
    'if(navigator.clipboard&&navigator.clipboard.writeText){'
    "navigator.clipboard.writeText(s).catch(function(){_clipExecCopy(s)});"
    "return"
    "}"
    "_clipExecCopy(s)"
    "}"
    "function _clipExecCopy(s){"
    'var ta=document.createElement("textarea");'
    'ta.value=s;ta.style.cssText="position:fixed;top:0;left:0;opacity:0;pointer-events:none";'
    "document.body.appendChild(ta);ta.focus();ta.select();"
    'document.execCommand("copy");document.body.removeChild(ta)'
    "}"

    # Mobile selection mode — uses term.select(col, row, length) driven by touch
    # events since xterm.js has no native touch selection.
    # navigator.clipboard.writeText() is used on touchend (valid iOS user gesture).
    "var _selMode=false,_selStart=null;"
    "function toggleSel(){"
    "_selMode=!_selMode;"
    'document.getElementById("sel-btn").classList.toggle("active",_selMode);'
    "if(!_selMode&&window.term)window.term.clearSelection();"
    "if(window.term)window.term.focus()"
    "}"

    # Convert a Touch to terminal {col, row}
    "function _getCell(touch){"
    'var el=document.querySelector(".xterm-screen");'
    "if(!el||!window.term)return null;"
    "var r=el.getBoundingClientRect();"
    "var cw=r.width/window.term.cols;"
    "var ch=r.height/window.term.rows;"
    "var col=Math.floor((touch.clientX-r.left)/cw);"
    "var row=Math.floor((touch.clientY-r.top)/ch)+window.term.buffer.active.viewportY;"
    "return{col:Math.max(0,Math.min(col,window.term.cols-1)),row:Math.max(0,row)}"
    "}"

    'document.addEventListener("touchstart",function(e){'
    "if(!_selMode)return;"
    'if(e.target.closest("#toolbar"))return;'
    "e.preventDefault();"
    "_selStart=_getCell(e.touches[0])"
    "},{passive:false});"

    'document.addEventListener("touchmove",function(e){'
    "if(!_selMode||!_selStart||!window.term)return;"
    'if(e.target.closest("#toolbar"))return;'
    "e.preventDefault();"
    "var cur=_getCell(e.touches[0]);"
    "if(!cur)return;"
    "var s0=_selStart.row*window.term.cols+_selStart.col;"
    "var s1=cur.row*window.term.cols+cur.col;"
    "if(s1>=s0)window.term.select(_selStart.col,_selStart.row,s1-s0+1);"
    "else window.term.select(cur.col,cur.row,s0-s1+1)"
    "},{passive:false});"

    # touchend: copy via navigator.clipboard (valid iOS user gesture)
    'document.addEventListener("touchend",function(){'
    "if(!_selMode||!window.term)return;"
    "_selStart=null;"
    "var text=window.term.getSelection();"
    "if(!text)return;"
    'navigator.clipboard.writeText(text).catch(function(e){console.error("copy:",e)});'
    'var b=document.getElementById("sel-btn");'
    'b.style.background="#a6e3a1";b.style.color="#1e1e2e";'
    'setTimeout(function(){b.style.background="";b.style.color="";},600)'
    "});"

    # Sticky Ctrl: intercept physical keys on keydown AND mobile soft keyboards on beforeinput
    'document.addEventListener("keydown",function(e){'
    "if(!_ctrlPending)return;"
    "if(e.key.length!==1)return;"
    "_consumeCtrl(e.key,e)"
    "},true);"

    'document.addEventListener("beforeinput",function(e){'
    "if(!_ctrlPending)return;"
    "if(!e.data||e.data.length!==1)return;"
    "_consumeCtrl(e.data,e)"
    "},true);"

    # Cmd+C: copy xterm.js selection to clipboard (desktop)
    "var _tw=setInterval(function(){"
    "if(window.term){"
    "clearInterval(_tw);"
    "window.term.attachCustomKeyEventHandler(function(e){"
    'if(e.type==="keydown"&&e.metaKey&&(e.key==="c"||e.key==="C")){'
    "var s=window.term.getSelection();"
    "if(s){_clipWrite(s);window.term.clearSelection();return false}"
    "}"
    "return true"
    "})"
    "}"
    "},200);"

    # Keep toolbar and terminal sized cleanly above the soft keyboard on iOS via CSS vars
    "if(window.visualViewport){"
    "var _fitTimer=null;"
    "function _reposition(){"
    "var vvh=window.visualViewport.height;"
    "var offset=Math.max(0,window.innerHeight-window.visualViewport.offsetTop-vvh);"
    "var root=document.documentElement.style;"
    'root.setProperty("--app-h",vvh+"px");'
    'root.setProperty("--kb-offset",offset+"px");'
    'if(offset>20)root.setProperty("--safe-b","0px");'
    'else root.removeProperty("--safe-b");'
    "clearTimeout(_fitTimer);"
    "_fitTimer=setTimeout(function(){if(window.term&&window.term.fit)window.term.fit()},60);"
    "}"
    'window.visualViewport.addEventListener("resize",_reposition);'
    'window.visualViewport.addEventListener("scroll",_reposition);'
    'window.addEventListener("orientationchange",function(){setTimeout(_reposition,150)});'
    'window.addEventListener("load",_reposition);'
    "}"

    "</script>"
)

viewport = (
    '<meta name="viewport" '
    'content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">'
)
if re.search(r'<meta\s+name="viewport"[^>]*>', html, re.IGNORECASE):
    html = re.sub(r'<meta\s+name="viewport"[^>]*>', viewport, html, count=1, flags=re.IGNORECASE)
else:
    html = html.replace('<meta charset="UTF-8">', '<meta charset="UTF-8">' + viewport, 1)

html = re.sub(r"<title>.*?</title>", "<title>ghostpod</title>", html, count=1, flags=re.IGNORECASE)

ws_hook = (
    "<script>(function(){"
    "var OrigWS=window.WebSocket;"
    "if(!OrigWS)return;"
    "function WrappedWS(url,protocols){"
    "var ws=protocols!==undefined?new OrigWS(url,protocols):new OrigWS(url);"
    'if(typeof url==="string"&&url.indexOf("/ws")!==-1){'
    'ws.addEventListener("open",function(){if(window.__gpOnWsOpen)window.__gpOnWsOpen()});'
    'ws.addEventListener("close",function(){if(window.__gpOnWsClose)window.__gpOnWsClose()});'
    "}"
    "return ws"
    "}"
    "WrappedWS.prototype=OrigWS.prototype;"
    "WrappedWS.CONNECTING=OrigWS.CONNECTING;"
    "WrappedWS.OPEN=OrigWS.OPEN;"
    "WrappedWS.CLOSING=OrigWS.CLOSING;"
    "WrappedWS.CLOSED=OrigWS.CLOSED;"
    "window.WebSocket=WrappedWS;"
    "})();</script>"
)

apple_icon = '<link rel="apple-touch-icon" href="/apple-touch-icon.png">'
if "apple-touch-icon" not in html:
    html = html.replace("</head>", apple_icon + ws_hook + "</head>", 1)
else:
    html = html.replace("</head>", ws_hook + "</head>", 1)

html = html.replace("</style>", toolbar_css + "</style>", 1)
html = html.replace("</body>", toolbar_html + toolbar_js + "</body>", 1)

os.makedirs("/opt/ttyd", exist_ok=True)
with open("/opt/ttyd/index.html", "w", encoding="utf-8") as f:
    f.write(html)

print(f"Built /opt/ttyd/index.html ({len(html):,} bytes)")
