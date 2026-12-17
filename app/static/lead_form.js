// 同意勾选控制提交按钮：默认禁用，勾选后启用（后端仍强制校验，前端只是提示）。
// 必须放在独立静态文件里：线上 Nginx 对 /growth-api/ 下发的是
// script-src 'self'（不含 'unsafe-inline'），内联 <script> 会被 CSP 直接拦掉，
// 结果是勾选框勾上了、按钮也永远停在禁用态。
(function () {
  var agree = document.getElementById('agree');
  var btn = document.getElementById('submitBtn');
  if (!agree || !btn) return;

  function sync() {
    btn.disabled = !agree.checked;
  }

  agree.addEventListener('change', sync);
  sync();
})();
