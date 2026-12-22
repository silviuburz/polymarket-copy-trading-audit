"use strict";

const copyButton = document.getElementById("copy-citation");
const citation = document.getElementById("bibtex");
const copyStatus = document.getElementById("copy-status");

for (const picker of document.querySelectorAll(".panel-picker")) {
  const view = picker.closest("figure").querySelector(".figure-scroll");
  const plot = view.querySelector(".figure-plot");
  const focus = document.createElement("span");
  focus.className = "panel-focus";
  plot.append(focus);
  const note = document.createElement("p");
  note.className = "panel-note";
  note.setAttribute("role", "status");
  view.before(note);

  function centerPanel() {
    if (!focus.hidden) {
      view.scrollLeft = focus.offsetLeft - Math.max(0, (view.clientWidth - focus.offsetWidth) / 2);
    }
  }

  function showPanel() {
    const option = picker.selectedOptions[0];
    note.textContent = option.value ? option.dataset.note : "";
    focus.hidden = !option.value;
    focus.style.inset = option.value;
    plot.style.removeProperty("--panel-fit");
    view.scrollLeft = 0;
    if (focus.hidden) return;

    // Fit a column to the phone viewport without shrinking a full-width chart.
    const fraction = focus.getBoundingClientRect().width / plot.getBoundingClientRect().width;
    if (fraction < 1) plot.style.setProperty("--panel-fit", `${100 / fraction}%`);
    centerPanel();
  }

  picker.addEventListener("change", showPanel);
  new ResizeObserver(centerPanel).observe(view);
  picker.hidden = false;
  showPanel();
}

copyButton.hidden = false;
copyButton.addEventListener("click", async () => {
  copyStatus.classList.remove("error");
  if (!navigator.clipboard || !navigator.clipboard.writeText) {
    copyStatus.classList.add("error");
    copyStatus.textContent = "Clipboard access is unavailable. Select the citation below or download the .bib file.";
    return;
  }
  try {
    await navigator.clipboard.writeText(citation.textContent.trim() + "\n");
    copyStatus.textContent = "BibTeX copied.";
  } catch {
    copyStatus.classList.add("error");
    copyStatus.textContent = "Copy did not succeed. Select the citation below or download the .bib file.";
  }
});

const demo = document.getElementById("demo");
const prices = demo.querySelectorAll('input[name="price"]');
const waits = document.getElementById("waits");
const delays = JSON.parse(document.getElementById("delay-results").textContent);
const interval = document.getElementById("mean-interval");
const dollars = amount => `$${amount.toFixed(2)}`;

function showGaps(minutes, rule) {
  const row = delays[minutes];
  const [, low, high] = row[rule];
  interval.textContent = `95% interval for the mean: ${dollars(100 + low)} to ${dollars(100 + high)}`;
  document.getElementById("price-gap-label").textContent = `Gap between price rules at ${minutes} min`;
  document.getElementById("price-gap").textContent = dollars(Math.abs(row.archived[0] - row.floor[0]));
  const returns = Object.values(delays).map(sample => sample[rule][0]);
  document.getElementById("delay-gap").textContent = dollars(Math.max(...returns) - Math.min(...returns));
}

function comparePrices() {
  const sample = demo.querySelector('input[name="sample"]:checked').value;
  const timing = sample === "timing";
  const minutes = waits.querySelector(":checked").value;
  waits.hidden = waits.disabled = !timing;
  interval.hidden = document.getElementById("delay-comparison").hidden = !timing;
  const selected = demo.querySelector('input[name="price"]:checked');
  if (!selected.dataset[sample]) prices[0].checked = true;

  for (const price of prices) {
    const row = price.closest("label");
    const claim = price.dataset[sample];
    row.hidden = price.disabled = !claim;
    if (!claim) continue;

    // The fixed-event delay test has a different denominator, even at 60 minutes.
    const rate = timing ? delays[minutes][claim][0]
      : Number(document.querySelector(`[data-claim="${claim}"]`).textContent.trim().replace("\u2212", "-").replace("%", ""));
    if (!Number.isFinite(rate)) throw new Error(`Invalid return for ${claim}`);
    row.querySelector(".rate").textContent = `${rate < 0 ? "\u2212" : "+"}${Math.abs(rate).toFixed(2)}%`;
    const bar = row.querySelector(".bar");
    bar.style.setProperty("--length", `${50 * Math.abs(rate) / 25}%`);
    bar.classList.toggle("loss", rate < 0);

    if (price.checked) {
      document.getElementById("settlement-value").textContent = dollars(100 + rate);
      document.getElementById("price-note").textContent = price.dataset.note;
      if (timing) showGaps(minutes, claim);
    }
  }
}

demo.addEventListener("change", comparePrices);
comparePrices();
demo.hidden = false;
if (location.hash === "#demo") demo.open = true;
