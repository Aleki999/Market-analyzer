// Reading line on charts, and suggestions under the search box. Pages work without this script.
{
  const money = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"});
  const dayName = new Intl.DateTimeFormat("en-US", {month: "short", day: "numeric", year: "numeric", timeZone: "UTC"});

  for (const figure of document.querySelectorAll("[data-chart]")) {
    const plot = figure.querySelector(".plot"), cursor = figure.querySelector(".cursor");
    const [dot, label] = [cursor.querySelector("i"), cursor.querySelector("b")];
    const points = JSON.parse(figure.querySelector("script").textContent);
    const slots = "slots" in figure.dataset;  // each day has a slot of its own, and the text is ready-made
    const main = figure.querySelector(".panel.main") ?? plot;
    let at = points.length - 1;
    const show = (index) => {
      at = Math.max(0, Math.min(points.length - 1, index));
      const [day, value, top] = points[at];
      const x = slots ? 100 * (at + .5) / points.length : 100 * at / (points.length - 1);
      cursor.hidden = false;
      cursor.style.left = `${x}%`;
      dot.style.top = `${top * main.offsetHeight / 100}px`;
      label.textContent = `${figure.dataset.money === "1" ? money.format(value) : value}${day && `, ${dayName.format(new Date(day))}`}`;
      label.className = x > 70 ? "left" : x < 15 ? "right" : "";
    };
    plot.addEventListener("pointermove", (e) => {
      const box = plot.getBoundingClientRect();
      const share = (e.clientX - box.left) / box.width;
      show(slots ? Math.floor(share * points.length) : Math.round(share * (points.length - 1)));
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
    list.replaceChildren(...results.map(({ticker, name, href}) => {
      const item = document.createElement("li"), link = document.createElement("a"), code = document.createElement("small");
      link.href = href ?? `/company/${encodeURIComponent(ticker)}`;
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

  // The price bar closes on a press beside it, and with Escape.
  const opened = document.querySelector(".dock details");
  if (opened) {
    document.addEventListener("click", (e) => { if (!opened.contains(e.target)) opened.open = false; });
    opened.addEventListener("keydown", (e) => { if (e.key === "Escape") { opened.open = false; opened.querySelector("summary").focus(); } });
  }

  // In the code box, Tab and Enter indent. Escape gives Tab its usual meaning back, so that the keyboard can leave.
  for (const box of document.querySelectorAll("[data-code]")) {
    let leaving = false;
    box.addEventListener("focus", () => { leaving = false; });
    box.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { leaving = true; return; }
      if (e.key === "Tab" && !e.shiftKey && !leaving) {
        e.preventDefault();
        document.execCommand("insertText", false, "    ");
      } else if (e.key === "Enter" && !e.isComposing) {
        const line = box.value.slice(0, box.selectionStart).split("\n").pop();
        e.preventDefault();
        document.execCommand("insertText", false, "\n" + line.match(/^ */)[0] + (line.trimEnd().endsWith(":") ? "    " : ""));
      }
    });
  }

  // A chosen file goes into the text box, so that the form sends plain text.
  for (const form of document.querySelectorAll("[data-file]")) {
    const file = form.querySelector("input[type=file]"), text = form.querySelector("textarea");
    form.querySelector("[data-with-script]").hidden = false;
    form.querySelector("[data-without-script]").hidden = true;
    file.required = true;
    file.addEventListener("change", async () => {
      text.value = "";
      if (!file.files.length) return;
      const bytes = await file.files[0].arrayBuffer();
      try { text.value = new TextDecoder("utf-8", {fatal: true}).decode(bytes); } catch { text.value = new TextDecoder("windows-1252").decode(bytes); }
    });
  }
  for (const button of document.querySelectorAll("[data-print]")) {
    button.hidden = false;
    button.addEventListener("click", () => window.print());
  }

  // In a row that scrolls sideways, start at the chosen one.
  document.fonts.ready.then(() => {
    for (const row of document.querySelectorAll(".slide, .kinds")) {
      const chosen = row.querySelector("[aria-current]");
      if (chosen) row.scrollLeft += chosen.getBoundingClientRect().left - row.getBoundingClientRect().left - 28;
    }
  });

  // A deck: its parts lie side by side, each with a button. A press slides to a part, and so does a swipe.
  for (const deck of document.querySelectorAll(".deck")) {
    const bar = document.querySelector(".parts"), pill = bar.querySelector(".pill");
    const links = [...bar.querySelectorAll("a")], parts = [...deck.children];
    const calm = matchMedia("(prefers-reduced-motion: reduce)");
    const width = () => deck.getBoundingClientRect().width;
    const between = (a, b, share) => a + (b - a) * share;
    let now = 0, moving = null, timer;

    const asked = () => parts.findIndex((part) => part.id === `part-${location.hash.replace(/^#(part-)?/, "")}`);
    // How far the page is scrolled past the top of the deck.
    const passed = () => Math.max(0, bar.getBoundingClientRect().bottom - deck.getBoundingClientRect().top);

    const toTop = (behavior = "instant") => window.scrollTo({top: scrollY + deck.getBoundingClientRect().top - bar.offsetHeight, behavior: calm.matches ? "instant" : behavior});

    // The mark follows the finger from one button to the next, and the row of buttons moves along.
    const mark = () => {
      const at = Math.max(0, Math.min(parts.length - 1, deck.scrollLeft / width()));
      const from = links[Math.floor(at)], to = links[Math.ceil(at)], share = at % 1;
      const left = between(from.offsetLeft, to.offsetLeft, share), wide = between(from.offsetWidth, to.offsetWidth, share);
      pill.hidden = false;
      pill.style.width = `${wide}px`;
      pill.style.transform = `translateX(${left}px)`;
      bar.scrollLeft = left + wide / 2 - bar.clientWidth / 2;
      links.forEach((link, i) => i === Math.round(at) ? link.setAttribute("aria-current", "true") : link.removeAttribute("aria-current"));
      return at;
    };
    const rest = (index) => {
      const back = index !== now && passed() > 0;
      now = index;
      moving = null;
      parts.forEach((part, i) => { part.inert = i !== index; part.style.transform = ""; });
      deck.style.height = `${parts[index].offsetHeight}px`;
      if (back) toTop();
    };
    const remember = () => {
      const key = parts[now].id.slice(5);
      history.replaceState(history.state, "", `#${key}`);
      for (const link of document.querySelectorAll(".switch a")) link.hash = key;
    };
    const settle = () => {
      const at = deck.scrollLeft / width(), index = Math.round(at);
      if (!moving || Math.abs(at - index) * width() > 2) return;
      const changed = index !== now;
      rest(index);
      if (changed) remember();
    };
    deck.addEventListener("scroll", () => {
      const at = mark();
      if (!moving) {
        if (Math.abs(at - now) * width() <= 2) return;
        // The other parts move down to where the page is, so that each comes in from its top.
        moving = {down: passed(), heights: parts.map((part) => part.offsetHeight), height: 0};
        parts.forEach((part, i) => { part.inert = false; part.style.transform = i === now ? "" : `translateY(${moving.down}px)`; });
      }
      const seen = [now, Math.floor(at), Math.ceil(at)].map((i) => moving.heights[i] + (i === now ? 0 : moving.down));
      const height = Math.max(moving.height, ...seen);
      if (height !== moving.height) deck.style.height = `${moving.height = height}px`;
      clearTimeout(timer);
      timer = setTimeout(settle, 120);
    }, {passive: true});
    deck.addEventListener("scrollend", settle);

    const go = (index, behavior) => deck.scrollTo({left: index * width(), behavior: calm.matches ? "instant" : behavior});
    links.forEach((link, i) => link.addEventListener("click", (e) => {
      if (e.ctrlKey || e.metaKey || e.shiftKey) return;
      e.preventDefault();
      if (i === now && !moving && passed()) toTop("smooth");
      go(i, "smooth");
    }));
    window.addEventListener("hashchange", () => { if (asked() >= 0) go(asked(), "smooth"); });

    const fit = () => { go(now, "instant"); mark(); rest(now); };
    now = Math.max(0, asked());
    fit();
    // An address with the part's full id, as the filters of the news have, also moves the page down to it.
    if (location.hash === `#${parts[now].id}`) toTop();
    if (asked() >= 0) remember();
    // A phone also reports a new size when its address bar hides, which must not stop a swipe.
    let wide = width();
    window.addEventListener("resize", () => { if (width() !== wide) { wide = width(); fit(); } });
    document.fonts.ready.then(mark);
    const sizes = new ResizeObserver(() => { if (!moving) deck.style.height = `${parts[now].offsetHeight}px`; });
    parts.forEach((part) => sizes.observe(part));
  }

  // While the research works, its part of the page is read again every few seconds.
  const follow = () => setTimeout(async () => {
    const old = document.querySelector("[data-live]");
    if (!old) return;
    try {
      const reply = await fetch(location.href);
      const fresh = reply.ok && new DOMParser().parseFromString(await reply.text(), "text/html").getElementById(old.id);
      // A chart needs this script, which only runs when the page loads.
      if (fresh && !("live" in fresh.dataset) && fresh.querySelector("[data-chart]")) { location.reload(); return; }
      if (fresh && !old.contains(document.activeElement) && fresh.innerHTML !== old.innerHTML) old.replaceWith(fresh);
    } catch { /* the app was closed. Keep the page and try again */ }
    follow();
  }, Number(document.querySelector("[data-live]")?.dataset.live) || 5000);
  follow();
}
