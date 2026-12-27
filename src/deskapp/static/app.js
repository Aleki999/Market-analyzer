// Reading line on charts, and suggestions under the search box. Pages work without this script.
{
  const money = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"});
  const dayName = new Intl.DateTimeFormat("en-US", {month: "short", day: "numeric", year: "numeric", timeZone: "UTC"});

  for (const figure of document.querySelectorAll("[data-chart]")) {
    const plot = figure.querySelector(".plot"), cursor = figure.querySelector(".cursor");
    const [dot, label] = [cursor.querySelector("i"), cursor.querySelector("b")];
    const points = JSON.parse(figure.querySelector("script").textContent);
    let at = points.length - 1;
    const show = (index) => {
      at = Math.max(0, Math.min(points.length - 1, index));
      const [day, value, top] = points[at], x = 100 * at / (points.length - 1);
      cursor.hidden = false;
      cursor.style.left = `${x}%`;
      dot.style.top = `${top}%`;
      label.textContent = `${figure.dataset.money === "1" ? money.format(value) : value}, ${dayName.format(new Date(day))}`;
      label.className = x > 70 ? "left" : x < 15 ? "right" : "";
    };
    plot.addEventListener("pointermove", (e) => {
      const box = plot.getBoundingClientRect();
      show(Math.round((e.clientX - box.left) / box.width * (points.length - 1)));
    });
    plot.addEventListener("pointerleave", () => { cursor.hidden = true; });
    plot.tabIndex = 0;
    plot.addEventListener("focus", () => show(at));
    plot.addEventListener("blur", () => { cursor.hidden = true; });
    plot.addEventListener("keydown", (e) => {
      const step = {ArrowLeft: -1, ArrowRight: 1}[e.key];
      if (step) { e.preventDefault(); show(at + step); }
    });
  }

  const input = document.getElementById("search"), list = document.getElementById("found");
  let asked = 0;
  input.addEventListener("input", async () => {
    const mine = ++asked, words = input.value.trim();
    if (!words) { list.hidden = true; return; }
    const reply = await fetch(`/search.json?q=${encodeURIComponent(words)}`);
    if (!reply.ok || mine !== asked) return;
    const results = await reply.json();
    list.replaceChildren(...results.map(({ticker, name}) => {
      const item = document.createElement("li"), link = document.createElement("a"), code = document.createElement("small");
      link.href = `/company/${encodeURIComponent(ticker)}`;
      code.textContent = ticker;
      link.append(name, code);
      item.append(link);
      return item;
    }));
    list.hidden = !results.length;
  });
  document.addEventListener("click", (e) => { if (!e.target.closest(".search")) list.hidden = true; });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") list.hidden = true;
    if (e.key === "/" && !e.target.closest("input, textarea")) { e.preventDefault(); input.focus(); }
  });
}
