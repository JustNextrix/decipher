"""Dashboard look: all CSS lives here so the style can change without touching the pages."""

CSS = """
:root{--bg:#070708;--panel:rgba(255,255,255,.035);--line:rgba(255,255,255,.08);--text:#e9e9ee;--dim:#8d8d99;
--prism:linear-gradient(90deg,#ff5f6d,#ffc371,#47e6a0,#3fb5ff,#a66bff)}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
body{background:radial-gradient(900px 500px at 85% -10%,rgba(120,90,255,.08),transparent),
radial-gradient(700px 400px at -10% 110%,rgba(60,200,255,.06),transparent),var(--bg);min-height:100vh}
body:before{content:"";position:fixed;top:0;left:0;right:0;height:2px;background:var(--prism);opacity:.8;z-index:9}
a{color:inherit}code,pre,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.wrap{display:flex;min-height:100vh}
nav.side{width:230px;flex-shrink:0;border-right:1px solid var(--line);padding:22px 14px;position:sticky;top:0;height:100vh;overflow:auto}
.brand{font-weight:700;letter-spacing:.5px;font-size:17px;padding:0 10px 4px}.brand span,.hero .mark{background:var(--prism);
-webkit-background-clip:text;background-clip:text;color:transparent}
.guild{display:flex;gap:10px;align-items:center;padding:14px 10px;margin:10px 0;border:1px solid var(--line);border-radius:12px;background:var(--panel)}
.guild img,.gicon{width:32px;height:32px;border-radius:9px;background:#15151a;flex-shrink:0;display:grid;place-items:center;font-weight:700}
nav.side a{display:block;padding:7px 10px;border-radius:8px;text-decoration:none;color:var(--dim)}
nav.side a:hover{color:var(--text);background:var(--panel)}nav.side a.on{color:var(--text);background:rgba(255,255,255,.06)}
nav.side .lbl{font-size:11px;text-transform:uppercase;letter-spacing:1px;color:#5c5c66;padding:14px 10px 4px}
main{flex:1;padding:34px 40px;max-width:1100px}
h1{font-size:24px;margin:0 0 4px;font-weight:650}h2{font-size:16px;margin:28px 0 10px}
.sub{color:var(--dim);margin:0 0 24px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:14px;
backdrop-filter:blur(8px)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
.tile{display:block;text-decoration:none;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px 18px;transition:.15s}
.tile:hover{border-color:rgba(255,255,255,.22);transform:translateY(-1px)}.tile b{display:block;margin-bottom:2px}
.tile small{color:var(--dim)}.num{font-size:26px;font-weight:650}
label{display:block;font-weight:600;margin:14px 0 6px}label small{font-weight:400;color:var(--dim)}
input[type=text],select,textarea{width:100%;background:#0e0e12;color:var(--text);border:1px solid var(--line);
border-radius:9px;padding:9px 11px;font:inherit}select[multiple]{min-height:130px}
input:focus,select:focus,textarea:focus{outline:none;border-color:rgba(255,255,255,.3)}
.check{display:flex;gap:9px;align-items:center;font-weight:400;margin:8px 0}.check input{width:16px;height:16px}
button,.btn{display:inline-block;background:#f0f0f3;color:#0b0b0d;border:0;border-radius:9px;padding:9px 16px;
font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button.ghost,.btn.ghost{background:transparent;color:var(--text);border:1px solid var(--line)}
button.danger{background:transparent;color:#ff7a85;border:1px solid rgba(255,90,100,.35)}
button.small{padding:4px 10px;font-size:12px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.6px}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;border:1px solid var(--line);font-size:12px}
.ok{color:#7ee0a8}.note{color:var(--dim);font-size:13px}.flash{border-color:rgba(126,224,168,.35)}
.err{border-color:rgba(255,90,100,.35)}pre.tx{white-space:pre-wrap;word-break:break-word;font-size:12.5px;max-height:70vh;overflow:auto}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end}.row>*{flex:1;min-width:160px}
.legend span{margin-right:14px;color:var(--dim)}.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px}
.center{min-height:100vh;display:grid;place-items:center;text-align:center;padding:20px}
.hero h1{font-size:44px;letter-spacing:1px}.hero p{color:var(--dim);max-width:420px;margin:8px auto 26px}
@media(max-width:820px){.wrap{display:block}nav.side{width:auto;height:auto;position:static;border-right:0;
border-bottom:1px solid var(--line);display:flex;flex-wrap:wrap;gap:4px;padding:14px}
nav.side .lbl,.guild{display:none}main{padding:22px 16px}}
"""
