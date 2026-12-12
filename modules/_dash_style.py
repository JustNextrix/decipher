"""Dashboard look: all CSS lives here so the style can change without touching the pages.

Direction: a night watch. Quiet graphite chrome, one accent (Azi blue), and a small blue dot
on whatever is live right now (bot online, open tickets, people in jail)."""

ACCENT = "#3A6FF8"     # Azi blue: chart lines, selection, live dot
NEUTRAL = "#4A505C"    # everything in a chart that isn't the main series

CSS = """
:root{--bg:#0b0c0f;--s1:#111317;--s2:#171a1f;--line:rgba(220,228,255,.08);--line2:rgba(220,228,255,.14);
--text:#e7e9ee;--text2:#a2a7b3;--muted:#767c89;--accent:#3a6ff8;--accent-ink:#7a9cff;--btn:#3366f0;--btn-hover:#2f5fe0;
--ok:#5fbf8f;--bad:#e5737d;--ease:cubic-bezier(.2,.7,.2,1)}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 "Inter var",ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
a{color:inherit}
code,pre,.mono{font-family:ui-monospace,"JetBrains Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}

.wrap{display:flex;min-height:100vh}
nav.side{width:248px;flex-shrink:0;border-right:1px solid var(--line);background:var(--s1);padding:20px 12px;
position:sticky;top:0;height:100vh;overflow:auto;display:flex;flex-direction:column}
.brand{display:flex;align-items:center;gap:8px;padding:0 8px;text-decoration:none;font-weight:600;font-size:16px}
.brand img,.brand .av{width:24px;height:24px;border-radius:50%;background:var(--s2)}
.state{display:flex;align-items:center;gap:8px;padding:4px 8px 0 40px;color:var(--muted);font-size:12px}
.guild{display:flex;gap:12px;align-items:center;padding:12px 8px;margin:20px 0 8px;border-top:1px solid var(--line);
border-bottom:1px solid var(--line)}
.guild img,.gicon{width:32px;height:32px;border-radius:8px;background:var(--s2);flex-shrink:0;display:grid;
place-items:center;font-weight:500;color:var(--text2)}
.guild b{font-weight:500;display:block;line-height:1.3}
nav.side a.nav{display:flex;align-items:center;height:32px;padding:0 8px;margin-bottom:2px;border-radius:8px;
text-decoration:none;color:var(--text2);transition:background-color .12s var(--ease),color .12s var(--ease)}
nav.side a.nav:hover{color:var(--text);background:var(--s2)}
nav.side a.nav.on{color:var(--text);background:var(--s2);box-shadow:inset 2px 0 0 var(--accent)}
nav.side .lbl{font-size:12px;color:var(--muted);padding:0 8px;margin:20px 0 8px}
nav.side .foot{margin-top:auto;padding-top:20px}

main{flex:1;min-width:0;padding:32px 40px 64px;max-width:1240px}
h1{font-size:24px;line-height:32px;margin:0;font-weight:600;letter-spacing:-.01em}
h2{font-size:15px;font-weight:500;margin:32px 0 12px}
.sub{color:var(--text2);margin:4px 0 24px}

.card{background:var(--s1);border:1px solid var(--line);border-radius:12px;padding:20px;margin-bottom:16px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:16px;margin-bottom:32px}
.stat{background:var(--s1);border:1px solid var(--line);border-radius:12px;padding:16px 20px}
.stat .num{font-size:28px;line-height:36px;font-weight:500;font-variant-numeric:tabular-nums;display:flex;align-items:center;gap:8px}
.stat small{color:var(--text2)}
.live{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--accent);
box-shadow:0 0 0 3px rgba(58,111,248,.18);flex-shrink:0;margin-right:8px;vertical-align:middle}
.stat .live{margin-right:0}

.list{background:var(--s1);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.list a{display:flex;gap:16px;align-items:baseline;padding:12px 20px;text-decoration:none;border-top:1px solid var(--line);
transition:background-color .12s var(--ease)}
.list a:first-child{border-top:0}
.list a:hover{background:var(--s2)}
.list b{font-weight:500;min-width:120px}
.list small{color:var(--text2)}
.list img,.list .gicon{width:32px;height:32px;border-radius:8px;align-self:center}

label{display:block;font-weight:500;margin:16px 0 8px}
label small{font-weight:400;color:var(--muted)}
input[type=text],select,textarea{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--line2);
border-radius:8px;padding:8px 12px;font:inherit;transition:border-color .12s var(--ease)}
textarea{resize:vertical}
select[multiple]{min-height:136px;padding:4px}
select[multiple] option{padding:4px 8px;border-radius:4px}
select[multiple] option:checked{background:rgba(58,111,248,.28);color:var(--text)}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent)}
input[type=file]{color:var(--text2);font:inherit}
.check{display:flex;gap:8px;align-items:center;font-weight:400;margin:8px 0}
.check input{width:16px;height:16px;accent-color:var(--accent);margin:0}

button,.btn{display:inline-flex;align-items:center;height:36px;background:var(--btn);color:#fff;border:0;border-radius:8px;
padding:0 16px;font:inherit;font-weight:500;cursor:pointer;text-decoration:none;
transition:background-color .12s var(--ease),transform .08s var(--ease)}
button:hover,.btn:hover{background:var(--btn-hover)}
button:active,.btn:active{transform:scale(.98)}
button.ghost,.btn.ghost{background:transparent;color:var(--text);border:1px solid var(--line2)}
button.ghost:hover,.btn.ghost:hover{background:var(--s2)}
button.danger{background:transparent;color:var(--bad);border:1px solid rgba(229,115,125,.32)}
button.danger:hover{background:rgba(229,115,125,.08)}
button.small{height:28px;padding:0 12px;font-size:12px}

table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
th{color:var(--muted);font-weight:500;font-size:12px}
td{font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:0 8px;border-radius:6px;background:var(--s2);color:var(--text2);font-size:12px;line-height:20px}
.tabs{display:flex;gap:4px;margin-bottom:16px}
.tabs a{height:32px;display:inline-flex;align-items:center;padding:0 12px;border-radius:8px;text-decoration:none;color:var(--text2)}
.tabs a.on{background:var(--s2);color:var(--text)}
.ok{color:var(--ok)}
.note{color:var(--muted);font-size:13px}
.flash{border-color:rgba(58,111,248,.4)}
.err{border-color:rgba(229,115,125,.32)}
pre.tx{white-space:pre-wrap;word-break:break-word;font-size:12px;max-height:70vh;overflow:auto;margin:0;color:var(--text2)}
.row{display:flex;gap:16px;flex-wrap:wrap;align-items:end}
.row>*{flex:1;min-width:180px}
.legend{display:flex;gap:16px;margin-bottom:8px;font-size:12px;color:var(--text2)}
.legend i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:8px}
.chart-main{padding:24px}

.center{min-height:100vh;display:grid;place-items:center;padding:24px}
.hero{display:grid;grid-template-columns:auto 1fr;gap:40px;align-items:center;max-width:720px}
.hero .portrait{width:200px;height:200px;border-radius:50%;background:var(--s2);object-fit:cover;
box-shadow:0 0 0 1px var(--line2),0 24px 64px rgba(0,0,0,.5)}
.hero h1{font-size:40px;line-height:48px}
.hero p{color:var(--text2);margin:8px 0 24px;max-width:360px}
.hero .note{margin-top:16px}

@media(max-width:820px){
.wrap{display:block}
nav.side{width:auto;height:auto;position:static;border-right:0;border-bottom:1px solid var(--line);
flex-direction:row;flex-wrap:wrap;gap:4px;padding:12px}
nav.side .lbl,.guild,.state,nav.side .foot{display:none}
.brand{width:100%;margin-bottom:8px}
main{padding:24px 16px 48px}
.hero{grid-template-columns:1fr;text-align:center;gap:24px}
.hero .portrait{width:128px;height:128px;margin:0 auto}
.hero p{margin:8px auto 24px}
}
"""
