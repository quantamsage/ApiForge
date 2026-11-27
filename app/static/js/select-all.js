// "Select all" checkbox for lists of checkboxes. Works without it too: the
// boxes are ordinary form fields.
(function () {
  function wire(master, selector) {
    if (!master) return;
    master.addEventListener("change", function () {
      document.querySelectorAll(selector).forEach(function (box) {
        box.checked = master.checked;
      });
    });
  }
  wire(document.getElementById("select-all"), ".endpoint-box");
  wire(document.getElementById("select-all-tests"), ".test-box");
})();
