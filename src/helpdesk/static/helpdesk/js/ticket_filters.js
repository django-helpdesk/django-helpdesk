/*
 * Show how many filters are active in each collapsible section of the
 * ticket list filter panel, so a collapsed section still tells whether it
 * narrows the results. Counts checked boxes and filled-in fields, and
 * updates as the user edits the form before applying it.
 */
document.addEventListener("DOMContentLoaded", function () {
  const form = document.getElementById("filtersForm");
  if (!form) {
    return;
  }

  function countActive(section) {
    let count = 0;
    section.querySelectorAll("input").forEach(function (input) {
      if (input.type === "checkbox" || input.type === "radio") {
        if (input.checked) {
          count++;
        }
      } else if (input.type !== "hidden" && input.value.trim() !== "") {
        count++;
      }
    });
    return count;
  }

  function update() {
    form.querySelectorAll(".filter-toggle").forEach(function (toggle) {
      const badge = toggle.querySelector(".filter-count");
      const section = document.querySelector(toggle.dataset.bsTarget);
      if (!badge || !section) {
        return;
      }
      const count = countActive(section);
      badge.querySelector(".filter-count-value").textContent = count;
      badge.hidden = count === 0;
    });
  }

  form.addEventListener("change", update);
  form.addEventListener("input", update);
  update();

});
