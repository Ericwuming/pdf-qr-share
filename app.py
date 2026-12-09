# -*- coding: utf-8 -*-
"""
PDF 在线分享服务（参考 MaiPDF 模式）
- 上传 PDF 到服务器，生成固定公网短链与二维码
- 可设置有效期、最大打开次数、扫码统计
- 单端口 HTTP 服务，数据用 JSON 文件存储，适合云沙箱部署
"""
import os
import re
import io
import json
import uuid
import time
import html
import datetime
import threading
import urllib.parse
import urllib.request
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import qrcode

# ---------------------------------------------------------------- 云部署配置
# 发布沙箱会改写 Host 且所有请求需带 sharecode 才能通过平台鉴权。
# 这里固定公网域名，并让所有生成的分享链接/二维码自动附带分享码。
# 可用环境变量覆盖：迁移到自有域名/隧道时无需改代码。
# SELF_HOSTED=1 表示独立部署（Render / 自有主机 / 隧道），此时不写死平台域名和访问码。
SELF_HOSTED = os.environ.get("SELF_HOSTED", "") == "1"
PUBLIC_BASE = os.environ.get(
    "PUBLIC_BASE", "" if SELF_HOSTED else "https://pdf-qr-share-72522.app.workbuddy.host").rstrip("/")
# 隧道/独立部署没有平台访问码，设为空字符串即可。
SHARECODE = os.environ.get("SHARECODE", "" if SELF_HOSTED else "4O74FNXSJC")


def attach_sharecode(url):
    """给公网链接附上平台访问码，保证别人扫码能打开。"""
    if SHARECODE and "sharecode=" not in url:
        return url + ("&" if "?" in url else "?") + "sharecode=" + SHARECODE
    return url


# ---------------------------------------------------------------- 路径
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
FILES_DIR = os.path.join(DATA_DIR, "files")
LINKS_JSON = os.path.join(DATA_DIR, "links.json")
for d in (DATA_DIR, FILES_DIR):
    os.makedirs(d, exist_ok=True)

LOCK = threading.RLock()

# 有效期选项（秒）
DURATION_OPTIONS = {
    "1h": 3600, "3h": 3 * 3600, "24h": 24 * 3600,
    "5d": 5 * 86400, "30d": 30 * 86400, "0": 0,
}


def load_links():
    with LOCK:
        try:
            with open(LINKS_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []


def save_links(links):
    with LOCK:
        with open(LINKS_JSON, "w", encoding="utf-8") as f:
            json.dump(links, f, ensure_ascii=False, indent=2)


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def link_status(link):
    if not link.get("enabled", True):
        return "已停用", False
    exp = link.get("expires_at")
    if exp:
        try:
            if datetime.datetime.now() > datetime.datetime.fromisoformat(exp):
                return "已过期", False
        except Exception:
            pass
    limit = int(link.get("max_views", 0) or 0)
    if limit > 0 and int(link.get("views", 0)) >= limit:
        return "已达上限", False
    return "有效", True


# ---------------------------------------------------------------- 页面
STYLE = """
<style>
*{box-sizing:border-box}body{font-family:-apple-system,"Microsoft YaHei",sans-serif;
background:#f4f6fa;color:#1f2937;margin:0;padding:24px}
.wrap{max-width:920px;margin:0 auto}h1{font-size:24px;margin:0 0 6px}
.sub{color:#6b7280;margin:0 0 22px;font-size:14px}
.card{background:#fff;border-radius:14px;padding:24px;margin-bottom:18px;
box-shadow:0 2px 14px rgba(0,0,0,.06)}
label{display:block;font-weight:600;margin:14px 0 6px;font-size:14px}
input[type=text],input[type=number],input[type=file],select{width:100%;padding:10px 12px;
border:1px solid #d1d5db;border-radius:8px;font-size:14px}
button{background:#2563eb;color:#fff;border:0;border-radius:8px;padding:11px 20px;
font-size:15px;cursor:pointer;font-weight:600}
button:hover{background:#1d4ed8}button.ghost{background:#eef2ff;color:#3730a3}
.row{display:flex;gap:14px;flex-wrap:wrap}.row>div{flex:1;min-width:180px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #e5e7eb}
th{background:#f9fafb;color:#374151}
a{color:#2563eb;word-break:break-all}
.qr{text-align:center}.qr img{border:1px solid #e5e7eb;border-radius:8px;max-width:240px}
.msg{padding:10px 12px;border-radius:8px;background:#ecfdf5;color:#065f46;margin:10px 0}
.warn{background:#fffbeb;color:#92400e}
code{background:#f3f4f6;padding:2px 6px;border-radius:4px}
</style>
"""


def page(title, body):
    return ("<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title>%s</head><body><div class='wrap'>%s</div></body></html>"
            % (html.escape(title), STYLE, body)).encode("utf-8")


def index_page(base):
    body = """
<h1>PDF 在线分享</h1>
<p class='sub'>上传 PDF，生成可设置有效期与打开次数的链接和二维码</p>
<div class='card'>
<form action='/upload' method='post' enctype='multipart/form-data'>
<label>选择 PDF 文件</label>
<input type='file' name='pdf' accept='application/pdf,.pdf' required>
<div class='row'>
  <div><label>可打开次数（0 = 不限）</label>
    <input type='number' name='max_views' value='0' min='0'></div>
  <div><label>有效期</label>
    <select name='duration'>
      <option value='1h'>1 小时</option><option value='3h'>3 小时</option>
      <option value='24h' selected>24 小时</option><option value='5d'>5 天</option>
      <option value='30d'>30 天</option><option value='0'>无限期</option>
    </select></div>
</div>
<label>防护模式</label>
<select name='protect'>
  <option value='open'>开放打印和下载（无限制）</option>
  <option value='protect' selected>标准防护（仅在线阅读，禁止下载）</option>
  <option value='fence'>FenceView 防截图（栅栏水印）</option>
  <option value='download'>强制下载（不能在线看）</option>
</select>
<label style='display:flex;align-items:center;gap:8px;font-weight:400'>
  <input type='checkbox' name='watermark' value='1' checked style='width:auto'>
  动态水印（访客 IP + 时间，防截图传播）
</label>
<label>自定义水印文字（可选，会显示在每页水印中）</label>
<input type='text' name='watermark_text' maxlength='80' placeholder='例如：仅限内部使用 · 禁止外传'>
<p style='margin-top:20px'><button type='submit'>上传并生成二维码</button></p>
</form>
</div>
<div class='card'>
<h3>管理已分享的 PDF</h3>
<p><a href='/admin'>打开管理后台 →</a></p>
</div>
"""
    return page("PDF 在线分享", body)


def result_page(share_url, link_id, qr_url, admin_url):
    body = """
<h1>生成成功</h1>
<p class='sub'>把二维码发给别人，扫码即可查看 PDF</p>
<div class='card qr'><img src='%s' alt='二维码'></div>
<div class='card'>
<label>分享链接</label>
<p><a href='%s'>%s</a></p>
<label>管理链接（请妥善保存，用于修改设置/查看统计）</label>
<p><a href='%s'>%s</a></p>
<p><button class='ghost' onclick="window.location.href='/admin'">返回管理后台</button></p>
</div>
""" % (html.escape(qr_url), html.escape(share_url), html.escape(share_url),
       html.escape(admin_url), html.escape(admin_url))
    return page("生成成功", body)


def admin_page(base):
    links = load_links()
    rows = []
    for lk in links:
        status, _ = link_status(lk)
        exp = lk.get("expires_at") or "无限期"
        prot = {"open": "开放下载", "protect": "标准防护", "fence": "防截图",
                "download": "强制下载", "inline": "开放下载"}.get(lk.get("protect"), "标准防护")
        wm = " · 水印" if lk.get("watermark") else ""
        share_disp = lk.get("short_url") or attach_sharecode("%s/s/%s" % (base, lk["id"]))
        rows.append(
            "<tr><td>%s</td><td><a href='%s'>%s</a></td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td>%s%s</td><td><a href='/qr/%s.png'>二维码</a> · "
            "<a href='/admin/%s'>详情</a></td></tr>"
            % (html.escape(lk.get("name", "")), html.escape(share_disp), html.escape(share_disp),
               lk.get("views", 0), lk.get("max_views", 0) or "不限",
               html.escape(exp), status, html.escape(prot), wm, lk["id"], lk["id"]))
    body = """
<h1>管理后台</h1>
<p class='sub'>共 %d 个分享链接 · <a href='/'>新建分享</a></p>
<div class='card'>
<table><thead><tr><th>文件名</th><th>分享链接</th><th>已看</th><th>上限</th>
<th>到期</th><th>状态</th><th>防护</th><th>操作</th></tr></thead><tbody>%s</tbody></table>
</div>
""" % (len(links), "".join(rows) or "<tr><td colspan='8'>暂无记录</td></tr>")
    return page("管理后台", body)


def detail_page(link, base):
    logs = link.get("logs", [])
    log_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td></tr>"
        % (html.escape(x.get("time", "")), html.escape(x.get("ip", "")),
           html.escape(x.get("ua", "")))
        for x in reversed(logs[-100:])
    ) or "<tr><td colspan='3'>暂无访问记录</td></tr>"
    cur_protect = link.get("protect", "protect")
    pm = {"open": "开放打印和下载", "protect": "标准防护（禁下载）",
          "fence": "FenceView 防截图", "download": "强制下载"}
    prot_opts = "".join(
        "<option value='%s'%s>%s</option>" % (v, " selected" if v == cur_protect else "", label)
        for v, label in pm.items())
    wm_checked = " checked" if link.get("watermark", False) else ""
    share_disp = link.get("short_url") or attach_sharecode("%s/s/%s" % (base, link["id"]))
    body = """
<h1>链接详情</h1>
<p class='sub'><a href='/admin'>← 返回管理后台</a></p>
<div class='card qr'><img src='/qr/%s.png' alt='二维码'></div>
<div class='card'>
<label>分享链接</label><p><a href='%s'>%s</a></p>
<p>已打开 <strong>%d</strong> 次 / 上限 %s · 状态：%s</p>
<form action='/api/update/%s' method='post'>
<div class='row'>
 <div><label>最大打开次数（0=不限）</label><input type='number' name='max_views' value='%d' min='0'></div>
 <div><label>有效期</label><select name='duration'>
   <option value='keep'>保持不变</option>
   <option value='1h'>1 小时</option><option value='3h'>3 小时</option>
   <option value='24h'>24 小时</option><option value='5d'>5 天</option>
   <option value='30d'>30 天</option><option value='0'>无限期</option>
 </select></div>
</div>
<label>防护模式</label><select name='protect'>__PROT__</select>
<label style='display:flex;align-items:center;gap:8px;font-weight:400'>
  <input type='checkbox' name='watermark' value='1' style='width:auto'__WMCHK__>
  动态水印（自定义文字 + 访客 IP + 时间）
</label>
<label>自定义水印文字（可选）</label>
<input type='text' name='watermark_text' maxlength='80' value='__WMTEXT__' placeholder='例如：仅限内部使用 · 禁止外传'>
<p style='margin-top:16px'><button type='submit'>保存设置</button></p>
</form>
<form action='/api/delete/%s' method='post' onsubmit="return confirm('确认删除？');">
<p><button class='ghost' type='submit'>删除这个分享</button></p></form>
</div>
<div class='card'>
<h3>访问记录</h3>
<table><thead><tr><th>时间</th><th>IP</th><th>浏览器</th></tr></thead>
<tbody>%s</tbody></table>
</div>
""" % (link["id"], html.escape(share_disp), html.escape(share_disp),
       link.get("views", 0), link.get("max_views", 0) or "不限",
       link_status(link)[0], link["id"], int(link.get("max_views", 0) or 0),
       link["id"], log_rows)
    body = (body.replace("__PROT__", prot_opts)
                .replace("__WMCHK__", wm_checked)
                .replace("__WMTEXT__", html.escape(link.get("watermark_text", ""), quote=True)))
    return page("链接详情", body)


def reader_page(lid, name, protect="open", watermark=False, viewer_ip="", watermark_text=""):
    """PDF 在线阅读器：用 pdf.js 在浏览器内渲染，手机扫码可直接在线看。

    protect: open=允许下载 / protect=标准防护(禁下载) / fence=栅栏防截图 / download=强制下载
    watermark: 动态水印，平铺显示自定义文字 + 访客 IP 与时间
    watermark_text: 自定义水印文字
    """
    allow_download = protect == "open"
    fence = protect == "fence"
    tpl = r"""<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>在线阅读 - __NAME__</title>
<script src='https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js'></script>
<style>
*{box-sizing:border-box}body{margin:0;background:#4a4a4a;font-family:-apple-system,"Microsoft YaHei",sans-serif}
#bar{position:sticky;top:0;z-index:9;background:#1f2937;color:#fff;padding:10px 14px;
display:flex;align-items:center;gap:10px;flex-wrap:wrap;box-shadow:0 2px 8px rgba(0,0,0,.3)}
#bar .title{font-size:14px;flex:1;min-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#bar button{background:#374151;color:#fff;border:1px solid #4b5563;border-radius:6px;
padding:6px 12px;font-size:13px;cursor:pointer}
#bar button:hover{background:#4b5563}
#bar a{color:#93c5fd;text-decoration:none;font-size:13px;padding:6px 8px}
#stage{padding:16px 8px;display:flex;flex-direction:column;align-items:center;gap:14px}
.page{background:#fff;box-shadow:0 2px 12px rgba(0,0,0,.35);line-height:0;width:100%;max-width:1000px;min-height:80px;
position:relative;overflow:hidden}
.page canvas{width:100%;height:auto;display:block}
.page.loading{background:repeating-linear-gradient(45deg,#f3f4f6,#f3f4f6 10px,#e5e7eb 10px,#e5e7eb 20px)}
#tip{color:#e5e7eb;text-align:center;font-size:13px;padding:6px}
.wm{position:absolute;inset:0;pointer-events:none;z-index:2;overflow:hidden}
.wm .txt{position:absolute;white-space:nowrap;color:rgba(180,30,30,.16);font-size:15px;font-weight:700;
transform:rotate(-30deg);letter-spacing:1px}
/* FenceView：竖栅栏半透明条 */
.fence{position:absolute;inset:0;pointer-events:none;z-index:2;
background:repeating-linear-gradient(90deg,rgba(120,0,0,.10) 0px,rgba(120,0,0,.10) 3px,transparent 3px,transparent 42px)}
.fence::after{content:'';position:absolute;inset:0;
background:repeating-linear-gradient(90deg,transparent 0px,transparent 21px,rgba(200,0,0,.05) 21px,rgba(200,0,0,.05) 24px)}
/* 禁止选择/长按保存 */
.nosel{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
.nosel canvas{pointer-events:none}
</style></head><body>
<div id='bar'>
  <span class='title'>__NAME__</span>
  <button id='zoomOut'>−</button><span id='pct' style='font-size:12px;width:42px;text-align:center'>100%</span><button id='zoomIn'>＋</button>
  __DOWNLOAD__
</div>
<div id='tip'>共 <span id='total'>-</span> 页 · 上下滑动翻页__HINT__</div>
<div id='stage'></div>
<script>
pdfjsLib.GlobalWorkerOptions.workerSrc='https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js';
var pdfDoc=null, scale=1.0, url='/file/__LID__';
var stage=document.getElementById('stage');
var WM=__WM__, WMTEXT=__WMTEXT__, FENCE=__FENCE__;
pdfjsLib.getDocument(url).promise.then(function(doc){
  pdfDoc=doc; document.getElementById('total').textContent=doc.numPages;
  var pages=[];
  for(var i=1;i<=doc.numPages;i++){
    var d=document.createElement('div'); d.className='page loading __NOSEL__';
    d.dataset.n=i; stage.appendChild(d); pages.push(d);
  }
  var io=new IntersectionObserver(function(entries){
    entries.forEach(function(e){
      if(e.isIntersecting){ renderPage(e.target); io.unobserve(e.target); }
    });
  },{rootMargin:'400px'});
  pages.forEach(function(p){ io.observe(p); });
}).catch(function(err){
  stage.innerHTML='<div style="color:#fff;padding:40px;text-align:center">PDF 加载失败：'+err+'</div>';
});
function renderPage(el){
  var n=parseInt(el.dataset.n);
  pdfDoc.getPage(n).then(function(page){
    var vp=page.getViewport({scale:scale});
    var c=document.createElement('canvas');
    var dpr=Math.min(window.devicePixelRatio||1,2);
    c.width=vp.width*dpr; c.height=vp.height*dpr;
    c.style.width=vp.width+'px'; c.style.height=vp.height+'px';
    var ctx=c.getContext('2d');
    page.render({canvasContext:ctx,viewport:vp,transform:dpr!==1?[dpr,0,0,dpr,0,0]:null}).promise.then(function(){
      el.innerHTML=''; el.appendChild(c);
      if(FENCE){ var f=document.createElement('div'); f.className='fence'; el.appendChild(f); }
      if(WM){
        var w=document.createElement('div'); w.className='wm';
        var stamp=WMTEXT+' '+new Date().toLocaleString('zh-CN');
        for(var y=-40;y<el.clientHeight+40;y+=120){
          for(var x=-40;x<el.clientWidth+40;x+=260){
            var s=document.createElement('div'); s.className='txt';
            s.style.left=x+'px'; s.style.top=y+'px'; s.textContent=stamp;
            w.appendChild(s);
          }
        }
        el.appendChild(w);
      }
      el.classList.remove('loading');
    });
  });
}
function rerenderAll(){ document.querySelectorAll('.page').forEach(function(el){ renderPage(el); }); }
document.getElementById('zoomIn').onclick=function(){ scale=Math.min(scale+0.25,3); document.getElementById('pct').textContent=Math.round(scale*100)+'%'; rerenderAll(); };
document.getElementById('zoomOut').onclick=function(){ scale=Math.max(scale-0.25,0.5); document.getElementById('pct').textContent=Math.round(scale*100)+'%'; rerenderAll(); };
</script></body></html>"""
    dl = ("<a id='dl' href='/file/%s?download=1'>下载</a>" % lid) if allow_download else ""
    hint = " · 已启用防截图保护" if (fence or not allow_download) else ""
    parts = []
    if watermark_text:
        parts.append(watermark_text)
    if viewer_ip:
        parts.append("访客 %s" % viewer_ip)
    stamp = " · ".join(parts) if parts else "受保护文档"
    return (tpl.replace("__NAME__", html.escape(name))
               .replace("__LID__", lid)
               .replace("__DOWNLOAD__", dl)
               .replace("__HINT__", hint)
               .replace("__NOSEL__", "nosel" if (fence or not allow_download) else "")
               .replace("__WM__", "true" if watermark else "false")
               .replace("__WMTEXT__", json.dumps(stamp, ensure_ascii=False))
               .replace("__FENCE__", "true" if fence else "false")
               .encode("utf-8"))


def message_page(title, desc, ok=True, icon=None):
    color = "#065f46" if ok else "#b91c1c"
    bg = "#ecfdf5" if ok else "#fef2f2"
    icon = icon or ("✅" if ok else "🔒")
    body = ("<div class='card' style='text-align:center'><div style='font-size:44px'>%s</div>"
            "<h1>%s</h1><p style='color:%s'>%s</p></div>" % (icon, html.escape(title), color, html.escape(desc)))
    return page(title, body)


# ---------------------------------------------------------------- 工具
def parse_multipart(body, content_type):
    """用 email 模块解析 multipart/form-data，避免第三方依赖。"""
    fake = b"Content-Type: " + content_type.encode("latin1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    msg = BytesParser(policy=email_policy).parsebytes(fake)
    fields, files = {}, {}
    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            data = part.get_payload(decode=True)
            if name and filename:
                files[name] = (filename, data or b"")
            elif name:
                fields[name] = (data or b"").decode("utf-8", "ignore")
    return fields, files


def qr_png(url):
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M,
                       box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def shorten_url(long_url):
    """生成第三方短链，避免二维码/分享链接里出现平台域名。

    首选 url.asia（302 直接跳转、无预览页、无广告，支持自定义后缀；
    服务端调用需带 Origin/Referer/UA，否则 400 拒绝）；
    备选 da.gd（同样直跳）；失败回退长链。
    注意：TinyURL 会强制插入预览确认页，不能作为首选。
    """
    quoted = urllib.parse.quote(long_url, safe="")
    # 1) url.asia：JSON API，需模拟浏览器来源
    try:
        payload = json.dumps({"targetUrl": long_url, "customSlug": "", "expiresIn": ""}).encode("utf-8")
        req = urllib.request.Request(
            "https://url.asia/api/links", data=payload, method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": "https://url.asia",
                "Referer": "https://url.asia/zh-cn/",
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
            })
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        if data.get("ok") and data.get("shortUrl", "").startswith("https://"):
            return data["shortUrl"]
    except Exception:
        pass
    # 2) da.gd：GET 直接跳转
    try:
        req = urllib.request.Request("https://da.gd/s?url=" + quoted,
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            short = resp.read().decode("utf-8", "ignore").strip()
        if short.startswith("http://") or short.startswith("https://"):
            return short
    except Exception:
        pass
    return long_url


def request_base(handler):
    # 云部署优先用固定公网域名（沙箱会改写 Host 为 127.0.0.1）
    if PUBLIC_BASE:
        return PUBLIC_BASE
    host = (handler.headers.get("X-Forwarded-Host")
            or handler.headers.get("Host", "")).split(",")[0].strip()
    if not host:
        return ""
    proto = (handler.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if proto in ("http", "https"):
        scheme = proto
    else:
        local = (host.startswith("127.0.0.1") or host.startswith("localhost")
                 or host.startswith("192.168."))
        scheme = "http" if local else "https"
    return "%s://%s" % (scheme, host)


# ---------------------------------------------------------------- Handler
class Handler(BaseHTTPRequestHandler):
    server_version = "PdfShare/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        base = request_base(self)
        if path in ("/", ""):
            return self._send(index_page(base))
        if path == "/admin":
            return self._send(admin_page(base))
        if path.startswith("/admin/"):
            lid = path[len("/admin/"):].strip("/")
            link = next((x for x in load_links() if x["id"] == lid), None)
            if not link:
                return self._send(message_page("链接不存在", "该记录已删除。", False), code=404)
            return self._send(detail_page(link, base))
        if path.startswith("/qr/"):
            lid = path[len("/qr/"):].strip("/").replace(".png", "")
            link = next((x for x in load_links() if x["id"] == lid), None)
            if not link:
                return self._send(b"", ctype="image/png", code=404)
            target = link.get("short_url") or attach_sharecode("%s/s/%s" % (base, lid))
            return self._send(qr_png(target), ctype="image/png")
        if path.startswith("/s/"):
            return self.handle_share(path[len("/s/"):].strip("/"))
        if path.startswith("/file/"):
            return self.serve_file(path[len("/file/"):].strip("/"), urllib.parse.parse_qs(parsed.query))
        return self._send(message_page("页面不存在", "请检查链接是否正确。", False), code=404)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        base = request_base(self)
        body = self._read_body()
        ctype = self.headers.get("Content-Type", "")
        if path == "/upload":
            fields, files = parse_multipart(body, ctype)
            pdf = files.get("pdf")
            if not pdf:
                return self._send(message_page("上传失败", "没有收到 PDF 文件。", False), code=400)
            filename, data = pdf
            if not data.startswith(b"%PDF"):
                return self._send(message_page("上传失败", "文件不是有效的 PDF。", False), code=400)
            max_views = int(fields.get("max_views", "0") or 0)
            duration = fields.get("duration", "24h")
            seconds = DURATION_OPTIONS.get(duration, 86400)
            protect = fields.get("protect", "protect")
            if protect not in ("open", "protect", "fence", "download"):
                # 兼容旧值：inline→开放，其余按标准防护
                protect = "open" if protect == "inline" else "protect"
            watermark = fields.get("watermark", "") == "1"
            watermark_text = (fields.get("watermark_text", "") or "").strip()[:80]
            lid = uuid.uuid4().hex[:12]
            fpath = os.path.join(FILES_DIR, lid + ".pdf")
            with open(fpath, "wb") as f:
                f.write(data)
            expires_at = None
            if seconds > 0:
                expires_at = (datetime.datetime.now() + datetime.timedelta(seconds=seconds)).isoformat(timespec="seconds")
            share_long = attach_sharecode("%s/s/%s" % (base, lid))
            short = shorten_url(share_long)
            links = load_links()
            links.append({
                "id": lid, "name": os.path.basename(filename), "created_at": now_iso(),
                "expires_at": expires_at, "max_views": max_views, "views": 0,
                "logs": [], "enabled": True, "protect": protect, "watermark": watermark,
                "watermark_text": watermark_text, "short_url": short,
                "size": len(data),
            })
            save_links(links)
            admin = attach_sharecode("%s/admin/%s" % (base, lid))
            qr = attach_sharecode("%s/qr/%s.png" % (base, lid))
            return self._send(result_page(short, lid, qr, admin))
        m = re.match(r"^/api/update/([a-zA-Z0-9]+)$", path)
        if m:
            lid = m.group(1)
            fields, _ = parse_multipart(body, ctype)
            links = load_links()
            for lk in links:
                if lk["id"] == lid:
                    lk["max_views"] = int(fields.get("max_views", "0") or 0)
                    dur = fields.get("duration", "keep")
                    if dur != "keep":
                        sec = DURATION_OPTIONS.get(dur, 0)
                        lk["expires_at"] = (
                            (datetime.datetime.now() + datetime.timedelta(seconds=sec)).isoformat(timespec="seconds")
                            if sec > 0 else None)
                    if "protect" in fields:
                        p = fields["protect"]
                        lk["protect"] = p if p in ("open", "protect", "fence", "download") else "protect"
                    lk["watermark"] = fields.get("watermark", "") == "1"
                    lk["watermark_text"] = (fields.get("watermark_text", "") or "").strip()[:80]
                    break
            save_links(links)
            return self._send(message_page("已保存", "设置已更新。", True))
        m = re.match(r"^/api/delete/([a-zA-Z0-9]+)$", path)
        if m:
            lid = m.group(1)
            links = [x for x in load_links() if x["id"] != lid]
            save_links(links)
            try:
                os.remove(os.path.join(FILES_DIR, lid + ".pdf"))
            except OSError:
                pass
            return self._send(message_page("已删除", "该分享已删除。", True))
        return self._send(message_page("页面不存在", "请检查链接。", False), code=404)

    def _deny(self, title, desc, code, icon=None):
        self._send(message_page(title, desc, False, icon), code=code)
        return True  # 表示已拦截

    def _check_access(self, lid):
        """校验链接可用性，返回 (link, blocked)。blocked=True 时已发出错误页。"""
        links = load_links()
        link = next((x for x in links if x["id"] == lid), None)
        if not link:
            return None, self._deny("链接不存在", "该分享已被删除。", 404)
        if not link.get("enabled", True):
            return None, self._deny("链接已停用", "分享者已停用此链接。", 403, "🔒")
        exp = link.get("expires_at")
        if exp:
            try:
                if datetime.datetime.now() > datetime.datetime.fromisoformat(exp):
                    return None, self._deny("链接已过期", "该链接已超过设定的有效期。", 410, "⏰")
            except Exception:
                pass
        limit = int(link.get("max_views", 0) or 0)
        if limit > 0 and int(link.get("views", 0)) >= limit:
            return None, self._deny("查看次数已达上限",
                                    "该链接最多可打开 %d 次，现已达到上限。" % limit, 410, "🚫")
        return link, False

    def _count_view(self, lid):
        with LOCK:
            links = load_links()
            for lk in links:
                if lk["id"] == lid:
                    lk["views"] = int(lk.get("views", 0)) + 1
                    lk.setdefault("logs", []).append({
                        "time": now_iso(), "ip": self.client_address[0],
                        "ua": (self.headers.get("User-Agent") or "")[:180],
                    })
                    break
            save_links(links)

    def handle_share(self, lid):
        link, blocked = self._check_access(lid)
        if blocked:
            return
        fpath = os.path.join(FILES_DIR, lid + ".pdf")
        if not os.path.exists(fpath):
            return self._send(message_page("文件不存在", "源文件已被移除。", False), code=404)
        # 每次访问分享页记一次；阅读器内部加载 /file 不重复计数
        self._count_view(lid)
        if link.get("protect") == "download":
            with open(fpath, "rb") as f:
                data = f.read()
            name = urllib.parse.quote(link.get("name", "document.pdf"))
            return self._send(data, ctype="application/pdf", extra={
                "Content-Disposition": "attachment; filename*=UTF-8''%s" % name})
        # 在线阅读：返回用 pdf.js 渲染的网页，手机浏览器可直接看
        protect = link.get("protect", "protect")
        wm = bool(link.get("watermark", False))
        viewer_ip = self.client_address[0] if wm else ""
        return self._send(reader_page(lid, link.get("name", "document.pdf"),
                                      protect=protect, watermark=wm, viewer_ip=viewer_ip,
                                      watermark_text=link.get("watermark_text", "")))

    def serve_file(self, lid, query):
        """供阅读器/pdf.js 拉取 PDF 二进制（不计数），支持 Range 分片。"""
        link, blocked = self._check_access(lid)
        if blocked:
            return
        fpath = os.path.join(FILES_DIR, lid + ".pdf")
        if not os.path.exists(fpath):
            return self._send(b"", ctype="application/pdf", code=404)
        # 标准防护/FenceView 下禁止显式下载（防止绕过阅读器隐藏按钮直接下载）
        if query.get("download") and link.get("protect") != "open":
            return self._send(message_page("禁止下载", "该文档启用了防护模式，仅允许在线阅读。", False, "🔒"), code=403)
        size = os.path.getsize(fpath)
        extra = {"Accept-Ranges": "bytes"}
        if query.get("download"):
            extra["Content-Disposition"] = "attachment; filename*=UTF-8''%s" % urllib.parse.quote(
                link.get("name", "document.pdf"))
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        with open(fpath, "rb") as f:
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                f.seek(start)
                chunk = f.read(end - start + 1)
                extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
                return self._send(chunk, ctype="application/pdf", code=206, extra=extra)
            return self._send(f.read(), ctype="application/pdf", extra=extra)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()
