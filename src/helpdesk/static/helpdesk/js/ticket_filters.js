/*
 * Ticket list filter panel.
 *
 * - Shows how many filters are active in each collapsible section, so a
 *   collapsed section still tells whether it narrows the results. Counts
 *   checked boxes and filled-in fields, and updates as the user edits the
 *   form before applying it.
 * - Leaves empty fields (dates, keywords) out of the URL when the filters are
 *   applied, instead of submitting "date_from=&date_to=&q=".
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

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    const params = new URLSearchParams();
    new FormData(form).forEach(function (value, name) {
      if (typeof value === "string" && value.trim() !== "") {
        params.append(name, value);
      }
    });
    const action = form.getAttribute("action") || window.location.pathname;
    window.location.assign(action + "?" + params.toString());
  });
});
