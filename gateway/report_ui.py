"""Self-contained host view. No CDN, owner lookup or page refresh while working."""
from datetime import date, datetime, timedelta
from html import escape

from common.efficiency_report import MOSCOW
from web.efficiency_ui import DIALOG, SCRIPT, STYLE

CSS = """
<style>
*{box-sizing:border-box}body{margin:0;color:#14263a;background:#f2f5f8;font:16px/1.5 system-ui,sans-serif}
main,header>div{max-width:1160px;padding:0 24px;margin:auto}header{background:#12304c;color:white}
header>div,.row,nav{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
header>div{min-height:64px}header b{font-size:20px}header a{color:white;text-decoration:none}
main{padding-bottom:32px}h1{font-size:clamp(24px,4vw,36px);line-height:1.2;margin:32px 0 16px}
h3{margin:0 0 6px;font-size:21px}.muted,.modal-sub,#passageStatus{color:#475d72}
.note{padding:14px 18px;background:#e2eef8;border-left:4px solid #3475aa;border-radius:4px}
.warning,.report-source{color:#674112;background:#fff2d6;padding:12px 16px;border-radius:6px}
nav{justify-content:flex-start;gap:8px;margin:22px 0 12px}button,input,a{font:inherit}
button,a.btn-primary,.btn-light{border:1px solid transparent;padding:10px 16px;border-radius:7px;cursor:pointer;
font-size:15px;font-weight:650;line-height:1.4;text-decoration:none;display:inline-block}
button,.btn-light{background:white;border-color:#c8d6e4;color:#163751}
.btn-primary,button[aria-selected=true]{background:#1b537e;color:white;border-color:#1b537e}
button:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid #7bb8ea;outline-offset:3px}
button:disabled{opacity:.55;cursor:progress}button:hover,a.btn-primary:hover{filter:brightness(.93)}
.panel{background:white;border:1px solid #d5e0e9;border-radius:12px;padding:clamp(14px,3vw,26px)}
.modal-head{padding-bottom:18px;border-bottom:1px solid #d5e0e9;margin-bottom:18px}
#efficiencyModal .modal-head{position:static}label{font-size:14px}input[type=checkbox]{accent-color:#195789}
input[type=date]{padding:10px;border:1px solid #cbd5e1;border-radius:8px;background:white;color:#14263a}
#passageForm{display:flex;gap:14px;flex-wrap:wrap;align-items:end}#passageForm label{display:grid;gap:6px}
#passageResult,.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{border:1px solid #dce5ed;text-align:left;padding:9px;overflow-wrap:anywhere}
th,.hdr{background:#e8f0f8}.series,.place{font-weight:bold}.snapshot-thumb img{width:120px}
[hidden]{display:none!important}.subtle{font-size:14px}details{margin-top:20px}summary{cursor:pointer}
@media(max-width:600px){main,header>div{padding-inline:14px}nav button{flex:1;padding-inline:8px;font-size:14px}
header>div{padding-block:12px}.panel form>label,.panel form>button{width:100%}input{min-width:0}}
</style>
"""

PASSAGES = """
<section id="passages" class="panel" hidden>
<h3>Отчёт проходов</h3>
<p class="muted">Подтверждённые события КПП и поступления на адресный склад.</p>
<form id="passageForm">
<label>Дата от<input type="date" id="passageFrom" required></label>
<label>Дата до (включительно)<input type="date" id="passageTo" required></label>
<label><span>Источник</span><span><input id="passageArchive" type="checkbox"> Сразу из копии</span></label>
<button class="btn-primary" id="passageBuild">Сформировать отчёт</button></form>
<p id="passageStatus" role="status" aria-live="polite">Выберите даты.</p>
<a id="passageDownload" hidden class="btn-primary" download>Скачать Excel</a>
<div id="passageResult"></div></section>
"""

CONTROLS = """
<script>
const el = id => document.getElementById(id);
function choose(mode){
  el('efficiency').hidden=mode!=='efficiency';
  el('passages').hidden=mode!=='passages';
  for(const tab of document.querySelectorAll('nav button'))
    tab.setAttribute('aria-selected',tab.dataset.mode===mode?'true':'false');
}
for(const tab of document.querySelectorAll('nav button')) tab.onclick=()=>choose(tab.dataset.mode);
for(const key of ['From','To']) el('passage'+key).value=el('efficiency'+key).value;
el('passageForm').onchange=()=>{
  el('passageDownload').hidden=true;
  el('passageResult').replaceChildren();
  el('passageStatus').textContent='Параметры изменены. Сформируйте отчёт заново.';
};
el('passageForm').onsubmit=async event=>{
  event.preventDefault();
  const status=el('passageStatus'), form=el('passageForm'), link=el('passageDownload');
  const q=new URLSearchParams({date_from:el('passageFrom').value,date_to:el('passageTo').value,
      archive_only:el('passageArchive').checked?'1':'0'});
  for(const item of form.elements) item.disabled=true;
  status.textContent='Сверяем проходы КПП со складом…';
  el('passageResult').replaceChildren();
  link.hidden=true;
  try{
    const data=await efficiencyRequest('/api/report/preview?'+q);
    el('passageResult').innerHTML=data.html;
    status.textContent='Строк — '+data.total_rows+'. Групп по серии и дате — '+data.total_series+'. Файл доступен 15 минут.';
    link.href=data.download_url;link.hidden=false;
  }catch(error){status.textContent=error.message}
  finally{for(const item of form.elements) item.disabled=false}
};
if(el('useRange')) el('useRange').onclick=()=>{
  const mode=el('efficiency').hidden?'passage':'efficiency';
  if(el(mode+'Build').disabled)return;
  for(const key of ['From','To']) el(mode+key).value=el('useRange').dataset[key.toLowerCase()];
  el(mode+'Archive').checked=true;
  el(mode+'Form').dispatchEvent(new Event('change'));
  el(mode+'From').focus();
};
</script>
"""


def page(status, *, fallback=False, recent=""):
    today = datetime.now(MOSCOW).date()
    if status["available"]:
        first, last = (date.fromisoformat(status[k]) for k in ("first", "last"))
        stamp = datetime.fromisoformat(status["as_of"]).astimezone(MOSCOW)
        note = (f"<b>Копия на шлюзе</b> · {first:%d.%m.%Y} – {last:%d.%m.%Y} · "
                f"начало чтения {stamp:%d.%m.%Y %H:%M:%S} МСК."
                f"<br><span class='subtle'>Последний день — до времени среза. "
                "Состояние антенны по копии определить нельзя.</span>")
        shortcut = (f'<button id="useRange" data-from="{max(first,last-timedelta(days=6))}" '
                    f'data-to="{last}">Последние дни из копии</button>')
    else:
        note = "<b>Копия на шлюзе ещё не готова.</b> Можно запросить данные из БД через доступный узел."
        shortcut = ""
    if status.get("refresh_error"):
        note += '<br>Последнее обновление не удалось. '+escape(status["refresh_error"])
    alert = ("<p class='warning'>Основной экран временно недоступен. Отчёты работают отдельно. "
             "Доступно только чтение.</p>") if fallback else ""
    dialog = DIALOG.replace('<button class="btn-light" onclick="closeEfficiencyModal()">Закрыть</button>', '')
    dialog = dialog.replace("Все катушки, графики и разбор каждой проблемной серии", "Все катушки, графики и разбор расхождений")
    dialog = dialog.replace('role="dialog" aria-modal="true"', 'role="region"')
    dialog = dialog.replace('<button type="submit"', '<label><span>Источник</span><span><input id="efficiencyArchive" type="checkbox"> '
                            'Сразу из копии</span></label><button type="submit"')
    dialog = dialog.replace('id="efficiencyFrom"', f'id="efficiencyFrom" value="{today-timedelta(days=6)}" max="{today}"')
    dialog = dialog.replace('id="efficiencyTo"', f'id="efficiencyTo" value="{today}" max="{today}"')
    form = PASSAGES.replace('type="date"', f'type="date" max="{today}"')
    return ("""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Отчёты · Периметр</title>"""+STYLE+CSS+"""</head><body>
<header><div><b>Периметр</b><a href="/">Основной экран</a></div></header>
<main><h1>Отчёты КПП</h1>"""+alert+"""
<p class="muted">Источники по порядку — база через доступный сервер, затем копия на шлюзе. Для работы без ожидания выберите «Сразу из копии».</p>
<div class="note row"><div>"""+note+"</div>"+shortcut+"""</div>
<nav aria-label="Вид отчёта" role="tablist">
<button role="tab" data-mode="efficiency" aria-selected="true" aria-controls="efficiency">Эффективность</button>
<button role="tab" data-mode="passages" aria-selected="false" aria-controls="passages">Проходы</button>
</nav><section id="efficiency" class="panel">"""+dialog+"</section>"+form+recent+
            "</main>"+SCRIPT+CONTROLS+"</body></html>").encode("utf-8")
