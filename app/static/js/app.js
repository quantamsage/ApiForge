// Small progressive enhancements shared by every page. The application works
// without JavaScript; the Content-Security-Policy forbids inline scripts, so all
// behaviour lives here and is attached through data attributes.
(function () {
  "use strict";

  // <form data-confirm="Question?">: ask before submitting a destructive action.
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.getAttribute("data-confirm"))) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    });
  });

  // <button data-busy-label="Working…">: show progress and prevent double submits.
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) return;
      var button = event.submitter || form.querySelector("button[data-busy-label]");
      if (!button || !button.hasAttribute("data-busy-label")) return;
      button.textContent = button.getAttribute("data-busy-label");
      // Disable after the submission has captured the button's name/value.
      setTimeout(function () { button.disabled = true; }, 0);
    });
  });

  // Project form: show only the credential fields for the selected auth type.
  var authType = document.getElementById("auth_type");
  if (authType) {
    var updateAuthFields = function () {
      document.querySelectorAll(".auth-fields").forEach(function (el) {
        el.hidden = el.getAttribute("data-auth") !== authType.value;
      });
    };
    authType.addEventListener("change", updateAuthFields);
    updateAuthFields();
  }

  // Endpoint explorer: open the endpoint linked from the summary page (#ep-N).
  if (location.hash.length > 1) {
    var target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (target && target.tagName === "DETAILS") target.open = true;
  }
})();
