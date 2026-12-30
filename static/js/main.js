// BakeryMIS 前端輔助互動腳本

document.addEventListener("DOMContentLoaded", function () {
  // 自動淡出一般提示訊息（警告／錯誤保留讓使用者閱讀）
  const autoAlerts = document.querySelectorAll(".alert-success, .alert-info");
  autoAlerts.forEach((el) => {
    setTimeout(() => {
      if (typeof bootstrap !== "undefined" && bootstrap.Alert) {
        const inst = bootstrap.Alert.getOrCreateInstance(el);
        inst.close();
      }
    }, 5000);
  });

  // 登入頁快速帶入測試帳號
  document.querySelectorAll("[data-demo-user]").forEach((btn) => {
    btn.addEventListener("click", function () {
      const userInput = document.getElementById("loginUsername");
      const passInput = document.getElementById("loginPassword");
      if (userInput && passInput) {
        userInput.value = this.getAttribute("data-demo-user");
        passInput.value = this.getAttribute("data-demo-pass");
        userInput.focus();
      }
    });
  });

  // 表格關鍵字即時過濾
  document.querySelectorAll("[data-table-filter]").forEach((input) => {
    input.addEventListener("input", function () {
      const targetId = this.getAttribute("data-table-filter");
      const table = document.getElementById(targetId);
      if (!table) return;
      const keyword = this.value.trim().toLowerCase();
      table.querySelectorAll("tbody tr").forEach((row) => {
        const text = row.textContent.toLowerCase();
        row.style.display = text.includes(keyword) ? "" : "none";
      });
    });
  });

  // 左下角客服氣球開關
  const csBtn = document.getElementById("bmCsBtn");
  const csPanel = document.getElementById("bmCsPanel");
  const csClose = document.getElementById("bmCsClose");
  if (csBtn && csPanel) {
    csBtn.addEventListener("click", () => csPanel.classList.toggle("open"));
  }
  if (csClose && csPanel) {
    csClose.addEventListener("click", () => csPanel.classList.remove("open"));
  }

  // 右下角回到頂部按鈕
  const topBtn = document.getElementById("bmTopBtn");
  if (topBtn) {
    window.addEventListener("scroll", () => {
      if (window.scrollY > 240) {
        topBtn.classList.add("show");
      } else {
        topBtn.classList.remove("show");
      }
    });
    topBtn.addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  // 收藏愛心 AJAX 切換（已登入時即時更新狀態）
  document.querySelectorAll(".bm-fav-form").forEach((form) => {
    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      try {
        const resp = await fetch(this.action, {
          method: "POST",
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (resp.redirected) {
          window.location.href = resp.url;
          return;
        }
        const data = await resp.json();
        if (data.ok) {
          const btn = this.querySelector(".bm-fav-btn");
          const icon = btn ? btn.querySelector("i") : null;
          if (btn && icon) {
            btn.classList.toggle("is-fav", data.favorited);
            icon.className = data.favorited ? "bi bi-heart-fill" : "bi bi-heart";
          }
        }
      } catch (_) {
        this.submit();
      }
    });
  });

  // 購物車點數折抵即時試算與防呆
  const ptsInput = document.getElementById("pointsToUse");
  const finalPreview = document.getElementById("finalTotalPreview");
  const discountPreview = document.getElementById("discountPreview");
  if (ptsInput && finalPreview) {
    const subtotal = parseInt(ptsInput.dataset.subtotal || "0", 10);
    const maxPts = parseInt(ptsInput.dataset.maxPoints || "0", 10);
    const updatePreview = () => {
      let val = parseInt(ptsInput.value || "0", 10);
      if (isNaN(val) || val < 0) val = 0;
      if (val > maxPts) val = maxPts;
      ptsInput.value = val;
      if (discountPreview) discountPreview.textContent = "- NT$ " + val.toLocaleString();
      finalPreview.textContent = "NT$ " + Math.max(0, subtotal - val).toLocaleString();
    };
    ptsInput.addEventListener("input", updatePreview);
  }
});
