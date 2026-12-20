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
