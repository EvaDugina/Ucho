import {ui, $, el, group, title, row, grid, note, pre, details, button, field, input, modal, close, validate, save} from "./controls.js";
import {inspectorStep} from "./lab.js";

const stamp = new Intl.DateTimeFormat("ru-RU",{dateStyle:"long",timeStyle:"short",timeZone:"Europe/Moscow"});
const date = value => stamp.format(value);
const path = (id,book) => "chats/"+id+"/"+book;
const current = id => ui.studio.current?.id===id && ui.panel==="workspace";
const copy = value => button("Скопировать",async()=>{
  await ui.copyText(value);
  ui.notice("Скопировано");
},"link");
function jump(id, number) {
  return button("Перейти к записи",()=>{
    const source = $("turn-"+number);
    if (!current(id) || !source) throw Error("Запись больше недоступна.");
    close();
    source.scrollIntoView({block:"center"});
    source.classList.add("book-source");
    setTimeout(()=>source.classList.remove("book-source"),2200);
  },"link");
}
function trace(steps) {
  return details("Инспектор",...steps.map(step=>{
    const meta = ["v"+step.revision,step.ms+" мс",step.cost==null ? "Стоимость не передана" : "Стоимость "+step.cost];
    return group("",note(meta.join(" · ")),inspectorStep(step));
  }));
}

export async function openCollection(id) {
  const items = await ui.api(path(id,"collection"));
  if (!current(id)) return;
  const shelf=group("collection"), tour=group("tour");
  if (!items.length) shelf.append(note("Здесь появятся мгновения, которые Коллекционерша заберёт из этого разговора."));
  else shelf.append(button("Попросить Лизу провести экскурсию",async()=>{
    tour.replaceChildren(note("Лиза выбирает экспонаты…"));
    try {
      const reply=await ui.api(path(id,"collection/tour"),"POST");
      tour.replaceChildren(el("div","book-text",reply.text),copy(reply.text),trace(reply.steps));
    } catch(err) { tour.replaceChildren(); throw err; }
  },"primary"),tour);
  items.forEach((item,i)=>{
    const heading="№ "+String(i+1).padStart(3,"0")+". "+item.title;
    const card=group("exhibit",el("h3","",heading),note(date(item.created)),el("blockquote","",item.fragment));
    if (item.comment) card.append(el("p","book-comment","Лиза · "+item.comment));
    card.append(row(jump(id,item.turn),copy([heading,date(item.created),item.fragment,item.comment].filter(Boolean).join("\n\n"))));
    shelf.append(card);
  });
  modal("Коллекция Лизы",shelf);
}

function toggleDiary(id, enabled, changed) {
  const toggle=input("","","checkbox"), label=el("label","check");
  toggle.checked=enabled;
  label.append(toggle,document.createTextNode("Вести дневник в этом чате"));
  toggle.oninput=async e=>{
    e.stopPropagation();
    toggle.disabled=true;
    try {
      const state=await ui.api(path(id,"diary"),"PUT",{enabled:toggle.checked});
      toggle.checked=state.enabled;
      if (ui.studio.current?.id===id) ui.studio.current.diaryEnabled=state.enabled;
      changed?.(state);
    } catch(err) {toggle.checked=!toggle.checked;ui.notice(err.message);}
    finally {toggle.disabled=false;}
  };
  return label;
}

export async function openDiary(id,status) {
  const state=await ui.api(path(id,"diary"));
  if (!current(id)) return;
  const book=group("notebook");
  function render({pages,enabled}) {
    const hint=enabled ? "Отправь /dnevnik в чате, чтобы Лиза написала страницу. Она будет видна только здесь." :
      "Включи дневник и отправь /dnevnik. Уже написанные страницы доступны и при выключенном дневнике.";
    book.replaceChildren(toggleDiary(id,enabled,render),note(hint));
    if (!pages.length) {
      book.append(el("p","empty-book",status==="empty" ? "Сначала расскажи Лизе что-нибудь о своём дне." : "Здесь пока чистый лист."));
      return;
    }
    if (status==="existing") book.append(note("Новых реплик пока нет. Открыта последняя страница."));
    const content=group(""), index=details("Оглавление · "+pages.length);
    const show=i=>{
      const page=pages[i], prev=button("← Назад",()=>show(i-1),"link"), next=button("Дальше →",()=>show(i+1),"link");
      prev.disabled=i===0; next.disabled=i===pages.length-1;
      index.open=false;
      const inspection=group("");
      const inspect=button("Инспектор",async()=>{
        const steps=await ui.api(path(id,"diary/"+page.turn+"/trace"));
        const box=trace(steps);
        box.open=true;
        inspection.replaceChildren(box);
        inspect.remove();
      },"link");
      content.replaceChildren(group("spread book-pager",prev,note("Страница "+(i+1)+" из "+pages.length),next),
        group("book-leaf",el("time","",date(page.created)),el("div","book-text",page.text)),
        row(jump(id,page.turn),copy(page.text),inspect),inspection);
      $("inside").scrollTop=0;
    };
    pages.forEach((p,i)=>index.append(button((i+1)+". "+date(p.created),()=>show(i),"link")));
    book.append(index,content);
    show(pages.length-1);
  }
  render(state);
  modal("Дневник Лизы",book);
}

export function diaryEditor(body,config,facetControls) {
  const settings=config.lisa_diary, chat=ui.studio.current;
  function number(key,name,min,max,step=1) {
    const n=input(settings[key],"","number");
    n.min=min; n.max=max; n.step=step; n.required=true;
    n.oninput=()=>settings[key]=n.valueAsNumber;
    return field(name,n,{article:"diary"});
  }
  const text=input(settings.text,"","area");
  text.required=true; text.maxLength=100000; text.className="large";
  text.oninput=()=>settings.text=text.value;
  body.append(chat ? group("diary-scope",note(chat.title),toggleDiary(chat.id,chat.diaryEnabled)) :
    note("Открой чат, чтобы включить в нём дневник."),
    note("Переключатель действует сразу. Новая страница создаётся только по команде /dnevnik. Лиза пишет от себя, выбранная маска остаётся в разговоре."),
    title("Настройки для всех тетрадей"),
    note("Изменения применятся после сохранения версии. Дневник не влияет на ответы в чате."),
    grid(number("temperature","Температура",0,2,0.01),number("memory","Память в страницах",0,7)),
    grid(number("minimum","Минимум абзацев",1,20),number("maximum","Максимум абзацев",1,20)),
    facetControls(settings,ui.data.diaryFacets,"diary"),
    details("Системный промпт",field("Промпт дневника",text,{article:"diary"})),
    row(button("Сохранить",()=>save(config,"Дневник Лизы"),"primary"),
      button("Предпросмотр",async()=>{
        validate(body);
        const result=await ui.api("sections","POST",{task:"lisa-diary",edition:config});
        modal("Инструкция дневника",pre(Object.values(result).join("\n\n")));
      })));
}
