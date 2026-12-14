// 管理界面交互脚本：仅处理无后端依赖的轻量交互。
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    var button = document.getElementById("create-device-btn");
    var form = document.getElementById("create-device-form");
    if (button && form) {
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
  });
})();
