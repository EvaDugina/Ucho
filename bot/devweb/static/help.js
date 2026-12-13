// Подсказки и справочник используют одинаковые описания. Допустимые значения берём из самих полей.
import {ui, el, group, note, title, button} from "./controls.js";
import {fieldArticle, parameters} from "./parameters.js";

let tip, owner, anchor, timer, counter=0;
function hide(){
  clearTimeout(timer);
  owner?.setAttribute("aria-expanded","false");
  owner?.removeAttribute("aria-describedby");
  tip?.remove(); owner=tip=anchor=null;
}
function later(){ clearTimeout(timer); timer=setTimeout(hide,240); }
export function info(label, control, opts={}) {
  const key = opts.key || label;
  const article = opts.article || fieldArticle(key);
  const name = opts.parameter || key;
  const [where, use, example] = parameters(article, ui.data)[name];
  const desc = [use, opts.text].filter(Boolean).join(" ");
  const b = el("button","info-button","i");
  b.type="button";
  b.setAttribute("aria-label","Справка · "+key);
  b.setAttribute("aria-expanded","false");
  function show(){
    clearTimeout(timer);
    if (owner===b) return;
    hide(); owner=b;
    const values = control.options ? Array.from(control.options,o=>o.text).join(" · ") :
      control.type==="checkbox" ? "Включено или выключено" :
      control.min && control.max ? "От "+control.min+" до "+control.max : "";
    const current = control.options ? control.selectedOptions[0]?.text :
      control.type==="checkbox" ? (control.checked ? "Включено" : "Выключено") :
      ["range","number"].includes(control.type) ? control.value || control.placeholder : "";
    tip=group("hint-pop",title(key),note(where),el("p","",desc),el("p","hint-example",example),
      values ? note(values) : null,
      current ? el("p","current",(control.disabled ? "Сохранено · " : "Сейчас · ")+current) : null,
      control.dataset.origin ? note(control.dataset.origin) : null,
      button("Подробнее →",()=>{hide();ui.guide(article,name,control);},"link"));
    tip.id="hint-"+(++counter);
    tip.setAttribute("role","group");
    tip.setAttribute("aria-label",key);
    b.setAttribute("aria-expanded","true");
    b.setAttribute("aria-describedby",tip.id);
    tip.onpointerenter=tip.onfocusin=()=>clearTimeout(timer);
    tip.onpointerleave=tip.onfocusout=later;
    tip.onkeydown=e=>{ if(e.key==="Escape"){e.preventDefault();b.focus();hide();} };
    b.after(tip);
    if (tip.showPopover) {tip.popover="manual";tip.showPopover();}
    const r=b.getBoundingClientRect(), h=tip.offsetHeight;
    anchor=r;
    tip.style.left=Math.max(10,Math.min(innerWidth-tip.offsetWidth-10,r.left-20))+"px";
    tip.style.top=Math.max(8,Math.min(innerHeight-h-8,r.bottom+h+12<innerHeight?r.bottom+6:r.top-h-6))+"px";
  }
  b.onpointerenter=e=>{if(e.pointerType==="mouse")show();};
  b.onpointerleave=later;
  b.onfocus=show;
  b.onblur=later;
  b.onclick=e=>{e.preventDefault();e.stopPropagation();show();};
  b.onkeydown=e=>{if(e.key==="Escape"){e.preventDefault();hide();}};
  return b;
}
document.addEventListener("pointerdown",e=>{if(owner && !owner.contains(e.target) && !tip.contains(e.target))hide();},true);
document.addEventListener("scroll",e=>{
  // Прокрутка к полю может завершиться уже после открытия подсказки.
  if (!anchor || tip.contains(e.target)) return;
  const now=owner.getBoundingClientRect();
  if (now.top!==anchor.top || now.left!==anchor.left) hide();
},true);
window.addEventListener("resize",hide);
