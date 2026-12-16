// 管理界面交互脚本：仅处理无后端依赖的轻量交互。
(function () {
  "use strict";

  /** 为「按钮 ↔ 表单」组合绑定显隐切换，展开后自动聚焦首个输入框。 */
  function bindToggle(buttonId, formId) {
    var button = document.getElementById(buttonId);
    var form = document.getElementById(formId);
    if (!button || !form) {
      return;
    }
    button.addEventListener("click", function () {
      form.hidden = !form.hidden;
      if (!form.hidden) {
        var input = form.querySelector("input[name='name']");
        if (input) {
          input.focus();
        }
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindToggle("create-device-btn", "create-device-form");
    bindToggle("create-bucket-btn", "create-bucket-form");
    bindToggle("create-credential-btn", "create-credential-form");
  });
})();
