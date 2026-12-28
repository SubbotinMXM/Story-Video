// Проверка поиска шаблона по каналу (web/src/lib/templateSearch.ts): печатает JSON, его сверяет Python-тест.
import { findInTemplate, handleOf } from "../../web/src/lib/templateSearch.ts";

const list = [
  { name: "Звёзды 1", channels: ["Кумиры СССР @КумирыСССР-ж5с", "Кумиры СССР @КумирыСССР-г1з"], competitors: ["@ТайныЗвездногоСоюза"] },
  { name: "Рассказы", channels: ["Мелочи жизни @kierylove"], competitors: ["@Stories"] },
  { name: "Пустой", channels: [], competitors: [] },
];
const names = (q: string) => list.filter((t) => findInTemplate(q, t)).map((t) => t.name);

console.log(JSON.stringify({
  empty: names("  "),
  lower: names("кумиры ссср"),
  upper: names("МЕЛОЧИ"),
  part: names("жизн"),
  order: names("жизни мелочи"),
  handle: names("@KieryLove"),
  competitor: names("тайнызвездного"),
  yo: names("звезды"),
  decomposed: names("Тайны".normalize("NFD")),
  url: names("https://www.youtube.com/@kierylove/videos?view=0"),
  none: names("нет такого"),
  matched: findInTemplate("г1з", list[0]),
  handleOf: handleOf("https://www.youtube.com/@%D0%A2%D0%B0%D0%B9%D0%BD%D1%8B/videos"),
}));
