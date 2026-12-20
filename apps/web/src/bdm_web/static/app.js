// 管理界面交互脚本：仅处理无后端依赖的轻量交互。
(function () {
  "use strict";

  /** 创建通用确认弹窗，供危险操作复用。 */
  function createConfirmDialog() {
    var overlay = document.createElement("div");
    overlay.className = "dialog-backdrop";
    overlay.hidden = true;

    overlay.innerHTML =
      '<div class="dialog" role="dialog" aria-modal="true" aria-labelledby="dialog-title">' +
      '<div class="dialog-head">' +
      '<h2 class="dialog-title" id="dialog-title"></h2>' +
      '<button type="button" class="btn btn-ghost dialog-close" aria-label="关闭">关闭</button>' +
      "</div>" +
      '<div class="dialog-body"></div>' +
      '<div class="dialog-actions">' +
      '<button type="button" class="btn dialog-cancel">取消</button>' +
      '<button type="button" class="btn btn-danger dialog-confirm">确认</button>' +
      "</div>" +
      "</div>";

    document.body.appendChild(overlay);

    var title = overlay.querySelector(".dialog-title");
    var body = overlay.querySelector(".dialog-body");
    var cancelButton = overlay.querySelector(".dialog-cancel");
    var closeButton = overlay.querySelector(".dialog-close");
    var confirmButton = overlay.querySelector(".dialog-confirm");
    var activeInvoker = null;
    var confirmHandler = null;

    function closeDialog() {
      overlay.hidden = true;
      document.body.classList.remove("modal-open");
      confirmHandler = null;
      if (activeInvoker) {
        activeInvoker.focus();
      }
    }

    function onConfirm() {
      if (typeof confirmHandler === "function") {
        confirmHandler();
      }
      closeDialog();
    }

    cancelButton.addEventListener("click", closeDialog);
    closeButton.addEventListener("click", closeDialog);
    confirmButton.addEventListener("click", onConfirm);
    overlay.addEventListener("click", function (event) {
      if (event.target === overlay) {
        closeDialog();
      }
    });
    document.addEventListener("keydown", function (event) {
      if (!overlay.hidden && event.key === "Escape") {
        closeDialog();
      }
    });

    return {
      open: function (options) {
        activeInvoker = options.invoker || null;
        confirmHandler = options.onConfirm || null;
        title.textContent = options.title || "请确认操作";
        body.innerHTML = "";
        (options.message || "确认继续此操作？")
          .split(/\n+/)
          .filter(function (part) {
            return part.trim();
          })
          .forEach(function (part) {
            var paragraph = document.createElement("p");
            paragraph.textContent = part;
            body.appendChild(paragraph);
          });
        confirmButton.textContent = options.confirmText || "确认";
        cancelButton.textContent = options.cancelText || "取消";
        overlay.hidden = false;
        document.body.classList.add("modal-open");
        confirmButton.focus();
      },
    };
  }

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

  /** 为危险操作按钮绑定自定义确认弹窗；确认后再显式提交所在表单。 */
  function bindConfirmButtons(dialog) {
    var buttons = document.querySelectorAll("button[data-confirm-message]");
    buttons.forEach(function (button) {
      var form = button.closest("form");
      button.addEventListener("click", function () {
        var message =
          button.getAttribute("data-confirm-message") || "确认继续此操作？";
        var title =
          button.getAttribute("data-confirm-title") || "请确认操作";
        var confirmText =
          button.getAttribute("data-confirm-submit-label") || "确认";

        dialog.open({
          invoker: button,
          title: title,
          message: message,
          confirmText: confirmText,
          onConfirm: function () {
            if (!form) {
              return;
            }
            if (typeof form.requestSubmit === "function") {
              form.requestSubmit();
              return;
            }
            form.submit();
          },
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var dialog = createConfirmDialog();
    bindToggle("create-device-btn", "create-device-form");
    bindToggle("create-bucket-btn", "create-bucket-form");
    bindToggle("create-credential-btn", "create-credential-form");
    bindConfirmButtons(dialog);
  });
})();
